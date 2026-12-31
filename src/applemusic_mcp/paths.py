"""Where this server keeps its files, and the only way it opens them (REQ-06).

Three roots, matching the three things the tool stores:
  - config  (~/.config/applemusic-mcp-secure)  : config.json (credentials: login keychain)
  - data    (~/.applemusic-mcp-secure)         : the profile of the disabled browser player
  - cache   (~/.cache/applemusic-mcp-secure)   : track cache, exports, snapshots, audit log

Precedence per root: the root-specific env var wins, else ``APPLEMUSIC_MCP_HOME``
relocates all three under one base, else the platform default under ``$HOME``.
The defaults of the original project have the same names without ``-secure``. They
are refused, however they are reached: only ``legacy`` looks there, when asked.
``pin`` settles them at startup, so a later change of the environment moves nothing.

``Folder`` opens files relative to an open directory and never follows a link. A
path is not checked first and opened afterwards: between the two steps another
program could swap a folder for a link, and the check would mean nothing.

A root that this server creates itself gets an ownership marker, the only proof
``reset --all`` accepts before it deletes a whole folder (see ``full_reset``).
Nothing else depends on the marker.
"""

from __future__ import annotations

import errno
import fnmatch
import json
import os
import re
import stat
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, Iterator, Mapping

# No dot in the name: the export list shows every "*.*" file of the cache root.
MARKER_NAME: Final = "applemusic-mcp-secure-owner"
_MARKER_VERSION: Final = 1
_MARKER_MAX_BYTES: Final = 4096

# The folder name of the default roots.
_NAME: Final = "applemusic-mcp-secure"
# The same two names in the original project and in earlier versions of this fork. The
# server refuses them. Only ``legacy`` looks for them, when a person asks.
_UPSTREAM_MARKER_NAME: Final = "applemusic-mcp-owner"
_UPSTREAM_NAME: Final = "applemusic-mcp"
# In the order of ``all_state_dirs``.
ROLES: Final = ("config", "data", "cache")

# 0 where the platform has no such flag; ``full_reset`` refuses to run there.
OPEN_DIR_FLAGS: Final = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

# Names this server writes. A relocated root that holds anything else is somebody's
# folder, not ours.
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
SNAPSHOTS: Final = "snapshots"
EXPORTS: Final = "exports"
_EXPORT_NAME: Final = re.compile(r"export_([0-9]{8}_[0-9]{6})_[0-9a-f]{8}\.(csv|json)")
# Signed-in browser data. The server knows the name and never opens the folder.
_PROFILE: Final = "chrome"
# macOS drops this in any folder that was opened in the Finder.
_HARMLESS: Final = (".DS_Store",)

_READ: Final = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_DIRECTORY: Final = _READ | getattr(os, "O_DIRECTORY", 0)
# Never wait on a pipe that was put where a file should be.
_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)
_MAX_LINKS: Final = 1
# The most tries of ``Folder.open_lock``, so that it always ends.
_LOCK_TRIES: Final = 5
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


def _resolve_root(variable: str, *default: str) -> Path:
    """One root the environment asks for right now.

    Each on its own: a wrong value for one must not break the code that needs
    another, and part of that runs at import.
    """
    value = os.environ.get(variable)
    return Path(value).expanduser() if value else _home().joinpath(*default)


def upstream_default(role: str, home: Path | None = None) -> Path:
    """Where the original project keeps the files of one role when nothing moves them.

    Args:
        role: One of ``ROLES``.
        home: The home folder. The one of this process when missing.
    """
    name = _UPSTREAM_NAME
    parts = {"config": (".config", name), "data": (f".{name}",), "cache": (".cache", name)}
    return (home or Path.home()).joinpath(*parts[role])


def _upstream_defaults() -> list[Path]:
    homes = []
    try:
        homes.append(Path.home())
    except RuntimeError:  # no HOME and no account: then there is no default either
        pass
    try:
        import pwd

        # HOME can be changed for one command, the account's own folder cannot.
        homes.append(Path(pwd.getpwuid(os.geteuid()).pw_dir))
    except (ImportError, KeyError):  # Windows, or a user without an account
        pass
    return [upstream_default(role, home) for home in homes for role in ROLES]


def fold(path: Path) -> tuple[str, ...]:
    """The parts of a path as a disk that ignores case and accent forms compares them."""
    return tuple(unicodedata.normalize("NFD", part).casefold() for part in path.parts)


def is_upstream(root: Path) -> bool:
    """Whether a folder is a default one of the original project, or is inside one.

    By name, so that it holds before the folder exists, and by identity, for another
    spelling of the same place. Nothing is opened, changed or created.

    Args:
        root: An absolute path. It does not have to exist.
    """
    defaults = _upstream_defaults()
    wanted = fold(root)
    if any(wanted[: len(place)] == place for place in map(fold, defaults)):
        return True
    known = {_place(default) for default in defaults} - {None}
    return any(_place(place) in known for place in (root, *root.parents))


def _place(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_dev, info.st_ino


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
    try:
        roots = (config_dir(), data_dir(), cache_dir())
    except RuntimeError:  # "~somebody" that does not exist
        raise PathRefused("a storage folder has no usable home folder") from None
    relocated = (
        os.environ.get("APPLEMUSIC_CONFIG_DIR"),
        os.environ.get("APPLEMUSIC_DATA_DIR"),
        os.environ.get("APPLEMUSIC_CACHE_DIR"),
    )
    # All of them before the first one is opened, which can already change its mode.
    for root in roots:
        _check_shape(root)
        if is_upstream(root):
            raise PathRefused(
                "a storage folder is the default one of the original project. Choose another"
            )
    for root, moved in zip(roots, relocated):
        _check_root(root, dedicated=not moved)
    for root in (roots[0], roots[2]):  # the server never opens the data root
        try:
            with _open_dir(root, create=False):
                pass
        except FileNotFoundError:
            pass
    _pinned = roots


def check_location(root: Path, *, dedicated: bool) -> None:
    """Refuse a root by its path alone. The folder is not opened.

    Args:
        root: The folder to check. It does not have to exist.
        dedicated: Whether the last part of the path is our own name.

    Raises:
        PathRefused: It is relative, the home folder, or shared with other programs.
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


def _check_root(root: Path, *, dedicated: bool) -> None:
    """Refuse a root that is not a folder for this server alone.

    Args:
        root: The folder to check. It does not have to exist.
        dedicated: Whether the last part of the path is our own name.

    Raises:
        PathRefused: See ``pin``.
    """
    check_location(root, dedicated=dedicated)
    if dedicated:
        return
    try:
        with _open_dir(root, create=False) as fd:
            known = _CONFIG_NAMES + _CACHE_NAMES + _HARMLESS
            known += (SNAPSHOTS, EXPORTS, _PROFILE, MARKER_NAME)
            strangers = [n for n in os.listdir(fd) if not _matches(n, known)]
    except FileNotFoundError:
        return
    if strangers:
        raise PathRefused("a storage folder holds files of other programs")


def _check_shape(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise PathRefused("a storage folder must be an absolute path without '..'")


def config_dir() -> Path:
    """config.json. Credentials are in the login keychain, see ``credential_store``."""
    return _pinned[0] if _pinned else _resolve_root("APPLEMUSIC_CONFIG_DIR", ".config", _NAME)


def data_dir() -> Path:
    """The profile of the browser player, which is disabled. Only ``reset --all`` opens it."""
    return _pinned[1] if _pinned else _resolve_root("APPLEMUSIC_DATA_DIR", f".{_NAME}")


def cache_dir() -> Path:
    """Regenerable state — track cache, exports, snapshots, audit log."""
    return _pinned[2] if _pinned else _resolve_root("APPLEMUSIC_CACHE_DIR", ".cache", _NAME)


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
def _open_dir(
    path: Path, *, create: bool, marks: Mapping[Path, str] | None = None
) -> Iterator[int]:
    """Open a folder one component at a time, following no link.

    Args:
        path: Absolute path of the folder.
        create: Make missing components, private to this user.
        marks: Folders that get an ownership marker of this role if they are made
            here. One that was already there never gets it.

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
            made = False
            flags = _DIRECTORY if last else through
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    made = True
                except FileExistsError:
                    pass  # another process of ours was faster
                nxt = _open_component(part, flags, fd)
            except OSError as exc:
                raise _component_error(exc) from None
            os.close(fd)
            fd = nxt
            role = (marks or {}).get(Path(*path.parts[:i])) if made else None
            if role:
                try:
                    _write_marker(fd, role)
                except (OSError, NotImplementedError):
                    # The folder works without it. Only ``reset --all`` refuses it.
                    pass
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
        with _open_dir(self.path, create=True, marks=_root_roles()):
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

    def read_bytes(self, name: str, *, limit: int | None = None) -> bytes:
        """Read a file.

        Args:
            name: File name, without folders.
            limit: The most bytes to accept. None for no limit.

        Returns:
            Its content.

        Raises:
            FileNotFoundError: It does not exist.
            PathRefused: It is a link, too large, or not a plain file of this user.
        """
        with _open_dir(self.path, create=False) as directory:
            with os.fdopen(self._open(name, os.O_RDONLY, directory), "rb") as f:
                if limit is None:
                    return f.read()
                # Counted while reading: a file can grow after its size was looked up.
                data = f.read(limit + 1)
        if len(data) > limit:
            raise PathRefused("it is too large")
        return data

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

    def create(self, name: str, data: bytes | str) -> Path:
        """Write a new file, and never replace one.

        Args:
            name: File name, without folders.
            data: The whole content. Text is written as UTF-8.

        Returns:
            The path of the file, for display.

        Raises:
            FileExistsError: The name is taken, by whatever it is.
            PathRefused: The name is not a plain file name.
            OSError: The disk refused the write; nothing is left behind.
        """
        raw = data.encode("utf-8") if isinstance(data, str) else data
        with _open_dir(self.path, create=False) as directory:
            fd = self._open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, directory)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
            except BaseException:
                try:
                    os.unlink(name, dir_fd=directory)  # the part we have just made
                except OSError:
                    pass
                raise
        return self.path / name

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
        """Open a lock file, creating it when missing.

        Several programs may create it at the same moment: a file reported as missing
        is tried again, a limited number of times, with every check on each try.

        Args:
            name: File name, without folders.

        Returns:
            A descriptor of the file. The caller closes it.

        Raises:
            FileNotFoundError: The folder does not exist, or was deleted meanwhile.
            PathRefused: See ``read_bytes``.
            OSError: The file cannot be opened or created.
        """
        flags = os.O_RDWR | os.O_CREAT
        with _open_dir(self.path, create=False) as directory:
            for _ in range(_LOCK_TRIES - 1):
                try:
                    return self._open(name, flags, directory)
                except FileNotFoundError:
                    # macOS may answer this while another program creates the file.
                    # The next try goes through every check of ``_open`` again.
                    pass
            return self._open(name, flags, directory)

    def open_folder(self) -> int:
        """Open the folder itself, to lock it. The caller closes the descriptor."""
        with _open_dir(self.path, create=False) as directory:
            return os.dup(directory)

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

    def unlink(self, name: str) -> bool:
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

    def names(self, *patterns: str) -> tuple[str, ...]:
        """List every name that matches, sorted, whatever kind of entry it is.

        For a check that must not miss anything. ``list`` is for the files we use.
        """
        try:
            with _open_dir(self.path, create=False) as directory:
                return tuple(n for n in sorted(os.listdir(directory)) if _matches(n, patterns))
        except FileNotFoundError:
            return ()


def config() -> Folder:
    """The folder for credentials and preferences."""
    return Folder(config_dir())


def cache() -> Folder:
    """The folder for the track cache and the audit log."""
    return Folder(cache_dir())


def snapshots() -> Folder:
    """The folder for library snapshots."""
    return Folder(cache_dir() / SNAPSHOTS)


def exports() -> Folder:
    """The folder for exported files. Only the export writer creates it."""
    return Folder(cache_dir() / EXPORTS)


def is_export_name(name: str) -> bool:
    """Whether the name is one that the export writer gives, with a real date."""
    match = _EXPORT_NAME.fullmatch(name)
    if match is None:
        return False
    try:
        time.strptime(match.group(1), "%Y%m%d_%H%M%S")
    except ValueError:
        return False
    return True


# -- ownership ----------------------------------------------------------------


def _marker_content(role: str, root: os.stat_result, application: str = _NAME) -> dict[str, Any]:
    """Return what the marker of ``root`` must say.

    Device and inode tie it to one directory, so a copy of it proves nothing."""
    return {
        "version": _MARKER_VERSION,
        "application": application,
        "role": role,
        "uid": root.st_uid,
        "device": root.st_dev,
        "inode": root.st_ino,
    }


def _root_roles() -> dict[Path, str]:
    """The role of each root that can be resolved right now."""
    roles: dict[Path, str] = {}
    for role, root in zip(ROLES, (config_dir, data_dir, cache_dir)):
        try:
            roles[root()] = role
        except RuntimeError:  # "~somebody" that does not exist: another root's problem
            continue
    return roles


def ensure_root(root: Path, role: str) -> Path:
    """Create a state folder if it is missing, and mark it as created here.

    A folder that already exists is never marked, not even an empty one: that this
    server uses it does not show that everything in it can be deleted.

    Args:
        root: The folder.
        role: What it is for, one of ``ROLES``.

    Returns:
        ``root``.

    Raises:
        PathRefused: The folder cannot be used safely.
        FileExistsError: A file has its name.
        OSError: The folder is missing and could not be created.
    """
    try:
        with _open_dir(root, create=True, marks={root: role}):
            return root
    except PathRefused:
        if root.is_file() and not root.is_symlink():
            raise FileExistsError(errno.EEXIST, "a storage folder is a file") from None
        raise


def refuse_upstream_config() -> None:
    """Stop if the config folder looks like one of the original project.

    For the plain ``reset``, which deletes ``config.json`` without asking for a proof of
    ownership. It only looks, so it can run before ``pin``, which makes a folder
    private. A folder that was moved and has no ownership file is not recognised.

    Raises:
        PathRefused: The folder has the ownership file of the original project, or is
            that project's default config folder.
    """
    try:
        root = config_dir()
        homes = [_home(), Path.home()]
    except RuntimeError:  # "~somebody" that does not exist: ``pin`` reports it
        return
    # The name is enough. What the file says is not read: it proves nothing here.
    if os.path.lexists(root / _UPSTREAM_MARKER_NAME):
        if os.path.lexists(root / MARKER_NAME):
            raise PathRefused("the config folder has the ownership files of two projects")
        raise PathRefused("the config folder belongs to the original project")
    try:
        import pwd

        # HOME can be changed for one command, the account's own directory cannot.
        homes.append(Path(pwd.getpwuid(os.geteuid()).pw_dir))
    except (ImportError, AttributeError, KeyError):
        pass
    for home in homes:
        theirs = home / ".config" / _UPSTREAM_NAME
        if root == theirs:
            raise PathRefused("the config folder is the one of the original project")
        try:
            # Also through a link, or written with other capitals.
            same = os.path.samefile(root, theirs)
        except OSError:  # one of the two is not there
            continue
        if same:
            raise PathRefused("the config folder is the one of the original project")


def _write_marker(root_fd: int, role: str) -> None:
    """Write the marker into an open folder that this process has just created."""
    # Relative to the open folder, so the marker lands in the one it describes.
    fd = os.open(
        MARKER_NAME,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=root_fd,
    )
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(_marker_content(role, os.fstat(root_fd)), f)


def has_valid_marker(root_fd: int, role: str) -> bool:
    """Return whether an open directory was created by this application.

    Args:
        root_fd: Descriptor of the directory.
        role: The role it must have been created for.
    """
    return _proves(root_fd, role, MARKER_NAME, _NAME)


def has_valid_upstream_marker(root_fd: int, role: str) -> bool:
    """Return whether an earlier version, or the original project, created a directory.

    Only for ``legacy``: this proves nothing to the rest of the application. A directory
    with the ownership files of both is not clear, so it is not proven either.

    Args:
        root_fd: Descriptor of the directory.
        role: The role it must have been created for.
    """
    try:
        os.stat(MARKER_NAME, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return _proves(root_fd, role, _UPSTREAM_MARKER_NAME, _UPSTREAM_NAME)
    except (OSError, NotImplementedError):
        pass
    return False


def _proves(root_fd: int, role: str, name: str, application: str) -> bool:
    try:
        fd = os.open(
            name,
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
    return bool(content == _marker_content(role, root, application))
