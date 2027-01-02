"""Music.app, as far as the two confirmed changes need it (docs/adr/0002-write-confirmation.md).

``MusicApp`` is the real ``playlist_changes.Music``. Only ``confirm_dialog.production_parts``
makes one, for a server started with the option for confirmed writes, and making it starts
nothing. It can read the playlists, the tracks of one and one song of the library, create an
empty playlist and add one song to a playlist. No script here deletes or replaces anything.

Every call is one new ``osascript`` with one constant script. What comes from outside is an
argument, never part of the source. Every call has a limit of its own. When it passes, the
program is killed and collected before the call returns. If the system is late in ending it,
the call returns all the same, but nothing else is started and ``settled`` is false until the
program is known to be gone: the engine keeps its lock for that long. What Music.app had
already received can still take effect: such a write is reported as an error that leaves its
effect open, and nothing is tried again.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import threading
from collections.abc import Sequence
from contextlib import nullcontext
from typing import ContextManager, Final, Optional

from . import policy, processes
from .playlist_changes import Kind, Listed, NoAnswer, NotWritten, Song

# In seconds, for one call. One track takes five reads and one write, and the engine looks at
# its own limit (``confirmation.EXECUTION``) only between two tracks, so all six have to fit
# well inside it. The scripts give each request to Music.app two seconds less.
READ_LIMIT: Final = 30.0
WRITE_LIMIT: Final = 20.0
# For the end of a program that was killed. After this the call returns, and the program is
# kept as one that may still be there.
REAP_LIMIT: Final = 5.0

_PERSISTENT_ID: Final = re.compile(r"[0-9A-F]{16}")
_COUNT: Final = re.compile(r"[0-9]{1,9}")
_DONE: Final = "ok"
_REFUSED: Final = "refused"

# Fields and rows are joined with two marks that are new and random in every call, so that no
# name can look like the end of a field.
_JOINED: Final = """
on joined(partList, theMark)
	set AppleScript's text item delimiters to theMark
	set joinedText to partList as text
	set AppleScript's text item delimiters to ""
	return joinedText
end joined

on plainText(theValue)
	if theValue is missing value then return ""
	return theValue as text
end plainText
"""

# Music.app leaves a property out of the record of some playlists, and then reading it is an
# error. Only error -1728, "can't get", means that: every other one still ends the script.
# A missing description is an empty one. What decides the kind has to be there: "normal" needs
# all four answers, so a playlist that doesn't tell what it is never gets tracks. A missing ID,
# name or count still ends the script, because without them no playlist can be told apart. An
# ID or a name that is "missing value" or empty counts as missing too.
_FROM_RECORD: Final = """
on identityOf(theValue)
	if theValue is missing value then error number -1728
	set theText to theValue as text
	if theText is "" then error number -1728
	return theText
end identityOf

on descriptionOf(theRecord)
	tell application "Music"
		try
			return my plainText(description of theRecord)
		on error number errorNumber
			if errorNumber is not -1728 then error number errorNumber
		end try
	end tell
	return ""
end descriptionOf

on kindOf(theRecord)
	tell application "Music"
		try
			if smart of theRecord is true then return "smart"
			if special kind of theRecord is not none then return "built_in"
			if class of theRecord is not user playlist then return "built_in"
			if genius of theRecord is true then return "built_in"
			if genius of theRecord is false and smart of theRecord is false then return "normal"
		on error number errorNumber
			if errorNumber is not -1728 then error number errorNumber
		end try
	end tell
	return "unknown"
end kindOf
"""

PLAYLISTS_SCRIPT: Final = """on run argv
	set fieldMark to item 1 of argv
	set rowMark to item 2 of argv
	set outRows to {"ok"}
	with timeout of 28 seconds
		tell application "Music"
			set userLists to properties of every user playlist
			repeat with r in userLists
				set kindWord to my kindOf(contents of r)
				set trackTotal to count of tracks of user playlist id (id of r)
				set end of outRows to my joined({my identityOf(persistent ID of r), my identityOf(name of r), kindWord, trackTotal as text, my descriptionOf(contents of r)}, fieldMark)
			end repeat
			set addedLists to properties of every subscription playlist
			repeat with r in addedLists
				set trackTotal to count of tracks of subscription playlist id (id of r)
				set end of outRows to my joined({my identityOf(persistent ID of r), my identityOf(name of r), "apple_music", trackTotal as text, my descriptionOf(contents of r)}, fieldMark)
			end repeat
		end tell
	end timeout
	return my joined(outRows, rowMark) & rowMark
end run
""" + _FROM_RECORD + _JOINED  # noqa: E501 - AppleScript has no shorter way to write a list

TRACK_IDS_SCRIPT: Final = """on run argv
	set rowMark to item 2 of argv
	set wantedID to item 3 of argv
	set outRows to {"ok"}
	with timeout of 28 seconds
		tell application "Music"
			set foundLists to (every user playlist whose persistent ID is wantedID)
			if (count of foundLists) is not 1 then error "no single playlist"
			set theList to item 1 of foundLists
			if (count of tracks of theList) > 0 then
				set outRows to outRows & ((persistent ID of every track of theList) as list)
			end if
		end tell
	end timeout
	return my joined(outRows, rowMark) & rowMark
end run
""" + _JOINED

SONG_SCRIPT: Final = """on run argv
	set fieldMark to item 1 of argv
	set rowMark to item 2 of argv
	set wantedID to item 3 of argv
	set outRows to {"ok"}
	with timeout of 28 seconds
		tell application "Music"
			set foundSongs to (every track of library playlist 1 whose persistent ID is wantedID)
			repeat with t in foundSongs
				set end of outRows to my joined({persistent ID of t, my plainText(name of t), my plainText(artist of t), my plainText(album of t)}, fieldMark)
			end repeat
		end tell
	end timeout
	return my joined(outRows, rowMark) & rowMark
end run
""" + _JOINED  # noqa: E501 - AppleScript has no shorter way to write a list

CREATE_SCRIPT: Final = """on run argv
	set rowMark to item 2 of argv
	set newName to item 3 of argv
	set newText to item 4 of argv
	with timeout of 18 seconds
		tell application "Music"
			if newText is "" then
				set theList to make new user playlist with properties {name:newName}
			else
				set theList to make new user playlist with properties {name:newName, description:newText}
			end if
			set newID to persistent ID of theList
		end tell
	end timeout
	return "ok" & rowMark & newID & rowMark
end run
"""  # noqa: E501 - AppleScript has no shorter way to write a list

# It says "refused" only before the one statement that writes. After that, every error is an
# exit code other than 0, which leaves the effect open.
ADD_SCRIPT: Final = """on run argv
	set rowMark to item 2 of argv
	set listID to item 3 of argv
	set songID to item 4 of argv
	with timeout of 18 seconds
		tell application "Music"
			try
				set foundLists to (every user playlist whose persistent ID is listID)
				set foundSongs to (every track of library playlist 1 whose persistent ID is songID)
				if (count of foundLists) is not 1 then return "refused" & rowMark
				if (count of foundSongs) is not 1 then return "refused" & rowMark
				set theList to item 1 of foundLists
				set theSong to item 1 of foundSongs
				if special kind of theList is not none then return "refused" & rowMark
				if class of theList is not user playlist then return "refused" & rowMark
				if genius of theList then return "refused" & rowMark
				if smart of theList then return "refused" & rowMark
			on error
				return "refused" & rowMark
			end try
			duplicate theSong to theList
		end tell
	end timeout
	return "ok" & rowMark
end run
"""


class _NotStarted(NoAnswer):
    """No program was started, so nothing can have changed."""


def _is_persistent_id(value: str) -> bool:
    return _PERSISTENT_ID.fullmatch(value) is not None


def _checked_id(value: str) -> str:
    """Return an ID that Music.app sent, if it has the form of one."""
    if not _is_persistent_id(value):
        raise NoAnswer("Music.app sent an ID in an unknown form")
    return value


class MusicApp:
    """The reads and the two writes, each with one program that ends before the call does."""

    def __init__(self) -> None:
        """Create the port. Nothing is started, and Music.app is not asked anything."""
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[bytes]] = set()
        # Those of them that were killed and not seen to end in time.
        self._late: set[subprocess.Popen[bytes]] = set()
        self._stopped = False

    def stop(self) -> None:
        """End what is running and start nothing more. For the end of the server.

        ``Engine.close`` waits for the track in progress for less than ``WRITE_LIMIT``. What
        is still running after that must not outlive the server.
        """
        with self._lock:
            self._stopped = True
            for child in self._running:
                child.kill()

    def settled(self) -> bool:
        """Whether every program that was killed is known to be gone. Never waits."""
        with self._lock:
            return not self._any_late()

    def _any_late(self) -> bool:
        """Collect what has ended since. The caller holds the lock."""
        for child in tuple(self._late):
            if child.poll() is not None:
                self._late.discard(child)
                self._running.discard(child)
        return bool(self._late)

    # ---- reads

    def playlists(self) -> Sequence[Listed]:
        """List the playlists of the user and those added from Apple Music."""
        found = []
        for row in self._ask(PLAYLISTS_SCRIPT, READ_LIMIT):
            if len(row) != 5 or not _COUNT.fullmatch(row[3]):
                raise NoAnswer("Music.app sent a playlist in an unknown form")
            list_id, name, word, count, description = row
            if not name:  # the script refuses it too: nobody could tell what they approve
                raise NoAnswer("Music.app sent a playlist without a name")
            try:
                kind = Kind(word)
            except ValueError:
                raise NoAnswer("Music.app sent a playlist of an unknown kind") from None
            # Music.app has no property that says "editable": the kind is all there is.
            normal = kind is Kind.NORMAL
            found.append(Listed(_checked_id(list_id), name, kind, normal, int(count), description))
        return found

    def track_ids(self, playlist_id: str) -> Sequence[str]:
        """Read the persistent IDs of the tracks of one playlist, in order."""
        if not _is_persistent_id(playlist_id):
            raise NoAnswer("this is not the ID of a playlist")
        rows = self._ask(TRACK_IDS_SCRIPT, READ_LIMIT, playlist_id)
        if any(len(row) != 1 for row in rows):
            raise NoAnswer("Music.app sent a track in an unknown form")
        return [_checked_id(row[0]) for row in rows]

    def song(self, song_id: str) -> Optional[Song]:
        """Read one song of the library. The catalog is never asked: it needs the network."""
        if not _is_persistent_id(song_id):
            return None
        rows = self._ask(SONG_SCRIPT, READ_LIMIT, song_id)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 4:
            raise NoAnswer("Music.app sent a song in an unknown form")
        found_id, title, artist, album = rows[0]
        # No edition: Music.app doesn't tell a script whether a song is explicit, and a guess
        # would end up in the window.
        return Song(_checked_id(found_id), title, artist, album, in_library=True)

    # ---- writes

    def create(self, name: str, description: str, start: ContextManager[None]) -> str:
        """Create an empty playlist, one time.

        Args:
            name: Its name.
            description: Its description, which may be empty.
            start: Entered around the start of the program. An error of it passes, and then
                nothing was started.

        Returns:
            Its persistent ID.

        Raises:
            NotWritten: Nothing was started.
            NoAnswer: It may exist all the same.
        """
        rows = self._write(CREATE_SCRIPT, start, name, description)
        if len(rows) != 1 or len(rows[0]) != 1:
            raise NoAnswer("Music.app did not send the ID of the new playlist")
        return _checked_id(rows[0][0])

    def add(self, playlist_id: str, song_id: str, start: ContextManager[None]) -> None:
        """Add one song of the library to the end of a normal playlist, one time.

        Args:
            playlist_id: The exact ID of the playlist.
            song_id: The exact ID of the song.
            start: As in ``create``.

        Raises:
            NotWritten: Nothing was started, or the script stopped before its write.
            NoAnswer: The song may be there all the same.
        """
        if not _is_persistent_id(playlist_id) or not _is_persistent_id(song_id):
            raise NotWritten("this is not an exact ID")
        if self._write(ADD_SCRIPT, start, playlist_id, song_id):
            raise NoAnswer("Music.app sent something else")

    def _write(self, script: str, start: ContextManager[None], *arguments: str) -> list[list[str]]:
        # The last look, whoever calls: a read-only server, and a tool call that prepares a
        # change, never get past it.
        confirmed = policy.current_mode() is policy.Mode.CONFIRMED_WRITES
        if not confirmed or policy.in_read_only_call():
            raise NotWritten("this server only reads here")
        try:
            return self._ask(script, WRITE_LIMIT, *arguments, start=start)
        except _NotStarted as no:
            raise NotWritten("nothing was started") from no

    # ---- one program

    def _ask(
        self,
        script: str,
        limit: float,
        *arguments: str,
        start: Optional[ContextManager[None]] = None,
    ) -> list[list[str]]:
        """Run one script and return the rows after its first word.

        Raises:
            _NotStarted: There was no program.
            NotWritten: The script says that it stopped before its write.
            NoAnswer: It failed, was too slow or sent something that is not understood. The
                text never holds what the program printed.
        """
        field, row = secrets.token_hex(16), secrets.token_hex(16)
        output = self._run(script, [field, row, *arguments], limit, start or nullcontext())
        try:
            text = output.decode("utf-8")
        except UnicodeDecodeError:
            raise NoAnswer("Music.app sent text that can't be read") from None
        # ``osascript`` ends its output with one line feed. Without the last mark the answer
        # was cut, and a shorter list is a wrong one.
        *rows, rest = text.removesuffix("\n").split(row)
        if rest or not rows or rows[0] not in (_DONE, _REFUSED):
            raise NoAnswer("Music.app sent an incomplete answer")
        if rows[0] == _REFUSED:
            if script is ADD_SCRIPT and len(rows) == 1:
                raise NotWritten("Music.app no longer has this playlist or this song")
            raise NoAnswer("Music.app sent an answer that does not belong here")
        return [each.split(field) for each in rows[1:]]

    def _run(
        self, script: str, arguments: Sequence[str], limit: float, start: ContextManager[None]
    ) -> bytes:
        with self._lock:  # so that ``stop`` can't miss a program that is just starting
            if self._stopped:
                raise _NotStarted("the server is ending")
            if self._any_late():
                raise _NotStarted("an earlier program may still be there")
            try:
                with start:  # the last thing before the program, after every wait
                    child = processes.start_music(script, arguments)
            # ValueError: a text that can't be an argument, for example with a zero in it.
            except (OSError, ValueError, subprocess.SubprocessError):
                raise _NotStarted("the program did not start") from None
            self._running.add(child)
        try:
            output, _ = child.communicate(timeout=limit)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise NoAnswer("Music.app did not answer in time") from None
        finally:
            self._end(child)
        if child.returncode != 0:
            raise NoAnswer(f"the request to Music.app ended with code {child.returncode}")
        return output

    def _end(self, child: subprocess.Popen[bytes]) -> None:
        """Kill a program that still runs, and collect it, before the call returns.

        One that can't be collected in time is kept: see ``settled``.
        """
        try:
            if child.returncode is None:
                child.kill()
                try:
                    child.wait(REAP_LIMIT)
                except subprocess.TimeoutExpired:
                    pass  # killed is not gone: the system can be late in ending it
            if child.stdout is not None:
                child.stdout.close()
        finally:
            with self._lock:
                if child.returncode is None:
                    self._late.add(child)
                else:
                    self._running.discard(child)
