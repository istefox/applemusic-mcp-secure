"""Filesystem roots for all persistent state — env-overridable.

Three roots, matching the three things the tool stores:
  - config  (~/.config/applemusic-mcp)    : credentials, config.json, the .p8 key
  - data    (~/.applemusic-mcp)            : the Chrome profile (signed-in session)
  - cache   (~/.cache/applemusic-mcp)      : track cache, exports, snapshots, audit log

Precedence per root: the root-specific env var wins, else ``APPLEMUSIC_MCP_HOME``
relocates all three under one base, else the platform default under ``$HOME``.

Why this exists: the paths were hardcoded to ``Path.home()`` with no override, which
(a) let the test suite write into the user's real dirs and (b) gave users no way to
relocate data. Honoring env here unblocks full test isolation (point one base at a
temp dir) and a clean ``reset --all`` / uninstall.

A root that this application creates itself gets an ownership marker, the only proof
``reset --all`` accepts before it deletes a whole directory (see ``full_reset``).
Nothing else depends on the marker.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Final

# No dot in the name: the export list shows every "*.*" file of the cache root.
MARKER_NAME: Final = "applemusic-mcp-owner"
_MARKER_VERSION: Final = 1
_MARKER_MAX_BYTES: Final = 4096

# In the order of ``all_state_dirs``.
ROLES: Final = ("config", "data", "cache")

# 0 where the platform has no such flag; ``full_reset`` refuses to run there.
OPEN_DIR_FLAGS: Final = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _home() -> Path:
    base = os.environ.get("APPLEMUSIC_MCP_HOME")
    return Path(base).expanduser() if base else Path.home()


def config_dir() -> Path:
    """Credentials + config.json + .p8 key."""
    env = os.environ.get("APPLEMUSIC_CONFIG_DIR")
    return Path(env).expanduser() if env else _home() / ".config" / "applemusic-mcp"


def data_dir() -> Path:
    """Durable app data — the Chrome profile (the signed-in Apple Music session)."""
    env = os.environ.get("APPLEMUSIC_DATA_DIR")
    return Path(env).expanduser() if env else _home() / ".applemusic-mcp"


def cache_dir() -> Path:
    """Regenerable state — track cache, exports, snapshots, audit log."""
    env = os.environ.get("APPLEMUSIC_CACHE_DIR")
    return Path(env).expanduser() if env else _home() / ".cache" / "applemusic-mcp"


def all_state_dirs() -> list[Path]:
    """The three roots, for ``reset --all`` / uninstall."""
    return [config_dir(), data_dir(), cache_dir()]


# -- ownership ----------------------------------------------------------------


def _marker_content(role: str, root: os.stat_result) -> dict[str, Any]:
    """Return what the marker of ``root`` must say.

    Device and inode tie it to one directory, so a copy of it proves nothing."""
    return {
        "version": _MARKER_VERSION,
        "application": "applemusic-mcp",
        "role": role,
        "uid": root.st_uid,
        "device": root.st_dev,
        "inode": root.st_ino,
    }


def ensure_root(root: Path, role: str) -> Path:
    """Create a state directory if it is missing, and mark it as created here.

    A directory that already exists is never marked, not even an empty one: that
    this application uses it does not show that everything in it can be deleted.

    Args:
        root: The directory.
        role: What it is for, one of ``ROLES``.

    Returns:
        ``root``.

    Raises:
        OSError: The directory is missing and could not be created.
    """
    root.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Without exist_ok: of two processes only the one that created it goes on.
        os.mkdir(root, 0o700)
    except FileExistsError:
        if not root.is_dir():
            raise
        return root
    try:
        _write_marker(root, role)
    except (OSError, NotImplementedError):
        # The directory works without it. Only ``reset --all`` will refuse it.
        pass
    return root


def _write_marker(root: Path, role: str) -> None:
    if os.open not in os.supports_dir_fd:
        return
    root_fd = os.open(root, OPEN_DIR_FLAGS)
    try:
        # Relative to the open directory, so the marker lands in the one it describes.
        fd = os.open(
            MARKER_NAME,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=root_fd,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(_marker_content(role, os.fstat(root_fd)), f)
    finally:
        os.close(root_fd)


def has_valid_marker(root_fd: int, role: str) -> bool:
    """Return whether an open directory was created by this application.

    Args:
        root_fd: Descriptor of the directory.
        role: The role it must have been created for.
    """
    try:
        fd = os.open(
            MARKER_NAME,
            # O_NONBLOCK: a pipe with this name must not hang the check.
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            dir_fd=root_fd,
        )
    except (OSError, NotImplementedError):
        return False
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        root = os.fstat(root_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != root.st_uid
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            return False
        try:
            content = json.loads(f.read(_MARKER_MAX_BYTES))
        except (OSError, ValueError, RecursionError):
            return False
    return bool(content == _marker_content(role, root))
