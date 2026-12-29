"""Tests for auth module."""

import json
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from applemusic_mcp import auth
from applemusic_mcp import credential_store as cs


class TestGetConfigDir:
    """Tests for get_config_dir function."""

    def test_creates_directory_if_not_exists(self, mock_config_dir):
        """Should create config directory if it doesn't exist."""
        # Remove the directory first
        import shutil

        shutil.rmtree(mock_config_dir)
        assert not mock_config_dir.exists()

        # Call get_config_dir
        result = auth.get_config_dir()

        assert result.exists()
        assert result.is_dir()

    def test_returns_existing_directory(self, mock_config_dir):
        """Should return existing directory without error."""
        result = auth.get_config_dir()
        assert result == mock_config_dir
        assert result.exists()


class TestLoadConfig:
    """Tests for load_config function."""

    def test_loads_valid_config(self, mock_config_dir, sample_config):
        """Should load valid config file."""
        config_file = mock_config_dir / "config.json"
        with open(config_file, "w") as f:
            json.dump(sample_config, f)

        result = auth.load_config()

        assert result["team_id"] == "TEST_TEAM_ID"
        assert result["key_id"] == "TEST_KEY_ID"

    def test_returns_empty_dict_when_config_missing(self, mock_config_dir):
        """Should return empty dict when config doesn't exist."""
        result = auth.load_config()
        assert result == {}

    def test_raises_on_invalid_json(self, mock_config_dir):
        """Should raise error on invalid JSON."""
        config_file = mock_config_dir / "config.json"
        with open(config_file, "w") as f:
            f.write("not valid json {{{")

        with pytest.raises(json.JSONDecodeError):
            auth.load_config()


class TestDeveloperToken:
    """Made from the stored key, kept in memory for at most one hour."""

    def _claims(self, token):
        return jwt.decode(token, options={"verify_signature": False})

    def test_signs_a_one_hour_token(self, with_key):
        token = auth.get_developer_token()
        assert jwt.get_unverified_header(token) == {
            "alg": "ES256",
            "typ": "JWT",
            "kid": "KEY1234567",
        }
        claims = self._claims(token)
        assert claims["iss"] == "TEAM123456"
        assert claims["exp"] - claims["iat"] == 3600

    def test_is_reused_without_reading_the_key_again(self, with_key):
        first = auth.get_developer_token()
        with_key.calls.clear()
        assert auth.get_developer_token() == first
        assert with_key.calls == []

    def test_is_made_again_before_it_expires(self, with_key, monkeypatch):
        now = time.time()
        first = auth.get_developer_token()
        monkeypatch.setattr(auth.time, "time", lambda: now + 3600 - 4 * 60)
        second = auth.get_developer_token()
        assert second != first
        assert self._claims(second)["exp"] > now + 3600

    def test_no_key_is_a_missing_file_for_callers(self, keychain):
        """The callers that treat "not set up" as normal catch FileNotFoundError."""
        with pytest.raises(FileNotFoundError, match="import-key"):
            auth.get_developer_token()
        assert auth.has_developer_token() is False

    def test_a_failure_leaves_no_old_token(self, with_key, monkeypatch):
        now = time.time()
        auth.get_developer_token()
        monkeypatch.setattr(auth.time, "time", lambda: now + 7200)
        with_key.is_unlocked = False
        with pytest.raises(cs.StoreLocked):
            auth.get_developer_token()
        assert auth._developer_token.get()._token is None

    def test_nothing_is_written_to_disk(self, signed_in, mock_config_dir):
        auth.get_developer_token()
        assert list(mock_config_dir.iterdir()) == []

    def test_old_files_and_key_path_are_not_read(self, mock_config_dir, sample_config, signing_key):
        """Credentials left by the upstream project give no access."""
        (mock_config_dir / "key.p8").write_text(signing_key)
        config = {**sample_config, "private_key_path": str(mock_config_dir / "key.p8")}
        (mock_config_dir / "config.json").write_text(json.dumps(config))
        far = time.time() + 90 * 86400
        for name in ("developer_token", "harvested_token"):
            text = json.dumps({"token": "t", "expires": far})
            (mock_config_dir / f"{name}.json").write_text(text)
        (mock_config_dir / "music_user_token.json").write_text('{"music_user_token": "t"}')

        with pytest.raises(cs.CredentialMissing):
            auth.get_developer_token()
        with pytest.raises(cs.CredentialMissing):
            auth.get_user_token()

    def test_a_key_that_cannot_sign_is_not_quoted(self, keychain):
        cs.get_store().save(cs.PRIVATE_KEY, "FAKE-broken-key", team_id="T", key_id="K")
        with pytest.raises(ValueError, match="does not work") as caught:
            auth.get_developer_token()
        assert "FAKE" not in str(caught.value)
        assert caught.value.__context__ is None and caught.value.__cause__ is None

    def test_sign_in_token_is_separate_and_shorter(self, with_key):
        token = auth.make_sign_in_token("http://127.0.0.1:1")
        claims = self._claims(token)
        assert claims["exp"] - claims["iat"] == 20 * 60
        assert auth._developer_token.get()._token is None


class TestReplaceRefusedToken:
    def test_makes_a_new_one(self, with_key, monkeypatch):
        first = auth.get_developer_token()
        now = time.time()
        monkeypatch.setattr(auth.time, "time", lambda: now + 10)
        second = auth.replace_refused_developer_token(first)
        assert second and second != first
        assert auth.get_developer_token() == second

    def test_another_thread_was_faster(self, with_key):
        current = auth.get_developer_token()
        with_key.calls.clear()
        assert auth.replace_refused_developer_token("the-one-before") == current
        assert with_key.calls == []

    @pytest.mark.parametrize("refused", ["", "not-ours"])
    def test_a_token_not_made_here_is_not_replaced(self, with_key, refused):
        assert auth.replace_refused_developer_token(refused) is None
        assert auth._developer_token.get()._token is None


class TestImportPrivateKey:
    def test_saves_the_key_with_its_ids(self, keychain, signing_key):
        auth.import_private_key(signing_key, " TEAM123456 ", "KEY1234567\n")
        saved = cs.get_store().read(cs.PRIVATE_KEY)
        assert (saved.value, saved.team_id, saved.key_id) == (
            signing_key,
            "TEAM123456",
            "KEY1234567",
        )

    def test_drops_the_token_of_the_old_key(self, with_key, signing_key):
        old = auth.get_developer_token()
        auth.import_private_key(signing_key, "TEAM123456", "KEY7654321")
        new = auth.get_developer_token()
        assert new != old and jwt.get_unverified_header(new)["kid"] == "KEY7654321"

    @pytest.mark.parametrize("ids", [("", "K"), ("T", "  ")])
    def test_needs_both_ids(self, keychain, signing_key, ids):
        with pytest.raises(ValueError, match="both required"):
            auth.import_private_key(signing_key, *ids)
        assert keychain.calls == []

    def test_refuses_what_is_not_a_musickit_key(self, keychain):
        def pem(key, encryption=serialization.NoEncryption()):
            pkcs8 = serialization.PrivateFormat.PKCS8
            return key.private_bytes(serialization.Encoding.PEM, pkcs8, encryption).decode()

        other_curve = pem(ec.generate_private_key(ec.SECP384R1()))
        with_password = pem(
            ec.generate_private_key(ec.SECP256R1()), serialization.BestAvailableEncryption(b"x")
        )
        for text in ("FAKE-not-a-key", "", other_curve, with_password):
            with pytest.raises(ValueError, match="not a MusicKit private key") as caught:
                auth.import_private_key(text, "T", "K")
            assert caught.value.__context__ is None
        assert keychain.calls == []


class TestUserToken:
    """Tests for get_user_token, save_user_token and has_user_token."""

    def test_returns_saved_token(self, keychain, mock_user_token):
        auth.save_user_token(mock_user_token)
        assert auth.get_user_token() == mock_user_token
        assert auth.has_user_token() is True

    def test_is_saved_only_in_the_keychain(self, keychain, mock_config_dir, mock_user_token):
        auth.save_user_token(mock_user_token)
        assert list(keychain.items) == [cs.USER_TOKEN]
        assert list(mock_config_dir.iterdir()) == []

    def test_raises_when_token_missing(self, keychain):
        with pytest.raises(FileNotFoundError, match="applemusic-mcp-secure login"):
            auth.get_user_token()
        assert auth.has_user_token() is False

    @pytest.mark.parametrize("damaged", ["FAKETOKEN\r\n", " FAKE\nTOKEN"])
    def test_whitespace_in_the_token_is_dropped(self, keychain, damaged):
        """requests refuses a header with a line break, and quotes the token in the error."""
        auth.save_user_token(damaged)
        assert auth.get_user_token() == "FAKETOKEN"

    def test_environment_token_is_ignored_and_not_quoted(self, keychain, monkeypatch, caplog):
        monkeypatch.setenv("APPLEMUSIC_USER_TOKEN", "FAKE-from-env")
        assert auth.has_user_token() is False
        with pytest.raises(cs.CredentialMissing):
            auth.get_user_token()
        assert "FAKE" not in caplog.text

    def test_a_blank_env_token_gives_no_warning(self, keychain, monkeypatch, caplog):
        monkeypatch.setenv("APPLEMUSIC_USER_TOKEN", "")
        auth.save_user_token("FAKETOKEN")
        assert auth.get_user_token() == "FAKETOKEN"
        assert caplog.text == ""


class TestCredentialProblem:
    def test_none_when_usable(self, signed_in):
        assert [auth.credential_problem(kind) for kind in cs.KINDS] == [None, None]

    def test_a_locked_keychain_is_not_reported_as_missing(self, signed_in, caplog):
        signed_in.is_unlocked = False
        assert isinstance(auth.credential_problem(cs.USER_TOKEN), cs.StoreLocked)
        assert auth.has_user_token() is False
        assert "locked" in caplog.text

    def test_missing_is_normal_and_not_logged(self, keychain, caplog):
        assert isinstance(auth.credential_problem(cs.USER_TOKEN), cs.CredentialMissing)
        assert auth.has_user_token() is False and auth.has_developer_token() is False
        assert caplog.text == ""

    def test_a_failed_check_at_start_is_returned(self, monkeypatch):
        def refused():
            raise cs.StoreBackendRejected("why")

        monkeypatch.setattr(auth, "get_store", refused)
        assert isinstance(auth.credential_problem(cs.PRIVATE_KEY), cs.StoreBackendRejected)

    def test_another_default_keychain_gives_no_access(self, signed_in):
        """Only the login keychain is used, and nothing is read from another one."""
        signed_in.is_login = False
        signed_in.calls.clear()
        for use in (auth.get_user_token, auth.get_developer_token):
            with pytest.raises(cs.StoreStateUnknown) as caught:
                use()
            assert "login" in str(caught.value)
        with pytest.raises(cs.StoreStateUnknown):
            auth.save_user_token("FAKE-new")
        assert signed_in.calls == []


class TestConfigExample:
    """The shipped config.example.json must not enable surprising behavior when
    copied verbatim (security issue #32)."""

    def test_auto_add_defaults_off(self):
        example = Path(__file__).resolve().parent.parent / "config.example.json"
        data = json.loads(example.read_text())
        assert data.get("preferences", {}).get("auto_add") is False, (
            "config.example.json must ship auto_add=false to match the safe " "code default"
        )


class TestGetUserPreferences:
    """Tests for get_user_preferences function."""

    def test_returns_defaults_when_no_config(self, mock_config_dir):
        """Should return default preferences when config doesn't exist."""
        prefs = auth.get_user_preferences()

        assert prefs["fetch_explicit"] is False
        assert prefs["clean_only"] is False

    def test_returns_defaults_when_no_preferences_section(self, mock_config_dir, sample_config):
        """Should return defaults when preferences section missing."""
        config_file = mock_config_dir / "config.json"
        with open(config_file, "w") as f:
            json.dump(sample_config, f)

        prefs = auth.get_user_preferences()

        assert prefs["fetch_explicit"] is False
        assert prefs["clean_only"] is False

    def test_returns_configured_preferences(self, mock_config_dir, sample_config):
        """Should return configured preferences when set."""
        config = sample_config.copy()
        config["preferences"] = {
            "fetch_explicit": True,
            "clean_only": False,
        }
        config_file = mock_config_dir / "config.json"
        with open(config_file, "w") as f:
            json.dump(config, f)

        prefs = auth.get_user_preferences()

        assert prefs["fetch_explicit"] is True
        assert prefs["clean_only"] is False

    def test_handles_partial_preferences(self, mock_config_dir, sample_config):
        """Should use defaults for missing preference keys."""
        config = sample_config.copy()
        config["preferences"] = {
            "fetch_explicit": True,
            # clean_only not set
        }
        config_file = mock_config_dir / "config.json"
        with open(config_file, "w") as f:
            json.dump(config, f)

        prefs = auth.get_user_preferences()

        assert prefs["fetch_explicit"] is True
        assert prefs["clean_only"] is False  # default


def test_config_survives_another_thread_that_empties_the_cache(mock_config_dir, monkeypatch):
    """MCP 2 runs tools in threads: one can empty the cache while another one reads it."""
    config_file = mock_config_dir / "config.json"
    config_file.write_text('{"preferences": {"clean_only": true}}')
    modified = config_file.stat().st_mtime

    class EmptiedWhileRead(tuple):
        def __getitem__(self, index):
            monkeypatch.setattr(auth, "_config_cache", None)
            return super().__getitem__(index)

    cached = EmptiedWhileRead((modified, {"preferences": {"clean_only": True}}))
    monkeypatch.setattr(auth, "_config_cache", cached)
    assert auth.get_user_preferences()["clean_only"] is True
