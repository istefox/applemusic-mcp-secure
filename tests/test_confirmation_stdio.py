"""The public entry points stay read-only while the confirmation engine exists.

The real server runs in a child process, started in each way that the package offers. Traps
stand where the child would start a program, use the network or load the keychain.
"""

from __future__ import annotations

import asyncio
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
    [["serve", "--level", "write"], ["serve", "--write"], ["serve", "--confirm"], ["operation"]],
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
