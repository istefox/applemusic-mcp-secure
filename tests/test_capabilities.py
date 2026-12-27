"""Permission levels: resolving the settings, freezing them, and refusal messages."""

import pytest

from applemusic_mcp import capabilities as caps


def _everything():
    """The record of the dormant tests. No setting resolves to it."""
    return caps.Level("full", network=True, web=True, ui=True, explicit=False, account=True)


def test_unset_is_the_music_level():
    lvl = caps.resolve(None, None)
    assert (lvl.name, lvl.network, lvl.web, lvl.ui, lvl.explicit) == (
        "music",
        False,
        False,
        False,
        False,
    )


@pytest.mark.parametrize(
    "raw,name,network",
    [
        ("music", "music", False),
        ("api", "api", True),
        ("web", "api", True),
        (" Music ", "music", False),
        ("API", "api", True),
        (" Web\n", "api", True),
    ],
)
def test_levels_normalize(raw, name, network):
    lvl = caps.resolve(raw, None)
    assert (lvl.name, lvl.network, lvl.web, lvl.ui, lvl.explicit) == (
        name,
        network,
        False,
        False,
        True,
    )


@pytest.mark.parametrize("raw", ["apis", "all", "", "native", "unrestricted"])
def test_bad_level_raises(raw):
    with pytest.raises(ValueError, match="Choose one of: music, api\\."):
        caps.resolve(raw, None)


@pytest.mark.parametrize("ui", ["1", "true", "YES", "on", "maybe"])
def test_a_request_for_ui_control_is_an_error(ui):
    with pytest.raises(ValueError, match="Accessibility .* cannot be turned on"):
        caps.resolve("music", ui)


@pytest.mark.parametrize("ui", ["0", "false", " No ", "off", "", None])
def test_ui_flag(ui):
    assert caps.resolve("music", ui).ui is False


def test_current_reads_env(monkeypatch, production_level):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", "0")
    lvl = caps.current()
    assert (lvl.name, lvl.ui) == ("api", False)


def test_current_is_frozen_by_the_first_read(monkeypatch, production_level):
    first = caps.current()
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    assert caps.current() is first and first.name == "music"
    assert caps.freeze("api") is first


def test_the_option_wins_over_the_environment(monkeypatch, production_level):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    assert production_level("music").name == "music"


def test_an_old_level_name_warns_on_stderr_only(capsys, production_level):
    assert production_level("full").name == "api"
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("level 'full' is deprecated and now means 'api'") == 1
    caps.current()
    assert capsys.readouterr() == ("", "")


def test_require_denies_with_the_capability_and_the_reason(production_level):
    production_level("music")
    with pytest.raises(caps.CapabilityDenied) as e:
        caps.require("network", "Catalog search")
    msg = str(e.value)
    assert "Catalog search" in msg and "network capability" in msg and "'music'" in msg
    # The text reaches the model: it says why, and does not tell it how to get more.
    assert "--level" not in msg


def test_require_ui_names_the_capability(production_level):
    production_level("web")
    with pytest.raises(caps.CapabilityDenied, match="Accessibility capability") as e:
        caps.require("ui", "Playing a song that isn't in your library")
    assert "--allow-ui" not in str(e.value)


def test_require_passes_when_allowed(production_level):
    production_level("web")
    caps.require("network", "x")
    with pytest.raises(caps.CapabilityDenied, match="browser capability"):
        caps.require("web", "x")


def test_require_passes_unrestricted():
    caps.require("network", "x")
    caps.require("web", "x")
    caps.require("ui", "x")


def test_modes_by_level():
    assert caps.allowed_modes(caps.resolve("music")) == ("auto", "native")
    assert caps.allowed_modes(caps.resolve("api")) == ("auto", "native")
    assert caps.allowed_modes(caps.resolve("web")) == ("auto", "native")


# -- network guard ------------------------------------------------------------

import requests  # noqa: E402


def test_guard_blocks_requests_at_music(production_level):
    production_level("music")
    assert caps.install_network_guard() is True
    with pytest.raises(caps.CapabilityDenied, match="network capability") as e:
        requests.get("https://api.music.apple.com/v1/catalog/us/search")
    assert "'music'" in str(e.value)


@pytest.mark.parametrize("level", ["api", "web", None])
def test_guard_is_installed_at_every_level(production_level, level):
    production_level(level)
    assert caps.install_network_guard() is True
    with pytest.raises(caps.CapabilityDenied):
        requests.get("https://api.music.apple.com/v1/catalog/us/search")
    installed = requests.Session.request
    assert caps.install_network_guard() is True
    assert requests.Session.request is installed  # not wrapped twice


def test_guard_is_not_a_requests_exception():
    # Callers catch requests.RequestException as "Apple is unreachable"; a
    # refusal must not be swallowed and reported as an outage.
    assert not issubclass(caps.CapabilityDenied, requests.RequestException)


# -- tool surface ------------------------------------------------------------

import asyncio  # noqa: E402

import applemusic_mcp.server as server  # noqa: E402

FastMCP = server.FastMCP  # mcp 1.x FastMCP or 2.x MCPServer, per server's import shim


@pytest.mark.parametrize(
    "level,hidden,hidden_off_macos",
    [
        ("music", {"catalog", "discover"}, {"catalog", "discover", "playlist"}),
        # Off macOS a playlist is account data, which no level turns on.
        ("api", set(), {"playlist"}),
        ("web", set(), {"playlist"}),
        ("full", set(), {"playlist"}),
        (None, {"catalog", "discover"}, {"catalog", "discover", "playlist"}),
    ],
)
def test_hidden_tools(monkeypatch, level, hidden, hidden_off_macos):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    # Up Next is a web player's queue, and no level reads a web player.
    assert server.hidden_tools(caps.resolve(level)) == hidden | {"queue"}
    # Off macOS there is no Music.app, so nothing is playing there.
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
    assert server.hidden_tools(caps.resolve(level)) == hidden_off_macos | {"queue", "playback"}


def test_apply_level_removes_tools(monkeypatch, production_level):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    app = FastMCP("t")
    for name in ("playlist", "catalog", "discover", "queue"):
        app.tool(name=name)(lambda: "")
    production_level("music")
    removed = server.apply_level(app)
    names = {t.name for t in asyncio.run(app.list_tools())}
    assert set(removed) == {"catalog", "discover", "queue"} and names == {"playlist"}


def test_apply_level_unrestricted_keeps_all(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    app = FastMCP("t")
    for name in ("playlist", "queue"):
        app.tool(name=name)(lambda: "")
    assert server.apply_level(app) == []
    assert {t.name for t in asyncio.run(app.list_tools())} == {"playlist", "queue"}


def test_server_registers_the_tools_hidden_tools_names():
    # hidden_tools names must match real registrations or hiding silently fails.
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"catalog", "discover", "queue", "playback"} <= names


# -- full: an old name for api, and the record of the dormant tests -----------


def test_full_level_means_api():
    lvl = caps.resolve("full", None)
    assert (lvl.name, lvl.network, lvl.web, lvl.ui, lvl.explicit) == (
        "api",
        True,
        False,
        False,
        True,
    )


def test_every_route_allows_every_mode():
    assert set(caps.allowed_modes(_everything())) == {
        "auto",
        "native",
        "api",
        "safari",
        "chrome",
        "web",
    }


def test_every_route_hides_no_tools(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    assert server.hidden_tools(_everything()) == set()


def test_full_level_requires_the_disabled_routes(production_level):
    production_level("full")
    caps.require("network", "x")
    for cap in ("web", "ui", "account"):
        with pytest.raises(caps.CapabilityDenied):
            caps.require(cap, "x")
