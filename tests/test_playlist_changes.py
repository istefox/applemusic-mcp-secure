"""What a request for a playlist means, and how an approved change is made and read back.

Apple Music is ``FakeMusic``, with made-up data. The engine, the library and the writer are
the ones that ship.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

import pytest

from applemusic_mcp import confirm_dialog, confirmation
from applemusic_mcp.confirmation import (
    MAX_TRACKS,
    AddTracks,
    CreatePlaylist,
    Edition,
    HostState,
    Outcome,
    Playlist,
    Route,
    State,
    Status,
    Track,
)
from applemusic_mcp.playlist_changes import (
    DECLINED,
    Declined,
    Kind,
    Listed,
    MusicLibrary,
    MusicWriter,
    NotWritten,
    Preparer,
    Ready,
    Song,
)

from .test_confirmation import World, finish, nothing_left_running, track  # noqa: F401

pytestmark = pytest.mark.skipif(confirmation.fcntl is None, reason="the lock needs fcntl")


class FakeMusic:
    """A library and a catalog in memory. It records every read and every write."""

    def __init__(self) -> None:
        self.lists = [
            Listed("P1", "Road", Kind.NORMAL, True, 2, ""),
            Listed("P2", "Twice", Kind.NORMAL, True, 0, ""),
            Listed("P3", "Twice", Kind.NORMAL, True, 0, ""),
            Listed("P4", "Smart one", Kind.SMART, True, 0, ""),
            Listed("P5", "Library", Kind.BUILT_IN, True, 0, ""),
            Listed("P6", "Editorial", Kind.APPLE_MUSIC, True, 0, ""),
            Listed("P7", "Locked", Kind.NORMAL, False, 0, ""),
        ]
        self.held: dict[str, list[str]] = {each.id: [] for each in self.lists}
        self.held["P1"] = ["OLD1", "OLD2"]
        known = ["OLD1", "OLD2", *(f"T{n}" for n in range(1, 31))]
        self.songs = {
            each: Song(each, f"Song {each.lstrip('TOLD')}", "Artist", "Album", True)
            for each in known
        }
        for n in (1, 2):  # in the catalog only
            self.songs[f"90{n}"] = Song(f"90{n}", f"Far {n}", "Artist", "Album", False)
        self.reads: list[str] = []
        self.writes: list[tuple[str, ...]] = []
        self.before_write: Callable[[], None] = lambda: None
        self.before_read: Callable[[str], None] = lambda what: None
        # One for each write. None works, "lost" does nothing and says nothing, and
        # ("done", error) works and then fails. An error alone has no effect.
        self.faults: list[Any] = []

    def _read(self, what: str) -> None:
        self.reads.append(what)
        self.before_read(what)

    def playlists(self) -> Sequence[Listed]:
        self._read("playlists")
        return list(self.lists)

    def track_ids(self, playlist_id: str) -> Sequence[str]:
        self._read("track_ids")
        return list(self.held[playlist_id])

    def song(self, song_id: str) -> Optional[Song]:
        self._read("song")
        return self.songs.get(song_id)

    def settled(self) -> bool:
        return True

    def _write(self, start: Any, *what: str) -> Any:
        with start:
            self.writes.append(what)
        self.before_write()
        fault = self.faults.pop(0) if self.faults else None
        if isinstance(fault, Exception):
            raise fault
        return fault

    def create(self, name: str, description: str, start: Any) -> str:
        fault = self._write(start, "create", name, description)
        if fault != "lost":
            self.lists.append(Listed("NEW", name, Kind.NORMAL, True, 0, description))
            self.held["NEW"] = []
        if isinstance(fault, tuple):
            raise fault[1]
        return "NEW"

    def add(self, playlist_id: str, song_id: str, start: Any) -> None:
        fault = self._write(start, "add", playlist_id, song_id)
        if fault != "lost":
            self.held[playlist_id].append(self.songs[song_id].id)
        if isinstance(fault, tuple):
            raise fault[1]


@pytest.fixture
def music() -> FakeMusic:
    return FakeMusic()


@pytest.fixture
def world(tmp_path: Path, music: FakeMusic) -> World:
    made = World(Path(os.path.realpath(tmp_path)) / "confirm")
    made.connect(music)
    return made


def want(action: str = "add", **options: Any) -> dict[str, Any]:
    usual = {"playlist": "P1", "track": "T1"} if action == "add" else {"name": "New list"}
    return {"action": action, **usual, **options}


def prepare(world: World, **options: Any) -> Ready:
    return Preparer(world.music, world.engine()).prepare(want(**options))


def declined(world: World, **options: Any) -> Declined:
    """Ask for something that can't be prepared, and check that nothing was written."""
    with pytest.raises(Declined) as no:
        prepare(world, **options)
    assert world.music.writes == [] and world.shown == []
    assert no.value.text == DECLINED[no.value.code] and "Nothing was changed." in no.value.text
    return no.value


def approve(world: World, **options: Any) -> Status:
    engine = world.engine()
    ready = Preparer(world.music, engine).prepare(want(**options))
    assert world.music.writes == [] and ready.operation_id
    return finish(engine, ready.operation_id)


def adding(*tracks: Track) -> AddTracks:
    return AddTracks(Playlist("P1", "Road", ("OLD1", "OLD2")), tracks, Route.MUSIC_APP)


def outcomes(status: Status) -> list[Outcome]:
    return [outcome for _, outcome in status.results]


# ------------------------------------------------------------------ which playlist


@pytest.mark.parametrize("name", ["Twice", "twice", " Twice "])
def test_a_name_that_two_playlists_have_stops(world: World, name: str) -> None:
    no = declined(world, playlist=name)
    assert no.code == "playlist_ambiguous" and [row["id"] for row in no.rows] == ["P2", "P3"]


@pytest.mark.parametrize("wanted", ["P1", "Road", "ROAD"])
def test_one_playlist_is_found(world: World, wanted: str) -> None:
    operation = prepare(world, playlist=wanted).operation
    assert isinstance(operation, AddTracks)
    assert operation.playlist == Playlist("P1", "Road", ("OLD1", "OLD2"))


@pytest.mark.parametrize("wanted", ["P2", "P3"])
def test_the_id_settles_which_one(world: World, music: FakeMusic, wanted: str) -> None:
    assert approve(world, playlist=wanted).state is State.EXECUTED
    assert music.writes == [("add", wanted, "T1")]
    assert music.held[wanted] == ["T1"]


@pytest.mark.parametrize("wanted", ["P4", "P5", "P6", "P7", "Smart one"])
def test_only_a_normal_playlist_gets_tracks(world: World, wanted: str) -> None:
    assert declined(world, playlist=wanted).code == "playlist_not_editable"


@pytest.mark.parametrize("wanted", ["P99", "Roa", "Road trip", "\u200b"])
def test_no_near_name_is_taken(world: World, wanted: str) -> None:
    assert declined(world, playlist=wanted).code == "playlist_missing"


def test_an_id_that_stands_for_two_playlists_is_an_error(world: World, music: FakeMusic) -> None:
    music.lists.append(replace(music.lists[0], name="Other"))
    with pytest.raises(LookupError):
        prepare(world)
    assert music.writes == []


def test_a_playlist_without_a_plain_id_is_refused(world: World, music: FakeMusic) -> None:
    music.lists[0] = replace(music.lists[0], id="P 1")
    assert declined(world, playlist="Road").code == "playlist_not_editable"


# -------------------------------------------------------------------- which tracks


@pytest.mark.parametrize(
    "options, code",
    [
        ({"playlist": ""}, "invalid_request"),
        ({"track": ""}, "invalid_request"),
        ({"track": " , "}, "invalid_request"),
        ({"track": "Song 1"}, "invalid_request"),
        ({"track": "T1\nT2"}, "invalid_request"),
        ({"track": "-T1"}, "invalid_request"),
        ({"track": "x" * 65}, "invalid_request"),
        ({"track": "T1,T99"}, "track_missing"),
        ({"track": "OLD1,OLD2"}, "nothing_to_add"),
        ({"track": ",".join(f"T{n}" for n in range(1, MAX_TRACKS + 2))}, "too_many"),
    ],
)
def test_a_request_that_is_not_prepared(world: World, options: dict[str, Any], code: str) -> None:
    assert declined(world, **options).code == code


def test_the_most_tracks(world: World, music: FakeMusic) -> None:
    ids = [f"T{n}" for n in range(1, MAX_TRACKS + 1)]
    assert approve(world, track=",".join(ids)).state is State.EXECUTED
    assert music.held["P1"] == ["OLD1", "OLD2", *ids]


@pytest.mark.parametrize("action", ["add", "create"])
def test_what_does_not_fit_in_the_window(world: World, action: str) -> None:
    world.is_fitting = False
    assert declined(world, action=action).code == "too_long"
    assert declined(world, action=action, dry_run=True).code == "too_long"


def test_what_is_there_already_is_left_out_and_shown(world: World) -> None:
    ready = prepare(world, track="T1, OLD2,T1 ,T2")
    assert [(row["id"], row.get("state")) for row in ready.rows] == [
        ("P1", None),
        ("T1", "to_add"),
        ("T2", "to_add"),
        ("OLD2", "already_present"),
    ]
    assert ready.rows[0]["track_count"] == 2


def test_two_ids_of_one_song_count_once(world: World, music: FakeMusic) -> None:
    music.songs["905"] = music.songs["T1"]
    operation = prepare(world, track="905,T1").operation
    assert isinstance(operation, AddTracks) and [each.id for each in operation.tracks] == ["T1"]


@pytest.mark.parametrize("wanted", ["T1,905", "905,T1", "T2,905,T1", "T1,905,T2"])
def test_one_answer_from_outside_is_not_hidden_by_an_equal_id(
    world: World, music: FakeMusic, wanted: str
) -> None:
    music.songs["905"] = replace(music.songs["T1"], in_library=False)
    no = declined(world, track=wanted)
    assert no.code == "not_in_library" and [row["id"] for row in no.rows] == ["T1"]


@pytest.mark.parametrize("wanted", ["T1,905", "905,T1"])
def test_two_answers_that_differ_for_one_id_are_refused(
    world: World, music: FakeMusic, wanted: str
) -> None:
    music.songs["905"] = replace(music.songs["T1"], edition=Edition.CLEAN)
    assert declined(world, track=wanted).code == "track_unclear"


def test_a_song_without_a_plain_id_is_refused(world: World, music: FakeMusic) -> None:
    music.songs["T1"] = replace(music.songs["T1"], id="")
    assert declined(world).code == "track_unclear"


# ------------------------------------------------------- nothing enters the library


@pytest.mark.parametrize("auto_add", [None, False, True])
@pytest.mark.parametrize("wanted", ["901", "T1,901,T2", "901,T1", "OLD1,901"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_one_track_from_outside_refuses_the_whole_request(
    world: World, wanted: str, auto_add: Optional[bool], dry_run: bool
) -> None:
    no = declined(world, track=wanted, auto_add=auto_add, dry_run=dry_run)
    assert no.code == "not_in_library"
    assert [(row["id"], row["state"]) for row in no.rows] == [("901", "not_in_library")]
    # Nothing is asked and nothing else is tried: these are all the calls that were made.
    assert set(world.music.reads) == {"playlists", "track_ids", "song"}
    assert world.events == [] and not world.folder.exists()


def test_every_track_from_outside_is_named(world: World) -> None:
    assert [row["id"] for row in declined(world, track="902,T1,901").rows] == ["902", "901"]


@pytest.mark.parametrize("changes", [{"route": Route.OFFICIAL_API}, {}])
def test_the_writer_makes_no_addition_to_the_library(
    music: FakeMusic, changes: dict[str, Any]
) -> None:
    """Also if a record that asks for one got past the preparation."""
    for item in (track(1, enters_library=True), track(1, id="901", title="Far 1")):
        operation = replace(adding(item), **changes)
        assert MusicWriter(music).add(operation, item, nullcontext()) is Outcome.FAILED
    operation = replace(adding(track(1)), route=Route.OFFICIAL_API)
    assert MusicWriter(music).add(operation, track(1), nullcontext()) is Outcome.FAILED
    assert music.writes == []


def test_a_track_that_left_the_library_is_not_written(world: World, music: FakeMusic) -> None:
    def leave() -> None:
        music.songs["T1"] = replace(music.songs["T1"], in_library=False)

    world.hooks["open"] = leave
    assert outcomes(approve(world)) == [Outcome.FAILED] and music.writes == []


# --------------------------------------------------------------------- the editions


def _rows(operation: AddTracks) -> list[str]:
    lines = confirm_dialog.window_text(operation, HostState.ABSENT).split("\n")
    return [line for line in lines if line[:1].isdigit() and ". " in line[:4]]


@pytest.mark.parametrize(
    "first, second, marks",
    [
        (Edition.EXPLICIT, Edition.CLEAN, ("[explicit] ", "[clean] ")),
        (Edition.EXPLICIT, None, ("[ID T1] [explicit] ", "[ID T2] ")),
        (Edition.CLEAN, Edition.CLEAN, ("[ID T1] [clean] ", "[ID T2] [clean] ")),
        (None, None, ("[ID T1] ", "[ID T2] ")),
    ],
)
def test_two_editions_never_look_the_same(first: Any, second: Any, marks: Any) -> None:
    same = adding(track(1, title="One", edition=first), track(2, title="One", edition=second))
    rows = [row.split('"')[0] for row in _rows(same)]
    for row, number, mark in zip(rows, "12", marks):
        assert sorted(row.split()) == sorted(f"{number}. {mark}".split())
    assert len({row[2:] for row in _rows(same)}) == 2


@pytest.mark.parametrize(
    "second, with_id", [(Edition.CLEAN, False), (Edition.EXPLICIT, True), (None, True)]
)
def test_long_titles_that_look_the_same_once_shortened(second: Any, with_id: bool) -> None:
    titles = [f"{'x' * 150}{middle}{'x' * 150}" for middle in "ab"]
    rows = _rows(
        adding(
            track(1, title=titles[0], edition=Edition.EXPLICIT),
            track(2, title=titles[1], edition=second),
        )
    )
    assert all("[shortened]" in row for row in rows)
    assert ["[ID T1]" in rows[0], "[ID T2]" in rows[1]] == [with_id, with_id]
    assert rows[0][2:] != rows[1][2:]


def test_a_known_edition_is_always_shown(world: World, music: FakeMusic) -> None:
    music.songs["T1"] = replace(music.songs["T1"], edition=Edition.EXPLICIT)
    ready = prepare(world, track="T1,T2")
    assert [row["edition"] for row in ready.rows[1:]] == ["explicit", None]
    assert isinstance(ready.operation, AddTracks)
    first, second = _rows(ready.operation)
    assert first.startswith("1. [explicit] ") and "[" not in second


def test_another_edition_after_the_preview_is_not_written(world: World, music: FakeMusic) -> None:
    def change() -> None:
        music.songs["T1"] = replace(music.songs["T1"], edition=Edition.CLEAN)

    world.hooks["open"] = change
    assert outcomes(approve(world)) == [Outcome.FAILED] and music.writes == []


# ---------------------------------------------------------------------- a new playlist


@pytest.mark.parametrize("name", ["Road", "road", "Smart one", "Twice", "Ro\u200bad"])
def test_a_taken_name_stops_a_new_playlist(world: World, name: str) -> None:
    no = declined(world, action="create", name=name)
    assert no.code == "name_taken" and no.rows


LOOK_ALIKES = ["Road's", "Road\u2019s", "road\u02bcs", "Roa\u200dd's", "Road's\ufe0f"]


@pytest.mark.parametrize("there", LOOK_ALIKES)
@pytest.mark.parametrize("name", LOOK_ALIKES)
def test_names_are_compared_as_the_adr_says(
    world: World, music: FakeMusic, there: str, name: str
) -> None:
    music.lists.append(Listed("P9", there, Kind.NORMAL, True, 0))
    no = declined(world, action="create", name=name)
    assert no.code == "name_taken" and [row["id"] for row in no.rows] == ["P9"]
    music.lists.append(Listed("P10", "Road`s", Kind.NORMAL, True, 0))
    assert declined(world, playlist=name).code == "playlist_ambiguous"


def test_a_look_alike_name_taken_while_the_window_is_open(world: World, music: FakeMusic) -> None:
    taken = Listed("P9", "Road\u2019s", Kind.NORMAL, True, 0)
    world.hooks["open"] = lambda: music.lists.append(taken)
    status = approve(world, action="create", name="Road's")
    assert (status.state, status.reason) == (State.REFUSED, "changed") and music.writes == []


@pytest.mark.parametrize(
    "options, code",
    [
        ({"name": ""}, "invalid_request"),
        ({"name": "\u200b "}, "invalid_request"),
        ({"description": "\u3164"}, "invalid_request"),
        ({"name": "x" * 81}, "too_long"),
        ({"description": "x" * 201}, "too_long"),
    ],
)
def test_a_new_playlist_that_is_not_prepared(
    world: World, options: dict[str, Any], code: str
) -> None:
    assert declined(world, action="create", **options).code == code


def test_a_new_playlist_is_written_as_shown(world: World, music: FakeMusic) -> None:
    ready = prepare(world, action="create", name=" New\nlist ", description="For\tyou")
    assert ready.operation == CreatePlaylist("New list", "For you", 0)
    assert "id" not in ready.rows[0]
    status = approve(world, action="create", name=" New\nlist ", description="For\tyou")
    assert status.state is State.EXECUTED and outcomes(status) == [Outcome.CREATED]
    assert music.writes == [("create", "New list", "For you")]


def test_a_name_taken_while_the_window_is_open(world: World, music: FakeMusic) -> None:
    taken = Listed("P9", "New list", Kind.NORMAL, True, 0)
    world.hooks["open"] = lambda: music.lists.append(taken)
    status = approve(world, action="create")
    assert (status.state, status.reason) == (State.REFUSED, "changed") and music.writes == []


CREATE = CreatePlaylist("New list", "", 0)


@pytest.mark.parametrize(
    "fault, expected",
    [
        (None, Outcome.CREATED),
        ("lost", Outcome.UNKNOWN),
        (NotWritten(), Outcome.FAILED),
        (TimeoutError(), Outcome.UNKNOWN),
        (("done", TimeoutError()), Outcome.UNKNOWN),
        (("done", NotWritten()), Outcome.UNKNOWN),
    ],
)
def test_a_new_playlist_is_read_back(music: FakeMusic, fault: Any, expected: Outcome) -> None:
    music.faults = [fault]
    assert MusicWriter(music).create(CREATE, nullcontext()) is expected and len(music.writes) == 1


def test_no_new_playlist_if_the_name_is_taken_or_unread(music: FakeMusic) -> None:
    assert MusicWriter(music).create(replace(CREATE, name="Road"), nullcontext()) is Outcome.FAILED

    def fail(what: str) -> None:
        raise OSError

    music.before_read = fail
    assert MusicWriter(music).create(CREATE, nullcontext()) is Outcome.FAILED and music.writes == []


def test_a_new_playlist_that_can_not_be_read_is_unknown(music: FakeMusic) -> None:
    def fail(what: str) -> None:
        if music.writes:
            raise OSError

    music.before_read = fail
    assert MusicWriter(music).create(CREATE, nullcontext()) is Outcome.UNKNOWN


# ------------------------------------------------------------------ what came of it


def test_what_is_written_is_what_was_shown(world: World, music: FakeMusic) -> None:
    status = approve(world, track="T3,T1,T2")
    assert status.state is State.EXECUTED
    [shown] = world.shown
    assert isinstance(shown, AddTracks)
    assert [what for _, _, what in music.writes] == [each.id for each in shown.tracks]
    assert music.held["P1"] == ["OLD1", "OLD2", "T3", "T1", "T2"]


@pytest.mark.parametrize(
    "fault, second, left",
    [
        (NotWritten(), Outcome.FAILED, ["T2"]),
        (TimeoutError(), Outcome.UNKNOWN, ["T2"]),
        ("lost", Outcome.UNKNOWN, ["T2"]),
        (("done", TimeoutError()), Outcome.ADDED, []),
    ],
)
def test_an_error_on_the_second_of_three(
    world: World, music: FakeMusic, fault: Any, second: Outcome, left: list[str]
) -> None:
    music.faults = [None, fault]
    status = approve(world, track="T1,T2,T3")
    assert outcomes(status) == [Outcome.ADDED, second, Outcome.ADDED]
    assert status.state is (State.PARTIAL if left else State.EXECUTED)
    assert ("A new request adds only the tracks that are missing." in status.text) == bool(left)
    # The same request again adds what is missing, and nothing twice.
    music.writes.clear()
    if left:
        assert approve(world, track="T1,T2,T3").state is State.EXECUTED
        assert [what for _, _, what in music.writes] == left
    assert declined_again(world) == "nothing_to_add"
    assert sorted(music.held["P1"]) == ["OLD1", "OLD2", "T1", "T2", "T3"]


def declined_again(world: World) -> str:
    world.music.writes.clear()
    world.shown.clear()
    return declined(world, track="T1,T2,T3").code


def test_a_track_that_shows_up_late_is_not_added_again(world: World, music: FakeMusic) -> None:
    """A delay of iCloud: the write is not seen at once, and then it is."""
    music.faults = ["lost"]
    assert outcomes(approve(world)) == [Outcome.UNKNOWN]
    music.held["P1"].append("T1")
    music.writes.clear()
    world.shown.clear()
    assert declined(world).code == "nothing_to_add"


@pytest.mark.parametrize("change", ["added", "removed", "renamed", "gone", "locked"])
def test_a_playlist_that_changed_gets_no_track(world: World, music: FakeMusic, change: str) -> None:
    def other() -> None:
        if change == "added":
            music.held["P1"].append("T20")
        elif change == "removed":
            music.held["P1"].pop()
        elif change == "renamed":
            music.lists[0] = replace(music.lists[0], name="Other")
        elif change == "gone":
            music.lists.pop(0)
        else:
            music.lists[0] = replace(music.lists[0], editable=False)

    world.hooks["open"] = other
    status = approve(world)
    assert (status.state, status.reason) == (State.REFUSED, "changed") and music.writes == []


def test_a_change_between_two_tracks_stops_the_rest(world: World, music: FakeMusic) -> None:
    def other() -> None:
        if len(music.writes) == 1:
            music.held["P1"].append("T20")

    music.before_write = other
    status = approve(world, track="T1,T2,T3")
    assert outcomes(status) == [Outcome.ADDED, Outcome.FAILED, Outcome.FAILED]
    assert len(music.writes) == 1 and "T20" in music.held["P1"]  # and nothing is removed


@pytest.mark.parametrize("at", [1, 2])
def test_an_approved_track_that_somebody_else_added_stops_the_rest(
    world: World, music: FakeMusic, at: int
) -> None:
    """T3 was going to be added, but not by now and not by this server."""

    def other(what: str) -> None:
        if what == "song" and len(music.writes) == at and "T3" not in music.held["P1"]:
            music.held["P1"].append("T3")

    music.before_read = other
    status = approve(world, track="T1,T2,T3")
    assert outcomes(status) == [
        Outcome.ADDED,
        Outcome.FAILED if at == 1 else Outcome.ADDED,
        Outcome.PRESENT,
    ]
    assert [what for _, _, what in music.writes] == ["T1", "T2"][:at]
    assert music.held["P1"].count("T3") == 1


def test_an_addition_that_was_not_confirmed_stops_the_rest_when_it_shows_up(
    world: World, music: FakeMusic
) -> None:
    music.faults = ["lost"]

    def late(what: str) -> None:
        # The second read of a song after the write is the one for T2.
        if what == "song" and len(music.writes) == 1:
            reads.append(what)
            if len(reads) == 2:
                music.held["P1"].append("T1")

    reads: list[str] = []
    music.before_read = late
    status = approve(world, track="T1,T2")
    assert outcomes(status) == [Outcome.UNKNOWN, Outcome.FAILED]
    assert [what for _, _, what in music.writes] == ["T1"]


def _after_approval(world: World, music: FakeMusic, step: Callable[[str, int], None]) -> None:
    """Call ``step`` at each read after the approval, with how often this one was made."""
    seen: list[str] = []

    def read(what: str) -> None:
        if world.count("log approval"):
            seen.append(what)
            step(what, seen.count(what))

    music.before_read = read


@pytest.mark.parametrize("seconds, state", [(60, State.EXECUTED), (61, State.EXPIRED)])
@pytest.mark.parametrize("action, slow", [("add", ("song", 1)), ("create", ("playlists", 2))])
def test_the_last_reads_count_for_the_age_of_the_approval(
    world: World, music: FakeMusic, action: str, slow: Any, seconds: int, state: State
) -> None:
    """These reads are made by the writer, after the engine has looked at the time."""

    def step(what: str, times: int) -> None:
        if (what, times) == slow:
            world.clock.time += seconds

    _after_approval(world, music, step)
    status = approve(world, action=action)
    assert status.state is state
    assert len(music.writes) == (state is State.EXECUTED)
    if state is State.EXPIRED:
        assert status.results == () and "Nothing has changed." in status.text


@pytest.mark.parametrize("earlier", [Outcome.PRESENT, Outcome.NOT_FOUND])
def test_tracks_without_a_write_do_not_end_the_age_of_the_approval(
    world: World, music: FakeMusic, earlier: Outcome
) -> None:
    held, song = music.held["P1"], music.songs["T1"]

    def step(what: str, times: int) -> None:
        if (what, times) == ("song", 1):
            if earlier is Outcome.PRESENT:
                held.append("T1")
            else:
                del music.songs["T1"]
        elif (what, times) == ("song", 2):  # as it was: only the time is in the way
            music.songs["T1"] = song
            held[:] = ["OLD1", "OLD2"]
            world.clock.time += 61

    _after_approval(world, music, step)
    assert approve(world, track="T1,T2").state is State.EXPIRED
    assert music.writes == [] and held == ["OLD1", "OLD2"]


def test_a_change_that_has_begun_goes_on_after_that_age(world: World, music: FakeMusic) -> None:
    def later() -> None:
        world.clock.time += 61

    music.before_write = later
    status = approve(world, track="T1,T2")
    assert outcomes(status) == [Outcome.ADDED, Outcome.ADDED] and len(music.writes) == 2


def test_a_new_approval_starts_from_its_own_record(music: FakeMusic) -> None:
    """The writer forgets what it added for an earlier operation, also for an equal one."""
    writer = MusicWriter(music)
    for _ in range(2):
        assert writer.add(adding(track(1)), track(1), nullcontext()) is Outcome.ADDED
        music.held["P1"].remove("T1")


def _one(music: FakeMusic) -> Outcome:
    return MusicWriter(music).add(adding(track(1)), track(1), nullcontext())


def _stand_in(music: FakeMusic) -> None:
    """From now on T1 gives another song, which looks the same."""
    music.songs["T99"] = replace(music.songs["T1"], id="T99")
    music.songs["T1"] = music.songs["T99"]


@pytest.mark.parametrize("there", [False, True])
def test_an_id_that_gives_another_song_is_not_written(
    world: World, music: FakeMusic, there: bool
) -> None:
    world.hooks["open"] = lambda: _stand_in(music)
    status = approve(world)
    assert outcomes(status) == [Outcome.FAILED] and status.state is State.FAILED
    assert music.writes == [] and music.held["P1"] == ["OLD1", "OLD2"]
    if there:  # a stand-in that is in the playlist doesn't make the approved one present
        music.held["P1"].append("T99")
        assert _one(music) is Outcome.FAILED and music.writes == []


@pytest.mark.parametrize("fault", [None, "lost", NotWritten(), TimeoutError()])
def test_an_id_that_changes_during_the_write_is_unknown(music: FakeMusic, fault: Any) -> None:
    music.faults = [fault]
    music.before_write = lambda: _stand_in(music)
    assert _one(music) is Outcome.UNKNOWN and len(music.writes) == 1


def test_a_track_that_can_not_be_found_after_the_write_is_unknown(music: FakeMusic) -> None:
    def leave(what: str) -> None:
        if music.writes:
            music.songs.pop("T1", None)

    music.before_read = leave
    assert _one(music) is Outcome.UNKNOWN


def test_a_track_that_is_gone_or_there_is_not_written(music: FakeMusic) -> None:
    music.held["P1"].append("T1")
    assert _one(music) is Outcome.PRESENT
    del music.songs["T1"]
    assert _one(music) is Outcome.NOT_FOUND and music.writes == []


@pytest.mark.parametrize("when, expected", [(0, Outcome.FAILED), (1, Outcome.UNKNOWN)])
def test_a_read_that_fails(music: FakeMusic, when: int, expected: Outcome) -> None:
    def fail(what: str) -> None:
        if len(music.writes) == when:
            raise OSError

    music.before_read = fail
    assert _one(music) is expected and len(music.writes) == when


def test_a_refusal_with_an_effect_is_not_called_a_failure(music: FakeMusic) -> None:
    music.faults = [("done", NotWritten())]
    assert _one(music) is Outcome.UNKNOWN


def test_the_library_reads_by_id_only(music: FakeMusic) -> None:
    library = MusicLibrary(music)
    assert library.playlist("P1") == Playlist("P1", "Road", ("OLD1", "OLD2"))
    for other in ("Road", "P4", "P7"):
        with pytest.raises(LookupError):
            library.playlist(other)
    assert library.same_name("Twice") == 2


# ------------------------------------------------------------------------ the preview


@pytest.mark.parametrize("action", ["add", "create"])
def test_a_preview_alone_can_not_be_approved(world: World, action: str) -> None:
    engine = world.engine()
    preparer = Preparer(world.music, engine)
    alone = preparer.prepare(want(action, dry_run=True))
    full = preparer.prepare(want(action))
    assert alone.operation == full.operation and alone.rows == full.rows
    assert alone.operation_id is None and full.operation_id
    assert alone.text != full.text
    assert world.music.writes == [] and world.events == [] and not world.folder.exists()
    for _ in range(confirmation.MAX_PREPARED - 1):  # a preview takes no place
        preparer.prepare(want(action, dry_run=True))
        preparer.prepare(want(action))
    with pytest.raises(Declined, match="full"):
        preparer.prepare(want(action))
    engine.close()
    with pytest.raises(Declined, match="closed"):
        preparer.prepare(want(action))


def test_the_preview_is_the_text_of_the_window(world: World) -> None:
    operation = prepare(world, track="T1,T2").operation
    lines = confirm_dialog.preview_lines(operation)
    window = confirm_dialog.window_text(operation, HostState.PRESENT).split("\n")
    assert [line for line in window if line in lines and line] == lines
    assert not any("Approve" in line or "can control this Mac" in line for line in lines)
    assert not any("This window" in line for line in lines)


def test_the_port_that_stands_in_refuses_everything() -> None:
    music = confirm_dialog.NoMusic()
    calls: list[Callable[[], Any]] = [
        music.playlists,
        lambda: music.track_ids("P1"),
        lambda: music.song("T1"),
        lambda: music.create("New list", "", nullcontext()),
        lambda: music.add("P1", "T1", nullcontext()),
    ]
    for call in calls:
        with pytest.raises(confirm_dialog.NotConnected):
            call()
    assert music.settled() is True
