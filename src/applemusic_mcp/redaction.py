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
from collections.abc import Iterator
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
_SCHEME_RE = re.compile(r"\b(bearer|basic)(?:\s|%20|\+)+[^\s\"',;<>]+", re.IGNORECASE)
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
# requests and http.client quote the whole value when they reject a header.
_BAD_HEADER_RE = re.compile(r"(header value\b[\s:]*).+", re.IGNORECASE | re.DOTALL)
# An unlabelled document.cookie string: two or more ``name=value;`` pairs in a row.
_COOKIE_PAIRS_RE = re.compile(
    r"(?:[\w!#$%&*+.^`|~-]{1,64}=[^\s;]{0,4096};\s*){2,}(?:[\w!#$%&*+.^`|~-]{1,64}=[^\s;]*)?"
)
# Last resort for a credential nobody labelled or registered: no ID, title or URL
# segment in this package comes close to 80 unbroken base64 characters.
_OPAQUE_RE = re.compile(r"(?:\b\w{1,4}\.)?[A-Za-z0-9+/_=-]{80,}")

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
        The text with each value replaced. An unquoted value ends with its line.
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
        if end > m.end():
            out.append(REDACTED)
        pos = end


def redact_text(text: str) -> str:
    """Remove credentials and user paths from ``text``.

    Args:
        text: The text to clean.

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
    for value in _known_values():
        text = text.replace(value, REDACTED)
    text = _PEM_RE.sub(REDACTED, text)
    text = _BAD_HEADER_RE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _redact_labelled(text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _SCHEME_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _USERINFO_RE.sub(f"{REDACTED}@", text)
    text = _COOKIE_PAIRS_RE.sub(REDACTED, text)
    text = _redact_paths(text)
    return _OPAQUE_RE.sub(REDACTED, text)


def safe_text(value: Any) -> str:
    """Text of ``value`` for a tool response, without credentials or user paths.

    Args:
        value: An exception, or any object whose ``str()`` is the message.

    Returns:
        The redacted text, or a fixed marker when it can't be redacted.
    """
    try:
        return redact_text(str(value))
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
            message = redact_text(record.getMessage())
            trace = record.exc_text
            if record.exc_info and not trace:
                trace = logging.Formatter().formatException(record.exc_info)  # type: ignore[arg-type]
            trace = redact_text(trace) if trace else None
            stack = redact_text(record.stack_info) if record.stack_info else None
            extras = {
                key: redact_text(str(value))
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
