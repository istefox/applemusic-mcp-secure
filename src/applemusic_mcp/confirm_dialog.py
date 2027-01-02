"""The approval window and everything around it that is real (docs/adr/0002-write-confirmation.md).

``confirmation`` decides, and knows nothing of macOS. This module gives it the text of the
window, the process that draws it, the reads of the session and of the hosting app, the
clock and the audit log. Only a server started with the option for confirmed writes loads it.

``production_parts`` connects it to Music.app, through ``music_app`` and only for the two
changes of ``playlist_changes``. The classes that refuse everything stand in where no real
library was passed.
"""

from __future__ import annotations

import atexit
import ctypes
import math
import os
import pwd
import re
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, ContextManager, Final, Optional

from . import audit_log, processes
from .capabilities import Level
from .confirmation import (
    AddTracks,
    Answer,
    Audit,
    Channel,
    Checks,
    Clock,
    CreatePlaylist,
    Engine,
    Host,
    HostState,
    Library,
    Operation,
    Outcome,
    Playlist,
    Session,
    Status,
    Track,
    Window,
    Writer,
    clean_text,
    compare_form,
    host_state,
)
from .music_app import MusicApp
from .playlist_changes import Listed, Music, MusicLibrary, MusicWriter, Song

FOLDER_NAME: Final = ".applemusic-mcp-confirm"

# For the person who starts the server. No tool returns either of them.
HOST_WARNING: Final = (
    "Write mode is on and the app that runs this server can control this Mac. "
    "An approval may come from a program and not from you. "
    "Only creating playlists and adding tracks is possible."
)
_ONLY_MUSIC: Final = "Write mode works only at the permission level music, without UI control."

# ---------------------------------------------------------------- the text

WARNING: Final = (
    "The app that runs this server can control this Mac. "
    "If you did not ask for this change, press Cancel."
)
CLOSING: Final = (
    "Nothing changes unless Approve is pressed.",
    "This window closes by itself after 2 minutes, without changes.",
)
STOP_WAIT: Final = 0.5  # seconds for the window to end after each of the two signals
NO_NAME: Final = "(no name)"
LIMITS: Final[Mapping[str, int]] = MappingProxyType(
    {"playlist": 80, "title": 120, "artist": 60, "album": 60}
)
_KEPT_END: Final = 20
# What sets the direction of a name apart from the text around it.
_FSI, _PDI = "\u2068", "\u2069"
# An ID is not cleaned, because it has to be exact: one with other characters is not shown.
_PLAIN_ID: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")

# The size rule of the ADR, still to be measured on real displays.
COLUMNS: Final = 50
ROW_HEIGHT: Final = 16
FRAME: Final = 110
DISPLAY_SHARE: Final = 0.95


def _shorten(name: str, limit: int) -> tuple[str, bool]:
    """Shorten a clean name in the middle. Returns the name and whether it changed."""
    if len(name) <= limit:
        return name, False
    end = name[-_KEPT_END:]
    # A mark or a joiner right after the dots would attach itself to them.
    while end and (unicodedata.category(end[0])[0] == "M" or end[0] in "\u200c\u200d"):
        end = end[1:]
    return name[: limit - _KEPT_END - 1] + "\u2026" + end, True


def _shown(raw: str, kind: str) -> tuple[str, bool]:
    """Apply the name rules. Returns what is drawn, and whether it was shortened."""
    clean = clean_text(raw)
    if not any(unicodedata.category(char)[0] in "LNPS" for char in clean):
        return NO_NAME, False
    return _shorten(clean, LIMITS[kind])


def _names(track: Track) -> list[tuple[str, bool]]:
    return [_shown(getattr(track, kind), kind) for kind in ("title", "artist", "album")]


def _look(track: Track) -> tuple[str, ...]:
    """The names of a track in the form used only to compare them."""
    return tuple(compare_form(name) for name, _ in _names(track))


def _quoted(name: str) -> str:
    return f'"{_FSI}{name}{_PDI}"'


def _row(number: int, track: Track, same: bool) -> tuple[str, bool]:
    (title, a), (artist, b), (album, c) = _names(track)
    cut = a or b or c
    marks = "[+library] " if track.enters_library else ""
    marks += f"[{track.edition.value}] " if track.edition else ""
    marks += "[shortened] " if cut else ""
    marks += f"[ID {track.id}] " if same or title == NO_NAME else ""
    return f"{number}. {marks}{_quoted(title)}, {_FSI}{artist}{_PDI}, {_quoted(album)}", cut


def _unclear(tracks: Sequence[Track]) -> list[bool]:
    """Tell which rows need their ID, because the names and the edition don't identify them.

    The comparison is made on the names as they are drawn, so it also covers two long names
    that become the same once shortened. An edition that is not known settles nothing: the
    track may be the same version as the one next to it."""
    looks = [_look(track) for track in tracks]
    shared = [[other.edition for other, its in zip(tracks, looks) if its == look] for look in looks]
    return [
        len(editions) > 1 and (None in editions or editions.count(track.edition) > 1)
        for track, editions in zip(tracks, shared)
    ]


def _add_lines(operation: AddTracks) -> list[str]:
    count = len(operation.tracks)
    name, name_cut = _shown(operation.playlist.name, "playlist")
    unclear = _unclear(operation.tracks)
    rows = [
        _row(place, track, same)
        for place, (track, same) in enumerate(zip(operation.tracks, unclear), 1)
    ]
    mark = "[shortened] " if name_cut else ""
    lines = [
        f"Add {count} {'track' if count == 1 else 'tracks'} to the playlist {mark}{_quoted(name)}?",
        "",
        "Asked by an assistant connected to Apple Music MCP.",
        f"Playlist ID: {operation.playlist.id}",
        f"Tracks in the playlist now: {len(operation.playlist.track_ids)}",
        "",
        "Track to add:" if count == 1 else "Tracks to add, in this order:",
        *(text for text, _ in rows),
        "",
    ]
    notes = []
    if any(track.enters_library for track in operation.tracks):
        notes.append("[+library]: the track is also added to your Apple Music library.")
    if name_cut or any(cut for _, cut in rows):
        notes.append("[shortened]: a name is too long to be shown in full.")
    skipped = len(operation.skipped)
    if skipped == 1:
        notes.append("1 requested track is already in the playlist and is skipped.")
    elif skipped:
        notes.append(f"{skipped} requested tracks are already in the playlist and are skipped.")
    return [*lines, *notes, ""] if notes else lines


def _create_lines(operation: CreatePlaylist) -> list[str]:
    lines = [
        f"Create the playlist {_quoted(operation.name)}?",
        "",
        "Asked by an assistant connected to Apple Music MCP.",
        "The playlist is empty and is added to your Apple Music library.",
    ]
    if operation.description:
        lines.append(f"Description: {_quoted(operation.description)}")
    if operation.same_name == 1:
        lines.append("1 playlist with this name already exists. Another one is created.")
    elif operation.same_name:
        lines.append(
            f"{operation.same_name} playlists with this name already exist. Another one is created."
        )
    return [*lines, ""]


def window_text(operation: Operation, host: HostState) -> str:
    """Write the whole text of the window.

    Args:
        operation: The frozen record of the engine.
        host: The state of the hosting app. Only ``PRESENT`` adds the warning.

    Returns:
        The text. Names come from elsewhere: they are cleaned here, and can't add a line.

    Raises:
        ValueError: An ID has characters that could be read as other text.
    """
    if isinstance(operation, AddTracks):
        if not all(map(_PLAIN_ID.fullmatch, [operation.playlist.id, *_ids(operation)])):
            raise ValueError("an ID can't be shown")
        lines = _add_lines(operation)
    else:
        lines = _create_lines(operation)
    if host is HostState.PRESENT:
        lines += [WARNING, ""]
    return "\n".join([*lines, *CLOSING])


def preview_lines(operation: Operation) -> list[str]:
    """Write the preview for the chat: the text of the window, without what is only about it.

    Args:
        operation: The checked record of the engine.

    Returns:
        The lines, without the warning about the hosting app, which no answer may report,
        and without the closing lines, which describe the window.

    Raises:
        ValueError: An ID has characters that could be read as other text.
    """
    lines = window_text(operation, HostState.ABSENT).split("\n")
    return [line for line in lines[: -len(CLOSING)] if line]


def _ids(operation: AddTracks) -> list[str]:
    return [track.id for track in operation.tracks]


def _columns(line: str) -> int:
    return sum(
        0 if char in (_FSI, _PDI) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
        for char in line
    )


def window_height(text: str) -> int:
    """Estimate the height of the window in points, by the size rule of the ADR."""
    rows = sum(max(1, math.ceil(_columns(line) / COLUMNS)) for line in text.split("\n"))
    return rows * ROW_HEIGHT + FRAME


# ---------------------------------------------------------------- macOS


class _Rect(ctypes.Structure):
    _fields_ = [(name, ctypes.c_double) for name in ("x", "y", "width", "height")]


_UTF8: Final = 0x08000100
_CALLER_SESSION: Final = 0xFFFFFFFF
_GRAPHIC_ACCESS: Final = 0x0010
_REMOTE: Final = 0x1000
_MAX_DISPLAYS: Final = 16
# Stands for a lock state that is there and can't be read. The engine takes only a missing
# key (None) or False for an unlocked screen, so this one refuses.
UNREADABLE: Final = "unreadable"


class Mac:
    """Reads the session and the displays. No call asks for a permission or sends an event."""

    def __init__(self, load: Callable[[str], Any] = ctypes.CDLL) -> None:
        """Bind the functions of macOS that are used, and no other.

        Args:
            load: Opens a library by its path.

        Raises:
            OSError: This system has no such library.
            AttributeError: A library does not have a function.
        """
        pointer, integer = ctypes.c_void_p, ctypes.c_int32

        def library(name: str) -> Any:
            return load(f"/System/Library/Frameworks/{name}.framework/{name}")

        def bind(source: Any, name: str, result: Any, *types: Any) -> Any:
            call = getattr(source, name)
            call.restype, call.argtypes = result, list(types)
            return call

        cf, cg = library("CoreFoundation"), library("CoreGraphics")
        self._release = bind(cf, "CFRelease", None, pointer)
        self._type = bind(cf, "CFGetTypeID", ctypes.c_ulong, pointer)
        self._bool_type = bind(cf, "CFBooleanGetTypeID", ctypes.c_ulong)()
        self._bool = bind(cf, "CFBooleanGetValue", ctypes.c_ubyte, pointer)
        self._number_type = bind(cf, "CFNumberGetTypeID", ctypes.c_ulong)()
        self._number = bind(cf, "CFNumberGetValue", ctypes.c_ubyte, pointer, ctypes.c_long, pointer)
        self._make = bind(
            cf, "CFStringCreateWithCString", pointer, pointer, ctypes.c_char_p, ctypes.c_uint32
        )
        self._find = bind(
            cf, "CFDictionaryGetValueIfPresent", ctypes.c_ubyte, pointer, pointer, pointer
        )
        self._session = bind(cg, "CGSessionCopyCurrentDictionary", pointer)
        self._displays = bind(
            cg, "CGGetActiveDisplayList", integer, ctypes.c_uint32, pointer, pointer
        )
        self._bounds = bind(cg, "CGDisplayBounds", _Rect, ctypes.c_uint32)
        self._security = bind(
            library("Security"), "SessionGetInfo", integer, ctypes.c_uint32, pointer, pointer
        )

    def _field(self, dictionary: int, name: str) -> Any:
        """Read a boolean or a whole number. Only a key that is not there gives None."""
        key, value = self._make(None, name.encode(), _UTF8), ctypes.c_void_p()
        if not key:
            return UNREADABLE
        try:
            if not self._find(dictionary, key, ctypes.byref(value)):
                return None
            kind = self._type(value) if value.value else None
            if kind == self._bool_type:
                return self._bool(value) != 0
            number = ctypes.c_int64()
            # 4 is kCFNumberSInt64Type. The call fails if the number does not fit.
            if kind == self._number_type and self._number(value, 4, ctypes.byref(number)):
                return number.value
            return UNREADABLE
        finally:
            self._release(key)

    def session(self) -> Session:
        """Read the graphical session of this process.

        Returns:
            What macOS says. A value of another type is passed on as it is, or as
            ``UNREADABLE``: the engine accepts only the exact ones.
        """
        on_console = user = locked = graphic = remote = None
        if found := self._session():
            try:
                on_console = self._field(found, "kCGSSessionOnConsoleKey")
                user = self._field(found, "kCGSSessionUserIDKey")
                locked = self._field(found, "CGSSessionScreenIsLocked")
            finally:
                self._release(found)
        number, bits = ctypes.c_uint32(), ctypes.c_uint32()
        if self._security(_CALLER_SESSION, ctypes.byref(number), ctypes.byref(bits)) == 0:
            graphic = bool(bits.value & _GRAPHIC_ACCESS)
            remote = bool(bits.value & _REMOTE)
        return Session(on_console, user, locked, graphic, remote)

    def display_height(self) -> float:
        """Return the height of the smallest active display, or 0 if it can't be read."""
        ids, count = (ctypes.c_uint32 * _MAX_DISPLAYS)(), ctypes.c_uint32()
        if self._displays(_MAX_DISPLAYS, ids, ctypes.byref(count)) != 0:
            return 0.0
        if not 0 < count.value <= _MAX_DISPLAYS:
            return 0.0
        return min(float(self._bounds(each).height) for each in ids[: count.value])


# The only four answers of the child, byte for byte.
_HOST_ANSWERS: Final[Mapping[bytes, Host]] = MappingProxyType(
    {
        b'{"controls_interface": false, "posts_events": false}\n': Host(False, False),
        b'{"controls_interface": false, "posts_events": true}\n': Host(False, True),
        b'{"controls_interface": true, "posts_events": false}\n': Host(True, False),
        b'{"controls_interface": true, "posts_events": true}\n': Host(True, True),
    }
)


class MacChecks:
    """The reads that the engine repeats, before, during and after the window."""

    def __init__(
        self, mac: Callable[[], Mac], read: Callable[[Optional[float]], Optional[bytes]]
    ) -> None:
        """Create the checks. Nothing is read.

        Args:
            mac: Gives the reads of the session.
            read: Reads the permissions of the hosting app in a new process, within the
                seconds that it is given.
        """
        self._mac = mac
        self._read = read

    def session(self) -> Session:
        """Read the graphical session."""
        return self._mac().session()

    def host(self, limit: Optional[float] = None) -> Host:
        """Read the permissions of the hosting app. Any other answer leaves both unknown."""
        return _HOST_ANSWERS.get(self._read(limit) or b"", Host(None, None))


class SystemClock:
    """The time. It goes on while the Mac sleeps."""

    def now(self) -> float:
        """Return the seconds since some fixed moment."""
        return time.clock_gettime(time.CLOCK_MONOTONIC)

    def wait(self, news: threading.Condition, seconds: float) -> None:
        """Wait on ``news``, which the caller holds, for at most ``seconds``."""
        news.wait(seconds)


class DialogWindow:
    """The process that draws the window."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        """Watch a process that has just started."""
        self._process = process
        self._answer: Optional[Answer] = None

    def poll(self) -> Optional[Answer]:
        """Return the answer, or None while there is none. Never waits."""
        if self._answer is None and self._process.poll() is not None:
            output, error = self._process.communicate()
            code = self._process.returncode
            # -128 is how AppleScript reports the Cancel button.
            self._answer = Answer(code, output, code == 1 and "(-128)" in error)
        return self._answer

    def close(self) -> None:
        """Close the window if it is open. Calling it again does nothing."""
        for stop in (self._process.terminate, self._process.kill):
            if self._process.poll() is not None:
                break
            stop()
            try:
                self._process.wait(STOP_WAIT)
            except subprocess.TimeoutExpired:
                continue
        self.poll()  # frees the pipes


class DialogChannel:
    """Shows an operation in a window of macOS."""

    def __init__(self, height: Callable[[], float]) -> None:
        """Create the channel. Nothing is read.

        Args:
            height: Gives the height of the smallest display, or 0.
        """
        self._height = height

    def available(self) -> bool:
        """Whether this system has the window at all."""
        return sys.platform == "darwin" and os.access(processes.OSASCRIPT, os.X_OK)

    def fits(self, operation: Operation) -> bool:
        """Whether the whole text is visible. The line about the hosting app always counts."""
        try:
            text, height = window_text(operation, HostState.PRESENT), self._height()
        except (OSError, AttributeError, ValueError):
            return False
        return height > 0 and window_height(text) <= DISPLAY_SHARE * height

    def open(self, operation: Operation, host: HostState) -> Window:
        """Open the window, without waiting for the answer."""
        return DialogWindow(processes.start_window(window_text(operation, host)))


# ---------------------------------------------------------------- the rest


def _facts(operation: Operation) -> dict[str, Any]:
    if isinstance(operation, AddTracks):
        return {"playlist_id": operation.playlist.id, "track_ids": _ids(operation)}
    return {"playlist": operation.name}


class AuditRows:
    """Writes the approvals and how they ended. A row that can't be written raises."""

    def check(self) -> None:
        """Raise if a row could not be written now."""
        audit_log.require_writable()

    def approved(self, operation_id: str, operation: Operation, host: HostState) -> None:
        """Record an approval, with the state of the hosting app at the answer."""
        details = {**_facts(operation), audit_log.HOST_STATE_KEY: host.value}
        audit_log.record("write_approved", details)

    def finished(self, operation_id: str, operation: Operation, status: Status) -> None:
        """Record how an approved operation ended."""
        # One outcome for each of ``track_ids``: the results also hold the tracks that were
        # in the playlist already, which come after them and were not part of the write.
        written = len(operation.tracks) if isinstance(operation, AddTracks) else 1
        details: dict[str, Any] = {
            **_facts(operation),
            "approval_state": status.state.value,
            "approval_outcomes": [outcome.value for _, outcome in status.results[:written]],
        }
        if status.reason:
            details["approval_reason"] = status.reason
        audit_log.record("write_finished", details)


class NotConnected(RuntimeError):
    """A read or a write where no Apple Music was passed."""


class NoLibrary:
    """Stands where the reads before a write will be. It refuses."""

    def playlist(self, playlist_id: str) -> Playlist:
        """Refuse to read a playlist."""
        raise NotConnected("no change is connected")

    def same_name(self, name: str) -> int:
        """Refuse to count playlists."""
        raise NotConnected("no change is connected")


class NoWriter:
    """Stands where the writes will be. It refuses."""

    def create(self, operation: CreatePlaylist, start: ContextManager[None]) -> Outcome:
        """Refuse to create a playlist."""
        raise NotConnected("no change is connected")

    def add(self, operation: AddTracks, track: Track, start: ContextManager[None]) -> Outcome:
        """Refuse to add a track."""
        raise NotConnected("no change is connected")

    def settled(self) -> bool:
        """Say that nothing runs: nothing is ever started here."""
        return True


class NoMusic:
    """Stands where the reads and the writes of ``playlist_changes`` will be. It refuses."""

    def playlists(self) -> Sequence[Listed]:
        """Refuse to list the playlists."""
        raise NotConnected("no change is connected")

    def track_ids(self, playlist_id: str) -> Sequence[str]:
        """Refuse to read a playlist."""
        raise NotConnected("no change is connected")

    def song(self, song_id: str) -> Optional[Song]:
        """Refuse to read a song."""
        raise NotConnected("no change is connected")

    def create(self, name: str, description: str, start: ContextManager[None]) -> str:
        """Refuse to create a playlist."""
        raise NotConnected("no change is connected")

    def add(self, playlist_id: str, song_id: str, start: ContextManager[None]) -> None:
        """Refuse to add a song."""
        raise NotConnected("no change is connected")

    def settled(self) -> bool:
        """Say that nothing runs: nothing is ever started here."""
        return True


@dataclass(frozen=True)
class Parts:
    """What an engine is made of. Tests pass their own; no setting can.

    ``music`` is what the ``playlist`` tool resolves a request with. The default refuses."""

    channel: Channel
    checks: Checks
    clock: Clock
    library: Library
    writer: Writer
    audit: Audit
    folder: Path
    music: Music = field(default_factory=NoMusic)

    def engine(self) -> Engine:
        """Build the engine. Nothing is opened, read or started."""
        return Engine(
            channel=self.channel,
            checks=self.checks,
            clock=self.clock,
            library=self.library,
            writer=self.writer,
            audit=self.audit,
            folder=self.folder,
        )


def production_parts() -> Parts:
    """Return the real parts. Nothing of macOS is loaded, and nothing started, before it is used.

    The folder is in the home of the account as macOS knows it, not in ``HOME``: every
    server of this user has to find the same lock.
    """
    loaded: list[Mac] = []

    def mac() -> Mac:
        if not loaded:
            loaded.append(Mac())
        return loaded[0]

    music = MusicApp()
    # The last one registered runs first: ``server.main`` registers ``Engine.close`` after this,
    # so the track in progress gets its time before the program that writes it is ended.
    atexit.register(music.stop)
    return Parts(
        channel=DialogChannel(lambda: mac().display_height()),
        checks=MacChecks(mac, processes.read_host_permissions),
        clock=SystemClock(),
        library=MusicLibrary(music),
        writer=MusicWriter(music),
        audit=AuditRows(),
        folder=Path(pwd.getpwuid(os.getuid()).pw_dir) / FOLDER_NAME,
        music=music,
    )


def startup_check(level: Level, parts: Parts) -> Optional[str]:
    """Decide whether a server may start with confirmed writes.

    Args:
        level: The permission level in force.
        parts: What the engine will be made of.

    Returns:
        The line to show on standard error, or None if there is nothing to say.

    Raises:
        ValueError: It may not start. The text is for standard error.
    """
    if level.name != "music" or level.ui is not False or level.network is not False:
        raise ValueError(_ONLY_MUSIC)
    if not parts.channel.available():
        raise ValueError("Write mode needs the approval window of macOS, and this system has none.")
    try:
        state = host_state(parts.checks.host())
    except Exception:  # noqa: BLE001 - whatever it is, the state is not known
        state = None
    if state is None:
        raise ValueError(
            "Write mode can't start: the permissions of the app that runs this server could "
            f"not be read. {_ONLY_MUSIC}"
        )
    return HOST_WARNING if state is HostState.PRESENT else None
