"""The owner's check of the three reads, against the made-up program of ``test_music_app``."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from applemusic_mcp import confirmation, music_app, processes
from applemusic_mcp.playlist_changes import NoAnswer

from .test_music_app import EDITORIAL, OLD, ROAD, SMART, Program, program  # noqa: F401

pytestmark = pytest.mark.skipif(confirmation.fcntl is None, reason="write mode needs fcntl")

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_music_reads.py"
OPTION = "--read-my-library"
READS = ["playlists", "track_ids", "song"]


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script, loaded without running it."""
    monkeypatch.setattr("sys.path", list(sys.path))  # the script adds to it
    spec = importlib.util.spec_from_file_location("check_music_reads", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # ``dataclasses`` and ``typing`` look a module up by its name.
    monkeypatch.setitem(sys.modules, "check_music_reads", module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def output(script: ModuleType, capfd: pytest.CaptureFixture[str]) -> Callable[[], tuple[int, str]]:
    def run() -> tuple[int, str]:
        code = script.main([OPTION])
        printed = capfd.readouterr()
        assert printed.err == ""
        return code, printed.out

    return run


def test_three_reads_and_nothing_else(program: Program, output: Any) -> None:  # noqa: F811
    before = program.state
    assert output() == (0, "playlists: ok\ntrack_ids: ok\nsong: ok\n")
    assert program.names == READS
    assert [call[2] for call in program.calls] == [[], [ROAD], [OLD]]
    assert program.state == before
    assert {path.name for path in program.folder.iterdir()} == {
        "made_up_music",
        "state.json",
        "calls.txt",
    }


@pytest.mark.parametrize("arguments", [[], ["--help"], [OPTION, "more"], ["--read"]])
def test_without_the_exact_option_nothing_starts(
    program: Program,  # noqa: F811
    script: ModuleType,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    assert script.main(arguments) == 2
    assert OPTION in capsys.readouterr().out
    assert program.calls == []


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("error", "error -1728"),
        ("fail", "error without number"),
        ("cut", "answer not understood"),
        ("bytes", "answer not understood"),
        (["ok<R>a private name<R>"], "answer not understood"),
    ],
)
@pytest.mark.parametrize("name", READS)
def test_a_failure_shows_its_number_and_no_data(
    program: Program, output: Any, name: str, fault: Any, reason: str  # noqa: F811
) -> None:
    program.fault(**{name: fault})
    place = READS.index(name)
    lines = [f"{each}: ok" for each in READS[:place]]
    lines.append(f"{name}: failed, {reason}")
    lines += [f"{each}: not run" for each in READS[place + 1 :]]
    assert output() == (1, "\n".join(lines) + "\n")
    assert program.names == READS[: place + 1]  # one try each


def test_a_slow_program_is_ended(
    program: Program, output: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(music_app, "READ_LIMIT", 3.0)
    program.fault(playlists="hang")
    code, text = output()
    assert code == 1 and text.startswith("playlists: failed, no answer in time\n")
    program.assert_all_gone()


def test_a_program_that_is_not_there(
    output: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(processes, "OSASCRIPT", str(tmp_path / "none"))
    code, text = output()
    assert code == 1 and text.startswith("playlists: failed, not started\n")


def test_without_a_usable_playlist_it_says_so(program: Program, output: Any) -> None:  # noqa: F811
    held = {ROAD: [], SMART: [OLD], EDITORIAL: [OLD]}
    program._save({**program.state, "held": held})
    assert output() == (1, "playlists: ok\ntrack_ids: not run\nsong: not run\n")


def test_a_song_that_is_not_found(program: Program, output: Any) -> None:  # noqa: F811
    program._save({**program.state, "songs": {}})
    assert output() == (1, "playlists: ok\ntrack_ids: ok\nsong: nothing found\n")


def test_the_probe_can_not_write(program: Program, script: ModuleType) -> None:  # noqa: F811
    probe = script.Probe()
    for source in (music_app.CREATE_SCRIPT, music_app.ADD_SCRIPT):
        with pytest.raises(NoAnswer):
            probe._run(source, [], 1.0, nullcontext())
    assert program.calls == []
