"""Per-level exposure, end to end: launch the real server over MCP stdio at each
permission level and check exactly which tools a client sees, what the level
refuses, and what it reports. No network, no Music.app, no account: listing
tools and the refusals below touch none of them."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from applemusic_mcp import policy

from .served import is_constant, rows

# Music.app is only on macOS: there is nothing playing elsewhere, and at the music
# level no playlists either. Up Next belongs to a web player, which no level reads.
_MACOS = sys.platform == "darwin"
LIBRARY = {"config", "library"} | ({"playback", "playlist"} if _MACOS else set())
ALL = LIBRARY | {"catalog", "discover"}  # playlists come from Music.app only

# (serve args) -> tools a client is offered
EXPOSURE = [
    (["--level", "music"], LIBRARY),
    (["--level", "api"], ALL),
    (["--level", "web"], ALL),
    (["--level", "full"], ALL),
    ([], LIBRARY),
]

# A setting the server cannot honour stops it before it answers anyone.
REFUSED = [
    ["--level", "music", "--allow-ui"],
    ["--level", "api", "--allow-ui"],
    ["--level", "apis"],
    ["--level", ""],
]


def _session(args, home, log):
    env = {**os.environ, "APPLEMUSIC_MCP_HOME": str(home)}
    env.pop("APPLEMUSIC_LEVEL", None)
    env.pop("APPLEMUSIC_ALLOW_UI", None)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "applemusic_mcp", "serve", *args], env=env
    )
    return stdio_client(params, errlog=log)


async def _with_server(args, home, fn, log):
    async with _session(args, home, log) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


async def _tools(s):
    return {t.name for t in (await s.list_tools()).tools}


async def _call(s, tool, arguments):
    res = await s.call_tool(tool, arguments)
    return res.content[0].text


def _config_file(home):
    return home / ".config" / "applemusic-mcp-secure" / "config.json"


def _run(args, home, fn, log=sys.stderr):
    return asyncio.run(_with_server(args, home, fn, log))


@pytest.mark.parametrize("args,expected", EXPOSURE, ids=[" ".join(a) or "unset" for a, _ in EXPOSURE])
def test_tools_offered_per_level(args, expected, tmp_path):
    assert _run(args, tmp_path, _tools) == expected


@pytest.mark.parametrize("args", REFUSED, ids=[" ".join(a) for a in REFUSED])
def test_a_refused_setting_stops_the_server(args, tmp_path):
    env = {**os.environ, "APPLEMUSIC_MCP_HOME": str(tmp_path)}
    env.pop("APPLEMUSIC_LEVEL", None)
    env.pop("APPLEMUSIC_ALLOW_UI", None)
    done = subprocess.run(
        [sys.executable, "-m", "applemusic_mcp", "serve", *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 2
    assert done.stdout == ""  # stdout belongs to the MCP messages
    assert "applemusic-mcp-secure: " in done.stderr


@pytest.mark.parametrize("level", ["music", "api", "web"])
@pytest.mark.parametrize("mode", ["api", "safari", "chrome"])
def test_no_level_saves_a_mode_over_the_wire(level, mode, tmp_path):
    out = _run(
        ["--level", level],
        tmp_path,
        lambda s: _call(
            s, "config", {"action": "set-pref", "preference": "mode", "string_value": mode}
        ),
    )
    assert is_constant(out, "denied")
    assert not _config_file(tmp_path).exists()


@pytest.mark.parametrize("level", ["music", "api", "web", "full"])
def test_assistant_signin_refused_at_every_level(level, tmp_path):
    out = _run(["--level", level], tmp_path, lambda s: _call(s, "config", {"action": "signin"}))
    assert is_constant(out, "denied")
    with pytest.raises(policy.PolicyDenied, match="config action 'signin'.*never available to an"):
        policy.authorize("config", {"action": "signin"})


@pytest.mark.parametrize(
    "args,shown",
    [
        (["--level", "music"], "music"),
        (["--level", "api"], "api"),
        (["--level", "full"], "api"),
        ([], "music"),
    ],
    ids=["music", "api", "full", "unset"],
)
def test_config_info_reports_level(args, shown, tmp_path):
    out = _run(args, tmp_path, lambda s: _call(s, "config", {"action": "info"}))
    assert rows(out)[0]["level"] == shown


async def _call_result(s, tool, arguments):
    res = await s.call_tool(tool, arguments)
    is_error = getattr(res, "is_error", None)  # mcp 2.x
    if is_error is None:
        is_error = res.isError  # mcp 1.x
    return is_error, res.content[0].text


@pytest.mark.parametrize(
    "args,tool,arguments",
    [
        (["--level", "music"], "library", {"action": "browse", "item_type": "albums"}),
        ([], "library", {"action": "browse", "item_type": "albums"}),
    ],
    ids=["music-library-browse-albums", "unset-library-browse-albums"],
)
def test_api_only_action_at_music_returns_refusal_text(args, tool, arguments, tmp_path):
    # Visible tools whose specific action needs the network must answer with the
    # refusal as normal tool text, not a raw exception. The server's log says why.
    with open(tmp_path / "stderr.txt", "w", encoding="utf-8") as log:
        is_error, text = _run(args, tmp_path, lambda s: _call_result(s, tool, arguments), log)
    assert not is_error, text
    assert is_constant(text, "unavailable")
    reason = (tmp_path / "stderr.txt").read_text(encoding="utf-8")
    assert "library action 'browse' was not run (network capability): " in reason
    assert "network access is off at level 'music'" in reason and "--level" not in reason


@pytest.mark.parametrize("args", [["--level", "music"], ["--level", "api"]])
@pytest.mark.parametrize("left", [True, False])
def test_the_hint_about_old_files_is_not_for_the_client(args, left, tmp_path):
    """It is one line on stderr. The tools and their schemas are the same with and
    without it, and no call runs the command."""
    if left:
        folder = tmp_path / ".config" / "applemusic-mcp"  # the name earlier versions used
        folder.mkdir(parents=True)
        (folder / "developer_token.json").write_text("{}")
    env = {**os.environ, "APPLEMUSIC_MCP_HOME": str(tmp_path)}
    env.pop("APPLEMUSIC_LEVEL", None)
    env.pop("APPLEMUSIC_ALLOW_UI", None)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "applemusic_mcp", "serve", *args], env=env
    )

    async def talk(errlog):
        async with stdio_client(params, errlog=errlog) as streams, ClientSession(*streams) as s:
            await s.initialize()
            tools = (await s.list_tools()).model_dump_json()
            return tools, await _call(s, "config", {"action": "migrate-legacy"})

    with open(tmp_path / "stderr", "w+", encoding="utf-8") as errlog:
        tools, answer = asyncio.run(talk(errlog))
        errlog.seek(0)
        lines = errlog.read().splitlines()
    assert lines.count("applemusic-mcp-secure migrate-legacy") == (1 if left else 0)
    assert "migrate" not in tools and "legacy" not in tools
    assert is_constant(answer, "denied")  # the fixed text, so no file name either
