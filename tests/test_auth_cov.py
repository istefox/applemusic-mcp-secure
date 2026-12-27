"""Coverage-completion tests for applemusic_mcp.auth: configuration and
preferences. Credentials are in test_auth.py, the sign-in page in test_sign_in.py.
"""

import json

import pytest

from applemusic_mcp import auth


# --------------------------------------------------------------------------- #
# get_config_dir / load_config caching                                         #
# --------------------------------------------------------------------------- #
class TestGetConfigDir:
    def test_chmod_oserror_is_swallowed(self, mock_config_dir, monkeypatch):
        """A platform/FS that rejects chmod must not break dir creation."""
        mock_config_dir.chmod(0o755)
        calls = []

        def boom(*a, **k):
            calls.append(a)
            raise OSError("no chmod here")

        monkeypatch.setattr(auth.paths.os, "fchmod", boom)
        assert auth.get_config_dir() == mock_config_dir
        assert calls


class TestLoadConfigCaching:
    def test_caches_by_mtime(self, mock_config_dir, monkeypatch):
        monkeypatch.setattr(auth, "_config_cache", None)
        (mock_config_dir / "config.json").write_text(json.dumps({"a": 1}))
        first = auth.load_config()
        # Same mtime → identical cached object returned (line 290).
        assert auth.load_config() is first

    def test_missing_config_resets_cache(self, mock_config_dir, monkeypatch):
        monkeypatch.setattr(auth, "_config_cache", ("x", {"stale": True}))
        assert auth.load_config() == {}
        assert auth._config_cache is None

    def test_a_config_that_cannot_be_checked_is_not_read(
        self, mock_config_dir, tmp_path, monkeypatch
    ):
        """The file is opened before it is trusted, so a link never gets parsed."""
        target = tmp_path / "elsewhere.json"
        target.write_text(json.dumps({"ok": 1}))
        (mock_config_dir / "config.json").symlink_to(target)
        monkeypatch.setattr(auth, "_config_cache", None)
        with pytest.raises(auth.paths.PathRefused):
            auth.load_config()
        assert auth._config_cache is None


# --------------------------------------------------------------------------- #
# get_user_preferences — defaults, platform, error branch                      #
# --------------------------------------------------------------------------- #
class TestGetUserPreferences:
    def test_all_defaults(self, mock_config_dir):
        prefs = auth.get_user_preferences()
        assert prefs["fetch_explicit"] is False
        assert prefs["clean_only"] is False
        assert prefs["auto_add"] is False
        assert prefs["storefront"] == "us"
        assert prefs["mode"] == "auto"
        # Single mode now; playback follows it and token storage is auto by platform.
        assert "playback" not in prefs
        assert "secure_storage" not in prefs

    def test_error_in_load_config_yields_defaults(self, mock_config_dir, monkeypatch):
        """load_config raising JSONDecodeError → defaults (lines 310-311)."""
        (mock_config_dir / "config.json").write_text("{invalid json")
        monkeypatch.setattr(auth, "_config_cache", None)
        prefs = auth.get_user_preferences()
        assert prefs["storefront"] == "us"  # fell through to defaults
