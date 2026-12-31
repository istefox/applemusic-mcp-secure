"""Coverage tests for config tool, snapshot subsystem, and auth actions.

Target lines: 6066-6760 in server.py (config dispatcher, _config_auth_status,
snapshot helpers, _auth_action).

Existing tests already cover:
  - set-pref mode/playback valid/invalid (TestModePreference)
  - auth status basic (TestCheckAuthStatus)
  - signin, logout and reset, refused (TestAuthTool)
  - unknown top-level action (TestAuthTool.test_unknown_action)

This file fills the remaining gaps.
"""

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from applemusic_mcp import paths, server

from .fake_keychain import sign_in


def _export(tmp_path, content, number=0, kind="csv"):
    """Put a file with one of our names in the exports folder of ``tmp_path``."""
    folder = tmp_path / "exports"
    folder.mkdir(exist_ok=True)
    file = folder / f"export_20240101_120000_{number:08x}.{kind}"
    file.write_bytes(content if isinstance(content, bytes) else content.encode())
    return file


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_tokens(d: Path, dev: str, user: str) -> None:
    """Make both credentials available, without any file in ``d``."""
    sign_in(dev, user)


# ---------------------------------------------------------------------------
# set-pref — gap branches
# ---------------------------------------------------------------------------


class TestSetPrefGaps:
    """Branches in set-pref not covered by TestModePreference."""

    def test_no_preference_param(self, mock_config_dir):
        """Missing 'preference' param → error with valid list."""
        out = server.config(action="set-pref")
        assert "requires 'preference' parameter" in out
        assert "mode" in out

    def test_invalid_preference_name(self, mock_config_dir):
        """Unknown preference name → error listing all valid names."""
        out = server.config(action="set-pref", preference="turbo_mode")
        assert "preference must be one of" in out
        assert "mode" in out and "fetch_explicit" in out

    def test_bool_pref_without_value(self, mock_config_dir):
        """Bool pref without value=True/False → error."""
        out = server.config(action="set-pref", preference="fetch_explicit")
        assert "requires 'value' parameter" in out

    def test_bool_pref_set_true(self, mock_config_dir):
        """Bool pref with value=True writes to config."""
        out = server.config(action="set-pref", preference="fetch_explicit", value=True)
        assert "fetch_explicit = True" in out

    def test_bool_pref_clean_only(self, mock_config_dir):
        """clean_only bool pref."""
        out = server.config(action="set-pref", preference="clean_only", value=False)
        assert "clean_only = False" in out

    def test_bool_pref_auto_add(self, mock_config_dir):
        """auto_add bool pref."""
        out = server.config(action="set-pref", preference="auto_add", value=True)
        assert "auto_add = True" in out

    def test_string_pref_storefront_missing_value(self, mock_config_dir):
        """storefront (non-enum string pref) without string_value → error with hint."""
        out = server.config(action="set-pref", preference="storefront")
        assert "requires 'string_value' parameter" in out
        # storefront is not in enum_prefs, so hint is "e.g., string_value='gb'"
        assert "string_value" in out

    def test_string_pref_storefront_valid(self, mock_config_dir):
        """storefront with a string_value sets the pref."""
        out = server.config(action="set-pref", preference="storefront", string_value="GB")
        # lowercased on save
        assert "storefront = gb" in out

    def test_secure_storage_pref_removed(self, mock_config_dir):
        """secure_storage is no longer a user pref (auto by platform) → rejected."""
        out = server.config(action="set-pref", preference="secure_storage", string_value="keychain")
        assert "preference must be one of" in out and "secure_storage" not in out.split(":")[-1]

    def test_set_mode_web(self, mock_config_dir):
        out = server.config(action="set-pref", preference="mode", string_value="web")
        assert "mode = web" in out


# A server in a process of its own. With "hold" it stops right before it replaces the
# file, after it has read it, until the test lets it go on.
SET_PREF_PROCESS = """
import sys
from applemusic_mcp import paths, server

hold, name = sys.argv[1:]
write = paths.Folder.write

def held(folder, file, data, **more):
    if file == "config.json" and hold == "hold":
        print("in the middle", flush=True)
        sys.stdin.readline()
    return write(folder, file, data, **more)

paths.Folder.write = held
print("ready", flush=True)
print(server.config(action="set-pref", preference=name, value=True).splitlines()[0], flush=True)
"""


class TestSetPrefTogether:
    """Two changes that overlap are both saved, or the one that can't be says so."""

    @pytest.fixture
    def config_file(self, mock_config_dir):
        file = mock_config_dir / "config.json"
        file.write_text(
            json.dumps(
                {
                    "team_id": "MADE_UP",
                    "nested": {"list": [1, None, "è"]},
                    "preferences": {"storefront": "it", "unknown": 7},
                }
            )
        )
        return file

    @pytest.fixture
    def audited(self, monkeypatch):
        rows = []
        monkeypatch.setattr(server.audit_log, "log_action", lambda *row: rows.append(row))
        return rows

    def test_two_threads(self, config_file, audited, monkeypatch):
        before = json.loads(config_file.read_text())
        real, middle, go_on = paths.Folder.write, threading.Event(), threading.Event()

        def write(folder, name, data, **more):
            if not middle.is_set():  # the first change only
                middle.set()
                assert go_on.wait(20)
            return real(folder, name, data, **more)

        monkeypatch.setattr(paths.Folder, "write", write)
        with ThreadPoolExecutor(2) as pool:
            try:
                first = pool.submit(server.config, "set-pref", 0, "clean_only", True)
                assert middle.wait(20)
                second = pool.submit(server.config, "set-pref", 0, "auto_add", True)
                # Without a lock the second one ends here, and the first one undoes it.
                wait([second], 0.5)
            finally:
                go_on.set()
            assert "Updated: clean_only" in first.result(20)
            assert "Updated: auto_add" in second.result(20)
        before["preferences"].update(clean_only=True, auto_add=True)
        assert json.loads(config_file.read_text()) == before
        assert sorted(row[1]["preference"] for row in audited) == ["auto_add", "clean_only"]

    def test_two_processes_and_no_file_yet(self, tmp_path):
        home = tmp_path / "state"
        root = Path(__file__).parents[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("APPLEMUSIC")}
        env.update(HOME=str(tmp_path), APPLEMUSIC_MCP_HOME=str(home), PYTHONPATH=str(root / "src"))

        def start(hold, name):
            return subprocess.Popen(
                [sys.executable, "-c", SET_PREF_PROCESS, hold, name],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )

        started = [start("hold", "clean_only")]
        try:
            first = started[0]
            assert first.stdout.readline() == "ready\n"
            assert first.stdout.readline() == "in the middle\n"
            started.append(start("", "auto_add"))
            second = started[1]
            assert second.stdout.readline() == "ready\n"
            try:
                second.wait(1)  # without a lock it ends here, and the first one undoes it
            except subprocess.TimeoutExpired:
                pass
            assert "Updated: clean_only" in first.communicate("go on\n", timeout=20)[0]
            assert "Updated: auto_add" in second.communicate(timeout=20)[0]
        finally:
            for process in started:
                process.kill()
                process.communicate()
        (file,) = home.rglob("config.json")
        assert json.loads(file.read_text()) == {
            "preferences": {"clean_only": True, "auto_add": True}
        }

    def test_all_at_once_in_a_folder_that_does_not_exist_yet(self, tmp_path, monkeypatch):
        from applemusic_mcp import auth

        folder = tmp_path / "new" / "config"
        monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", folder)
        together = threading.Barrier(5)

        def change(preference, value=None, string_value=""):
            together.wait(20)
            return server.config("set-pref", 0, preference, value, string_value)

        with ThreadPoolExecutor(5) as pool:
            answers = [
                pool.submit(change, "fetch_explicit", True),
                pool.submit(change, "clean_only", True),
                pool.submit(change, "auto_add", True),
                pool.submit(change, "storefront", None, "gb"),
                pool.submit(change, "mode", None, "native"),
            ]
            for answer in answers:
                assert "Updated: " in answer.result(20)
        assert auth.get_user_preferences() == {
            "fetch_explicit": True,
            "clean_only": True,
            "auto_add": True,
            "storefront": "gb",
            "mode": "native",
        }
        # The mark of the folder, which its creation leaves, and nothing for the lock.
        assert set(os.listdir(folder)) == {paths.MARKER_NAME, "config.json"}

    def test_reads_the_disk_and_not_an_old_copy(self, config_file, audited, monkeypatch):
        from applemusic_mcp import auth

        monkeypatch.setattr(auth, "_config_cache", None)
        auth.load_config()
        info = config_file.stat()
        changed = json.loads(config_file.read_text())
        changed["preferences"].update(storefront="fr", clean_only=True)
        config_file.write_text(json.dumps(changed))
        os.utime(config_file, ns=(info.st_atime_ns, info.st_mtime_ns))
        assert auth.load_config()["preferences"]["storefront"] == "it", "the copy is old"

        out = server.config(action="set-pref", preference="storefront", string_value="gb")
        assert "Updated: storefront = gb" in out
        changed["preferences"]["storefront"] = "gb"
        assert json.loads(config_file.read_text()) == changed
        assert audited[0][1]["old_value"] == "fr"

    @pytest.mark.parametrize("problem", ["busy", "no locks", "no fcntl", "full disk", "not JSON"])
    def test_a_failure_is_an_error_and_changes_nothing(
        self, config_file, audited, monkeypatch, problem
    ):
        from applemusic_mcp import auth

        def fail(*args, **kwargs):
            raise OSError(28 if problem == "full disk" else 45, "made-up failure")

        held = os.open(config_file.parent, os.O_RDONLY)
        expected = "The preferences were not changed."
        try:
            if problem == "busy":
                auth.fcntl.flock(held, auth.fcntl.LOCK_EX)
                monkeypatch.setattr(auth, "PREFERENCES_WAIT", 0.05)
                expected = "Another change of the preferences is in progress."
            elif problem == "no locks":
                monkeypatch.setattr(auth.fcntl, "flock", fail)
            elif problem == "no fcntl":
                monkeypatch.setattr(auth, "fcntl", None)
            elif problem == "full disk":
                monkeypatch.setattr(paths.os, "replace", fail)
                expected = "made-up failure"
            else:
                config_file.write_text("{")
                expected = "Expecting property name"
            before = config_file.read_bytes()
            out = server.config(action="set-pref", preference="clean_only", value=True)
        finally:
            os.close(held)
        assert out.startswith("Error: ") and expected in out and "Updated" not in out
        assert config_file.read_bytes() == before and audited == []
        assert os.listdir(config_file.parent) == ["config.json"]

    def test_works_again_after_a_failed_write(self, config_file, audited, monkeypatch):
        """A failure gives the lock back, and leaves nothing unsaved in memory."""
        from applemusic_mcp import auth

        monkeypatch.setattr(auth, "PREFERENCES_WAIT", 0.05)
        with monkeypatch.context() as broken:
            broken.setattr(paths.os, "replace", MagicMock(side_effect=OSError(28, "full")))
            out = server.config(action="set-pref", preference="clean_only", value=True)
            assert out.startswith("Error: ")
        assert auth.get_user_preferences()["clean_only"] is False
        out = server.config(action="set-pref", preference="auto_add", value=True)
        assert "Updated: auto_add = True" in out


# ---------------------------------------------------------------------------
# list-storefronts
# ---------------------------------------------------------------------------


class TestListStorefronts:
    def test_list_storefronts_success(self, mock_config_dir, mock_developer_token, mock_user_token):
        _write_tokens(mock_config_dir, mock_developer_token, mock_user_token)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": [
                {"id": "us", "attributes": {"name": "United States"}},
                {"id": "gb", "attributes": {"name": "United Kingdom"}},
            ]
        }
        mock_resp.raise_for_status = lambda: None
        with (
            patch.object(server, "get_headers", return_value={}),
            patch.object(server.apple_api, "get", return_value=mock_resp),
        ):
            out = server.config(action="list-storefronts")
        assert "United States" in out
        assert "United Kingdom" in out
        assert "Available Storefronts" in out

    def test_list_storefronts_error(self, mock_config_dir):
        with patch.object(server, "get_headers", side_effect=Exception("no token")):
            out = server.config(action="list-storefronts")
        assert "Error listing storefronts" in out


# ---------------------------------------------------------------------------
# clear-tracks
# ---------------------------------------------------------------------------


class TestClearTracks:
    @pytest.mark.usefixtures("upstream_bodies")
    def test_clear_tracks(self, mock_config_dir):
        mock_cache = MagicMock()
        mock_cache._cache = {"a": 1, "b": 2}
        with patch.object(server, "get_track_cache", return_value=mock_cache):
            out = server.config(action="clear-tracks")
        assert "Cleared track metadata cache" in out
        assert "2 entries" in out
        mock_cache.clear.assert_called_once()


# ---------------------------------------------------------------------------
# clear-exports
# ---------------------------------------------------------------------------


class TestClearExports:
    @pytest.mark.usefixtures("upstream_bodies")
    def test_cache_dir_does_not_exist(self, tmp_path):
        nonexistent = tmp_path / "does-not-exist"
        with patch.object(paths, "cache_dir", return_value=nonexistent):
            out = server.config(action="clear-exports")
        assert "No export files" in out
        assert not nonexistent.exists()

    @pytest.mark.usefixtures("upstream_bodies")
    def test_no_export_files(self, tmp_path):
        with patch.object(paths, "cache_dir", return_value=tmp_path):
            out = server.config(action="clear-exports")
        assert "No export files" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_clears_all_files(self, tmp_path):
        # Write a couple of export files
        first = _export(tmp_path, "a,b,c")
        second = _export(tmp_path, '{"x":1}', kind="json")
        # track_cache.json should be skipped
        (tmp_path / "track_cache.json").write_text("{}")
        with patch.object(paths, "cache_dir", return_value=tmp_path):
            out = server.config(action="clear-exports")
        assert "Deleted" in out
        assert not first.exists()
        assert not second.exists()
        # track_cache.json stays
        assert (tmp_path / "track_cache.json").exists()

    @pytest.mark.usefixtures("upstream_bodies")
    def test_keeps_files_newer_than_days(self, tmp_path):
        # Create a file that is "fresh" (mtime = now)
        f = _export(tmp_path, "data")
        with patch.object(paths, "cache_dir", return_value=tmp_path):
            out = server.config(action="clear-exports", days_old=30)
        # File is newer than 30 days, so it should be kept
        assert f.exists()
        assert "Kept" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_reports_kb_size(self, tmp_path):
        # Write a file large enough to report in KB
        content = "x" * 1025
        _export(tmp_path, content)
        with patch.object(paths, "cache_dir", return_value=tmp_path):
            out = server.config(action="clear-exports")
        assert "KB" in out or "bytes" in out


# ---------------------------------------------------------------------------
# audit-log and clear-audit-log
# ---------------------------------------------------------------------------


class TestAuditLog:
    def test_audit_log_returns_entries(self, mock_audit_log_for_all_tests):
        from applemusic_mcp import audit_log as al

        mock_entries = [MagicMock()]
        with (
            patch.object(al, "get_recent_entries", return_value=mock_entries) as mock_get,
            patch.object(al, "format_entries_for_display", return_value="LOG OUTPUT") as mock_fmt,
        ):
            out = server.config(action="audit-log")
        assert "LOG OUTPUT" == out
        mock_get.assert_called_once()
        mock_fmt.assert_called_once()

    @pytest.mark.usefixtures("upstream_bodies")
    def test_clear_audit_log_success(self, mock_audit_log_for_all_tests):
        from applemusic_mcp import audit_log as al

        with (
            patch.object(al, "get_recent_entries", return_value=[1, 2, 3]),
            patch.object(al, "clear_audit_log", return_value=True),
        ):
            out = server.config(action="clear-audit-log")
        assert "Cleared audit log" in out
        assert "3 entries" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_clear_audit_log_failure(self, mock_audit_log_for_all_tests):
        from applemusic_mcp import audit_log as al

        with (
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "clear_audit_log", return_value=False),
        ):
            out = server.config(action="clear-audit-log")
        assert "Failed to clear" in out


# ---------------------------------------------------------------------------
# info action
# ---------------------------------------------------------------------------


class TestConfigInfo:
    def test_info_basic(self, mock_config_dir, tmp_path):
        # Mock all dependencies so it completes without hitting real disk
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "track_cache.json"

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "audit.log"),
            patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
        ):
            out = server.config(action="info")

        assert "System Info" in out
        assert "Preferences" in out
        assert "Track Metadata Cache" in out

    def test_info_with_cache_file_exists(self, mock_config_dir, tmp_path):
        """Branch: cache_file.exists() is True (shows size)."""
        mock_cache = MagicMock()
        mock_cache._cache = {"a": 1}
        cache_file = tmp_path / "track_cache.json"
        cache_file.write_text('{"a":1}')
        mock_cache.cache_file = cache_file

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
        ):
            out = server.config(action="info")
        assert "1 entries" in out

    def test_info_with_export_files(self, mock_config_dir, tmp_path):
        """Branch: export files exist, including MB-size reporting and >10 files."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "track_cache.json"

        # Write 12 csv files so the ">10 more" branch fires
        for i in range(12):
            _export(tmp_path, "data" * 300, i)  # ~1.2KB each

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
        ):
            out = server.config(action="info")
        assert "and 2 more" in out

    def test_info_with_audit_log_exists(self, mock_config_dir, tmp_path):
        """Branch: audit log file exists (shows size)."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        audit_log_path = tmp_path / "audit.log"
        audit_log_path.write_text("entry1\nentry2\n")

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path / "empty"),
            patch.object(al, "get_recent_entries", return_value=[1, 2, 3, 4, 5]),
            patch.object(al, "get_audit_log_path", return_value=audit_log_path),
            patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
        ):
            out = server.config(action="info")
        assert "Audit Log" in out

    def test_info_with_baseline_exists(self, mock_config_dir, tmp_path):
        """Branch: snapshot baseline exists → shows baseline name."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()
        baseline = snap_dir / "snapshot-20240101-120000-baseline.json"
        baseline.write_text("{}")
        diff_file = snap_dir / "diff-20240102-000000.json"
        diff_file.write_text("{}")

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path / "empty"),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=snap_dir),
        ):
            out = server.config(action="info")
        assert "baseline" in out.lower()
        assert "Diffs recorded" in out

    def test_info_large_cache_file_mb(self, mock_config_dir, tmp_path):
        """Branch: cache file >= 1MB → MB suffix."""
        mock_cache = MagicMock()
        mock_cache._cache = {"x": 1}
        cache_file = tmp_path / "track_cache.json"
        # Write >1MB content
        cache_file.write_bytes(b"x" * (1024 * 1024 + 1))
        mock_cache.cache_file = cache_file

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path / "empty"),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
        ):
            out = server.config(action="info")
        assert "MB" in out

    def test_info_export_file_mb_size(self, mock_config_dir, tmp_path):
        """Branch: export files >= 1MB total → MB total size."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        _export(tmp_path, b"x" * (1024 * 1024 + 100), kind="json")

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
        ):
            out = server.config(action="info")
        assert "MB" in out


# ---------------------------------------------------------------------------
# Exception handler in config dispatcher
# ---------------------------------------------------------------------------


class TestConfigExceptionHandler:
    def test_exception_returns_error_string(self):
        """Force an exception inside config() to hit the except block."""
        # Making get_user_preferences raise covers the broad except at the end
        with patch.object(server, "get_user_preferences", side_effect=RuntimeError("boom")):
            out = server.config(action="info")
        assert "Error" in out and "boom" in out


# ---------------------------------------------------------------------------
# _config_auth_status — coverage of remaining branches
# ---------------------------------------------------------------------------


class TestConfigAuthStatusBranches:
    """Cover branches in _config_auth_status NOT already covered by TestCheckAuthStatus."""

    def test_a_locked_keychain_is_named(self, signed_in):
        """Not "missing": signing in again would not help."""
        signed_in.is_unlocked = False
        with patch.object(server.apple_api, "get", side_effect=AssertionError("sent")):
            out = server._config_auth_status()
        assert out.count("locked") >= 2
        assert "API Connection" not in out

    def test_values_are_never_shown(self, mock_config_dir, mock_developer_token, mock_user_token):
        _write_tokens(mock_config_dir, mock_developer_token, mock_user_token)
        with patch.object(server.apple_api, "get", return_value=MagicMock(status_code=200)):
            out = server._config_auth_status()
        assert "MusicKit private key: OK" in out and "Music User Token: OK" in out
        assert mock_developer_token not in out and mock_user_token not in out

    def test_api_connection_401(self, mock_config_dir, mock_developer_token, mock_user_token):
        """Branch: API connection returns 401 → UNAUTHORIZED."""
        _write_tokens(mock_config_dir, mock_developer_token, mock_user_token)
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        with (
            patch.object(server, "get_headers", return_value={}),
            patch.object(server.apple_api, "get", return_value=mock_resp),
        ):
            out = server._config_auth_status()
        assert "UNAUTHORIZED" in out

    def test_api_connection_429(self, mock_config_dir, mock_developer_token, mock_user_token):
        """Branch: API connection returns 429 → RATE-LIMITED."""
        _write_tokens(mock_config_dir, mock_developer_token, mock_user_token)
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        with (
            patch.object(server, "get_headers", return_value={}),
            patch.object(server.apple_api, "get", return_value=mock_resp),
        ):
            out = server._config_auth_status()
        assert "RATE-LIMITED" in out

    def test_api_connection_other_status(
        self, mock_config_dir, mock_developer_token, mock_user_token
    ):
        """Branch: API connection returns unexpected status."""
        _write_tokens(mock_config_dir, mock_developer_token, mock_user_token)
        mock_resp = MagicMock()
        mock_resp.status_code = 503
        with (
            patch.object(server, "get_headers", return_value={}),
            patch.object(server.apple_api, "get", return_value=mock_resp),
        ):
            out = server._config_auth_status()
        assert "FAILED (503)" in out

    def test_api_connection_exception(self, mock_config_dir, mock_developer_token, mock_user_token):
        """Branch: API request raises → API Connection: ERROR."""
        _write_tokens(mock_config_dir, mock_developer_token, mock_user_token)
        with (
            patch.object(server, "get_headers", return_value={}),
            patch.object(
                server.apple_api,
                "get",
                side_effect=requests.exceptions.ConnectionError("timed out"),
            ),
        ):
            out = server._config_auth_status()
        assert "ERROR" in out and "timed out" in out


# ---------------------------------------------------------------------------
# Snapshot helper functions — called directly, not via library() dispatcher
# ---------------------------------------------------------------------------


@pytest.fixture
def snap_dir(tmp_path, monkeypatch):
    """Monkeypatch _get_snapshot_dir → tmp_path / 'snaps'."""
    d = tmp_path / "snaps"
    d.mkdir()
    monkeypatch.setattr(server, "_get_snapshot_dir", lambda: d)
    return d


SAMPLE_SNAPSHOT = {
    "track_count": 500,
    "playlists": {
        "Chill": ["Song A - Artist A", "Song B - Artist B"],
        "Workout": ["Song C - Artist C"],
    },
    "playback": {
        "player_state": "stopped",
        "volume": 50,
        "shuffle": False,
        "repeat": "off",
        "current_track": None,
        "current_artist": None,
    },
}


class TestGetSnapshotDir:
    def test_returns_directory(self, tmp_path, monkeypatch):
        """_get_snapshot_dir creates and returns the directory."""
        target = tmp_path / "cache" / "applemusic-mcp-secure" / "snapshots"
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        result = server._get_snapshot_dir()
        assert result.exists()
        assert "snapshots" in str(result)


class TestGetBaseline:
    def test_no_baseline_returns_none(self, snap_dir):
        assert server._get_baseline() is None

    def test_returns_latest_baseline(self, snap_dir):
        older = snap_dir / "snapshot-20240101-000000-baseline.json"
        older.write_text(json.dumps({"track_count": 100}))
        newer = snap_dir / "snapshot-20240202-000000-baseline.json"
        newer.write_text(json.dumps({"track_count": 200}))

        result = server._get_baseline()
        assert result is not None
        data, path = result
        assert data["track_count"] == 200
        assert path == newer

    def test_bad_json_returns_none(self, snap_dir):
        bad = snap_dir / "snapshot-20240101-000000-baseline.json"
        bad.write_text("{ not valid json }")
        assert server._get_baseline() is None


class TestSaveBaseline:
    @pytest.mark.usefixtures("upstream_bodies")
    def test_saves_file_and_removes_old(self, snap_dir):
        old = snap_dir / "snapshot-20200101-000000-baseline.json"
        old.write_text("{}")
        path = server._save_baseline({"track_count": 99})
        assert path.exists()
        assert "-baseline.json" in path.name
        assert not old.exists()
        assert json.loads(path.read_text())["track_count"] == 99


class TestSaveDiff:
    def test_saves_diff(self, snap_dir):
        diff = {"track_count_change": 5, "is_clean": False}
        path = server._save_diff(diff)
        assert path.exists()
        assert "diff-" in path.name

    @pytest.mark.usefixtures("upstream_bodies")
    def test_rotates_old_diffs(self, snap_dir):
        # Create 51 diff files (one more than _DIFF_MAX_KEEP = 50)
        for i in range(51):
            (snap_dir / f"diff-20240101-{i:06d}.json").write_text("{}")
        server._save_diff({"is_clean": True})
        diffs = list(snap_dir.glob("diff-*.json"))
        assert len(diffs) <= 50


class TestFormatSnapshotSummary:
    def test_basic_summary(self):
        lines = server._format_snapshot_summary(SAMPLE_SNAPSHOT)
        text = "\n".join(lines)
        assert "500 tracks" in text
        assert "Playlists: 2" in text
        assert "shuffle off" in text

    def test_with_current_track(self):
        snap = dict(SAMPLE_SNAPSHOT)
        snap = {
            **SAMPLE_SNAPSHOT,
            "playback": {
                **SAMPLE_SNAPSHOT["playback"],
                "current_track": "My Song",
                "current_artist": "My Artist",
            },
        }
        lines = server._format_snapshot_summary(snap)
        text = "\n".join(lines)
        assert "Now playing: My Song - My Artist" in text

    def test_empty_snapshot(self):
        lines = server._format_snapshot_summary({})
        text = "\n".join(lines)
        assert "?" in text  # track_count missing → '?'


class TestFormatDiff:
    def test_clean_no_playback(self):
        diff = {"is_clean": True}
        lines = server._format_diff(diff)
        assert len(lines) == 1
        assert "No library changes" in lines[0]

    def test_clean_with_playback_changes(self):
        diff = {
            "is_clean": True,
            "playback_changes": {"volume": {"before": 50, "after": 70}},
        }
        lines = server._format_diff(diff)
        assert "playback" in lines[0]
        assert "volume" in lines[0]

    def test_track_count_change_positive(self):
        diff = {
            "is_clean": False,
            "track_count_change": 3,
        }
        lines = server._format_diff(diff)
        assert any("+3" in l for l in lines)

    def test_track_count_change_negative(self):
        diff = {
            "is_clean": False,
            "track_count_change": -2,
        }
        lines = server._format_diff(diff)
        assert any("-2" in l for l in lines)

    def test_playlists_added(self):
        diff = {
            "is_clean": False,
            "playlists_added": ["New Playlist"],
        }
        lines = server._format_diff(diff)
        assert any("Playlists added" in l for l in lines)
        assert any("New Playlist" in l for l in lines)

    def test_playlists_removed(self):
        diff = {
            "is_clean": False,
            "playlists_removed": ["Old Playlist"],
        }
        lines = server._format_diff(diff)
        assert any("Playlists removed" in l for l in lines)

    def test_playlists_changed_added_tracks(self):
        diff = {
            "is_clean": False,
            "playlists_changed": {
                "My Playlist": {
                    "added": ["Track 1", "Track 2", "Track 3"],
                    "removed": [],
                }
            },
        }
        lines = server._format_diff(diff)
        text = "\n".join(lines)
        assert "+3 tracks" in text
        assert "Track 1" in text

    def test_playlists_changed_removed_tracks(self):
        diff = {
            "is_clean": False,
            "playlists_changed": {
                "My Playlist": {
                    "added": [],
                    "removed": ["Song X", "Song Y"],
                }
            },
        }
        lines = server._format_diff(diff)
        text = "\n".join(lines)
        assert "-2 tracks" in text
        assert "Song X" in text

    def test_playlists_changed_many_added_truncated(self):
        """More than 5 tracks added → '... and N more' line."""
        diff = {
            "is_clean": False,
            "playlists_changed": {
                "Big": {
                    "added": [f"Track {i}" for i in range(8)],
                    "removed": [],
                }
            },
        }
        lines = server._format_diff(diff)
        text = "\n".join(lines)
        assert "and 3 more" in text

    def test_playlists_changed_many_removed_truncated(self):
        """More than 5 tracks removed → '... and N more' line."""
        diff = {
            "is_clean": False,
            "playlists_changed": {
                "Big": {
                    "added": [],
                    "removed": [f"Track {i}" for i in range(7)],
                }
            },
        }
        lines = server._format_diff(diff)
        text = "\n".join(lines)
        assert "and 2 more" in text

    def test_playback_changes_in_dirty_diff(self):
        """Playback changes also printed when diff is not clean."""
        diff = {
            "is_clean": False,
            "playback_changes": {"volume": {"before": 20, "after": 80}},
        }
        lines = server._format_diff(diff)
        assert any("volume" in l for l in lines)


# ---------------------------------------------------------------------------
# _library_snapshot_default
# ---------------------------------------------------------------------------


class TestLibrarySnapshotDefault:
    def test_no_baseline_calls_new(self, snap_dir, monkeypatch):
        """No baseline → delegates to _library_snapshot_new."""
        calls = []
        monkeypatch.setattr(server, "_library_snapshot_new", lambda: calls.append(1) or "NEW")
        out = server._library_snapshot_default()
        assert out == "NEW"
        assert calls

    def test_with_baseline_diffs(self, snap_dir, monkeypatch):
        """Baseline exists → diff is computed and formatted."""
        # Write a baseline
        baseline_path = snap_dir / "snapshot-20240101-000000-baseline.json"
        baseline_path.write_text(json.dumps(SAMPLE_SNAPSHOT))

        current = dict(SAMPLE_SNAPSHOT)
        monkeypatch.setattr(server.asc, "library_snapshot", lambda: (True, current))
        monkeypatch.setattr(
            server.asc,
            "library_diff",
            lambda b, a: {"is_clean": True},
        )
        out = server._library_snapshot_default()
        assert "Library Snapshot" in out
        assert "No library changes" in out

    def test_snapshot_failure(self, snap_dir, monkeypatch):
        """asc.library_snapshot() fails → error message."""
        baseline_path = snap_dir / "snapshot-20240101-000000-baseline.json"
        baseline_path.write_text(json.dumps(SAMPLE_SNAPSHOT))

        monkeypatch.setattr(server.asc, "library_snapshot", lambda: (False, {"error": "oops"}))
        out = server._library_snapshot_default()
        assert "Error" in out and "oops" in out


# ---------------------------------------------------------------------------
# _library_snapshot_new
# ---------------------------------------------------------------------------


class TestLibrarySnapshotNew:
    def test_initial_baseline(self, snap_dir, monkeypatch):
        """No prior baseline → creates 'Initial' baseline."""
        monkeypatch.setattr(server.asc, "library_snapshot", lambda: (True, SAMPLE_SNAPSHOT))
        out = server._library_snapshot_new()
        assert "Initial Library Baseline" in out
        # Verify file was written
        assert any(snap_dir.glob("snapshot-*-baseline.json"))

    @pytest.mark.usefixtures("upstream_bodies")
    def test_new_baseline_with_dirty_diff(self, snap_dir, monkeypatch):
        """Existing baseline + dirty diff → saves diff before new baseline."""
        old_baseline = snap_dir / "snapshot-20230101-000000-baseline.json"
        old_baseline.write_text(json.dumps(SAMPLE_SNAPSHOT))

        new_snap = {**SAMPLE_SNAPSHOT, "track_count": 510}
        dirty_diff = {
            "is_clean": False,
            "track_count_change": 10,
            "playlists_added": [],
            "playlists_removed": [],
            "playlists_changed": {},
        }
        monkeypatch.setattr(server.asc, "library_snapshot", lambda: (True, new_snap))
        monkeypatch.setattr(server.asc, "library_diff", lambda b, a: dirty_diff)

        out = server._library_snapshot_new()
        assert "New Library Baseline" in out
        # A diff file should have been written
        assert any(snap_dir.glob("diff-*.json"))

    def test_snapshot_failure(self, snap_dir, monkeypatch):
        """asc.library_snapshot() fails → error."""
        monkeypatch.setattr(server.asc, "library_snapshot", lambda: (False, {"error": "fail"}))
        out = server._library_snapshot_new()
        assert "Error" in out and "fail" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_new_baseline_with_clean_diff(self, snap_dir, monkeypatch):
        """Existing baseline + clean diff → no diff file saved."""
        old_baseline = snap_dir / "snapshot-20230101-000000-baseline.json"
        old_baseline.write_text(json.dumps(SAMPLE_SNAPSHOT))

        monkeypatch.setattr(server.asc, "library_snapshot", lambda: (True, SAMPLE_SNAPSHOT))
        monkeypatch.setattr(server.asc, "library_diff", lambda b, a: {"is_clean": True})

        out = server._library_snapshot_new()
        # No diff files created
        assert not list(snap_dir.glob("diff-*.json"))


# ---------------------------------------------------------------------------
# _library_history
# ---------------------------------------------------------------------------


class TestLibraryHistory:
    def test_no_baseline_no_diffs(self, snap_dir):
        out = server._library_history()
        assert "None" in out
        assert "No changes recorded" in out

    def test_with_baseline_no_diffs(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_text(json.dumps(SAMPLE_SNAPSHOT))
        out = server._library_history()
        assert "Baseline:" in out
        assert "No changes recorded" in out

    def test_with_diffs(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_text(json.dumps(SAMPLE_SNAPSHOT))

        diff_data = {
            "timestamp": "2024-01-10T12:00:00",
            "track_count_change": 5,
            "playlists_added": ["New"],
            "playlists_removed": [],
            "playlists_changed": {"My PL": {}},
        }
        (snap_dir / "diff-20240110-120000.json").write_text(json.dumps(diff_data))

        out = server._library_history()
        assert "Changes recorded: 1" in out
        assert "tracks +5" in out
        assert "+1 playlists" in out
        assert "1 playlists modified" in out

    def test_unreadable_diff_file(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_text(json.dumps(SAMPLE_SNAPSHOT))
        bad = snap_dir / "diff-20240109-000000.json"
        bad.write_text("{ bad json")
        out = server._library_history()
        assert "unreadable" in out

    def test_diff_with_removed_playlists(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_text(json.dumps(SAMPLE_SNAPSHOT))

        diff_data = {
            "timestamp": "2024-01-11T00:00:00",
            "playlists_removed": ["Gone"],
        }
        (snap_dir / "diff-20240111-000000.json").write_text(json.dumps(diff_data))

        out = server._library_history()
        assert "-1 playlists" in out


# ---------------------------------------------------------------------------
# _library_snapshot_list
# ---------------------------------------------------------------------------


class TestLibrarySnapshotList:
    def test_no_files(self, snap_dir):
        out = server._library_snapshot_list()
        assert "No snapshots" in out

    def test_with_files(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_text(json.dumps(SAMPLE_SNAPSHOT))
        d = snap_dir / "diff-20240110-120000.json"
        d.write_text("{}")
        out = server._library_snapshot_list()
        assert "[BASELINE]" in out
        assert "diff-20240110-120000.json" in out

    def test_size_bytes_branch(self, snap_dir):
        """File < 1024 bytes → B suffix."""
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_bytes(b"x" * 100)
        out = server._library_snapshot_list()
        assert "B)" in out or "100B" in out

    def test_size_mb_branch(self, snap_dir):
        """File >= 1MB → MB suffix."""
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_bytes(b"x" * (1024 * 1024 + 1))
        out = server._library_snapshot_list()
        assert "MB" in out


# ---------------------------------------------------------------------------
# _library_snapshot_delete
# ---------------------------------------------------------------------------


class TestLibrarySnapshotDelete:
    @pytest.mark.usefixtures("upstream_bodies")
    def test_empty_filename(self, snap_dir):
        out = server._library_snapshot_delete("")
        assert "provide a filename" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_baseline_cannot_be_deleted(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_text("{}")
        out = server._library_snapshot_delete("snapshot-20240101-000000-baseline.json")
        assert "Cannot delete baseline" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_file_not_found(self, snap_dir):
        out = server._library_snapshot_delete("diff-nonexistent.json")
        assert "not found" in out

    @pytest.mark.usefixtures("upstream_bodies")
    def test_deletes_diff_file(self, snap_dir):
        d = snap_dir / "diff-20240110-120000.json"
        d.write_text("{}")
        out = server._library_snapshot_delete("diff-20240110-120000.json")
        assert "Deleted" in out
        assert not d.exists()

    @pytest.mark.usefixtures("upstream_bodies")
    def test_adds_json_extension_if_missing(self, snap_dir):
        d = snap_dir / "diff-20240110-120000.json"
        d.write_text("{}")
        # Pass without .json extension
        out = server._library_snapshot_delete("diff-20240110-120000")
        assert "Deleted" in out
        assert not d.exists()


# ---------------------------------------------------------------------------
# _auth_action — gap branches
# ---------------------------------------------------------------------------


class TestAuthActionGaps:
    def test_unknown_auth_action(self):
        out = server._auth_action("teleport")
        assert "Unknown action" in out
        assert "teleport" in out

    def test_config_action_auth_status_alias(self, mock_config_dir):
        """config(action='auth_status') is also handled."""
        out = server.config(action="auth_status")
        # Should return auth status, not "Unknown action"
        assert "MusicKit private key: CredentialMissing" in out


# ---------------------------------------------------------------------------
# Additional gap-filling tests for remaining uncovered lines
# ---------------------------------------------------------------------------


class TestClearExportsMbSize:
    """Line 6230: clear-exports total_size >= 1MB → MB suffix."""

    @pytest.mark.usefixtures("upstream_bodies")
    def test_reports_mb_size(self, tmp_path):
        _export(tmp_path, b"x" * (1024 * 1024 + 1))
        with patch.object(paths, "cache_dir", return_value=tmp_path):
            out = server.config(action="clear-exports")
        assert "MB" in out


class TestConfigInfoCacheSizes:
    """Lines 6272, 6307, 6334-6337: size-format branches inside config info."""

    def _run_info(self, mock_config_dir, tmp_path, mock_cache, audit_log_path, snap_dir_path):
        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=audit_log_path),
            patch.object(server, "_get_snapshot_dir", return_value=snap_dir_path),
        ):
            return server.config(action="info")

    def test_cache_file_kb_size(self, mock_config_dir, tmp_path):
        """Line 6272: cache file >= 1KB but < 1MB → KB suffix."""
        mock_cache = MagicMock()
        mock_cache._cache = {"x": 1}
        cache_file = tmp_path / "track_cache.json"
        cache_file.write_bytes(b"x" * 1025)  # between 1KB and 1MB
        mock_cache.cache_file = cache_file
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()

        out = self._run_info(
            mock_config_dir, tmp_path / "empty", mock_cache, tmp_path / "nope.log", snap_dir
        )
        assert "KB" in out

    def test_export_file_bytes_in_listing(self, mock_config_dir, tmp_path):
        """Line 6307: individual export file < 1KB → B suffix in per-file listing."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        # Small file (< 1024 bytes) so it hits the `B` branch
        tiny = _export(tmp_path, b"a" * 100)
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=snap_dir),
        ):
            out = server.config(action="info")
        assert tiny.name in out
        assert "100B" in out or "B)" in out

    def test_export_file_mb_in_listing(self, mock_config_dir, tmp_path):
        """Line 6311: individual export file >= 1MB → MB suffix in per-file listing."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        _export(tmp_path, b"x" * (1024 * 1024 + 1))
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path),
            patch.object(al, "get_recent_entries", return_value=[]),
            patch.object(al, "get_audit_log_path", return_value=tmp_path / "nope.log"),
            patch.object(server, "_get_snapshot_dir", return_value=snap_dir),
        ):
            out = server.config(action="info")
        assert "MB" in out

    def test_audit_log_kb_size(self, mock_config_dir, tmp_path):
        """Line 6334-6335: audit log >= 1KB but < 1MB → KB suffix."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        audit_log_path = tmp_path / "audit.log"
        audit_log_path.write_bytes(b"x" * 1025)  # 1KB+1
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path / "empty"),
            patch.object(al, "get_recent_entries", return_value=[1]),
            patch.object(al, "get_audit_log_path", return_value=audit_log_path),
            patch.object(server, "_get_snapshot_dir", return_value=snap_dir),
        ):
            out = server.config(action="info")
        # Audit log shows KB size
        assert "Audit Log" in out

    def test_audit_log_mb_size(self, mock_config_dir, tmp_path):
        """Line 6336-6337: audit log >= 1MB → MB suffix."""
        mock_cache = MagicMock()
        mock_cache._cache = {}
        mock_cache.cache_file = tmp_path / "tc.json"

        audit_log_path = tmp_path / "audit.log"
        audit_log_path.write_bytes(b"x" * (1024 * 1024 + 1))
        snap_dir = tmp_path / "snaps"
        snap_dir.mkdir()

        from applemusic_mcp import audit_log as al

        with (
            patch.object(server, "get_track_cache", return_value=mock_cache),
            patch.object(paths, "cache_dir", return_value=tmp_path / "empty"),
            patch.object(al, "get_recent_entries", return_value=[1]),
            patch.object(al, "get_audit_log_path", return_value=audit_log_path),
            patch.object(server, "_get_snapshot_dir", return_value=snap_dir),
        ):
            out = server.config(action="info")
        assert "MB" in out


class TestAuthStatusMissingBranch:
    def test_nothing_set_up(self, keychain):
        out = server._config_auth_status()
        assert "import-key" in out and "applemusic-mcp-secure login" in out
        assert "API Connection" not in out


class TestSnapshotListKbSize:
    """Line 6691: _library_snapshot_list _size_str with file between 1KB and 1MB."""

    def test_kb_size_in_list(self, snap_dir):
        b = snap_dir / "snapshot-20240101-000000-baseline.json"
        b.write_bytes(b"x" * 1025)  # between 1KB and 1MB
        out = server._library_snapshot_list()
        assert "KB" in out


class TestSnapshotDeleteInvalidPath:
    """Line 6714: _library_snapshot_delete with path that resolves to empty name."""

    @pytest.mark.usefixtures("upstream_bodies")
    def test_root_slash_gives_invalid_filename(self, snap_dir):
        out = server._library_snapshot_delete("/")
        assert "Invalid filename" in out


# ---------------------------------------------------------------------------
# Permission levels in config
# ---------------------------------------------------------------------------


def _info(tmp_path):
    mock_cache = MagicMock()
    mock_cache._cache = {}
    mock_cache.cache_file = tmp_path / "track_cache.json"
    from applemusic_mcp import audit_log as al

    with (
        patch.object(server, "get_track_cache", return_value=mock_cache),
        patch.object(paths, "cache_dir", return_value=tmp_path),
        patch.object(al, "get_recent_entries", return_value=[]),
        patch.object(al, "get_audit_log_path", return_value=tmp_path / "audit.log"),
        patch.object(server, "_get_snapshot_dir", return_value=tmp_path),
    ):
        return server.config(action="info")


class TestConfigLevel:
    @pytest.mark.parametrize(
        "level,mode,needs",
        [
            ("api", "safari", "browser capability"),
            ("music", "api", "network capability"),
            ("api", "api", "account capability"),
            ("music", "chrome", "browser capability"),
        ],
    )
    def test_set_pref_mode_refuses_above_level(
        self, monkeypatch, production_level, mock_config_dir, level, mode, needs
    ):
        production_level(level)
        # Every way to save goes through these two, whichever function calls them.
        for step in ("open_folder", "write"):
            monkeypatch.setattr(
                paths.Folder, step, lambda *a, **k: pytest.fail("preference was written")
            )
        out = server.config(action="set-pref", preference="mode", string_value=mode)
        assert needs in out

    def test_set_pref_mode_within_level_saves(self, production_level, mock_config_dir):
        production_level("music")
        out = server.config(action="set-pref", preference="mode", string_value="native")
        assert "Updated: mode = native" in out

    @pytest.mark.parametrize(
        "level,line",
        [
            ("music", "Permission level: music (set in the MCP client config)"),
            ("full", "Permission level: api (set in the MCP client config)"),
            (None, "Permission level: music (the default)"),
        ],
    )
    def test_info_shows_level(self, production_level, mock_config_dir, tmp_path, level, line):
        production_level(level)
        assert line in _info(tmp_path)

    def test_info_offers_no_ui_flag(self, monkeypatch, production_level, mock_config_dir, tmp_path):
        """A request made after the start changes nothing and is not echoed."""
        production_level("api")
        monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", "1")
        out = _info(tmp_path)
        assert "Permission level: api (" in out
        assert "UI scripting" not in out

    def test_info_ignores_a_saved_mode_that_is_not_available(
        self, production_level, mock_config_dir, tmp_path
    ):
        (mock_config_dir / "config.json").write_text('{"preferences": {"mode": "safari"}}')
        production_level("music")
        assert "Mode: auto (the saved mode, safari, is ignored" in _info(tmp_path)

    def test_info_warns_music_off_mac(
        self, monkeypatch, production_level, mock_config_dir, tmp_path
    ):
        production_level("music")
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
        assert "needs macOS" in _info(tmp_path)


@pytest.mark.usefixtures("upstream_bodies")
def test_other_files_in_the_cache_folder_are_not_exports(tmp_path):
    """Only names this server writes are listed or cleared."""
    other = tmp_path / "exports" / "notes.csv"
    other.parent.mkdir()
    other.write_text("not ours")
    with patch.object(paths, "cache_dir", return_value=tmp_path):
        out = server.config(action="clear-exports")
    assert "No export files" in out
    assert other.read_text() == "not ours"
