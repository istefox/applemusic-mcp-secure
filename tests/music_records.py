"""Run the script that lists the playlists on one of a fixed set of made-up records.

    python -I tests/music_records.py "complete"

It runs on the macOS job of CI only, and takes the name of a case, never a source. The guard of
``conftest`` blocks AppleScript in the test process and has no exception, so this is a program
of its own. The real source runs with three changes: the two reads of the library are made-up
lists, the counts are a number, and every ``tell`` is a ``using terms from``, which takes the
words of Music.app and sends it nothing.

Exit code: the one of ``osascript``, or 2 if nothing was started.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from applemusic_mcp.music_app import PLAYLISTS_SCRIPT  # noqa: E402

Record = dict[str, str]
NORMAL: Record = {
    "class": "user playlist",
    "persistent ID": '"' + "A" * 16 + '"',
    "name": '"Road"',
    "special kind": "none",
    "smart": "false",
    "genius": "false",
    "description": '"For the road"',
}
ADDED: Record = {
    "class": "subscription playlist",
    "persistent ID": '"' + "B" * 16 + '"',
    "name": '"Editorial"',
    "description": '"Chosen"',
}
CHANGES = ("absent", "missing value", "empty")
KIND_KEYS = ("special kind", "smart", "genius", "class")
OTHER_KINDS = {
    "a smart one": {"smart": "true"},
    "a genius one": {"genius": "true"},
    "a folder by kind": {"special kind": "folder"},
    "a folder by class": {"class": "folder playlist"},
    "a built-in one": {"special kind": "Purchased Music"},
}


def _changed(given: Record, key: str, change: str) -> Record:
    if change == "absent":
        return {each: value for each, value in given.items() if each != key}
    return {**given, key: '""' if change == "empty" else change}


def _cases() -> dict[str, tuple[list[Record], list[Record]]]:
    cases = {"complete": ([NORMAL], [ADDED])}
    for change in CHANGES:
        cases[f"description {change}"] = (
            [_changed(NORMAL, "description", change), NORMAL],
            [_changed(ADDED, "description", change), ADDED],
        )
        for key in ("persistent ID", "name"):
            # After a good one, so that a list cut short would show.
            cases[f"user {key} {change}"] = ([NORMAL, _changed(NORMAL, key, change)], [ADDED])
            cases[f"added {key} {change}"] = ([NORMAL], [ADDED, _changed(ADDED, key, change)])
    for key in KIND_KEYS:
        for change in ("absent", "missing value"):
            cases[f"{key} {change}"] = ([_changed(NORMAL, key, change)], [])
    for name, change_ in OTHER_KINDS.items():
        cases[name] = ([{**NORMAL, **change_}], [])
    # The control: the description is read straight from the record.
    cases[CONTROL] = ([_changed(NORMAL, "description", "absent")], [])
    return cases


CONTROL = "direct read"
CASES = _cases()


def _listed(records: list[Record]) -> str:
    each = (
        "{" + ", ".join(f"{key}:{value}" for key, value in one.items()) + "}" for one in records
    )
    return "{" + ", ".join(each) + "}"


def source_of(case: str) -> str:
    """The real source with the records of a case in place of the library."""
    users, added = CASES[case]
    source = PLAYLISTS_SCRIPT
    for old, new, times in (
        ("item 1 of argv", '"<F>"', 1),
        ("item 2 of argv", '"<R>"', 1),
        ("properties of every user playlist", _listed(users), 1),
        ("properties of every subscription playlist", _listed(added), 1),
        ("count of tracks of user playlist id (id of r)", "7", 1),
        ("count of tracks of subscription playlist id (id of r)", "7", 1),
        ('tell application "Music"', 'using terms from application "Music"', 3),
        ("end tell", "end using terms from", 3),
    ):
        if source.count(old) != times:
            raise ValueError(f"the script has changed: {old}")
        source = source.replace(old, new)
    if case == CONTROL:
        source = source.replace("my descriptionOf(contents of r)", "my plainText(description of r)")
    return source


def sends_nothing(source: str) -> bool:
    """Whether nothing in a source can reach an app or start a program."""
    rest = source.replace('using terms from application "Music"', "")
    words = r"\b(?:tell|application|app|script|display|open|activate|launch|use|current)\b|«"
    return re.search(words, rest, re.IGNORECASE) is None


def main(arguments: list[str]) -> int:
    """Run one case, on the macOS job of CI only."""
    if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true":
        return 2
    if len(arguments) != 1 or arguments[0] not in CASES:
        return 2
    source = source_of(arguments[0])
    if not sends_nothing(source):
        return 2
    return subprocess.run(["/usr/bin/osascript", "-e", source], timeout=60).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
