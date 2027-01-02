"""The script that lists the playlists, on made-up records in place of Music.app.

``test_music_app`` replaces the whole program, so it can't show what AppleScript does with a
record that lacks a property. ``music_records`` runs the real source on the macOS job of CI. It
can't show which properties the real Music.app leaves out.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

from applemusic_mcp import music_app, processes

from . import music_records
from .music_records import CASES, CHANGES, CONTROL, KIND_KEYS, OTHER_KINDS, source_of

on_macos_ci = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true",
    reason="runs AppleScript, on the macOS job of CI only",
)


def run(case: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", music_records.__file__, case],
        capture_output=True,
        text=True,
        timeout=90,
    )


def rows(case: str) -> list[list[str]]:
    done = run(case)
    assert done.returncode == 0, done.stderr
    first, *found, rest = done.stdout.removesuffix("\n").split("<R>")
    assert (first, rest) == ("ok", "")
    return [each.split("<F>") for each in found]


def assert_ends_with_no_answer(case: str) -> None:
    done = run(case)
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.rstrip().endswith("(-1728)")


# ---- on every system


@pytest.mark.parametrize("source", [source_of("complete"), "return 1"])
def test_the_guard_blocks_every_source_here_too(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Neither CI nor a harmless source opens it, not even the one that ``music_records`` runs."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(pytest.fail.Exception, match="Blocked real AppleScript"):
        subprocess.run(["/usr/bin/osascript", "-e", source])


@pytest.mark.parametrize(
    ("platform", "ci", "arguments"),
    [
        ("darwin", "", ["complete"]),
        ("darwin", "false", ["complete"]),
        ("linux", "true", ["complete"]),
        ("darwin", "true", []),
        ("darwin", "true", ["return 1"]),
        ("darwin", "true", ["complete", "return 1"]),
    ],
)
def test_the_program_starts_nothing_else(
    monkeypatch: pytest.MonkeyPatch, platform: str, ci: str, arguments: list[str]
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("GITHUB_ACTIONS", ci)
    # The guard of ``conftest`` would fail the test if this started AppleScript.
    assert music_records.main(arguments) == 2


@pytest.mark.parametrize("case", CASES)
def test_no_case_reaches_an_app(case: str) -> None:
    source = source_of(case)
    assert music_records.sends_nothing(source)
    assert "tell" not in re.findall(r"\w+", source)


@pytest.mark.parametrize(
    "source",
    [
        *(getattr(music_app, name) for name in dir(music_app) if name.endswith("_SCRIPT")),
        processes.WINDOW_SCRIPT,
        'application "Music" is running',
        "tell me to activate",
        'do shell script "id"',
        'run script "1"',
    ],
)
def test_a_source_that_could_reach_one_is_recognized(source: str) -> None:
    assert not music_records.sends_nothing(source)


def test_an_optional_property_is_read_in_one_place() -> None:
    """Read straight from the record, a missing one would end the whole list."""
    body, _ = music_app.PLAYLISTS_SCRIPT.split("end run")
    for name in ("description", *KIND_KEYS):
        assert f"{name} of r" not in body
    assert body.count("my descriptionOf(contents of r)") == 2
    assert body.count("my kindOf(contents of r)") == 1
    # An ID or a name that is missing must not become an empty text.
    for name in ("persistent ID", "name"):
        assert body.count(f"{name} of r") == body.count(f"my identityOf({name} of r)") == 2


# ---- on the macOS job of CI


@on_macos_ci
def test_a_complete_record() -> None:
    assert rows("complete") == [
        ["A" * 16, "Road", "normal", "7", "For the road"],
        ["B" * 16, "Editorial", "apple_music", "7", "Chosen"],
    ]


@on_macos_ci
@pytest.mark.parametrize("change", CHANGES)
def test_a_playlist_without_a_description_has_an_empty_one(change: str) -> None:
    found = rows(f"description {change}")
    assert [row[4] for row in found] == ["", "For the road", "", "Chosen"]
    assert [row[2] for row in found] == ["normal", "normal", "apple_music", "apple_music"]


@on_macos_ci
def test_the_records_here_show_the_error_of_a_direct_read() -> None:
    """The control: without the handler, the same record ends the script with -1728."""
    assert_ends_with_no_answer(CONTROL)


@on_macos_ci
@pytest.mark.parametrize("key", KIND_KEYS)
@pytest.mark.parametrize("change", ["absent", "missing value"])
def test_a_playlist_that_does_not_tell_its_kind_is_never_normal(key: str, change: str) -> None:
    (row,) = rows(f"{key} {change}")
    assert row[2] in ("unknown", "built_in")


@on_macos_ci
@pytest.mark.parametrize("case", OTHER_KINDS)
def test_the_other_kinds(case: str) -> None:
    (row,) = rows(case)
    assert row[2] == ("smart" if case == "a smart one" else "built_in")


@on_macos_ci
@pytest.mark.parametrize("where", ["user", "added"])
@pytest.mark.parametrize("key", ["persistent ID", "name"])
@pytest.mark.parametrize("change", CHANGES)
def test_a_playlist_without_an_identity_ends_the_list(where: str, key: str, change: str) -> None:
    """Leaving it out in silence could hide a playlist with the same name."""
    assert_ends_with_no_answer(f"{where} {key} {change}")
