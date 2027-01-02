#!/usr/bin/env python3
"""Run the three read scripts of write mode against the real Music.app, one time each.

For the owner of a Mac, before a trial of ``serve --allow-writes``. The test suite never
reaches Music.app, so it can't show how the real one answers.

    python3 -I scripts/check_music_reads.py --read-my-library

It reads the library and changes nothing: only the three read scripts can start. It prints one
line for each of them, with ``ok`` or with the reason and the error number. Names, IDs and the
messages of Music.app are never printed or saved. It starts no server and needs no package.

Exit code: 0 all three ok, 1 at least one not, 2 the option is missing.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ContextManager, Final, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from applemusic_mcp import music_app, processes  # noqa: E402
from applemusic_mcp.playlist_changes import Kind, Listed, NoAnswer  # noqa: E402

OPTION: Final = "--read-my-library"
_READS: Final = (
    music_app.PLAYLISTS_SCRIPT,
    music_app.TRACK_IDS_SCRIPT,
    music_app.SONG_SCRIPT,
)
# ``osascript`` ends its message with the number, whatever the language. What stands before it
# can hold names, so nothing else is taken.
_NUMBER: Final = re.compile(rb"\((-?[0-9]{1,6})\)\s*\Z")


class Probe(music_app.MusicApp):
    """The port of the server, which also keeps why the last script failed."""

    def __init__(self) -> None:
        """Create the probe. Nothing is started."""
        super().__init__()
        self.reason = ""

    def _run(
        self, script: str, arguments: Sequence[str], limit: float, start: ContextManager[None]
    ) -> bytes:
        # The server throws the error text away. Here its number is needed, so this starts the
        # program in its own way, with the same source, arguments and limit.
        if script not in _READS:
            raise NoAnswer("only reads can start here")
        processes.check_script(script)
        self.reason = "answer not understood"  # unless one of the cases below is the reason
        try:
            done = subprocess.run(
                [processes.OSASCRIPT, "-e", script, *arguments],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=limit,
                cwd="/",
                env={"PATH": "/usr/bin:/bin", "LC_CTYPE": "UTF-8"},
            )
        except subprocess.TimeoutExpired:
            self.reason = "no answer in time"
            raise NoAnswer("too slow") from None
        except OSError:
            self.reason = "not started"
            raise NoAnswer("not started") from None
        if done.returncode != 0:
            number = _NUMBER.search(done.stderr)
            self.reason = f"error {number.group(1).decode()}" if number else "error without number"
            raise NoAnswer("failed")
        return done.stdout


def check(probe: Probe) -> list[tuple[str, str]]:
    """Run the three reads. The later ones use what the earlier ones found.

    Args:
        probe: The port to read with.

    Returns:
        The name of each read and its outcome: ``ok``, or a fixed text with at most a number.
    """
    outcomes: list[tuple[str, str]] = []

    def read(name: str, call: Callable[[], Any]) -> Any:
        probe.reason = ""
        try:
            value = call()
        except Exception:  # noqa: BLE001 - its text is not printed, it could hold a name
            outcomes.append((name, f"failed, {probe.reason or 'unexpected'}"))
            return None
        outcomes.append((name, "ok" if value else "nothing found"))
        return value

    listed: Optional[Sequence[Listed]] = read("playlists", probe.playlists)
    # The shortest one that could get tracks: these are the ones that write mode reads.
    usable = [each for each in listed or () if each.kind is Kind.NORMAL and each.track_count]
    if not usable:
        return [*outcomes, ("track_ids", "not run"), ("song", "not run")]
    chosen = min(usable, key=lambda each: each.track_count).id
    tracks: Optional[Sequence[str]] = read("track_ids", lambda: probe.track_ids(chosen))
    if not tracks:
        return [*outcomes, ("song", "not run")]
    first = tracks[0]
    read("song", lambda: probe.song(first))
    return outcomes


def main(arguments: Sequence[str]) -> int:
    """Print one line for each read.

    Args:
        arguments: The command line, without the name of the program.

    Returns:
        The exit code.
    """
    if list(arguments) != [OPTION]:
        print(f"This reads your Music library and changes nothing. To run it, add {OPTION}")
        return 2
    outcomes = check(Probe())
    for name, outcome in outcomes:
        print(f"{name}: {outcome}")
    return 0 if all(outcome == "ok" for _, outcome in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
