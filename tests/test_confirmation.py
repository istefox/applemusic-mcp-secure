"""Tests of the confirmation engine (docs/adr/0002-write-confirmation.md).

Everything around the engine is a double: the window, the Mac, the clock, the library, the
writes and the log. They share one list of events, so a test can check the order of what
happened. Nothing here says how the real window or macOS behave.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import random
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError, dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, Union

import pytest

from applemusic_mcp import audit_log, confirm_dialog, confirmation, playlist_changes, server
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

pytestmark = pytest.mark.skipif(confirmation.fcntl is None, reason="the lock needs fcntl")

APPROVED = Answer(0, "approved\n")
USABLE = Session(True, os.getuid(), None, True, False)
ABSENT = Host(False, False)
PRESENT = Host(True, True)
PRIVATE = "private detail"  # in every error of a double, and never in a text
_LONG = 20.0  # real seconds before a test that hangs fails


class Clock:
    """A clock that the tests move, and that moves by itself while the engine waits."""

    def __init__(self) -> None:
        self.time = 1_000_000.0

    def now(self) -> float:
        return self.time

    def wait(self, news: threading.Condition, seconds: float) -> None:
        assert seconds > 0
        if threading.current_thread().name == "confirmation":
            news.wait(0.001)  # lets the others in
            self.time += seconds
        else:
            news.wait(0.001)


class World:
    """Every dependency of an engine, with one record of what was asked of them."""

    def __init__(self, folder: Path, clock: Optional[Clock] = None) -> None:
        self.folder = folder
        self.clock = clock or Clock()  # two servers on one Mac have the same one
        self.events: list[str] = []
        self.written: list[tuple[Operation, Optional[Track]]] = []
        self.finished_as: list[Status] = []
        self.shown: list[Operation] = []
        self.shown_states: list[HostState] = []
        self.logged_states: list[HostState] = []
        # What the Mac and the library say. An exception is raised instead of returned.
        self.sessions: Any = USABLE
        self.hosts: Any = ABSENT
        self.is_available: Any = True
        self.is_fitting: Any = True
        self.playlists: Any = Playlist("P1", "Road", ("OLD1", "OLD2"))
        self.names: Any = 0
        self.outcomes: list[Any] = []
        self.is_settled: Any = True
        # The answer of the window, and when it comes, in seconds from the opening.
        self.answer: Any = APPROVED
        self.after = 5.0
        self.fail: dict[str, Exception] = {}
        self.hooks: dict[str, Callable[[], None]] = {}
        self.opened_at = 0.0
        self.read_times: list[float] = []  # when each read of the hosting app began
        self.limits: list[Optional[float]] = []
        self.reading: Callable[[Optional[float]], None] = lambda limit: None
        # This double stands for both, unless ``connect`` puts the real ones here.
        self.library: Any = self
        self.writer: Any = self
        self.music: Any = confirm_dialog.NoMusic()

    def connect(self, music: Any) -> None:
        """Use the library and the writer that ship, over a double of Apple Music."""
        self.music = music
        self.library = playlist_changes.MusicLibrary(music)
        self.writer = playlist_changes.MusicWriter(music)

    def _event(self, name: str) -> None:
        self.events.append(name)
        if name in self.hooks:
            self.hooks[name]()
        if name in self.fail:
            raise self.fail[name]

    @staticmethod
    def _give(value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return value

    # The channel, and the window that it opens.
    def available(self) -> bool:
        return self._give(self.is_available)

    def fits(self, operation: Operation) -> bool:
        return self._give(self.is_fitting)

    def open(self, operation: Operation, host: HostState) -> World:
        self.opened_at = self.clock.now()
        self.shown.append(operation)
        self.shown_states.append(host)
        self._event("open")
        return self

    def poll(self) -> Optional[Answer]:
        if "poll" in self.hooks:
            self.hooks["poll"]()
        if self.clock.now() - self.opened_at < self.after:
            return None
        return self._give(self.answer)

    def close(self) -> None:
        self._event("close")

    # The Mac.
    def session(self) -> Session:
        return self._give(self.sessions)

    def host(self, limit: Optional[float] = None) -> Host:
        self.read_times.append(self.clock.now())
        self.limits.append(limit)
        self.reading(limit)
        return self._give(self.hosts)

    # The library.
    def playlist(self, playlist_id: str) -> Playlist:
        assert playlist_id == "P1"
        self._event("compare")
        return self._give(self.playlists)

    def same_name(self, name: str) -> int:
        self._event("compare")
        return self._give(self.names)

    # The writer.
    def create(self, operation: CreatePlaylist, start: Any) -> Outcome:
        return self._wrote(operation, None, Outcome.CREATED, start)

    def add(self, operation: AddTracks, track: Track, start: Any) -> Outcome:
        return self._wrote(operation, track, Outcome.ADDED, start)

    def settled(self) -> bool:
        return self._give(self.is_settled)

    def _wrote(
        self, operation: Operation, track: Optional[Track], usual: Outcome, start: Any
    ) -> Outcome:
        with start:
            self.written.append((operation, track))
        self._event("write")
        return self._give(self.outcomes.pop(0) if self.outcomes else usual)

    # The log.
    def check(self) -> None:
        self._event("check log")

    def approved(self, operation_id: str, operation: Operation, host: HostState) -> None:
        self.logged_states.append(host)
        self._event("log approval")

    def finished(self, operation_id: str, operation: Operation, status: Status) -> None:
        self.finished_as.append(status)
        self._event(f"log {status.state.value}")

    def engine(self) -> Engine:
        return Engine(
            channel=self,
            checks=self,
            clock=self.clock,
            library=self.library,
            writer=self.writer,
            audit=self,
            folder=self.folder,
        )

    def count(self, event: str) -> int:
        return self.events.count(event)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(Path(os.path.realpath(tmp_path)) / "confirm")


@pytest.fixture(autouse=True)
def nothing_left_running() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name == "confirmation":
            thread.join(_LONG)
            assert not thread.is_alive()


def track(number: int, **changes: Any) -> Track:
    return replace(Track(f"T{number}", f"Song {number}", "Artist", "Album"), **changes)


def add(*numbers: int, **changes: Any) -> AddTracks:
    source = Playlist("P1", "Road", ("OLD1", "OLD2"))
    tracks = tuple(track(number) for number in numbers or (1,))
    return replace(AddTracks(source, tracks, Route.MUSIC_APP), **changes)


CREATE = CreatePlaylist("New list", "For the road", 0)


def run(world: World, operation: Operation = add(), engine: Optional[Engine] = None) -> Status:
    """Prepare an operation, ask for its window and return how it ended."""
    engine = engine or world.engine()
    return finish(engine, engine.prepare(operation).operation_id)


def finish(engine: Engine, operation_id: str) -> Status:
    status = engine.request_approval(operation_id)
    while not status.final and status.notice is None:
        status = engine.status(operation_id)
    return status


@contextlib.contextmanager
def beside(call: Callable[[], Any]) -> Iterator[list[Any]]:
    """Run a call in another thread, and wait for its result at the end of the block."""
    results: list[Any] = []
    thread = threading.Thread(target=lambda: results.append(call()), daemon=True)
    thread.start()
    yield results
    thread.join(_LONG)
    assert not thread.is_alive()


def join_worker() -> None:
    """Wait for the thread of the engine, and not for the state that it should leave."""
    for thread in threading.enumerate():
        if thread.name == "confirmation":
            thread.join(_LONG)
            assert not thread.is_alive()


def let_time_pass(world: World, results: list[Any]) -> None:
    """Move the clock until a call in another thread has returned."""
    pause = threading.Event()
    for _ in range(int(_LONG * 1000)):
        if results:
            return
        world.clock.time += 1
        pause.wait(0.001)
    pytest.fail("the call did not return")


def holding(world: World, event: str) -> tuple[threading.Event, threading.Event]:
    """Stop the engine at an event. Returns: it got there, let it go on."""
    reached, go = threading.Event(), threading.Event()

    def hold() -> None:
        reached.set()
        assert go.wait(_LONG)

    world.hooks[event] = hold
    return reached, go


def pause(world: World) -> dict[str, Any]:
    return json.loads((world.folder / confirmation.PAUSE_FILE).read_text())


def assert_nothing_written(world: World, status: Status, state: State, reason: Any = None) -> None:
    assert (status.state, status.reason) == (state, reason)
    assert world.written == [] and status.results == ()
    assert "Nothing has changed." in status.text
    assert PRIVATE not in status.text


# ----------------------------------------------- AC1: what is bound to the approval


@pytest.mark.parametrize("operation", [add(1), CREATE], ids=["add", "create"])
def test_an_approval_writes_exactly_the_preview(world: World, operation: Operation) -> None:
    engine = world.engine()
    prepared = engine.prepare(operation)
    assert prepared.preview == operation and prepared.preview is not operation
    assert world.events == [] and not world.folder.exists()  # preparing has no effect

    status = finish(engine, prepared.operation_id)

    assert status.state is State.EXECUTED and status.text == "Approved and done."
    [(record, item)] = world.written
    assert record == operation == world.shown[0]
    assert record is world.shown[0]  # one record, from the window to the write
    if isinstance(operation, AddTracks):
        assert item == operation.tracks[0]
        assert status.results == (("T1", Outcome.ADDED),)
    else:
        assert item is None and status.results == ((None, Outcome.CREATED),)


def test_a_later_change_by_the_caller_changes_nothing(world: World) -> None:
    ids, tracks, skipped = ["OLD1", "OLD2"], [track(1)], [track(9)]
    given = AddTracks(Playlist("P1", "Road", ids), tracks, Route.MUSIC_APP, skipped)  # type: ignore[arg-type]
    engine = world.engine()
    prepared = engine.prepare(given)

    ids.append("OLD3")
    tracks[0] = track(2)
    skipped.clear()
    # Even with force: neither the argument nor the preview is the record.
    object.__setattr__(given, "route", Route.OFFICIAL_API)
    object.__setattr__(prepared.preview, "tracks", (track(3),))

    assert finish(engine, prepared.operation_id).state is State.EXECUTED
    assert world.written == [(add(1, skipped=(track(9),)), track(1))]


def test_the_values_are_frozen(world: World) -> None:
    prepared = world.engine().prepare(add())
    for value, name in ((prepared, "preview"), (prepared.preview, "tracks"), (track(1), "id")):
        with pytest.raises(FrozenInstanceError):
            setattr(value, name, "other")


def test_all_parts_of_the_record_reach_the_writer(world: World) -> None:
    operation = add(
        tracks=(track(2, enters_library=True), track(1)),
        route=Route.OFFICIAL_API,
        skipped=(track(3),),
    )
    status = run(world, operation)
    assert world.written == [(operation, operation.tracks[0]), (operation, operation.tracks[1])]
    assert [key for key, _ in status.results] == ["T2", "T1", "T3"]


@pytest.mark.parametrize(
    "answer, state",
    [
        (Outcome.ADDED, State.EXECUTED),
        (Outcome.FAILED, State.FAILED),
        (Outcome.UNKNOWN, State.PARTIAL),
    ],
)
def test_a_skipped_track_is_reported_and_does_not_decide_the_state(
    world: World, answer: Outcome, state: State
) -> None:
    world.outcomes = [answer]
    status = run(world, add(1, skipped=(track(9),)))
    assert status.state is state and len(world.written) == 1
    assert status.results == (("T1", answer), ("T9", Outcome.PRESENT))


class _Text(str):
    """A string that could say something else later."""


@pytest.mark.parametrize(
    "operation, reason",
    [
        ("add", "invalid"),
        (add(tracks=()), "invalid"),
        (add(1, 1), "invalid"),
        (add(tracks="T1"), "invalid"),
        (add(tracks=("T1",)), "invalid"),
        (add(tracks=(track(1, id=""),)), "invalid"),
        (add(tracks=(track(1, title=None),)), "invalid"),
        (add(tracks=(track(1, artist=_Text("A")),)), "invalid"),
        (add(tracks=(track(1, enters_library=1),)), "invalid"),
        (add(tracks=(track(1, id="OLD1"),)), "invalid"),  # already in the playlist
        (add(1, skipped=(track(1),)), "invalid"),
        (add(route="music_app"), "invalid"),
        (add(playlist="P1"), "invalid"),
        (add(playlist=Playlist("", "Road", ())), "invalid"),
        (add(playlist=Playlist("P1", "Road", "OLD1")), "invalid"),  # type: ignore[arg-type]
        (add(*range(26)), "too_long"),
        (replace(CREATE, name=""), "invalid"),
        (replace(CREATE, name="  "), "invalid"),
        (replace(CREATE, name="n" * 81), "too_long"),
        (replace(CREATE, description="d" * 201), "too_long"),
        (replace(CREATE, name="\u202e" * 81), "too_long"),
        (replace(CREATE, same_name=-1), "invalid"),
        (replace(CREATE, same_name=True), "invalid"),
        (replace(CREATE, route=Route.OFFICIAL_API), "invalid"),
    ],
)
def test_an_operation_outside_the_limits_gets_no_id(
    world: World, operation: Any, reason: str
) -> None:
    with pytest.raises(NotPrepared) as caught:
        world.engine().prepare(operation)
    assert caught.value.reason == reason and "Nothing has changed." in str(caught.value)
    assert world.events == []


def test_the_limits_themselves_are_allowed(world: World) -> None:
    engine = world.engine()
    engine.prepare(add(*range(25)))
    engine.prepare(replace(CREATE, name="n" * 80, description="d" * 200))
    engine.prepare(replace(CREATE, description=""))
    long = track(1, title="t" * 500)  # the window shortens it, the record does not
    prepared = engine.prepare(add(tracks=(long,))).preview
    assert isinstance(prepared, AddTracks) and prepared.tracks == (long,)


# Each text, and what the rules of the ADR make of it.
UNCLEAN = {
    "line feed": ("Road\nTrip", "Road Trip"),
    "carriage return": ("Road\rTrip", "Road Trip"),
    "tab": ("Road\tTrip", "Road Trip"),
    "null": ("Road\0Trip", "Road Trip"),
    "line separator": ("Road\u2028Trip", "Road Trip"),
    "wide space": ("Road\u3000Trip", "Road Trip"),
    "no-break space": ("Road\u00a0Trip", "Road Trip"),
    "two spaces": ("Road  Trip", "Road Trip"),
    "space at the end": ("Road ", "Road"),
    "lone surrogate": ("Road\ud800Trip", "Road Trip"),
    "private use": ("Road\ue000Trip", "Road Trip"),
    "never assigned": ("Road\uffffTrip", "Road Trip"),
    "blank letter": ("Road\u3164Trip", "Road Trip"),
    "zero width space": ("Ro\u200bad", "Road"),
    "byte order mark": ("\ufeffRoad", "Road"),
    "soft hyphen": ("Ro\u00adad", "Road"),
    "right-to-left override": ("Road\u202etxt", "Roadtxt"),
    "isolate": ("\u2067Road\u2069", "Road"),
    "tag character": ("Road\U000e0041", "Road"),
    "undrawn mark": ("Ro\u034fad", "Road"),
    "text selector": ("Road\ufe00", "Road"),
    "joiner at the end": ("Road\u200d", "Road"),
    "joiner after a digit": ("1\u200da", "1a"),
    "joiner next to an apostrophe": ("a\u200d\u02bcb", "a\u02bcb"),
    "letter and accent apart": ("Cafe\u0301", "Caf\u00e9"),
    "four marks": ("x" + "\u0323" * 4, "x" + "\u0323" * 3),
    "marks around a joiner": (
        "x\u0323\u0323\u200d\u0323\u0323y",
        "x\u0323\u0323\u200d\u0323y",
    ),
    "mark at the start": ("\u0323Road", "Road"),
    "mark after a space": ("Road \u0323Trip", "Road Trip"),
    "straight quotes": ('The "Road"', "The 'Road'"),
    "curly quotes": ("\u201cRoad\u201d", "'Road'"),
    "two apostrophes": ("Road''", "Road'"),
    "two kinds of apostrophe": ("Road\u2019\u02bc", "Road'"),
    "apostrophes that a removal joins": ("Road'\u200b'", "Road'"),
}


@pytest.mark.parametrize("field", ["name", "description"])
@pytest.mark.parametrize("given, cleaned", UNCLEAN.values(), ids=UNCLEAN)
def test_a_text_that_is_not_clean_is_refused_before_the_window(
    world: World, field: str, given: str, cleaned: str
) -> None:
    engine = world.engine()
    with pytest.raises(NotPrepared) as caught:
        engine.prepare(replace(CREATE, **{field: given}))
    assert caught.value.reason == "invalid" and "Nothing has changed." in str(caught.value)
    assert world.events == [] and engine._jobs == {}

    # What the caller is expected to do instead.
    assert confirmation.clean_text(given) == cleaned
    assert run(world, replace(CREATE, **{field: cleaned}), engine).state is State.EXECUTED
    [(written, _)] = world.written
    assert getattr(written, field) == getattr(world.shown[0], field) == cleaned


@pytest.mark.parametrize(
    "text",
    [
        "Don't stop (Remastered 2011) & more!",
        "Caf\u00e9",
        "Hawai\u02bbi",
        "\u05d0\u05d1 \u0627\u0644",  # Hebrew and Arabic letters
        "\u0646\u0645\u06cc\u200c\u062e\u0648",  # a joiner that Persian needs
        "\u2764\ufe0f\u200d\U0001f525",  # one emoji of four characters
        "x\u0323\u0323\u0323",
        "-n \\ $(name)",  # data, and never a part of a script
    ],
)
def test_a_clean_text_is_written_as_it_is(world: World, text: str) -> None:
    operation = replace(CREATE, name=text, description=text)
    assert run(world, operation).state is State.EXECUTED
    assert world.written == [(operation, None)]


@pytest.mark.parametrize("text", ["\u200b", "\u3164", "\u0301", " \n ", "\u202e\u202c"])
def test_nothing_visible_is_no_name(world: World, text: str) -> None:
    assert confirmation.clean_text(text) == ""
    with pytest.raises(NotPrepared, match="invalid"):
        world.engine().prepare(replace(CREATE, name=text))


def test_a_text_that_never_settles_counts_as_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(confirmation, "_clean_once", lambda text: text + "x")
    assert confirmation.clean_text("Road") == ""


def test_random_combinations_become_clean() -> None:
    parts = "ab1 '\"\u2019\u02bc\u201c\u00ab\u0301\u0323\u200b\u200c\u200d\u202e\ufe0f\u034f"
    parts += "\u3164\u00a0\n\ud800\u2764\u05d0"
    source = random.Random(55)
    for _ in range(20_000):
        text = confirmation.clean_text("".join(source.choices(parts, k=source.randint(1, 12))))
        assert confirmation.clean_text(text) == text
        assert text == text.strip() and "  " not in text
        assert not set(text) & set('"\u201c\u00ab\u200b\u202e\u034f\u3164\u00a0\n\ud800')
        drawn = [each for each in text if each not in "\u200c\u200d"]
        kinds = "".join(
            (
                "q"
                if each in confirmation._APOSTROPHES
                else "m" if unicodedata.category(each)[0] == "M" else "x"
            )
            for each in drawn
        )
        assert "qq" not in kinds and "mmmm" not in kinds and not kinds.startswith("m")


@pytest.mark.parametrize("fitting", [False, None, 1, ValueError(PRIVATE)])
def test_a_text_that_does_not_fit(world: World, fitting: Any) -> None:
    engine = world.engine()
    before = engine.prepare(add()).operation_id
    world.is_fitting = fitting
    with pytest.raises(NotPrepared, match="too_long"):
        engine.prepare(add())
    # The display changed after the preview.
    assert_nothing_written(world, finish(engine, before), State.REFUSED, "too_long")
    assert world.count("open") == 0

    world.is_fitting = True
    assert run(world, engine=engine).state is State.EXECUTED


# ------------------------------------------------- AC2: one use, and only one answer


def test_a_used_id_writes_nothing_more(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    first = finish(engine, key)
    assert len(world.written) == 1

    before = list(world.events), pause(world), len(world.read_times)
    for _ in range(2):
        with pytest.raises(UnknownOperation) as caught:
            engine.request_approval(key)
        assert str(caught.value) == confirmation.UNKNOWN_ID
        assert engine.status(key) == engine.cancel(key) == first
    # No window, write, audit row, pause or read of the Mac.
    assert (list(world.events), pause(world), len(world.read_times)) == before
    assert world.count("open") == len(world.written) == 1


@pytest.mark.parametrize(
    "outcomes, state",
    [
        ([Outcome.ADDED, Outcome.UNKNOWN], State.PARTIAL),
        ([Outcome.FAILED, Outcome.FAILED], State.FAILED),
    ],
)
def test_an_id_is_used_up_however_its_write_ended(
    world: World, outcomes: list[Outcome], state: State
) -> None:
    world.outcomes = list(outcomes)
    engine = world.engine()
    key = engine.prepare(add(1, 2)).operation_id
    first = finish(engine, key)
    assert first.state is state
    with pytest.raises(UnknownOperation):
        engine.request_approval(key)
    assert engine.status(key) == first and len(world.written) == 2


@pytest.mark.parametrize("ending", ["rejected", "late", "old", "cancelled", "refused"])
def test_a_refusal_asked_again_is_the_same_refusal(world: World, ending: str) -> None:
    """It says why, and for how long not to ask, which the answer for a used ID doesn't."""
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    if ending == "rejected":
        world.answer = Answer(1, "", dismissed=True)
    elif ending == "late":
        world.after = 1000.0
    elif ending == "old":
        world.clock.time += confirmation.PREVIEW_AGE + 1
    elif ending == "cancelled":
        engine.cancel(key)
    else:
        world.hosts = Host(None, None)
    first = finish(engine, key)
    assert first.final and first.state not in (State.EXECUTED, State.PARTIAL, State.FAILED)
    world.answer, world.after, world.hosts = APPROVED, 5.0, ABSENT
    world.clock.time += confirmation.LONG_PAUSE
    opened = world.count("open")
    assert engine.request_approval(key) == engine.status(key) == first
    assert world.count("open") == opened and world.written == []


def test_an_id_alone_authorizes_nothing(world: World) -> None:
    engine = world.engine()
    prepared = engine.prepare(add())
    assert len(prepared.operation_id) == 22  # 128 bits
    assert engine.status(prepared.operation_id).text == "Prepared. Nothing has changed."
    for call in (engine.request_approval, engine.status, engine.cancel):
        with pytest.raises(UnknownOperation) as caught:
            call("another")
        assert str(caught.value) == confirmation.UNKNOWN_ID
    with pytest.raises(TypeError):
        engine.request_approval(prepared.operation_id, approved=True)  # type: ignore[call-arg]
    assert world.events == []


@pytest.mark.parametrize(
    "answer, state, reason",
    [
        (Answer(1, "", dismissed=True), State.REJECTED, None),
        (Answer(0, "approved\n", dismissed=True), State.REJECTED, None),
        (Answer(0, "refused\n"), State.EXPIRED, None),
        (Answer(1, "approved\n"), State.REFUSED, "window_error"),
        (Answer(False, "approved\n"), State.REFUSED, "window_error"),
        (Answer(0, "approved"), State.REFUSED, "window_error"),
        (Answer(0, "Approved\n"), State.REFUSED, "window_error"),
        (Answer(0, "approved\n\n"), State.REFUSED, "window_error"),
        (Answer(0, ""), State.REFUSED, "window_error"),
        ("approved\n", State.REFUSED, "window_error"),
        (True, State.REFUSED, "window_error"),
        (OSError(PRIVATE), State.REFUSED, "window_error"),
    ],
)
def test_any_other_answer_writes_nothing(
    world: World, answer: Any, state: State, reason: Optional[str]
) -> None:
    world.answer = answer
    assert_nothing_written(world, run(world), state, reason)
    assert world.count("log approval") == 0 and world.finished_as == []
    assert world.count("open") == world.count("close") == 1
    assert pause(world) == {"closed": 1, "until": world.clock.now() + 60}


@pytest.mark.parametrize("available", [False, None, OSError(PRIVATE)])
def test_no_window_on_this_system(world: World, available: Any) -> None:
    world.is_available = available
    assert_nothing_written(world, run(world), State.REFUSED, "unsupported")
    assert world.count("open") == 0


def test_no_lock_on_this_system(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(confirmation, "fcntl", None)
    assert_nothing_written(world, run(world), State.REFUSED, "unsupported")
    assert not world.folder.exists()


def test_a_window_that_fails_to_open_counts_as_one(world: World) -> None:
    world.fail["open"] = OSError(PRIVATE)
    assert_nothing_written(world, run(world), State.REFUSED, "window_error")
    assert pause(world)["closed"] == 1


def test_a_window_that_fails_to_close_changes_nothing(world: World) -> None:
    world.fail["close"] = OSError(PRIVATE)
    assert run(world).state is State.EXECUTED


@pytest.mark.parametrize(
    "after, state, reason",
    [
        (2.5, State.REFUSED, "too_fast"),
        (3.0, State.EXECUTED, None),
        (124.5, State.EXECUTED, None),
        (125.0, State.EXECUTED, None),
        (126.0, State.EXPIRED, None),
    ],
)
def test_the_answer_has_a_time(
    world: World, after: float, state: State, reason: Optional[str]
) -> None:
    world.after = after
    status = run(world)
    assert (status.state, status.reason) == (state, reason)
    assert len(world.written) == (state is State.EXECUTED)
    assert world.clock.now() - world.opened_at <= 125


def test_an_answer_read_after_sleep_is_too_late(world: World) -> None:
    def sleep() -> None:
        world.clock.time += 4000
        del world.hooks["poll"]

    world.hooks["poll"] = sleep
    assert_nothing_written(world, run(world), State.EXPIRED)


def test_the_time_to_open_counts_for_the_deadline_only(world: World) -> None:
    """A slow opening makes the deadline nearer, and gives no early answer a chance."""
    world.hooks["open"] = lambda: setattr(world.clock, "time", world.clock.time + 10)
    world.after = 11.0  # one second after it could be seen
    assert_nothing_written(world, run(world), State.REFUSED, "too_fast")


@pytest.mark.parametrize("age, state", [(600, State.EXECUTED), (601, State.EXPIRED)])
def test_a_preview_gets_old(world: World, age: int, state: State) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    world.clock.time += age
    assert finish(engine, key).state is state
    assert len(world.written) == world.count("open") == (state is State.EXECUTED)


def test_a_withdrawn_preview_gets_no_window(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    assert_nothing_written(world, engine.cancel(key), State.CANCELLED)
    assert_nothing_written(world, engine.request_approval(key), State.CANCELLED)
    assert world.events == [] and not world.folder.exists()


@pytest.mark.parametrize("event", ["check log", "compare", "open", "poll", "close", "log approval"])
def test_a_cancellation_before_the_write_wins(world: World, event: str) -> None:
    """Also when the approval is already there: at each step, up to the first write."""
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    world.after = 0.0
    world.hooks["open"] = lambda: None
    if event != "poll":  # so that the approval is a valid one
        world.after = 5.0
    world.hooks[event] = lambda: engine.cancel(key) and None
    assert_nothing_written(world, finish(engine, key), State.CANCELLED)


def test_a_cancellation_during_the_last_comparison_wins(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id

    def cancel() -> None:
        if world.count("compare") == 2:
            engine.cancel(key)

    world.hooks["compare"] = cancel
    assert_nothing_written(world, finish(engine, key), State.CANCELLED)
    assert [status.state for status in world.finished_as] == [State.CANCELLED]


def test_a_cancellation_during_the_write_stops_the_next_track(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add(1, 2, 3)).operation_id
    world.hooks["write"] = lambda: engine.cancel(key) and None
    status = finish(engine, key)
    assert status.state is State.PARTIAL and len(world.written) == 1
    assert [outcome for _, outcome in status.results] == [
        Outcome.ADDED,
        Outcome.NOT_ATTEMPTED,
        Outcome.NOT_ATTEMPTED,
    ]
    assert "Nothing has changed" not in status.text and "Check the playlist" in status.text


@pytest.mark.parametrize("cancelled", [False, True])
def test_only_a_cancellation_stops_a_write_after_the_answer(world: World, cancelled: bool) -> None:
    """A client that no longer waits or asks has withdrawn nothing."""
    engine = world.engine()
    key = engine.prepare(add(1, 2)).operation_id
    writing, end = holding(world, "write")
    with beside(lambda: engine.request_approval(key)) as answered:
        assert writing.wait(_LONG)
        let_time_pass(world, answered)
    assert answered[0].state is State.EXECUTING
    if cancelled:
        engine.cancel(key)
    end.set()
    join_worker()
    status = engine.status(key)
    assert status.state is (State.PARTIAL if cancelled else State.EXECUTED)
    second = Outcome.NOT_ATTEMPTED if cancelled else Outcome.ADDED
    assert status.results == (("T1", Outcome.ADDED), ("T2", second))
    assert len(world.written) == (1 if cancelled else 2)


def test_a_new_preview_works_after_the_pause(world: World) -> None:
    world.answer = Answer(1, "", dismissed=True)
    engine = world.engine()
    assert run(world, engine=engine).state is State.REJECTED
    world.answer = APPROVED
    world.clock.time += 60
    assert run(world, engine=engine).state is State.EXECUTED
    assert pause(world)["closed"] == 0


# ------------------------------------------ AC3: the Mac and the playlist, once more

BAD_SESSIONS = [
    replace(USABLE, on_console=False),
    replace(USABLE, on_console=None),
    replace(USABLE, on_console=1),  # type: ignore[arg-type]
    replace(USABLE, user_id=None),
    replace(USABLE, user_id=os.getuid() + 1),
    replace(USABLE, locked=True),
    replace(USABLE, locked=0),  # type: ignore[arg-type]
    replace(USABLE, graphic_access=False),
    replace(USABLE, graphic_access=None),
    replace(USABLE, graphic_access=1),  # type: ignore[arg-type]
    replace(USABLE, remote=True),
    replace(USABLE, remote=None),
    replace(USABLE, remote=0),  # type: ignore[arg-type]
    SimpleNamespace(on_console=True, user_id=os.getuid(), locked=None),  # the rest is missing
    None,
    OSError(PRIVATE),
]
BAD_HOSTS = [
    Host(None, None),
    Host(None, False),
    Host(False, None),
    Host(0, False),  # type: ignore[arg-type]
    Host(1, False),  # type: ignore[arg-type]
    SimpleNamespace(controls_interface=True),  # the other one is missing
    None,
    OSError(PRIVATE),
]
BAD_MACS = [("sessions", each, "session") for each in BAD_SESSIONS] + [
    ("hosts", each, "host") for each in BAD_HOSTS
]


def test_a_mac_that_says_it_is_not_locked_is_usable(world: World) -> None:
    world.sessions = replace(USABLE, locked=False)
    assert run(world).state is State.EXECUTED


@pytest.mark.parametrize("host", [ABSENT, PRESENT], ids=["absent", "present"])
@pytest.mark.parametrize("what, value, reason", BAD_MACS)
def test_an_uncertain_mac_gets_no_window(
    world: World, what: str, value: Any, reason: str, host: Host
) -> None:
    world.hosts = host
    setattr(world, what, value)
    status = run(world)
    assert_nothing_written(world, status, State.REFUSED, reason)
    assert world.events == [] and not world.folder.exists()  # not even a pause
    assert "permission" not in status.text


@pytest.mark.parametrize("host", [ABSENT, PRESENT], ids=["absent", "present"])
@pytest.mark.parametrize("moment", ["compare", "poll", "answer"])
@pytest.mark.parametrize("what, value, reason", BAD_MACS)
def test_a_mac_that_changes_later_refuses(
    world: World, what: str, value: Any, reason: str, moment: str, host: Host
) -> None:
    world.hosts = host

    def change() -> None:
        if moment != "answer" or world.clock.now() - world.opened_at >= world.after:
            setattr(world, what, value)

    world.hooks["compare" if moment == "compare" else "poll"] = change
    assert_nothing_written(world, run(world), State.REFUSED, reason)
    assert world.count("open") == world.count("close") == (moment != "compare")
    if moment == "poll":  # within a second, and not at the deadline
        assert world.clock.now() - world.opened_at <= 1


# ---------------------------------------- the time that the checks of a window take


def takes(world: World, seconds: float, *, obeys: bool) -> Callable[[Optional[float]], None]:
    """A read of the hosting app that takes this long once the window is open."""

    def read(limit: Optional[float]) -> None:
        if world.count("open"):
            stops = obeys and limit is not None and limit < seconds
            world.clock.time += limit if stops and limit is not None else seconds
            if stops:
                raise OSError(PRIVATE)  # the child was ended

    return read


@pytest.mark.parametrize("seconds", [0.0, 0.05, 0.4, 0.7])
def test_an_open_window_is_checked_at_least_once_a_second(world: World, seconds: float) -> None:
    world.after = 60.0
    world.reading = takes(world, seconds, obeys=True)
    assert run(world).state is State.EXECUTED
    during = [moment for moment in world.read_times if moment >= world.opened_at]
    assert len(during) > 60
    assert max(after - before for before, after in zip(during, during[1:])) <= 1
    # Before the window the reader has its own limit. After that, what the second leaves.
    assert world.limits[:2] == [None, None]
    assert all(limit is not None and 0 < limit < 1 for limit in world.limits[2:])


@pytest.mark.parametrize("after", [60.0, 5.0, 0.0], ids=["waiting", "later answer", "at once"])
@pytest.mark.parametrize("obeys", [True, False], ids=["ended in time", "answers late"])
def test_a_read_that_takes_too_long_closes_the_window(
    world: World, obeys: bool, after: float
) -> None:
    """Also when what it says in the end is right."""
    world.after = after
    world.reading = takes(world, 2.0, obeys=obeys)
    if after == 0.0:  # the read at the answer is the first one, and not too early
        world.hooks["poll"] = lambda: setattr(world.clock, "time", world.clock.time + 4)
    engine = world.engine()
    status = run(world, engine=engine)
    assert_nothing_written(world, status, State.REFUSED, "host")
    assert world.count("open") == world.count("close") == 1
    closed = world.clock.now() - world.opened_at - (4 if after == 0.0 else 0)
    assert closed <= (1 if obeys else 2)
    # The pause counts, and the lock is free for the next one.
    assert pause(world)["closed"] == 1
    world.hooks.clear()
    world.after, world.reading = 5.0, lambda limit: None
    world.clock.time += confirmation.LONG_PAUSE
    assert run(world, engine=engine).state is State.EXECUTED


def test_a_slow_read_of_the_answer_refuses(world: World) -> None:
    def read(limit: Optional[float]) -> None:
        if world.count("open") and world.clock.now() - world.opened_at >= world.after:
            world.clock.time += 1

    world.reading = read
    assert_nothing_written(world, run(world), State.REFUSED, "host")


def test_a_session_that_takes_too_long_refuses(world: World) -> None:
    usual = world.session

    def session() -> Session:
        if world.count("open"):
            world.clock.time += 1
        return usual()

    world.session = session  # type: ignore[method-assign]
    before = world.count("open")
    assert_nothing_written(world, run(world), State.REFUSED, "session")
    assert world.count("open") == world.count("close") == before + 1
    assert world.limits == [None, None]  # no child for an answer that nobody would use


def test_a_second_request_does_not_hold_up_an_open_window(world: World) -> None:
    """It would read the Mac with the lock held that the checks of the window need."""
    engine = world.engine()
    first, second = (engine.prepare(add()).operation_id for _ in range(2))
    reached, go = holding(world, "open")
    with beside(lambda: finish(engine, first)) as results:
        assert reached.wait(_LONG)
        reads = len(world.read_times)
        assert engine.request_approval(second).notice == "busy"
        assert len(world.read_times) == reads
        go.set()
    assert results[0].state is State.EXECUTED


# ------------------------------------------------- the app that hosts the server


@pytest.mark.parametrize("operation", [add(1), CREATE], ids=["add", "create"])
@pytest.mark.parametrize(
    "host, state",
    [
        (Host(False, False), "absent"),
        (Host(True, False), "present"),
        (Host(False, True), "present"),
        (Host(True, True), "present"),
        (Host(True, None), "present"),
        (Host(None, True), "present"),
        (Host(False, None), None),
        (Host(None, False), None),
        (Host(None, None), None),
    ],
)
def test_the_state_from_each_pair_of_permissions(
    world: World, operation: Operation, host: Host, state: Optional[str]
) -> None:
    world.hosts = host
    status = run(world, operation)
    if state is None:
        assert_nothing_written(world, status, State.REFUSED, "host")
        assert world.events == [] and not world.folder.exists()
    else:
        assert status.state is State.EXECUTED and len(world.written) == 1
        assert world.shown_states == world.logged_states == [HostState(state)]


@dataclass(frozen=True)
class DeletePlaylist:
    """An operation that nobody allowed."""

    playlist: Playlist


class AddWithoutAsking(AddTracks):
    """Another operation that passes for a known one."""


OTHER_OPERATIONS = [
    DeletePlaylist(Playlist("P1", "Road", ("OLD1", "OLD2"))),
    AddWithoutAsking(add().playlist, add().tracks, Route.MUSIC_APP),
]


@pytest.mark.parametrize("host", [ABSENT, PRESENT], ids=["absent", "present"])
@pytest.mark.parametrize("record", OTHER_OPERATIONS, ids=["another type", "a subclass"])
def test_only_two_operations_are_allowed(world: World, record: Any, host: Host) -> None:
    """``prepare`` would stop these types first, so the check gets them directly."""
    world.hosts = host
    engine = world.engine()
    with pytest.raises(confirmation._Stop) as caught:
        engine._check_mac(record)
    assert (caught.value.state, caught.value.reason) == (State.REFUSED, "host")

    # The same check is in the way of a request, should ``prepare`` ever let one through.
    key = engine.prepare(add()).operation_id
    engine._jobs[key].record = record
    assert_nothing_written(world, finish(engine, key), State.REFUSED, "host")
    assert world.events == [] and world.shown == [] and not world.folder.exists()

    # Not because of the Mac: with the same one, a known operation goes through.
    assert run(world, engine=engine).state is State.EXECUTED


@pytest.mark.parametrize("moment", ["poll", "answer"])
@pytest.mark.parametrize(
    "before, after",
    [
        (ABSENT, PRESENT),
        (ABSENT, Host(False, True)),
        (ABSENT, Host(None, False)),
        (PRESENT, ABSENT),
        (PRESENT, Host(None, None)),
        (Host(True, False), Host(None, False)),
    ],
)
def test_a_state_that_changes_closes_the_window(
    world: World, before: Host, after: Host, moment: str
) -> None:
    """Also when the permission is taken away."""
    world.hosts = before

    def change() -> None:
        if moment == "poll" or world.clock.now() - world.opened_at >= world.after:
            world.hosts = after

    world.hooks["poll"] = change
    assert_nothing_written(world, run(world), State.REFUSED, "host")
    assert world.count("open") == world.count("close") == 1
    assert world.logged_states == []
    if moment == "poll":
        assert world.clock.now() - world.opened_at <= 1


def test_the_state_counts_and_not_which_permission_gives_it(world: World) -> None:
    world.hosts = Host(True, False)
    world.hooks["open"] = lambda: setattr(world, "hosts", Host(False, True))
    assert run(world).state is State.EXECUTED


@pytest.mark.parametrize("before, after", [(ABSENT, PRESENT), (PRESENT, ABSENT)])
def test_the_window_gets_the_last_state_before_it(world: World, before: Host, after: Host) -> None:
    world.hosts = before
    world.hooks["compare"] = lambda: setattr(world, "hosts", after)
    assert run(world).state is State.EXECUTED
    expected = HostState.PRESENT if after is PRESENT else HostState.ABSENT
    assert world.shown_states == world.logged_states == [expected]


def test_the_log_gets_the_state_at_the_answer(world: World) -> None:
    world.hooks["close"] = lambda: setattr(world, "hosts", PRESENT)
    assert run(world).state is State.EXECUTED
    assert world.logged_states == [HostState.ABSENT]


@pytest.mark.parametrize("names", ["", "1"])
def test_the_state_is_in_the_file_and_in_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: str
) -> None:
    """Window, log and file have the same state, and a client can't tell the two apart."""
    monkeypatch.setenv(audit_log.NAMES_ENV, names)
    answers = []
    for host in (ABSENT, PRESENT):
        world = World(Path(os.path.realpath(tmp_path)) / f"confirm-{len(answers)}")
        world.hosts = host

        def approved(operation_id: str, operation: Operation, state: HostState) -> None:
            details = {audit_log.HOST_STATE_KEY: state, "tracks": 1}
            audit_log.log_action("confirmation_approved", details)

        monkeypatch.setattr(world, "approved", approved)
        engine = world.engine()
        prepared = engine.prepare(add())
        status = finish(engine, prepared.operation_id)
        assert status.state is State.EXECUTED

        listed = server.config(action="audit-log")
        assert "CONFIRMATION_APPROVED" in listed and audit_log.HOST_STATE_KEY not in listed
        [entry] = audit_log.get_recent_entries(limit=1)
        assert entry["details"] == {"tracks": 1}
        # After both reads, so neither of them took it out of the file.
        row = json.loads(audit_log.get_audit_log_path().read_text().splitlines()[-1])
        assert [row["details"][audit_log.HOST_STATE_KEY]] == world.shown_states
        answers.append((prepared.preview, status.text, status.results, entry["details"]))
    assert answers[0] == answers[1]


CHANGED = [
    Playlist("P1", "Road", ("OLD2", "OLD1")),
    Playlist("P1", "Road", ("OLD1",)),
    Playlist("P1", "road", ("OLD1", "OLD2")),
    Playlist("P2", "Road", ("OLD1", "OLD2")),
    Playlist("P1", "Road", ["OLD1", "OLD2"]),  # type: ignore[arg-type]
    None,
    OSError(PRIVATE),
]


@pytest.mark.parametrize("current", CHANGED)
def test_a_changed_playlist_gets_no_window(world: World, current: Any) -> None:
    world.playlists = current
    assert_nothing_written(world, run(world), State.REFUSED, "changed")
    assert world.count("open") == 0


@pytest.mark.parametrize("current", CHANGED)
def test_a_playlist_that_changes_while_the_window_is_open(world: World, current: Any) -> None:
    world.hooks["open"] = lambda: setattr(world, "playlists", current)
    assert_nothing_written(world, run(world), State.REFUSED, "changed")
    # The person did approve, so the log has both.
    assert world.events[-4:] == ["close", "log approval", "compare", "log refused"]
    assert world.finished_as[0].reason == "changed"

    world.playlists = Playlist("P1", "Road", ("OLD1", "OLD2"))
    world.hooks.clear()
    assert run(world).state is State.EXECUTED  # no pause: it was approved


@pytest.mark.parametrize("names", [1, None, False, OSError(PRIVATE)])
def test_a_new_playlist_with_the_same_name(world: World, names: Any) -> None:
    world.hooks["open"] = lambda: setattr(world, "names", names)
    assert_nothing_written(world, run(world, CREATE), State.REFUSED, "changed")


@pytest.mark.parametrize("seconds, state", [(60, State.EXECUTED), (61, State.EXPIRED)])
def test_an_approval_is_not_kept_for_later(world: World, seconds: int, state: State) -> None:
    def slow() -> None:
        if world.count("compare") == 2:
            world.clock.time += seconds

    world.hooks["compare"] = slow
    status = run(world)
    assert status.state is state and len(world.written) == (state is State.EXECUTED)


def test_a_first_write_that_can_not_start_leaves_the_limit_on() -> None:
    clock = Clock()
    first = confirmation.FirstWrite(clock, clock.now())
    with pytest.raises(OSError), first:
        raise OSError
    clock.time += 61
    with pytest.raises(confirmation.TooLate), first:
        pytest.fail("a write was started")
    assert first.expired


def test_the_limit_ends_with_the_first_write() -> None:
    clock = Clock()
    first = confirmation.FirstWrite(clock, clock.now())
    clock.time += 60
    with first:
        pass
    clock.time += 61
    with first:  # the limit of the execution holds from here on
        pass
    assert not first.expired


@pytest.mark.parametrize(
    "earlier, state",
    [(Outcome.NOT_FOUND, State.EXPIRED), (Outcome.UNKNOWN, State.PARTIAL)],
)
def test_a_late_first_write_never_hides_an_open_effect(
    world: World, monkeypatch: pytest.MonkeyPatch, earlier: Outcome, state: State
) -> None:
    """The writer reports the first track without a start, and comes too late with the second."""

    def add_one(operation: AddTracks, item: Track, start: Any) -> Outcome:
        if item.id == "T1":
            return earlier
        world.clock.time += 61
        return world._wrote(operation, item, Outcome.ADDED, start)

    monkeypatch.setattr(world, "add", add_one)
    status = run(world, add(1, 2, 3))
    assert status.state is state and world.written == []
    left = [(f"T{n}", Outcome.NOT_ATTEMPTED) for n in (2, 3)]
    assert status.results == (() if state is State.EXPIRED else (("T1", earlier), *left))


# ------------------------------------------------------ AC4: the log and the results


def test_the_order_of_an_approved_write(world: World) -> None:
    run(world, add(1, 2))
    assert world.events == [
        "check log",
        "compare",
        "open",
        "close",
        "log approval",
        "compare",
        "write",
        "write",
        "log executed",
    ]


@pytest.mark.parametrize("event", ["check log", "log approval"])
def test_an_approval_that_cannot_be_recorded(world: World, event: str) -> None:
    world.fail[event] = OSError(PRIVATE)
    assert_nothing_written(world, run(world), State.REFUSED, "storage")
    assert world.count("open") == (event == "log approval")


def test_a_result_that_cannot_be_recorded_keeps_the_effects(world: World) -> None:
    world.fail["log executed"] = OSError(PRIVATE)
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    status = finish(engine, key)
    assert status.state is State.EXECUTED and status.audit_failed
    assert status.results == (("T1", Outcome.ADDED),)
    assert status.text == "Approved and done. The audit log does not hold the result."
    with pytest.raises(UnknownOperation):
        engine.request_approval(key)
    assert engine.status(key) == status and len(world.written) == 1


@pytest.mark.parametrize("error", [SystemExit(PRIVATE), KeyboardInterrupt(), GeneratorExit()])
@pytest.mark.parametrize("changed", [False, True], ids=["written", "refused"])
def test_a_log_that_ends_the_thread_still_ends_the_operation(
    world: World, error: BaseException, changed: bool
) -> None:
    if changed:
        world.hooks["open"] = lambda: setattr(world, "playlists", None)
    event = "log refused" if changed else "log executed"
    world.fail[event] = error  # type: ignore[assignment]
    reached, go = holding(world, event)
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    with beside(lambda: engine.request_approval(key)) as answered:
        assert reached.wait(_LONG)
        go.set()
        join_worker()
        let_time_pass(world, answered)  # so that a missing end fails, and doesn't hang
    status = answered[0]
    assert status.final and status.audit_failed and PRIVATE not in status.text
    assert status.state is (State.REFUSED if changed else State.EXECUTED)
    assert status.results == (() if changed else (("T1", Outcome.ADDED),))
    # The same answer again, or none for an ID that was used, and no other write.
    if changed:
        assert engine.request_approval(key) == status
    else:
        with pytest.raises(UnknownOperation):
            engine.request_approval(key)
    assert engine.status(key) == status
    assert len(world.written) == world.count("write") == (not changed)

    world.fail.clear()
    world.hooks.clear()
    world.playlists = Playlist("P1", "Road", ("OLD1", "OLD2"))
    assert run(world, engine=engine).state is State.EXECUTED  # the lock is free


@pytest.mark.parametrize(
    "given, reported, state",
    [
        (["added", "added"], ["added", "added"], State.EXECUTED),
        (["not_found", "added"], ["not_found", "added"], State.PARTIAL),
        (["failed", "already_present"], ["failed", "already_present"], State.FAILED),
        (["unknown", "failed"], ["unknown", "failed"], State.PARTIAL),
        ([OSError(PRIVATE), "added"], ["unknown", "added"], State.PARTIAL),
        ([None, "failed"], ["unknown", "failed"], State.PARTIAL),
        (["created", "not_attempted"], ["unknown", "unknown"], State.PARTIAL),
    ],
)
def test_the_result_of_each_track(
    world: World, given: list[Any], reported: list[str], state: State
) -> None:
    world.outcomes = [Outcome(each) if isinstance(each, str) else each for each in given]
    status = run(world, add(1, 2))
    assert status.state is state
    assert status.results == (("T1", Outcome(reported[0])), ("T2", Outcome(reported[1])))
    assert len(world.written) == 2  # each one once, whatever came out
    assert world.finished_as == [status]
    assert "Nothing has changed" not in status.text and PRIVATE not in status.text


@pytest.mark.parametrize("given", [OSError(PRIVATE), Outcome.ADDED, "created"])
def test_a_playlist_that_may_exist_is_not_created_again(world: World, given: Any) -> None:
    world.outcomes = [given]
    status = run(world, CREATE)
    assert (status.state, status.results) == (State.PARTIAL, ((None, Outcome.UNKNOWN),))
    assert len(world.written) == 1


def test_a_write_that_ends_the_thread_is_unknown(world: World) -> None:
    class Killed(BaseException):
        pass

    world.fail["write"] = Killed()  # type: ignore[assignment]
    status = run(world, add(1, 2))
    assert status.state is State.PARTIAL
    assert [outcome.value for _, outcome in status.results] == ["unknown", "not_attempted"]
    del world.fail["write"]
    assert run(world).state is State.EXECUTED  # the lock is free again


def test_an_unforeseen_error_is_a_refusal(world: World) -> None:
    world.clock.wait = None  # type: ignore[assignment, method-assign]
    engine = world.engine()
    with pytest.raises(TypeError):  # of the caller, which waits on the same clock
        run(world, engine=engine)
    [job] = engine._jobs.values()
    for thread in threading.enumerate():
        if thread.name == "confirmation":
            thread.join(_LONG)
    assert_nothing_written(world, job.status(), State.REFUSED, "window_error")


def test_a_long_execution_stops_before_the_next_track(world: World) -> None:
    world.hooks["write"] = lambda: setattr(world.clock, "time", world.clock.time + 150)
    status = run(world, add(1, 2, 3))
    assert status.state is State.PARTIAL and len(world.written) == 2
    assert status.results[2] == ("T3", Outcome.NOT_ATTEMPTED)


# --------------------------------------------- AC5: at the same time, and after a stop


def test_many_requests_for_one_operation_share_its_window(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    results: list[Status] = []
    joined: set[int] = set()
    everyone = threading.Event()
    usual = world.clock.wait

    def wait(news: threading.Condition, seconds: float) -> None:
        if threading.current_thread().name != "confirmation":
            joined.add(threading.get_ident())
            if len(joined) == 8:
                everyone.set()
        usual(news, seconds)

    world.clock.wait = wait  # type: ignore[method-assign]
    # A request that comes after the end is another case: the ID is used up by then.
    world.hooks["open"] = lambda: None if everyone.wait(_LONG) else pytest.fail("not joined")

    def ask() -> None:
        results.append(finish(engine, key))

    threads = [threading.Thread(target=ask, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_LONG)
    assert len(results) == 8 and len(set(results)) == 1
    assert results[0].state is State.EXECUTED
    assert world.count("open") == len(world.written) == 1


@pytest.mark.parametrize("same_engine", [True, False])
@pytest.mark.parametrize("event", ["open", "write"])
def test_one_window_or_write_at_a_time(world: World, same_engine: bool, event: str) -> None:
    first = world.engine()
    other = World(world.folder, world.clock)
    second = first if same_engine else other.engine()
    winner, loser = first.prepare(add(1)).operation_id, second.prepare(add(2)).operation_id
    reached, go = holding(world, event)
    with beside(lambda: finish(first, winner)) as results:
        assert reached.wait(_LONG)
        busy = second.request_approval(loser)
        assert (busy.state, busy.notice) == (State.PREPARED, "busy")
        assert busy.text == "Another change is waiting or running. Nothing has changed."
        go.set()
    assert results[0].state is State.EXECUTED
    assert [item.id for _, item in world.written if item] == ["T1"]
    # Not queued, and still usable.
    assert second.status(loser).state is State.PREPARED and other.events == []
    world.hooks.clear()
    assert finish(second, loser).state is State.EXECUTED


@pytest.mark.parametrize("unsure", [False, OSError(PRIVATE), None])
@pytest.mark.parametrize("same_engine", [True, False])
def test_the_lock_stays_until_every_program_is_gone(
    world: World, monkeypatch: pytest.MonkeyPatch, same_engine: bool, unsure: Any
) -> None:
    """The caller gets its result at once. The next window has to wait, in every server."""
    usual = world.clock.wait

    def wait(news: threading.Condition, seconds: float) -> None:
        """Keep the time while the engine waits for the program, or previews get too old."""
        if world.finished_as and world.is_settled is not True:
            news.wait(0.001)
        else:
            usual(news, seconds)

    monkeypatch.setattr(world.clock, "wait", wait)
    world.is_settled = unsure
    world.outcomes = [OSError(PRIVATE)]
    first, other = world.engine(), World(world.folder)
    second = first if same_engine else other.engine()
    try:
        status = run(world, add(1), first)
        assert status.results == (("T1", Outcome.UNKNOWN),)
        assert run(other, add(2), second).notice == "busy"
        first.close()  # does not wait for the program, and does not free the lock either
        assert run(other, add(2), other.engine()).notice == "busy"
        assert len(world.written) == 1 and other.written == []
    finally:
        world.is_settled = True
        join_worker()
    last = World(world.folder, world.clock)
    assert run(last, add(2)).state is State.EXECUTED


def test_engines_that_start_together_have_one_winner(world: World) -> None:
    worlds = [World(world.folder, world.clock) for _ in range(4)]
    start, asked = threading.Barrier(4), threading.Semaphore(0)
    results: list[Status] = []

    def ask(each: World) -> None:
        engine = each.engine()
        key = engine.prepare(add()).operation_id
        # The winner keeps its window until every other one has its answer.
        each.hooks["open"] = lambda: [asked.acquire(timeout=_LONG) for _ in range(3)] and None
        start.wait(_LONG)
        status = finish(engine, key)
        results.append(status)
        asked.release()

    threads = [threading.Thread(target=ask, args=(each,), daemon=True) for each in worlds]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_LONG)
    assert sorted(str(status.notice) for status in results) == ["None", "busy", "busy", "busy"]
    assert sum(len(each.written) for each in worlds) == 1


@pytest.mark.parametrize("missing, state", [(4, State.EXECUTED), (5, State.REFUSED)])
def test_a_lock_file_that_others_create_at_the_same_moment(
    world: World, monkeypatch: pytest.MonkeyPatch, missing: int, state: State
) -> None:
    """macOS then reports a missing file, which is no reason to refuse for good."""
    real, tries = confirmation.paths.Folder.open_lock, []

    def open_lock(folder: Any, name: str) -> int:
        tries.append(name)
        if len(tries) <= missing:
            raise FileNotFoundError(PRIVATE)
        return real(folder, name)

    monkeypatch.setattr(confirmation.paths.Folder, "open_lock", open_lock)
    status = run(world)
    assert status.state is state and len(tries) == 5
    if state is State.REFUSED:
        assert_nothing_written(world, status, State.REFUSED, "storage")


def test_a_restart_forgets_every_id(world: World) -> None:
    engine = world.engine()
    used, unused = engine.prepare(add()).operation_id, engine.prepare(add()).operation_id
    finish(engine, used)
    again = world.engine()
    for key in (used, unused):
        with pytest.raises(UnknownOperation):
            again.request_approval(key)
    assert len(world.written) == 1
    # What stays on disk is the lock and the pause, with nothing about an operation.
    assert {path.name for path in world.folder.iterdir()} == {"confirm.lock", "pause.json"}
    assert set(pause(world)) == {"closed", "until"}
    assert (world.folder / "confirm.lock").read_bytes() == b""


def test_the_pause_grows_and_outlives_the_engine(world: World) -> None:
    world.answer = Answer(1, "", dismissed=True)
    # The count stops where the pause does.
    for closed, seconds in ((1, 60), (2, 60), (3, 600), (3, 600)):
        assert run(world).state is State.REJECTED
        assert pause(world) == {"closed": closed, "until": world.clock.now() + seconds}
        world.clock.time += seconds - 1
        engine = world.engine()  # a new server
        key = engine.prepare(add()).operation_id
        paused = engine.request_approval(key)
        assert (paused.state, paused.notice) == (State.PREPARED, "paused")
        assert paused.text == confirmation._NOTICES["paused"]
        assert not any(character.isdigit() for character in paused.text)
        world.clock.time += 1
    assert world.count("open") == 4
    world.answer = APPROVED
    assert finish(engine, key).state is State.EXECUTED
    assert pause(world)["closed"] == 0


def test_a_cancelled_window_costs_a_pause(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    world.hooks["poll"] = lambda: engine.cancel(key) and None
    assert_nothing_written(world, finish(engine, key), State.CANCELLED)
    assert run(world).notice == "paused"


def test_a_killed_server_leaves_its_pause(world: World) -> None:
    """While the window is open, the record already counts it as not approved."""
    seen: list[dict[str, Any]] = []
    world.hooks["open"] = lambda: seen.append(pause(world))
    started = world.clock.now()
    run(world)
    assert seen == [{"closed": 1, "until": started + 125 + 60}]


def test_the_system_frees_the_lock_of_a_killed_process(world: World) -> None:
    """With a real process: a stop of the engine can't show this."""
    holder = (
        "import sys; from pathlib import Path; from applemusic_mcp import confirmation as c;"
        "e = c.Engine(channel=None, checks=None, clock=None, library=None, writer=None,"
        " audit=None, folder=Path(sys.argv[1])); e._take_lock(); print('held', flush=True);"
        "sys.stdin.read()"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", holder, str(world.folder)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == b"held"
        assert run(world).notice == "busy"
    finally:
        process.kill()
        process.communicate(timeout=_LONG)
    assert run(world).state is State.EXECUTED


@pytest.mark.parametrize(
    "record",
    [
        b"",
        b"{",
        b"\xff",
        b"[]",
        b"{}",
        b'{"closed": 1}',
        b'{"closed": true, "until": 0}',
        b'{"closed": -1, "until": 0}',
        b'{"closed": 1, "until": "0"}',
        b'{"closed": 1, "until": NaN}',
        b'{"closed": 1, "until": Infinity}',
        b'{"closed": 1, "until": 1' + b"0" * 400 + b"}",
        b'{"closed": ' + b"9" * 4300 + b', "until": 1000000}',  # one more could not be written
        b'{"closed": 1, "until": 1000000}' + b" " * 1024,
    ],
)
def test_a_pause_that_cannot_be_understood_is_the_longest(world: World, record: bytes) -> None:
    world.folder.mkdir(mode=0o700)
    (world.folder / "pause.json").write_bytes(record)
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    assert engine.request_approval(key).notice == "paused"
    assert pause(world) == {"closed": 3, "until": world.clock.now() + 600}
    world.clock.time += 600
    assert finish(engine, key).state is State.EXECUTED


@pytest.mark.parametrize(
    "distance, closed",
    [(-3601, 1), (-3600, 3), (0, 3), (726, 1)],  # the last one: before a restart of the Mac
)
def test_which_pause_still_counts(world: World, distance: int, closed: int) -> None:
    world.folder.mkdir(mode=0o700)
    record = {"closed": 3, "until": world.clock.now() + distance}
    (world.folder / "pause.json").write_text(json.dumps(record))
    world.answer = Answer(1, "", dismissed=True)
    assert run(world).state is State.REJECTED
    assert pause(world)["closed"] == closed


@pytest.mark.parametrize("closed", [4, 10**18, 10**900], ids=["4", "10^18", "10^900"])
def test_a_large_count_is_the_longest_pause_and_no_more(world: World, closed: int) -> None:
    """A record of an earlier version, or one that somebody changed."""
    world.folder.mkdir(mode=0o700)
    record = {"closed": closed, "until": world.clock.now()}
    (world.folder / "pause.json").write_text(json.dumps(record))
    seen: list[dict[str, Any]] = []
    world.hooks["open"] = lambda: seen.append(pause(world))
    world.answer = Answer(1, "", dismissed=True)
    started = world.clock.now()
    assert run(world).state is State.REJECTED
    assert seen == [{"closed": 3, "until": started + 125 + 600}]
    assert pause(world) == {"closed": 3, "until": world.clock.now() + 600}


def test_the_longest_possible_pause_still_counts(world: World) -> None:
    world.folder.mkdir(mode=0o700)
    record = {"closed": 3, "until": world.clock.now() + 725}
    (world.folder / "pause.json").write_text(json.dumps(record))
    assert run(world).notice == "paused"


def _linked_folder(world: World) -> None:
    target = world.folder.with_name("target")
    target.mkdir()
    world.folder.symlink_to(target)


def _linked(name: str) -> Callable[[World], None]:
    def prepare(world: World) -> None:
        world.folder.mkdir(mode=0o700)
        (world.folder.parent / "outside").write_text("unchanged")
        (world.folder / name).symlink_to(world.folder.parent / "outside")

    return prepare


def _file_in_the_way(world: World) -> None:
    world.folder.write_text("no folder")


@pytest.mark.parametrize(
    "prepare", [_linked_folder, _linked("confirm.lock"), _linked("pause.json"), _file_in_the_way]
)
def test_an_unsafe_private_folder(world: World, prepare: Callable[[World], None]) -> None:
    prepare(world)
    assert_nothing_written(world, run(world), State.REFUSED, "storage")
    assert world.count("open") == 0
    outside = world.folder.parent / "outside"
    assert not outside.exists() or outside.read_text() == "unchanged"


def test_a_lock_that_fails_is_not_taken_for_a_busy_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        LOCK_EX = LOCK_NB = 0

        @staticmethod
        def flock(*_: Any) -> None:
            raise OSError(PRIVATE)

    monkeypatch.setattr(confirmation, "fcntl", Broken)
    assert_nothing_written(world, run(world), State.REFUSED, "storage")


@pytest.mark.parametrize("failing, opened", [(1, 0), (2, 1)])
def test_a_pause_that_cannot_be_saved(
    world: World, monkeypatch: pytest.MonkeyPatch, failing: int, opened: int
) -> None:
    """Before the window there is none. After an approval nothing is written."""
    writes: list[str] = []
    real = confirmation.paths.Folder.write

    def write(folder: Any, name: str, data: Union[str, bytes]) -> None:
        writes.append(name)
        if len(writes) >= failing:
            raise OSError(PRIVATE)
        real(folder, name, data)

    monkeypatch.setattr(confirmation.paths.Folder, "write", write)
    assert_nothing_written(world, run(world), State.REFUSED, "storage")
    assert world.count("open") == opened


def test_a_refused_window_keeps_the_longer_pause(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = world.clock.now()
    world.answer = Answer(1, "", dismissed=True)

    def broken(*_: Any) -> None:
        raise OSError(PRIVATE)

    world.hooks["open"] = lambda: monkeypatch.setattr(confirmation.paths.Folder, "write", broken)
    assert_nothing_written(world, run(world), State.REJECTED)
    assert pause(world) == {"closed": 1, "until": started + 185}


@pytest.mark.parametrize("error", [RuntimeError(PRIVATE), KeyboardInterrupt()])
def test_a_thread_that_cannot_start_frees_the_lock(
    world: World, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    def broken(_: threading.Thread) -> None:
        raise error

    engine = world.engine()
    key = engine.prepare(add()).operation_id
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", broken)
        if isinstance(error, RuntimeError):
            assert_nothing_written(
                world, engine.request_approval(key), State.REFUSED, "window_error"
            )
        else:
            with pytest.raises(KeyboardInterrupt):
                engine.request_approval(key)
    assert run(world).state is State.EXECUTED


def test_an_interruption_after_the_start_leaves_the_lock_to_the_thread(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = threading.Thread.start

    def interrupted(thread: threading.Thread) -> None:
        real(thread)
        raise KeyboardInterrupt

    engine = world.engine()
    key = engine.prepare(add()).operation_id
    opened, go = holding(world, "open")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", interrupted)
            with pytest.raises(KeyboardInterrupt):
                engine.request_approval(key)
        assert opened.wait(_LONG)
        other = World(world.folder, world.clock)
        assert run(other).notice == "busy"  # the window is open, so the lock is taken
    finally:
        go.set()
        join_worker()
    status = engine._jobs[key].status()  # without a wait, should it not have ended
    assert status.state is State.EXECUTED and len(world.written) == 1
    assert run(world, engine=engine).state is State.EXECUTED


def test_a_thread_that_runs_too_late_does_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller was interrupted, and had to take the thread for one that never runs."""
    started: list[threading.Thread] = []

    def interrupted(thread: threading.Thread) -> None:
        started.append(thread)
        raise KeyboardInterrupt

    engine = world.engine()
    key = engine.prepare(add()).operation_id
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", interrupted)
        with pytest.raises(KeyboardInterrupt):
            engine.request_approval(key)
    status = engine._jobs[key].status()
    assert_nothing_written(world, status, State.REFUSED, "window_error")

    started[0].start()
    join_worker()
    assert world.events == [] and engine._jobs[key].status() == status
    assert run(world, engine=engine).state is State.EXECUTED


# --------------------------------------------------- limits of the calls and of the memory


def test_a_request_answers_before_the_person_does(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    world.after = 100.0
    reached, go = threading.Event(), threading.Event()

    def hold() -> None:  # the window stays open for as long as the request waits
        if world.clock.now() - world.opened_at >= 45:
            reached.set()
            assert go.wait(_LONG)

    world.hooks["poll"] = hold
    status = engine.request_approval(key)
    assert reached.wait(_LONG)
    assert status.state is State.AWAITING_USER and status.text == (
        "Waiting for the person at the Mac. Nothing has changed. "
        "The answer belongs to that person."
    )
    # Asking about it waits for 30 seconds at most.
    with beside(lambda: engine.status(key)) as results:
        let_time_pass(world, results)
    assert results[0].state is State.AWAITING_USER
    world.clock.time = world.opened_at + 50
    go.set()
    assert finish(engine, key).state is State.EXECUTED


def test_status_returns_when_the_write_begins(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add()).operation_id
    looked, answer = holding(world, "poll")
    writing, end = holding(world, "write")
    with beside(lambda: finish(engine, key)) as results:
        assert looked.wait(_LONG)
        with beside(lambda: engine.status(key)) as seen:
            answer.set()
            assert writing.wait(_LONG)
            let_time_pass(world, seen)
        assert seen[0].state is State.EXECUTING
        assert seen[0].text == "Approved. The change is being made."
        assert seen[0].results == (("T1", Outcome.UNKNOWN),)  # not yet known
        end.set()
    assert results[0].state is State.EXECUTED


def test_five_operations_at_most(world: World) -> None:
    engine = world.engine()
    keys = [engine.prepare(add()).operation_id for _ in range(5)]
    assert len(set(keys)) == 5
    with pytest.raises(NotPrepared, match="full"):
        engine.prepare(add())
    engine.cancel(keys[0])
    engine.prepare(add())
    world.clock.time += 601  # old previews make room
    engine.prepare(add())


def test_twenty_reports_for_one_hour(world: World) -> None:
    engine = world.engine()
    keys = []
    for _ in range(21):
        keys.append(engine.prepare(add()).operation_id)
        world.clock.time += 1
        engine.cancel(keys[-1])
    with pytest.raises(UnknownOperation):
        engine.status(keys[0])
    assert engine.status(keys[1]).state is State.CANCELLED
    world.clock.time += 3600
    assert engine.status(keys[-1]).state is State.CANCELLED
    world.clock.time += 1
    with pytest.raises(UnknownOperation):
        engine.status(keys[-1])


def test_closing_the_engine_closes_the_window(world: World) -> None:
    engine = world.engine()
    key, waiting = engine.prepare(add()).operation_id, engine.prepare(add()).operation_id
    world.after = 100.0
    opened, go = holding(world, "open")
    with beside(lambda: finish(engine, key)) as results:
        assert opened.wait(_LONG)
        go.set()
        engine.close()
    assert_nothing_written(world, results[0], State.CANCELLED)
    assert engine.status(waiting).state is State.CANCELLED
    assert world.count("close") == 1
    with pytest.raises(NotPrepared, match="closed"):
        engine.prepare(add())


def test_closing_the_engine_waits_a_few_seconds_for_a_write(world: World) -> None:
    engine = world.engine()
    key = engine.prepare(add(1, 2)).operation_id
    writing, end = holding(world, "write")
    with beside(lambda: finish(engine, key)) as results:
        assert writing.wait(_LONG)
        before = world.clock.now()
        with beside(engine.close) as closed:
            let_time_pass(world, closed)
        assert world.clock.now() >= before + 5
        end.set()
    assert results[0].state is State.PARTIAL and len(world.written) == 1


# ------------------------------------------------------------- what leads to it


def _imports(tree: ast.AST) -> set[str]:
    """The last part of every name that the code imports."""
    found = set()
    for node in ast.walk(tree):
        names = [alias.name for alias in getattr(node, "names", []) if hasattr(alias, "name")]
        names.append(getattr(node, "module", None) or "")
        found |= {name.split(".")[-1] for name in names}
    return found


def test_only_the_confirmed_writes_use_the_engine() -> None:
    """In ``server`` and ``cli`` the import stands inside the code that the option starts."""
    package = Path(confirmation.__file__).parent
    engine, users = {"confirmation", "confirm_dialog", "music_app", "playlist_changes"}, {}
    own = {f"{name}.py" for name in engine}
    for path in package.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if path.name not in own and _imports(tree) & engine:
            users[path.name] = sorted(
                getattr(node, "name", type(node).__name__)
                for node in tree.body
                if _imports(node) & engine
            )
    assert users == {
        "cli.py": ["cmd_serve"],
        # ``If`` is the block that only a type checker runs.
        "server.py": ["If", "_add_operation_tool", "_prepare_change", "_start_confirmed_writes"],
    }


def test_every_dependency_has_to_be_passed() -> None:
    with pytest.raises(TypeError, match="7 required keyword-only arguments"):
        Engine()  # type: ignore[call-arg]


def test_no_text_mentions_the_permission_or_a_way_around() -> None:
    texts = [*confirmation._TEXTS.values(), *confirmation._REASONS.values()]
    texts += [*confirmation._NOTICES.values(), confirmation.UNKNOWN_ID]
    for text in texts:
        for word in ("permission", "accessibility", "interface", "minutes", "seconds", "--"):
            assert word not in text.lower()
