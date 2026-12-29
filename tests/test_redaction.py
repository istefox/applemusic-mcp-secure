"""Tests for the redaction rules and the logging filter.

Every credential here is a made-up sentinel.
"""

import io
import json
import logging
import re
import sys
import time
from pathlib import Path

import pytest

from applemusic_mcp import auth, redaction

LEVELS = [logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL]
MUT = "0.SentinelMusicUserToken+/abcDEF123456=="
JWT = "eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJzZW50aW5lbCJ9.c2VudGluZWwtc2lnbmF0dXJl"
SRC = Path(redaction.__file__).parent


@pytest.fixture(autouse=True)
def known(monkeypatch):
    """The values known to the operation that each test here runs in."""
    monkeypatch.delenv("APPLEMUSIC_USER_TOKEN", raising=False)
    with redaction.operation():
        yield redaction._operation_secrets.get()


@pytest.fixture
def log():
    """A filtered logger with its own stream, formatted the way a server would."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(pathname)s %(message)s"))
    logger = redaction.get_logger("applemusic_mcp.test_redaction")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield logger, stream
    logger.removeHandler(handler)


# Each case: the text, the pieces that must be gone, the pieces that must stay.
CASES = {
    "authorization": ("Authorization: Bearer abc.SENTINEL", ["SENTINEL", "abc"], ["Authorization"]),
    "authorization-dict": (
        "sent {'Authorization': 'Bearer SENTINEL', 'Accept': 'text/html'} to Apple",
        ["SENTINEL"],
        ["'Accept': 'text/html'", "to Apple"],
    ),
    "authorization-bytes": ("(b'Authorization', b'Token SENTINEL')", ["SENTINEL"], ["b'Auth"]),
    "scheme-only": ("got Bearer SENTINEL back", ["SENTINEL"], ["got Bearer", "back"]),
    "scheme-encoded": ("q=Bearer%20SENTINEL&x=1", ["SENTINEL"], ["Bearer"]),
    "cookie-header": ("Cookie: a=SENTINEL1; b=SENTINEL2\nnext", ["SENTINEL"], ["next"]),
    "cookie-folded": ("Set-Cookie: a=1;\r\n b=SENTINEL\r\nnext", ["SENTINEL"], ["next"]),
    "cookie-unlabelled": ("read s=SENTINEL1; pod=us; t=SENTINEL2", ["SENTINEL"], ["read"]),
    "jwt": (f"token was <{JWT}>.", [*JWT.split(".")], []),
    "jwt-cut": (f"saw {JWT[:30]}", [JWT[:30]], ["saw"]),
    "mut-header": ("Music-User-Token: SENTINEL more", ["SENTINEL", "more"], []),
    "mut-json": ('{"media-user-token": "SEN\\"TINEL", "n": 1}', ["SEN", "TINEL"], ['"n": 1']),
    "mut-json-escaped": (
        r'"{\"music_user_token\": \"SENTINEL\", \"n\": 1}"',
        ["SENTINEL"],
        [r"\"n\": 1"],
    ),
    "query": ("GET /x?access_token=SENTINEL HTTP", ["SENTINEL"], ["GET /x?"]),
    "form": ("client_secret%3DSENTINEL", ["SENTINEL"], []),
    "bad-header": ("Invalid header value b'SENTINEL\\n'", ["SENTINEL"], ["Invalid header value"]),
    "pem": (
        "key -----BEGIN PRIVATE KEY-----\nSENTINEL\n-----END PRIVATE KEY----- end",
        ["SENTINEL"],
        ["key ", " end"],
    ),
    "pem-cut": ("-----BEGIN EC PRIVATE KEY-----\nSENTINEL", ["SENTINEL"], []),
    "userinfo": ("http://me:SENTINEL@proxy:80/x", ["SENTINEL", "me:"], ["proxy:80/x"]),
    "named": ("the token is a1b2c3d4e5 now", ["a1b2c3d4e5"], ["the token is ", " now"]),
    "named-quoted": ("rejected api key 'AbCdEfGhIj'", ["AbCdEfGhIj"], ["rejected api key '"]),
    "named-letters": ("credential is abcdefghijk, so", ["abcdefghijk"], ["credential is ", ", so"]),
    "named-digits": ("the password was 12345678.", ["12345678"], ["the password was "]),
    "named-prose": ("the password is abcdefghijk", ["abcdefghijk"], ["the password is "]),
    "named-capitals": ("TOKEN IS ABCDEFGHIJ", ["ABCDEFGHIJ"], ["TOKEN IS "]),
    "named-specific": ("access token is abcdef, so", ["abcdef"], ["access token is ", ", so"]),
    "named-equals": ("password equals abcdefg.", ["abcdefg"], ["password equals "]),
    "named-colon": ("private key: abcdefghijk", ["abcdefghijk"], ["private key: "]),
    "named-set": ("token is set to 'abcdefghijk'", ["abcdefghijk"], ["token is set to '"]),
    "scheme-line": ("got Bearer\nSENTINEL back", ["SENTINEL"], ["got Bearer", "back"]),
    "scheme-line-escaped": (r"got Bearer\nSENTINEL back", ["SENTINEL"], ["got", "back"]),
    "header-line": (
        "Authorization: Bearer\r\nSENTINEL\nAccept: text/html",
        ["SENTINEL"],
        ["Authorization", "Accept: text/html"],
    ),
    "header-line-next-name": (
        "Authorization: Bearer\nCookie: SENTINEL more",
        ["SENTINEL", "more"],
        ["Authorization", "Cookie"],
    ),
    "opaque": ("got " + "Sentinel0/" * 12, ["Sentinel0"], ["got"]),
    "path-mac": ("no /Users/sentinel/x/a.json here", ["sentinel", "a.json"], ["no ", " here"]),
    "path-space": (
        "open /Users/sentinel/Library/Application Support/x/y.json failed",
        ["sentinel", "Support", "y.json"],
        ["open", "failed"],
    ),
    "path-quoted": (
        "[Errno 13] Permission denied: '/home/sentinel/My Music/a b.json'",
        ["sentinel", "a b"],
        ["Permission denied"],
    ),
    "path-windows": (r"at C:\Users\sentinel\x", ["sentinel"], ["at "]),
    "path-windows-repr": (r"at 'C:\\Users\\sentinel\\x'", ["sentinel"], ["at "]),
    "path-encoded": ("u=%2FUsers%2Fsentinel%2Fx", ["sentinel"], []),
    "path-file-url": ("file:///Users/sentinel/a", ["sentinel"], []),
}


@pytest.mark.parametrize("text, gone, kept", CASES.values(), ids=CASES)
def test_credentials_and_user_paths_are_replaced_whole(text, gone, kept):
    out = redaction.redact_text(text)
    assert not [g for g in gone if g in out], out
    assert not [k for k in kept if k not in out], out


@pytest.mark.parametrize(
    "text",
    [
        "amp-api add_tracks: HTTP 500 at 2026-01-01T00:00:00+00:00 after 12 ms, Apple code 50001",
        "Not signed in to Apple Music — run `applemusic-mcp-secure login`.",
        "https://music.apple.com/us/album/kind-of-blue/268443092?i=268443097",
        "Failed to load cache: Expecting value: line 1 column 1 (char 0)",
        "library song i.abc123XYZ, playlist p.AbCdEf123",
        "Bohemian Rhapsody - Queen",
        "Secret McCartney - The Password Generation",
        "Cookie Autumn2021",
        "Secret Winter-1999 (Token Volume12)",
        "The Secret Is Wonderland",
        "The Secret is Sunrise",
        "The password is «déjà-vu-again»",
        "Secret i.abc123XYZ, Cookie 2024-01-05T10:00",
        "The token is malformed. The credential was discarded, the password is incorrect.",
        "private key: StoreLocked",
        "StoreLocked: the private key StoreAccessDenied, token expired, credential 1440857781",
    ],
)
def test_ordinary_diagnostics_are_left_alone(text):
    assert redaction.redact_text(text) == text


@pytest.mark.parametrize("value", ["abcdef", "abcdefg", "abcdefgh", "12345678", "ab$de!gh"])
@pytest.mark.parametrize("name", ["Music User Token", "credential", "password"])
def test_value_in_an_error_is_replaced_whatever_its_shape(name, value):
    shown = redaction.safe_text(ValueError(f"{name} is {value}, not saved"))
    assert shown == f"{name} is {redaction.REDACTED}, not saved"


@pytest.mark.parametrize("state", ["stored", "deleted", "unknown", "expired/revoked", "malformed"])
def test_error_that_describes_a_credential_stays_readable(state):
    text = f"The Music User Token is {state}. The password was refused."
    assert redaction.safe_text(ValueError(text)) == text


def test_registered_value_is_replaced_in_a_title():
    title = "A Cookie for Harbour/Lights"
    assert redaction.safe_text(title) == title
    with redaction.operation():
        redaction.register_secret("Harbour/Lights")
        for shown in (title, title.replace("/", r"\/"), title.replace("/", "%2F")):
            assert redaction.safe_text(shown) == f"A Cookie for {redaction.REDACTED}"


def test_redaction_is_idempotent():
    for text, _, _ in CASES.values():
        once = redaction.redact_text(text)
        assert redaction.redact_text(once) == once


def test_known_secret_is_redacted_in_every_form():
    redaction.register_secret(f"  {MUT}\n")
    encoded = redaction.quote(MUT, safe="")
    out = redaction.redact_text(f"a {MUT} b {encoded} c")
    assert out == f"a {redaction.REDACTED} b {redaction.REDACTED} c"


def test_known_secret_that_contains_another_leaves_nothing_behind():
    redaction.register_secret("SENTINEL-short")
    redaction.register_secret("SENTINEL-short-and-long")
    assert redaction.redact_text("SENTINEL-short-and-long") == redaction.REDACTED


@pytest.mark.parametrize(
    "spell",
    [
        lambda v: v.replace("/", "\\/"),
        lambda v: v.replace("/", "\\\\\\/"),
        lambda v: v.replace("+", "%2B"),
        lambda v: v.replace("=", "%3d").replace("S", "%53"),
        lambda v: v.replace("/", "\\/").replace("+", "%2b"),
    ],
    ids=["slash", "slash-twice", "percent", "percent-lower", "both"],
)
def test_known_value_is_replaced_whole_however_it_is_written(spell):
    redaction.register_secret(MUT)
    redaction.register_secret(MUT.split("/")[0])  # also when a part of it is known too
    out = redaction.redact_text(f"a%20\\b {spell(MUT)} é \\/ c")
    assert out == f"a%20\\b {redaction.REDACTED} é \\/ c"


def test_known_value_with_an_escape_of_its_own():
    redaction.register_secret("sentinel%2Fvalue/é")
    assert redaction.redact_text(r"<sentinel%2Fvalue\/é>") == f"<{redaction.REDACTED}>"


def test_escaped_text_is_unchanged_without_a_known_value():
    text = r"a%2Fb \/ c\\d %zz %"
    assert redaction.redact_text(text) == text
    redaction.register_secret(MUT)
    assert redaction.redact_text(text) == text


def test_token_from_the_environment_is_known(monkeypatch):
    monkeypatch.setenv("APPLEMUSIC_USER_TOKEN", MUT)
    assert MUT not in redaction.redact_text(f"value {MUT}")


def test_registry_ignores_unusable_values_and_stays_bounded(known):
    for value in (None, 12345678, "short", ""):
        redaction.register_secret(value)
    assert not known
    for i in range(redaction._MAX_KNOWN_SECRETS + 10):
        redaction.register_secret(f"sentinel-{i:04d}")
    assert len(known) == redaction._MAX_KNOWN_SECRETS


def test_stored_records_register_their_token(known):
    redaction.register_secret_blob(json.dumps({"music_user_token": MUT, "created": 1}))
    redaction.register_secret_blob("raw-sentinel-value")
    redaction.register_secret_blob(None)
    redaction.register_secret_blob("[1]")
    assert set(known) == {MUT, "raw-sentinel-value"}


@pytest.mark.parametrize("read_only", [False, True], ids=["written", "read"])
def test_auth_storage_registers_the_token(read_only, known):
    auth.save_user_token(MUT)
    if read_only:
        known.clear()
        assert auth.get_user_token() == MUT
    assert MUT not in redaction.redact_text(f"value {MUT}")


def test_home_and_user_name_outside_the_usual_places(monkeypatch):
    monkeypatch.setenv("HOME", "/srv/people/sentinel")
    monkeypatch.setenv("USERPROFILE", "/srv/people/sentinel")
    monkeypatch.setenv("USER", "sentinel")
    out = redaction.redact_text("a /srv/people/sentinel/x.json b /var/tmp/sentinel/y c")
    assert out == "a [PATH] b [PATH] c"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths")
def test_display_path_keeps_a_path_usable_without_naming_the_user(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/sentinel")
    assert redaction.display_path("/Users/sentinel/.config/x") == "~/.config/x"
    assert redaction.display_path("/opt/data/x") == "/opt/data/x"
    assert redaction.display_path("/Users/someone/x") == redaction.REDACTED_PATH


def test_safe_text_never_returns_what_it_could_not_check(monkeypatch):
    class Unprintable(Exception):
        def __str__(self):
            raise RuntimeError("SENTINEL")

    assert redaction.safe_text(ValueError("plain")) == "plain"
    assert redaction.safe_text(Unprintable()) == redaction.REDACTED
    assert redaction.safe_text("x" * (redaction.MAX_TEXT_LENGTH + 1)) == redaction.REDACTED
    with pytest.raises(TypeError):
        redaction.redact_text(b"bytes")


@pytest.mark.parametrize(
    "text",
    [
        "a=b;" * 24_000,
        "/a" * 49_000,
        "eyJ" * 33_000,
        "token " * 16_000,
        "- " * 49_000,
        "\\" * 99_000,
        "%41" * 33_000,
        "token" + " " * 99_000,
        "token: bearer\n" * 7_000,
        "token a1/" * 11_000,
    ],
    ids=[
        "pairs",
        "slashes",
        "jwt",
        "keys",
        "words",
        "backslashes",
        "escapes",
        "spaces",
        "schemes",
        "names",
    ],
)
def test_large_input_is_handled_quickly(text):
    for i in range(redaction._MAX_KNOWN_SECRETS):
        redaction.register_secret(f"A/sentinel+{i:04d}")
    start = time.perf_counter()
    redaction.redact_text(text)
    assert time.perf_counter() - start < 5


# --- the filter -------------------------------------------------------------


@pytest.mark.parametrize("level", LEVELS)
def test_message_arguments_are_redacted_at_every_level(level, log):
    logger, stream = log
    logger.log(level, "sent %s with %s", {"Cookie": "SENTINEL"}, JWT)
    logger.log(level, "in %(where)s", {"where": "/Users/sentinel/x"})
    out = stream.getvalue()
    assert out.count(logging.getLevelName(level)) == 2
    assert "SENTINEL" not in out and "eyJ" not in out and "sentinel" not in out


@pytest.mark.parametrize("level", LEVELS)
def test_exception_chain_and_stack_are_redacted_at_every_level(level, log):
    logger, stream = log
    redaction.register_secret(MUT)
    try:
        try:
            raise ValueError(f"cause {MUT}")
        except ValueError as cause:
            raise RuntimeError("Authorization: Bearer SENTINEL") from cause
    except RuntimeError:
        logger.log(level, "failed", exc_info=True, stack_info=True)
    out = stream.getvalue()
    assert "RuntimeError" in out and "ValueError" in out and "Stack" in out
    assert MUT not in out and "SENTINEL" not in out
    assert str(Path.home()) not in out


def test_extra_fields_are_redacted(log):
    logger, stream = log
    logger.handlers[-1].setFormatter(logging.Formatter("%(message)s %(request)s"))
    logger.warning("x", extra={"request": {"Cookie": "SENTINEL"}})
    assert "SENTINEL" not in stream.getvalue() and "Cookie" in stream.getvalue()


@pytest.mark.parametrize("level", LEVELS)
def test_nothing_is_written_when_redaction_fails(level, log, monkeypatch):
    logger, stream = log
    calls = []

    def broken(text, *, diagnostic=False):
        calls.append((text, diagnostic))
        raise RuntimeError("redaction unavailable")

    monkeypatch.setattr(redaction, "redact_text", broken)
    logger.log(level, "message")
    assert len(calls) == 1
    text, diagnostic = calls[0]
    assert text == "message"
    assert diagnostic is True
    assert stream.getvalue() == ""


def test_nothing_is_written_when_the_message_cannot_be_formatted(log, capsys):
    logger, stream = log
    logger.warning("%d", "SENTINEL")
    assert stream.getvalue() == ""
    assert "SENTINEL" not in capsys.readouterr().err


def test_every_module_logger_is_filtered():
    """A module added later can't log around the filter."""
    direct = [
        p.name
        for p in SRC.glob("**/*.py")
        if p.name != "redaction.py"
        and re.search(
            r"\bgetLogger\(|logging\.(debug|info|warning|error|critical|exception|log)\(",
            p.read_text(encoding="utf-8"),
        )
    ]
    assert direct == []
    names = ["amp_api", "audit_log", "auth", "browser", "safari_player", "track_cache"]
    for name in names:
        __import__(f"applemusic_mcp.{name}")
        filters = logging.getLogger(f"applemusic_mcp.{name}").filters
        assert sum(isinstance(f, redaction.RedactionFilter) for f in filters) == 1, name
    assert redaction.get_logger("applemusic_mcp.auth").filters == auth.logger.filters
