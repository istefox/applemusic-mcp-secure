"""Full-coverage unit tests for applemusic_mcp.cli (the slim 5-verb CLI).

Everything is mocked at the boundary (auth/browser/server/requests/input), so
no real tokens, network, or browser are touched.
"""

import runpy
import sys
import types

import pytest

from applemusic_mcp import cli


def _args(**kw):
    """Build an argparse-like namespace with CLI defaults."""
    base = dict(
        dev=False, team_id=None, key_id=None, key_path=None, days=180, port=8765, force=False
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


# --- login (web) -----------------------------------------------------------
# The browser sign-ins are dormant: these tests run with the hand-built record of
# conftest, which allows them.


@pytest.mark.parametrize("flags", [{}, {"safari": True}, {"chrome": True}])
@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_login_without_dev_is_refused(monkeypatch, capsys, production_level, system, flags):
    """No startup level brings a browser sign-in back, whatever the flag."""

    def used(*args, **kwargs):
        pytest.fail("a browser route was used")

    monkeypatch.setattr("platform.system", lambda: system)
    monkeypatch.setattr(cli, "_login_safari", used)
    monkeypatch.setattr(cli, "_login_chrome", used)
    production_level("full")
    assert cli.cmd_login(_args(dev=False, **flags)) == 1
    out = capsys.readouterr().out
    assert "Signing in through a browser is not available (browser capability)" in out
    assert "applemusic-mcp login --dev" in out


def test_login_web_delegates_to_browser(monkeypatch):
    """Off macOS, plain `login` uses the Chrome web flow."""
    called = {}

    def fake_signin():
        called["signin"] = True
        return 0

    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setitem(
        sys.modules,
        "applemusic_mcp.browser",
        types.SimpleNamespace(
            _cli_signin=fake_signin, _profile_in_use=lambda: False, is_available=lambda: True
        ),
    )
    assert cli.cmd_login(_args(dev=False)) == 0
    assert called["signin"] is True


def test_login_macos_defaults_to_safari(monkeypatch):
    """On macOS, plain `login` (no --chrome) harvests from Safari — no Chrome."""
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    from applemusic_mcp import auth, safari as safari_mod

    saved = {}
    monkeypatch.setattr(safari_mod, "media_user_token", lambda: (True, "TOK"))
    monkeypatch.setattr(auth, "save_user_token", lambda t: saved.setdefault("t", t))
    assert cli.cmd_login(_args(dev=False)) == 0
    assert saved["t"] == "TOK"


def test_login_macos_chrome_needs_browser_extra(monkeypatch, capsys):
    """macOS --chrome with Playwright absent guides to the extra / Safari, no crash."""
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setitem(
        sys.modules,
        "applemusic_mcp.browser",
        types.SimpleNamespace(
            _cli_signin=lambda: 0, _profile_in_use=lambda: False, is_available=lambda: False
        ),
    )
    assert cli.cmd_login(_args(dev=False, chrome=True)) == 1
    out = capsys.readouterr().out.lower()
    assert "browser" in out and ("safari" in out or "playwright" in out)


# --- login --dev -----------------------------------------------------------


def test_login_dev_config_exists(monkeypatch, tmp_path, capsys):
    cfg = tmp_path
    (cfg / "config.json").write_text("{}")
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    monkeypatch.setattr(cli, "generate_developer_token", lambda expiry_days=180: "DEVTOK")
    monkeypatch.setattr(cli, "run_auth_server", lambda port=8765: "USERTOK")
    assert cli.cmd_login(_args(dev=True)) == 0
    assert "Developer token generated" in capsys.readouterr().out


def test_login_dev_writes_config_from_flags(monkeypatch, tmp_path):
    cfg = tmp_path / "cfgdir"
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    monkeypatch.setattr(cli, "generate_developer_token", lambda expiry_days=180: "DEVTOK")
    monkeypatch.setattr(cli, "run_auth_server", lambda port=8765: "USERTOK")
    rc = cli.cmd_login(_args(dev=True, team_id="T1", key_id="K1", key_path="/k.p8"))
    assert rc == 0
    written = (cfg / "config.json").read_text()
    assert "T1" in written and "K1" in written and "/k.p8" in written


def test_login_dev_prompts_for_missing(monkeypatch, tmp_path):
    cfg = tmp_path / "cfgdir"
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    answers = iter(["TEAM", "KEY", "/path.p8"])
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    monkeypatch.setattr(cli, "generate_developer_token", lambda expiry_days=180: "DEVTOK")
    monkeypatch.setattr(cli, "run_auth_server", lambda port=8765: "USERTOK")
    assert cli.cmd_login(_args(dev=True)) == 0
    assert "TEAM" in (cfg / "config.json").read_text()


def test_login_dev_missing_required_aborts(monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "cfgdir"
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    monkeypatch.setattr("builtins.input", lambda *a: "")  # all blank
    assert cli.cmd_login(_args(dev=True)) == 1
    assert "required" in capsys.readouterr().out.lower()


def test_login_dev_generate_filenotfound(monkeypatch, tmp_path, capsys):
    cfg = tmp_path
    (cfg / "config.json").write_text("{}")
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)

    def boom(expiry_days=180):
        raise FileNotFoundError("no key")

    monkeypatch.setattr(cli, "generate_developer_token", boom)
    assert cli.cmd_login(_args(dev=True)) == 1
    assert "Error" in capsys.readouterr().out


def test_login_dev_generate_generic_error(monkeypatch, tmp_path, capsys):
    cfg = tmp_path
    (cfg / "config.json").write_text("{}")
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)

    def boom(expiry_days=180):
        raise ValueError("bad")

    monkeypatch.setattr(cli, "generate_developer_token", boom)
    assert cli.cmd_login(_args(dev=True)) == 1
    assert "Error generating token" in capsys.readouterr().out


def test_login_dev_authorize_fails(monkeypatch, tmp_path):
    cfg = tmp_path
    (cfg / "config.json").write_text("{}")
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    monkeypatch.setattr(cli, "generate_developer_token", lambda expiry_days=180: "DEVTOK")
    monkeypatch.setattr(cli, "run_auth_server", lambda port=8765: None)
    assert cli.cmd_login(_args(dev=True)) == 1


def test_login_dev_ends_with_the_developer_token(monkeypatch, tmp_path, capsys, production_level):
    """The sign-in page needs a browser, so setup stops before it and still succeeds."""
    (tmp_path / "config.json").write_text("{}")
    monkeypatch.setattr(cli, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "generate_developer_token", lambda expiry_days=180: "DEVTOK")
    monkeypatch.setattr(cli, "run_auth_server", lambda port=8765: pytest.fail("server started"))
    production_level("api")
    assert cli.cmd_login(_args(dev=True)) == 0
    out = capsys.readouterr().out
    assert "Developer token generated." in out and "disabled in this version" in out
    assert "DEVTOK" not in out


# --- logout ----------------------------------------------------------------


def test_logout(monkeypatch, capsys):
    # `from .auth import secret_delete` reads from the module, so patch it there.
    import applemusic_mcp.auth as real_auth
    import applemusic_mcp.browser as real_browser

    deleted = []
    monkeypatch.setattr(real_browser, "clear_session", lambda: pytest.fail("profile touched"))
    monkeypatch.setattr(real_auth, "secret_delete", lambda k: deleted.append(k))
    assert cli.cmd_logout(_args()) == 0
    assert "music_user_token" in deleted and "harvested_token" in deleted
    out = capsys.readouterr().out
    assert "Signed out" in out and "browser profile" in out


# --- reset -----------------------------------------------------------------


def test_reset_no_force(capsys):
    assert cli.cmd_reset(_args(force=False)) == 1
    assert "force" in capsys.readouterr().out.lower()


def test_reset_force_with_config(monkeypatch, tmp_path, capsys):
    cfg = tmp_path
    (cfg / "config.json").write_text("{}")
    deleted = []
    fake_browser = types.SimpleNamespace(clear_session=lambda: None)
    fake_auth = types.SimpleNamespace(secret_delete=lambda k: deleted.append(k))
    monkeypatch.setitem(sys.modules, "applemusic_mcp.browser", fake_browser)
    monkeypatch.setitem(sys.modules, "applemusic_mcp.auth", fake_auth)
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    assert cli.cmd_reset(_args(force=True)) == 0
    assert not (cfg / "config.json").exists()
    assert "developer_token" in deleted
    assert "Reset complete" in capsys.readouterr().out


def test_reset_force_no_config(monkeypatch, tmp_path):
    cfg = tmp_path / "empty"
    cfg.mkdir()
    fake_browser = types.SimpleNamespace(clear_session=lambda: None)
    fake_auth = types.SimpleNamespace(secret_delete=lambda k: None)
    monkeypatch.setitem(sys.modules, "applemusic_mcp.browser", fake_browser)
    monkeypatch.setitem(sys.modules, "applemusic_mcp.auth", fake_auth)
    monkeypatch.setattr(cli, "get_config_dir", lambda: cfg)
    assert cli.cmd_reset(_args(force=True)) == 0  # no unlink branch


# --- status ----------------------------------------------------------------


def _status(monkeypatch, tmp_path, start, level="api", **files):
    """Run `status` in a new process whose config folder holds ``files``.

    Returns the exit code. Any request fails the test: status only reads files."""
    import json

    from applemusic_mcp import auth, transport

    monkeypatch.delenv("APPLEMUSIC_USER_TOKEN", raising=False)
    monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(transport, "_send", lambda *a, **k: pytest.fail("a request was sent"))
    for name, content in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(content))
    start(level)
    return cli.cmd_status(_args())


def _developer_token(seconds):
    import time

    return {"token": "D-SECRET", "expires": time.time() + seconds}


def test_status_valid_and_api_ok(monkeypatch, tmp_path, capsys, production_level):
    """With both credentials saved, the catalog is on and account data stays off."""
    files = {
        "developer_token": _developer_token(99999),
        "music_user_token": {"music_user_token": "U-SECRET"},
    }
    assert _status(monkeypatch, tmp_path, production_level, **files) == 0
    out = capsys.readouterr().out
    assert "Credentials: Apple developer credential (" in out
    assert "not checked with Apple" in out
    assert "Apple Music catalog: enabled" in out
    assert "Apple Music account data: disabled (personal data online" in out
    assert "a saved Music User Token is not used" in out
    assert "SECRET" not in out


def test_status_expired_nonok_api(monkeypatch, tmp_path, capsys, production_level):
    files = {"developer_token": _developer_token(-10)}
    assert _status(monkeypatch, tmp_path, production_level, **files) == 0
    out = capsys.readouterr().out
    assert "Credentials: no usable Apple developer credential" in out
    assert "Apple Music catalog: disabled (no usable Apple developer credential is stored)" in out


def test_status_no_token_filenotfound(monkeypatch, tmp_path, capsys, production_level):
    assert _status(monkeypatch, tmp_path, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: no usable Apple developer credential" in out
    assert "Public iTunes Search: enabled" in out  # it needs no credential


def test_status_api_generic_error(monkeypatch, tmp_path, capsys, production_level):
    """Unreadable credentials are reported, and count as none."""
    from applemusic_mcp import auth

    def boom():
        raise RuntimeError("store down")

    monkeypatch.setattr(auth, "official_tier", boom)
    assert _status(monkeypatch, tmp_path, production_level) == 0
    out = capsys.readouterr().out
    assert "Credentials: could not be read (" in out
    assert "Apple Music catalog: disabled" in out


# --- serve -----------------------------------------------------------------


def test_serve(monkeypatch):
    called = {}
    fake_server = types.SimpleNamespace(main=lambda: called.setdefault("ran", True))
    monkeypatch.setitem(sys.modules, "applemusic_mcp.server", fake_server)
    cli.cmd_serve(_args())
    assert called["ran"]


# --- main() dispatch -------------------------------------------------------


@pytest.mark.parametrize(
    "argv,fn",
    [
        (["login"], "cmd_login"),
        (["signin"], "cmd_login"),  # hidden alias
        (["logout"], "cmd_logout"),
        (["status"], "cmd_status"),
        (["reset"], "cmd_reset"),
    ],
)
def test_main_dispatch_exits(monkeypatch, argv, fn):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp"] + argv)
    monkeypatch.setattr(cli, fn, lambda args: 0)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0


def test_main_serve_no_exit(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp", "serve"])
    ran = {}
    monkeypatch.setattr(cli, "cmd_serve", lambda args: ran.setdefault("y", True))
    cli.main()  # serve does not sys.exit
    assert ran["y"]


def test_main_no_command_prints_help(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert "usage" in capsys.readouterr().out.lower()


def test_dunder_main_entrypoint(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp", "status"])
    monkeypatch.setattr(cli, "cmd_status", lambda args: 0)
    with pytest.raises(SystemExit):
        runpy.run_module("applemusic_mcp.cli", run_name="__main__")


def test_reset_all_wipes_all_state_dirs(tmp_path, monkeypatch, capsys):
    """reset --all --force removes every file this server writes, and nothing else."""
    import types

    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(tmp_path))
    from applemusic_mcp import auth, browser, paths

    monkeypatch.setattr(browser, "clear_session", lambda: pytest.fail("profile touched"))
    monkeypatch.setattr(auth, "secret_delete", lambda k: None)
    ours = [
        paths.config_dir() / "config.json",
        paths.config_dir() / "AuthKey_X.p8",
        paths.cache_dir() / "track_cache.json",
        paths.cache_dir() / "songs_1.csv",
        paths.cache_dir() / "audit_log.jsonl",
        paths.cache_dir() / "snapshots" / "snapshot-1-baseline.json",
    ]
    profile = paths.data_dir() / "chrome" / "Cookies"
    for f in (*ours, profile):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
    rc = cli.cmd_reset(types.SimpleNamespace(force=True, all=True))
    assert rc == 0
    # Both roots held only our files, so they go too.
    assert not paths.config_dir().exists() and not paths.cache_dir().exists()
    assert profile.read_text() == "x"
    out = capsys.readouterr().out
    assert f"{len(ours)} files deleted" in out and "not touched" in out


def test_reset_all_keeps_files_of_other_programs(tmp_path, monkeypatch):
    import types

    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(tmp_path))
    from applemusic_mcp import auth, paths

    monkeypatch.setattr(auth, "secret_delete", lambda k: None)
    paths.cache_dir().mkdir(parents=True)
    (paths.cache_dir() / "songs_1.csv").write_text("x")
    other = paths.cache_dir() / "notes.txt"
    other.write_text("mine")
    assert cli.cmd_reset(types.SimpleNamespace(force=True, all=True)) == 0
    assert other.read_text() == "mine"
    assert not (paths.cache_dir() / "songs_1.csv").exists()


def test_status_web_session_not_misreported(monkeypatch, tmp_path, capsys, production_level):
    """A web session saved by an older version is no credential: status says which
    one is missing, and does not send the user to a sign-in that is disabled."""
    files = {
        "harvested_token": _developer_token(99999),
        "music_user_token": {"music_user_token": "U-SECRET"},
    }
    assert _status(monkeypatch, tmp_path, production_level, **files) == 0
    out = capsys.readouterr().out
    assert "Credentials: no usable Apple developer credential" in out
    assert "Safari, Chrome and web sign-in: disabled (" in out
    assert "applemusic-mcp login" not in out and "SECRET" not in out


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
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp", "serve", *options])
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
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp", "serve", "--level", "api", "--allow-ui"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    captured = capsys.readouterr()
    assert "Accessibility" in captured.err and "disabled" in captured.err
    assert captured.out == ""


def test_serve_bad_level_exits_2(monkeypatch, capsys, production_level):
    _fake_server(monkeypatch, lambda: pytest.fail("server started"))
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp", "serve", "--level", "apis"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    assert "Choose one of: music, api." in capsys.readouterr().err


def test_status_shows_level(monkeypatch, tmp_path, capsys, production_level):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    assert _status(monkeypatch, tmp_path, production_level, level=None) == 0
    assert "Permission level: api (set when the server started)" in capsys.readouterr().out


def test_status_explains_an_invalid_setting(monkeypatch, tmp_path, capsys, production_level):
    """The server refuses to start on it, so status is where the user finds out why."""
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "apis")
    assert cli.cmd_status(_args()) == 0
    assert "Permission level: invalid (Unknown level 'apis'" in capsys.readouterr().out
