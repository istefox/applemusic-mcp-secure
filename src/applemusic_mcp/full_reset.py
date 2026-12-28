"""``applemusic-mcp-secure reset --all``: delete every state directory of this application.

Command line only. The directories can be anywhere, because environment variables
move them, so a wrong value could point at somebody's documents. Therefore:

- every directory is checked before anything is deleted, and one that does not
  pass stops the whole reset;
- a directory passes only with the ownership marker that ``paths.ensure_root``
  left when it created it;
- checks and deletion work on open directories, never on a path looked up again,
  and never follow a link.

Deleting directories and keychain entries is not one atomic step. An error stops
the reset where it is, and the caller reports it as incomplete.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from . import paths

_OVERRIDES: Final = (
    "APPLEMUSIC_MCP_HOME",
    "APPLEMUSIC_CONFIG_DIR",
    "APPLEMUSIC_DATA_DIR",
    "APPLEMUSIC_CACHE_DIR",
)

# What the application keeps directly inside each root: (files, directories). Any other
# name belongs to somebody else. docs/configuration.md lists the same names.
_LAYOUT: Final[Mapping[str, tuple[str, str]]] = MappingProxyType(
    {
        "config": (
            r"config\.json(\.tmp)?|(developer_token|music_user_token|harvested_token)\.json"
            r"|auth\.html|.+\.p8",
            r"",
        ),
        "data": (r"", r"chrome"),
        "cache": (
            r"(track_)?cache\.json|audit_log\.(jsonl(\.1|\.tmp)?|lock)"
            r"|\w[^/]*_\d{8}_\d{6}\.(csv|json)",
            r"snapshots|exports",
        ),
    }
)
_SNAPSHOT_FILES: Final = r"(snapshot-[\d-]+-baseline|diff-[\d-]+)\.json"


class UnsafeTarget(RuntimeError):
    """A directory did not pass the checks. Nothing was deleted."""


class NoTargets(UnsafeTarget):
    """There is no directory to delete. Only the keychain may still hold something."""


class IncompleteReset(RuntimeError):
    """Deletion started and could not finish."""


@dataclass(frozen=True)
class Target:
    """A checked directory, held open.

    Attributes:
        path: Where it is, for messages only.
        role: What it is for, one of ``paths.ROLES``.
        fd: Descriptor of the directory.
        parent_fd: Descriptor of the directory that contains it.
        identity: Device and inode.
    """

    path: Path
    role: str
    fd: int
    parent_fd: int
    identity: tuple[int, int]


def _identity(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def is_supported() -> bool:
    """Whether this platform can delete relative to an open directory."""
    return (
        hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "geteuid")
        and {os.open, os.stat, os.unlink, os.rmdir} <= os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
        and os.scandir in os.supports_fd
    )


def snapshot() -> list[tuple[str, Path]]:
    """Return the role and path of every state directory, read once.

    Raises:
        UnsafeTarget: An environment variable or a path is not usable.
    """
    for name in _OVERRIDES:
        if name in os.environ and not os.environ[name].strip():
            raise UnsafeTarget(f"{name} is set but empty")
    try:
        wanted = list(zip(paths.ROLES, paths.all_state_dirs()))
    except RuntimeError as exc:  # "~somebody" that does not exist
        raise UnsafeTarget("a configured directory has no usable home directory") from exc
    for _, path in wanted:
        if not path.is_absolute():
            raise UnsafeTarget(f"{path} is not an absolute path")
        if ".." in path.parts:
            raise UnsafeTarget(f"{path} contains '..'")
        if paths.is_upstream(path):
            raise UnsafeTarget(
                f"{path} is a default directory of the original project; choose another"
            )
    return wanted


def _protected() -> set[tuple[int, int]]:
    """Return the identities of the home directory and everything above it."""
    import pwd

    found: set[tuple[int, int]] = set()
    homes = [Path.home()]
    try:
        # HOME can be changed for one command, the account's own directory cannot.
        homes.append(Path(pwd.getpwuid(os.geteuid()).pw_dir))
    except KeyError:  # a container can run under a user that has no account
        pass
    for home in homes:
        for place in (home, *home.parents, *home.resolve().parents):
            try:
                found.add(_identity(os.stat(place)))
            except OSError:
                continue
    return found


def _walk_to(path: Path, held: list[int]) -> tuple[list[int], list[tuple[int, int]]]:
    """Open every directory on the way to ``path`` without following links.

    Args:
        path: An absolute path.
        held: Every descriptor opened here is added to it, for the caller to close.

    Returns:
        Descriptors and identities from the filesystem root down to ``path``, or two
        empty lists when ``path`` does not exist.
    """
    fds = [os.open(path.anchor, paths.OPEN_DIR_FLAGS)]
    held.append(fds[0])
    for part in path.parts[1:]:
        try:
            info = os.stat(part, dir_fd=fds[-1], follow_symlinks=False)
        except FileNotFoundError:
            return [], []
        if stat.S_ISLNK(info.st_mode):
            raise UnsafeTarget(f"{path} goes through a link ('{part}')")
        if not stat.S_ISDIR(info.st_mode):
            raise UnsafeTarget(f"{path} is not a directory")
        fd = os.open(part, paths.OPEN_DIR_FLAGS, dir_fd=fds[-1])
        held.append(fd)
        fds.append(fd)
        if _identity(os.fstat(fd)) != _identity(info):
            raise UnsafeTarget(f"{path} changed while it was being checked")
    return fds, [_identity(os.fstat(fd)) for fd in fds]


def _names(fd: int) -> list[str]:
    with os.scandir(fd) as entries:
        return [entry.name for entry in entries]


def _check_tree(
    target: Target, fd: int, files: str, directories: str, *, exports: bool = False
) -> None:
    """Check every entry below ``fd``; the two patterns apply to its direct entries.

    With ``exports``, a file needs a name of the export writer instead, and must be a
    regular one with a single name: no link, no pipe."""
    for name in _names(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        is_dir = stat.S_ISDIR(info.st_mode)
        known = re.fullmatch(directories if is_dir else files, name, re.DOTALL) is not None
        if exports and not is_dir:
            known = paths.is_export_name(name)
        is_marker = fd == target.fd and name == paths.MARKER_NAME
        if not known and not is_marker:
            raise UnsafeTarget(
                f"{target.path} holds something this application did not put there: {name!r}"
            )
        if info.st_uid != os.geteuid():
            raise UnsafeTarget(f"{target.path} holds something of another user: {name!r}")
        if info.st_dev != target.identity[0]:
            raise UnsafeTarget(f"{target.path} holds another volume: {name!r}")
        if exports and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise UnsafeTarget(f"{target.path} holds a link or a special file: {name!r}")
        if not is_dir:
            continue
        child = os.open(name, paths.OPEN_DIR_FLAGS, dir_fd=fd)
        try:
            if fd == target.fd and name == "snapshots":
                _check_tree(target, child, _SNAPSHOT_FILES, "")
            elif fd == target.fd and name == paths.EXPORTS:
                _check_tree(target, child, "", "", exports=True)
            else:  # the Chrome profile: Chrome decides what is in there
                _check_tree(target, child, ".*", ".*")
        finally:
            os.close(child)


def _check(target: Target) -> None:
    """Check that ``target`` is still in place, ours, and holds nothing else.

    Raises:
        UnsafeTarget: It does not pass.
    """
    path = target.path
    try:
        named = os.stat(path.name, dir_fd=target.parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise UnsafeTarget(f"{path} changed while it was being checked") from None
    info = os.fstat(target.fd)
    if not (_identity(named) == _identity(info) == target.identity):
        raise UnsafeTarget(f"{path} changed while it was being checked")
    if info.st_uid != os.geteuid():
        raise UnsafeTarget(f"{path} belongs to another user")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise UnsafeTarget(f"other users can write to {path}")
    if info.st_dev != os.fstat(target.parent_fd).st_dev:
        raise UnsafeTarget(f"{path} is the top of another volume")
    if not paths.has_valid_marker(target.fd, target.role):
        raise UnsafeTarget(
            f"{path} has no valid ownership marker: it was not created by this version, or it "
            "was copied or restored"
        )
    _check_tree(target, target.fd, *_LAYOUT[target.role])


@contextmanager
def checked_targets(wanted: Sequence[tuple[str, Path]]) -> Iterator[list[Target]]:
    """Check every directory and keep the existing ones open.

    Args:
        wanted: Roles and paths, from ``snapshot``.

    Yields:
        The directories that exist. All of them passed.

    Raises:
        NoTargets: None exists.
        UnsafeTarget: At least one did not pass.
    """
    held: list[int] = []
    try:
        try:
            targets = _open_all(wanted, held)
            for target in targets:
                _check(target)
        except OSError as exc:
            raise UnsafeTarget(
                f"a directory could not be checked ({exc.strerror or type(exc).__name__})"
            ) from exc
        if not targets:
            raise NoTargets("none of the directories exists")
        yield targets
    finally:
        for fd in held:
            os.close(fd)


def _open_all(wanted: Sequence[tuple[str, Path]], held: list[int]) -> list[Target]:
    protected = _protected()
    targets: list[Target] = []
    above: list[tuple[Path, set[tuple[int, int]]]] = []
    for role, path in wanted:
        fds, identities = _walk_to(path, held)
        if not fds:
            continue
        if len(fds) == 1 or identities[-1] in protected:
            raise UnsafeTarget(f"{path} is your home directory or contains it")
        targets.append(Target(path, role, fds[-1], fds[-2], identities[-1]))
        above.append((path, set(identities[:-1])))
    # By identity, not by name: two spellings can lead to one directory.
    if len({target.identity for target in targets}) != len(targets):
        raise UnsafeTarget("two of the directories are the same one")
    for target in targets:
        for path, parents in above:
            if target.identity in parents:
                raise UnsafeTarget(f"{path} is inside {target.path}")
    return targets


def recheck(wanted: Sequence[tuple[str, Path]], targets: Sequence[Target]) -> None:
    """Repeat every check, starting from the paths again.

    The confirmation can take any time, and things can change meanwhile. The paths
    must still lead to the directories that were shown, no more and no fewer.

    Args:
        wanted: The same list that ``checked_targets`` was given.
        targets: The directories it returned, still open.

    Raises:
        UnsafeTarget: Something does not pass any more, or is a different directory.
    """
    with checked_targets(wanted) as again:
        if [t.identity for t in again] != [t.identity for t in targets]:
            raise UnsafeTarget("the directories changed while waiting for the confirmation")


def remove(target: Target) -> None:
    """Delete a checked directory with everything in it.

    Raises:
        IncompleteReset: Something could not be deleted. The rest was left alone.
    """
    try:
        _empty(target.fd, target.identity[0], last=paths.MARKER_NAME)
        named = os.stat(target.path.name, dir_fd=target.parent_fd, follow_symlinks=False)
        if _identity(named) != target.identity:
            raise IncompleteReset(f"{target.path} was replaced")
        os.rmdir(target.path.name, dir_fd=target.parent_fd)
    except OSError as exc:
        raise IncompleteReset(
            f"{target.path} could not be deleted completely "
            f"({exc.strerror or type(exc).__name__})"
        ) from exc


def _empty(fd: int, device: int, last: str = "") -> None:
    """Delete everything below ``fd``, the entry named ``last`` at the end.

    The marker goes last, so that an interrupted reset can still be repeated."""
    for name in sorted(_names(fd), key=lambda n: n == last):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=fd)  # a link is deleted, never followed
            continue
        child = os.open(name, paths.OPEN_DIR_FLAGS, dir_fd=fd)
        try:
            opened = os.fstat(child)
            if _identity(opened) != _identity(info) or opened.st_dev != device:
                raise IncompleteReset(f"{name!r} changed during the reset")
            _empty(child, device)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=fd)
