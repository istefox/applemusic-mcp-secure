"""The engine that turns a person's answer into one write (docs/adr/0002-write-confirmation.md).

Only ``confirm_dialog`` and ``server`` import it, and only for a server started with the
option for confirmed writes. Whoever creates an ``Engine`` passes the window, the checks of
the Mac, the library and the writer as Python objects, and there is no default for any. The
writes to Apple Music are not built: that server passes a writer that refuses.

The rules that everything here serves:

- An approval is never an object. It is the way from the answer of the window to the
  first write, inside one thread, so there is nothing to keep, return or use again.
- Any doubt is a refusal. Checks have to give the one safe value, not just a true one.
- Once a write may have started, no text says that nothing changed, and it isn't repeated.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import secrets
import threading
import unicodedata
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import ContextManager, Final, Optional, Protocol, Union

from . import paths

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

# Seconds. The values and their reasons are in the ADR, section "Times".
PREVIEW_AGE: Final = 600.0
WINDOW_DEADLINE: Final = 125.0
EARLIEST_ANSWER: Final = 3.0  # until the opening time of the real window is measured
APPROVAL_AGE: Final = 60.0
EXECUTION: Final = 300.0
REQUEST_WAIT: Final = 45.0
STATUS_WAIT: Final = 30.0
SHUTDOWN_WAIT: Final = 5.0
TICK: Final = 0.5
# From one check of an open window to the next, reads included. The ADR asks for one at least
# once a second: the rest of that second is for the thread to wake up.
CHECK_EVERY: Final = 0.9
SHORT_PAUSE: Final = 60.0
LONG_PAUSE: Final = 600.0
STALE_PAUSE: Final = 3600.0
REPORT_AGE: Final = 3600.0

MAX_PREPARED: Final = 5
MAX_REPORTS: Final = 20
MAX_TRACKS: Final = 25
MAX_NAME: Final = 80
MAX_DESCRIPTION: Final = 200
LONG_PAUSE_FROM: Final = 3  # windows in a row without an approval; the count stops here
MAX_PAUSE_RECORD: Final = 1024  # bytes; a real one has fewer than 100

LOCK_FILE: Final = "confirm.lock"
PAUSE_FILE: Final = "pause.json"
LOCK_TRIES: Final = 5

UNKNOWN_ID: Final = (
    "Unknown or finished operation. This call changed nothing. "
    "Check the playlist before preparing it again."
)


# ------------------------------------------------------------------- clean text

# The rules are in the ADR, section "Names are data". The look-alikes come from the
# Unicode 18.0 list of confusable characters, with the additions that the ADR names.
_JOINERS: Final = frozenset("\u200c\u200d")
# Letters and symbols that are drawn blank.
_BLANK: Final = frozenset("\u115f\u1160\u2800\u3164\uffa0\U00013441\U00013442\U0001d159")
# Marks that are normally not drawn, without the two that choose how an emoji looks.
_UNDRAWN: Final = frozenset(
    "\u034f\u17b4\u17b5\u180b\u180c\u180d\u180f"
    + "".join(map(chr, range(0xFE00, 0xFE0E)))
    + "".join(map(chr, range(0xE0100, 0xE01F0)))
)
_APOSTROPHES: Final = frozenset(
    "'`\u00b4\u02b9\u02bb\u02bc\u02bd\u02be\u02bf\u02c8\u02ca\u02cb\u02f4\u0384\u0559\u055a"
    "\u055b\u055d\u05f3\u07f4\u07f5\u1fbd\u1fbf\u1ffe\u2018\u2019\u201b\u2032\u2035\u275b"
    "\u275c\u2cff\uff07\uff40\U0001e94b"
)
# The characters that Unicode defines as default ignorable and ``clean_text`` can keep.
_IGNORABLE: Final = frozenset("\u200c\u200d\ufe0e\ufe0f")
_QUOTES: Final = frozenset(
    '"\u00ab\u00bb\u02ba\u02dd\u02ee\u02f5\u02f6\u05f4\u1cd3\u1fcd\u1fce\u1fdd\u1fde\u201c'
    "\u201d\u201e\u201f\u2033\u2034\u2036\u2037\u2057\u275d\u275e\u2760\u2e42\u3003\u301d"
    "\u301e\u301f\uff02\U0001f676\U0001f677\U0001f678"
)
_MAX_MARKS: Final = 3
_CLEAN_PASSES: Final = 5


def _joinable(char: str) -> bool:
    """Whether a joiner may stand next to this character."""
    return unicodedata.category(char)[0] in "LMS" and not (char in _APOSTROPHES or char in _QUOTES)


def _clean_once(text: str) -> str:
    """Apply rules 1 to 6 of the ADR one time."""
    chars: list[str] = []
    for char in text:
        kind = unicodedata.category(char)
        if kind[0] == "Z" or kind in ("Cc", "Cs", "Co", "Cn") or char in _BLANK:
            chars.append(" ")
        elif char in _JOINERS or (kind != "Cf" and char not in _UNDRAWN):
            chars.append(char)
    joined = [
        char
        for place, char in enumerate(chars)
        if char not in _JOINERS
        or (0 < place < len(chars) - 1 and all(map(_joinable, chars[place - 1 : place + 2 : 2])))
    ]
    kept: list[str] = []
    marks = _MAX_MARKS  # none at the start
    for char in unicodedata.normalize("NFC", "".join(joined)):
        if unicodedata.category(char)[0] == "M":
            if marks >= _MAX_MARKS:
                continue
            marks += 1
        elif char not in _JOINERS:  # a joiner does not restart the count
            bare = char == " " or char in _APOSTROPHES or char in _QUOTES
            marks = _MAX_MARKS if bare else 0
        if char in _QUOTES:
            char = "'"
        if char in _APOSTROPHES and kept and kept[-1] in _APOSTROPHES:
            kept[-1] = "'"
        else:
            kept.append(char)
    return " ".join("".join(kept).split())


def clean_text(text: str) -> str:
    """Give a name or a description the only form that the engine accepts.

    Args:
        text: Any text, also one that is not valid Unicode.

    Returns:
        The text after rules 1 to 7 of the ADR. It is empty if nothing visible is left,
        or if it still changes after five passes. It is never shortened.
    """
    for _ in range(_CLEAN_PASSES):
        cleaned = _clean_once(text)
        if cleaned == text:
            return text
        text = cleaned
    return ""


def compare_form(text: str) -> str:
    """Give a clean name the form that is used only to compare it with another one.

    Args:
        text: A name that went through ``clean_text``.

    Returns:
        The name without the characters that are not drawn, and with one apostrophe for
        all that look like it. Never shown, written or compared with an approved record.
    """
    return "".join("'" if c in _APOSTROPHES else c for c in text if c not in _IGNORABLE)


# ------------------------------------------------------------------ the record


class Route(Enum):
    """The ways to write that ADR 0001 allows."""

    MUSIC_APP = "music_app"
    OFFICIAL_API = "official_api"


class Edition(str, Enum):
    """The version of a song, as Apple Music states it. None stands for a missing one."""

    EXPLICIT = "explicit"
    CLEAN = "clean"


@dataclass(frozen=True)
class Track:
    """One track, as the window shows it.

    Attributes:
        id: Exact ID, the only thing that a write may look it up by.
        title: Title, not shortened.
        artist: Artist, not shortened.
        album: Album, not shortened.
        enters_library: Whether adding it also puts it in the library.
        edition: Explicit or clean, only when that is verified. None is never a guess.
    """

    id: str
    title: str
    artist: str
    album: str
    enters_library: bool = False
    edition: Optional[Edition] = None


@dataclass(frozen=True)
class Playlist:
    """A playlist at one moment.

    Attributes:
        id: Persistent ID.
        name: Its name, exactly.
        track_ids: The tracks in it, in order.
    """

    id: str
    name: str
    track_ids: tuple[str, ...]


@dataclass(frozen=True)
class CreatePlaylist:
    """Create an empty playlist.

    Attributes:
        name: The name that is shown and written. The caller passes it through
            ``clean_text`` first: any other form is refused, not corrected.
        description: The same for the description. It may be empty.
        same_name: How many playlists have this name now.
        route: Where the write goes.
    """

    name: str
    description: str
    same_name: int
    route: Route = Route.MUSIC_APP


@dataclass(frozen=True)
class AddTracks:
    """Add tracks to the end of a playlist.

    Attributes:
        playlist: The playlist as it was read for the preview.
        tracks: What to add, in order.
        route: Where the writes go. No other one is tried.
        skipped: Tracks that were asked for and are already in the playlist.
    """

    playlist: Playlist
    tracks: tuple[Track, ...]
    route: Route
    skipped: tuple[Track, ...] = ()


Operation = Union[CreatePlaylist, AddTracks]

# What a person can be asked to approve. Apart from ``Operation`` on purpose: a type that
# the engine learns later stays refused until somebody decides to add it here too.
_ALLOWED: Final = (CreatePlaylist, AddTracks)


class NotPrepared(ValueError):
    """The operation was refused before it got an ID. Nothing was shown or written.

    Attributes:
        reason: ``invalid``, ``too_long``, ``full`` or ``closed``.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"The operation was not prepared: {reason}. Nothing has changed.")
        self.reason = reason


class UnknownOperation(LookupError):
    """No operation has this ID: a wrong one, an old one, or one from before a restart."""

    def __init__(self) -> None:
        super().__init__(UNKNOWN_ID)


def _text(value: object, *, empty: bool = True) -> str:
    # The exact type: a subclass of str could change what it says after the preview.
    if type(value) is not str or not (value or empty):
        raise NotPrepared("invalid")
    return value


def _flag(value: object) -> bool:
    if type(value) is not bool:
        raise NotPrepared("invalid")
    return value


def _edition(value: object) -> Optional[Edition]:
    if value is not None and not isinstance(value, Edition):
        raise NotPrepared("invalid")
    return value


def _route(value: object) -> Route:
    if not isinstance(value, Route):
        raise NotPrepared("invalid")
    return value


def _tracks(values: object) -> tuple[Track, ...]:
    if not isinstance(values, (tuple, list)):
        raise NotPrepared("invalid")
    copies = []
    for track in tuple(values):
        if not isinstance(track, Track):
            raise NotPrepared("invalid")
        copies.append(
            Track(
                _text(track.id, empty=False),
                _text(track.title),
                _text(track.artist),
                _text(track.album),
                _flag(track.enters_library),
                _edition(track.edition),
            )
        )
    return tuple(copies)


def _freeze(operation: object) -> Operation:
    """Copy an operation into records that share nothing with the caller.

    Args:
        operation: What the caller resolved. Its lists may still change later.

    Returns:
        The copy, checked against the limits of the ADR.

    Raises:
        NotPrepared: A value has the wrong type, or a limit is passed.
    """
    if isinstance(operation, CreatePlaylist):
        name = _text(operation.name)
        description = _text(operation.description)
        if type(operation.same_name) is not int or operation.same_name < 0:
            raise NotPrepared("invalid")
        if not name.strip() or operation.route is not Route.MUSIC_APP:
            raise NotPrepared("invalid")
        # What is shown is what gets written, so these two are never shortened.
        if len(name) > MAX_NAME or len(description) > MAX_DESCRIPTION:
            raise NotPrepared("too_long")
        # Not corrected here: the caller would not know that the text is another one.
        if clean_text(name) != name or clean_text(description) != description:
            raise NotPrepared("invalid")
        return CreatePlaylist(name, description, operation.same_name, operation.route)
    if not isinstance(operation, AddTracks) or not isinstance(operation.playlist, Playlist):
        raise NotPrepared("invalid")
    source = operation.playlist
    if not isinstance(source.track_ids, (tuple, list)):
        raise NotPrepared("invalid")
    playlist = Playlist(
        _text(source.id, empty=False),
        _text(source.name),
        tuple(_text(each, empty=False) for each in tuple(source.track_ids)),
    )
    tracks, skipped = _tracks(operation.tracks), _tracks(operation.skipped)
    if len(tracks) > MAX_TRACKS:
        raise NotPrepared("too_long")
    ids = [track.id for track in tracks]
    known = {*playlist.track_ids, *(track.id for track in skipped)}
    if not ids or len(set(ids)) != len(ids) or known & set(ids):
        raise NotPrepared("invalid")  # nothing to add, or a duplicate
    return AddTracks(playlist, tracks, _route(operation.route), skipped)


# ------------------------------------------------------------ what is passed in


@dataclass(frozen=True)
class Session:
    """What macOS says about the graphical session. None stands for a missing value.

    Attributes:
        on_console: Whether the session is the one on the screen.
        user_id: The user it belongs to.
        locked: Whether the screen is locked. macOS leaves it out when it isn't.
        graphic_access: Whether the session of the server can use the screen.
        remote: Whether that session came over the network. False doesn't prove that it
            was started at the Mac.
    """

    on_console: Optional[bool]
    user_id: Optional[int]
    locked: Optional[bool]
    graphic_access: Optional[bool]
    remote: Optional[bool]


@dataclass(frozen=True)
class Host:
    """Whether the app that hosts the server could press a button. None: not known.

    Attributes:
        controls_interface: Whether it has the permission for interface control.
        posts_events: Whether it may simulate keys and clicks.
    """

    controls_interface: Optional[bool]
    posts_events: Optional[bool]


class HostState(str, Enum):
    """Whether the app that hosts the server could answer the window by itself.

    There is no member for "not known": that is a refusal, so no window and no row of the
    log can ever get it. ``ABSENT`` is about this one app, and proves nothing about others.
    """

    ABSENT = "absent"
    PRESENT = "present"


def host_state(host: Host) -> Optional[HostState]:
    """Tell the state of the hosting app from its two permission checks.

    Args:
        host: What was read.

    Returns:
        The state, or None when it is not known. Only exact values count: 1 is not a
        permission, and 0 or None is not its absence.
    """
    permissions = (host.controls_interface, host.posts_events)
    if any(each is True for each in permissions):
        return HostState.PRESENT
    if all(each is False for each in permissions):
        return HostState.ABSENT
    return None


@dataclass(frozen=True)
class Answer:
    """How the window process ended.

    Attributes:
        exit_code: Its exit code.
        output: Its whole standard output.
        dismissed: Whether it reported that the person cancelled.
    """

    exit_code: int
    output: str
    dismissed: bool = False


class Outcome(str, Enum):
    """What happened to one item. ``NOT_ATTEMPTED``: its write was never started."""

    ADDED = "added"
    CREATED = "created"
    PRESENT = "already_present"
    NOT_FOUND = "not_found"
    FAILED = "failed"
    UNKNOWN = "unknown"
    NOT_ATTEMPTED = "not_attempted"


class Window(Protocol):
    """An open window."""

    def poll(self) -> Optional[Answer]:
        """Return the answer, or None while there is none. Never waits."""

    def close(self) -> None:
        """Close the window if it is open. Calling it again does nothing."""


class Channel(Protocol):
    """What can show an operation to the person at the Mac."""

    def available(self) -> bool:
        """Whether this system has the window at all."""

    def fits(self, operation: Operation) -> bool:
        """Whether the whole text is visible on the smallest display.

        The line about the hosting app always counts, also when it won't be shown. So the
        answer doesn't depend on that app, and can't tell a caller anything about it.
        """

    def open(self, operation: Operation, host: HostState) -> Window:
        """Open the window for an operation, without waiting for the answer.

        Args:
            operation: What to show.
            host: The state read just before. The window warns if it is ``PRESENT``.
        """


class Checks(Protocol):
    """Reads the state of the Mac. A read that fails raises."""

    def session(self) -> Session:
        """Read the graphical session."""

    def host(self, limit: Optional[float] = None) -> Host:
        """Read the permissions of the app that hosts the server.

        If only one of them can't be read, that one is None and the other one still counts.

        Args:
            limit: Seconds that the read may take, if that is less than its own limit.
        """


class Clock(Protocol):
    """The time, counted also while the Mac sleeps (``CLOCK_MONOTONIC``)."""

    def now(self) -> float:
        """Return the seconds since some fixed moment."""

    def wait(self, news: threading.Condition, seconds: float) -> None:
        """Wait on ``news``, which the caller holds, for at most ``seconds``."""


class Library(Protocol):
    """Reads what an approval is compared with."""

    def playlist(self, playlist_id: str) -> Playlist:
        """Read one playlist by its exact ID."""

    def same_name(self, name: str) -> int:
        """Count the playlists that have this name."""


class TooLate(Exception):
    """The approval is too old for the first write, which was not started."""


class FirstWrite:
    """Keeps the start of the first write within ``APPROVAL_AGE`` of the approval.

    A writer reads the library again before it writes, and that can take long. So the check
    of the engine, before it calls the writer, is not enough: the writer enters this around
    the one statement that starts a write, with nothing slow in between.
    """

    def __init__(self, clock: Clock, approved_at: float) -> None:
        """Measure from ``approved_at``, with the clock that read it."""
        self._clock = clock
        self._approved_at = approved_at
        self._begun = False
        self.expired = False

    def __enter__(self) -> None:
        """Let a write start.

        Raises:
            TooLate: It would be the first one, and it comes too late.
        """
        if not self._begun and self._clock.now() - self._approved_at > APPROVAL_AGE:
            self.expired = True
            raise TooLate()

    def __exit__(self, kind: object, error: object, trace: object) -> None:
        """Remember a write that started. One that could not start leaves the limit on."""
        if kind is None:
            self._begun = True


class Writer(Protocol):
    """Makes one change, one time. Raising means that the result is unknown.

    The engine can't interrupt a call, and holds the lock of this Mac user until it
    returns. So a real writer has to give every call a time limit. When the limit
    passes it ends the program or the connection that it started, and raises.

    It enters ``start`` around the statement that starts the write, and lets ``TooLate`` pass.
    """

    def create(self, operation: CreatePlaylist, start: ContextManager[None]) -> Outcome:
        """Create the playlist."""

    def add(self, operation: AddTracks, track: Track, start: ContextManager[None]) -> Outcome:
        """Add one of the tracks of the operation, by its ID and its route."""

    def settled(self) -> bool:
        """Whether everything that it started is known to have ended. Never waits."""


class Audit(Protocol):
    """Records approvals. Unlike the usual log, it raises when it can't write."""

    def check(self) -> None:
        """Raise if a row could not be written now."""

    def approved(self, operation_id: str, operation: Operation, host: HostState) -> None:
        """Record that this operation was approved.

        Args:
            operation_id: Its ID.
            operation: What was approved.
            host: The state of the hosting app when the answer was accepted.
        """

    def finished(self, operation_id: str, operation: Operation, status: Status) -> None:
        """Record how an approved operation ended."""


# --------------------------------------------------------------- what comes out


class State(str, Enum):
    """Where an operation is. The ADR describes each one."""

    PREPARED = "prepared"
    AWAITING_USER = "awaiting_user"
    EXECUTING = "executing"
    EXECUTED = "executed"
    PARTIAL = "partial"
    FAILED = "failed"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    REFUSED = "refused"


_OPEN: Final = (State.PREPARED, State.AWAITING_USER, State.EXECUTING)
# The approval was used for a write, whatever came of it.
_USED: Final = (State.EXECUTED, State.PARTIAL, State.FAILED)

# No sentence says how to approve without the person, or that a permission matters.
_REASONS: Final = {
    "unsupported": "this system cannot show the window",
    "session": "the Mac is locked or has no usable session",
    "host": "the setup of this Mac does not allow changes",
    "storage": "a private file of the server cannot be used",
    "changed": "the playlist is not as it was in the preview",
    "too_long": "the text does not fit in the window",
    "too_fast": "the answer came too early",
    "window_error": "the window did not work",
}
# The person may have pressed Return to approve: it presses Cancel, whatever has the focus.
_RETURN_KEY: Final = " In the window, the Return key always presses Cancel."
_NOT_APPROVED: Final = (
    "Not approved. Nothing has changed. Do not prepare it again unless the user asks."
)
_TEXTS: Final = {
    State.PREPARED: "Prepared. Nothing has changed.",
    State.AWAITING_USER: (
        "Waiting for the person at the Mac. Nothing has changed. "
        "The answer belongs to that person."
    ),
    State.EXECUTING: "Approved. The change is being made.",
    State.EXECUTED: "Approved and done.",
    State.PARTIAL: (
        "Approved, but not everything is confirmed as done. "
        "Each result says what happened to it; an unknown one can be a delay of iCloud. "
        "Check the playlist before preparing it again. "
        "A new request adds only the tracks that are missing."
    ),
    State.FAILED: "Approved, but nothing was written.",
    State.REJECTED: _NOT_APPROVED + _RETURN_KEY,
    State.EXPIRED: _NOT_APPROVED,
    State.CANCELLED: "Cancelled. Nothing has changed.",
}
_NOTICES: Final = {
    "busy": "Another change is waiting or running. Nothing has changed.",
    "paused": (
        "Approval requests are paused. Nothing has changed. Wait until the user asks again."
    ),
}


@dataclass(frozen=True)
class Status:
    """What a caller learns about an operation.

    Attributes:
        operation_id: The ID that was asked about.
        state: Where the operation is.
        reason: Why, when the state is ``refused``.
        notice: ``busy`` or ``paused`` when a request opened no window and the
            operation is still prepared.
        results: The ID and the outcome of each requested track: first the approved
            ones, then those that were in the playlist already. For a new playlist,
            one outcome with no ID. Empty until the first write.
        audit_failed: Whether the end of an approved operation is missing in the log.
    """

    operation_id: str
    state: State
    reason: Optional[str] = None
    notice: Optional[str] = None
    results: tuple[tuple[Optional[str], Outcome], ...] = ()
    audit_failed: bool = False

    @property
    def final(self) -> bool:
        """Whether the operation is over."""
        return self.state not in _OPEN

    @property
    def refusal(self) -> Optional[str]:
        """The code of a refusal: a key of ``_REASONS``, or None in any other state."""
        return (self.reason or "window_error") if self.state is State.REFUSED else None

    @property
    def text(self) -> str:
        """The fixed sentence for the assistant. It holds no name and no error text."""
        if self.notice:
            return _NOTICES[self.notice]
        if self.state is State.REFUSED:
            text = f"Not possible: {_REASONS[self.refusal or '']}. Nothing has changed."
        else:
            text = _TEXTS[self.state]
        return f"{text} The audit log does not hold the result." if self.audit_failed else text


@dataclass(frozen=True)
class Prepared:
    """A prepared operation: its ID, which grants nothing, and what would be done."""

    operation_id: str
    preview: Operation


# --------------------------------------------------------------------- the engine


@dataclass
class _Job:
    """The state of one operation. Everything but ``record`` changes under the lock."""

    id: str
    record: Operation
    prepared_at: float
    state: State = State.PREPARED
    claimed: bool = False  # the one request for its window was accepted
    withdrawn: bool = False
    approved: bool = False
    outcomes: list[Outcome] = field(default_factory=list)
    finished_at: float = 0.0
    final: Optional[Status] = None

    def items(self) -> tuple[Optional[Track], ...]:
        return self.record.tracks if isinstance(self.record, AddTracks) else (None,)

    def status(self) -> Status:
        return self.final or self.report(self.state, None)

    def report(self, state: State, reason: Optional[str]) -> Status:
        ids = [None if track is None else track.id for track in self.items()]
        results: list[tuple[Optional[str], Outcome]] = list(zip(ids, self.outcomes))
        if results and isinstance(self.record, AddTracks):
            # Kept out of ``outcomes``: they were not written, so they don't decide the state.
            results += [(track.id, Outcome.PRESENT) for track in self.record.skipped]
        return Status(self.id, state, reason, results=tuple(results))


class _Stop(Exception):
    """Ends an operation before its first write."""

    def __init__(self, state: State, reason: Optional[str] = None) -> None:
        super().__init__(state.value)
        self.state = state
        self.reason = reason


class _NotNow(Exception):
    """No window now, for a reason that isn't about the operation."""

    def __init__(self, notice: str) -> None:
        super().__init__(notice)
        self.notice = notice


def _refused(reason: str) -> _Stop:
    return _Stop(State.REFUSED, reason)


def _pause_after(closed: int) -> float:
    return LONG_PAUSE if closed >= LONG_PAUSE_FROM else SHORT_PAUSE


class Engine:
    """Prepares operations, asks for their approval and makes the approved change.

    One window and one write at a time for everyone who uses the same folder, also in
    other processes. Operations live in this object only: a new one knows no old ID.
    """

    def __init__(
        self,
        *,
        channel: Channel,
        checks: Checks,
        clock: Clock,
        library: Library,
        writer: Writer,
        audit: Audit,
        folder: Path,
    ) -> None:
        """Create an engine. Nothing is opened, read or started.

        Args:
            channel: Shows the window.
            checks: Reads the session and the permissions of the hosting app.
            clock: The time.
            library: Reads the playlist that the approval is about.
            writer: Makes the change.
            audit: Records approvals and results.
            folder: Private folder of the lock and of the pause, the same for every
                engine of this Mac user.
        """
        self._channel = channel
        self._checks = checks
        self._clock = clock
        self._library = library
        self._writer = writer
        self._audit = audit
        self._folder = paths.Folder(folder)
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        # Guards every field above and wakes up whoever waits for a change.
        self._news = threading.Condition()

    # ---- what a caller can do

    def preview(self, operation: Operation) -> Operation:
        """Check an operation as ``prepare`` does, without keeping it.

        Args:
            operation: The resolved change.

        Returns:
            A copy of what would be frozen. It has no ID, so nobody can approve it.

        Raises:
            NotPrepared: A value or a limit is wrong, or the text doesn't fit in the window.
        """
        record = _freeze(operation)
        if not self._fits(record):
            raise NotPrepared("too_long")
        return record

    def prepare(self, operation: Operation) -> Prepared:
        """Freeze an operation and give it an ID.

        Args:
            operation: The resolved change. Later changes to it have no effect.

        Returns:
            The ID and a copy of what was frozen.

        Raises:
            NotPrepared: A value or a limit is wrong, the text doesn't fit in the
                window, too many operations are prepared, or the engine is closed.
        """
        record = self.preview(operation)
        with self._news:
            self._sweep()
            if self._closed:
                raise NotPrepared("closed")
            if sum(job.final is None for job in self._jobs.values()) >= MAX_PREPARED:
                raise NotPrepared("full")
            job = _Job(secrets.token_urlsafe(16), record, self._clock.now())
            self._jobs[job.id] = job
        # Another copy: the record itself never leaves towards the caller.
        return Prepared(job.id, _freeze(record))

    def request_approval(self, operation_id: str) -> Status:
        """Ask for the window of an operation, and wait a while for the end.

        The first accepted request opens the only window that the operation gets. Another
        one joins the wait, or returns the refusal that ended it. After a write the ID is
        used up, so a request is refused, and only ``status`` tells the result.

        Args:
            operation_id: The ID from ``prepare``.

        Returns:
            How it ended, or how far it is after 45 seconds.

        Raises:
            UnknownOperation: No operation has this ID, or its change was already made.
        """
        with self._news:
            until = self._clock.now() + REQUEST_WAIT
            job = self._find(operation_id)
            # Only on entry: who already waits when the change ends gets the result.
            if job.final is not None and job.state in _USED:
                raise UnknownOperation()
            if job.final is None and not job.claimed:
                try:
                    self._claim(job)
                except _NotNow as exc:
                    return replace(job.status(), notice=exc.notice)
                except _Stop as exc:
                    self._end(job, job.report(exc.state, exc.reason))
            while job.final is None and self._clock.now() < until:
                self._clock.wait(self._news, until - self._clock.now())
            return job.status()

    def status(self, operation_id: str) -> Status:
        """Tell where an operation is. While it is at work, wait a while for a change.

        Args:
            operation_id: The ID from ``prepare``.

        Returns:
            Its state, with the results if there are any.

        Raises:
            UnknownOperation: No operation has this ID.
        """
        with self._news:
            until = self._clock.now() + STATUS_WAIT
            job = self._find(operation_id)
            before = job.state
            while job.claimed and job.final is None and job.state is before:
                if self._clock.now() >= until:
                    break
                self._clock.wait(self._news, until - self._clock.now())
            return job.status()

    def cancel(self, operation_id: str) -> Status:
        """Withdraw an operation. It can only reduce what is done.

        It works at any moment, also after ``request_approval`` has returned. A client
        that only stops waiting or asking withdraws nothing: the operation goes on.

        Args:
            operation_id: The ID from ``prepare``.

        Returns:
            Where the operation is now. One at work ends on its own shortly after:
            the window closes, or no further track is written.

        Raises:
            UnknownOperation: No operation has this ID.
        """
        with self._news:
            job = self._find(operation_id)
            self._withdraw(job)
            return job.status()

    def close(self) -> None:
        """Withdraw everything, and give the write under way a few seconds to end."""
        with self._news:
            self._closed = True
            for job in self._jobs.values():
                self._withdraw(job)
            until = self._clock.now() + SHUTDOWN_WAIT
            while any(job.final is None for job in self._jobs.values()):
                if self._clock.now() >= until:
                    break
                self._clock.wait(self._news, until - self._clock.now())

    # ---- operations, always with the lock held

    def _find(self, operation_id: str) -> _Job:
        self._sweep()
        job = self._jobs.get(operation_id)
        if job is None:
            raise UnknownOperation()
        return job

    def _sweep(self) -> None:
        """End previews that are too old, and forget reports that nobody needs."""
        now = self._clock.now()
        for job in self._jobs.values():
            if job.final is None and not job.claimed and now - job.prepared_at > PREVIEW_AGE:
                self._end(job, job.report(State.EXPIRED, None))
        done = [job for job in self._jobs.values() if job.final is not None]
        done.sort(key=lambda job: job.finished_at, reverse=True)
        for place, job in enumerate(done):
            if place >= MAX_REPORTS or now - job.finished_at > REPORT_AGE:
                self._jobs.pop(job.id)

    def _end(self, job: _Job, status: Status) -> None:
        job.final = status
        job.state = status.state
        job.finished_at = self._clock.now()
        self._news.notify_all()

    def _withdraw(self, job: _Job) -> None:
        if job.final is not None:
            return
        job.withdrawn = True
        if not job.claimed:
            self._end(job, job.report(State.CANCELLED, None))
        self._news.notify_all()

    def _claim(self, job: _Job) -> None:
        """Take the lock of this Mac user and start the work.

        The lock belongs to the thread as soon as that runs, and only the thread frees
        it. If it doesn't run, the lock is freed and a claimed operation ends here.

        Raises:
            _NotNow: Another window or write is at work, or there is a pause.
            _Stop: The Mac or the operation is refused, the private files can't be used, or no
                thread can start.
        """
        if fcntl is None:
            raise _refused("unsupported")
        # Before the read below: this call holds ``_news``, which the checks of an open
        # window need, and the window must not wait for a child process of another request.
        if any(other.claimed and other.final is None for other in self._jobs.values()):
            raise _NotNow("busy")
        self._check_mac(job.record)  # before the lock: a locked Mac is not "busy" or "paused"
        lock = self._take_lock()
        thread: Optional[threading.Thread] = None
        try:
            closed = self._windows_in_a_row()
            job.claimed = True
            # A daemon, so that an open window never holds up the end of the process.
            thread = threading.Thread(
                target=self._run, args=(job, lock, closed), name="confirmation", daemon=True
            )
            thread.start()
        except BaseException as exc:
            if thread is not None and thread.ident is not None:
                raise  # an interruption of this call only: the thread has the lock
            os.close(lock)
            if isinstance(exc, RuntimeError):  # no thread left
                raise _refused("window_error") from None
            if job.claimed:
                # A thread that was about to run waits for ``_news``, which is held
                # here. Then it finds the operation ended, and leaves the lock alone.
                self._end(job, job.report(State.REFUSED, "window_error"))
            raise

    # ---- the lock and the pause, shared with the other engines of this user

    def _take_lock(self) -> int:
        try:
            self._folder.ensure()
            lock = self._open_lock()
        except OSError:
            raise _refused("storage") from None
        try:
            # Released by the system when the process dies, whatever happens to us.
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            raise _NotNow("busy") from None
        except OSError:
            os.close(lock)
            raise _refused("storage") from None
        return lock

    def _open_lock(self) -> int:
        for _ in range(LOCK_TRIES - 1):
            try:
                return self._folder.open_lock(LOCK_FILE)
            except FileNotFoundError:
                # macOS says this when several programs create one file at the same
                # moment. The file is there now, so the next try opens it.
                pass
        return self._folder.open_lock(LOCK_FILE)

    def _windows_in_a_row(self) -> int:
        """Read the pause record.

        Returns:
            How many windows in a row closed without an approval.

        Raises:
            _NotNow: The pause isn't over.
            _Stop: The record can't be read or written.
        """
        now = self._clock.now()
        try:
            raw = self._folder.read_bytes(PAUSE_FILE)
        except FileNotFoundError:
            return 0
        except OSError:
            raise _refused("storage") from None
        try:
            if len(raw) > MAX_PAUSE_RECORD:  # before parsing: a long number takes long
                raise ValueError
            record = json.loads(raw)
            closed, until = record["closed"], record["until"]
            if type(closed) is not int or closed < 0 or type(until) not in (int, float):
                raise ValueError
            if not math.isfinite(until):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            # Somebody changed it. The longest pause, or this would be the way around it.
            self._save_pause(LONG_PAUSE_FROM, now + LONG_PAUSE)
            raise _NotNow("paused") from None
        if until < now - STALE_PAUSE or until > now + WINDOW_DEADLINE + LONG_PAUSE:
            return 0  # long over, or from before a restart of the Mac, when the clock restarts
        if until > now:
            raise _NotNow("paused")
        return closed

    def _save_pause(self, closed: int, until: float) -> None:
        try:
            self._folder.write(PAUSE_FILE, json.dumps({"closed": closed, "until": until}))
        except OSError:
            raise _refused("storage") from None

    # ---- the work of one operation, in its own thread

    def _run(self, job: _Job, lock: int, closed: int) -> None:
        with self._news:
            if job.final is not None:
                return  # the caller gave this thread up, and freed the lock
        state, reason = State.REFUSED, "window_error"  # if something unforeseen happens
        try:
            host = self._before_window(job)
            approved_at = self._ask(job, closed, host)
            # ``_ask`` refuses any other state, so this is also the one at the answer.
            self._before_write(job, host)
            self._write(job, approved_at)
        except _Stop as exc:
            state, reason = exc.state, exc.reason or ""
        except BaseException:  # noqa: BLE001 - the operation has to end, with no detail
            pass
        finally:
            with self._news:
                if job.outcomes:  # a write may have happened, whatever came after it
                    state, reason = self._result(job), ""
                status = job.report(state, reason or None)
            if job.approved:
                try:
                    self._audit.finished(job.id, job.record, status)
                # Also what ends a thread, or the lock would stay taken.
                except BaseException:  # noqa: BLE001 - the effects stay, the caller is told
                    status = replace(status, audit_failed=True)
            # First the lock: who sees the end can ask for the next window at once.
            settled = self._settled()
            if settled:
                with contextlib.suppress(OSError):
                    os.close(lock)
            with self._news:
                self._end(job, status)
            if not settled:
                # The caller has its result, but a program of this operation may still be
                # there. No server of this user gets the lock before it is known to be gone.
                # ``close`` doesn't wait for this: the lock then ends with the process.
                while not self._settled():
                    with self._news:
                        self._clock.wait(self._news, TICK)
                with contextlib.suppress(OSError):
                    os.close(lock)

    def _settled(self) -> bool:
        try:
            return self._writer.settled() is True
        except Exception:  # noqa: BLE001 - what is not known to have ended still runs
            return False

    def _before_window(self, job: _Job) -> HostState:
        """Everything that has to hold before a person is asked.

        Returns:
            The state of the hosting app, which must not change from here on.

        Raises:
            _Stop: Something doesn't hold.
        """
        try:
            usable = self._channel.available() is True
        except Exception:  # noqa: BLE001 - any doubt is a refusal
            usable = False
        if not usable:
            raise _refused("unsupported")
        if not self._fits(job.record):  # the display may have changed
            raise _refused("too_long")
        try:
            self._audit.check()
        except Exception:  # noqa: BLE001 - an approval has to be recorded
            raise _refused("storage") from None
        self._compare(job)
        host = self._check_mac(job.record)  # again, because that read can take a while
        self._check_withdrawn(job)
        return host

    def _ask(self, job: _Job, closed: int, host: HostState) -> float:
        """Open the one window of an operation and wait for its answer.

        Args:
            job: The operation.
            closed: Windows in a row that closed without an approval before this one.
            host: The state of the hosting app that was read last.

        Returns:
            The moment of the approval.

        Raises:
            _Stop: Anything but a valid approval.
        """
        # More would change nothing, and a number without a limit can't be written.
        closed = min(closed + 1, LONG_PAUSE_FROM)
        started = self._clock.now()
        # As if nobody approved: a server that is killed now leaves the pause behind.
        self._save_pause(closed, started + WINDOW_DEADLINE + _pause_after(closed))
        try:
            try:
                window = self._channel.open(job.record, host)
            except Exception:  # noqa: BLE001 - it may have opened, so it counts
                raise _refused("window_error") from None
            try:
                approved_at = self._watch(job, window, started, host)
            finally:
                try:
                    window.close()
                except Exception:  # noqa: BLE001 - nobody reads its answer any more
                    pass
        except BaseException:
            try:
                self._save_pause(closed, self._clock.now() + _pause_after(closed))
            except _Stop:
                pass  # the longer pause from above stays
            raise
        self._save_pause(0, self._clock.now())
        return approved_at

    def _watch(self, job: _Job, window: Window, started: float, host: HostState) -> float:
        opened = self._clock.now()  # later than ``started`` if opening was slow
        with self._news:
            job.state = State.AWAITING_USER
            self._news.notify_all()
        while True:
            try:
                answer = window.poll()
            except Exception:  # noqa: BLE001
                raise _refused("window_error") from None
            # Read after the answer: the Mac may have slept, and then this is hours later.
            now = self._clock.now()
            until = now + CHECK_EVERY
            self._check_withdrawn(job)  # wins over an approval at the same moment
            if answer is not None:
                self._judge(answer, now - started, now - opened)
                self._check_unchanged(job.record, host, until)
                self._check_withdrawn(job)
                return now
            if now - started >= WINDOW_DEADLINE:
                raise _Stop(State.EXPIRED)
            self._check_unchanged(job.record, host, until)
            with self._news:
                now = self._clock.now()  # the checks took a part of the time
                rest = min(TICK, until - now, started + WINDOW_DEADLINE - now)
                if rest > 0 and not job.withdrawn:
                    self._clock.wait(self._news, rest)

    @staticmethod
    def _judge(answer: Answer, since_start: float, since_open: float) -> None:
        """Accept the one answer that is an approval, at the right time."""
        if not isinstance(answer, Answer):
            raise _refused("window_error")
        if answer.dismissed is not False:
            raise _Stop(State.REJECTED)
        if type(answer.exit_code) is not int or answer.exit_code != 0:
            raise _refused("window_error")
        if answer.output == "refused\n":  # the window closed by itself
            raise _Stop(State.EXPIRED)
        if answer.output != "approved\n":
            raise _refused("window_error")
        if since_start > WINDOW_DEADLINE:
            raise _Stop(State.EXPIRED)
        if since_open < EARLIEST_ANSWER:
            raise _refused("too_fast")

    def _before_write(self, job: _Job, host: HostState) -> None:
        """Record the approval, then read the playlist for the last time."""
        job.approved = True
        try:
            self._audit.approved(job.id, job.record, host)
        except Exception:  # noqa: BLE001 - no approval without its record
            raise _refused("storage") from None
        self._compare(job)

    def _write(self, job: _Job, approved_at: float) -> None:
        """Write the items of the record, each at most once.

        Raises:
            _Stop: The approval was withdrawn or too old before the first write started.
        """
        items = job.items()
        first = FirstWrite(self._clock, approved_at)
        begun = 0.0
        for place, track in enumerate(items):
            # A cancellation comes either before this block, and nothing more is
            # written, or after it, and the item counts as started.
            with self._news:
                now = self._clock.now()
                if place == 0:
                    self._check_withdrawn(job)
                    if now - approved_at > APPROVAL_AGE:
                        raise _Stop(State.EXPIRED)
                    begun = now
                    job.outcomes = [Outcome.NOT_ATTEMPTED] * len(items)
                    job.state = State.EXECUTING
                    self._news.notify_all()
                elif job.withdrawn or now - begun >= EXECUTION:
                    return
                # Unknown until the writer says otherwise, also if this thread dies.
                job.outcomes[place] = Outcome.UNKNOWN
            outcome = self._write_one(job.record, track, first)
            with self._news:
                job.outcomes[place] = Outcome.NOT_ATTEMPTED if first.expired else outcome
                if first.expired:
                    if set(job.outcomes) & {Outcome.ADDED, Outcome.CREATED, Outcome.UNKNOWN}:
                        return  # no write of ours, but "nothing has changed" is not certain
                    job.outcomes = []
                    raise _Stop(State.EXPIRED)

    def _write_one(self, record: Operation, track: Optional[Track], first: FirstWrite) -> Outcome:
        try:
            if isinstance(record, CreatePlaylist):
                outcome, impossible = self._writer.create(record, first), Outcome.ADDED
            else:
                assert track is not None
                outcome, impossible = self._writer.add(record, track, first), Outcome.CREATED
        except Exception:  # noqa: BLE001 - it may have been written before it failed
            return Outcome.UNKNOWN
        if not isinstance(outcome, Outcome) or outcome in (impossible, Outcome.NOT_ATTEMPTED):
            return Outcome.UNKNOWN
        return outcome

    @staticmethod
    def _result(job: _Job) -> State:
        done = {Outcome.ADDED, Outcome.CREATED}
        if set(job.outcomes) <= done:
            return State.EXECUTED
        # An unknown result may be a write, so it is never called a failure.
        return State.PARTIAL if set(job.outcomes) & {*done, Outcome.UNKNOWN} else State.FAILED

    # ---- checks

    def _fits(self, record: Operation) -> bool:
        try:
            return self._channel.fits(record) is True
        except Exception:  # noqa: BLE001 - a display that can't be measured
            return False

    def _check_mac(self, record: Operation, until: Optional[float] = None) -> HostState:
        """Refuse unless somebody can answer, and this may be asked at all.

        This doesn't prove that a person will answer: a program with the permission for
        interface control can press the button. That risk is accepted for the operations
        in ``_ALLOWED`` only, so their list is checked here, whatever the state is.

        Args:
            record: The frozen operation.
            until: The moment when the answers come too late, while a window is open.

        Returns:
            The state of the hosting app.

        Raises:
            _Stop: The session can't be used, the operation is not in the list, the
                state is not known, or it was not known in time.
        """
        try:
            session = self._checks.session()
            present = (
                session.on_console is True
                and type(session.user_id) is int
                and session.user_id == os.getuid()
                and (session.locked is None or session.locked is False)
                and session.graphic_access is True
                and session.remote is False
            )
        except Exception:  # noqa: BLE001 - what can't be read counts as locked
            present = False
        left = None if until is None else until - self._clock.now()
        if not present or (left is not None and left <= 0):
            raise _refused("session")
        # The exact type: a subclass could be another operation under a known name.
        if type(record) not in _ALLOWED:
            raise _refused("host")
        try:
            state = host_state(self._checks.host(left))
        except Exception:  # noqa: BLE001 - what can't be read is not known
            raise _refused("host") from None
        # A right answer that comes too late is refused too: the limit of the read is up to
        # the reader, and the window must not stay open on an old answer.
        if state is None or (until is not None and self._clock.now() > until):
            raise _refused("host")
        return state

    def _check_unchanged(self, record: Operation, host: HostState, until: float) -> None:
        """Refuse if the Mac can't be used any more, or the hosting app changed.

        A permission that was taken away counts too: the window that the person sees was
        made for the other state.
        """
        if self._check_mac(record, until) is not host:
            raise _refused("host")

    def _check_withdrawn(self, job: _Job) -> None:
        with self._news:
            if job.withdrawn:
                raise _Stop(State.CANCELLED)

    def _compare(self, job: _Job) -> None:
        """Refuse unless the library is exactly as in the record."""
        record = job.record
        try:
            if isinstance(record, CreatePlaylist):
                count = self._library.same_name(record.name)
                same = type(count) is int and count == record.same_name
            else:
                current = self._library.playlist(record.playlist.id)
                same = type(current) is Playlist and current == record.playlist
        except Exception:  # noqa: BLE001 - what can't be read may have changed
            same = False
        if not same:
            raise _refused("changed")
