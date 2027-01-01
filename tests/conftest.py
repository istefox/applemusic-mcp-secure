"""Shared test fixtures."""

import ipaddress
import os
import socket
import subprocess
from collections.abc import Iterator, Mapping
from unittest.mock import Mock, patch

import pytest
import requests

from .fake_keychain import FakeKeychain

_real_popen_init = subprocess.Popen.__init__
_real_socket_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0"}


def _resolves_locally(host):
    """True when ``getaddrinfo`` answers without asking a name server: no host,
    a local name, or a numeric address."""
    if isinstance(host, (bytes, bytearray)):
        host = host.decode("ascii", "replace")
    if not host or host in _LOCAL_HOSTS:
        return True
    try:
        ipaddress.ip_address(host)  # a scope (fe80::1%en0) is valid on IPv6 only
    except ValueError:
        return False
    return True


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    """With ``AM009_REVERSE=1``, run the selected tests in reverse. A test that needs what
    another one left behind then fails. Which tests run does not change."""
    if os.environ.get("AM009_REVERSE") == "1":
        items.reverse()


def live_gate_set():
    return bool(os.environ.get("TEST_API") or os.environ.get("TEST_UI"))


@pytest.fixture(autouse=True)
def _reset_throttle_state():
    """The 429 marker is module-level process state (it has to be — it outlives a
    single call). Clear it between tests so a throttle asserted in one test can't
    make the next one's genuine "not found" report as rate-limited."""
    from applemusic_mcp import amp_api

    amp_api.reset_throttle_state()
    yield
    amp_api.reset_throttle_state()


@pytest.fixture(autouse=True)
def _no_real_macos_permission_reads(request, monkeypatch):
    """status reads TCC and may start System Events: never on the dev Mac in a
    unit test. test_macperms fakes what it needs itself."""
    from applemusic_mcp import macperms

    if request.module.__name__.endswith("test_macperms"):
        return
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        return  # live gates read the real permissions

    monkeypatch.setattr(macperms, "automation", lambda bundle_id: macperms.ALLOWED)
    monkeypatch.setattr(macperms, "accessibility", lambda: True)
    monkeypatch.setattr(macperms, "_start_hidden", lambda bundle_id: None)


@pytest.fixture(autouse=True)
def _block_external_network(request):
    """Hard guarantee: no test outside the explicit live gates (`ui` / `ui_live`)
    may open a real external socket or look up an external name. Apple's API is
    external, so this proves the mocked suite never touches the real account — a
    stray un-mocked amp-api call raises instead of silently hammering the library.
    Localhost and numeric addresses still resolve, and localhost connections are
    allowed (the auth server tests bind a real loopback socket)."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        yield
        return

    def _guard(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOCAL_HOSTS:
            raise RuntimeError(
                f"Blocked a real network connection to {host!r} in a non-live test "
                "— mock the boundary (responses / monkeypatch). Real API calls only "
                "belong in the TEST_API / TEST_UI live gates."
            )
        return _real_socket_connect(self, address, *args, **kwargs)

    def _lookup_guard(host, *args, **kwargs):
        if not _resolves_locally(host):
            raise RuntimeError(
                f"Blocked a real name lookup of {host!r} in a non-live test "
                "— mock the boundary (responses / monkeypatch). Real API calls only "
                "belong in the TEST_API / TEST_UI live gates."
            )
        return _real_getaddrinfo(host, *args, **kwargs)

    with (
        patch.object(socket.socket, "connect", _guard),
        patch.object(socket, "getaddrinfo", _lookup_guard),
    ):
        yield


@pytest.fixture
def api_unreachable(monkeypatch):
    """Every API read fails the way it does offline."""
    from applemusic_mcp import apple_api

    def _offline(url, *args, **kwargs):
        raise requests.ConnectionError(f"offline test: {url}")

    monkeypatch.setattr(requests, "get", _offline)
    monkeypatch.setattr(apple_api, "get", _offline)


@pytest.fixture(autouse=True)
def _unrestricted_level(monkeypatch):
    """Give the tests of the dormant upstream code the routes that code needs.

    No startup setting can produce this record (test_access_boundaries proves it):
    it is built by hand, here only, so the code kept for upstream compatibility
    stays tested. For the same reason the modules send through the plain library,
    where these tests put their fakes, and not through ``transport``.

    So these tests say nothing about what production may reach. Tests about that
    take ``production_level``, which undoes all of it. It also keeps a level
    exported in the developer's shell out of the suite."""
    from applemusic_mcp import amp_api, apple_api, capabilities, paths, policy, server

    monkeypatch.delenv("APPLEMUSIC_LEVEL", raising=False)
    monkeypatch.delenv("APPLEMUSIC_ALLOW_UI", raising=False)
    monkeypatch.delenv("APPLEMUSIC_USER_TOKEN", raising=False)
    record = capabilities.Level(
        "full", network=True, web=True, ui=True, explicit=False, account=True
    )
    monkeypatch.setattr(capabilities, "_frozen", record)
    monkeypatch.setattr(policy, "_confirmed_writes", False)  # also undoes what a test sets
    monkeypatch.setattr(paths, "_pinned", None)
    for module in (server, amp_api, apple_api):
        monkeypatch.setattr(module, "requests", requests)
    # The keychain of a test starts empty; its fakes stand for a full set.
    monkeypatch.setattr(server, "official_tier", lambda: 2)
    # ``server.main`` and the guard tests wrap these for the whole process.
    monkeypatch.setattr(requests.Session, "request", requests.Session.request)
    monkeypatch.setattr(requests.Session, "send", requests.Session.send)


@pytest.fixture
def production_level(_unrestricted_level, monkeypatch):
    """Run the test on the real startup path instead of the hand-built record.

    Returns a function that starts "a new process" with a level: it freezes the
    settings again, through the same call the server makes."""
    from applemusic_mcp import amp_api, apple_api, auth, capabilities, server, transport

    for module in (server, amp_api, apple_api):
        monkeypatch.setattr(module, "requests", transport)
    monkeypatch.setattr(server, "official_tier", auth.official_tier)
    monkeypatch.setattr(capabilities, "_frozen", None)

    def start(level=None):
        monkeypatch.setattr(capabilities, "_frozen", None)
        return capabilities.freeze(level)

    return start


def _refuse_osascript(monkeypatch):
    """Refuse at process launch, which every caller reaches however it imported
    ``run_applescript``. ``pytest.fail`` isn't an ``Exception``, so code that
    swallows errors can't hide the refusal."""

    def _guard(self, args, *rest, **kwargs):
        program = args if isinstance(args, str) else args[0]
        if "osascript" in str(program):
            pytest.fail(
                "Blocked real AppleScript outside a live test — mock run_applescript "
                "(or the helper that calls it) instead of driving Music.app or Safari. "
                "Live AppleScript belongs in the ui / ui_live gates."
            )
        if not isinstance(args, str) and any("_host_permissions" in str(each) for each in args):
            pytest.fail("Blocked a real read of the macOS permissions: pass a fake reader.")
        _real_popen_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", _guard)


@pytest.fixture(scope="session", autouse=True)
def _block_applescript_without_live_gate():
    """Covers class, module, and session hooks, which run outside the per-test guard."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        if not live_gate_set():
            _refuse_osascript(monkeypatch)
        yield


@pytest.fixture(autouse=True)
def _block_live_applescript(request, monkeypatch):
    """With a live gate set, only ``ui`` / ``ui_live`` tests may run AppleScript."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        return
    _refuse_osascript(monkeypatch)


@pytest.fixture(autouse=True)
def _playlist_names_follow_get_playlists(monkeypatch):
    """Name resolution reads ``asc.get_playlist_names``; by default derive it from
    ``asc.get_playlists`` at call time, as its real fallback does, so tests that
    stub ``get_playlists`` keep driving resolution. test_applescript_cov captures the
    real function at import to test it."""

    def _names():
        ok, playlists = asc.get_playlists()
        return (True, [p.get("name", "") for p in playlists]) if ok else (False, playlists)

    monkeypatch.setattr(asc, "get_playlist_names", _names)


@pytest.fixture(autouse=True)
def _isolate_browser_profile(request, tmp_path, monkeypatch):
    """Never let a non-live test touch the real Chrome profile. `clear_session`
    (hit by logout/reset on both the CLI and the `config` tool) rmtree's
    PROFILE_DIR — point it at a throwaway dir so a test can't wipe the user's
    signed-in browser session. The live gates need the real profile, so they're
    exempt."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        yield
        return
    try:
        from applemusic_mcp import browser

        monkeypatch.setattr(browser, "PROFILE_DIR", tmp_path / "chrome-profile")
    except Exception:
        pass
    yield


# Redirect ALL persistent state (config / Chrome profile / cache / exports) to a
# throwaway home for the whole session, BEFORE importing any applemusic_mcp module
# (the path roots are read at import). This is the filesystem analogue of the
# network/AppleScript guards: a test can never touch the user's real ~/.config,
# ~/.applemusic-mcp-secure, or ~/.cache, no matter what it forgets to mock.
import tempfile as _tempfile


def state_home(environment: Mapping[str, str]) -> str:
    """Return the home for the state of this test process, made when it is needed.

    A home that was chosen by hand stays. A worker of pytest-xdist always gets a new one: it
    inherits the variable from the process that started it, and so does every other worker.
    """
    worker = environment.get("PYTEST_XDIST_WORKER", "")
    chosen = environment.get("APPLEMUSIC_MCP_HOME")
    if chosen is not None and not worker:
        return chosen
    prefix = f"amc-test-home-{worker}-" if worker else "amc-test-home-"
    # The real path: macOS keeps temporary files under /var, which is a link, and the
    # server refuses a storage folder that is reached through one.
    return os.path.realpath(_tempfile.mkdtemp(prefix=prefix))


os.environ["APPLEMUSIC_MCP_HOME"] = state_home(os.environ)

from applemusic_mcp import applescript as asc
from applemusic_mcp import audit_log


@pytest.fixture
def keychain():
    """The in-memory keychain behind the credential store of this test."""
    return FakeKeychain()


@pytest.fixture(autouse=True)
def _credentials_in_memory(request, monkeypatch, keychain, tmp_path):
    """No test reaches the real keychain: the store works on ``keychain``, and
    building the real calls or the real backend fails the test. The live gates need
    the user's own credentials."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        yield
        return
    from applemusic_mcp import auth
    from applemusic_mcp import credential_store as cs

    def _refuse(*args, **kwargs):
        # Not an Exception, so code that swallows errors can't hide it.
        pytest.fail("Blocked the real macOS keychain in a test: use the `keychain` fixture.")

    # Not with monkeypatch: a test may undo that one, and the guard has to stay.
    with (
        auth.developer_token_lifetime(),  # as in a running server or command
        patch.object(cs, "_store", keychain.unchecked_store()),
        patch.object(cs, "MacSecurity", _refuse),
        patch.object(cs, "_macos_backend", _refuse),
        # Its own folder: tests that run at the same time don't wait for each other.
        patch.object(cs, "_lock_folder", lambda: tmp_path),
    ):
        yield


@pytest.fixture(scope="session")
def signing_key():
    """A real P-256 key, made for this run only."""
    from .fake_keychain import signing_pem

    return signing_pem()


@pytest.fixture
def with_key(keychain, signing_key):
    """A keychain that holds the private key."""
    from applemusic_mcp import auth

    auth.import_private_key(signing_key, "TEAM123456", "KEY1234567")
    return keychain


@pytest.fixture
def signed_in(with_key, mock_user_token):
    """A keychain that holds both credentials."""
    from applemusic_mcp import auth

    auth.save_user_token(mock_user_token)
    return with_key


# The verify and rollback waits exist for Music.app's real sync lag. Against mocks
# they only cost wall time (about 30s of the suite), so zero them for every test.
@pytest.fixture(autouse=True)
def _no_music_app_settle_waits(monkeypatch):
    from applemusic_mcp import server

    monkeypatch.setattr(server, "_VERIFY_DELAY_S", 0)
    monkeypatch.setattr(server, "_ROLLBACK_SETTLE_S", 0)


@pytest.fixture(autouse=True)
def _no_player_in_use() -> Iterator[None]:
    """The server remembers the last player in a global. A test that plays something would
    leave it to the next one, which then reads or steers another player than it expects."""
    from applemusic_mcp import server

    # Not with monkeypatch: a test may undo that one early.
    with patch.object(server, "_active_playback_engine", ""):
        yield


# Mock audit log for all tests to avoid polluting real audit log
@pytest.fixture(autouse=True)
def mock_audit_log_for_all_tests(tmp_path, monkeypatch):
    """Ensure all tests use a temp audit log, not the real one.

    Patched through ``monkeypatch``, the same undo stack a test uses to replace the
    getter again. With a separate ``patch.object`` the two undos ran in the wrong
    order and left this test's path installed for the tests that followed.
    """
    audit_dir = tmp_path / ".cache" / "applemusic-mcp-secure"
    audit_dir.mkdir(parents=True)
    log_path = audit_dir / "audit_log.jsonl"
    monkeypatch.setattr(audit_log, "get_audit_log_path", Mock(return_value=log_path))
    return log_path


# Test debris markers. A playlist/folder is debris if its name starts with
# one of these prefixes, or exactly matches one of the legacy single names.
_TEST_NAME_PREFIXES = ("_TEST_", "_VERIFY", "_UI_TEST_", "_SNAPSHOT_TEST_")
_TEST_NAME_EXACT = ("__TEST_PLAYLIST__", "🧪 Integration Test Playlist")


def _sweep_test_debris():
    """Delete all test playlists AND folders from the live Music library.

    Idempotent and duplicate-safe: Music.app cheerfully allows duplicate
    names, so the sweep matches by prefix and deletes every hit.

    Covers BOTH collections. `folder playlist` is a *separate* collection
    that `every user playlist` does NOT include — the earlier teardown
    looped only user playlists, so every test folder (`_TEST_RENAME_FOLDER_`
    et al.) leaked forever. Folders are swept first so deleting a folder
    also takes any test playlists nested inside it.

    Skipped without a live gate, when a match may be the user's own playlist.
    """
    if not live_gate_set():
        return
    if not asc.is_available():
        return

    # Single-name targets to delete unconditionally if present.
    for name in _TEST_NAME_EXACT:
        try:
            asc.delete_playlist(name)
        except Exception:
            pass

    # Prefix-match sweep over folders then user playlists, in one shell-out.
    conds = " or ".join(f'(pn starts with "{p}")' for p in _TEST_NAME_PREFIXES)
    asc.run_applescript(
        f"""
tell application "Music"
    repeat with p in (every folder playlist)
        try
            set pn to name of p
            if {conds} then
                try
                    delete p
                end try
            end if
        end try
    end repeat
    repeat with p in (every user playlist)
        try
            set pn to name of p
            if {conds} then
                try
                    delete p
                end try
            end if
        end try
    end repeat
end tell"""
    )


# Clean up test playlists/folders before AND after the test session.
@pytest.fixture(scope="session", autouse=True)
def cleanup_test_playlists():
    """Safety net that keeps the user's Music library free of test debris.

    Sweeps known test markers across all test classes:
    - Single names (legacy): __TEST_PLAYLIST__, 🧪 Integration Test Playlist
    - Prefixed: _TEST_*, _VERIFY*, _UI_TEST_, _SNAPSHOT_TEST_

    Runs the sweep TWICE:
    - Pre-clean (before yield) heals debris left by a previously interrupted
      run (Ctrl-C, timeout, crash) so this run starts from a clean library.
    - Teardown (after yield) removes this run's debris.

    Each test should still clean up its own debris inline, but an assertion
    failure aborts a test before its inline cleanup runs — so without this
    net the library slowly fills with `_TEST_*` junk.
    """
    _sweep_test_debris()  # pre-clean
    yield
    _sweep_test_debris()  # teardown


@pytest.fixture
def upstream_bodies(monkeypatch):
    """Let one test run the body of an operation that this release excludes.

    The bodies are kept as they are upstream, and so are their tests. Ask for this by
    name, on the single test that needs it: ``@pytest.mark.usefixtures("upstream_bodies")``.
    Never autouse, never on a module. Nothing in the package can do the same."""
    from applemusic_mcp import destructive

    monkeypatch.setattr(destructive, "deny", lambda: None)


@pytest.fixture
def temp_config_dir(tmp_path):
    """Create a temporary config directory."""
    config_dir = tmp_path / ".config" / "applemusic-mcp-secure"
    config_dir.mkdir(parents=True)
    return config_dir


@pytest.fixture
def mock_config_dir(temp_config_dir, monkeypatch):
    """Patch get_config_dir to use temp directory."""
    from applemusic_mcp import auth

    monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", temp_config_dir)
    return temp_config_dir


@pytest.fixture
def sample_config():
    """Sample configuration data."""
    return {
        "team_id": "TEST_TEAM_ID",
        "key_id": "TEST_KEY_ID",
        "private_key_path": "~/.config/applemusic-mcp-secure/AuthKey_TEST.p8",
    }


@pytest.fixture
def mock_developer_token():
    """A mock developer token."""
    return "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCIsImtpZCI6IlRFU1RfS0VZX0lEIn0.eyJpc3MiOiJURVNUX1RFQU1fSUQiLCJpYXQiOjE3MDAwMDAwMDAsImV4cCI6MTcxNTAwMDAwMH0.test_signature"


@pytest.fixture
def mock_user_token():
    """A mock music user token."""
    return "Atest1234567890abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def mock_api_headers(mock_developer_token, mock_user_token):
    """Mock API headers."""
    return {
        "Authorization": f"Bearer {mock_developer_token}",
        "Music-User-Token": mock_user_token,
        "Content-Type": "application/json",
    }
