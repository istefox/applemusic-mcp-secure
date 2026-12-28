"""``access_list``: what counts as a list that lets somebody change something.

The answers of the system are made up here, so this runs everywhere. Real lists are in
``test_legacy.py``, on macOS only.
"""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from applemusic_mcp import access_list

ALLOW, DENY = 1, 2
# Each permission of <sys/acl.h>, and whether it changes something.
PERMISSIONS = {
    "read_data": (1, False),
    "write_data": (2, True),
    "execute": (3, False),
    "delete": (4, True),
    "append_data": (5, True),
    "delete_child": (6, True),
    "read_attributes": (7, False),
    "write_attributes": (8, True),
    "read_extattributes": (9, False),
    "write_extattributes": (10, True),
    "read_security": (11, False),
    "write_security": (12, True),
    "change_owner": (13, True),
    "synchronize": (20, False),
    "not_known_yet": (40, True),
}


class Library:
    """The calls of libSystem that are used, with a made-up list."""

    def __init__(
        self,
        *entries: tuple[int, int],
        fails: str = "",
        error: int = errno.EINVAL,
        endless: bool = False,
    ) -> None:
        self.entries, self.fails, self.error, self.endless = entries, fails, error, endless
        self.at, self.freed = -1, 0

    def _result(self, name: str) -> int:
        if name != self.fails:
            return 0
        ctypes.set_errno(self.error)
        return -1

    def acl_get_fd_np(self, fd: int, kind: int) -> Optional[int]:
        assert kind == 0x100
        return None if self._result("acl_get_fd_np") else 1234

    def acl_get_entry(self, found: int, which: int, entry: Any) -> int:
        assert found == 1234
        self.at = 0 if which == 0 else self.at + 1
        if self.at >= len(self.entries) and not self.endless:
            ctypes.set_errno(errno.EINVAL)
            return -1
        return self._result("acl_get_entry")

    def acl_get_tag_type(self, entry: Any, tag: Any) -> int:
        tag._obj.value = self.entries[self.at % len(self.entries)][0]
        return self._result("acl_get_tag_type")

    def acl_get_permset_mask_np(self, entry: Any, allowed: Any) -> int:
        allowed._obj.value = self.entries[self.at % len(self.entries)][1]
        return self._result("acl_get_permset_mask_np")

    def acl_free(self, found: int) -> int:
        self.freed += 1
        return 0


@pytest.fixture(autouse=True)
def _on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_list.sys, "platform", "darwin")


def ask(monkeypatch: pytest.MonkeyPatch, library: Library) -> bool:
    monkeypatch.setattr(access_list, "_library", lambda: library)
    answer = access_list.allows_change(3)
    assert library.freed == (library.fails != "acl_get_fd_np")
    return answer


@pytest.mark.parametrize("name", PERMISSIONS)
def test_an_entry_counts_when_it_allows_a_change(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    bit, changes = PERMISSIONS[name]
    assert ask(monkeypatch, Library((ALLOW, 1 << bit))) is changes
    assert ask(monkeypatch, Library((DENY, 1 << bit))) is False


def test_every_entry_is_looked_at(monkeypatch: pytest.MonkeyPatch) -> None:
    read, write = 1 << 1, 1 << 2
    assert ask(monkeypatch, Library((DENY, write), (ALLOW, read), (ALLOW, write)))
    assert not ask(monkeypatch, Library((DENY, write), (ALLOW, read)))
    assert not ask(monkeypatch, Library())


def test_an_entry_of_another_kind_is_a_doubt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ask(monkeypatch, Library((0, 1 << 1)))


def test_a_list_without_an_end_is_a_doubt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ask(monkeypatch, Library((DENY, 0), endless=True))


@pytest.mark.parametrize("error", [errno.EACCES, errno.ENOTSUP, errno.ENOMEM, errno.EBADF, 0])
def test_a_list_that_cannot_be_read_is_a_doubt(monkeypatch: pytest.MonkeyPatch, error: int) -> None:
    assert ask(monkeypatch, Library(fails="acl_get_fd_np", error=error))


def test_no_list_allows_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not ask(monkeypatch, Library(fails="acl_get_fd_np", error=errno.ENOENT))


@pytest.mark.parametrize(
    "call,error",
    [
        ("acl_get_entry", errno.ENOMEM),
        ("acl_get_tag_type", errno.EINVAL),
        ("acl_get_permset_mask_np", errno.EINVAL),
    ],
)
def test_an_entry_that_cannot_be_read_is_a_doubt(
    monkeypatch: pytest.MonkeyPatch, call: str, error: int
) -> None:
    assert ask(monkeypatch, Library((ALLOW, 0), fails=call, error=error))


def test_a_system_without_the_calls_is_a_doubt(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> Any:
        raise AttributeError("acl_get_fd_np")

    monkeypatch.setattr(access_list, "_library", missing)
    assert access_list.allows_change(3)


def test_other_systems_are_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    def never() -> Any:
        raise AssertionError("this library is only on macOS")

    monkeypatch.setattr(access_list, "_library", never)
    monkeypatch.setattr(access_list.sys, "platform", "linux")
    assert access_list.allows_change(3) is False


REAL_PLATFORM = sys.platform


@pytest.mark.skipif(REAL_PLATFORM != "darwin", reason="these calls are only on macOS")
def test_the_real_calls_answer(tmp_path: Path) -> None:
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        assert access_list.allows_change(fd) is False
    finally:
        os.close(fd)
    assert access_list.allows_change(fd) is True  # closed, so nothing can be known
