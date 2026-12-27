"""macOS permission reads (never prompt) and the status lines built from them."""

import pytest

from applemusic_mcp import capabilities, macperms

from .served import answer as served_answer


def test_automation_codes_map_to_states():
    assert macperms._state(0) == macperms.ALLOWED
    assert macperms._state(-1743) == macperms.DENIED
    assert macperms._state(-1744) == macperms.NOT_ASKED
    assert macperms._state(-600) == macperms.NOT_RUNNING
    assert macperms._state(-50) == macperms.UNKNOWN


def test_off_macos_reports_nothing(monkeypatch):
    monkeypatch.setattr(macperms.sys, "platform", "linux")
    assert macperms.automation("com.apple.Music") is None
    assert macperms.accessibility() is None
    assert macperms.report_lines(capabilities.resolve(), "your terminal") == []


def _macos(monkeypatch, macos="26.4"):
    """Pretend to be on ``macos``, and fail on any attempt to look at a permission:
    a look can start the app it is about, and a report must have no such effect."""

    def looked(*args, **kwargs):
        pytest.fail("the report looked at a permission")

    monkeypatch.setattr(macperms.sys, "platform", "darwin")
    monkeypatch.setattr(macperms.platform, "mac_ver", lambda: (macos, ("", "", ""), "arm64"))
    for name in ("automation", "accessibility", "_start_hidden"):
        monkeypatch.setattr(macperms, name, looked)
    monkeypatch.setattr(macperms.subprocess, "run", looked)


def _level(web=False, ui=False):
    return capabilities.Level("full", network=True, web=web, ui=ui, explicit=True)


@pytest.mark.parametrize("name", [None, "music", "api", "web", "full"])
def test_every_level_needs_only_music(monkeypatch, name):
    _macos(monkeypatch)
    lines = macperms.report_lines(capabilities.resolve(name), "your terminal")
    assert lines == [
        "macOS permissions (granted to your terminal, and shared with other programs it starts):",
        "  Automation > Music         required, state unknown (macOS asks on first use)",
        "      Used for: reading your library, playlists and what is playing in Music.app",
        "      Setting: System Settings > Privacy & Security > Automation > your terminal > Music",
        "  Accessibility              not required: UI control is disabled",
    ]


def test_the_web_route_adds_safari(monkeypatch):
    _macos(monkeypatch)
    lines = macperms.report_lines(_level(web=True), "your terminal")
    assert "  Automation > Safari        required, state unknown" in lines
    assert "  Accessibility              not required: UI control is disabled" in lines


def test_ui_scripting_adds_accessibility(monkeypatch):
    _macos(monkeypatch)
    lines = macperms.report_lines(_level(ui=True), "your terminal")
    assert "  Accessibility              required, state unknown" in lines
    assert not any("Safari" in line for line in lines)


@pytest.mark.parametrize(
    "macos, pane",
    [
        ("15.6", "Accessibility"),
        ("26.4", "Accessibility"),
        ("27.0", "Device Control and Data Access"),
        ("27.2.1", "Device Control and Data Access"),
        ("27.3", "System & App Protection Override"),
        ("28.0", "System & App Protection Override"),
        ("", "Accessibility"),
    ],
)
def test_ui_permission_uses_the_name_this_macos_shows(monkeypatch, macos, pane):
    _macos(monkeypatch, macos)
    assert macperms.ui_permission() == pane
    for ui, state in ((True, "required, state unknown"), (False, "not required")):
        lines = macperms.report_lines(_level(ui=ui), "your terminal")
        assert any(line.startswith(f"  {pane} ") and state in line for line in lines)


def test_system_events_is_never_started(monkeypatch):
    # The report used to start it, to be able to read its state.
    _macos(monkeypatch)
    for level in (capabilities.resolve(), _level(web=True, ui=True)):
        lines = macperms.report_lines(level, "your terminal")
        assert not any("System Events" in line for line in lines)


def test_starting_an_app_is_refused(monkeypatch, production_level):
    production_level()
    monkeypatch.setattr(
        macperms.subprocess, "run", lambda *a, **k: pytest.fail("started a program")
    )
    with pytest.raises(capabilities.CapabilityDenied, match="Accessibility capability"):
        macperms._start_hidden("com.apple.systemevents")


@pytest.mark.parametrize(
    "state", [macperms.ALLOWED, macperms.DENIED, macperms.NOT_ASKED, macperms.NOT_RUNNING]
)
def test_the_report_never_claims_a_state(monkeypatch, state):
    # Whatever the state is, the answer would hold for one launching app only.
    _macos(monkeypatch)
    monkeypatch.setattr(macperms, "automation", lambda bundle: state)
    text = "\n".join(macperms.report_lines(capabilities.resolve("music"), "your terminal"))
    assert "state unknown" in text
    for claim in ("allowed", "denied", "not asked", "not checked", "tccutil"):
        assert claim not in text


def test_cli_status_prints_the_permissions_for_the_terminal(monkeypatch, tmp_path, capsys):
    import types

    from applemusic_mcp import cli

    monkeypatch.setattr(cli, "get_config_dir", lambda: tmp_path)
    calls = []
    monkeypatch.setattr(
        macperms, "report_lines", lambda level, who: calls.append(who) or ["PERMS LINE"]
    )
    assert cli.cmd_status(types.SimpleNamespace()) == 0
    assert calls == ["your terminal"]
    assert "PERMS LINE" in capsys.readouterr().out


def test_config_status_shows_the_mcp_clients_permissions(monkeypatch):
    from applemusic_mcp import server

    calls = []
    monkeypatch.setattr(
        macperms, "report_lines", lambda level, who: calls.append(who) or ["PERMS LINE"]
    )
    monkeypatch.setattr(server.amp_api, "session_status", lambda: "ok")
    out = server.config(action="status")
    assert calls == ["your MCP client app"]
    assert "\nPERMS LINE\n" in out


def test_the_served_status_shows_the_mcp_clients_permissions(monkeypatch, production_level):
    production_level()
    calls = []
    monkeypatch.setattr(
        macperms, "report_lines", lambda level, who: calls.append(who) or ["PERMS LINE"]
    )
    sent, out = served_answer("config", action="status")
    assert calls == ["your MCP client app"]
    assert out.endswith("\nPERMS LINE") and "PERMS" not in sent
