"""The real port to Music.app, run against a made-up program in place of ``osascript``.

The program is a small Python file that keeps a library in a JSON file. No test starts
``osascript`` or reaches Music.app. Where a test says "Music.app", it means this program.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from applemusic_mcp import confirm_dialog, confirmation, music_app, policy, processes, server
from applemusic_mcp.confirmation import (
    AddTracks,
    CreatePlaylist,
    Outcome,
    Playlist,
    Route,
    State,
    Track,
    UnknownOperation,
)
from applemusic_mcp.music_app import MusicApp
from applemusic_mcp.playlist_changes import (
    Declined,
    Kind,
    Listed,
    MusicLibrary,
    MusicWriter,
    NoAnswer,
    NotWritten,
    Preparer,
    Song,
)

from .served import is_constant
from .test_confirmation import (  # noqa: F401
    Clock,
    World,
    finish,
    join_worker,
    nothing_left_running,
    run,
)

pytestmark = pytest.mark.skipif(confirmation.fcntl is None, reason="write mode needs fcntl")

ROAD, SMART, EDITORIAL, NEW = ("A" * 15 + each for each in "0123")
OLD, ONE, TWO = ("B" * 15 + each for each in "012")
SCRIPTS = {
    music_app.PLAYLISTS_SCRIPT: "playlists",
    music_app.TRACK_IDS_SCRIPT: "track_ids",
    music_app.SONG_SCRIPT: "song",
    music_app.CREATE_SCRIPT: "create",
    music_app.ADD_SCRIPT: "add",
}
WRITES = ("create", "add")
# Long enough for a slow computer to start Python, short enough to wait for.
SHORT = 3.0

PROGRAM = """#!{python}
import json, os, signal, sys, time
from pathlib import Path

here = Path(__file__).parent
state = json.loads((here / "state.json").read_text("utf-8"))
name = state["scripts"][sys.argv[2]]
field, row, *data = sys.argv[3:]
with (here / "calls.txt").open("a", encoding="utf-8") as log:
    log.write(json.dumps([name, os.getpid(), data, sorted(os.environ), os.getcwd()]) + "\\n")
fault = state["faults"].get(name)


def hang():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(60)


def save():
    (here / "state.json").write_text(json.dumps(state), "utf-8")


if fault == "hang":
    hang()
if fault == "fail":
    sys.stderr.write("a private name")
    sys.exit(1)
if fault == "error":  # as ``osascript`` ends its message, with a number in a name before it
    sys.stderr.write("6:9: execution error: can't get a private name (12). (-1728)\\n")
    sys.exit(1)
rows = ["ok"]
if name == "playlists":
    for each in state["lists"]:
        count = str(len(state["held"][each[0]]))
        rows.append(field.join([each[0], each[1], each[2], count, each[3]]))
elif name == "track_ids":
    rows += state["held"][data[0]]
elif name == "song" and data[0] in state["songs"]:
    rows.append(field.join([data[0], *state["songs"][data[0]]]))
elif name == "create":
    state["lists"].append([state["new"], data[0], "normal", data[1]])
    state["held"][state["new"]] = []
    save()
    rows.append(state["new"])
elif name == "add":
    if fault == "refuse":
        rows = ["refused"]
    else:
        state["held"][data[0]].append(data[1])
        save()
if fault == "hang_after":
    hang()
if fault == "fail_after":
    sys.exit(1)
text = "".join(each + row for each in rows)
if fault == "cut":
    text = text[:-1]
if isinstance(fault, list):  # what it prints instead, with the marks of this call
    text = fault[0].replace("<F>", field).replace("<R>", row)
sys.stdout.buffer.write(b"\\xff" if fault == "bytes" else text.encode("utf-8") + b"\\n")
"""


class Program:
    """The made-up program: what it holds, how it goes wrong, and who called it."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.path = folder / "made_up_music"
        self.path.write_text(PROGRAM.replace("{python}", sys.executable), encoding="utf-8")
        self.path.chmod(0o700)
        self._save(
            {
                "scripts": SCRIPTS,
                "faults": {},
                "new": NEW,
                "lists": [
                    [ROAD, "Road", "normal", "For the road"],
                    [SMART, "Smart one", "smart", ""],
                    [EDITORIAL, "Editorial", "apple_music", ""],
                ],
                "held": {ROAD: [OLD], SMART: [], EDITORIAL: [ONE]},
                "songs": {
                    each: [f"Song {each[-1]}", "Artist", "Album"] for each in (OLD, ONE, TWO)
                },
            }
        )

    def _save(self, state: dict[str, Any]) -> None:
        (self.folder / "state.json").write_text(json.dumps(state), encoding="utf-8")

    @property
    def state(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads((self.folder / "state.json").read_text("utf-8"))
        return state

    def fault(self, **faults: Any) -> None:
        self._save({**self.state, "faults": faults})

    def rename(self, name: str) -> None:
        state = self.state
        state["lists"][0][1] = name
        self._save(state)

    @property
    def calls(self) -> list[list[Any]]:
        log = self.folder / "calls.txt"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text("utf-8").splitlines()]

    @property
    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    @property
    def writes(self) -> list[str]:
        return [name for name in self.names if name in WRITES]

    def assert_all_gone(self) -> None:
        """No program is left, not even one that ended and was not collected."""
        assert self.calls
        for call in self.calls:
            with pytest.raises(ProcessLookupError):
                os.kill(call[1], 0)


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Program:
    folder = tmp_path / "program"
    folder.mkdir()
    made = Program(folder)
    monkeypatch.setattr(processes, "OSASCRIPT", str(made.path))
    return made


@pytest.fixture
def write_mode() -> None:
    policy.enter_confirmed_writes()  # conftest takes it back


@pytest.fixture
def short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(music_app, "READ_LIMIT", SHORT)
    monkeypatch.setattr(music_app, "WRITE_LIMIT", SHORT)


@pytest.fixture
def no_program(monkeypatch: pytest.MonkeyPatch) -> None:
    def start(*_: Any) -> Any:
        pytest.fail("a program was started")

    monkeypatch.setattr(processes, "start_music", start)


def track(song_id: str) -> Track:
    return Track(song_id, f"Song {song_id[-1]}", "Artist", "Album")


def adding(*ids: str) -> AddTracks:
    tracks = tuple(map(track, ids))
    return AddTracks(Playlist(ROAD, "Road", (OLD,)), tracks, Route.MUSIC_APP)


# ------------------------------------------------------------------- the scripts


@pytest.mark.parametrize("script", SCRIPTS, ids=SCRIPTS.values())
def test_every_script_reaches_only_music(script: str) -> None:
    processes.check_script(script)
    code, apps = processes._split(script)
    assert apps == {"music"}
    for word in ("delete", "move", "remove", "set name", "set description", "play "):
        assert word not in code.lower()
    writes = [word for word in ("make new user playlist", "duplicate") if word in code]
    expected = {"create": ["make new user playlist"], "add": ["duplicate"]}
    assert writes == expected.get(SCRIPTS[script], [])


def test_the_script_that_adds_says_refused_only_before_it_writes() -> None:
    before, after = music_app.ADD_SCRIPT.split("duplicate theSong to theList")
    assert before.count('"refused"') == 7 and "refused" not in after
    for check in ("special kind", "is not user playlist", "genius", "smart"):
        assert check in before


def test_the_scripts_give_up_before_their_program_is_killed() -> None:
    for script, name in SCRIPTS.items():
        limit = music_app.WRITE_LIMIT if name in WRITES else music_app.READ_LIMIT
        assert script.count("with timeout of") == 1
        assert f"with timeout of {int(limit) - 2} seconds" in script


@pytest.mark.skipif(not shutil.which("osacompile"), reason="needs macOS")
@pytest.mark.parametrize("script", SCRIPTS, ids=SCRIPTS.values())
def test_every_script_compiles(tmp_path: Path, script: str) -> None:
    """``osacompile`` reads the source and runs none of it."""
    done = subprocess.run(
        ["osacompile", "-o", str(tmp_path / "made.scpt"), "-"],
        input=script,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr


def test_only_the_port_starts_these_scripts() -> None:
    package = Path(music_app.__file__).parent
    users = [
        path.name
        for path in package.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "start_music"
    ]
    assert users == ["music_app.py"]


# --------------------------------------------------------------------- the reads


def test_the_reads(program: Program) -> None:
    music = MusicApp()
    assert music.playlists() == [
        Listed(ROAD, "Road", Kind.NORMAL, True, 1, "For the road"),
        Listed(SMART, "Smart one", Kind.SMART, False, 0, ""),
        Listed(EDITORIAL, "Editorial", Kind.APPLE_MUSIC, False, 1, ""),
    ]
    assert music.track_ids(ROAD) == [OLD] and music.track_ids(SMART) == []
    assert music.song(ONE) == Song(ONE, "Song 1", "Artist", "Album", True, None)
    assert music.song("C" * 16) is None
    program.assert_all_gone()
    for _, _, _, environment, folder in program.calls:
        # Python adds one of its own on some systems.
        assert set(environment) <= {"PATH", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
        assert folder == "/"


@pytest.mark.parametrize(
    "name",
    ["Città è 東京 🎵", "a\nb\r\nc", 'x" & (do shell script "id") & "', "-e", "ok", "refused"],
)
def test_a_name_is_data_in_both_directions(program: Program, write_mode: None, name: str) -> None:
    program.rename(name)
    music = MusicApp()
    assert music.playlists()[0].name == name
    assert music.create(name, name, nullcontext()) == NEW
    assert program.calls[-1][2] == [name, name]  # an argument, and the script is the constant


@pytest.mark.parametrize("wanted", ["", "123", "b" * 16, "B" * 17, f"{ONE}\n", "1234567890"])
def test_an_id_in_another_form_starts_nothing(
    no_program: None, write_mode: None, wanted: str
) -> None:
    music = MusicApp()
    assert music.song(wanted) is None
    with pytest.raises(NoAnswer):
        music.track_ids(wanted)
    for ids in ((wanted, ONE), (ROAD, wanted)):
        with pytest.raises(NotWritten):
            music.add(*ids, nullcontext())


READS: dict[str, Callable[[MusicApp], Any]] = {
    "playlists": lambda music: music.playlists(),
    "track_ids": lambda music: music.track_ids(ROAD),
    "song": lambda music: music.song(ONE),
}
ALL: dict[str, Callable[[MusicApp], Any]] = {
    **READS,
    "create": lambda music: music.create("New list", "", nullcontext()),
    "add": lambda music: music.add(ROAD, ONE, nullcontext()),
}
ALL_STARTED: dict[str, Callable[[MusicApp, Any], Any]] = {
    "create": lambda music, start: music.create("New list", "", start),
    "add": lambda music, start: music.add(ROAD, ONE, start),
}


@pytest.mark.parametrize(
    "fault", ["fail", "cut", "bytes", [""], ["ok"], ["no<R>"], ["ok<R>x"], ["refused<R>x<R>"]]
)
@pytest.mark.parametrize("name", ALL)
def test_an_answer_that_is_not_understood_is_an_error(
    program: Program, write_mode: None, name: str, fault: Any
) -> None:
    program.fault(**{name: fault})
    with pytest.raises(NoAnswer) as no:  # never ``NotWritten``: its effect is open
        ALL[name](MusicApp())
    assert "private" not in str(no.value)
    assert program.names == [name]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("playlists", "ok<R>x<R>"),
        ("playlists", f"ok<R>{ROAD}<F>Road<F>normal<F>many<F><R>"),
        ("playlists", f"ok<R>{ROAD}<F>Road<F>new kind<F>1<F><R>"),
        ("playlists", "ok<R>x<F>Road<F>normal<F>1<F><R>"),
        ("playlists", "refused<R>"),
        ("track_ids", "ok<R>x<R>"),
        ("track_ids", f"ok<R>{ONE}<F>{TWO}<R>"),
        ("song", f"ok<R>{ONE}<F>Song<R>"),
        ("song", f"ok<R>{ONE}<F>a<F>b<F>c<R>{ONE}<F>a<F>b<F>c<R>"),
        ("create", "ok<R>"),
        ("create", "ok<R>x<R>"),
        ("create", "refused<R>"),
        ("add", "ok<R>x<R>"),
    ],
)
def test_a_row_in_another_form_is_an_error(
    program: Program, write_mode: None, name: str, text: str
) -> None:
    program.fault(**{name: [text]})
    with pytest.raises(NoAnswer):
        ALL[name](MusicApp())


# -------------------------------------------------------------------- the writes


def test_a_server_that_only_reads_never_starts_a_write(no_program: None) -> None:
    music = MusicApp()
    for name in WRITES:
        with pytest.raises(NotWritten):
            ALL[name](music)
    policy.enter_confirmed_writes()
    with policy.read_only_call():  # the call that prepares a change
        for name in WRITES:
            with pytest.raises(NotWritten):
                ALL[name](music)


@pytest.mark.parametrize("name", WRITES)
def test_a_write_that_did_not_start_is_known_to_have_done_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write_mode: None, name: str
) -> None:
    monkeypatch.setattr(processes, "OSASCRIPT", str(tmp_path / "missing"))
    with pytest.raises(NotWritten):
        ALL[name](MusicApp())


def test_a_text_that_is_no_argument_starts_nothing(program: Program, write_mode: None) -> None:
    for text in ("a\0b", "\ud800"):
        with pytest.raises(NotWritten):
            MusicApp().create(text, "", nullcontext())
    assert program.calls == []


def test_a_refusal_of_the_script_is_not_a_write(program: Program, write_mode: None) -> None:
    program.fault(add="refuse")
    with pytest.raises(NotWritten):
        MusicApp().add(ROAD, ONE, nullcontext())
    assert program.state["held"][ROAD] == [OLD]


# --------------------------------------------------------- a program without answer


@pytest.mark.parametrize("name", ALL)
def test_a_program_that_hangs_is_gone_when_the_call_returns(
    program: Program, write_mode: None, short: None, name: str
) -> None:
    """It ignores the polite signal as well. The error leaves the effect open."""
    program.fault(**{name: "hang"})
    music = MusicApp()
    began = time.monotonic()
    with pytest.raises(NoAnswer):
        ALL[name](music)
    took = time.monotonic() - began
    assert SHORT <= took < SHORT + music_app.REAP_LIMIT
    assert program.names == [name]  # one time
    assert music.settled() is True and music._running == set()
    program.assert_all_gone()


@pytest.mark.parametrize("fault", ["hang", "hang_after", "fail_after"])
def test_a_playlist_without_an_answer_is_unknown(
    program: Program, write_mode: None, short: None, fault: str
) -> None:
    program.fault(create=fault)
    made = MusicWriter(MusicApp()).create(CreatePlaylist("New list", "", 0), nullcontext())
    assert made is Outcome.UNKNOWN and program.writes == ["create"]
    program.assert_all_gone()


@pytest.mark.parametrize(
    ("fault", "outcome"),
    [
        ("hang", Outcome.UNKNOWN),  # not seen now, and it may still come
        ("hang_after", Outcome.ADDED),  # no answer, but the read after it shows the track
        ("fail_after", Outcome.ADDED),
        ("fail", Outcome.UNKNOWN),
        ("refuse", Outcome.FAILED),
    ],
)
def test_a_track_without_an_answer_is_what_the_read_shows(
    program: Program, write_mode: None, short: None, fault: str, outcome: Outcome
) -> None:
    program.fault(add=fault)
    operation = adding(ONE)
    assert MusicWriter(MusicApp()).add(operation, operation.tracks[0], nullcontext()) is outcome
    assert program.writes == ["add"]  # never again, and in no other way
    program.assert_all_gone()


def test_the_same_program_without_a_fault_works(program: Program, write_mode: None) -> None:
    writer = MusicWriter(MusicApp())
    assert writer.create(CreatePlaylist("Città", "", 0), nullcontext()) is Outcome.CREATED
    operation = adding(ONE, TWO)
    for each in operation.tracks:
        assert writer.add(operation, each, nullcontext()) is Outcome.ADDED
    assert program.writes == ["create", "add", "add"]
    assert program.state["held"][ROAD] == [OLD, ONE, TWO]
    program.assert_all_gone()


def test_the_limits_of_one_track_fit_in_the_limit_of_the_execution(
    program: Program, write_mode: None
) -> None:
    """Counted on the calls that the writer really makes, for a track and for a playlist."""
    writer = MusicWriter(MusicApp())
    operation = adding(ONE)
    for write in (
        lambda: writer.add(operation, operation.tracks[0], nullcontext()),
        lambda: writer.create(CreatePlaylist("New list", "", 0), nullcontext()),
    ):
        before = len(program.calls)
        write()
        names = program.names[before:]
        assert sum(name in WRITES for name in names) == 1
        longest = sum(
            (music_app.WRITE_LIMIT if name in WRITES else music_app.READ_LIMIT)
            + music_app.REAP_LIMIT
            for name in names
        )
        assert longest < confirmation.EXECUTION
    assert music_app.WRITE_LIMIT < confirmation.EXECUTION


# --------------------------------------------------- from the request to the result


@pytest.fixture
def world(tmp_path: Path) -> World:
    made = World(Path(os.path.realpath(tmp_path)) / "confirm")
    made.connect(MusicApp())
    return made


ADD = {"action": "add", "playlist": ROAD, "track": f"{ONE},{TWO}"}
CREATE = {"action": "create", "name": "New list", "description": "Made up"}


@pytest.mark.parametrize("request_", [ADD, CREATE], ids=["add", "create"])
def test_an_approved_change_is_made_once(
    program: Program, write_mode: None, world: World, request_: dict[str, Any]
) -> None:
    engine = world.engine()
    with policy.read_only_call():
        ready = Preparer(world.music, engine).prepare(request_)
    assert program.writes == [] and ready.operation_id
    world.hooks["open"] = lambda: world.events.append(f"writes: {len(program.writes)}")
    status = finish(engine, ready.operation_id)
    assert status.state is State.EXECUTED
    assert "writes: 0" in world.events  # none before the window
    assert program.writes == (["add", "add"] if request_ is ADD else ["create"])
    with pytest.raises(UnknownOperation):  # the same approval makes nothing twice
        engine.request_approval(ready.operation_id)
    assert len(program.writes) == (2 if request_ is ADD else 1)
    program.assert_all_gone()


@pytest.mark.parametrize("request_", [{"action": "create", "name": "New list"}, CREATE])
def test_a_new_playlist_is_read_back_with_its_description(
    program: Program, write_mode: None, world: World, request_: dict[str, Any]
) -> None:
    """The list has an empty text where there is none, and that is what was asked."""
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(request_)
    assert ready.operation_id
    status = finish(engine, ready.operation_id)
    assert status.state is State.EXECUTED
    assert [outcome for _, outcome in status.results] == [Outcome.CREATED]
    assert program.state["lists"][-1] == [
        NEW,
        "New list",
        "normal",
        request_.get("description", ""),
    ]


@pytest.mark.parametrize("place", [0, -1])
def test_a_playlist_with_an_empty_name_ends_the_read(
    program: Program, write_mode: None, world: World, place: int
) -> None:
    state = program.state
    state["lists"][place][1] = ""
    program._save(state)
    with pytest.raises(NoAnswer):
        world.music.playlists()
    for request_ in (ADD, CREATE):
        with pytest.raises(NoAnswer):
            Preparer(world.music, world.engine()).prepare(request_)
    assert program.writes == [] and world.events == []


def test_a_playlist_of_an_undecided_kind_gets_no_tracks(
    program: Program, write_mode: None, world: World
) -> None:
    state = program.state
    state["lists"][0][2] = "unknown"
    program._save(state)
    assert world.music.playlists()[0] == Listed(
        ROAD, "Road", Kind.UNKNOWN, False, 1, "For the road"
    )
    with pytest.raises(Declined) as no:
        Preparer(world.music, world.engine()).prepare(ADD)
    assert no.value.code == "playlist_not_editable"
    assert program.writes == [] and world.events == []


@pytest.mark.parametrize("request_", [ADD, CREATE], ids=["add", "create"])
def test_a_refused_change_writes_nothing(
    program: Program, write_mode: None, world: World, request_: dict[str, Any]
) -> None:
    world.answer = confirmation.Answer(1, "", dismissed=True)
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(request_)
    assert ready.operation_id
    assert finish(engine, ready.operation_id).state is not State.EXECUTED
    assert program.writes == []


def test_a_playlist_that_changed_while_the_window_was_open_is_not_written(
    program: Program, write_mode: None, world: World
) -> None:
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(ADD)
    assert ready.operation_id
    world.hooks["open"] = lambda: program.rename("Another name")
    status = finish(engine, ready.operation_id)
    assert (status.state, status.reason) == (State.REFUSED, "changed") and program.writes == []


@pytest.mark.parametrize("request_", [{**ADD, "track": ONE}, CREATE], ids=["add", "create"])
def test_an_approved_write_without_an_answer_is_unknown_and_not_repeated(
    program: Program, write_mode: None, short: None, world: World, request_: dict[str, Any]
) -> None:
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(request_)
    assert ready.operation_id
    program.fault(**{request_["action"]: "hang"})
    status = finish(engine, ready.operation_id)
    assert [outcome for _, outcome in status.results] == [Outcome.UNKNOWN]
    assert status.state is not State.EXECUTED
    assert program.writes == [request_["action"]]
    program.assert_all_gone()


@pytest.mark.parametrize("request_", [ADD, CREATE], ids=["add", "create"])
def test_a_request_that_can_not_read_music_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    program: Program,
    write_mode: None,
    world: World,
    request_: dict[str, Any],
) -> None:
    """For example because the person refused the permission for Music."""
    monkeypatch.setattr(server, "_preparer", Preparer(world.music, world.engine()))
    program.fault(playlists="fail")
    assert is_constant(server._registered_tools["playlist"][0](**request_), "unavailable")
    assert program.names == ["playlists"] and world.events == []


# ------------------------------------------------------------ the end of the server


def test_the_end_of_the_server_ends_the_program(program: Program, write_mode: None) -> None:
    """``Engine.close`` waits for less time than a write may take."""
    assert confirmation.SHUTDOWN_WAIT < music_app.WRITE_LIMIT
    program.fault(add="hang")
    music, results = MusicApp(), []

    def write() -> None:
        try:
            music.add(ROAD, ONE, nullcontext())
        except Exception as error:  # noqa: BLE001 - looked at below
            results.append(error)

    began = time.monotonic()
    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    while not program.calls and time.monotonic() - began < 15:
        time.sleep(0.01)
    music.stop()
    thread.join(15)
    assert time.monotonic() - began < music_app.WRITE_LIMIT
    [error] = results
    assert type(error) is NoAnswer  # the write was started, so its effect is open
    program.assert_all_gone()

    with pytest.raises(NotWritten):  # and nothing starts any more
        music.add(ROAD, ONE, nullcontext())
    with pytest.raises(NoAnswer):
        music.playlists()
    assert program.names == ["add"]


def test_what_ships_is_connected_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, no_program: None
) -> None:
    at_exit: list[Any] = []
    monkeypatch.setattr(confirm_dialog.atexit, "register", at_exit.append)
    parts = confirm_dialog.production_parts()
    parts.engine()
    assert type(parts.music) is MusicApp
    assert type(parts.library) is MusicLibrary and parts.library._music is parts.music
    assert type(parts.writer) is MusicWriter and parts.writer._music is parts.music
    assert at_exit == [parts.music.stop]


class Stuck:
    """A program that was killed and that the system does not end, until ``gone`` is set."""

    def __init__(self) -> None:
        self.returncode: Any = None
        self.stdout = None
        self.events: list[str] = []
        self.gone = False

    def communicate(self, timeout: float) -> Any:
        raise subprocess.TimeoutExpired("made up", timeout)

    def kill(self) -> None:
        self.events.append("kill")

    def wait(self, timeout: float) -> None:
        self.events.append(f"wait {timeout}")
        if self.poll() is None:
            raise subprocess.TimeoutExpired("made up", timeout)

    def poll(self) -> Any:
        if self.gone:
            self.returncode = -9
        return self.returncode


@pytest.fixture
def stuck(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Stuck]:
    """Make the next start of one script give a program that stays. The others are real."""

    def put(script: str) -> Stuck:
        real, child, left = processes.start_music, Stuck(), [script]

        def start(given: str, arguments: Any) -> Any:
            if given in left:
                left.remove(given)
                return child
            return real(given, arguments)

        monkeypatch.setattr(processes, "start_music", start)
        return child

    return put


@pytest.mark.parametrize("name", ALL)
def test_nothing_starts_while_a_killed_program_may_still_be_there(
    program: Program, write_mode: None, stuck: Callable[[str], Stuck], name: str
) -> None:
    child = stuck(next(script for script, each in SCRIPTS.items() if each == name))
    music = MusicApp()
    with pytest.raises(NoAnswer):
        ALL[name](music)
    assert child.events == ["kill", f"wait {music_app.REAP_LIMIT}"]
    assert music.settled() is False and music._running == {child}  # not forgotten
    for other, call in ALL.items():
        with pytest.raises(NotWritten if other in WRITES else NoAnswer):
            call(music)
    assert program.calls == [] and music.settled() is False

    child.gone = True  # the system ends it at last
    assert music.settled() is True and music._running == set()
    assert music.track_ids(ROAD) == [OLD]


def test_a_program_that_ends_within_the_last_limit_is_collected(
    program: Program, stuck: Callable[[str], Stuck]
) -> None:
    child = stuck(music_app.SONG_SCRIPT)
    child.kill = lambda: setattr(child, "gone", True)  # type: ignore[method-assign]
    music = MusicApp()
    with pytest.raises(NoAnswer):
        music.song(ONE)
    assert child.returncode == -9 and music._running == set() and music.settled() is True
    assert music.track_ids(ROAD) == [OLD]


def test_the_end_of_the_server_kills_a_late_program_again(
    program: Program, stuck: Callable[[str], Stuck]
) -> None:
    child, music = stuck(music_app.SONG_SCRIPT), MusicApp()
    with pytest.raises(NoAnswer):
        music.song(ONE)
    music.stop()
    assert child.events.count("kill") == 2 and music.settled() is False


@pytest.mark.parametrize("request_", [ADD, CREATE], ids=["add", "create"])
def test_an_approved_write_that_stays_keeps_every_server_out(
    program: Program,
    write_mode: None,
    world: World,
    stuck: Callable[[str], Stuck],
    request_: dict[str, Any],
) -> None:
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(request_)
    assert ready.operation_id
    wanted = music_app.ADD_SCRIPT if request_ is ADD else music_app.CREATE_SCRIPT
    child = stuck(wanted)
    other = World(world.folder)  # another server of the same person
    try:
        status = finish(engine, ready.operation_id)
        assert status.results[0][1] is Outcome.UNKNOWN and status.state is State.PARTIAL
        assert Outcome.ADDED not in [outcome for _, outcome in status.results]
        assert run(other).notice == "busy" and other.written == []
        assert program.writes == []
    finally:
        child.gone = True
        join_worker()
    assert run(World(world.folder, world.clock)).state is State.EXECUTED


@pytest.mark.parametrize("request_", [ADD, CREATE], ids=["add", "create"])
def test_a_slow_last_read_starts_no_write_after_the_age_of_the_approval(
    monkeypatch: pytest.MonkeyPatch,
    program: Program,
    write_mode: None,
    world: World,
    request_: dict[str, Any],
) -> None:
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(request_)
    assert ready.operation_id
    name = "song" if request_ is ADD else "playlists"
    turn = 1 if request_ is ADD else 2  # the first list of playlists is read by the engine
    real, seen = getattr(world.music, name), []

    def slow(*arguments: str) -> Any:
        if world.count("log approval"):
            seen.append(name)
            if len(seen) == turn:
                world.clock.time += 61
        return real(*arguments)

    monkeypatch.setattr(world.music, name, slow)
    status = finish(engine, ready.operation_id)
    assert (status.state, status.results) == (State.EXPIRED, ())
    assert len(seen) == turn and program.writes == []


@pytest.mark.parametrize("name", WRITES)
def test_the_age_is_checked_last_and_a_late_write_does_not_start(
    monkeypatch: pytest.MonkeyPatch, no_program: None, write_mode: None, name: str
) -> None:
    clock = Clock()
    first = confirmation.FirstWrite(clock, clock.now())
    clock.time += 61
    with pytest.raises(confirmation.TooLate):
        ALL_STARTED[name](MusicApp(), first)
