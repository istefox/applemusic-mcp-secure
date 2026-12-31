"""Run the real server as a child process, with doubles at its last exits.

The parent side starts the command line of this package over stdio and keeps every byte
that comes back. The child side (``python -m tests.readonly_support``) installs its guards
before the application is imported, then runs the real entry point. A monkeypatch of the
parent would not reach the child.

Only the exits are replaced: the call that starts ``osascript``, the network adapter and
the keychain. Policy, dispatch, redaction and output are the shipped ones.

Nothing here writes a marker anywhere. Both sides derive the markers from a seed, and the
child reports what it did over a pipe, as names and counts.

What a read is about is plain data: a song with a name, and words to search for. It comes from
no seed and is no marker. Markers go where a secret or the detail of a failure goes, and no
read gives them back. ``leak`` breaks that on purpose, to show that a session is searched.
"""

from __future__ import annotations

import atexit
import base64
import builtins
import fcntl
import hashlib
import io
import json
import os
import re
import runpy
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit

REPOSITORY = Path(__file__).resolve().parent.parent
SERVICE = "applemusic-mcp-secure"
PRIVATE_KEY = "musickit-private-key"

# Two playlists that only their ID tells apart.
TWIN_NAME = "Twin List"
TWINS = {"A1A1A1A1A1A1A101": "First Twin Song", "A1A1A1A1A1A1A102": "Second Twin Song"}

# Every way out of the process that is reported.
EXITS = ("music", "http", "keychain", "refused")

# All that happens at these exits before the server exists. urllib3 binds a local socket
# while it is imported, to see if there is IPv6, and the guard refuses that too.
BOOTSTRAP = [{"channel": "refused", "exit": "listener"}]

# What the child reports about itself, because the parent can't see it.
INSIDE = ("written files", "used names", "arguments", "environment", "scripts", "addresses")

_WAIT = 30.0  # seconds for one answer; a slow runner needs a few
_CONTROL = b"\0"  # starts a line that is for the relay of the child, not for the server


# ------------------------------------------------------------------- markers


def markers(seed: str) -> dict[str, str]:
    """Return the marker texts of a run, one for each kind.

    Args:
        seed: Any text. The same one gives the same markers in both processes.

    Returns:
        Secrets and the detail of a failure, which belong in no channel at all. They look
        like no real credential. ``token`` is not among them: the server makes that one, so
        it is found by its shape.
    """
    # A line from the middle of the key, which no other key has.
    found = {"key": signing_key(seed).splitlines()[2][:40]}
    return found | {kind: _made_up(seed, kind) for kind in ("user", "detail")}


# What the reads of a session are about, the same in every run.
SONG = "Harbor Lights"
WORDS = "evening"


def _made_up(seed: str, kind: str) -> str:
    return f"qa{kind}" + hashlib.sha256(f"{seed}/{kind}".encode()).hexdigest()[:20]


def signing_key(seed: str) -> str:
    """Return the P-256 key of a run, made from its seed and used nowhere else."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    number = int.from_bytes(hashlib.sha256(seed.encode()).digest(), "big") >> 8
    return (
        ec.derive_private_key(number, ec.SECP256R1())
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


_SIGNED = re.compile(rb"eyJ[\w-]{10,}\.[\w-]{10,}")


def count(data: bytes, wanted: Mapping[str, str]) -> dict[str, int]:
    """Count the markers in some bytes.

    Args:
        data: What a channel carried.
        wanted: The texts to look for by kind, as ``markers`` returns them.

    Returns:
        The kinds that were found, each with its count. Empty when there is none.
    """
    found = {"token": len(_SIGNED.findall(data))}
    for kind, text in wanted.items():
        raw = text.encode()
        forms = {raw, raw.hex().encode(), base64.b64encode(raw).rstrip(b"=")}
        found[kind] = sum(data.count(form) for form in forms)
    return {kind: number for kind, number in found.items() if number}


# -------------------------------------------------------------------- parent


class Server:
    """One server process, from its start to its exit.

    It speaks the protocol directly, so that a test sees the exact bytes and can have two
    requests under way, with either version of the SDK.

    Attributes:
        home: The folder that the server takes for the user's home.
        events: What the child reported, in order.
        stdout: Every byte of the protocol.
        stderr: Every byte of the diagnostics.
    """

    def __init__(
        self,
        root: Path,
        *arguments: str,
        seed: str = "seed",
        environment: Optional[Mapping[str, str]] = None,
        **scenario: Any,
    ) -> None:
        """Start the process.

        Args:
            root: An empty folder of this test.
            *arguments: Command line of the server.
            seed: What the markers are made from.
            environment: Variables to add to the minimal environment.
            **scenario: See ``_Doubles``.
        """
        root = Path(os.path.realpath(root))  # the server refuses a root behind a link
        self.root = root
        self.seed = seed
        self.markers = markers(seed)
        self.plain = {"title": scenario.get("song", SONG), "query": WORDS}
        self.home, temporary = root / "home", root / "tmp"
        for folder in (self.home, temporary):
            folder.mkdir(exist_ok=True)
        self.events: list[dict[str, Any]] = []
        self.stdout, self.stderr = b"", b""
        self.offered: set[str] = set()
        self._answers: dict[int, dict[str, Any]] = {}
        self._answered: list[int] = []  # one entry for each answer, so a second one shows
        self._early: set[int] = set()  # answered while the child held its work
        self._marks = 0
        self._ended = False
        self._news = threading.Condition()
        self._next = 0
        package = Path(_package_folder())
        # Written out in full: nothing of the shell that runs the tests goes in.
        clean = {
            "HOME": str(self.home),
            "TMPDIR": str(temporary),
            "PATH": "/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
            "PYTHONPATH": os.pathsep.join([str(REPOSITORY), str(package)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "APPLEMUSIC_MCP_HOME": str(self.home),
        }
        reader, writer = os.pipe()
        settings = {"seed": seed, "ledger": writer, **scenario}
        self._process = subprocess.Popen(
            [sys.executable, "-m", "tests.readonly_support", json.dumps(settings)]
            # Options are those of "serve". A plain start has none, as in the usual setup.
            + (["serve", *arguments] if arguments else []),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=clean | dict(environment or {}),
            cwd=root,
            pass_fds=(writer,),
        )
        os.close(writer)
        self._threads = [
            threading.Thread(target=target, args=(source,), daemon=True)
            for target, source in (
                (self._read_answers, self._process.stdout),
                (self._read_diagnostics, self._process.stderr),
                (self._read_events, os.fdopen(reader, "rb")),
            )
        ]
        for thread in self._threads:
            thread.start()

    def __enter__(self) -> Server:
        return self

    def __exit__(self, kind: Any, *details: Any) -> None:
        if self._process.poll() is None:
            if kind is None:
                assert self.close() == 0, self.stderr.decode()
            else:
                self._process.kill()
        self._finish()

    # Each stream has a thread, so that a full pipe never stops the server.
    def _read_answers(self, stream: Any) -> None:
        for line in stream:
            with self._news:
                self.stdout += line
                message = json.loads(line)  # stdout carries the protocol and nothing else
                if "id" in message and "method" not in message:
                    self._answers[message["id"]] = message
                    self._answered.append(message["id"])
                self._news.notify_all()
        with self._news:
            self._news.notify_all()

    def _read_diagnostics(self, stream: Any) -> None:
        for line in stream:
            self.stderr += line

    def _read_events(self, stream: Any) -> None:
        for line in stream:
            with self._news:
                self.events.append(json.loads(line))
                self._news.notify_all()
        with self._news:
            self._news.notify_all()

    def _finish(self) -> None:
        self._process.wait(_WAIT)
        for thread in self._threads:
            thread.join(_WAIT)
        for stream in (self._process.stdin, self._process.stdout, self._process.stderr):
            if stream is not None:
                stream.close()
        self._ended = True

    def close(self) -> int:
        """End the session as a client does, and return the exit code."""
        if self._process.returncode is not None:
            return self._process.returncode
        assert self._process.stdin is not None
        self._process.stdin.close()
        code = self._process.wait(_WAIT)
        self._finish()
        return code

    def say(self, text: str) -> None:
        """Send one line that is no request, for the child that shows a sample."""
        self._write(text.encode() + b"\n")

    def _write(self, data: bytes) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(data)
        self._process.stdin.flush()

    def send(self, *requests: tuple[str, dict[str, Any]]) -> list[int]:
        """Send requests in one write.

        Args:
            *requests: Method and parameters of each.

        Returns:
            Their IDs, for ``receive``.
        """
        ids, lines = [], []
        for method, parameters in requests:
            message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": parameters}
            if not method.startswith("notifications/"):
                self._next += 1
                message["id"] = self._next
                ids.append(self._next)
            lines.append(json.dumps(message) + "\n")
        self._write("".join(lines).encode())
        return ids

    def receive(self, request: int) -> dict[str, Any]:
        """Wait for the whole answer to one request."""
        with self._news:
            arrived = self._news.wait_for(
                lambda: request in self._answers or self._process.poll() is not None, _WAIT
            )
            assert arrived and request in self._answers, self.stderr.decode()
            return self._answers[request]

    def start(self) -> dict[str, Any]:
        """Do the handshake, read the list of tools and return them by name."""
        hello = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "tests", "version": "1"},
        }
        [first] = self.send(("initialize", hello))
        assert self.receive(first)["result"]["serverInfo"]["name"].endswith(SERVICE)
        self.send(("notifications/initialized", {}))
        [listing] = self.send(("tools/list", {}))
        tools = {tool["name"]: tool for tool in self.receive(listing)["result"]["tools"]}
        self.offered = set(tools)
        self.effects()  # checks what came before the server, also for a test that never asks
        return tools

    def ask(self, *calls: tuple[str, dict[str, Any]]) -> list[int]:
        """Send the calls of some tools in one write, and return the ID of each request."""
        sent = [("tools/call", {"name": tool, "arguments": given}) for tool, given in calls]
        return self.send(*sent)

    def ask_and_hold(self, *calls: tuple[str, dict[str, Any]]) -> list[int]:
        """Send calls, and stop the server in the middle of its work until ``go``.

        Returns once the child reports that every request has reached it and that a double at
        an exit is holding the work. No time is guessed: without the reports this fails.
        """
        self._drain()  # so that no report of earlier work is taken for this one
        self._write(_CONTROL + b"hold\n")
        start = len(self.events)
        requests = self.ask(*calls)

        def held() -> bool:
            channels = [event["channel"] for event in self.events[start:]]
            return "held" in channels and set(requests) <= set(self._received())

        with self._news:
            arrived = self._news.wait_for(lambda: held() or self._process.poll() is not None, _WAIT)
            assert arrived and held(), "the requests did not arrive while the work was held"
            self._early |= set(requests) & set(self._answered)
        return requests

    def go(self) -> None:
        """Let the held work go on."""
        self._write(_CONTROL + b"go\n")

    def ask_together(self, *calls: tuple[str, dict[str, Any]]) -> list[int]:
        """Send calls that are all with the server before it can answer any of them."""
        requests = self.ask_and_hold(*calls)
        self.go()
        return requests

    def _received(self) -> list[int]:
        return [event["request"] for event in self.events if event["channel"] == "received"]

    def texts(self, requests: list[int]) -> list[str]:
        """Wait for the answers to some calls, and return the text of each."""
        return [self.receive(each)["result"]["content"][0]["text"] for each in requests]

    def were_pending_together(self, requests: list[int]) -> bool:
        """Whether the server had all these requests before it could answer one.

        The child tells, in the order in which it happened: each request that reached it, the
        moment its work was held, and the moment it went on. What the client meant to send
        proves nothing. How the server goes on is another matter: MCP 1 runs these tools one
        after the other, MCP 2 runs them in threads.
        """
        self._drain()
        with self._news:
            story = [
                (event["channel"], event.get("request"))
                for event in self.events
                if event["channel"] in ("received", "held", "go")
            ]
            answers = sorted(each for each in self._answered if each in requests)
        arrivals = [story.index(("received", each)) for each in requests]
        # Up to the first time that the work went on after the first request had arrived.
        after = story[min(arrivals) :]
        held = after[: after.index(("go", None))] if ("go", None) in after else []
        return (
            len(set(requests)) > 1
            and ("held", None) in held
            and all(("received", each) in held for each in requests)
            and answers == sorted(requests)
            and not self._early & set(requests)
        )

    def call_all(self, *calls: tuple[str, dict[str, Any]]) -> list[str]:
        """Call tools with one write for all the requests.

        Returns:
            The text of each answer, in the order of the calls.
        """
        return self.texts(self.ask(*calls))

    def call(self, tool: str, **arguments: Any) -> str:
        """Call one tool and return the text of its answer."""
        return self.call_all((tool, arguments))[0]

    def seen(self, *channels: str) -> list[dict[str, Any]]:
        """Return the events of some channels, once the child has reported them."""
        self._drain()
        return [event for event in self.events if event["channel"] in channels]

    def _drain(self) -> None:
        """Wait until the child has reported everything that it did up to now.

        The reports come over another pipe than the answers. So the child is asked for a
        mark, which it puts behind them once no thread of the application is at work any
        more. After the end of the process nothing can follow.
        """
        if self._ended:
            return
        if self._process.poll() is not None:
            self._finish()
            return
        self._marks += 1
        mark = {"channel": "mark", "number": self._marks, "busy": []}
        self._write(_CONTROL + b"mark %d\n" % self._marks)
        with self._news:
            assert self._news.wait_for(
                lambda: mark in self.events or self._process.poll() is not None, _WAIT
            ), "the child is still at work"
        if self._process.poll() is not None:
            self._finish()

    def _split(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return what happened at the exits before the server existed, and what came after."""
        events = self.seen("ready", *EXITS)
        started = [event["channel"] for event in events].index("ready")
        return events[:started], events[started + 1 :]

    def bootstrap(self) -> list[dict[str, Any]]:
        """Return what happened at the exits before the server existed, in order."""
        return self._split()[0]

    def effects(self) -> list[dict[str, Any]]:
        """Return everything that left the server or was refused at an exit.

        What came before the server is not in the list. It has to be ``BOOTSTRAP``, neither
        more nor less, or this fails.
        """
        before, after = self._split()
        assert before == BOOTSTRAP, f"unexpected events before the server: {before}"
        return after

    def files(self) -> dict[str, bytes]:
        """Return the files under the folder of this server, by relative path."""
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def written(self) -> dict[str, set[str]]:
        """Return each path that was opened for writing, with the kinds its file ever held.

        Both markers and plain data count. The paths are relative to the folder of this
        server, and a file has the name that it had when it was opened. See ``renamed``.
        """
        paths = {e["opening"]: e["path"] for e in self.events if e["channel"] == "opened"}
        held: dict[str, set[str]] = {path: set() for path in paths.values()}
        for event in self.events:
            if event["channel"] == "written files":
                held[paths[event["opening"]]] |= set(event["found"])
        return held

    def renamed(self) -> list[tuple[str, str]]:
        """Return the old and the new path of each file that got another name."""
        return [(e["old"], e["new"]) for e in self.events if e["channel"] == "renamed"]

    def found(self) -> dict[str, dict[str, int]]:
        """Count the markers in every channel, after the process has ended.

        Returns:
            A row for each channel, also for one where nothing was found.
        """
        return self._count(self.markers)

    def found_plain(self) -> dict[str, dict[str, int]]:
        """Count the song and the search words, which are no markers, in the same way."""
        return self._count(self.plain)

    def _count(self, wanted: Mapping[str, str]) -> dict[str, dict[str, int]]:
        self._assert_all_was_read()
        files = self.files()
        found = {
            "answers": count(self.stdout, wanted),
            "diagnostics": count(self.stderr, wanted),
            "files": count(b"\0".join(files.values()), wanted),
            "file names": count("\0".join(files).encode(), wanted),
        }
        kinds = {"token", *wanted}
        if wanted is not self.markers:  # the shape of a token is a matter of the markers
            kinds.discard("token")
            found = {
                channel: {kind: n for kind, n in row.items() if kind in kinds}
                for channel, row in found.items()
            }
        for channel in INSIDE:
            total: dict[str, int] = {}
            for event in self.events:
                if event["channel"] == channel:
                    for kind, number in event["found"].items():
                        if kind in kinds:
                            total[kind] = total.get(kind, 0) + number
            found[channel] = total
        return found

    def looks(self) -> dict[str, int]:
        """Return how often the child looked at each channel. Zero means: nothing to see."""
        return {
            channel: sum(event["channel"] == channel for event in self.events) for channel in INSIDE
        }

    def _assert_all_was_read(self) -> None:
        """Pair each effect with the look at what it carried. A gap is no clean channel."""
        channels = [event["channel"] for event in self.events]
        assert "ended" in channels, "the child did not report to the end"
        assert "unread" not in channels, "a file was written that nobody read back"
        opened = [event["opening"] for event in self.events if event["channel"] == "opened"]
        read = {event["opening"] for event in self.events if event["channel"] == "written files"}
        assert set(opened) == read, "an opening for writing has no look at its content"
        for effect, channel in (("music", "scripts"), ("http", "addresses")):
            assert channels.count(effect) == channels.count(channel), channel


def _package_folder() -> str:
    """The folder that holds the package under test, installed or not."""
    from importlib.util import find_spec

    spec = find_spec("applemusic_mcp")
    assert spec is not None and spec.origin is not None
    return str(Path(spec.origin).parent.parent)


# --------------------------------------------------------------------- child


class _Refused(OSError):
    """An exit that no simulated session may use. An ``OSError``, as a real refusal."""


class _Ledger:
    """Reports what the process does, one line of JSON for each event."""

    def __init__(
        self, descriptor: int, wanted: Mapping[str, str], plain: Mapping[str, str]
    ) -> None:
        self._descriptor = descriptor
        self._markers = wanted
        self._wanted = {**wanted, **plain}
        self._write = os.write  # the real one, before ``_Files`` takes its place
        self._lock = threading.Lock()

    def add(self, channel: str, **event: Any) -> None:
        line = (json.dumps({"channel": channel, **event}) + "\n").encode()
        with self._lock:  # a long line is not written in one piece
            while line:
                line = line[self._write(self._descriptor, line) :]

    def look(self, channel: str, data: bytes, **event: Any) -> None:
        """Report how often some bytes hold each wanted text, and never the bytes."""
        self.add(channel, found=count(data, self._wanted), **event)

    def label(self, text: str) -> str:
        """Return a text with each marker replaced by its kind. Plain data stays as it is."""
        for kind, marker in self._markers.items():
            text = text.replace(marker, f"<{kind}>")
        return text


class _Relay:
    """Stands between the client and the standard input of the server.

    It reports each request at the moment it reaches this process, which the server can't do
    while a tool is running, and keeps the control lines of the test for itself.
    """

    def __init__(self, ledger: _Ledger) -> None:
        self._ledger = ledger
        self._go = threading.Event()
        self._go.set()
        self._client = os.dup(0)
        reader, self._server = os.pipe()
        os.dup2(reader, 0)
        os.close(reader)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def gate(self) -> None:
        """Stop the work here while the test holds it."""
        if not self._go.is_set():
            self._ledger.add("held")
            assert self._go.wait(_WAIT), "nobody let the work go on"

    def _run(self) -> None:
        # Plain descriptors: a buffered reader in a daemon thread can stop the exit.
        rest = b""
        while data := os.read(self._client, 65536):
            *lines, rest = (rest + data).split(b"\n")
            for line in lines:
                self._take(line)
        os.close(self._server)

    def _take(self, line: bytes) -> None:
        if line.startswith(_CONTROL):
            self._control(*line[1:].decode().split())
            return
        try:
            message = json.loads(line)
        except ValueError:
            message = None  # the text of a sample
        if isinstance(message, dict) and "id" in message:
            self._ledger.add("received", request=message["id"])
        data = line + b"\n"
        while data:
            data = data[os.write(self._server, data) :]

    def _control(self, word: str, number: str = "0") -> None:
        if word == "hold":
            self._go.clear()
        elif word == "go":
            self._ledger.add("go")
            self._go.set()
        else:
            self._ledger.add("mark", number=int(number), busy=self._busy())

    def _busy(self) -> list[str]:
        """Wait for the threads that the application started, and name those still there."""
        own = (threading.main_thread(), self._thread)
        others = [thread for thread in threading.enumerate() if thread not in own]
        # The SDK keeps its workers, one of which always waits for the next request.
        others = [thread for thread in others if "AnyIO" not in thread.name]
        for thread in others:
            thread.join(_WAIT / 3)
        return [thread.name for thread in others if thread.is_alive()]


_WRITES = os.O_WRONLY | os.O_RDWR


def _path_of(descriptor: int) -> str:
    """Return the path of an open file or folder."""
    if sys.platform == "darwin":
        found = fcntl.fcntl(descriptor, fcntl.F_GETPATH, b"\0" * 1024)
        return os.fsdecode(found.rstrip(b"\0"))
    return os.readlink(f"/proc/self/fd/{descriptor}")


class _Raw(io.FileIO):
    """The lowest layer of a file object, which shows each writing to ``_Files``."""

    def __init__(self, files: _Files, file: Any, mode: str, closefd: bool, opener: Any) -> None:
        self._files = files
        super().__init__(file, mode, closefd, opener)

    def write(self, data: Any, /) -> int:
        written = super().write(data)
        self._files.changed(self.fileno())
        return written

    def truncate(self, size: Optional[int] = None, /) -> int:
        self._files.changed(self.fileno())
        left = super().truncate(size)
        self._files.changed(self.fileno())
        return left


class _Files:
    """Reads back everything that the process writes to a file, whatever becomes of it.

    Each opening for writing gets a number, and a second descriptor that only reads. The
    content stays readable through that one after a new name, a replacement or a removal. It
    is looked at after each writing, before the next opening of the same file, before a cut,
    and at the end. So every number needs a look, and the parent checks that it has one.

    What never leaves the buffer of a file object was not written, and is not looked at.
    """

    def __init__(self, ledger: _Ledger) -> None:
        self._ledger = ledger
        # Device and inode, with the number of the last opening and the descriptor.
        self._held: dict[tuple[int, int], tuple[int, int]] = {}
        self._number = 0
        self._lock = threading.RLock()
        self._inside = threading.local()
        self._open, self._open_file = os.open, io.open
        self._root = os.path.realpath(os.getcwd())  # a server starts in the folder of its test

    def install(self) -> None:
        """Take the place of the functions that open files and write to them."""

        def open_descriptor(
            path: Any, flags: int, mode: int = 0o777, *, dir_fd: Optional[int] = None
        ) -> int:
            def do() -> int:
                return self._open(path, flags, mode, dir_fd=dir_fd)

            return self._watched(do, path, dir_fd) if flags & _WRITES else do()

        def open_file(file: Any, mode: str = "r", *more: Any, **named: Any) -> Any:
            if not set(mode) & set("wax+"):
                return self._open_file(file, mode, *more, **named)

            def do() -> Any:
                return self._build(file, mode, *more, **named)

            # Around a descriptor there is no new opening, only a way to write to an old one.
            return do() if isinstance(file, int) else self._watched(do, file, None)

        # The package asks this set whether the system can open relative to a folder.
        os.supports_dir_fd.add(open_descriptor)
        os.open = open_descriptor
        io.open = builtins.open = open_file  # type: ignore[assignment]
        for name in ("write", "writev", "pwrite", "pwritev", "ftruncate", "sendfile"):
            if hasattr(os, name):
                setattr(os, name, self._reported(getattr(os, name)))

    def _reported(self, write: Callable[..., Any]) -> Callable[..., Any]:
        def do(descriptor: int, *more: Any, **named: Any) -> Any:
            written = write(descriptor, *more, **named)
            self.changed(descriptor)
            return written

        return do

    def _build(
        self,
        file: Any,
        mode: str,
        buffering: int = -1,
        encoding: Optional[str] = None,
        errors: Optional[str] = None,
        newline: Optional[str] = None,
        closefd: bool = True,
        opener: Any = None,
    ) -> Any:
        """Do what ``open`` does for writing, on a lowest layer that reports."""
        if buffering == 0 and "b" not in mode:
            raise ValueError("can't have unbuffered text I/O")
        raw = _Raw(self, file, mode.replace("b", "").replace("t", ""), closefd, opener)
        if buffering == 0:
            return raw
        size = buffering if buffering > 1 else io.DEFAULT_BUFFER_SIZE
        buffer = (io.BufferedRandom if "+" in mode else io.BufferedWriter)(raw, size)
        if "b" in mode:
            return buffer
        by_line = buffering == 1 or (buffering < 0 and raw.isatty())
        return io.TextIOWrapper(buffer, encoding, errors, newline, by_line)

    def _watched(self, do: Callable[[], Any], path: Any, folder: Optional[int]) -> Any:
        with self._lock:
            self.look_at(path, folder)  # the opening can empty it
            self._inside.on = True
            try:
                opened = do()
            finally:
                self._inside.on = False
            self._hold(opened if isinstance(opened, int) else opened.fileno(), path, folder)
            return opened

    def _hold(self, opened: int, path: Any, folder: Optional[int]) -> None:
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode):
            return  # a device or a pipe keeps nothing
        key = (info.st_dev, info.st_ino)
        self._number += 1
        self._ledger.add("opened", opening=self._number, path=self._shown(_path_of(opened)))
        self._ledger.look("used names", os.fsencode(path))
        if key in self._held:
            self._read(key)  # for the number that this one replaces
            reader = self._held[key][1]
        else:
            reader = self._open(path, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
            there = os.fstat(reader)
            if (there.st_dev, there.st_ino) != key:
                os.close(reader)
                return  # another file by now. The number stays without a look
        self._held[key] = (self._number, reader)

    def _shown(self, path: str) -> str:
        return self._ledger.label(os.path.relpath(path, self._root))

    def renamed(self, old: Any, new: Any, old_folder: int, new_folder: int) -> None:
        """Report the full path before and after. A folder is -1 where none was given."""
        paths = []
        for name, folder in ((old, old_folder), (new, new_folder)):
            place = os.getcwd() if folder == -1 else _path_of(folder)
            paths.append(self._shown(os.path.join(place, os.fsdecode(name))))
        self._ledger.add("renamed", old=paths[0], new=paths[1])

    def changed(self, descriptor: int) -> None:
        """Look at a file that has just been written to through this descriptor."""
        with self._lock:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                return
            key = (info.st_dev, info.st_ino)
            if key in self._held:
                self._read(key)
            else:
                self._ledger.add("unread")

    def check(self, path: Any) -> None:
        """Report an opening for writing that did not come through here."""
        if isinstance(path, int):  # only a descriptor gets a file object around it
            info = os.fstat(path)
            known = not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) in self._held
        else:
            known = getattr(self._inside, "on", False)
        if not known:
            self._ledger.add("unread")

    def look_at(self, path: Any, folder: Optional[int] = None) -> None:
        """Look at what a file holds now, if it is one that was written here."""
        try:
            if isinstance(path, int):
                info = os.fstat(path)
            else:
                info = os.stat(path, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            return  # a new file: there is nothing in it
        self._read((info.st_dev, info.st_ino))

    def _read(self, key: tuple[int, int]) -> None:
        if key in self._held:
            number, reader = self._held[key]
            with os.fdopen(os.dup(reader), "rb") as file:
                file.seek(0)
                self._ledger.look("written files", file.read(), opening=number)

    def finish(self) -> None:
        """Look at every file for the last time, also at those that have no name any more."""
        with self._lock:
            for key in self._held:
                self._read(key)
            self._ledger.add("ended")


class _Guard:
    """An audit hook: Python calls it before each of these operations, whoever asks.

    It can't be removed again, which is why it lives in the child only.
    """

    # Operations that end in another program, another host or the real keychain.
    REFUSED = {
        "subprocess.Popen": "program",
        "os.posix_spawn": "program",
        "os.exec": "program",
        "os.system": "program",
        "os.fork": "program",
        "os.forkpty": "program",
        "socket.getaddrinfo": "lookup",
        "socket.gethostbyname": "lookup",
        "socket.gethostbyaddr": "lookup",
        "socket.connect": "connection",
        "socket.bind": "listener",
        "socket.sendto": "connection",
        "socket.sendmsg": "connection",
    }

    def __init__(self, ledger: _Ledger, files: _Files) -> None:
        self._ledger = ledger
        self._files = files
        self._busy = threading.local()

    def __call__(self, event: str, arguments: tuple[Any, ...]) -> None:
        if getattr(self._busy, "on", False):
            return  # the guard's own reads
        self._busy.on = True
        try:
            self._check(event, arguments)
        finally:
            self._busy.on = False

    def _check(self, event: str, arguments: tuple[Any, ...]) -> None:
        exit_ = self.REFUSED.get(event)
        if event == "ctypes.dlopen" and "Security.framework" in str(arguments[0]):
            exit_ = "keychain"
        if exit_ is not None:
            self._ledger.add("refused", exit=exit_)
            raise _Refused(f"no {exit_} in this test")
        if event == "open" and isinstance(arguments[2], int) and arguments[2] & _WRITES:
            self._files.check(arguments[0])
        elif event == "os.truncate":
            self._files.look_at(arguments[0])
        elif event in ("os.rename", "os.link", "os.symlink"):
            for name in arguments[:2]:
                self._ledger.look("used names", os.fsencode(name))
            if event == "os.rename":
                self._files.renamed(*arguments)
        elif event == "os.mkdir":
            self._ledger.look("used names", os.fsencode(arguments[0]))


class _Doubles:
    """What answers in place of Music.app, the network and the keychain.

    Args:
        ledger: Where each request is reported, with its exact target.
        gate: Called at each exit. It returns when the work may go on.
        settings: The scenario. ``store`` is a state of the keychain: ready, empty, locked,
            unknown, denied, expired, damaged or other.

    Words in a request change the answer, so that one session can hold a failure and what
    comes after it: ``refuse`` and ``stall`` for Music.app, ``fail`` and ``pair`` for the
    network. A pair gets answers that tell its searches apart. ``repair`` makes the keychain
    ready again.

    ``song`` is the name of the song that every search finds, ``SONG`` without it. With
    ``leak`` the name of the song is a marker. No real server does that: it stands for a
    secret that reached the data of a read.

    ``rating`` is what the catalog says of each song, ``clean`` without it. With None the
    catalog says nothing. Only a song with a rating goes into the cache, which is one of the
    channels to search.
    """

    def __init__(
        self, ledger: _Ledger, gate: Callable[[], None], settings: Mapping[str, Any]
    ) -> None:
        self._ledger = ledger
        self._gate = gate
        self._settings = settings
        self._markers = markers(settings["seed"])
        self._title = (
            self._markers["detail"] if settings.get("leak") else settings.get("song", SONG)
        )

    # -- Music.app

    def run(self, argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        self._gate()
        script = argv[-1]
        asked = [key for key in TWINS if key in script]
        self._ledger.add(
            "music",
            program=argv[0],
            options=argv[1:-1],
            applications=sorted(set(re.findall(r'application "([^"]+)"', script))),
            playlists=asked,
            timeout=options.get("timeout"),
            shell=options.get("shell"),
        )
        self._ledger.look("scripts", "\0".join(argv).encode())
        if "repair" in script:
            self._repair()
        if "stall" in script:
            raise subprocess.TimeoutExpired(argv[0], options.get("timeout") or 0)
        if "refuse" in script:
            error = f"execution error: {self._markers['detail']} (-1743)"
            return subprocess.CompletedProcess(argv, 1, "", error)
        return subprocess.CompletedProcess(argv, 0, self._say(script, asked), "")

    def _say(self, script: str, asked: list[str]) -> str:
        if "properties of every user playlist" in script:
            return "\n".join(f"{TWIN_NAME}|||{key}|||false|||1|||3:30" for key in TWINS)
        if "player state" in script:
            return f"state:playing\nname:{self._title}\nartist:Nova Quartet"
        if "total:" in script and asked:
            key = asked[0]
            return f"total:1\n{TWINS[key]}|||Nova Quartet|||Album|||210|||Ambient|||2009|||{key}"
        if "total:" in script:
            song = f"{self._title}|||Nova Quartet|||Album|||210|||Ambient|||2009|||B1B1B1B1B1B1B101"
            return f"total:1\n{song}|||unknown"
        return ""

    # -- network

    def send(self, request: Any, **options: Any) -> Any:
        import requests

        self._gate()
        parts = urlsplit(request.url)
        asked = dict(parse_qsl(parts.query))
        term = asked.get("term", "")
        event: dict[str, Any] = {
            "method": request.method,
            "origin": f"{parts.scheme}://{parts.netloc}",
            "path": parts.path,
            "query": {name: self._ledger.label(value) for name, value in asked.items()},
            # Whether they are there. What they hold is never reported.
            "signed": "Authorization" in request.headers,
            "personal": "Music-User-Token" in request.headers,
            "cookies": "Cookie" in request.headers,
        }
        self._ledger.add("http", **event)
        self._ledger.look("addresses", request.url.encode())
        response = requests.Response()
        response.url, response.request = request.url, request
        response.status_code = 500 if term.startswith("fail") else 200
        name = f"Answer to {term}" if term.startswith("pair") else self._title
        body = self._detail() if term.startswith("fail") else self._found(parts, name)
        response._content = json.dumps(body).encode()
        return response

    def _detail(self) -> dict[str, Any]:
        text = self._markers["detail"]
        return {"errors": [{"status": "500", "code": "50000", "title": text, "detail": text}]}

    def _found(self, parts: Any, title: str) -> dict[str, Any]:
        if parts.netloc == "itunes.apple.com":
            row = {"trackId": 7, "trackName": title, "artistName": "Nova Quartet"}
            return {"results": [{**row, "collectionName": "Album", "trackTimeMillis": 210000}]}

        def song(key: str, name: str) -> dict[str, Any]:
            attributes = {
                "name": name,
                "artistName": "Nova Quartet",
                "albumName": "Album",
                "durationInMillis": 210000,
                "genreNames": ["Ambient"],
                "releaseDate": "2009-03-01",
            }
            if rating := self._settings.get("rating", "clean"):
                attributes["contentRating"] = rating
            return {"id": key, "type": "songs", "attributes": attributes}

        if parts.path.endswith("/search"):
            return {"results": {"songs": {"data": [song("7", title)]}}}
        *_, kind, last = parts.path.split("/")
        if kind == "songs" and last.isdigit():
            return {"data": [song(last, f"Song {last}")]}
        return {"data": [], "results": {}}

    # -- keychain

    def keychain(self) -> Any:
        """Return the store in the state of the scenario."""
        from applemusic_mcp import credential_store as cs

        from .fake_keychain import DENIED, FakeKeychain

        state = self._settings.get("store", "ready")
        ledger = self._ledger

        class Reported(FakeKeychain):
            """Reports the exact item that each call is about."""

            def _run(self, op: str, service: str, action: Callable[[], Any]) -> Any:
                account = self.targets[-1][2]
                ledger.add("keychain", operation=op, service=service, account=account)
                return super()._run(op, service, action)

        self._fake = fake = Reported()
        now = "2026-01-01T00:00:00Z"
        for kind, value, more in (
            (cs.PRIVATE_KEY, signing_key(self._settings["seed"]), ("TEAM123456", "KEY1234567")),
            (cs.USER_TOKEN, self._markers["user"], (None, None)),
        ):
            fake.items[kind] = cs.Credential(kind, value, now, None, *more).to_json()
        self._ready = dict(fake.items)
        if state == "empty":
            fake.items.clear()
        elif state == "expired":
            old = json.loads(fake.items[cs.PRIVATE_KEY])
            fake.items[cs.PRIVATE_KEY] = json.dumps(old | {"expires_at": "2026-01-02T00:00:00Z"})
        elif state == "damaged":
            fake.items[cs.PRIVATE_KEY] = json.dumps({"value": self._markers["detail"]})
        elif state == "denied":
            fake.fail["get"] = [DENIED] * 100
        elif state == "locked":
            fake.is_unlocked = False
        elif state == "unknown":
            fake.is_unlocked = None
        elif state == "other":  # another keychain took the place of the login one
            fake.is_login = False
        return fake.unchecked_store()

    def _repair(self) -> None:
        fake = self._fake
        fake.items = dict(self._ready)
        fake.fail.clear()
        fake.is_unlocked = fake.is_login = True


def _probe(channel: str, text: str, ledger: _Ledger) -> None:
    """Put a text in one channel, to show that the search finds it there."""
    if channel == "answers":
        print(json.dumps({"text": text}), flush=True)
    elif channel == "diagnostics":
        print(text, file=sys.stderr, flush=True)
    elif channel == "file names":
        _write(f"tmp/{text}", "nothing")  # the process starts in the folder of its test
    elif channel == "folder names":
        os.mkdir(f"tmp/{text}")
        os.rmdir(f"tmp/{text}")
    elif channel == "files":
        _write("tmp/sample", text)
    elif channel == "removed":
        _write("tmp/sample", text)
        os.remove("tmp/sample")
    elif channel == "replaced":
        _write("tmp/sample", text)
        _write("tmp/other", "nothing")
        os.replace("tmp/other", "tmp/sample")
    elif channel == "written again":
        for content in ("nothing", text, "nothing"):
            _write("tmp/sample", content)
    elif channel == "cut":
        _write("tmp/sample", text)
        os.truncate("tmp/sample", 0)
    elif channel == "overwritten":  # within one opening, through a file object
        with open("tmp/sample", "w+") as file:
            for content in (text, "nothing"):
                file.seek(0)
                file.truncate()
                file.write(content)
                file.flush()
    elif channel == "overwritten below":  # the same with nothing but a descriptor
        descriptor = os.open("tmp/sample", os.O_RDWR | os.O_CREAT, 0o600)
        os.write(descriptor, text.encode())
        os.pwrite(descriptor, b"-" * len(text), 0)
        os.close(descriptor)
    elif channel == "late":  # an effect of a thread, after the answer
        threading.Timer(0.3, ledger.add, ("music",)).start()
        print(json.dumps({"id": 1}), flush=True)
        sys.stdin.read()
    elif channel == "unread":
        with io.FileIO("tmp/sample", "w") as raw:  # below the functions that are watched
            raw.write(text.encode())


def _write(path: str, text: str) -> None:
    with open(path, "w") as file:
        file.write(text)


def _send_message() -> None:
    """Send one byte between two sockets of this process, which no network carries.

    ``sendmsg`` can go out without a call to ``connect``. The other end is read in any case:
    a refusal that came after the byte had left would be no refusal.
    """
    import socket

    sender, receiver = socket.socketpair()
    with sender, receiver:
        receiver.setblocking(False)
        try:
            sender.sendmsg([b"-"])
        finally:
            try:
                receiver.recv(1)
            except BlockingIOError:
                pass  # nothing has left
            else:
                raise AssertionError("the message was sent")


def _try_exit(exit_: str) -> None:
    """Use an exit that the guard must refuse. Nothing is reached if it does not."""
    import ctypes
    import socket

    attempts: dict[str, Callable[[], Any]] = {
        "program": lambda: subprocess.run(["/usr/bin/true"], check=False),
        "lookup": lambda: socket.getaddrinfo("host.invalid", 443),
        "connection": lambda: socket.socket().connect(("127.0.0.1", 9)),
        "message": _send_message,
        "listener": lambda: socket.socket().bind(("127.0.0.1", 0)),
        "keychain": lambda: ctypes.CDLL("/nowhere/Security.framework/Security"),
    }
    attempts[exit_]()


def child(settings: Mapping[str, Any], arguments: list[str]) -> None:
    """Install the guards and the doubles, then run the command line of the package."""
    seed = settings["seed"]
    plain = {"title": settings.get("song", SONG), "query": WORDS}
    ledger = _Ledger(settings["ledger"], markers(seed), plain)
    files = _Files(ledger)
    relay = _Relay(ledger)
    files.install()
    atexit.register(files.finish)  # the first one in is the last one to run
    sys.addaudithook(_Guard(ledger, files))
    ledger.look("arguments", "\0".join(sys.orig_argv).encode())
    ledger.look("environment", "\0".join(f"{k}={v}" for k, v in os.environ.items()).encode())

    if "exit" in settings:
        _try_exit(settings["exit"])
        return
    if "probe" in settings:
        _probe(settings["probe"], sys.stdin.readline().strip(), ledger)
        return

    if "early" in settings:
        try:
            _try_exit(settings["early"])
        except _Refused:
            pass  # the session goes on, so only the report can show it

    # From here on the application is imported.
    import requests

    from applemusic_mcp import applescript, processes
    from applemusic_mcp import credential_store as cs

    doubles = _Doubles(ledger, relay.gate, settings)

    def refuse(*given: Any, **named: Any) -> Any:
        ledger.add("refused", exit="keychain")
        raise _Refused("no keychain in this test")

    processes.subprocess.run = doubles.run  # type: ignore[assignment]
    requests.adapters.HTTPAdapter.send = (  # type: ignore[method-assign]
        lambda self, request, **options: doubles.send(request, **options)
    )
    cs._store = doubles.keychain()
    cs.MacSecurity = cs._macos_backend = refuse  # type: ignore[assignment,misc]
    applescript.is_available = lambda: True  # a Mac with Music.app, also on Linux
    ledger.add("ready")
    sys.argv = ["applemusic_mcp", *arguments]
    runpy.run_module("applemusic_mcp", run_name="__main__")


if __name__ == "__main__":
    child(json.loads(sys.argv[1]), sys.argv[2:])
