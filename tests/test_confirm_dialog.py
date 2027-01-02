"""The approval window and the reads around it, with stand-ins for macOS.

No test opens a window or reads the real session: ``conftest`` stops both. The cases named
``SIM-`` are those of the native verification kit, run against the module that ships.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import threading
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import pytest

from applemusic_mcp import _host_permissions, audit_log, confirm_dialog, processes
from applemusic_mcp.confirm_dialog import (
    CLOSING,
    WARNING,
    DialogChannel,
    DialogWindow,
    Mac,
    MacChecks,
    Parts,
    window_height,
    window_text,
)
from applemusic_mcp.confirmation import (
    AddTracks,
    Answer,
    CreatePlaylist,
    Engine,
    Host,
    HostState,
    NotPrepared,
    Operation,
    Outcome,
    Playlist,
    Route,
    Session,
    State,
    Status,
    Track,
    UnknownOperation,
)

ADR = Path(__file__).parents[1] / "docs/adr/0002-write-confirmation.md"
ME = os.getuid()
USABLE = Session(True, ME, None, True, False)
NO_PERMISSION = b'{"controls_interface": false, "posts_events": false}\n'
PERMISSION = b'{"controls_interface": true, "posts_events": true}\n'


def track(number: int, **changes: Any) -> Track:
    return replace(Track(f"T{number}", f"Song {number}", "Artist", "Album"), **changes)


def add(*tracks: Track, **changes: Any) -> AddTracks:
    source = Playlist("P1", "Road", ("OLD1", "OLD2"))
    return replace(AddTracks(source, tracks or (track(1),), Route.MUSIC_APP), **changes)


def plain(operation: Operation, host: HostState = HostState.ABSENT) -> str:
    """The text without the marks that only set a direction."""
    return window_text(operation, host).replace("\u2068", "").replace("\u2069", "")


# ------------------------------------------------------------------- the text


def test_the_script_is_the_one_of_the_decision() -> None:
    found = re.search(r"```applescript\n(.*?)```", ADR.read_text(encoding="utf-8"), re.DOTALL)
    assert found and found.group(1) == processes.WINDOW_SCRIPT


def test_the_fixed_lines_are_those_of_the_decision() -> None:
    adr = ADR.read_text(encoding="utf-8")
    for line in (WARNING, *CLOSING, confirm_dialog.HOST_WARNING):
        assert line in adr


def test_the_text_for_one_track() -> None:
    assert plain(add()) == (
        'Add 1 track to the playlist "Road"?\n'
        "\n"
        "Asked by an assistant connected to Apple Music MCP.\n"
        "Playlist ID: P1\n"
        "Tracks in the playlist now: 2\n"
        "\n"
        "Track to add:\n"
        '1. "Song 1", Artist, "Album"\n'
        "\n"
        "Nothing changes unless Approve is pressed.\n"
        "This window closes by itself after 2 minutes, without changes."
    )


def test_the_text_for_several_tracks_with_every_line() -> None:
    operation = add(
        track(1, enters_library=True),
        track(2, title="x" * 121),
        skipped=(track(3), track(4)),
    )
    assert plain(operation, HostState.PRESENT) == (
        'Add 2 tracks to the playlist "Road"?\n'
        "\n"
        "Asked by an assistant connected to Apple Music MCP.\n"
        "Playlist ID: P1\n"
        "Tracks in the playlist now: 2\n"
        "\n"
        "Tracks to add, in this order:\n"
        '1. [+library] "Song 1", Artist, "Album"\n'
        f'2. [shortened] "{"x" * 99}\u2026{"x" * 20}", Artist, "Album"\n'
        "\n"
        "[+library]: the track is also added to your Apple Music library.\n"
        "[shortened]: a name is too long to be shown in full.\n"
        "2 requested tracks are already in the playlist and are skipped.\n"
        "\n"
        "The app that runs this server can control this Mac. "
        "If you did not ask for this change, press Cancel.\n"
        "\n"
        "Nothing changes unless Approve is pressed.\n"
        "This window closes by itself after 2 minutes, without changes."
    )


def test_the_text_for_the_most_tracks() -> None:
    text = plain(add(*map(track, range(1, 26)), skipped=(track(99),)))
    assert text.startswith('Add 25 tracks to the playlist "Road"?\n')
    assert re.findall(r"^(\d+)\. ", text, re.MULTILINE) == [str(n) for n in range(1, 26)]
    assert "\n1 requested track is already in the playlist and is skipped.\n" in text


@pytest.mark.parametrize(
    "description, same, extra",
    [
        ("", 0, ""),
        (
            "For the road",
            1,
            'Description: "For the road"\n'
            "1 playlist with this name already exists. Another one is created.\n",
        ),
        ("", 2, "2 playlists with this name already exist. Another one is created.\n"),
    ],
)
def test_the_text_for_a_new_playlist(description: str, same: int, extra: str) -> None:
    assert plain(CreatePlaylist("New list", description, same)) == (
        'Create the playlist "New list"?\n'
        "\n"
        "Asked by an assistant connected to Apple Music MCP.\n"
        "The playlist is empty and is added to your Apple Music library.\n"
        f"{extra}\n"
        "Nothing changes unless Approve is pressed.\n"
        "This window closes by itself after 2 minutes, without changes."
    )


@pytest.mark.parametrize("operation", [add(), CreatePlaylist("New list", "", 0)])
def test_the_warning_is_there_only_with_the_permission(operation: Operation) -> None:
    absent, present = (window_text(operation, state) for state in HostState)
    if WARNING in absent:
        absent, present = present, absent
    assert present.count(WARNING) == 1 and WARNING not in absent
    assert present.replace(WARNING + "\n\n", "") == absent


def test_a_name_can_add_no_line_and_close_no_quote() -> None:
    name = 'x"?\nTracks to add:\r\u2028\u202e1. \u201cOther\u201d\x00'
    operation = add(track(1, title=name, artist=name, album=name))
    operation = replace(operation, playlist=Playlist("P1", name, ()))
    text = window_text(operation, HostState.ABSENT)
    assert len(text.split("\n")) == len(window_text(add(), HostState.ABSENT).split("\n"))
    row = next(line for line in text.split("\n") if line.startswith("1. "))
    assert row.count('"') == 4 and "\u202e" not in text and "\x00" not in text


def test_each_name_keeps_its_own_direction() -> None:
    assert '1. "\u2068Song 1\u2069", \u2068Artist\u2069, "\u2068Album\u2069"' in window_text(
        add(), HostState.ABSENT
    )


@pytest.mark.parametrize(
    "first, second",
    [
        ("Don't", "Don't"),
        ("Don't", "Don\u2019t"),
        ("\u2764", "\u2764\ufe0f"),
        ("ab", "a\u200db"),
        ("x" * 99 + "1" * 30 + "x" * 20, "x" * 99 + "2" * 30 + "x" * 20),
    ],
    ids=["same", "apostrophe", "emoji variant", "joiner", "cut out"],
)
def test_rows_that_look_the_same_show_their_ids(first: str, second: str) -> None:
    text = plain(add(track(1, title=first), track(2, title=second), track(3)))
    assert "[ID T1] " in text and "[ID T2] " in text and "[ID T3]" not in text


def test_a_name_with_nothing_visible_shows_the_id() -> None:
    text = plain(add(track(1, title="\u200b\u3164")))
    assert '1. [ID T1] "(no name)", Artist, "Album"' in text


def test_a_long_playlist_name_is_marked_before_the_name() -> None:
    text = plain(replace(add(), playlist=Playlist("P1", "r" * 81, ())))
    assert text.startswith(f'Add 1 track to the playlist [shortened] "{"r" * 59}\u2026{"r" * 20}"?')
    assert "[shortened]: a name" in text


def test_the_cut_leaves_no_loose_mark() -> None:
    title = "x" * 110 + "e" + "\u0301" + "x" * 19 + "y"
    shown, cut = confirm_dialog._shown("\u0323".join(["q" * 60, "z" * 70]), "title")
    assert cut and "\u2026\u0323" not in shown
    assert "\u2026\u0301" not in confirm_dialog._shown(title, "title")[0]


@pytest.mark.parametrize("bad", ["P1\nNothing changes", "P 1", "", "x" * 65, "P\u202e1"])
def test_an_id_that_is_not_plain_gets_no_window(bad: str) -> None:
    channel = DialogChannel(lambda: 2000.0)
    for operation in (
        replace(add(), playlist=Playlist(bad, "Road", ())),
        add(track(1, id=bad)),
    ):
        with pytest.raises(ValueError, match="can't be shown"):
            window_text(operation, HostState.ABSENT)
        assert channel.fits(operation) is False


# --------------------------------------------------------------------- the size


def test_the_size_rule() -> None:
    assert window_height("x" * 50) == 16 + 110
    assert window_height("x" * 51 + "\n") == 3 * 16 + 110
    assert window_height("\u6f22" * 26) == 2 * 16 + 110  # two columns each
    assert window_height("\u2068" * 60) == 16 + 110  # not drawn


def test_the_size_counts_the_warning_that_is_not_shown() -> None:
    with_it = window_height(window_text(add(), HostState.PRESENT))
    without = window_height(window_text(add(), HostState.ABSENT))
    assert with_it > without
    just = with_it / 0.95
    assert DialogChannel(lambda: just + 0.1).fits(add()) is True
    assert DialogChannel(lambda: just - 0.1).fits(add()) is False


def test_an_unknown_display_fits_nothing() -> None:
    def fails() -> float:
        raise OSError("no display")

    assert DialogChannel(lambda: 0.0).fits(add()) is False
    assert DialogChannel(lambda: float("nan")).fits(add()) is False
    assert DialogChannel(fails).fits(add()) is False


# ------------------------------------------------------------- the window process


def script(code: str) -> DialogWindow:
    """A window drawn by a harmless process."""
    return DialogWindow(
        subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
    )


def answer_of(window: DialogWindow) -> Optional[Answer]:
    window._process.wait(30)
    first = window.poll()
    window.close()
    assert window.poll() is first
    return first


@pytest.mark.parametrize(
    "code, expected",
    [
        ("print('approved')", Answer(0, "approved\n", False)),
        ("print('refused')", Answer(0, "refused\n", False)),
        (
            "import sys; sys.stderr.write('execution error: User canceled. (-128)'); sys.exit(1)",
            Answer(1, "", True),
        ),
        ("import sys; sys.stderr.write('(-1712)'); sys.exit(1)", Answer(1, "", False)),
        ("import sys; sys.stderr.write('(-128)')", Answer(0, "", False)),
        ("import os; os.kill(os.getpid(), 9)", Answer(-9, "", False)),
    ],
    ids=["approve", "gave up", "cancel", "other error", "cancel with success", "killed"],
)
def test_what_the_process_says(code: str, expected: Answer) -> None:
    assert answer_of(script(code)) == expected


def test_an_open_window_has_no_answer_and_can_be_closed() -> None:
    window = script("import time; time.sleep(60)")
    assert window.poll() is None
    window.close()
    assert window._process.returncode is not None
    last = window.poll()
    assert last is not None and last.exit_code != 0


def test_a_window_that_ignores_the_first_signal_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    window = script(
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)"
    )
    assert window._process.stdout is not None
    assert window._process.stdout.readline() == "ready\n"
    wait = window._process.wait
    monkeypatch.setattr(
        window._process, "wait", lambda timeout=None: wait(timeout and timeout / 10)
    )
    window.close()
    assert window._process.returncode == -9


class _Started(Exception):
    pass


def test_the_command_of_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[Any] = []

    def popen(*args: Any, **options: Any) -> None:
        given.append((args, options))
        raise _Started

    monkeypatch.setattr(processes.subprocess, "Popen", popen)  # type: ignore[attr-defined]
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "music")
    with pytest.raises(_Started):
        DialogChannel(lambda: 2000.0).open(add(), HostState.PRESENT)
    (command,), options = given[0]
    text = window_text(add(), HostState.PRESENT)
    fixed = ["/usr/bin/osascript", "-e", processes.WINDOW_SCRIPT, "Apple Music MCP"]
    assert command == [*fixed, text, "120"]
    assert options["env"] == {"PATH": "/usr/bin:/bin", "LC_CTYPE": "UTF-8"}
    assert options["stdin"] is subprocess.DEVNULL and options["close_fds"] is True
    assert "shell" not in options and "pass_fds" not in options


def test_a_test_that_opens_the_real_window_fails() -> None:
    with pytest.raises(pytest.fail.Exception, match="Blocked real AppleScript"):
        DialogChannel(lambda: 2000.0).open(add(), HostState.ABSENT)
    with pytest.raises(pytest.fail.Exception, match="Blocked a real read"):
        processes.read_host_permissions()


@pytest.mark.parametrize(
    "system, runs, there",
    [("darwin", True, True), ("darwin", False, False), ("linux", True, False)],
)
def test_where_the_window_exists(
    monkeypatch: pytest.MonkeyPatch, system: str, runs: bool, there: bool
) -> None:
    monkeypatch.setattr(confirm_dialog.sys, "platform", system)  # type: ignore[attr-defined]
    monkeypatch.setattr(confirm_dialog.os, "access", lambda path, mode: runs)  # type: ignore[attr-defined]
    assert DialogChannel(lambda: 0.0).available() is there


# ------------------------------------------------------- the permissions of the host


def host_of(read: Callable[[], Optional[bytes]]) -> Host:
    return MacChecks(lambda: pytest.fail("not the session"), lambda limit: read()).host()


@pytest.mark.parametrize("limit", [None, 0.4])
def test_the_limit_of_a_reading_reaches_the_child(limit: Optional[float]) -> None:
    given: list[Optional[float]] = []
    checks = MacChecks(lambda: pytest.fail("not the session"), lambda each: given.append(each))
    assert checks.host(limit) == Host(None, None) and given == [limit]


class FakeChild:
    """A child on a clock of its own: each step takes the seconds that the test gives."""

    def __init__(
        self, *, start: float = 0.0, read: float = 60.0, kill: float = 0.0, ends: bool = True
    ) -> None:
        self.now = 50.0
        self.start, self.read, self.signal, self.ends = start, read, kill, ends
        self.returncode: Optional[int] = None
        self.events: list[tuple[str, float]] = []
        self.stdout = self

    def popen(self, *_: Any, **__: Any) -> "FakeChild":
        self.events.append(("start", self.now))
        self.now += self.start
        return self

    def communicate(self, timeout: float) -> tuple[bytes, None]:
        self.events.append(("read", timeout))
        if self.read > timeout and self.read >= 60:
            self.now += timeout
            raise subprocess.TimeoutExpired("child", timeout)
        self.now += self.read  # it may return late too, when this process was not running
        self.returncode = 0
        return NO_PERMISSION, None

    def kill(self) -> None:
        self.events.append(("kill", self.now))
        self.now += self.signal

    def wait(self, timeout: float) -> int:
        self.events.append(("wait", timeout))
        if not self.ends:
            self.now += timeout
            raise subprocess.TimeoutExpired("child", timeout)
        return -9

    def close(self) -> None:
        self.events.append(("close", self.now))

    def answer(self, monkeypatch: pytest.MonkeyPatch, limit: Optional[float]) -> Optional[bytes]:
        monkeypatch.setattr(processes.time, "monotonic", lambda: self.now)  # type: ignore[attr-defined]
        monkeypatch.setattr(processes.subprocess, "Popen", self.popen)  # type: ignore[attr-defined]
        return processes.read_host_permissions(limit)

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.events]


@pytest.mark.parametrize("ends", [True, False])
@pytest.mark.parametrize("limit, whole", [(None, 2.0), (60.0, 2.0), (0.5, 0.5), (0.15, 0.15)])
def test_a_child_is_ended_within_its_limit(
    monkeypatch: pytest.MonkeyPatch, ends: bool, limit: Optional[float], whole: float
) -> None:
    child = FakeChild(ends=ends)
    assert child.answer(monkeypatch, limit) is None
    assert child.names == ["start", "read", "kill", "wait", "close"]
    assert dict(child.events)["read"] == pytest.approx(whole - 0.1)
    assert dict(child.events)["wait"] == pytest.approx(0.1)
    assert child.now <= 50.0 + whole + 1e-9


@pytest.mark.parametrize("limit", [0.1, 0.05, 0.0, -1.0])
def test_no_child_starts_without_the_time_to_end_it(
    monkeypatch: pytest.MonkeyPatch, limit: float
) -> None:
    child = FakeChild(read=0.0)
    assert child.answer(monkeypatch, limit) is None
    assert child.events == [] and child.now == 50.0


@pytest.mark.parametrize("start, rest", [(0.45, 0.05), (0.5, 0.0), (0.7, 0.0)])
def test_a_slow_start_leaves_only_the_rest_for_the_end(
    monkeypatch: pytest.MonkeyPatch, start: float, rest: float
) -> None:
    child = FakeChild(start=start, read=0.0, ends=False)
    assert child.answer(monkeypatch, 0.5) is None
    assert child.names == ["start", "kill", "wait", "close"]  # nothing is read any more
    assert dict(child.events)["wait"] == pytest.approx(rest)
    assert child.now == pytest.approx(50.0 + start + rest)


@pytest.mark.parametrize("kill, rest", [(0.06, 0.04), (0.3, 0.0)])
def test_the_wait_after_the_signal_gets_only_the_rest(
    monkeypatch: pytest.MonkeyPatch, kill: float, rest: float
) -> None:
    child = FakeChild(kill=kill, ends=False)
    assert child.answer(monkeypatch, 0.5) is None
    assert dict(child.events)["wait"] == pytest.approx(rest)


@pytest.mark.parametrize("limit, whole", [(0.5, 0.5), (None, 2.0)])
@pytest.mark.parametrize("over, expected", [(-0.01, NO_PERMISSION), (0.01, None)])
def test_an_answer_after_the_limit_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
    limit: Optional[float],
    whole: float,
    over: float,
    expected: Optional[bytes],
) -> None:
    child = FakeChild(read=whole + over)
    assert child.answer(monkeypatch, limit) == expected
    assert child.names == ["start", "read"]


@pytest.mark.parametrize("controls", [False, True])
@pytest.mark.parametrize("posts", [False, True])
def test_the_four_answers(controls: bool, posts: bool) -> None:
    line = _host_permissions.line(int(controls), int(posts))
    assert host_of(line.encode) == Host(controls, posts)
    assert json.loads(line) == {"controls_interface": controls, "posts_events": posts}


@pytest.mark.parametrize(
    "said",
    [
        None,
        b"",
        NO_PERMISSION[:-1],
        NO_PERMISSION + b"\n",
        b" " + NO_PERMISSION,
        NO_PERMISSION * 2,
        b'{"posts_events": false, "controls_interface": false}\n',
        b'{"controls_interface": 0, "posts_events": false}\n',
        b'{"controls_interface": null, "posts_events": false}\n',
        b"\xff\xfe",
    ],
)
def test_any_other_answer_is_unknown(said: Optional[bytes]) -> None:
    assert host_of(lambda: said) == Host(None, None)


@pytest.mark.parametrize(
    "code, expected",
    [
        ("import sys; sys.stdout.write('said')", b"said"),
        ("import sys; sys.stdout.write('said'); sys.exit(1)", None),
        ("import os; print('said', flush=True); os.kill(os.getpid(), 9)", None),
        ("import time; print('said', flush=True); time.sleep(60)", None),
        ("import sys; sys.stderr.write('said')", b""),
        (
            "import os, sys; sys.stdout.write(' '.join([os.getcwd(), str(sys.flags.isolated), "
            "str(len(sys.argv)), str('SECRET' in os.environ), repr(sys.stdin.read())]))",
            b"/ 1 1 False ''",
        ),
    ],
    ids=["answer", "error", "signal", "too slow", "other channel", "surroundings"],
)
def test_the_child_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, expected: Optional[bytes]
) -> None:
    reader = tmp_path / "reader.py"
    reader.write_text(code)
    monkeypatch.setenv("SECRET", "x")
    monkeypatch.setattr(processes, "_HOST_READER", reader)
    if "sleep" in code:
        monkeypatch.setattr(processes, "HOST_TIMEOUT", 0.5)
    assert processes.read_host_permissions() == expected


@pytest.mark.parametrize("program", ["", None, "python3", "/nowhere/python3"])
def test_a_child_that_cannot_start(monkeypatch: pytest.MonkeyPatch, program: Any) -> None:
    monkeypatch.setattr(processes, "_HOST_READER", Path("/nowhere/reader.py"))
    monkeypatch.setattr(processes.sys, "executable", program)  # type: ignore[attr-defined]
    assert processes.read_host_permissions() is None


def test_each_reading_starts_a_new_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = tmp_path / "reader.py"
    monkeypatch.setattr(processes, "_HOST_READER", reader)
    checks = MacChecks(lambda: pytest.fail("not the session"), processes.read_host_permissions)
    for line, host in ((NO_PERMISSION, Host(False, False)), (PERMISSION, Host(True, True))):
        reader.write_text(f"import sys; sys.stdout.write({line.decode()!r})")
        assert checks.host() == host


def _function(call: Callable[..., Any]) -> Any:
    """A Python function that takes the attributes of a C one."""

    def function(*given: Any) -> Any:
        return call(*given)

    return function


def _library(**calls: Callable[..., Any]) -> Any:
    return type("Library", (), {name: staticmethod(_function(c)) for name, c in calls.items()})()


def test_the_file_of_the_child(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    opened: list[str] = []
    values = {"AXIsProcessTrusted": 1, "CGPreflightPostEventAccess": 0}

    def load(path: str) -> Any:
        opened.append(path)
        return _library(**{name: lambda v=value: v for name, value in values.items()})

    monkeypatch.setattr(_host_permissions.ctypes, "CDLL", load)  # type: ignore[attr-defined]
    assert _host_permissions.main([]) == 0
    assert capsys.readouterr().out == '{"controls_interface": true, "posts_events": false}\n'
    assert opened == [
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
    ]
    assert _host_permissions.main(["--ask"]) == 64
    values["AXIsProcessTrusted"] = 2
    with pytest.raises(KeyError):
        _host_permissions.main([])
    assert capsys.readouterr().out == ""


# ----------------------------------------------------------- the session, the displays


class FakeMacOS:
    """The functions of macOS that ``Mac`` uses. Objects are numbers."""

    def __init__(self) -> None:
        self.session: Optional[dict[str, Any]] = {
            "kCGSSessionOnConsoleKey": True,
            "kCGSSessionUserIDKey": ME,
        }
        self.bits = 0x0010
        self.error = 0
        self.heights = [1080.0, 768.0]
        self.display_error = 0
        self.objects: dict[int, Any] = {}
        self.held = 0
        self.no_strings = False

    def _new(self, value: Any) -> int:
        number = len(self.objects) + 1
        self.objects[number] = value
        return number

    def _own(self, value: Any) -> int:
        self.held += 1
        return self._new(value)

    def _release(self, number: int) -> None:
        self.held -= 1

    def _find(self, dictionary: int, key: int, out: Any) -> int:
        values = self.objects[dictionary]
        name = self.objects[key]
        if name not in values:
            return 0
        found = values[name]
        out._obj.value = None if found is None else self._new(found)
        return 1

    def _type(self, pointer: Any) -> int:
        return {bool: 1, int: 2}.get(type(self.objects[pointer.value]), 3)

    def _number(self, pointer: Any, kind: int, out: Any) -> int:
        assert kind == 4
        value = self.objects[pointer.value]
        out._obj.value = value
        return int(out._obj.value == value)

    def _security(self, which: int, number: Any, bits: Any) -> int:
        assert which == 0xFFFFFFFF
        bits._obj.value = self.bits
        return self.error

    def _displays(self, most: int, ids: Any, count: Any) -> int:
        for place, _ in enumerate(self.heights[:most]):
            ids[place] = place
        count._obj.value = len(self.heights)
        return self.display_error

    def load(self, path: str) -> Any:
        name = path.rsplit("/", 1)[1]
        assert path == f"/System/Library/Frameworks/{name}.framework/{name}"
        return {
            "CoreFoundation": _library(
                CFRelease=self._release,
                CFGetTypeID=self._type,
                CFBooleanGetTypeID=lambda: 1,
                CFBooleanGetValue=lambda pointer: int(self.objects[pointer.value]),
                CFNumberGetTypeID=lambda: 2,
                CFNumberGetValue=self._number,
                CFStringCreateWithCString=lambda _, text, code: (
                    None if self.no_strings else self._own(text.decode())
                ),
                CFDictionaryGetValueIfPresent=self._find,
            ),
            "CoreGraphics": _library(
                CGSessionCopyCurrentDictionary=lambda: (
                    None if self.session is None else self._own(self.session)
                ),
                CGGetActiveDisplayList=self._displays,
                CGDisplayBounds=lambda each: confirm_dialog._Rect(0, 0, 100, self.heights[each]),
            ),
            "Security": _library(SessionGetInfo=self._security),
        }[name]


@pytest.fixture
def macos() -> Iterator[FakeMacOS]:
    fake = FakeMacOS()
    yield fake
    assert fake.held == 0  # all that was created is released


def test_a_usable_session(macos: FakeMacOS) -> None:
    assert Mac(macos.load).session() == USABLE


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"CGSSessionScreenIsLocked": True}, replace(USABLE, locked=True)),
        ({"CGSSessionScreenIsLocked": False}, replace(USABLE, locked=False)),
        ({"CGSSessionScreenIsLocked": None}, replace(USABLE, locked="unreadable")),  # type: ignore[arg-type]
        ({"CGSSessionScreenIsLocked": "no"}, replace(USABLE, locked="unreadable")),  # type: ignore[arg-type]
        ({"CGSSessionScreenIsLocked": 0}, replace(USABLE, locked=0)),  # type: ignore[arg-type]
        ({"kCGSSessionOnConsoleKey": 1}, replace(USABLE, on_console=1)),  # type: ignore[arg-type]
        ({"kCGSSessionUserIDKey": 2**70}, replace(USABLE, user_id="unreadable")),  # type: ignore[arg-type]
    ],
)
def test_what_the_session_says(
    macos: FakeMacOS, changes: dict[str, Any], expected: Session
) -> None:
    assert macos.session is not None
    macos.session.update(changes)
    read = Mac(macos.load).session()
    assert read == expected
    assert type(read.locked) is type(expected.locked)  # 0 is not False
    assert type(read.on_console) is type(expected.on_console)


def test_a_session_that_cannot_be_read(macos: FakeMacOS) -> None:
    macos.session, macos.error = None, -60500
    assert Mac(macos.load).session() == Session(None, None, None, None, None)
    macos.session, macos.error, macos.no_strings = {}, 0, True
    read = Mac(macos.load).session()
    assert read.locked == "unreadable" and read.on_console == "unreadable"  # type: ignore[comparison-overlap]


@pytest.mark.parametrize(
    "bits, graphic, remote",
    [(0x1010, True, True), (0x1000, False, True), (0x0000, False, False), (0x0010, True, False)],
)
def test_the_kind_of_session(macos: FakeMacOS, bits: int, graphic: bool, remote: bool) -> None:
    macos.bits = bits
    read = Mac(macos.load).session()
    assert (read.graphic_access, read.remote) == (graphic, remote)


def test_the_smallest_display(macos: FakeMacOS) -> None:
    mac = Mac(macos.load)
    assert mac.display_height() == 768.0
    for heights, error in (([], 0), ([1080.0] * 17, 0), ([1080.0], 1000)):
        macos.heights, macos.display_error = heights, error
        assert mac.display_height() == 0.0


def test_the_c_types_are_written_out(macos: FakeMacOS) -> None:
    """Without them ctypes would cut a pointer to 32 bits, or read bytes that are not there."""
    mac = Mac(macos.load)
    assert mac._session.restype is ctypes.c_void_p and mac._session.argtypes == []
    assert mac._make.restype is ctypes.c_void_p
    assert mac._bool.restype is ctypes.c_ubyte and mac._find.restype is ctypes.c_ubyte
    assert mac._bounds.restype is confirm_dialog._Rect
    assert ctypes.sizeof(confirm_dialog._Rect) == 32


# ------------------------------------------------- the cases of the verification kit


class FakeClock:
    """Moves by itself while the engine waits for the window."""

    def __init__(self) -> None:
        self.time = 1_000_000.0

    def now(self) -> float:
        return self.time

    def wait(self, news: threading.Condition, seconds: float) -> None:
        news.wait(0.001)
        if threading.current_thread().name == "confirmation":
            self.time += seconds


class FakeProcess:
    """The process of the window, which ends at a moment of the fake clock."""

    def __init__(self, world: "World", text: str) -> None:
        self.world, self.text = world, text
        self.opened = world.clock.now()
        self.returncode: Optional[int] = None
        self.stopped = False

    def poll(self) -> Optional[int]:
        code, _, _, after = self.world.answer
        if self.returncode is None and self.world.clock.now() >= self.opened + after:
            self.returncode = code
            self.world.clock.time += self.world.slept
        return self.returncode

    def communicate(self) -> tuple[str, str]:
        return ("", "") if self.stopped else self.world.answer[1:3]

    def terminate(self) -> None:
        self.returncode, self.stopped = -15, True

    def kill(self) -> None:
        pytest.fail("the first signal was enough")

    def wait(self, timeout: float) -> int:
        assert self.returncode is not None
        return self.returncode


class World:
    """The shipped channel, checks and log, above a fake macOS, with a counting writer."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = FakeClock()
        self.macos = FakeMacOS()
        self.answer: tuple[int, str, str, float] = (0, "approved\n", "", 5.0)
        self.slept = 0.0
        self.said: Optional[bytes] = NO_PERMISSION
        self.later: Callable[[], None] = lambda: None
        self.windows: list[FakeProcess] = []
        self.calls: list[tuple[Any, ...]] = []
        self.readings = 0
        self.folder = folder
        monkeypatch.setattr(processes, "start_window", self._start)
        monkeypatch.setattr(DialogChannel, "available", lambda _: True)

    def _start(self, text: str) -> Any:
        self.windows.append(FakeProcess(self, text))
        return self.windows[-1]

    def _change(self) -> None:
        if self.windows and self.clock.now() >= self.windows[0].opened + 2:
            self.later()

    def _mac(self) -> Mac:
        self._change()
        return Mac(self.macos.load)

    def _host(self, limit: Optional[float] = None) -> Optional[bytes]:
        self._change()
        self.readings += 1
        return self.said

    # The library and the writer of the tests.
    def playlist(self, playlist_id: str) -> Playlist:
        return add().playlist

    def same_name(self, name: str) -> int:
        return 0

    def create(self, operation: CreatePlaylist, start: Any) -> Outcome:
        self.calls.append(("create", operation.name))
        return Outcome.CREATED

    def add(self, operation: AddTracks, track: Track, start: Any) -> Outcome:
        self.calls.append(("add", operation.playlist.id, track.id))
        return Outcome.ADDED

    def settled(self) -> bool:
        return True

    def parts(self) -> Parts:
        return Parts(
            channel=DialogChannel(lambda: Mac(self.macos.load).display_height()),
            checks=MacChecks(self._mac, self._host),
            clock=self.clock,
            library=self,
            writer=self,
            audit=confirm_dialog.AuditRows(),
            folder=self.folder,
        )

    def run(self, operation: Operation, engine: Optional[Engine] = None) -> Status:
        engine = engine or self.parts().engine()
        operation_id = engine.prepare(operation).operation_id
        status = engine.request_approval(operation_id)
        while not status.final:
            status = engine.status(operation_id)
        return status


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    made = World(Path(os.path.realpath(tmp_path)) / "confirm", monkeypatch)
    yield made
    for thread in threading.enumerate():
        if thread.name == "confirmation":
            thread.join(30)
            assert not thread.is_alive()


def log_rows() -> list[dict[str, Any]]:
    """What the file holds, not what the tools show."""
    path = audit_log.get_audit_log_path()
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


TWO = add(track(1), track(2))


@pytest.mark.parametrize("warned", [False, True], ids=["SIM-approve", "SIM-approve-warning"])
def test_an_approval_writes_what_the_window_showed(world: World, warned: bool) -> None:
    world.said = PERMISSION if warned else NO_PERMISSION
    status = world.run(TWO)
    assert status.state is State.EXECUTED
    assert world.calls == [("add", "P1", "T1"), ("add", "P1", "T2")]
    state = HostState.PRESENT if warned else HostState.ABSENT
    assert [window.text for window in world.windows] == [window_text(TWO, state)]
    # The state in the file is the one that decided the text.
    approved, finished = log_rows()
    assert approved["action"] == "write_approved"
    assert approved["details"]["host_state"] == state.value
    assert finished["details"]["approval_state"] == "executed"
    assert finished["details"]["approval_outcomes"] == ["added", "added"]
    shown = json.dumps(audit_log.get_recent_entries())
    assert "host_state" not in shown and state.value not in shown


def test_the_log_has_one_outcome_for_each_approved_track(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With names off. The log keeps only IDs of a form that Apple Music uses."""
    monkeypatch.delenv(audit_log.NAMES_ENV, raising=False)
    first, second, there = (track(n, id=f"i.FakeTrack{n}") for n in (1, 2, 3))
    given = {first.id: Outcome.ADDED, second.id: Outcome.FAILED}
    monkeypatch.setattr(world, "add", lambda operation, item, start: given[item.id])

    status = world.run(add(first, second, skipped=(there,)))

    assert status.state is State.PARTIAL
    assert status.results == (*given.items(), (there.id, Outcome.PRESENT))
    details = log_rows()[-1]["details"]
    assert details["track_ids"] == ["i.FakeTrack1", "i.FakeTrack2"]
    assert details["approval_outcomes"] == ["added", "failed"]


def _sleep(world: World) -> None:
    world.slept = 3600.0


def _session(**changes: Any) -> Callable[[World], None]:
    def change(world: World) -> None:
        assert world.macos.session is not None
        for key, value in changes.items():
            name = {"lock": "CGSSessionScreenIsLocked", "user": "kCGSSessionUserIDKey"}[key]
            if value is ...:
                del world.macos.session[name]
            else:
                world.macos.session[name] = value

    return change


def _bits(bits: int) -> Callable[[World], None]:
    return lambda world: setattr(world.macos, "bits", bits)


def _says(line: Optional[bytes]) -> Callable[[World], None]:
    return lambda world: setattr(world, "said", line)


def _answers(*answer: Any) -> Callable[[World], None]:
    return lambda world: setattr(world, "answer", answer)


def _then(change: Callable[[World], None], first: bytes = NO_PERMISSION) -> Callable[[World], None]:
    def prepare(world: World) -> None:
        world.said = first
        world.later = lambda: change(world)

    return prepare


_ZERO = b'{"controls_interface": 0, "posts_events": false}\n'


@pytest.mark.parametrize(
    "prepare, state, reason, opened",
    [
        (_answers(1, "", "User canceled. (-128)", 5.0), State.REJECTED, None, 1),
        (_answers(0, "refused\n", "", 120.0), State.EXPIRED, None, 1),
        (_sleep, State.EXPIRED, None, 1),
        (_answers(0, "approved\n", "", 1.0), State.REFUSED, "too_fast", 1),
        (_answers(0, "approved", "", 5.0), State.REFUSED, "window_error", 1),
        (_answers(1, "approved\n", "", 5.0), State.REFUSED, "window_error", 1),
        (_then(_says(PERMISSION)), State.REFUSED, "host", 1),
        (_then(_says(NO_PERMISSION), PERMISSION), State.REFUSED, "host", 1),
        (_then(_says(None)), State.REFUSED, "host", 1),
        (_then(_session(lock=True)), State.REFUSED, "session", 1),
        (_says(None), State.REFUSED, "host", 0),
        (_says(_ZERO), State.REFUSED, "host", 0),
        (_bits(0x1000), State.REFUSED, "session", 0),
        (_bits(0x0000), State.REFUSED, "session", 0),
        (_session(lock=True), State.REFUSED, "session", 0),
        (_session(user=ME + 1), State.REFUSED, "session", 0),
        (_session(user=...), State.REFUSED, "session", 0),
    ],
    ids=[
        "SIM-cancel",
        "SIM-timeout",
        "SIM-late-approve",
        "SIM-early-approve",
        "SIM-wrong-output",
        "SIM-error-with-approved",
        "SIM-host-changes",
        "SIM-host-removed",
        "SIM-host-unknown-while-open",
        "SIM-lock-while-open",
        "SIM-host-unknown",
        "SIM-host-inexact",
        "SIM-ssh",
        "SIM-no-graphics",
        "SIM-locked",
        "SIM-other-user",
        "SIM-missing-data",
    ],
)
def test_anything_else_writes_nothing(
    world: World,
    prepare: Callable[[World], None],
    state: State,
    reason: Optional[str],
    opened: int,
) -> None:
    prepare(world)
    status = world.run(TWO)
    assert (status.state, status.reason) == (state, reason)
    assert world.calls == [] and log_rows() == []
    assert len(world.windows) == opened
    assert all(window.returncode is not None for window in world.windows)  # none is left open


def test_an_approval_is_used_once(world: World) -> None:
    engine = world.parts().engine()
    operation_id = engine.prepare(add()).operation_id
    status = engine.request_approval(operation_id)
    while not status.final:
        status = engine.status(operation_id)
    for _ in range(3):
        with pytest.raises(UnknownOperation):
            engine.request_approval(operation_id)
        assert engine.cancel(operation_id) == engine.status(operation_id) == status
    assert status.state is State.EXECUTED
    assert len(world.calls) == 1 and len(world.windows) == 1


def test_the_host_is_read_again_and_again(world: World) -> None:
    world.run(add())
    assert world.readings >= 10  # before the window, at each tick of 5 seconds, at the answer


def test_a_window_that_does_not_fit_is_not_prepared(world: World) -> None:
    world.macos.heights = [300.0]
    with pytest.raises(NotPrepared):
        world.parts().engine().prepare(add())


# --------------------------------------------------------------------- the log


def test_a_log_that_cannot_be_written_stops_the_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(action: str, details: dict[str, Any]) -> None:
        raise audit_log.AuditUnavailable("the audit log is full")

    monkeypatch.setattr(audit_log, "record", full)
    status = world.run(add())
    assert (status.state, status.reason) == (State.REFUSED, "storage") and world.calls == []


def test_the_log_that_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    audit_log.require_writable()
    assert log_rows() == []  # a check leaves no row
    audit_log.record("write_approved", {"host_state": "absent"})
    assert len(log_rows()) == 1
    with monkeypatch.context() as patch:
        patch.setattr(audit_log, "_rotate_if_needed", lambda *_: False)
        with pytest.raises(audit_log.AuditUnavailable, match="full"):
            audit_log.record("write_approved", {})

    def broken(*_: Any) -> Any:
        raise OSError("disk")

    monkeypatch.setattr(audit_log, "_folder", broken)
    for call in (audit_log.require_writable, lambda: audit_log.record("write_approved", {})):
        with pytest.raises(audit_log.AuditUnavailable, match="can't be written"):
            call()


def test_the_rows_of_a_refusal_after_the_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(audit_log.NAMES_ENV, raising=False)
    rows = confirm_dialog.AuditRows()
    status = Status("x", State.REFUSED, "changed")
    rows.finished("x", CreatePlaylist("New list", "", 0), status)
    audit_log.record("write_finished", {"approval_state": "a secret", "approval_reason": "b"})
    first, second = (row["details"] for row in log_rows())
    assert first["approval_state"] == "refused" and first["approval_reason"] == "changed"
    assert "New list" not in json.dumps(first)
    assert set(second.values()) == {audit_log.HIDDEN}


# ------------------------------------------------------------------ what ships


def test_the_shipped_parts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    made: list[int] = []
    fake = FakeMacOS()
    monkeypatch.setattr(confirm_dialog, "Mac", lambda: made.append(1) or Mac(fake.load))  # type: ignore[func-returns-value]
    parts = confirm_dialog.production_parts()
    assert made == []  # nothing of macOS is loaded yet
    assert parts.folder.name == ".applemusic-mcp-confirm" and tmp_path not in parts.folder.parents
    assert parts.checks.session() == USABLE and parts.channel.fits(add()) is True
    assert made == [1]
    now = parts.clock.now()
    news = threading.Condition()
    with news:
        parts.clock.wait(news, 0.001)
    assert parts.clock.now() > now


def test_no_part_that_stands_in_reaches_apple_music() -> None:
    library, writer = confirm_dialog.NoLibrary(), confirm_dialog.NoWriter()
    for call in (
        lambda: library.playlist("P1"),
        lambda: library.same_name("Road"),
        lambda: writer.create(CreatePlaylist("New list", "", 0), nullcontext()),
        lambda: writer.add(add(), track(1), nullcontext()),
    ):
        with pytest.raises(confirm_dialog.NotConnected):
            call()
    assert writer.settled() is True


def test_an_approval_without_a_library_changes_nothing(world: World) -> None:
    parts = replace(
        world.parts(), library=confirm_dialog.NoLibrary(), writer=confirm_dialog.NoWriter()
    )
    status = world.run(add(), parts.engine())
    assert status.state is State.REFUSED and world.calls == []
