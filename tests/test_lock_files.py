"""``paths.Folder.open_lock`` when several programs create the lock file together.

The number of tries is limited, and each one checks the file. Only macOS reports a
missing file here by itself; most tests put that error in by hand, on any system.
"""

from __future__ import annotations

import errno
import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

import pytest

from applemusic_mcp import audit_log, paths

pytestmark = pytest.mark.skipif(os.name != "posix", reason="folders open only on POSIX")

LOCK = "made-up.lock"
WAIT = 30.0


@pytest.fixture
def folder(tmp_path: Path) -> paths.Folder:
    """A private folder with no lock file. No link in its path: /var is one on macOS."""
    made = paths.Folder(Path(os.path.realpath(tmp_path)) / "locks")
    made.ensure()
    return made


def fail_creation(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    times: int,
    code: int = errno.ENOENT,
    then: Optional[Callable[[], Any]] = None,
) -> list[int]:
    """Make the first ``times`` openings that may create ``name`` fail with ``code``.

    Args:
        monkeypatch: The fixture of the test.
        name: The file name to look for.
        times: How many openings fail.
        code: The error of the system.
        then: Called after each failure, as if another program was at work.

    Returns:
        A list that gets the flags of each opening.
    """
    real, seen = os.open, []

    def fake(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if path != name or not flags & os.O_CREAT:
            return real(path, flags, mode, **kwargs)
        seen.append(flags)
        if len(seen) <= times:
            if then:
                then()
            raise OSError(code, os.strerror(code), name)
        return real(path, flags, mode, **kwargs)

    monkeypatch.setattr(paths.os, "open", fake)
    return seen


def test_threads_that_create_one_lock_file_all_open_it(tmp_path: Path) -> None:
    threads, rounds = 8, 200
    base = Path(os.path.realpath(tmp_path))
    for number in range(rounds):
        folder = paths.Folder(base / str(number))
        folder.ensure()
        start = threading.Barrier(threads)
        opened: list[int] = []
        errors: list[BaseException] = []

        def work() -> None:
            try:
                start.wait(WAIT)
                opened.append(folder.open_lock(LOCK))
            except BaseException as exc:  # noqa: BLE001 - reported by the test
                errors.append(exc)

        workers = [threading.Thread(target=work, daemon=True) for _ in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(WAIT)
        try:
            assert errors == [] and len(opened) == threads, f"round {number}"
            found = [os.fstat(fd) for fd in opened]
            # Two files under one name would be two locks.
            assert len({(info.st_dev, info.st_ino) for info in found}) == 1
            for info in found:
                assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                assert info.st_nlink == 1 and info.st_uid == os.geteuid()
        finally:
            for fd in opened:
                os.close(fd)


def test_a_short_failure_is_tried_again(
    folder: paths.Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = fail_creation(monkeypatch, LOCK, times=4)
    fd = folder.open_lock(LOCK)
    try:
        assert len(seen) == 5
        assert os.fstat(fd).st_ino == (folder.path / LOCK).stat().st_ino
    finally:
        os.close(fd)
    assert all(flags & os.O_NOFOLLOW for flags in seen)


def test_a_file_that_stays_missing_is_an_error(
    folder: paths.Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = fail_creation(monkeypatch, LOCK, times=1000)
    with pytest.raises(FileNotFoundError) as error:
        folder.open_lock(LOCK)
    assert len(seen) == 5
    assert LOCK not in str(error.value)


@pytest.mark.parametrize("code", [errno.EACCES, errno.ENOSPC, errno.EMFILE, errno.EIO])
def test_another_error_is_not_tried_again(
    folder: paths.Folder, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    seen = fail_creation(monkeypatch, LOCK, times=1, code=code)
    with pytest.raises(OSError) as error:
        folder.open_lock(LOCK)
    assert error.value.errno == code and len(seen) == 1


def test_a_missing_folder_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = fail_creation(monkeypatch, LOCK, times=0)
    absent = Path(os.path.realpath(tmp_path)) / "absent"
    with pytest.raises(FileNotFoundError):
        paths.Folder(absent).open_lock(LOCK)
    assert seen == [] and not absent.exists()


@pytest.mark.parametrize("kind", ["link", "dangling link", "hard link", "folder", "pipe"])
def test_what_appears_between_two_tries_is_checked(
    folder: paths.Folder, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    outside, place = tmp_path / "outside.txt", folder.path / LOCK
    outside.write_text("private")

    def appear() -> None:
        if kind == "link":
            place.symlink_to(outside)
        elif kind == "dangling link":
            place.symlink_to(tmp_path / "absent.txt")
        elif kind == "hard link":
            os.link(outside, place)
        elif kind == "folder":
            place.mkdir()
        else:
            os.mkfifo(place)

    seen = fail_creation(monkeypatch, LOCK, times=1, then=appear)
    with pytest.raises(paths.PathRefused):
        folder.open_lock(LOCK)
    assert len(seen) == 2
    assert outside.read_text() == "private" and not (tmp_path / "absent.txt").exists()


def test_a_lock_file_open_to_others_is_made_private_on_the_next_try(
    folder: paths.Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = folder.path / LOCK

    def appear() -> None:
        place.touch()
        place.chmod(0o644)

    fail_creation(monkeypatch, LOCK, times=1, then=appear)
    os.close(folder.open_lock(LOCK))
    assert stat.S_IMODE(place.stat().st_mode) == 0o600


@pytest.mark.parametrize("times, rows", [(1, 1), (1000, 0)])
def test_the_audit_log_keeps_its_row_after_a_short_failure(
    mock_audit_log_for_all_tests: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    times: int,
    rows: int,
) -> None:
    log = mock_audit_log_for_all_tests
    fail_creation(monkeypatch, log.with_suffix(".lock").name, times=times)
    audit_log.log_action("rating", {})  # never an exception for the caller
    assert (len(log.read_text().splitlines()) if log.exists() else 0) == rows
    assert ("Failed to write audit log" in caplog.text) is (rows == 0)
