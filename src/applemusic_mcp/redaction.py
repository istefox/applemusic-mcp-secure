"""Redaction applied to everything this package logs, records or reports as an error.

One set of rules, three ways in:

- ``get_logger`` returns a logger whose records are redacted before any handler
  sees them, at every level. A record that can't be redacted is dropped.
- ``safe_text`` prepares a third-party error message for a tool response.
- ``redact_text`` is the rule set itself. It raises when it can't do its job, so
  the caller decides between dropping the text and replacing it.

Values are replaced whole. No prefix, suffix or length survives, because a few
characters are enough to tell which credential was in use. See
docs/logging-policy.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import quote

REDACTED = "[REDACTED]"
REDACTED_PATH = "[PATH]"

# Text above this size is refused rather than cut: a cut could fall in the middle
# of a credential and leave a piece that no rule recognises any more.
MAX_TEXT_LENGTH = 100_000

# Shorter values would match ordinary words all over the text.
_MIN_SECRET_LENGTH = 8
_MAX_KNOWN_SECRETS = 64

# A Music User Token has no recognisable shape, so the values that the current
# operation has read or stored are matched literally. They live as long as that
# operation and no longer: ADR 0001 keeps the user token out of global memory. The
# variable itself holds no value outside ``operation``.
_operation_secrets: "ContextVar[OrderedDict[str, None] | None]" = ContextVar(
    "applemusic_operation_secrets", default=None
)
_known_lock = threading.Lock()

_ENV_SECRETS = ("APPLEMUSIC_USER_TOKEN",)

_PEM_RE = re.compile(
    # An unterminated block runs to the end of the text.
    r"-----BEGIN [A-Z0-9 ]{1,40}-----.*?(?:-----END [A-Z0-9 ]{1,40}-----|\Z)",
    re.DOTALL,
)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)*")
# A line break counts as the space after the scheme, as itself or in an escaped form.
_SCHEME_RE = re.compile(
    r"\b(bearer|basic)(?:\s|%20|%0[AD]|\\{1,4}[nrt]|\+)+[^\s\"',;<>]+", re.IGNORECASE
)
_USERINFO_RE = re.compile(r"(?<=://)[^/\s@\"']{1,512}@")

_HEADER_KEY = r"(?:proxy-)?authorization|(?:set-)?cookie2?" r"|(?:music|media)[-_ ]?user[-_ ]?token"
_SECRET_KEY = (
    r"(?:token|secret|password|passwd|passphrase|api[-_]?key|private[-_]?key|credential)s?"
)
_KEY_RE = re.compile(
    rf"(?<![\w-])(?P<key>[\w-]{{0,40}}?(?:(?P<header>{_HEADER_KEY})|{_SECRET_KEY}))(?![\w-])"
    # A comma separates key and value only in a tuple repr, where the key is quoted.
    r"(?P<sep>\\{0,8}[\"']\s*[:=,]\s*|\s*(?:[:=]|%3A|%3D)\s*)" r"(?:b?(?P<quote>\\{0,8}[\"']))?",
    re.IGNORECASE,
)
_LINE_REST_RE = re.compile(r"[^\r\n]*")
# A folded header continues on lines that start with whitespace.
_FOLDED_REST_RE = re.compile(r"[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*")
# A line that ends with the scheme: the credential is the first word of the next one.
_OPEN_SCHEME_RE = re.compile(r"\b(?:bearer|basic)\s*\Z", re.IGNORECASE)
_NEXT_WORD_RE = re.compile(r"\s*[^\s\"',;<>]+")
# requests and http.client quote the whole value when they reject a header.
_BAD_HEADER_RE = re.compile(r"(header value\b[\s:]*).+", re.IGNORECASE | re.DOTALL)
# An unlabelled document.cookie string: two or more ``name=value;`` pairs in a row.
_COOKIE_PAIRS_RE = re.compile(
    r"(?:[\w!#$%&*+.^`|~-]{1,64}=[^\s;]{0,4096};\s*){2,}(?:[\w!#$%&*+.^`|~-]{1,64}=[^\s;]*)?"
)
# Last resort for a credential nobody labelled or registered: no ID, title or URL
# segment in this package comes close to 80 unbroken base64 characters.
_OPAQUE_RE = re.compile(r"(?:\b\w{1,4}\.)?[A-Za-z0-9+/_=-]{80,}")

# A credential's name and the word after it: "token is VALUE", "api key: VALUE", "token VALUE".
# The word is only looked at here; ``_is_named_value`` decides whether it is the value.
_NAMED_VALUE_RE = re.compile(
    rf"(?<![\w-])(?P<label>[\w-]{{0,40}}?"
    r"(?:(?:access|auth|bearer|client|developer|refresh|session|signing|user)[ ])?"
    rf"(?:{_HEADER_KEY}|{_SECRET_KEY}|(?:api|private|access|signing)[ ]key))"
    r"(?P<links>(?:\s+(?:header|value|is|are|was|were|equals|set[ ]to)){0,3})"
    r"(?P<sep>\s+|\s*[:=]\s*)"
    r"[\"'`(<\[]{0,2}(?P<value>[^\s\"'`()<>\[\]{},;:\u2014\u2026]{5,}[^\s\"'`()<>\[\]{},;:.!?\u2014\u2026])",
    re.IGNORECASE,
)
# What a sentence says about a credential: "token is malformed". A closed list, because an
# unknown word there may be the value. Shorter words are never taken for one.
_STATE_WORDS = frozenset("""
    absent absolutely accepted accessible activated active actual actually adding additional
    against allowed almost already although always another anyone anything apparently applied
    archived assigned associated attached attempted audited authentic authenticated authorised
    authorized available backed-up base64 base64-encoded because becomes becoming before
    behind belongs better between beyond blacklisted blocked blocking borrowed broken bundled
    buried cached called cancelled cannot carried certainly changed changes checked cleared
    closed combined coming common compared compatible completely compromised computed
    confidential configured confirmed connected considered constant constructed consumed
    contain contains correct correctly corrupt corrupted covered created cropped current
    currently custom damaged decreased decrypted deemed defective defined definitely delayed
    delegated deleted denied dependent deployed deprecated derived detached detected developer
    different direct disabled discarded discoverable dismissed displayed downloaded dropped
    duplicated during effective either elsewhere embedded emptied enabled encoded encoding
    encrypted enough entered entirely erased escaped essential evaluated everything evicted
    exactly exceeded except exchanged exchanging exhausted existing exists expected expired
    expires expiring explicitly exported exposed external extracted failed failing faulty
    fetchable fetched filled finally flagged following forbidden foreign forged forgotten
    formatted formed further future gained garbage generally generated generic-password
    getting global granted guarded guessed halfway hardcoded hardly harmless hashable hashed
    having hex-encoded hidden highly hopefully identical ignored illegal immediately imported
    in-flight in-memory in-process in-use inaccessible inaccurate inactive included includes
    incompatible incomplete inconsistent incorrect incorrectly increased indeed independent
    inherited initialized insecure inside inspected installed instead insufficient intact
    intercepted internal interpreted introduced invalid invalidated invented issued itself
    joined just-in-time keeping kept-in-memory killed labeled labelled lacking latest leaked
    leaving legacy legible lifted likely limited linked listed little loaded loading located
    locked logged-in logged-out long-lived long-term longer longest looked looking lookup
    maintained making malformed mandatory mangled manual marked masked matched matching
    matters mentioned mentions merely merged migrated minted mismatched missed missing
    mistyped modified mostly mounted moving multiline mutable namely narrow native nearly
    necessary needed needing negative neither nested no-longer-valid nonempty nonexistent
    normal normally not-yet-valid notably nothing noticed nowhere nullable nulled oauth2
    obscured obsolete obtained offered offline omitted on-disk on-file one-time online opaque
    opened optional originally orphaned others otherwise out-of-date outdated outside overlong
    overridden overwritten padded paired parsed partial partially passed passing pasted
    pending perfectly perhaps permanent permanently persisted personal picked placed
    plain-text plainly plaintext pointless polluted positive possibly posted potentially
    precious preferred present presently preserved presumably prevented previously printed
    private probably probed processed properly protected provided provisioned public published
    pulled purely purged pushed queried queued quickly quoted random rarely rather re-issued
    re-read re-used reachable reached read-once read-only read-write readable really received
    recent recognised recognized recorded recovered redacted redeemed refreshable refreshed
    refused regenerated registered reissued rejected related relayed released relevant
    reloaded remote removed renamed renewable renewed renewing repeated replaced replayed
    reported requested required resent reserved resolved restored restricted resumed retained
    retried returned reused revealed revoked rewritten rolled rotated safely safest salted
    sanitised sanitized saving scheduled scoped scrubbed sealed second secret secure seldom
    selected sending sensitive separate separated separately serialized service serving
    session sha256 shared short-lived shortened shorter shortest should signed signed-in
    signing silently similarly simple simply single single-use skewed skipped slightly solely
    something sometimes somewhere sooner sourced specified stable static stolen stored strange
    strictly stripped strong stronger subject submitted successfully suitable supplied
    supported supposed surely surplus suspended swapped switched synced system tampered
    temporarily temporary terminated tested therefore throttled thrown together tokens totally
    tracked trailing transferred transient translated transmitted treated trimmed truncated
    trusted unable unauthenticated unauthorised unauthorized unavailable unchanged unchecked
    undecodable undefined undetermined undocumented undone unencrypted unexpected unexpectedly
    unique unknown unless unlike unlikely unlimited unlocked unnecessary unneeded unprotected
    unquoted unreachable unread unreadable unrecognised unrecognized unregistered unrelated
    unsafe unsaved unsealed unseen unsigned unspecified unsupported untested untouched
    untrusted unusable unused unverified unwanted unwritten up-to-date updated updating
    uploaded urgent usable useful useless usually validated valued vanished verbose verified
    verify verifying version versioned versus visible visibly voided vulnerable waiting wanted
    warned wasted weaker weakest well-formed well-known whatever whenever wherever whether
    whichever whitespace wholly widely withdrawn within without worthless wrapped writable
    written wrongly yielded zero-length zeroed
    """.split())
# Words that give a name its value, unlike "is", which also describes it.
_ASSIGNING_WORDS = frozenset({"equals", "header", "set", "value"})
# Names that ordinary prose uses too. The others only ever name a credential.
_COMMON_LABEL_RE = re.compile(r"(?:token|secret|password|cookie)s?", re.IGNORECASE)
_CLASS_NAME_RE = re.compile(r"(?:[A-Z][a-z]{2,}){2,}")
# One or more capitalised words: "Midnight", "Wonderland", "Rock/Pop".
_TITLE_WORDS_RE = re.compile(r"(?:[A-Z][a-z]{2,}[-/.]?)+")
_TOKEN_TEXT_RE = re.compile(r"[A-Za-z0-9+/_=.~%-]+")
# These names are also ordinary words of a title.
_TITLE_LABEL_RE = re.compile(r"(?:token|secret|password|credential|cookie)s?", re.IGNORECASE)
# A title's word with its number, or any word with a year: "Vol12", "Summer-2024", "summer2024".
_TITLE_NUMBER_RE = re.compile(
    r"\d{0,4}-?(?:[A-Z][a-z]{2,}-?)+\d{0,4}|[A-Za-z]{3,}-?(?:19|20)\d\d|(?:19|20)\d\d-?[A-Za-z]{3,}"
)
# An Apple Music ID or a date, which can follow a title.
_ID_OR_DATE_RE = re.compile(r"(?:i|l|p|r|a|pl|ra)\.(?:u-)?[A-Za-z0-9]+|\d{4}-\d\d-\d\d(?:T\d\d)?")
# A capital with a single small letter. Words have at most one ("McCartney", "StoreLocked"),
# random letters have more.
_SHORT_HUMP_RE = re.compile(r"[A-Z][a-z](?![a-z])")

# One character written another way: a percent-encoded byte, or a slash that JSON escaped.
# A run of backslashes is taken whole, so a long one is read only once.
_ESCAPED_RE = re.compile(rb"%[0-9A-Fa-f]{2}|\\+/?")

_PATH_END = r"\s\"'<>|;,:()\[\]{}"
_PATH_TAIL = (
    # A space belongs to the path when a later segment follows ("Application Support/x").
    rf"(?:[^{_PATH_END}]|[ ](?:[\w.&-]{{1,64}}[ ]){{0,3}}[\w.&-]{{1,64}}(?=[/\\]))*"
)
# Up to four backslashes: a separator, escaped once or twice. An open-ended run would
# make a long row of them quadratic to scan.
_SLASH = r"(?:/|\\{1,4}|%2F|%5C)"
_USER_DIR = rf"(?:[A-Za-z]:)?{_SLASH}(?:Users|home){_SLASH}(?=[^{_PATH_END}])"


@contextmanager
def operation() -> Iterator[None]:
    """Redact the credentials that the code inside reads, then forget them.

    One tool call or one command is an operation. An inner one is part of the outer
    one: its values stay known until the outer one ends, because the outer code may
    still report an error that quotes them.
    """
    if _operation_secrets.get() is not None:
        yield
        return
    known: OrderedDict[str, None] = OrderedDict()
    token = _operation_secrets.set(known)
    try:
        yield
    finally:
        _operation_secrets.reset(token)
        # A thread or a task started inside may hold a copy of the context.
        with _known_lock:
            known.clear()


def register_secret(value: Any) -> None:
    """Redact a credential value wherever it appears, until the operation ends.

    Outside ``operation`` the value is not kept, and only its shape can give it away.

    Args:
        value: The credential. Anything but a string of reasonable length is ignored.
    """
    known = _operation_secrets.get()
    if known is None or not isinstance(value, str):
        return
    with _known_lock:
        for form in {value.strip(), "".join(value.split())}:
            if len(form) >= _MIN_SECRET_LENGTH:
                known[form] = None
                known.move_to_end(form)
        while len(known) > _MAX_KNOWN_SECRETS:
            known.popitem(last=False)


def register_secret_blob(blob: Any) -> None:
    """Register the credentials inside a stored JSON record.

    Args:
        blob: The stored text, normally ``{"token": ...}`` or
            ``{"music_user_token": ...}``. Text that isn't JSON is itself the secret.
    """
    if not isinstance(blob, str):
        return
    try:
        data = json.loads(blob)
    except ValueError:
        register_secret(blob)
        return
    if isinstance(data, dict):
        for key, value in data.items():
            if "token" in key.lower():
                register_secret(value)


def _known_values() -> list[str]:
    with _known_lock:
        values = set(_operation_secrets.get() or ())
    for name in _ENV_SECRETS:
        raw = os.environ.get(name, "")
        values.update(v for v in (raw.strip(), "".join(raw.split())))
    values = {v for v in values if len(v) >= _MIN_SECRET_LENGTH}
    values |= {quote(v, safe="") for v in values}
    # Longest first, so a value contained in another can't leave the rest behind.
    return sorted(values, key=len, reverse=True)


def _plain(raw: bytes) -> tuple[bytes, list[int]]:
    """Undo percent-encoding and escaped slashes, to compare with a known value.

    The result is never shown: it only tells where a value is in the original.

    Args:
        raw: The original text, as UTF-8.

    Returns:
        The plain bytes, and for each of them where it starts in ``raw``. One more
        position marks the end.
    """
    plain = bytearray()
    starts: list[int] = []
    pos = 0
    for m in _ESCAPED_RE.finditer(raw):
        unit = m.group()
        if unit.startswith(b"%"):
            byte = int(unit[1:], 16)
        elif unit.endswith(b"/"):
            byte = ord("/")
        else:
            continue  # backslashes that escape something else stay as they are
        plain += raw[pos : m.start()]
        starts.extend(range(pos, m.start()))
        plain.append(byte)
        starts.append(m.start())
        pos = m.end()
    plain += raw[pos:]
    starts.extend(range(pos, len(raw) + 1))
    return bytes(plain), starts


def _find_all(data: bytes, wanted: bytes) -> Iterator[tuple[int, int]]:
    at = data.find(wanted)
    while at >= 0:
        yield at, at + len(wanted)
        at = data.find(wanted, at + len(wanted))


def _redact_known(text: str, values: Iterable[str]) -> str:
    """Replace known values, also where some of their characters are escaped.

    All values are looked for in the original text, before any of them is replaced, so
    values that overlap are replaced as one.

    Args:
        text: The text to clean.
        values: The known values.

    Returns:
        The text with the whole original span of each value replaced.
    """
    wanted = [v.encode("utf-8", "surrogatepass") for v in values]
    if not wanted:
        return text
    raw = text.encode("utf-8", "surrogatepass")
    spans = [span for value in wanted for span in _find_all(raw, value)]
    if b"%" in raw or b"\\" in raw:
        plain, starts = _plain(raw)
        # A value can hold an escape of its own, which is gone from the plain text.
        forms = {*wanted, *(_plain(value)[0] for value in wanted)}
        spans += [
            (starts[start], starts[end])
            for value in forms
            if len(value) >= _MIN_SECRET_LENGTH
            for start, end in _find_all(plain, value)
        ]
    out: list[bytes] = []
    pos = 0  # end of what has been replaced or copied
    for start, end in sorted(spans):
        if start >= pos:
            out += (raw[pos:start], REDACTED.encode())
        pos = max(pos, end)
    out.append(raw[pos:])
    return b"".join(out).decode("utf-8", "surrogatepass")


def redact_registered(text: str) -> str:
    """Remove only the credentials that are known by value.

    For code that has more to do on the text before it calls ``safe_text``.

    Args:
        text: The text to clean.

    Returns:
        The text with each known value replaced, or a fixed marker when it can't be
        checked.
    """
    try:
        return _redact_known(text, _known_values())
    except Exception:  # noqa: BLE001 - the original text must not get through
        return REDACTED


def _path_patterns() -> list[str]:
    """Patterns for the start of a path that names the current or any other user."""
    patterns = []
    home = os.path.expanduser("~").rstrip("/\\")
    if len(home) > 3:
        # Match the home directory however its separators were escaped.
        parts = [re.escape(p) for p in re.split(r"[/\\]+", home)]
        patterns.append(_SLASH.join(parts) + rf"(?![^{_PATH_END}/\\%])")
    patterns.append(_USER_DIR)
    user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    if len(user) > 2:
        # A path outside the home that still carries the user name. The lookbehind
        # keeps this away from the path part of a URL.
        patterns.append(rf"(?<![\w:/.%-])(?:/[^/{_PATH_END}]+)*?/{re.escape(user)}(?=/)")
    return patterns


def _redact_paths(text: str) -> str:
    start = "(?:" + "|".join(_path_patterns()) + ")"
    # Inside quotes the path ends at the closing quote, whatever it contains.
    text = re.sub(
        rf"(?P<q>[\"'])(?:file://)?{start}[^\"'\r\n]*(?P=q)",
        lambda m: f"{m.group('q')}{REDACTED_PATH}{m.group('q')}",
        text,
    )
    return re.sub(rf"(?:file://)?{start}{_PATH_TAIL}", REDACTED_PATH, text)


def _redact_labelled(text: str) -> str:
    """Replace the value that follows a credential's name.

    Args:
        text: Any text: a header block, a dict or tuple repr, JSON, a query string.

    Returns:
        The text with each value replaced. An unquoted value ends with its line, or
        with the first word of the next one when the line stops at the scheme.
    """
    out: list[str] = []
    pos = 0
    while True:
        m = _KEY_RE.search(text, pos)
        if m is None:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos : m.end()])
        opened = m.group("quote")
        if opened:
            # The closing quote has the same escaping as the opening one.
            close = re.compile(r"(?<!\\)" + re.escape(opened)).search(text, m.end())
            end = close.start() if close else len(text)
        else:
            rest = _FOLDED_REST_RE if m.group("header") else _LINE_REST_RE
            tail = rest.match(text, m.end())
            end = tail.end() if tail else len(text)
            if _OPEN_SCHEME_RE.search(text, m.end(), end):
                # Up to the next name, which has a value of its own to replace.
                following = _KEY_RE.search(text, end)
                limit = following.start() if following else len(text)
                word = _NEXT_WORD_RE.match(text, end, limit)
                end = word.end() if word else end
        if end > m.end():
            out.append(REDACTED)
        pos = end


def _is_named_value(m: re.Match[str], diagnostic: bool) -> bool:
    """Whether the word after a credential's name is its value.

    The context decides first. The word is a value when the text assigns it to the name
    ("api key: VALUE", "token set to VALUE"), and after "is" when the text is a diagnostic
    or the name can only be a credential's ("access token is VALUE"). Only a word that
    describes the credential is left there. Any other text can be prose or a title. There
    a capitalised word stays after "is", and without "is" the word must also look like a
    credential.

    Args:
        m: A match of ``_NAMED_VALUE_RE``.
        diagnostic: The text reports an error, so it holds no prose.

    Returns:
        True when the word is to be replaced.
    """
    label, value = m.group("label"), m.group("value")
    if value == REDACTED.strip("[]"):
        return False
    links = m.group("links").lower().split()
    colon = bool(m.group("sep").strip())
    assigned = colon or not _ASSIGNING_WORDS.isdisjoint(links)
    specific = not _COMMON_LABEL_RE.fullmatch(label)
    if assigned or links:
        if all(word in _STATE_WORDS for word in value.lower().split("/")):
            return False
        if assigned or diagnostic or specific:
            # The class of an error comes after a colon too: "private key: StoreLocked".
            return not (colon and _CLASS_NAME_RE.fullmatch(value))
    if not _TOKEN_TEXT_RE.fullmatch(value):
        return False
    if links:
        if len(value) < 8 and not any(c.isdigit() for c in value):
            return False
        return not _TITLE_WORDS_RE.fullmatch(value)
    if len(value) < 8:
        return False
    if _TITLE_LABEL_RE.fullmatch(label):
        shown = value.capitalize() if label.isupper() else value
        if _TITLE_NUMBER_RE.fullmatch(shown) or _ID_OR_DATE_RE.fullmatch(value):
            return False
    mixed = any(c.isalpha() for c in value) and any(c.isdigit() for c in value)
    return mixed or len(_SHORT_HUMP_RE.findall(value)) > 1


def _redact_named(text: str, diagnostic: bool = False) -> str:
    """Replace a value that follows a credential's name in a sentence.

    Args:
        text: Any text.
        diagnostic: The text reports an error, so it holds no prose.

    Returns:
        The text with each such value replaced. Ordinary words are left alone.
    """
    out: list[str] = []
    pos = copied = 0
    while m := _NAMED_VALUE_RE.search(text, pos):
        pos = m.start("value")  # an ordinary word may itself be the next name
        if _is_named_value(m, diagnostic):
            out += (text[copied:pos], REDACTED)
            pos = copied = m.end()
    out.append(text[copied:])
    return "".join(out)


def redact_text(text: str, *, diagnostic: bool = False, display: bool = False) -> str:
    """Remove credentials and user paths from ``text``.

    Args:
        text: The text to clean.
        diagnostic: The text reports an error. A word that follows a credential's name
            is then more likely to be its value than part of a title.
        display: The text is a title or another text of a catalog or library. Its
            sentences are left alone: "The Password is ..." names no credential there.

    Returns:
        The text with every credential and user path replaced by a fixed marker.

    Raises:
        TypeError: If ``text`` is not a string.
        ValueError: If ``text`` is too long to be checked.
    """
    if not isinstance(text, str):
        raise TypeError("only text can be redacted")
    if len(text) > MAX_TEXT_LENGTH:
        raise ValueError("text too long to be redacted")
    # Known values first: the patterns below could split one of them.
    text = _redact_known(text, _known_values())
    text = _PEM_RE.sub(REDACTED, text)
    text = _BAD_HEADER_RE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _redact_labelled(text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _SCHEME_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _USERINFO_RE.sub(f"{REDACTED}@", text)
    text = _COOKIE_PAIRS_RE.sub(REDACTED, text)
    text = _redact_paths(text)
    if not display:
        text = _redact_named(text, diagnostic)
    return _OPAQUE_RE.sub(REDACTED, text)


def safe_text(value: Any) -> str:
    """Text of ``value`` for a tool response, without credentials or user paths.

    Args:
        value: An exception, or any object whose ``str()`` is the message.

    Returns:
        The redacted text, or a fixed marker when it can't be redacted.
    """
    try:
        # Only the object tells an error from a title: once it is text, both look alike.
        return redact_text(str(value), diagnostic=isinstance(value, BaseException))
    except Exception:  # noqa: BLE001 - the original text must not get through
        return REDACTED


def safe_display(text: str) -> str:
    """A title or another external text, without credentials or user paths.

    Every rule of ``safe_text`` holds, except the one that reads a sentence to find a
    value after the name of a credential.

    Args:
        text: Text of a typed field, never an error message.

    Returns:
        The redacted text, or a fixed marker when it can't be redacted.
    """
    try:
        return redact_text(text, display=True)
    except Exception:  # noqa: BLE001 - the original text must not get through
        return REDACTED


def display_path(path: Any) -> str:
    """A path the user can act on, without the user name in it.

    Args:
        path: The path to show.

    Returns:
        ``~/...`` below the home directory, the path itself when it names nobody,
        otherwise a fixed marker.
    """
    text = str(path)
    home = os.path.expanduser("~").rstrip("/\\")
    if len(home) > 3 and text.startswith((home + "/", home + "\\")):
        text = "~" + text[len(home) :]
    return safe_text(text)


def display_file(path: Path) -> str:
    """Like ``display_path``, but the file name stays visible in any case.

    Args:
        path: A file whose own name is fixed by this package.

    Returns:
        The displayable directory followed by the file name.
    """
    return f"{display_path(path.parent)}{os.sep}{path.name}"


# What logging itself puts on a record; anything else came in through ``extra``.
_STANDARD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


class RedactionFilter(logging.Filter):
    """Redacts a record in place, or drops it when that fails."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact the message, exception, stack, path and extras of ``record``.

        Args:
            record: The record about to be handled.

        Returns:
            True when the record is safe to emit, False to drop it.
        """
        try:
            message = redact_text(record.getMessage(), diagnostic=True)
            trace = record.exc_text
            if record.exc_info and not trace:
                trace = logging.Formatter().formatException(record.exc_info)  # type: ignore[arg-type]
            trace = redact_text(trace, diagnostic=True) if trace else None
            stack = record.stack_info
            stack = redact_text(stack, diagnostic=True) if stack else None
            extras = {
                key: redact_text(str(value), diagnostic=True)
                for key, value in record.__dict__.items()
                if key not in _STANDARD_ATTRS
            }
        except Exception:  # noqa: BLE001 - an unchecked record is never written
            return False
        record.msg, record.args = message, ()
        # exc_info would let a handler format the original exception again.
        record.exc_info, record.exc_text, record.stack_info = None, trace, stack
        # A formatter may print %(pathname)s, which holds the install location.
        record.pathname = record.filename
        record.__dict__.update(extras)
        return True


def get_logger(name: str) -> logging.Logger:
    """Logger for a module of this package, with redaction attached.

    A filter on a parent logger never sees the records of its children, so every
    module has to get its logger here instead of from ``logging``.

    Args:
        name: The module's ``__name__``.

    Returns:
        The logger. No handler is added: output stays on the stderr handler that
        the MCP framework installs, and stdout stays reserved for the protocol.
    """
    logger = logging.getLogger(name)
    if not any(isinstance(f, RedactionFilter) for f in logger.filters):
        logger.addFilter(RedactionFilter())
    return logger
