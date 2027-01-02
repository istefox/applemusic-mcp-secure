"""The public entry points are read-only unless the startup option asks for more.

The real server runs in a child process, started in each way that the package offers. Traps
stand where the child would start a program, use the network or load the keychain.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .served import is_constant

# An audit hook, because no code of the application can take it out again.
_LAUNCHER = """
import atexit, runpy, sys

trap, module, *arguments = sys.argv[1:]
REFUSED = (
    "subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "os.fork", "os.forkpty",
    "pty.spawn", "socket.getaddrinfo", "socket.gethostbyname", "socket.connect", "socket.sendto",
    "socket.sendmsg",
)

def note(text):
    with open(trap, "a") as log:
        log.write(text + "\\n")

def guard(event, given):
    # Both the way in and each function behind it, should the library already be there.
    keychain = (event == "ctypes.dlopen" and "Security.framework" in str(given[0])) or (
        event == "ctypes.dlsym" and str(given[1]).startswith("Sec")
    )
    if event in REFUSED or keychain:
        note("keychain" if keychain else event)
        raise OSError("not in this test")
    if event == "ctypes.dlopen" and ".framework" in str(given[0]):
        note("framework")
        raise OSError("not in this test")

def at_the_end():
    note("ended")
    if "applemusic_mcp.confirmation" in sys.modules:
        note("the engine was loaded")

sys.addaudithook(guard)
atexit.register(at_the_end)
sys.argv = [module, *arguments]
runpy.run_module(module, run_name="__main__")
"""

CALLS: list[tuple[str, dict[str, Any]]] = [
    ("operation", {"action": "request_approval", "operation_id": "x"}),
    ("operation", {"action": "status", "operation_id": "x"}),
    ("playlist", {"action": "create", "name": "New list"}),
    ("playlist", {"action": "add", "playlist": "Road", "track": "Song"}),
]


def _environment(home: Path, **extra: str) -> dict[str, str]:
    # Written out in full: nothing of the shell that runs the tests goes in.
    return {
        "HOME": str(home),
        "TMPDIR": str(home),
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "APPLEMUSIC_MCP_HOME": str(home),
        **extra,
    }


def _text(result: Any) -> str:
    return "".join(getattr(part, "text", "") for part in result.content)


async def _session(command: list[str], env: dict[str, str]) -> tuple[set[str], list[Any], Any]:
    parameters = StdioServerParameters(command=sys.executable, args=command, env=env)
    async with stdio_client(parameters) as streams, ClientSession(*streams) as client:
        await client.initialize()
        offered = {tool.name for tool in (await client.list_tools()).tools}
        answers: list[Any] = []
        for tool, arguments in CALLS:
            try:
                answers.append(await client.call_tool(tool, arguments))
            except Exception as exc:  # a version of the SDK may raise for an unknown tool
                answers.append(exc)
        # A read that needs no program, also on a system without Music.app.
        read = await client.call_tool("config", {"action": "status"})
    return offered, answers, read


@pytest.mark.parametrize(
    "module, arguments, extra",
    [
        ("applemusic_mcp", [], {}),
        ("applemusic_mcp", ["serve"], {}),
        ("applemusic_mcp", ["serve", "--level", "api"], {}),
        ("applemusic_mcp.server", [], {}),
        ("applemusic_mcp.server", [], {"APPLEMUSIC_MCP_CONFIRMATION": "1"}),
    ],
    ids=["default", "serve", "api", "server", "made-up variable"],
)
def test_no_entry_point_offers_an_approval_or_a_write(
    tmp_path: Path, module: str, arguments: list[str], extra: dict[str, str]
) -> None:
    home, trap = Path(os.path.realpath(tmp_path)) / "home", tmp_path / "trap"
    home.mkdir()
    command = ["-c", _LAUNCHER, str(trap), module, *arguments]
    offered, answers, read = asyncio.run(
        asyncio.wait_for(_session(command, _environment(home, **extra)), 60)
    )

    assert "config" in offered and "operation" not in offered
    for (tool, _), answer in zip(CALLS, answers):
        if tool in offered:
            assert is_constant(_text(answer), "denied", "unavailable")
        else:
            assert isinstance(answer, Exception) or _failed(answer)
    assert not _failed(read) and "Music.app" in _text(read)
    assert "confirm" not in _text(read).lower()
    # The guard was there to the end, and nothing tried to leave or loaded the engine.
    noted = trap.read_text().splitlines()
    if "api" in arguments:
        # This level looks for the key of the official API. The trap refused it each time,
        # and on macOS it must have had something to refuse.
        assert "keychain" in noted or sys.platform != "darwin"
        noted = [event for event in noted if event != "keychain"]
    assert noted == ["ended"]
    assert not [path for path in home.rglob("*") if "confirm" in path.name or "pause" in path.name]


def _failed(result: Any) -> bool:
    # The name of this field differs between the versions of the SDK.
    return bool(getattr(result, "isError", None) or getattr(result, "is_error", None))


@pytest.mark.parametrize(
    "arguments",
    [
        ["serve", "--level", "write"],
        ["serve", "--write"],
        ["serve", "--confirm"],
        ["operation"],
        ["serve", "--allow"],
        ["serve", "--allow-write"],
        ["serve", "--allow-writes=1"],
        ["--allow-writes"],
    ],
)
def test_no_option_turns_a_write_mode_on(tmp_path: Path, arguments: list[str]) -> None:
    home, trap = Path(os.path.realpath(tmp_path)) / "home", tmp_path / "trap"
    home.mkdir()
    done = subprocess.run(
        [sys.executable, "-c", _LAUNCHER, str(trap), "applemusic_mcp", *arguments],
        env=_environment(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 2 and done.stdout == b""
    assert trap.read_text().splitlines() == ["ended"]


def test_the_trap_catches_what_it_should(tmp_path: Path) -> None:
    """Otherwise an empty trap would prove nothing."""
    trap = tmp_path / "trap"
    (tmp_path / "leaving.py").write_text(
        "import ctypes, socket, subprocess\n"
        "import applemusic_mcp.confirmation\n"
        "for leave in (lambda: subprocess.run(['/usr/bin/true']),\n"
        "              lambda: socket.getaddrinfo('host.invalid', 443),\n"
        "              lambda: socket.socket().connect(('127.0.0.1', 9)),\n"
        "              lambda: ctypes.CDLL('/nowhere/Security.framework/Security'),\n"
        "              lambda: ctypes.CDLL('/nowhere/Other.framework/Other')):\n"
        "    try:\n"
        "        leave()\n"
        "    except OSError:\n"
        "        pass\n"
    )
    subprocess.run(
        [sys.executable, "-c", _LAUNCHER, str(trap), "leaving"],
        env=_environment(tmp_path, PYTHONPATH=str(tmp_path)),
        timeout=60,
        check=True,
    )
    noted = trap.read_text().splitlines()
    assert noted[-2:] == ["ended", "the engine was loaded"]
    exits = {"subprocess.Popen", "socket.getaddrinfo", "socket.connect", "keychain", "framework"}
    assert exits <= set(noted)


@pytest.mark.skipif(
    not hasattr(socket.socket, "sendmsg"), reason="this platform has no socket.sendmsg"
)
def test_the_trap_stops_a_message_before_it_leaves(tmp_path: Path) -> None:
    """The two sockets are a pair inside the child, so no network could carry the byte."""
    trap = tmp_path / "trap"
    (tmp_path / "leaving.py").write_text(
        "import socket\n"
        "sender, receiver = socket.socketpair()\n"
        "receiver.setblocking(False)\n"
        "try:\n"
        "    sender.sendmsg([b'-'])\n"
        "except OSError as refused:\n"
        "    print(refused)\n"
        "try:\n"
        "    print(receiver.recv(1))\n"
        "except BlockingIOError:\n"
        "    print('nothing has left')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", _LAUNCHER, str(trap), "leaving"],
        env=_environment(tmp_path, PYTHONPATH=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert done.stdout.splitlines() == ["not in this test", "nothing has left"]
    assert trap.read_text().splitlines() == ["socket.sendmsg", "ended"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the keychain is a part of macOS")
@pytest.mark.parametrize(
    "way_in",
    [
        "from applemusic_mcp.credential_store import MacSecurity; MacSecurity()",
        "import ctypes; ctypes.CDLL(None).SecKeychainFindGenericPassword",
    ],
    ids=["the store of this package", "a library that is already there"],
)
def test_the_trap_stops_the_keychain_before_any_call(tmp_path: Path, way_in: str) -> None:
    trap = tmp_path / "trap"
    (tmp_path / "leaving.py").write_text(way_in + "\n")
    done = subprocess.run(
        [sys.executable, "-c", _LAUNCHER, str(trap), "leaving"],
        env=_environment(tmp_path, PYTHONPATH=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 1
    assert done.stderr.splitlines()[-1] == "OSError: not in this test"
    assert trap.read_text().splitlines() == ["keychain", "ended"]


# ------------------------------------------------------------ with confirmed writes


@pytest.mark.parametrize("extra", [{}, {"APPLEMUSIC_ALLOW_UI": "1"}], ids=["option", "with ui"])
def test_the_option_does_not_start_without_a_window(tmp_path: Path, extra: dict[str, str]) -> None:
    """Off the Mac there is no window. On it, the trap stops the read of the permissions."""
    home, trap = Path(os.path.realpath(tmp_path)) / "home", tmp_path / "trap"
    home.mkdir()
    done = subprocess.run(
        [sys.executable, "-c", _LAUNCHER, str(trap), "applemusic_mcp", "serve", "--allow-writes"],
        env=_environment(home, **extra),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 2 and done.stdout == ""
    assert done.stderr.startswith("applemusic-mcp-secure: ")
    noted = trap.read_text().splitlines()
    tried = ["subprocess.Popen"] if sys.platform == "darwin" and not extra else []
    assert [event for event in noted if "." in event] == tried
    assert "ended" in noted


# The real server, with the stand-ins of ``test_confirmation`` and two prepared operations.
_WRITE_LAUNCHER = """
import json, sys
from pathlib import Path

trap, facts, written, folder, tests = sys.argv[1:]

def guard(event, given):
    if event in ("subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "socket.connect"):
        with open(trap, "a") as log:
            log.write(event + "\\n")
        raise OSError("not in this test")

sys.path.insert(0, tests)
from tests.test_confirmation import World, add
from tests.test_playlist_changes import FakeMusic
from applemusic_mcp import server

# Off the Mac the server hides every tool that needs Music.app, and then a write would only
# meet an unknown tool. This test is about the refusal of a write by a tool that is there.
server.APPLESCRIPT_AVAILABLE = True
world = World(Path(folder))
world.channel = world.checks = world
music = FakeMusic()
world.connect(music)
make, write = world.engine, music.add

def engine():
    made = make()
    ids = [made.prepare(add(1, 2)).operation_id, made.prepare(add(3)).operation_id]
    Path(facts).write_text(json.dumps(ids))
    return made

def add_one(playlist_id, song_id, start):
    # On disk at once: a client may end the process before it has closed.
    with open(written, "a") as log:
        log.write(song_id + "\\n")
    return write(playlist_id, song_id, start)

world.engine, music.add = engine, add_one
sys.addaudithook(guard)
server.main(write_mode=lambda: world)
"""


async def _approve(
    command: list[str], env: dict[str, str], facts: Path, written: Path
) -> dict[str, Any]:
    parameters = StdioServerParameters(command=sys.executable, args=command, env=env)
    seen: dict[str, Any] = {}
    async with stdio_client(parameters) as streams, ClientSession(*streams) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        seen["offered"] = {tool.name for tool in tools}
        seen["tool"] = next(tool for tool in tools if tool.name == "operation")
        seen["playlist"] = next(tool for tool in tools if tool.name == "playlist").description
        first, second = json.loads(facts.read_text())

        async def ask(action: str, operation_id: str) -> list[dict[str, Any]]:
            result = await client.call_tool(
                "operation", {"action": action, "operation_id": operation_id}
            )
            items: list[dict[str, Any]] = json.loads(_text(result))["data"]["items"]
            return items

        seen["approved"] = await ask("request_approval", first)
        while seen["approved"][0]["state"] in ("awaiting_user", "executing"):
            seen["approved"] = await ask("status", first)
        seen["again"] = _text(
            await client.call_tool(
                "operation", {"action": "request_approval", "operation_id": first}
            )
        )
        seen["kept"] = await ask("status", first)
        seen["withdrawn"] = await ask("cancel", second)
        seen["late"] = await ask("request_approval", second)
        seen["unknown"] = _text(
            await client.call_tool("operation", {"action": "status", "operation_id": "made-up"})
        )
        seen["new"] = _text(
            await client.call_tool("playlist", {"action": "create", "name": "New list"})
        )
        # A request of a client, from its preview to the write.
        request = {"action": "add", "playlist": "Road", "track": "T1,T4"}
        seen["alone"] = _text(await client.call_tool("playlist", {**request, "dry_run": True}))
        seen["prepared"] = json.loads(_text(await client.call_tool("playlist", request)))
        seen["before"] = written.read_text().split()
        third = seen["prepared"]["data"]["items"][0]["operation_id"]
        seen["added"] = await ask("request_approval", third)
        while seen["added"][0]["state"] in ("awaiting_user", "executing"):
            seen["added"] = await ask("status", third)
        seen["write"] = _text(
            await client.call_tool("playlist", {"action": "delete", "playlist": "Road"})
        )
        seen["config"] = _text(await client.call_tool("config", {"action": "info"}))
    return seen


def test_a_whole_approval_over_the_protocol(tmp_path: Path) -> None:
    root = Path(os.path.realpath(tmp_path))
    home, trap, facts, written = (root / name for name in ("home", "trap", "facts", "written"))
    home.mkdir()
    places = [trap, facts, written, root / "confirm", Path(__file__).parents[1]]
    command = ["-c", _WRITE_LAUNCHER, *map(str, places)]
    seen = asyncio.run(asyncio.wait_for(_approve(command, _environment(home), facts, written), 90))

    schema = getattr(seen["tool"], "inputSchema", None) or seen["tool"].input_schema
    assert set(schema["properties"]) == set(schema["required"]) == {"action", "operation_id"}
    assert seen["approved"] == [
        {"type": "operation", "state": "executed"},
        {"type": "track", "id": "T1", "state": "added"},
        {"type": "track", "id": "T2", "state": "added"},
    ]
    assert json.loads(seen["again"])["code"] == "unknown_operation"
    assert seen["kept"] == seen["approved"]
    assert seen["withdrawn"] == seen["late"] == [{"type": "operation", "state": "cancelled"}]
    assert json.loads(seen["unknown"])["code"] == "unknown_operation"
    assert "playlist" in seen["offered"] and is_constant(seen["write"], "denied")
    assert json.loads(seen["config"])["code"] == "ok" and "read-only" not in seen["config"]
    assert json.loads(seen["new"])["data"]["items"][0]["state"] == "prepared"
    assert "operation_id" not in seen["alone"]
    # The client is told that the two requests exist and that they only prepare.
    assert "only prepare a change" in seen["playlist"] and "Read-only" not in seen["playlist"]
    states = [item.get("state") for item in seen["prepared"]["data"]["items"]]
    assert states == ["prepared", None, "to_add", "already_present"]
    assert seen["added"] == [
        {"type": "operation", "state": "executed"},
        {"type": "track", "id": "T4", "state": "added"},
        {"type": "track", "id": "T1", "state": "already_present"},
    ]
    # The writer was reached for the approved operations only, once for each track.
    assert seen["before"] == ["T1", "T2"] and written.read_text().split() == ["T1", "T2", "T4"]
    assert not trap.exists()
