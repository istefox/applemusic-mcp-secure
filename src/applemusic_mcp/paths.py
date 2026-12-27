"""Where this server keeps its files, and the only way it opens them (REQ-06).

Three roots, matching the three things the tool stores:
  - config  (~/.config/applemusic-mcp)    : credentials, config.json, the .p8 key
  - data    (~/.applemusic-mcp)            : the profile of the disabled browser player
  - cache   (~/.cache/applemusic-mcp)      : track cache, exports, snapshots, audit log

Precedence per root: the root-specific env var wins, else ``APPLEMUSIC_MCP_HOME``
relocates all three under one base, else the platform default under ``$HOME``.
``pin`` settles them at startup, so a later change of the environment moves nothing.

``Folder`` opens files relative to an open directory and never follows a link. A
path is not checked first and opened afterwards: between the two steps another
program could swap a folder for a link, and the check would mean nothing.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Final, Iterator

# Names this server writes. ``reset --all`` deletes these and nothing else, and a
# relocated root that holds anything else is somebody's folder, not ours.
_CONFIG_NAMES: Final = (
    "config.json",
    "config.json.tmp",
    "developer_token.json",
    "music_user_token.json",
    "harvested_token.json",
    "auth.html",
    "*.p8",
)
_CACHE_NAMES: Final = (
    "cache.json",
    "track_cache.json",
    "audit_log.*",
    "*_*.csv",
    "*_*.json",
    ".*.tmp",
)
_SNAPSHOT_NAMES: Final = ("snapshot-*.json", "diff-*.json", ".*.tmp")
SNAPSHOTS: Final = "snapshots"
# Signed-in browser data. The name is known only so that it can be left alone.
_PROFILE: Final = "chrome"
# macOS drops this in any folder that was opened in the Finder.
_HARMLESS: Final = (".DS_Store",)

_READ: Final = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_DIRECTORY: Final = _READ | getattr(os, "O_DIRECTORY", 0)
# Never wait on a pipe that was put where a file should be.
_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)
_MAX_LINKS: Final = 1
# How the system reports a link (which varies), a folder, or a pipe or socket.
_NOT_A_FILE: Final = (errno.ELOOP, errno.EMLINK, errno.ENOTDIR, errno.EISDIR, errno.ENXIO)


class PathRefused(OSError):
    """A file or folder is outside what this server may touch.

    An ``OSError``, so existing handlers treat it as a failed file operation. The
    text never names the path: it can reach the model and the logs.
    """

    def __init__(self, why: str) -> None:
        super().__init__(f"File access was refused (application files capability): {why}.")


def _home() -> Path:
    base = os.environ.get("APPLEMUSIC_MCP_HOME")
    return Path(base).expanduser() if base else Path.home()


def _resolve_roots() -> tuple[Path, Path, Path]:
    """The config, data and cache roots the environment asks for right now."""
    config = os.environ.get("APPLEMUSIC_CONFIG_DIR")
    data = os.environ.get("APPLEMUSIC_DATA_DIR")
    cache = os.environ.get("APPLEMUSIC_CACHE_DIR")
    return (
        Path(config).expanduser() if config else _home() / ".config" / "applemusic-mcp",
        Path(data).expanduser() if data else _home() / ".applemusic-mcp",
        Path(cache).expanduser() if cache else _home() / ".cache" / "applemusic-mcp",
    )


# The roots of this process. Written once by ``pin``; nothing resets them.
_pinned: tuple[Path, Path, Path] | None = None


def pin() -> None:
    """Settle the three roots for the life of the process.

    Raises:
        PathRefused: A root is relative, shared, reached through a link, or not a
            private folder of this user.
    """
    global _pinned
    if _pinned is not None:
        return
    roots = _resolve_roots()
    relocated = (
        os.environ.get("APPLEMUSIC_CONFIG_DIR"),
        os.environ.get("APPLEMUSIC_DATA_DIR"),
        os.environ.get("APPLEMUSIC_CACHE_DIR"),
    )
    for root, moved in zip(roots, relocated):
        _check_root(root, dedicated=not moved)
    for root in (roots[0], roots[2]):  # the data root is never opened
        try:
            with _open_dir(root, create=False):
                pass
        except FileNotFoundError:
            pass
    _pinned = roots


def _check_root(root: Path, *, dedicated: bool) -> None:
    """Refuse a root that is not a folder for this server alone.

    Args:
        root: The folder to check. It does not have to exist.
        dedicated: Whether the last part of the path is our own name.

    Raises:
        PathRefused: See ``pin``.
    """
    _check_shape(root)
    home = Path.home()
    if root == home or root in home.parents:
        raise PathRefused("a storage folder is the home folder or contains it")
    if dedicated:
        return
    # Folders everybody shares, whatever they hold at the moment.
    shared = {home / ".config", home / ".cache", home / ".local", home / ".ssh"}
    shared |= {home / n for n in ("Desktop", "Documents", "Downloads", "Library", "Music")}
    if root in shared or len(root.parts) < 3 or home / "Library" == root.parent:
        raise PathRefused("a storage folder is shared with other programs")
    try:
        with _open_dir(root, create=False) as fd:
            known = _CONFIG_NAMES + _CACHE_NAMES + _HARMLESS + (SNAPSHOTS, _PROFILE)
            strangers = [n for n in os.listdir(fd) if not _matches(n, known)]
    except FileNotFoundError:
        return
    if strangers:
        raise PathRefused("a storage folder holds files of other programs")


def _check_shape(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise PathRefused("a storage folder must be an absolute path without '..'")


def config_dir() -> Path:
    """Credentials + config.json + .p8 key."""
    return (_pinned or _resolve_roots())[0]


def data_dir() -> Path:
    """The profile of the browser player, which is disabled. Never opened."""
    return (_pinned or _resolve_roots())[1]


def cache_dir() -> Path:
    """Regenerable state — track cache, exports, snapshots, audit log."""
    return (_pinned or _resolve_roots())[2]


def all_state_dirs() -> list[Path]:
    """The three roots, for ``reset --all`` / uninstall."""
    return [config_dir(), data_dir(), cache_dir()]


def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


# Whether this system can open files relative to a folder, without following links.
_SUPPORTED: Final = (
    os.name == "posix"
    and os.open in os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)


@contextmanager
def _open_dir(path: Path, *, create: bool) -> Iterator[int]:
    """Open a folder one component at a time, following no link.

    Args:
        path: Absolute path of the folder.
        create: Make missing components, private to this user.

    Yields:
        A descriptor of the folder.

    Raises:
        FileNotFoundError: It does not exist and ``create`` is off.
        PathRefused: A component is a link or no folder, or the folder is not ours.
    """
    if not _SUPPORTED:
        # Without these calls a link could redirect any read or write.
        raise PathRefused("this system cannot open files without following links")
    _check_shape(path)
    # A parent may allow passing through and not listing; O_PATH asks for no more.
    through = _DIRECTORY | getattr(os, "O_PATH", 0)
    fd = os.open(path.anchor, through)
    try:
        for i, part in enumerate(path.parts[1:], start=2):
            last = i == len(path.parts)
            flags = _DIRECTORY if last else through
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass  # another process of ours was faster
                nxt = _open_component(part, flags, fd)
            except OSError as exc:
                raise _component_error(exc) from None
            os.close(fd)
            fd = nxt
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise PathRefused("a storage folder belongs to another user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            _make_private(fd, 0o700)  # made by an older version, or by hand
        yield fd
    finally:
        os.close(fd)


def _make_private(fd: int, mode: int) -> None:
    """Close a file or folder of this user to others, where the disk keeps modes.

    Some file systems (exFAT, network shares) reject the call. The owner is checked
    separately, so existing data there stays usable, as it always was.
    """
    try:
        os.fchmod(fd, mode)
    except OSError:
        pass


def _open_component(part: str, flags: int, fd: int) -> int:
    try:
        return os.open(part, flags, dir_fd=fd)
    except OSError as exc:
        raise _component_error(exc) from None


def _component_error(exc: OSError) -> OSError:
    """Tell a permission problem, which the user can fix, from a refusal."""
    if isinstance(exc, PermissionError):
        return PermissionError(exc.errno, "a storage folder is not accessible")
    if exc.errno in _NOT_A_FILE:
        return PathRefused("a part of a storage path is a link or not a folder")
    return OSError(exc.errno, os.strerror(exc.errno or errno.EIO))


class Folder:
    """One private folder of this server, and the plain files directly in it.

    Every name is a single component, so no argument can lead out of the folder.
    Only ``ensure`` creates it: a write into a missing folder is an error.
    """

    def __init__(self, path: Path) -> None:
        """Describe the folder; nothing is opened or created here.

        Args:
            path: A root from this module, or its ``snapshots`` folder.
        """
        self.path = path

    @staticmethod
    def _name(name: str) -> str:
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
            raise PathRefused("the name is not a plain file name")
        return name

    def ensure(self) -> Path:
        """Create the folder if needed, make it private, and return its path.

        Raises:
            PathRefused: The folder cannot be used safely.
            OSError: It cannot be created.
        """
        with _open_dir(self.path, create=True):
            return self.path

    @staticmethod
    def _checked(fd: int) -> os.stat_result:
        """Accept a regular file of this user with a single name.

        A second name (a hard link) would let a change here reach another place.
        """
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PathRefused("it is not a regular file")
        if info.st_nlink > _MAX_LINKS:
            raise PathRefused("the file has more than one name")
        if info.st_uid != os.geteuid():
            raise PathRefused("the file belongs to another user")
        return info

    def _open(self, name: str, flags: int, directory: int) -> int:
        try:
            fd = os.open(
                self._name(name),
                flags | os.O_NOFOLLOW | _NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=directory,
            )
        except PathRefused:
            raise
        except OSError as exc:
            if exc.errno in _NOT_A_FILE:
                raise PathRefused("it is a link or not a regular file") from None
            # Keep the kind of error (a full disk, no permission), drop the name.
            raise OSError(exc.errno, os.strerror(exc.errno or errno.EIO)) from None
        try:
            if stat.S_IMODE(self._checked(fd).st_mode) & 0o077:
                _make_private(fd, 0o600)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read_bytes(self, name: str) -> bytes:
        """Read a file.

        Args:
            name: File name, without folders.

        Returns:
            Its content.

        Raises:
            FileNotFoundError: It does not exist.
            PathRefused: It is a link, or not a plain file of this user.
        """
        with _open_dir(self.path, create=False) as directory:
            with os.fdopen(self._open(name, os.O_RDONLY, directory), "rb") as f:
                return f.read()

    def read_text(self, name: str) -> str:
        """Read a UTF-8 file. See ``read_bytes``."""
        return self.read_bytes(name).decode("utf-8")

    def write(self, name: str, data: bytes | str, *, temp: str | None = None) -> Path:
        """Replace a file in one step, so a reader sees the old or the new one.

        Args:
            name: File name, without folders.
            data: The whole new content. Text is written as UTF-8.
            temp: Name of the intermediate file, for a caller that holds a lock and
                cleans up by name after a crash. Otherwise it is unique.

        Returns:
            The path of the file, for display.

        Raises:
            PathRefused: The name holds a link, or something that is not our file.
            OSError: The disk refused the write; the old content is untouched.
        """
        raw = data.encode("utf-8") if isinstance(data, str) else data
        # Hidden, and named for the process: two writers never share one.
        temp = temp or f".{self._name(name)}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        with _open_dir(self.path, create=False) as directory:
            self._check_target(name, directory)
            fd = self._open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, directory)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
                os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                try:
                    os.unlink(temp, dir_fd=directory)
                except OSError:
                    pass
                raise
        return self.path / name

    def _check_target(self, name: str, directory: int) -> None:
        """Refuse to replace or move anything but a file of ours."""
        try:
            os.close(self._open(name, os.O_RDONLY, directory))
        except FileNotFoundError:
            pass

    def append(self, name: str, data: bytes) -> None:
        """Add bytes to the end of a file, creating it when missing.

        Args:
            name: File name, without folders.
            data: What to add.

        Raises:
            PathRefused: See ``read_bytes``.
            OSError: The write failed.
        """
        with _open_dir(self.path, create=False) as directory:
            fd = self._open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT, directory)
            with os.fdopen(fd, "ab") as f:
                f.write(data)

    def open_lock(self, name: str) -> int:
        """Open a lock file, creating it when missing. The caller closes it."""
        with _open_dir(self.path, create=False) as directory:
            return self._open(name, os.O_RDWR | os.O_CREAT, directory)

    def rename(self, old: str, new: str) -> None:
        """Move a file over another name in this folder.

        Raises:
            FileNotFoundError: ``old`` does not exist.
            PathRefused: Either name holds something that is not our file.
        """
        with _open_dir(self.path, create=False) as directory:
            os.close(self._open(old, os.O_RDONLY, directory))
            self._check_target(self._name(new), directory)
            os.replace(old, new, src_dir_fd=directory, dst_dir_fd=directory)

    def delete(self, name: str) -> bool:
        """Delete a file.

        Args:
            name: File name, without folders.

        Returns:
            True when it was there, False when there was nothing to delete.

        Raises:
            PathRefused: It is a link, or not a plain file of this user.
        """
        try:
            with _open_dir(self.path, create=False) as directory:
                os.close(self._open(name, os.O_RDONLY, directory))
                os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            return False
        return True

    def stat(self, name: str) -> os.stat_result | None:
        """Return size and times of a file, or None when it does not exist.

        Raises:
            PathRefused: See ``read_bytes``.
        """
        try:
            with _open_dir(self.path, create=False) as directory:
                fd = self._open(name, os.O_RDONLY, directory)
                try:
                    return os.fstat(fd)
                finally:
                    os.close(fd)
        except FileNotFoundError:
            return None

    def list(self, *patterns: str) -> list[tuple[str, os.stat_result]]:
        """List the plain files that match, sorted by name.

        Links and special files are left out: they are not ours, and one of them
        must not stop the user from seeing or clearing the rest.

        Args:
            patterns: Shell patterns, e.g. ``"*.csv"``.

        Returns:
            Name and stat of each file, or [] when the folder does not exist.
        """
        found: list[tuple[str, os.stat_result]] = []
        try:
            with _open_dir(self.path, create=False) as directory:
                for name in sorted(os.listdir(directory)):
                    if not _matches(name, patterns):
                        continue
                    try:
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_nlink <= _MAX_LINKS:
                        found.append((name, info))
        except FileNotFoundError:
            return []
        return found


def config() -> Folder:
    """The folder for credentials and preferences."""
    return Folder(config_dir())


def cache() -> Folder:
    """The folder for the track cache, exports and the audit log."""
    return Folder(cache_dir())


def snapshots() -> Folder:
    """The folder for library snapshots."""
    return Folder(cache_dir() / SNAPSHOTS)


def delete_state() -> tuple[int, int]:
    """Delete every file this server is known to write, for ``reset --all``.

    The folders stay when they hold anything else. The browser profile is neither
    read nor deleted: it is browser data, and that access is disabled.

    Returns:
        How many files were deleted, and how many could not be.
    """
    deleted = failed = 0
    for folder, patterns in (
        (snapshots(), _SNAPSHOT_NAMES),
        (cache(), _CACHE_NAMES),
        (config(), _CONFIG_NAMES + (".*.tmp",)),
    ):
        for name, _ in folder.list(*patterns):
            try:
                deleted += folder.delete(name)
            except OSError:
                failed += 1
        try:
            os.rmdir(folder.path)  # works on an empty folder only, never on a link
        except OSError:
            pass
    return deleted, failed
