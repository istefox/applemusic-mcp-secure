"""Whether an access list of macOS (an ACL) lets somebody change an open file or folder.

The permission bits don't show it: a folder can be 0700 and still have a list that lets
another user write to it. Linux needs none of this, because there the group bits already
include what a list allows.

It only reads, and only from a descriptor, so no link can lead it elsewhere. Any doubt
counts as a yes.
"""

from __future__ import annotations

import ctypes
import errno
import sys
from ctypes import byref, c_int, c_uint32, c_uint64, c_void_p
from functools import lru_cache
from typing import Any, Final

# From <sys/acl.h> of the macOS SDK.
_EXTENDED: Final = 0x100
_FIRST, _NEXT = 0, -1
_ALLOW, _DENY = 1, 2
_MAX_ENTRIES: Final = 128
# Read data, execute, read attributes, read extended attributes, read security, synchronize.
# The rest changes something, or is not known here: writing, deleting, a new owner or list.
_HARMLESS: Final = 1 << 1 | 1 << 3 | 1 << 7 | 1 << 9 | 1 << 11 | 1 << 20


@lru_cache(maxsize=1)
def _library() -> Any:
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    # Without argtypes ctypes passes 32-bit ints, which cuts pointers in half.
    pointer = ctypes.POINTER
    for name, takes, gives in (
        ("acl_get_fd_np", [c_int, c_uint32], c_void_p),
        ("acl_get_entry", [c_void_p, c_int, pointer(c_void_p)], c_int),
        ("acl_get_tag_type", [c_void_p, pointer(c_int)], c_int),
        ("acl_get_permset_mask_np", [c_void_p, pointer(c_uint64)], c_int),
        ("acl_free", [c_void_p], c_int),
    ):
        function = getattr(lib, name)
        function.argtypes, function.restype = takes, gives
    return lib


def allows_change(fd: int) -> bool:
    """Whether an access list may let somebody change what is open.

    It doesn't matter who is named: an entry for the current user counts too, because
    telling the users apart would mean to ask the directory service.

    Args:
        fd: An open file or folder.

    Returns:
        True when an entry allows a change, or when the list can't be judged. False when
        there is no list, when it only denies or lets read, and on other systems.
    """
    if sys.platform != "darwin":
        return False
    try:
        return _allows_change(_library(), fd)
    except Exception:  # noqa: BLE001 - a missing call, or anything else, is a doubt
        return True


def _allows_change(lib: Any, fd: int) -> bool:
    ctypes.set_errno(0)
    found = lib.acl_get_fd_np(fd, _EXTENDED)
    if not found:
        # The descriptor is open, so "does not exist" can only be about the list.
        return ctypes.get_errno() != errno.ENOENT
    try:
        entry, which = c_void_p(), _FIRST
        for _ in range(_MAX_ENTRIES + 1):
            ctypes.set_errno(0)
            if lib.acl_get_entry(found, which, byref(entry)) != 0:
                return ctypes.get_errno() != errno.EINVAL  # this one means "no more"
            which = _NEXT
            tag, allowed = c_int(), c_uint64()
            if lib.acl_get_tag_type(entry, byref(tag)) != 0:
                return True
            if tag.value == _DENY:
                continue
            if lib.acl_get_permset_mask_np(entry, byref(allowed)) != 0:
                return True
            if tag.value != _ALLOW or allowed.value & ~_HARMLESS:
                return True
        return True  # more entries than there can be
    finally:
        lib.acl_free(found)
