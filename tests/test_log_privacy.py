"""What the package may write to its audit log, stderr, stdout and error messages.

Every credential, name and path here is made up.
"""

import json
import os
import stat
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import responses

from applemusic_mcp import amp_api, audit_log, auth, redaction, safari_player, server

from .fake_keychain import sign_in
from .served import rows

# Taken at import, before the shared fixture replaces it.
_REAL_GET_PATH = audit_log.get_audit_log_path
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
JWT = "eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJzZW50aW5lbCJ9.c2VudGluZWwtc2lnbmF0dXJl"
SECRETS = ["SENTINEL", "eyJ", "sentineluser"]
NAMES = ["Secret Song", "Secret Artist", "Secret List"]
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


@pytest.fixture
def log_path(mock_audit_log_for_all_tests, monkeypatch):
    """The audit log of this test, with a fixed clock and names off."""
    monkeypatch.setattr(audit_log, "_now", lambda: NOW)
    monkeypatch.delenv(audit_log.NAMES_ENV, raising=False)
    return mock_audit_log_for_all_tests


def _copy(path: Path) -> Path:
    return path.with_suffix(".jsonl.1")


def _row(age_days: float = 0, **fields) -> str:
    when = (NOW - timedelta(days=age_days)).isoformat()
    return json.dumps({"timestamp": when, "action": "rating", "details": {}, **fields}) + "\n"


HISTORIC = _row(
    details={
        "tracks": ["Secret Song - Secret Artist", "1440857781"],
        "playlist": "Secret List",
        "playlist_id": "p.AbC123",
        "error": f"Cookie: SENTINEL {JWT} /Users/sentineluser/x",
        "authorization": "SENTINEL",
        "track_count": 2,
    },
    undo_info={"playlist_name": "Secret List"},
    surprise="Secret Song SENTINEL",
)


# --- audit log: content -----------------------------------------------------


def test_new_row_holds_action_outcome_counts_and_ids_only(log_path):
    audit_log.log_action(
        "add_to_playlist",
        {
            "playlist": "Secret List",
            "playlist_id": "p.AbC123",
            "tracks": ["Secret Song - Secret Artist", "catalog_id:1440857781"],
            "via": "api",
            "count": 2,
        },
        undo_info={"playlist_name": "Secret List", "library_ids": ["i.abc123"]},
    )
    assert json.loads(log_path.read_text()) == {
        "timestamp": "2026-06-15T12:00:00+00:00",
        "action": "add_to_playlist",
        "outcome": "ok",
        "details": {
            "playlist": "[hidden]",
            "playlist_id": "p.AbC123",
            "tracks": ["[hidden]", "catalog_id:1440857781"],
            "via": "api",
            "count": 2,
        },
        "undo_info": {"playlist_name": "[hidden]", "library_ids": ["i.abc123"]},
    }


@pytest.mark.parametrize(
    "key, value",
    [
        ("tracks", "1989"),
        # A name can have the shape of any ID.
        ("playlist", "2468135790"),
        ("track", "2468135790"),
        ("artist", "2468135790"),
        ("name", "0123456789012345"),
        ("old_name", "p.Abc1234567"),
        ("playlist_name", "2468135790"),
        ("source", "2468135790"),
        ("source", "library"),
        ("source", "Secret List"),
        ("via", "Secret Song"),
        ("playlist_id", "Secret List"),
        ("name", "love"),
        ("note", "p.Mix"),
        ("old_value", "Secret"),
        ("new_value", "Secret"),
    ],
)
def test_text_that_could_be_a_name_is_hidden(key, value, log_path):
    audit_log.log_action("rating", {key: value})
    assert audit_log.get_recent_entries()[0]["details"] == {key: audit_log.HIDDEN}


@pytest.mark.parametrize(
    "key, value",
    [
        ("type", "love"),
        ("new_value", "it"),
        ("preference", "storefront"),
        ("track", "catalog_id:1440857781"),
        ("persistent_id", "0123456789ABCDEF"),
        ("source", "deep_link"),
        ("removed", ["developer_token", "config.json"]),
        ("shuffle", True),
        ("volume", 50),
        ("nested", {"count": 1}),
    ],
)
def test_fixed_words_ids_and_numbers_are_kept(key, value, log_path):
    audit_log.log_action("rating", {key: value})
    assert audit_log.get_recent_entries()[0]["details"] == {key: value}


def test_unusual_values_and_keys(log_path):
    audit_log.log_action("Secret Song!", {"Secret Song": 1, 5: 1, "x": Path("Secret Song")})
    audit_log.log_action("rating", "Secret Song")
    text = log_path.read_text()
    assert "Secret" not in text
    assert [e["action"] for e in audit_log.get_recent_entries()] == ["rating", "unknown"]


@pytest.mark.parametrize(
    "details, outcome",
    [({}, "ok"), ({"failed": ["x"]}, "partial"), ({"error": "x", "failed": []}, "error")],
)
def test_outcome(details, outcome, log_path):
    audit_log.log_action("rating", details)
    entry = audit_log.get_recent_entries()[0]
    assert entry["outcome"] == outcome
    shown = audit_log.format_entries_for_display([entry])
    assert (f"outcome: {outcome}" in shown) is (outcome != "ok")


@pytest.mark.parametrize("names", [False, True])
def test_historic_row_is_shown_under_the_current_policy(names, log_path, monkeypatch):
    log_path.write_text(HISTORIC)
    if names:
        monkeypatch.setenv(audit_log.NAMES_ENV, "1")

    entry = audit_log.get_recent_entries()[0]
    view = json.dumps(entry) + server.config(action="audit-log")

    assert not [s for s in SECRETS if s in view]
    assert [n for n in NAMES if n in view] == (NAMES if names else [])
    assert entry["details"]["track_count"] == 2
    assert entry["details"]["playlist_id"] == "p.AbC123"
    assert "surprise" not in entry
    assert log_path.read_text() == HISTORIC  # filtered when read, not migrated


def test_names_opt_in_never_stores_a_secret(log_path, monkeypatch):
    monkeypatch.setenv(audit_log.NAMES_ENV, "true")
    audit_log.log_action("rating", json.loads(HISTORIC)["details"])
    text = log_path.read_text()
    assert "Secret Song - Secret Artist" in text and "Secret List" in text
    assert not [s for s in SECRETS if s in text]


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe"])
def test_names_stay_off_unless_clearly_enabled(value, log_path, monkeypatch):
    monkeypatch.setenv(audit_log.NAMES_ENV, value)
    audit_log.log_action("rating", {"track": "Secret Song"})
    assert "Secret" not in log_path.read_text()


@pytest.mark.parametrize("names", ["0", "1"])
def test_no_row_is_written_or_shown_when_redaction_fails(names, log_path, monkeypatch, caplog):
    monkeypatch.setenv(audit_log.NAMES_ENV, names)
    log_path.write_text(HISTORIC)

    def broken(text):
        raise RuntimeError("SENTINEL")

    monkeypatch.setattr(redaction, "redact_text", broken)
    audit_log.log_action("rating", {"track": "Secret Song"})
    assert log_path.read_text() == HISTORIC
    assert audit_log.get_recent_entries() == []
    assert caplog.text == ""


def test_view_counts_hidden_tracks_and_accepts_a_plain_count(log_path):
    audit_log.log_action("add_to_library", {"tracks": ["Secret Song"] * 7})
    audit_log.log_action("remove_from_playlist", {"playlist": "Secret List", "tracks": 3})
    out = server.config(action="audit-log")
    assert "ADD TO LIBRARY: 7 track(s)" in out
    assert "REMOVE FROM PLAYLIST '[hidden]': 3 track(s)" in out
    assert "Secret" not in out


# --- audit log: retention, size, deletion -----------------------------------


@pytest.mark.parametrize("trigger", ["read", "write"])
def test_retention_covers_both_files_on_read_and_write(trigger, log_path):
    kept, expired = _row(29.9, n=1), _row(30.1, n=2)
    undated = json.dumps({"action": "rating", "details": {}}) + "\n"
    log_path.write_text(expired + kept + undated)
    _copy(log_path).write_text(expired + kept)

    if trigger == "read":
        assert len(audit_log.get_recent_entries()) == 1
        assert log_path.read_text() == kept
    else:
        audit_log.log_action("rating", {})
        assert log_path.read_text().startswith(kept)
        assert len(log_path.read_text().splitlines()) == 2
    assert _copy(log_path).read_text() == kept


def test_retention_boundary_is_thirty_days(log_path):
    log_path.write_text(_row(30))
    assert len(audit_log.get_recent_entries()) == 1


def test_file_with_only_expired_rows_is_removed(log_path):
    log_path.write_text(_row(31))
    _copy(log_path).write_text(_row(60))
    assert audit_log.get_recent_entries() == []
    assert not log_path.exists() and not _copy(log_path).exists()


def test_row_ages_out_as_the_clock_moves(log_path, monkeypatch):
    audit_log.log_action("rating", {})
    assert len(audit_log.get_recent_entries()) == 1
    monkeypatch.setattr(audit_log, "_now", lambda: NOW + timedelta(days=31))
    assert audit_log.get_recent_entries() == []


@pytest.mark.parametrize(
    "stamp, shown",
    [
        ("2026-06-15T11:00:00Z", 1),
        ("2026-06-15T11:00:00", 1),
        ("2026-05-16T13:30:00+02:00", 0),
        ("yesterday", 0),
        (5, 0),
    ],
)
def test_timestamps_are_compared_in_utc(stamp, shown, log_path):
    log_path.write_text(json.dumps({"timestamp": stamp, "action": "a", "details": {}}) + "\n")
    assert len(audit_log.get_recent_entries()) == shown


def test_expired_rows_stay_hidden_when_the_file_cannot_be_rewritten(log_path, monkeypatch, caplog):
    log_path.write_text(_row(31) + _row(1))

    def denied(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(audit_log.os, "replace", denied)
    assert len(audit_log.get_recent_entries()) == 1
    assert "Failed to apply audit log retention" in caplog.text
    assert not log_path.with_suffix(".jsonl.tmp").exists()


def test_leftover_temporary_file_is_removed(log_path):
    temp = log_path.with_suffix(".jsonl.tmp")
    temp.write_text(_row(60))
    audit_log.log_action("rating", {})
    assert not temp.exists()


def test_size_never_exceeds_the_limit_in_either_file(log_path, monkeypatch):
    monkeypatch.setattr(audit_log, "MAX_LOG_SIZE", 1000)
    for i in range(40):
        audit_log.log_action("rating", {"index": i})
        assert log_path.stat().st_size <= 1000
    assert 0 < _copy(log_path).stat().st_size <= 1000
    files = {p.name for p in log_path.parent.iterdir()}
    assert files == {"audit_log.jsonl", "audit_log.jsonl.1", "audit_log.lock"}
    assert audit_log.get_recent_entries()[0]["details"] == {"index": 39}


def test_oversized_copy_is_trimmed_to_its_newest_rows(log_path, monkeypatch):
    monkeypatch.setattr(audit_log, "MAX_LOG_SIZE", 1000)
    rows = [_row(20 - i, n=i) for i in range(20)]
    _copy(log_path).write_text("".join(rows))
    audit_log.log_action("rating", {})
    left = _copy(log_path).read_text()
    assert len(left) <= 1000 and left.endswith(rows[-1])


def test_row_larger_than_the_limit_is_reduced_or_left_out(log_path, monkeypatch, caplog):
    monkeypatch.setattr(audit_log, "MAX_LOG_SIZE", 300)
    audit_log.log_action("rating", {"counts": list(range(500))}, undo_info={"tracks": 1})
    entry = json.loads(log_path.read_text())
    assert entry["details"] == {"truncated": True} and "undo_info" not in entry

    monkeypatch.setattr(audit_log, "MAX_LOG_SIZE", 10)
    log_path.unlink()
    audit_log.log_action("rating", {})
    assert not log_path.exists()
    assert "Audit log entry not written" in caplog.text


def test_concurrent_writers_lose_nothing(log_path):
    threads = [
        threading.Thread(target=lambda: [audit_log.log_action("rating", {}) for _ in range(10)])
        for _ in range(5)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(audit_log.get_recent_entries(limit=100)) == 50


@pytest.mark.usefixtures("upstream_bodies")
def test_clear_removes_every_file(log_path):
    for path in (log_path, _copy(log_path), log_path.with_suffix(".jsonl.tmp")):
        path.write_text(HISTORIC)
    assert audit_log.clear_audit_log() is True
    left = [p for p in log_path.parent.iterdir() if p.stat().st_size]
    assert left == []


@pytest.mark.parametrize("stuck", ["audit_log.jsonl", "audit_log.jsonl.1"])
@pytest.mark.usefixtures("upstream_bodies")
def test_clear_reports_a_file_it_could_not_delete(stuck, log_path, monkeypatch):
    log_path.write_text(HISTORIC)
    _copy(log_path).write_text(HISTORIC)
    real_unlink = os.unlink

    def unlink(path, *, dir_fd=None):
        if path == stuck:
            raise PermissionError("denied")
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(audit_log.os, "unlink", unlink)
    assert audit_log.clear_audit_log() is False
    remaining = {p.name for p in log_path.parent.iterdir() if p.suffix != ".lock"}
    assert remaining == {stuck}
    assert "Failed to clear" in server.config(action="clear-audit-log")


@pytest.mark.usefixtures("upstream_bodies")
def test_clear_when_the_directory_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_log, "get_audit_log_path", lambda: tmp_path / "no" / "a.jsonl")
    assert audit_log.clear_audit_log() is True


@pytest.mark.usefixtures("upstream_bodies")
def test_clear_when_the_lock_cannot_be_opened(log_path):
    log_path.with_suffix(".lock").mkdir()
    assert audit_log.clear_audit_log() is False


# --- audit log: permissions -------------------------------------------------


@pytest.fixture
def open_umask():
    old = os.umask(0)
    yield
    os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix_only
def test_files_are_private_from_creation(tmp_path, monkeypatch, open_umask):
    # The module's own path function, not the one the shared fixture installs.
    monkeypatch.setenv("APPLEMUSIC_CACHE_DIR", str(tmp_path / "new" / "cache"))
    monkeypatch.setattr(audit_log, "get_audit_log_path", _REAL_GET_PATH)
    monkeypatch.setattr(audit_log, "MAX_LOG_SIZE", 400)
    created = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, **kwargs):
        fd = real_open(path, flags, mode, **kwargs)
        if flags & os.O_CREAT:  # folders on the way are opened too, and made by mkdir
            created.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(audit_log.os, "open", recording_open)
    for _ in range(8):
        audit_log.log_action("rating", {})
    path = audit_log.get_audit_log_path()
    assert _mode(path.parent) == 0o700
    assert _mode(path) == _mode(_copy(path)) == 0o600
    assert set(created) == {0o600}


@posix_only
@pytest.mark.parametrize("trigger", ["read", "write"])
def test_existing_files_and_directory_are_made_private(trigger, log_path, open_umask):
    log_path.write_text(_row(31) + _row(1))
    _copy(log_path).write_text(_row(1))
    log_path.parent.chmod(0o755)
    if trigger == "read":
        audit_log.get_recent_entries()
    else:
        audit_log.log_action("rating", {})
    assert _mode(log_path.parent) == 0o700
    assert _mode(log_path) == _mode(_copy(log_path)) == 0o600


@posix_only
def test_directory_owned_by_someone_else_is_not_used(log_path, monkeypatch, caplog):
    """The log is skipped, with a warning, and the caller goes on."""
    other_user = os.geteuid() + 1
    monkeypatch.setattr(audit_log.os, "geteuid", lambda: other_user)
    audit_log.log_action("rating", {})
    assert not log_path.exists()
    assert "Failed to write audit log" in caplog.text
    assert "belongs to another user" in caplog.text


def test_numeric_names_are_hidden_in_lists_and_old_rows(log_path):
    log_path.write_text(_row(details={"playlist": "2468135790", "tracks": ["1357924680"]}))
    audit_log.log_action("add_to_playlist", {"tracks": ["1357924680", "1357924681"]})
    new, old = audit_log.get_recent_entries()
    assert new["details"] == {"tracks": [audit_log.HIDDEN] * 2}
    assert old["details"] == {"playlist": audit_log.HIDDEN, "tracks": [audit_log.HIDDEN]}
    assert "2 track(s)" in server.config(action="audit-log")


def test_numeric_names_are_kept_with_the_opt_in(log_path, monkeypatch):
    monkeypatch.setenv(audit_log.NAMES_ENV, "1")
    audit_log.log_action("rating", {"track": "2468135790"})
    assert audit_log.get_recent_entries()[0]["details"] == {"track": "2468135790"}


# --- Apple errors -----------------------------------------------------------


@pytest.fixture
def fake_auth(monkeypatch):
    """No refusal of the web route, so a request gets as far as the mocked endpoint."""
    monkeypatch.setattr(amp_api, "_headers", lambda: {})  # the web route is not used


def _delete_answers(body, status=500):
    responses.add(
        responses.DELETE, f"{amp_api.AMP}/me/library/playlists/p.x", body=body, status=status
    )
    return amp_api.delete_playlist("p.x")


@pytest.mark.usefixtures("fake_auth")
@responses.activate
@pytest.mark.usefixtures("upstream_bodies")
def test_apple_error_reports_only_the_allowed_fields(caplog):
    body = {
        "errors": [
            {
                "id": "ABCDEF1234567890",
                "code": "50001",
                "title": "Upstream Service Error",
                "detail": f"Secret Song {JWT}",
                "source": {"parameter": "SENTINEL"},
            }
        ],
        "headers": {"Cookie": "SENTINEL"},
    }
    ok, msg = _delete_answers(json.dumps(body))
    assert not ok
    assert msg == "status 500: Apple code 50001, Upstream Service Error, id ABCDEF1234567890"
    assert "delete_playlist: HTTP 500 at 20" in caplog.text and " ms, Apple code" in caplog.text
    assert not [s for s in [*SECRETS, *NAMES] if s in caplog.text + msg]


@pytest.mark.usefixtures("fake_auth")
@responses.activate
@pytest.mark.parametrize(
    "error",
    [
        {"title": JWT, "code": "SENTINEL", "id": "x SENTINEL"},
        {"title": "token: SENTINEL", "code": True, "id": 5},
        {"title": ["SENTINEL"], "code": {"a": "SENTINEL"}},
        {"title": "x" * 101},
        "SENTINEL",
        None,
    ],
)
@pytest.mark.usefixtures("upstream_bodies")
def test_apple_error_fields_with_another_shape_are_left_out(error, caplog):
    ok, msg = _delete_answers(json.dumps({"errors": [error]}))
    assert msg == "status 500"
    assert "(no usable error details)" in caplog.text
    assert not [s for s in SECRETS if s in caplog.text]


@pytest.mark.usefixtures("fake_auth")
@responses.activate
@pytest.mark.parametrize(
    "body",
    ["<html>SENTINEL</html>", '{"errors": [{"title": "SENT', "[]", '{"errors": []}', "[" * 5000],
    ids=["html", "truncated", "list", "no-errors", "deep-nesting"],
)
@pytest.mark.usefixtures("upstream_bodies")
def test_malformed_apple_error_falls_back_to_the_status(body, caplog):
    ok, msg = _delete_answers(body)
    assert not ok and msg == "status 500"
    assert "SENT" not in caplog.text and "HTTP 500" in caplog.text


@pytest.mark.usefixtures("fake_auth")
@responses.activate
@pytest.mark.parametrize("reason", ["Unable to set parent", "Unable to update tracks"])
@pytest.mark.usefixtures("upstream_bodies")
def test_conditions_the_server_recognises_are_still_reported(reason):
    body = json.dumps({"errors": [{"title": "Error", "detail": f"{reason}: Secret Song"}]})
    ok, msg = _delete_answers(body)
    assert reason in msg and "Secret" not in msg


@pytest.mark.usefixtures("fake_auth")
@responses.activate
@pytest.mark.usefixtures("upstream_bodies")
def test_request_exception_is_redacted_in_the_response():
    error = requests.exceptions.InvalidHeader(f"Invalid header value 'SENTINEL {JWT}\\n'")
    responses.add(responses.DELETE, f"{amp_api.AMP}/me/library/playlists/p.x", body=error)
    ok, msg = amp_api.delete_playlist("p.x")
    assert not ok and msg.startswith("Invalid header value")
    assert not [s for s in SECRETS if s in msg]


# --- server responses -------------------------------------------------------

TOKEN = "MadeUpMusicTokenWithoutAnyLabel"


@pytest.fixture
def library_api(monkeypatch, fake_auth):
    """Library search on the web API, with a saved token that has no known shape."""
    sign_in(user_token=TOKEN)
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server, "_engine", lambda: "api")
    # The tests call functions inside a tool, after the point where a request has read
    # the token. test_operation_secrets.py goes through the tool and a real read.
    with redaction.operation():
        auth.get_user_token()
        yield


@responses.activate
def test_library_search_transport_error_is_redacted(library_api):
    error = requests.exceptions.ConnectionError(
        f"refused by host, sent {TOKEN} /Users/sentineluser/x"
    )
    responses.add(responses.GET, f"{server.BASE_URL}/me/library/search", body=error)
    msg = server.library(action="search", query="x")
    assert msg == "API Error: refused by host, sent [REDACTED] [PATH]"


def test_library_search_setup_error_is_redacted(library_api, monkeypatch):
    def fail():
        raise ValueError(f"cannot use {TOKEN}")

    monkeypatch.setattr(server, "get_headers", fail)
    assert server.library(action="search", query="x") == "cannot use [REDACTED]"


@responses.activate
def test_library_search_applescript_error_is_redacted(library_api, monkeypatch):
    monkeypatch.setattr(server, "_engine", lambda: "native")
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    failure = (False, [], 0, f"error -1728 {TOKEN}")
    monkeypatch.setattr(server.asc, "search_library_page", lambda *a, **k: failure, raising=False)
    responses.add(responses.GET, f"{server.BASE_URL}/me/library/search", status=503)
    msg = server.library(action="search", query="x")
    assert "503" in msg and "AppleScript also failed: error -1728 [REDACTED]" in msg


@pytest.fixture
def play_api(library_api, monkeypatch):
    """Playback that finds nothing in the library, so it has to ask the catalog."""
    monkeypatch.setattr(server, "_engine", lambda: "native")
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server.asc, "search_library", lambda *a, **k: (True, []), raising=False)


@pytest.mark.parametrize(
    "call, error, prefix",
    [
        (
            lambda: server.config(action="list-storefronts"),
            requests.exceptions.ConnectionError,
            "Error listing storefronts: ",
        ),
        (
            lambda: server.config(action="status"),
            requests.exceptions.ConnectionError,
            "API Connection: ERROR. ",
        ),
        (
            lambda: server._playback_play(album="x"),
            requests.exceptions.ConnectionError,
            "API Error searching catalog: ",
        ),
        (lambda: server._playback_play(album="x"), ValueError, "Error: "),
        (
            lambda: server._playback_play(track="1440857781"),
            requests.exceptions.ConnectionError,
            "Error looking up catalog ID 1440857781: ",
        ),
        (lambda: server._playback_play(track="1440857781"), ValueError, "Error: "),
        (
            lambda: server._playback_play(track="1440857781"),
            RuntimeError,
            "Error looking up catalog ID 1440857781: ",
        ),
    ],
    ids=[
        "storefronts",
        "status",
        "album-request",
        "album-setup",
        "id-request",
        "id-setup",
        "id-other",
    ],
)
def test_failed_request_keeps_the_cause_without_the_token(
    call, error, prefix, play_api, monkeypatch
):
    def fail(*args, **kwargs):
        raise error(f"[Errno 61] refused, sent {TOKEN} /Users/sentineluser/x")

    monkeypatch.setattr(server.apple_api, "get", fail)
    text = call()
    assert f"{prefix}[Errno 61] refused, sent [REDACTED] [PATH]" in text
    assert TOKEN not in text and "sentineluser" not in text


@pytest.mark.parametrize("target", ["album", "track"])
@pytest.mark.parametrize("error", [requests.exceptions.InvalidHeader, RuntimeError])
@responses.activate
def test_failed_add_before_play_keeps_the_cause_without_the_token(
    error, target, play_api, monkeypatch
):
    def fail(*args, **kwargs):
        raise error(f"cannot send {TOKEN} /Users/sentineluser/x")

    item = {"id": "1440857781", "attributes": {"name": "x", "artistName": "y"}}
    base = f"{server.BASE_URL}/catalog/{server.get_storefront()}"
    responses.get(f"{base}/search", json={"results": {"albums": {"data": [item]}}})
    responses.get(f"{base}/songs/1440857781", json={"data": [item]})
    monkeypatch.setattr(server.apple_api, "post", fail)
    wanted = {"album": "x"} if target == "album" else {"track": "1440857781"}
    msg = server._playback_play(**wanted, add_to_library=True)
    assert msg == "[Catalog] Failed to add: cannot send [REDACTED] [PATH]"


FAILURE = f"[Errno 61] refused, sent {TOKEN} /Users/sentineluser/x"
SAFE_FAILURE = "[Errno 61] refused, sent [REDACTED] [PATH]"


def _raise(error):
    def fail(*args, **kwargs):
        raise error

    return fail


@pytest.mark.parametrize(
    "call",
    [
        lambda: server._playlist_list(),
        lambda: server._playlist_tracks("p.abc123"),
        lambda: server._playlist_create("x"),
        lambda: server._playlist_copy("p.abc123", "x"),
        lambda: server.library(action="recently_played"),
        lambda: server.library(action="recently_added"),
        lambda: server.library(action="browse", item_type="albums"),
        lambda: server.library(action="replay"),
        lambda: server.library(action="replay", replay_action="add"),
        lambda: server._catalog_search("x"),
        lambda: server.catalog(action="resolve_isrc", isrcs="USABC1234567"),
        lambda: server.catalog(action="album_tracks", album="1440857781"),
        lambda: server.catalog(action="album_details", album="1440857781"),
        lambda: server.catalog(action="song_details", song_id="1440857781"),
        lambda: server.catalog(action="artist_details", artist="x"),
        lambda: server.catalog(action="genres"),
        lambda: server.catalog(action="suggestions", term="x"),
        lambda: server.discover(action="recommendations"),
        lambda: server.discover(action="heavy_rotation"),
        lambda: server.discover(action="personal_station"),
        lambda: server.discover(action="charts"),
        lambda: server.discover(action="top_songs", artist="x"),
        lambda: server.discover(action="similar_artists", artist="x"),
        lambda: server.discover(action="song_station", song_id="1440857781"),
    ],
)
@pytest.mark.usefixtures("upstream_bodies")
def test_setup_error_keeps_the_cause_without_the_token(call, library_api, monkeypatch):
    fail = _raise(ValueError(FAILURE))
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
    monkeypatch.setattr(server, "_replay_from_music_app", lambda: False)
    monkeypatch.setattr(server, "get_headers", fail)
    monkeypatch.setattr(server.amp_api, "replay_periods", fail)
    assert call() == SAFE_FAILURE


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError(FAILURE),
        requests.exceptions.ConnectionError(f"CERTIFICATE_VERIFY_FAILED {FAILURE}"),
    ],
    ids=["other", "never-sent"],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda: server.library(action="add", track="1440857781"),
        lambda: server.library(action="add", album="1440857781"),
        lambda: server.library(action="rate", rate_action="love", track="1440857781"),
        lambda: server._playback_play(track="x", add_to_library=True),
    ],
    ids=["add-song", "add-album", "rate", "play-by-name"],
)
@pytest.mark.usefixtures("upstream_bodies")
def test_failed_library_write_keeps_the_cause_without_the_token(call, error, play_api, monkeypatch):
    song = {"id": "1440857781", "attributes": {"name": "x", "artistName": "y"}}
    monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
    monkeypatch.setattr(server, "_search_catalog_songs", lambda *a, **k: [song])
    monkeypatch.setattr(server.asc, "play_track", lambda *a, **k: (False, "x"), raising=False)
    monkeypatch.setattr(server.apple_api, "post", _raise(error))
    monkeypatch.setattr(server.apple_api, "put", _raise(error))
    text = call()
    assert SAFE_FAILURE in text
    assert TOKEN not in text and "sentineluser" not in text


def test_failed_replay_add_keeps_the_cause_without_the_token(library_api, monkeypatch):
    period = {"name": "2026", "playlist_id": "pl.x"}
    monkeypatch.setattr(server, "_replay_from_music_app", lambda: False)
    monkeypatch.setattr(server, "_replay_ids_in_library", set)
    monkeypatch.setattr(server.amp_api, "replay_periods", lambda: [period])
    error = requests.exceptions.ConnectionError(FAILURE)
    monkeypatch.setattr(server.apple_api, "post", _raise(error))
    text = server.library(action="replay", replay_action="add")
    assert text == f"Error adding Replay playlists: {SAFE_FAILURE}"


def test_failed_signin_keeps_the_cause_without_the_token(with_key, monkeypatch):
    # The sign-in page's token, which is not in the keychain yet.
    from applemusic_mcp import sign_in as page

    listener = page._Listener()
    try:
        listener.submit(TOKEN, 0)
        monkeypatch.setattr(
            server.requests.Session, "request", _raise(requests.exceptions.ConnectionError(FAILURE))
        )
        with pytest.raises(page.SignInIncomplete) as stopped:
            page._get_and_save_token(listener)
    finally:
        listener.server_close()
    assert SAFE_FAILURE in str(stopped.value)
    assert TOKEN not in str(stopped.value) and "sentineluser" not in str(stopped.value)


@pytest.mark.parametrize("engine", ["safari", "chrome"])
def test_assistant_signin_never_reaches_a_browser(engine, library_api, monkeypatch):
    from applemusic_mcp import browser, safari

    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", engine == "safari")
    monkeypatch.setattr(safari, "media_user_token", _raise(RuntimeError(FAILURE)))
    monkeypatch.setattr(browser, "is_available", lambda: False)
    monkeypatch.setattr(browser, "signin_interactive", _raise(RuntimeError(FAILURE)))
    text = server.config(action="signin")
    assert "`applemusic-mcp-secure login`" in text and "Nothing was changed" in text
    assert "refused, sent" not in text


def test_failed_playlist_write_keeps_the_cause_without_the_token(library_api):
    playlist = SimpleNamespace(
        label="x",
        adds_to_library_first=False,
        find=lambda *a: (SimpleNamespace(label="x"), "", ""),
        remember=lambda song: None,
        write=_raise(ValueError(FAILURE)),
    )
    wanted = [server.ResolvedInput(input_type=server.InputType.NAME, value="x")]
    report = server._add_songs(playlist, wanted, allow_duplicates=True, auto_add=False)
    assert report.error == f"Error: {SAFE_FAILURE}"


def test_api_error_helper_is_redacted(library_api):
    error = requests.exceptions.ConnectionError(f"[Errno 61] refused, sent {TOKEN}")
    assert server._api_error(error) == "API Error: [Errno 61] refused, sent [REDACTED]"


@pytest.fixture
def user_cache(tmp_path, monkeypatch):
    """The real cache location, below a directory that carries a user name."""
    cache = tmp_path / "Users" / "sentineluser" / "cache"
    monkeypatch.setenv("APPLEMUSIC_CACHE_DIR", str(cache))
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(cache.parent / "home"))
    monkeypatch.setattr(audit_log, "get_audit_log_path", _REAL_GET_PATH)
    track_cache = SimpleNamespace(_cache={}, cache_file=cache / "track_cache.json")
    monkeypatch.setattr(server, "get_track_cache", lambda: track_cache)
    return cache


def test_config_info_shows_locations_without_the_user_name(user_cache):
    text = server.config(action="info")
    assert "sentineluser" not in text
    for name in ("audit_log.jsonl", "track_cache.json"):
        assert f"[PATH]{os.sep}{name}" in text


@pytest.mark.parametrize("action", ["info", "audit-log"])
def test_config_io_error_does_not_show_the_user_name(action, user_cache):
    user_cache.parent.mkdir(parents=True)
    user_cache.touch()  # a file where the directory should be
    msg = server.config(action=action)
    assert msg.startswith("Error: ")
    assert "a part of a storage path is a link or not a folder" in msg
    assert "sentineluser" not in msg


# --- other engines ----------------------------------------------------------


def test_safari_failure_is_redacted(monkeypatch):
    leak = f"execution error: media-user-token=SENTINEL {JWT}"
    monkeypatch.setattr(safari_player, "run_applescript", lambda *a, **k: (False, leak))
    monkeypatch.setattr(safari_player.platform, "system", lambda: "Darwin")
    ok, msg = safari_player.reveal_url("https://music.apple.com/us/album/x/1")
    assert not ok and not [s for s in SECRETS if s in msg]


# --- stdio protocol ---------------------------------------------------------

_SERVER = """
import logging
from types import SimpleNamespace
from applemusic_mcp import amp_api, audit_log, redaction, server

logging.getLogger().setLevel(logging.DEBUG)
log = redaction.get_logger("applemusic_mcp.stdio")
for level in range(logging.DEBUG, logging.CRITICAL + 1, 10):
    log.log(level, "marker-%s Cookie: %s", level, "SENTINEL")
try:
    raise RuntimeError("Authorization: Bearer SENTINEL")
except RuntimeError:
    log.exception("marker-traceback")
amp_api._err(SimpleNamespace(text="SENTINEL", status_code=500), "marker-api")
audit_log.log_action("rating", {"track": "Secret Song"})
server.main()
"""


def test_stdout_carries_only_the_protocol(tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("APPLEMUSIC_", "TEST_", "FASTMCP_"))
    }
    env |= {"APPLEMUSIC_MCP_HOME": str(tmp_path)}
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "config", "arguments": {"action": "audit-log"}},
        },
    ]
    proc = subprocess.Popen(
        [sys.executable, "-c", _SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "stderr").open("wb"),
        env=env,
        cwd=tmp_path,
    )
    killer = threading.Timer(60, proc.kill)
    killer.start()
    try:
        lines = []
        for message in messages:
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            proc.stdin.flush()
            if "id" in message:  # wait for the answer before closing stdin
                lines.append(proc.stdout.readline())
        proc.stdin.close()
        lines += proc.stdout.readlines()
        proc.wait()
    finally:
        killer.cancel()
        proc.kill()

    answers = [json.loads(line) for line in lines]
    assert {a.get("id") for a in answers} >= {1, 2}
    assert all(a["jsonrpc"] == "2.0" for a in answers)
    err = (tmp_path / "stderr").read_text(encoding="utf-8")
    for marker in ("marker-10", "marker-50", "marker-traceback", "marker-api"):
        assert marker in err
    seen = err + b"".join(lines).decode()
    assert "SENTINEL" not in seen and "Secret Song" not in seen
    (audit,) = [a["result"]["content"][0]["text"] for a in answers if a.get("id") == 2]
    assert [row["action"] for row in rows(audit)] == ["rating"]
