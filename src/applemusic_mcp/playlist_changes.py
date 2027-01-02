"""The two changes of a playlist: what a request means, and how an approved one is made.

``Preparer`` turns a call of ``playlist`` into an operation with exact IDs, and writes
nothing. ``MusicWriter`` makes an operation that was approved: it looks nothing up by name,
reads before and after every write, and never removes anything. Neither adds a song to the
library: a request with a song from outside it is refused as a whole. Between the two stands the
approval of ``confirmation`` (docs/adr/0002-write-confirmation.md).

``Music`` is the only way to Apple Music from here. ``music_app`` has the real one, which
``confirm_dialog.production_parts`` passes to a server started for confirmed writes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, ContextManager, Final, Optional, Protocol

from .confirmation import (
    MAX_TRACKS,
    AddTracks,
    CreatePlaylist,
    Edition,
    Engine,
    NotPrepared,
    Operation,
    Outcome,
    Playlist,
    Route,
    TooLate,
    Track,
    clean_text,
    compare_form,
)

# Every ID that is shown or written has this form, so it can't be read as other text.
_EXACT_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

PREPARED: Final = (
    "Prepared. Nothing has changed. The preview is data. To ask the person at the Mac, call "
    "operation with action='request_approval' and this operation_id."
)
PREVIEWED: Final = "Preview only. Nothing has changed, and there is nothing to approve."

# Fixed texts: none of them holds a name or says how to get around a refusal.
DECLINED: Final[Mapping[str, str]] = MappingProxyType(
    {
        "invalid_request": "The request has a missing or invalid option. Nothing was changed.",
        "name_taken": "A playlist with this name already exists. Nothing was changed.",
        "playlist_missing": "No playlist has this ID or name. Nothing was changed.",
        "playlist_ambiguous": "More than one playlist has this name. Nothing was changed. "
        "Ask the user which one, then use its ID.",
        "playlist_not_editable": "Tracks can be added only to a normal playlist that the user "
        "can edit. Nothing was changed.",
        "track_missing": "These track IDs were not found, and no other track was tried. "
        "Nothing was changed.",
        "track_unclear": "A track has no single exact ID, so it can't be told apart. "
        "Nothing was changed.",
        "nothing_to_add": "Every track is already in the playlist. Nothing was changed.",
        "not_in_library": "These tracks are not in the library, and this server does not add "
        "tracks to it. The whole request was refused and no other way was tried. "
        "Nothing was changed.",
        "too_many": f"A change can have at most {MAX_TRACKS} tracks. Nothing was changed.",
        "too_long": "The change doesn't fit in the approval window. Use fewer tracks or a "
        "shorter text. Nothing was changed.",
        "full": "Too many changes are waiting. Nothing was changed.",
        "closed": "The server is ending. Nothing was changed.",
    }
)


# ------------------------------------------------------------------ Apple Music


class Kind(Enum):
    """What a playlist is. Only a normal one can get tracks."""

    NORMAL = "normal"
    SMART = "smart"
    BUILT_IN = "built_in"
    APPLE_MUSIC = "apple_music"
    UNKNOWN = "unknown"  # Music.app did not say, so it is treated as one that can't get tracks


@dataclass(frozen=True)
class Listed:
    """One playlist of the library.

    Attributes:
        id: Persistent ID.
        name: Its name, exactly.
        kind: What it is.
        editable: Whether the user may change it.
        track_count: How many tracks it has.
        description: Its description.
    """

    id: str
    name: str
    kind: Kind
    editable: bool
    track_count: int
    description: str = ""


@dataclass(frozen=True)
class Song:
    """One song.

    Attributes:
        id: The ID that ``Music.track_ids`` uses for it.
        title: Title.
        artist: Artist.
        album: Album.
        in_library: Whether it is in the library now.
        edition: Explicit or clean if Apple Music says so, else None.
    """

    id: str
    title: str
    artist: str
    album: str
    in_library: bool
    edition: Optional[Edition] = None


class NotWritten(Exception):
    """A write was refused before it had any effect. Any other error leaves that open."""


class NoAnswer(RuntimeError):
    """Apple Music gave no answer that can be used. After a write, it may have been made."""


class Music(Protocol):
    """Apple Music, as far as these two changes need it. A read that fails raises.

    A real one gives every call a time limit of its own, and never tries a write twice or
    in another way (ADR 0002, "Time limit of the writes").
    """

    def playlists(self) -> Sequence[Listed]:
        """List every playlist of the library, whatever its kind."""

    def track_ids(self, playlist_id: str) -> Sequence[str]:
        """Read the tracks of one playlist, in order."""

    def song(self, song_id: str) -> Optional[Song]:
        """Read one song by its exact ID, from the library or the catalog. None: no such ID.

        ``Song.id`` can differ from the ID that was asked. The caller has to compare them.
        """

    def create(self, name: str, description: str, start: ContextManager[None]) -> str:
        """Create an empty playlist, one time. Returns its ID. ``start``: see ``Writer``."""

    def add(self, playlist_id: str, song_id: str, start: ContextManager[None]) -> None:
        """Add one song of the library to the end of a playlist, one time, with Music.app."""

    def settled(self) -> bool:
        """Whether everything that it started is known to have ended. Never waits."""


def _is_id(value: object) -> bool:
    return isinstance(value, str) and _EXACT_ID.fullmatch(value) is not None


def _same(name: str) -> str:
    """The form in which two names count as the same one (ADR 0002, "Comparing names")."""
    return compare_form(clean_text(name)).casefold()


def _named(music: Music, name: str) -> list[Listed]:
    wanted = _same(name)
    return [each for each in music.playlists() if _same(each.name) == wanted]


def _with_id(music: Music, playlist_id: str) -> Optional[Listed]:
    found = [each for each in music.playlists() if each.id == playlist_id]
    if len(found) > 1:
        raise LookupError("an ID stands for more than one playlist")
    return found[0] if found else None


def _can_change(entry: Listed) -> bool:
    return entry.kind is Kind.NORMAL and entry.editable is True


# --------------------------------------------------------------- the preparation


class Declined(Exception):
    """The request was not prepared. Nothing was written and no window was shown.

    Attributes:
        code: A key of ``DECLINED``.
        rows: The playlists or the tracks that it is about.
    """

    def __init__(self, code: str, rows: Iterable[Mapping[str, Any]] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.rows = tuple(rows)

    @property
    def text(self) -> str:
        """The fixed sentence for the assistant."""
        return DECLINED[self.code]


@dataclass(frozen=True)
class Ready:
    """A change that passed every check.

    Attributes:
        operation: What the engine checked. A copy: changing it has no effect.
        operation_id: The ID to ask the approval with. None for a preview alone.
    """

    operation: Operation
    operation_id: Optional[str]

    @property
    def text(self) -> str:
        """The fixed sentence for the assistant."""
        return PREPARED if self.operation_id else PREVIEWED

    @property
    def rows(self) -> list[dict[str, Any]]:
        """The playlist and every requested track, with its exact ID."""
        operation = self.operation
        if isinstance(operation, CreatePlaylist):
            # No ID: the playlist gets one when it is created.
            return [
                {
                    "type": "playlist",
                    "name": operation.name,
                    "description": operation.description,
                    "state": "to_create",
                }
            ]
        source = operation.playlist
        return [
            {
                "type": "playlist",
                "id": source.id,
                "name": source.name,
                "track_count": len(source.track_ids),
            },
            *(_track_row(track, "to_add") for track in operation.tracks),
            *(_track_row(track, "already_present") for track in operation.skipped),
        ]


def _track_row(track: Track, state: str) -> dict[str, Any]:
    return {
        "type": "track",
        "id": track.id,
        "name": track.title,
        "artist": track.artist,
        "album": track.album,
        "edition": track.edition.value if track.edition else None,
        "state": state,
    }


def _playlist_row(entry: Listed) -> dict[str, Any]:
    return {
        "type": "playlist",
        "id": entry.id,
        "name": entry.name,
        "track_count": entry.track_count,
    }


def _track(song: Song) -> Track:
    return Track(song.id, song.title, song.artist, song.album, edition=song.edition)


class Preparer:
    """Resolves the requests of the ``playlist`` tool. It only reads."""

    def __init__(self, music: Music, engine: Engine) -> None:
        """Create a preparer. Nothing is read.

        Args:
            music: Where the playlists and the songs are read.
            engine: Keeps what is prepared.
        """
        self._music = music
        self._engine = engine

    def prepare(self, arguments: Mapping[str, Any]) -> Ready:
        """Prepare one change, or only preview it.

        Args:
            arguments: What ``policy.authorize`` returned for ``create`` or ``add``.

        Returns:
            The change, with an ID unless ``dry_run`` was set.

        Raises:
            Declined: The request can't be prepared as it is.
        """
        if arguments["action"] == "create":
            operation: Operation = self._create(
                arguments.get("name", ""), arguments.get("description", "")
            )
        else:
            operation = self._add(arguments.get("playlist", ""), arguments.get("track", ""))
        try:
            if arguments.get("dry_run") is True:
                return Ready(self._engine.preview(operation), None)
            prepared = self._engine.prepare(operation)
        except NotPrepared as no:
            code = no.reason if no.reason in DECLINED else "invalid_request"
            raise Declined(code) from None
        return Ready(prepared.preview, prepared.operation_id)

    def _create(self, name: str, description: str) -> CreatePlaylist:
        # Cleaned before anything else, so that what is compared, shown and written is one text.
        name, text = clean_text(name), clean_text(description)
        if not name or (description.strip() and not text):
            raise Declined("invalid_request")
        taken = _named(self._music, name)
        if taken:
            raise Declined("name_taken", map(_playlist_row, taken))
        return CreatePlaylist(name, text, 0)

    def _add(self, playlist: str, track: str) -> AddTracks:
        asked = list(dict.fromkeys(each.strip() for each in track.split(",") if each.strip()))
        if not playlist.strip() or not asked or not all(map(_is_id, asked)):
            raise Declined("invalid_request")
        if len(asked) > MAX_TRACKS:
            raise Declined("too_many")
        entry = self._playlist(playlist.strip())
        held = tuple(self._music.track_ids(entry.id))
        tracks = [_track(song) for song in self._songs(asked)]
        new = tuple(track for track in tracks if track.id not in held)
        already = tuple(track for track in tracks if track.id in held)
        if not new:
            raise Declined(
                "nothing_to_add", (_track_row(each, "already_present") for each in already)
            )
        return AddTracks(Playlist(entry.id, entry.name, held), new, Route.MUSIC_APP, already)

    def _playlist(self, wanted: str) -> Listed:
        """Find the playlist of a request: by its ID, or by a name that only one has."""
        entry = _with_id(self._music, wanted) if _is_id(wanted) else None
        if entry is None:
            # A name that is empty in this form would match every other one like it.
            found = _named(self._music, wanted) if _same(wanted) else []
            if not found:
                raise Declined("playlist_missing")
            if len(found) > 1:
                raise Declined("playlist_ambiguous", map(_playlist_row, found))
            entry = found[0]
        if not _is_id(entry.id) or not _can_change(entry):
            raise Declined("playlist_not_editable", [_playlist_row(entry)])
        return entry

    def _songs(self, asked: Iterable[str]) -> list[Song]:
        """Read each requested song by its ID. Two IDs of the same song count once, if both
        give the same answer.

        One song that is missing or not in the library refuses them all: no credential and
        no option changes that, and nothing is prepared for the others."""
        songs: list[Song] = []
        missing = []
        for song_id in asked:
            song = self._music.song(song_id)
            if song is None:
                missing.append({"type": "track", "id": song_id, "state": "not_found"})
            elif not _is_id(song.id):
                raise Declined("track_unclear")
            else:
                songs.append(song)
        if missing:
            raise Declined("track_missing", missing)
        # Every answer is checked before equal IDs are joined: the first one must not hide
        # that another one says the song is outside the library.
        outside = {song.id: song for song in songs if song.in_library is not True}
        if outside:
            rows = [_track_row(_track(song), "not_in_library") for song in outside.values()]
            raise Declined("not_in_library", rows)
        found: dict[str, Song] = {}
        for song in songs:
            if found.setdefault(song.id, song) != song:
                raise Declined("track_unclear")
        return list(found.values())


# --------------------------------------------------------------- after an approval


class MusicLibrary:
    """What the engine compares an approval with, read from ``Music``."""

    def __init__(self, music: Music) -> None:
        """Create the reads. Nothing is read."""
        self._music = music

    def playlist(self, playlist_id: str) -> Playlist:
        """Read one playlist by its exact ID.

        Raises:
            LookupError: It is gone, or tracks can't be added to it any more.
        """
        entry = _with_id(self._music, playlist_id)
        if entry is None or not _can_change(entry):
            raise LookupError("the playlist can't be changed")
        return Playlist(entry.id, entry.name, tuple(self._music.track_ids(entry.id)))

    def same_name(self, name: str) -> int:
        """Count the playlists that have this name."""
        return len(_named(self._music, name))


class MusicWriter:
    """Makes an approved change, by its IDs, and reads what came of it.

    An outcome says ``added`` or ``created`` only after a read has shown it. ``failed`` means
    that nothing was written, and everything in between is ``unknown``.
    """

    def __init__(self, music: Music) -> None:
        """Create the writer. Nothing is read or written."""
        self._music = music
        self._library = MusicLibrary(music)
        # The operation in progress and the tracks of it that were seen to be added. The
        # engine runs one at a time and passes the same object for each of its tracks.
        self._current: Optional[AddTracks] = None
        self._added: tuple[str, ...] = ()

    def create(self, operation: CreatePlaylist, start: ContextManager[None]) -> Outcome:
        """Create the playlist, unless its name was taken in the meantime."""
        try:
            if self._library.same_name(operation.name) != 0:
                return Outcome.FAILED
        except Exception:  # noqa: BLE001 - no write was started
            return Outcome.FAILED
        made: Optional[str] = None
        refused = False
        try:
            made = self._music.create(operation.name, operation.description, start)
        except TooLate:
            raise
        except NotWritten:
            refused = True
        except Exception:  # noqa: BLE001 - it may exist all the same: the read below tells
            pass
        try:
            found = _named(self._music, operation.name)
            if refused:
                return Outcome.UNKNOWN if found else Outcome.FAILED
            exact = (
                len(found) == 1
                and found[0].id == made
                and found[0].name == operation.name
                and found[0].description == operation.description
                and not self._music.track_ids(found[0].id)
            )
        except Exception:  # noqa: BLE001 - what can't be read is not confirmed
            return Outcome.UNKNOWN
        return Outcome.CREATED if exact else Outcome.UNKNOWN

    def add(self, operation: AddTracks, track: Track, start: ContextManager[None]) -> Outcome:
        """Add one of the approved tracks, unless it or the playlist changed."""
        if operation is not self._current:  # an equal one is still another approval
            self._current, self._added = operation, ()
        try:
            stop = self._reason_to_stop(operation, track)
        except Exception:  # noqa: BLE001 - no write was started
            return Outcome.FAILED
        if stop is not None:
            return stop
        refused = False
        try:
            self._music.add(operation.playlist.id, track.id, start)
        except TooLate:
            raise
        except NotWritten:
            refused = True
        except Exception:  # noqa: BLE001 - it may be there all the same: the read below tells
            pass
        try:
            song = self._music.song(track.id)
            held = tuple(self._music.track_ids(operation.playlist.id))
        except Exception:  # noqa: BLE001 - what can't be read is not confirmed
            return Outcome.UNKNOWN
        if song is None or song.id != track.id:  # another song may have been written
            return Outcome.UNKNOWN
        times = held.count(track.id)
        if refused:
            return Outcome.UNKNOWN if times else Outcome.FAILED
        if times != 1 or song.in_library is not True:
            return Outcome.UNKNOWN
        self._added += (track.id,)
        return Outcome.ADDED

    def settled(self) -> bool:
        """Whether every program that it started is known to have ended."""
        return self._music.settled()

    def _reason_to_stop(self, operation: AddTracks, track: Track) -> Optional[Outcome]:
        """Compare the track and the playlist with what was approved, before the write."""
        song = self._music.song(track.id)
        if song is None:
            return Outcome.NOT_FOUND
        if song.id != track.id:  # the approved ID now stands for another song
            return Outcome.FAILED
        now = self._library.playlist(operation.playlist.id)
        if track.id in now.track_ids:
            return Outcome.PRESENT
        same_song = (song.title, song.artist, song.album, song.edition) == (
            track.title,
            track.artist,
            track.album,
            track.edition,
        )
        # Neither a record that adds to the library nor a track that has left it is written:
        # both would put a track into the library.
        inside = (
            song.in_library is True
            and not track.enters_library
            and operation.route is Route.MUSIC_APP
        )
        if same_song and inside and self._only_ours(operation, now):
            return None
        return Outcome.FAILED

    def _only_ours(self, operation: AddTracks, now: Playlist) -> bool:
        """Whether the playlist is as approved, plus only what this writer saw itself add.

        An approved track that somebody else has added is a change like any other."""
        approved = operation.playlist
        return now.name == approved.name and now.track_ids == approved.track_ids + self._added
