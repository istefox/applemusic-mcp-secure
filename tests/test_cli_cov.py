"""Full-coverage unit tests for applemusic_mcp.cli.

The keychain is the in-memory one of conftest; no token, network or browser is real.
"""

import io
import json
import runpy
import sys
import types

import pytest

from applemusic_mcp import auth, browser, cli, paths
from applemusic_mcp import credential_store as cs
from applemusic_mcp.sign_in import SignInIncomplete

from .fake_keychain import DELETE_DENIED


def run(monkeypatch, *argv):
    """Run a command as the user would, and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", *argv])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    return stop.value.code


def answers(monkeypatch, *lines):
    left = iter(lines)
    monkeypatch.setattr("builtins.input", lambda *a: next(left))


def stdin(monkeypatch, data=b"", tty=False):
    stream = io.TextIOWrapper(io.BytesIO(data))
    stream.isatty = lambda: tty
    monkeypatch.setattr(sys, "stdin", stream)


@pytest.fixture
def cleared(monkeypatch):
    """Records a removal of the browser session, which these commands leave alone."""
    calls = []
    monkeypatch.setattr(browser, "clear_session", lambda: calls.append(1))
    return calls


# --- import-key ------------------------------------------------------------

IDS = ("--team-id", "TEAM123456", "--key-id", "KEY1234567")


@pytest.fixture
def key_file(tmp_path, signing_key):
    path = tmp_path / "AuthKey_KEY1234567.p8"
    path.write_text(signing_key)
    return path


def test_import_key_from_a_file(monkeypatch, capsys, keychain, key_file, signing_key):
    assert run(monkeypatch, "import-key", str(key_file), *IDS) == 0
    assert cs.get_store().read(cs.PRIVATE_KEY).value == signing_key
    assert key_file.exists()  # deleting it is the user's decision
    out = capsys.readouterr().out
    assert f"still on disk: {key_file}" in out and "Trash" in out and "backups" in out
    assert "PRIVATE KEY-----" not in out


@pytest.mark.parametrize("available", [True, False])
def test_import_key_names_the_sign_in_only_if_it_works(
    monkeypatch, capsys, keychain, key_file, available
):
    monkeypatch.setattr(cli.sign_in, "AVAILABLE", available)
    assert run(monkeypatch, "import-key", str(key_file), *IDS) == 0
    assert ("applemusic-mcp-secure login" in capsys.readouterr().out) is available


def test_import_key_asks_for_missing_ids(monkeypatch, keychain, key_file):
    answers(monkeypatch, "TEAM", "KEY")
    assert run(monkeypatch, "import-key", str(key_file)) == 0
    saved = cs.get_store().read(cs.PRIVATE_KEY)
    assert (saved.team_id, saved.key_id) == ("TEAM", "KEY")


def test_import_key_from_stdin(monkeypatch, capsys, keychain, signing_key):
    stdin(monkeypatch, signing_key.encode())
    assert run(monkeypatch, "import-key", "-", *IDS) == 0
    assert cs.get_store().read(cs.PRIVATE_KEY).value == signing_key
    assert "still on disk, delete it" in capsys.readouterr().out


def test_import_key_is_not_typed_in_the_terminal(monkeypatch, capsys, keychain):
    stdin(monkeypatch, tty=True)
    assert run(monkeypatch, "import-key", "-", *IDS) == 1
    assert "pipe" in capsys.readouterr().out and keychain.calls == []


def test_import_key_from_stdin_needs_both_ids(monkeypatch, capsys, keychain, signing_key):
    stdin(monkeypatch, signing_key.encode())
    assert run(monkeypatch, "import-key", "-", "--team-id", "T") == 1
    assert "--key-id" in capsys.readouterr().out and keychain.calls == []


@pytest.mark.parametrize("content", [b"FAKE-secret", b"\xff\xfeFAKE", b"FAKE" * 20_000])
def test_import_key_refuses_other_files(monkeypatch, capsys, keychain, tmp_path, content):
    path = tmp_path / "other"
    path.write_bytes(content)
    assert run(monkeypatch, "import-key", str(path), *IDS) == 1
    out = capsys.readouterr().out
    assert "Error" in out and "FAKE" not in out
    assert keychain.items == {}


def test_import_key_file_not_found(monkeypatch, capsys, keychain, tmp_path):
    assert run(monkeypatch, "import-key", str(tmp_path / "none"), *IDS) == 1
    assert "cannot be read" in capsys.readouterr().out


def test_import_key_reports_a_refused_save(monkeypatch, capsys, keychain, key_file):
    keychain.is_unlocked = False
    assert run(monkeypatch, "import-key", str(key_file), *IDS) == 1
    out = capsys.readouterr().out
    assert "locked" in out and "stored" not in out


def test_import_key_display_contract(monkeypatch, capsys, keychain, key_file):
    def refused(message):
        def fail(*args, **kwargs):
            raise ValueError(message)

        return fail

    monkeypatch.setattr(auth, "get_developer_token", refused("Not usable. token=SENTINEL"))
    assert run(monkeypatch, "import-key", str(key_file), *IDS) == 1
    assert capsys.readouterr().out == "Error: Not usable. token=[REDACTED]\n"

    def unreadable(*args, **kwargs):
        raise OSError(5, "Input/output error, token=SENTINEL")

    monkeypatch.setattr(cli, "open", unreadable, raising=False)
    assert run(monkeypatch, "import-key", str(key_file), *IDS) == 1
    out = capsys.readouterr().out
    assert out == "Error: the key file cannot be read (Input/output error, token=[REDACTED]).\n"


# --- login -----------------------------------------------------------------


@pytest.fixture
def page(monkeypatch):
    """The sign-in page, open for use and never really started."""
    started = []
    monkeypatch.setattr(cli.sign_in, "AVAILABLE", True)
    monkeypatch.setattr(cli.sign_in, "run", lambda: started.append(True))
    return started


@pytest.mark.parametrize("command", ["login", "signin"])  # the old name too
def test_login_is_closed_until_its_gate_has_passed(monkeypatch, capsys, keychain, command):
    assert cli.sign_in.AVAILABLE is False
    monkeypatch.setattr(cli.sign_in, "run", lambda: pytest.fail("page started"))
    monkeypatch.setenv("AVAILABLE", "1")
    assert run(monkeypatch, command) == 1
    assert "not available in this version yet" in capsys.readouterr().out
    assert keychain.calls == []


def test_login_runs_the_local_page(monkeypatch, page):
    assert run(monkeypatch, "login") == 0
    assert run(monkeypatch, "signin") == 0  # the old name
    assert len(page) == 2


@pytest.mark.parametrize("port", ["9000", "0"])
def test_login_has_no_fixed_port(monkeypatch, capsys, page, port):
    assert run(monkeypatch, "login", "--port", port) == 1
    assert "random free port" in capsys.readouterr().out
    assert page == []


@pytest.mark.parametrize(
    "error", [ValueError("why"), cs.StoreLocked("why"), OSError("why"), SignInIncomplete("why")]
)
def test_login_says_why_it_failed(monkeypatch, capsys, page, error):
    def refused():
        raise error

    monkeypatch.setattr(cli.sign_in, "run", refused)
    assert run(monkeypatch, "login") == 1
    out = capsys.readouterr().out
    assert out.startswith("Error: ") and out.rstrip().endswith("why")


def test_login_without_a_key_points_to_import_key(monkeypatch, capsys, keychain):
    monkeypatch.setattr(cli.sign_in, "AVAILABLE", True)
    assert run(monkeypatch, "login") == 1
    assert "import-key" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--safari", "--chrome", "--dev"])
def test_removed_ways_to_sign_in_say_what_to_use(monkeypatch, capsys, keychain, option):
    monkeypatch.setattr(cli.sign_in, "run", lambda: pytest.fail("page started"))
    assert run(monkeypatch, "login", option) == 1
    out = capsys.readouterr().out
    assert "not available" in out and "applemusic-mcp-secure login" in out
    assert ("import-key" in out) == (option == "--dev")
    assert keychain.calls == []


# --- logout ----------------------------------------------------------------


def test_logout_keeps_the_key(monkeypatch, capsys, signed_in, cleared):
    assert run(monkeypatch, "logout") == 0
    assert list(signed_in.items) == [cs.PRIVATE_KEY]
    out = capsys.readouterr().out
    assert not cleared and "Signed out" in out
    assert "Apps with Access" in out and "one hour" in out


def test_logout_when_not_signed_in(monkeypatch, capsys, keychain, cleared):
    assert run(monkeypatch, "logout") == 0
    out = capsys.readouterr().out
    assert "none stored" in out and "revoke" not in out


def test_logout_refused_is_not_reported_as_done(monkeypatch, capsys, signed_in, cleared):
    signed_in.fail["delete"] = [DELETE_DENIED]
    assert run(monkeypatch, "logout") == 1
    out = capsys.readouterr().out
    assert "NOT deleted" in out and "Signed out" not in out


# --- reset -----------------------------------------------------------------


@pytest.mark.parametrize("command", [("logout",), ("reset", "--force")], ids=["logout", "reset"])
def test_delete_display_contract(monkeypatch, capsys, signed_in, cleared, command):
    def refused(kind):
        raise cs.StoreAccessDenied("The keychain refused. token=SENTINEL")

    with monkeypatch.context() as patched:
        patched.setattr(cs.get_store(), "delete", refused)
        assert run(patched, *command) == 1
    out = capsys.readouterr().out
    assert "NOT deleted. StoreAccessDenied: The keychain refused. token=[REDACTED]\n" in out
    assert "SENTINEL" not in out
    assert run(monkeypatch, *command) == 0


def test_reset_asks_first(monkeypatch, capsys, signed_in, cleared):
    stdin(monkeypatch)  # not a terminal: nobody can answer
    assert run(monkeypatch, "reset") == 1
    out = capsys.readouterr().out
    assert "ONLY copy" in out and "--force" in out
    assert len(signed_in.items) == 2 and not cleared


@pytest.mark.parametrize("answer,code,left", [("yes", 0, 0), ("y", 1, 2), ("", 1, 2)])
def test_reset_confirmation(monkeypatch, signed_in, cleared, answer, code, left):
    stdin(monkeypatch, tty=True)
    answers(monkeypatch, answer)
    assert run(monkeypatch, "reset") == code
    assert len(signed_in.items) == left


def test_reset_deletes_everything_and_says_how_to_revoke(monkeypatch, capsys, signed_in, cleared):
    assert run(monkeypatch, "reset", "--force") == 0
    assert signed_in.items == {} and not cleared
    out = capsys.readouterr().out
    assert "browser profile left by an older version is not touched" in out
    assert "Keys, select the key, Revoke" in out and "Apps with Access" in out
    assert "Reset complete" in out


def test_deleting_the_items_drops_the_developer_token(signed_in):
    auth.get_developer_token()
    assert cli._delete_items(cs.KINDS)[1]
    assert auth._developer_token.get()._token is None


def test_reset_tries_every_item(monkeypatch, capsys, signed_in, cleared):
    signed_in.fail["delete"] = [DELETE_DENIED]
    assert run(monkeypatch, "reset", "--force") == 1
    assert list(signed_in.items) == [cs.KINDS[0]]  # the second one was still tried
    out = capsys.readouterr().out
    assert "NOT deleted" in out and "INCOMPLETE" in out and "Reset complete" not in out


def test_reset_deletes_the_settings_after_the_items(
    monkeypatch, capsys, signed_in, cleared, mock_config_dir
):
    """ADR 0003: the sign-ins and config.json, nothing else in the folder."""
    config, other = mock_config_dir / "config.json", mock_config_dir / "other.txt"
    config.write_text("{}")
    other.write_text("mine")
    signed_in.fail["delete"] = [DELETE_DENIED]
    assert run(monkeypatch, "reset", "--force") == 1
    assert config.exists() and "config.json stays" in capsys.readouterr().out
    assert run(monkeypatch, "reset", "--force") == 0
    assert not config.exists() and other.read_text() == "mine"
    assert "deletes config.json" in capsys.readouterr().out


UPSTREAM_MARKER = "applemusic-mcp-owner"


def _state(folder):
    """Every file with its content, and the mode of the folder."""
    files = {p.name: p.read_bytes() for p in folder.iterdir()}
    return files, folder.stat().st_mode


def _started_with(monkeypatch, folder):
    """``auth`` reads the variables once, at import: give it what a new process has."""
    assert paths.config_dir() == folder
    monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", folder)


def _own_folder(tmp_path):
    folder = tmp_path / "home" / ".config" / "applemusic-mcp-secure"
    paths.ensure_root(folder, "config")
    return folder


@pytest.mark.parametrize(
    "case", ["old marker", "both markers", "default", "default, other HOME", "link", "missing"]
)
def test_reset_refuses_the_config_folder_of_the_original_project(
    monkeypatch, capsys, signed_in, cleared, tmp_path, case
):
    """Before the question, the keychain and any change to the folder."""
    home = tmp_path / "home"
    theirs = home / ".config" / "applemusic-mcp"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("APPLEMUSIC_MCP_HOME", raising=False)
    chosen = theirs
    if case in ("old marker", "both markers"):
        chosen = tmp_path / "moved" / "music"
        # What the original project writes: right for this role and this very folder.
        paths.ensure_root(chosen, "config")
        (chosen / paths.MARKER_NAME).rename(chosen / UPSTREAM_MARKER)
        if case == "both markers":
            (chosen / paths.MARKER_NAME).write_text("{}")
    elif case == "link":
        theirs.mkdir(parents=True)
        chosen = tmp_path / "alias"
        chosen.symlink_to(theirs)
    elif case != "missing":
        theirs.mkdir(parents=True)
    if case == "default, other HOME":  # the account still has its own home folder
        account = types.SimpleNamespace(pw_dir=str(home))
        monkeypatch.setattr("pwd.getpwuid", lambda uid: account)
        monkeypatch.setenv("HOME", str(tmp_path))
    if case != "missing":
        (chosen / "config.json").write_text("{}")
        chosen.chmod(0o755)
    monkeypatch.setenv("APPLEMUSIC_CONFIG_DIR", str(chosen))
    _started_with(monkeypatch, chosen)
    before = _state(chosen) if case != "missing" else None
    items = dict(signed_in.items)
    signed_in.calls.clear()

    assert run(monkeypatch, "reset", "--force") == 2

    said = capsys.readouterr()
    assert "project" in said.err and str(tmp_path) not in said.err and said.out == ""
    assert signed_in.items == items and signed_in.calls == []
    assert (_state(chosen) if case != "missing" else None) == before
    assert chosen.exists() is (case != "missing")


def test_reset_refuses_two_ownership_files_in_the_default_folder(
    monkeypatch, capsys, signed_in, tmp_path
):
    """Not even this project's own file makes such a folder clear."""
    monkeypatch.delenv("APPLEMUSIC_CONFIG_DIR", raising=False)
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(tmp_path / "home"))
    folder = _own_folder(tmp_path)
    _started_with(monkeypatch, folder)
    (folder / UPSTREAM_MARKER).write_text("{}")
    (folder / "config.json").write_text("{}")
    before = _state(folder)
    signed_in.calls.clear()
    assert run(monkeypatch, "reset", "--force") == 2
    assert "two projects" in capsys.readouterr().err
    assert _state(folder) == before and signed_in.calls == [] and len(signed_in.items) == 2


@pytest.mark.parametrize("case", ["own", "custom without a marker"])
def test_reset_still_works_on_other_folders(monkeypatch, signed_in, cleared, tmp_path, case):
    if case == "own":
        monkeypatch.delenv("APPLEMUSIC_CONFIG_DIR", raising=False)
        monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(tmp_path / "home"))
        folder = _own_folder(tmp_path)
    else:
        folder = tmp_path / "my music settings"
        folder.mkdir()
        monkeypatch.setenv("APPLEMUSIC_CONFIG_DIR", str(folder))
    _started_with(monkeypatch, folder)
    # The original project's folder may be there as well. It stays as it is.
    theirs = tmp_path / "home" / ".config" / "applemusic-mcp"
    theirs.mkdir(parents=True)
    (theirs / "config.json").write_text("theirs")
    kept = _state(theirs)
    (folder / "config.json").write_text("{}")
    assert run(monkeypatch, "reset", "--force") == 0
    assert signed_in.items == {} and not (folder / "config.json").exists()
    assert _state(theirs) == kept


def test_the_guard_leaves_an_unusable_home_to_the_check_of_the_folders(monkeypatch, signed_in):
    monkeypatch.setenv("APPLEMUSIC_CONFIG_DIR", "~nobody-has-this-name/x")
    signed_in.calls.clear()
    assert run(monkeypatch, "reset", "--force") == 2
    assert signed_in.calls == []


@pytest.fixture
def full_reset_here(tmp_path, monkeypatch):
    """Let ``reset --all --force`` run in this process, with the phrase typed."""
    # Not tmp_path itself: a fixture already made an unmarked cache directory there.
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(tmp_path / "home"))
    from applemusic_mcp import browser

    monkeypatch.setattr(browser._engine, "shutdown", lambda: None)
    monkeypatch.setattr(cli, "_is_terminal", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: cli._FULL_RESET_PHRASE)


def test_reset_all_wipes_all_state_dirs(monkeypatch, capsys, signed_in, full_reset_here):
    """reset --all --force removes every state root (full uninstall) and both keychain
    items, once a person confirms it. test_reset_ownership.py covers what it refuses."""
    from applemusic_mcp import paths

    for role, root in zip(paths.ROLES, paths.all_state_dirs()):
        paths.ensure_root(root, role)
    (paths.config_dir() / "AuthKey_TEST.p8").write_text("x")
    assert run(monkeypatch, "reset", "--all", "--force") == 0
    assert all(not d.exists() for d in paths.all_state_dirs())
    assert signed_in.items == {}
    out = capsys.readouterr().out
    assert "ONLY copy" in out and "Keys, select the key, Revoke" in out
    assert "Full reset complete" in out and "applemusic-mcp-secure login" not in out


def test_reset_all_without_the_config_directory_leaves_the_keychain_alone(
    monkeypatch, capsys, signed_in, cleared, full_reset_here
):
    """Not even a lookup. The plain reset it names then does delete the items."""
    from applemusic_mcp import paths

    paths.ensure_root(paths.cache_dir(), "cache")
    before = dict(signed_in.items)
    signed_in.calls.clear()
    assert run(monkeypatch, "reset", "--all", "--force") == 0
    assert signed_in.items == before and signed_in.calls == []
    assert not paths.cache_dir().exists()
    out = capsys.readouterr().out
    assert "`applemusic-mcp-secure reset`" in out and "is not read or changed" in out
    assert "Full reset complete" not in out

    stdin(monkeypatch, tty=True)
    answers(monkeypatch, "yes")
    assert run(monkeypatch, "reset") == 0
    assert signed_in.items == {}
    assert capsys.readouterr().out.count(": deleted") == 2


def test_reset_all_without_any_directory_still_names_the_plain_reset(
    monkeypatch, capsys, signed_in, full_reset_here
):
    from applemusic_mcp import paths

    assert not any(d.exists() for d in paths.all_state_dirs())
    before = dict(signed_in.items)
    signed_in.calls.clear()
    assert run(monkeypatch, "reset", "--all", "--force") == 1
    assert signed_in.items == before and signed_in.calls == []
    out = capsys.readouterr().out
    assert "Nothing was deleted" in out and "`applemusic-mcp-secure reset`" in out


def test_reset_all_stops_at_an_item_that_stays(monkeypatch, capsys, signed_in, full_reset_here):
    """What was deleted before it is still reported, with how to revoke it."""
    from applemusic_mcp import paths

    for role, root in zip(paths.ROLES, paths.all_state_dirs()):
        paths.ensure_root(root, role)
    signed_in.fail["delete"] = [None, DELETE_DENIED]
    assert run(monkeypatch, "reset", "--all", "--force") == 2
    assert list(signed_in.items) == [cs.KINDS[1]]
    assert all(d.exists() for d in paths.all_state_dirs())
    out = capsys.readouterr().out
    assert "MusicKit private key: deleted" in out and "Music User Token: NOT deleted" in out
    assert "Keys, select the key, Revoke" in out and "Apps with Access" not in out
    assert "incomplete" in out and "Full reset complete" not in out


def test_reset_all_without_force_only_explains(monkeypatch, capsys, signed_in):
    before = dict(signed_in.items)
    signed_in.calls.clear()
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked"))
    assert run(monkeypatch, "reset", "--all") == 1
    assert signed_in.items == before and signed_in.calls == []
    out = capsys.readouterr().out
    assert "FULL UNINSTALL" in out and "--force" in out


# --- status ----------------------------------------------------------------


def _status(monkeypatch, start, level="api"):
    """Run `status` in a new process. Any request fails the test, at every level."""
    from applemusic_mcp import transport

    monkeypatch.setattr(transport, "_send", lambda *a, **k: pytest.fail("a request was sent"))
    start(level)
    return cli.cmd_status(None)


def test_status_with_both_credentials(
    monkeypatch, capsys, production_level, signed_in, mock_user_token
):
    """The catalog is on, and account data stays off."""
    assert _status(monkeypatch, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: Apple developer credential (" in out
    assert "not checked with Apple" in out
    assert "Apple Music catalog: enabled" in out
    assert "Apple Music account data: disabled (personal data online" in out
    assert "a saved Music User Token is not used" in out
    assert mock_user_token not in out


def test_status_without_credentials(monkeypatch, capsys, production_level, keychain):
    assert _status(monkeypatch, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: no usable Apple developer credential" in out
    assert "Apple Music catalog: disabled (no usable Apple developer credential is stored)" in out
    assert "Public iTunes Search: enabled" in out  # it needs no credential


def test_status_ignores_the_files_of_an_older_version(
    monkeypatch, capsys, production_level, keychain, mock_config_dir
):
    """No fallback: a token in a file is no credential, and its value is not shown."""
    for name in ("developer_token", "harvested_token", "music_user_token"):
        content = {"token": "D-SECRET", "music_user_token": "U-SECRET", "expires": 9999999999}
        (mock_config_dir / f"{name}.json").write_text(json.dumps(content))
    assert _status(monkeypatch, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: no usable Apple developer credential" in out
    assert "Safari, Chrome and web sign-in: disabled (" in out
    assert "applemusic-mcp-secure login" not in out and "SECRET" not in out


def test_status_names_a_locked_keychain(monkeypatch, capsys, production_level, signed_in):
    """Not "no credential": that would send the user to import the key again."""
    signed_in.is_unlocked = False
    assert _status(monkeypatch, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: could not be read (" in out and "locked" in out
    assert "Apple Music catalog: disabled" in out


def test_status_at_music_does_not_look(monkeypatch, capsys, production_level, signed_in):
    signed_in.calls.clear()
    assert _status(monkeypatch, production_level, None) == 0
    assert "Credentials: not looked up" in capsys.readouterr().out
    assert signed_in.calls == []


def test_status_reports_an_unexpected_store_error(monkeypatch, capsys, production_level):
    from applemusic_mcp import auth

    def boom():
        raise RuntimeError("store down")

    monkeypatch.setattr(auth, "official_tier", boom)
    assert _status(monkeypatch, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: could not be read (" in out
    assert "Apple Music catalog: disabled" in out


# --- serve -----------------------------------------------------------------


def test_serve(monkeypatch):
    called = {}
    fake_server = types.SimpleNamespace(main=lambda: called.setdefault("ran", True))
    monkeypatch.setitem(sys.modules, "applemusic_mcp.server", fake_server)
    cli.cmd_serve(None)
    assert called["ran"]


# --- main() dispatch -------------------------------------------------------


@pytest.mark.parametrize(
    "argv,fn",
    [
        (["import-key", "k.p8"], "cmd_import_key"),
        (["login"], "cmd_login"),
        (["signin"], "cmd_login"),  # hidden alias
        (["logout"], "cmd_logout"),
        (["status"], "cmd_status"),
        (["reset"], "cmd_reset"),
    ],
)
def test_main_dispatch_exits(monkeypatch, argv, fn):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure"] + argv)
    monkeypatch.setattr(cli, fn, lambda args: 0)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0


def test_main_serve_no_exit(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "serve"])
    ran = {}
    monkeypatch.setattr(cli, "cmd_serve", lambda args: ran.setdefault("y", True))
    cli.main()  # serve does not sys.exit
    assert ran["y"]


def test_main_no_command_prints_help(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert "usage" in capsys.readouterr().out.lower()


def test_dunder_main_entrypoint(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "status"])
    monkeypatch.setattr(cli, "cmd_status", lambda args: 0)
    with pytest.raises(SystemExit):
        runpy.run_module("applemusic_mcp.cli", run_name="__main__")


def test_serve_does_not_touch_the_keychain_at_start(monkeypatch, keychain):
    from applemusic_mcp import server

    # Starting rewrites the tools of the app, so it gets one of its own: the shared app
    # would stay read-only for the tests that run after this one.
    ran = []
    app = types.SimpleNamespace(
        run=lambda *a, **k: ran.append(1),
        add_tool=lambda *a, **k: None,
        remove_tool=lambda name: None,
    )
    monkeypatch.setattr(server, "mcp", app)
    monkeypatch.setattr(cs, "_store", None)  # building it would hit conftest's guard
    cli.cmd_serve(None)
    assert ran and keychain.calls == []


def test_reset_all_keeps_files_of_other_programs(tmp_path, monkeypatch, capsys):
    """One foreign file stops the whole reset: ours next to it stay as well."""
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(tmp_path / "home"))
    from applemusic_mcp import paths

    monkeypatch.setattr(cli, "_is_terminal", lambda stream: True)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked"))
    paths.ensure_root(paths.cache_dir(), "cache")
    ours = paths.cache_dir() / "songs_20260101_101010.csv"
    ours.write_text("x")
    other = paths.cache_dir() / "notes.txt"
    other.write_text("mine")
    assert cli.cmd_reset(types.SimpleNamespace(force=True, all=True)) == 1
    out = capsys.readouterr().out
    assert "Nothing was deleted" in out and "'notes.txt'" in out
    assert other.read_text() == "mine" and ours.read_text() == "x"


# ---------------------------------------------------------------------------
# serve --level / --allow-ui
# ---------------------------------------------------------------------------


def _fake_server(monkeypatch, main):
    monkeypatch.setitem(sys.modules, "applemusic_mcp.server", types.SimpleNamespace(main=main))


def _serve(monkeypatch, *options):
    """Run `serve` and return the record the server would start with."""
    from applemusic_mcp import capabilities

    seen = []
    _fake_server(monkeypatch, lambda: seen.append(capabilities._frozen))
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "serve", *options])
    cli.main()
    return seen[0]


def test_serve_level_is_settled_before_the_server_starts(monkeypatch, production_level):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "music")  # the option wins
    level = _serve(monkeypatch, "--level", " API ")
    assert (level.name, level.network, level.web, level.ui) == ("api", True, False, False)


def test_serve_without_level_is_music(monkeypatch, production_level):
    level = _serve(monkeypatch)
    assert (level.name, level.network, level.web, level.ui) == ("music", False, False, False)
    assert not level.explicit


def test_serve_allow_ui_exits_2(monkeypatch, capsys, production_level):
    _fake_server(monkeypatch, lambda: pytest.fail("server started"))
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "serve", "--level", "api", "--allow-ui"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    captured = capsys.readouterr()
    assert "Accessibility" in captured.err and "disabled" in captured.err
    assert captured.out == ""


def test_serve_bad_level_exits_2(monkeypatch, capsys, production_level):
    _fake_server(monkeypatch, lambda: pytest.fail("server started"))
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "serve", "--level", "apis"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    assert "Choose one of: music, api." in capsys.readouterr().err


def test_status_shows_level(monkeypatch, capsys, production_level):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    assert _status(monkeypatch, production_level, None) == 0
    assert "Permission level: api (set when the server started)" in capsys.readouterr().out


def test_status_display_contract(monkeypatch, capsys, production_level):
    def refused(*args):
        raise ValueError("Unknown level. token=SENTINEL")

    monkeypatch.setattr(cli.access_report, "report", refused)
    assert run(monkeypatch, "status") == 0
    out = capsys.readouterr().out
    assert "Permission level: invalid (Unknown level. token=[REDACTED])\n" in out


def test_status_explains_an_invalid_setting(monkeypatch, capsys, production_level):
    """The server refuses to start on it, so status is where the user finds out why."""
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "apis")
    assert cli.cmd_status(None) == 0
    assert "Permission level: invalid (Unknown level 'apis'" in capsys.readouterr().out


# --- migrate-legacy ----------------------------------------------------------


def test_migrate_legacy_runs_before_the_folders_are_prepared(monkeypatch, capsys):
    """It has to work when the settings stop the server, and it must not create folders."""

    def refuse():
        raise AssertionError("pin creates folders and changes their mode")

    monkeypatch.setattr(cli.paths, "pin", refuse)
    stdin(monkeypatch)
    assert run(monkeypatch, "migrate-legacy") == 2
    assert "needs a person at a terminal" in capsys.readouterr().err


def test_an_unknown_argument_of_another_command_is_still_named(monkeypatch, capsys):
    assert run(monkeypatch, "status", "--unknown") == 2
    assert "unrecognized arguments: --unknown" in capsys.readouterr().err
