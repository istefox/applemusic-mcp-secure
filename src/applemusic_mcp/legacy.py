"""Credentials that an earlier version, or the original project, left in files.

``applemusic-mcp-secure migrate-legacy`` finds them and, one at a time and after a person
says so, removes them. None can be moved to the keychain: ADR 0001 admits no token
from these places, so there is nothing here that reads one out.

What this module promises:

- It looks at fixed names in the folders of this application and nowhere else. A
  ``.p8`` key and the browser of the user are never among them.
- Looking changes nothing. ``paths.Folder`` makes a folder private when it opens it,
  so this module has its own way in, which only opens.
- Every folder on the way is opened from the one before and never through a link.
  Before a removal the whole way is walked again and compared with what was shown.
- No text that comes from a file, a folder name or an error leaves this module. The
  reasons are the fixed ones below, and places are named after the setting that
  chose them.

Another program of the same user can still act between the last comparison and the
removal: a file system has no operation that does both.
"""

from __future__ import annotations

import fnmatch
import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Optional

from . import access_list, paths

try:
    import fcntl
except ImportError:  # Windows, where ``is_supported`` is False
    fcntl = None  # type: ignore[assignment]

COMMAND: Final = "applemusic-mcp-secure migrate-legacy"

DEVELOPER: Final = "developer token"
USER: Final = "Music User Token"
HARVESTED: Final = "token of Apple's web player"
PAGE: Final = "old sign-in page"
SESSION: Final = "browser session"
SETTINGS: Final = "settings"

_MAX_BYTES: Final = 1024 * 1024
_CONFIG: Final = "config.json"
_AUTH_PAGE: Final = "auth.html"
_CHROME: Final = "chrome"
_COOKIES: Final = "Cookies"


@dataclass(frozen=True)
class _Shape:
    """How one kind of token was written, in its own file or in ``config.json``.

    Attributes:
        kind: What it is, for people.
        key: The field that holds the token.
        extra: The other fields that a version of the program wrote next to it.
    """

    kind: str
    key: str
    extra: frozenset[str]


# By storage name: the file is ``<name>.json`` and the field of config.json is ``<name>``.
_TOKENS: Final[Mapping[str, _Shape]] = MappingProxyType(
    {
        "developer_token": _Shape(
            DEVELOPER, "token", frozenset({"created", "expires", "team_id", "key_id"})
        ),
        "music_user_token": _Shape(USER, "music_user_token", frozenset({"created"})),
        "harvested_token": _Shape(HARVESTED, "token", frozenset({"created", "expires", "source"})),
    }
)
# What the other fields hold when it is not text. One kind of token has a date in words.
_TYPES: Final[Mapping[str, tuple[type, ...]]] = MappingProxyType(
    {"created": (int, float, str), "expires": (int, float)}
)
# A field with one of these in its name may be a credential that nobody can identify.
_SUSPECT: Final = ("token", "secret", "cookie", "password")

# Signs that a browser is using the profile, or did not close it properly.
_ACTIVE: Final = (
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "DevToolsActivePort",
    "lock",
    "lockfile",
)
_SIDE_FILES: Final = tuple(f"{_COOKIES}-{end}" for end in ("journal", "wal", "shm"))
_OTHER_PROFILES: Final = ("Profile *", "Guest Profile")

_TEMP: Final = ".config.json.migrate-{}.tmp"
_LEFT_BY_A_WRITE: Final = (_TEMP.format("*"), "config.json.tmp")

# -- reasons, all of them fixed -----------------------------------------------

UNREADABLE: Final = "it can't be opened"
LINKED: Final = "it is a link, has a second name, or is not what belongs there"
NOT_OURS: Final = "it belongs to another user, or others can replace it"
BAD_PLACE: Final = "the folder is shared, inside another one, or not usable"
UNKNOWN: Final = "its content is not one that this program wrote"
UNSUPPORTED: Final = "it has a field that may be a credential and is not a known one"
INEXACT: Final = "it holds numbers that can't be written back exactly as they are"
NO_MARKER: Final = "this program can't prove that it made the folder"
OPEN_TO_OTHERS: Final = "other users can write to the folder"
ACCESS_LIST: Final = "an access list of macOS allows changes to it, or can't be read"
IN_USE: Final = "the browser profile is open, or was not closed properly"
LAYOUT: Final = "the browser profile is not laid out as expected"
SEVERAL: Final = "there is more than one cookie file"
CHANGED: Final = "it changed since it was listed"
BUSY: Final = "another program is using it"
WRITE_FAILED: Final = "the change could not be made, and the file is as it was"
LEFTOVER: Final = "an interrupted change left a temporary file, which may hold a token"
STRANDED: Final = (
    "the change could not be made, and a temporary copy of config.json is still next to it"
)


class Refused(Exception):
    """Something was not touched. The text is one of the fixed reasons above."""


class NotReady(Refused):
    """The keychain can't be used, so nothing more should be removed."""

    def __init__(self) -> None:
        super().__init__("the keychain is not ready to hold a new credential")


@dataclass(frozen=True)
class Residue:
    """One thing that was found, with what is needed to find the same one again.

    Attributes:
        kind: What it is, one of the fixed names above.
        place: Where it is, without any folder name that a person chose.
        blocked: Why it can only be shown, or None when it can be removed.
    """

    kind: str
    place: str
    blocked: Optional[str]
    _root: "_Root" = field(repr=False)
    _below: tuple[str, ...] = field(repr=False)
    _name: str = field(repr=False)
    _way: tuple["_Id", ...] = field(repr=False)
    _seen: tuple[int, ...] = field(repr=False)
    _content: Optional[bytes] = field(default=None, repr=False)
    _field: Optional[str] = field(default=None, repr=False)

    @property
    def in_settings(self) -> bool:
        """Whether it is a field of ``config.json``, which has to stay."""
        return self._field is not None

    @property
    def is_session(self) -> bool:
        """Whether it is the cookie file of the browser profile."""
        return self.kind == SESSION


@dataclass(frozen=True)
class Problem:
    """Something that could not be judged, so it was left alone."""

    kind: str
    place: str
    why: str


@dataclass(frozen=True)
class Inventory:
    """What one look at the folders found."""

    residues: tuple[Residue, ...]
    problems: tuple[Problem, ...]


_Id = tuple[int, int, int]


@dataclass(frozen=True)
class _Root:
    """A folder to look in.

    Attributes:
        role: ``config`` or ``data``.
        path: The folder.
        shown: How it is named to people.
        fixed: It is the default folder of the original project. Any other one can be
            changed only with the ownership marker of an earlier version.
        problem: Why it is not opened at all, or None.
    """

    role: str
    path: Path
    shown: str
    fixed: bool
    problem: Optional[str] = None


def is_supported() -> bool:
    """Whether this system can do all of it without following a link."""
    return (
        fcntl is not None
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "geteuid")
        and {os.open, os.stat, os.unlink, os.rename} <= os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
        and os.listdir in os.supports_fd
    )


# -- where to look ------------------------------------------------------------


def roots() -> tuple[_Root, ...]:
    """Read the settings once and return the folders to look in.

    A role that a setting moves is looked for there and not in the home folder too: the
    person who moved it may be testing, and the home folder is then none of our business.
    """
    config = _root("config", "APPLEMUSIC_CONFIG_DIR", "~/.config/applemusic-mcp")
    data = _root("data", "APPLEMUSIC_DATA_DIR", "~/.applemusic-mcp")
    try:
        cache: Optional[Path] = paths.cache_dir()
    except RuntimeError:
        cache = None  # nothing is looked for there
    return (
        _apart(config, data.path, cache),
        _apart(data, config.path, cache),
    )


def _root(role: str, variable: str, default: str) -> _Root:
    try:
        fixed = paths.upstream_default(role)
        if os.environ.get(variable):
            path, shown = Path(os.environ[variable]).expanduser(), f"${variable}"
        elif os.environ.get("APPLEMUSIC_MCP_HOME"):
            base = Path(os.environ["APPLEMUSIC_MCP_HOME"]).expanduser()
            path = paths.upstream_default(role, base)
            shown = default.replace("~", "$APPLEMUSIC_MCP_HOME")
        else:
            path, shown = fixed, default
    except RuntimeError:  # no home folder
        return _Root(role, Path(), default, False, BAD_PLACE)
    if path == fixed:
        # Also when a setting spells it out. The server refuses it, but this is the
        # very folder to look in.
        shown = default
    problem = None
    try:
        paths.check_location(path, dedicated=not os.environ.get(variable))
        if path != fixed and paths.is_upstream(path):
            problem = BAD_PLACE  # a folder inside it, or the same one in other letters
    except paths.PathRefused:
        problem = BAD_PLACE
    return _Root(role, path, shown, path == fixed, problem)


def _apart(root: _Root, *others: Optional[Path]) -> _Root:
    """Refuse a folder that contains another one of ours, or is inside it."""
    mine = paths.fold(root.path)
    for other in others:
        if other is None or not other.parts:  # one that could not be worked out
            continue
        theirs = paths.fold(other)
        shorter = min(len(mine), len(theirs))
        if mine[:shorter] == theirs[:shorter]:
            return _Root(root.role, root.path, root.shown, root.fixed, BAD_PLACE)
    return root


# -- opening, without changing anything ---------------------------------------

_FOLDER: Final = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE: Final = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)  # never wait on a pipe
    | getattr(os, "O_CLOEXEC", 0)
)
_OTHERS_WRITE: Final = 0o022


def _id(info: os.stat_result) -> _Id:
    return info.st_dev, info.st_ino, info.st_uid


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    """Everything that changes when a file is replaced or written."""
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_uid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@contextmanager
def _walk(root: Path, below: tuple[str, ...] = ()) -> Iterator[list[int]]:
    """Open every folder down to ``root / below``, each from the one before.

    Args:
        root: A folder of this application, as an absolute path.
        below: Folders inside it.

    Yields:
        The descriptors of all of them, from ``/`` down. The last is the one asked for.

    Raises:
        FileNotFoundError: One does not exist.
        Refused: One is a link, or somebody else could replace what is in it.
    """
    parts = (*root.parts[1:], *below)
    ours = len(root.parts) - 1  # from here on the folders are the application's own
    opened: list[int] = []
    try:
        for i, part in enumerate((root.anchor, *parts)):
            # A folder above may allow passing through and not listing.
            flags = _FOLDER | (getattr(os, "O_PATH", 0) if i < ours else 0)
            fd = _open(part, flags, opened[-1] if opened else None, stat.S_ISDIR)
            opened.append(fd)
            info = os.fstat(fd)
            if i >= ours:
                if info.st_uid != os.geteuid():
                    raise Refused(NOT_OURS)
                continue
            # Whoever can write to a folder above can put another one in place of ours.
            # A shared one with the sticky bit, like /tmp, does not allow that.
            shared = info.st_mode & _OTHERS_WRITE and not info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.geteuid()) or shared:
                raise Refused(NOT_OURS)
        yield opened
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _open(name: str, flags: int, folder: Optional[int], wanted: Callable[[int], bool]) -> int:
    """Open one entry after looking at it, and check that it is the one looked at.

    Raises:
        FileNotFoundError: It does not exist.
        Refused: It is something else, or can't be opened.
    """
    try:
        before = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        raise
    except (OSError, ValueError):  # ValueError: a zero byte in the name
        raise Refused(UNREADABLE) from None
    if not wanted(before.st_mode):
        raise Refused(LINKED)
    try:
        fd = os.open(name, flags, dir_fd=folder)
    except FileNotFoundError:
        raise Refused(CHANGED) from None
    except OSError:
        raise Refused(UNREADABLE) from None
    if _id(os.fstat(fd)) != _id(before):
        os.close(fd)
        raise Refused(CHANGED)
    return fd


def _way(opened: Sequence[int]) -> tuple[_Id, ...]:
    return tuple(_id(os.fstat(fd)) for fd in opened)


def _exists(name: str, folder: int) -> bool:
    """Whether a name is taken, by whatever it is. A link counts and is not followed."""
    try:
        os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        raise Refused(UNREADABLE) from None
    return True


@contextmanager
def _file(name: str, folder: int) -> Iterator[int]:
    """Open a plain file of this user with a single name.

    Raises:
        FileNotFoundError: It does not exist.
        Refused: It is anything else.
    """
    fd = _open(name, _FILE, folder, stat.S_ISREG)
    try:
        info = os.fstat(fd)
        if info.st_nlink != 1:
            raise Refused(LINKED)  # a removal here would not remove the other name
        if info.st_uid != os.geteuid():
            raise Refused(NOT_OURS)
        yield fd
    finally:
        os.close(fd)


def _content(fd: int) -> bytes:
    """Read a whole file from its start.

    Raises:
        Refused: It is too large to be one of ours, or it changed meanwhile.
    """
    before = _stamp(os.fstat(fd))
    found = b""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        while len(found) <= _MAX_BYTES:
            part = os.read(fd, _MAX_BYTES + 1 - len(found))
            if not part:
                break
            found += part
    except OSError:
        raise Refused(UNREADABLE) from None
    if len(found) > _MAX_BYTES:
        raise Refused(UNKNOWN)
    if _stamp(os.fstat(fd)) != before:
        raise Refused(CHANGED)
    return found


# -- what a file holds --------------------------------------------------------


class _Ambiguous(ValueError):
    """The JSON has a name twice or a number that is none."""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _Ambiguous
    return found


def _no_constant(_: str) -> Any:
    raise _Ambiguous  # NaN and Infinity are not JSON


def _parse(raw: bytes) -> tuple[Optional[dict[str, Any]], bool]:
    """Read a JSON object.

    Returns:
        The object, or None when the content is anything else, and whether every
        number in it would be written back with the same characters.
    """
    exact = True

    def number(kind: Callable[[str], Any]) -> Callable[[str], Any]:
        def read(text: str) -> Any:
            nonlocal exact
            value = kind(text)
            exact = exact and json.dumps(value) == text
            return value

        return read

    found: Any = None
    try:
        found = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_no_constant,
            parse_float=number(float),
            parse_int=number(int),
        )
    except (ValueError, RecursionError):
        # The error quotes the document. It ends here, and nothing is raised from it.
        found = None
    return (found if isinstance(found, dict) else None), exact


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_record(value: Any, shape: _Shape) -> bool:
    """Whether a value is a token as a version of this program wrote it."""
    if not isinstance(value, dict) or not _is_text(value.get(shape.key)):
        return False
    for name, content in value.items():
        if name == shape.key:
            continue
        # bool is a kind of int in Python, and never what a version wrote.
        if name not in shape.extra or isinstance(content, bool):
            return False
        if not isinstance(content, _TYPES.get(name, (str,))):
            return False
    return True


def _holds_something(value: Any) -> bool:
    return isinstance(value, (str, dict, list)) and bool(value)


def _has_unknown_credential(value: Any, *, top: bool = True) -> bool:
    """Whether a field that no version wrote looks like one for a credential."""
    if isinstance(value, list):
        return any(_has_unknown_credential(item, top=False) for item in value)
    if not isinstance(value, dict):
        return False
    for name, content in value.items():
        if top and name in _TOKENS:
            continue
        if any(word in name.casefold() for word in _SUSPECT) and _holds_something(content):
            return True
        if _has_unknown_credential(content, top=False):
            return True
    return False


# -- looking ------------------------------------------------------------------


def inspect(places: Sequence[_Root]) -> Inventory:
    """Look for credentials that were left behind. Nothing is changed.

    Args:
        places: What ``roots`` returned.
    """
    residues: list[Residue] = []
    problems: list[Problem] = []
    for root in places:
        look = _look_in_config if root.role == "config" else _look_in_data
        try:
            if root.problem:
                raise Refused(root.problem)
            look(root, residues, problems)
        except FileNotFoundError:
            continue  # no folder, nothing in it
        except Refused as why:
            problems.append(Problem("folder", root.shown, str(why)))
        except OSError:
            problems.append(Problem("folder", root.shown, UNREADABLE))
    return Inventory(tuple(residues), tuple(problems))


def _blocked(root: _Root, opened: Sequence[int], below: int = 0) -> Optional[str]:
    """Why nothing can be removed from an open folder of ours, or None.

    Whoever can write to a folder on the way can put another file in place of ours. The
    bits of the folders above were checked when they were opened, their access lists are
    checked here.

    Args:
        root: The folder that was asked for.
        opened: Every folder from ``/`` down to the one with the file, open.
        below: How many of them are inside ``root``.
    """
    own = opened[-1 - below :]
    if any(os.fstat(folder).st_mode & _OTHERS_WRITE for folder in own):
        return OPEN_TO_OTHERS
    if not root.fixed and not paths.has_valid_upstream_marker(own[0], root.role):
        return NO_MARKER
    if any(access_list.allows_change(folder) for folder in opened):
        return ACCESS_LIST
    return None


def _file_blocked(fd: int) -> Optional[str]:
    """Why an open file can't be removed, or None."""
    return ACCESS_LIST if access_list.allows_change(fd) else None


def _look_in_config(root: _Root, residues: list[Residue], problems: list[Problem]) -> None:
    with _walk(root.path) as opened:
        folder, way = opened[-1], _way(opened)
        blocked = _blocked(root, opened)

        def look(kind: str, name: str, read: Callable[[int], None]) -> None:
            try:
                with _file(name, folder) as fd:
                    read(fd)
            except FileNotFoundError:
                pass
            except Refused as why:
                problems.append(Problem(kind, f"{root.shown}/{name}", str(why)))

        def found(
            kind: str,
            name: str,
            fd: int,
            content: Optional[bytes] = None,
            key: Optional[str] = None,
            why: Optional[str] = None,
        ) -> None:
            place = f"{root.shown}/{name}" + (f", field {key}" if key else "")
            seen = _stamp(os.fstat(fd))
            reason = blocked or _file_blocked(fd) or why
            residues.append(Residue(kind, place, reason, root, (), name, way, seen, content, key))

        for key, shape in _TOKENS.items():
            name = f"{key}.json"

            def token(fd: int, shape: _Shape = shape, name: str = name) -> None:
                content = _content(fd)
                if not _is_record(_parse(content)[0], shape):
                    raise Refused(UNKNOWN)
                found(shape.kind, name, fd, content)

            look(shape.kind, name, token)

        def settings(fd: int) -> None:
            content = _content(fd)
            values, exact = _parse(content)
            if values is None:
                raise Refused(UNKNOWN)
            strange = _has_unknown_credential(values)
            for key, shape in _TOKENS.items():
                value = values.get(key)
                if _is_text(value) or _is_record(value, shape):
                    found(shape.kind, _CONFIG, fd, content, key, None if exact else INEXACT)
                elif _holds_something(value):
                    strange = True
            if strange:
                raise Refused(UNSUPPORTED)

        look(SETTINGS, _CONFIG, settings)
        # Its content is not read: the name and the folder say enough.
        look(PAGE, _AUTH_PAGE, lambda fd: found(PAGE, _AUTH_PAGE, fd))

        for pattern in _LEFT_BY_A_WRITE:
            if any(fnmatch.fnmatchcase(name, pattern) for name in os.listdir(folder)):
                problems.append(Problem(SETTINGS, f"{root.shown}/{pattern}", LEFTOVER))


def _look_in_data(root: _Root, residues: list[Residue], problems: list[Problem]) -> None:
    with _walk(root.path):
        pass  # a folder that is missing or not ours is not a matter of the profile
    try:
        store = _cookie_store(root.path)
        if store is None:
            return
        with _walk(root.path, store) as opened, _file(_COOKIES, opened[-1]) as fd:
            place = "/".join((root.shown, *store, _COOKIES))
            seen, way = _stamp(os.fstat(fd)), _way(opened)
            blocked = _blocked(root, opened, len(store)) or _file_blocked(fd)
        residues.append(Residue(SESSION, place, blocked, root, store, _COOKIES, way, seen))
    except FileNotFoundError:
        problems.append(Problem(SESSION, f"{root.shown}/{_CHROME}", CHANGED))
    except Refused as why:
        problems.append(Problem(SESSION, f"{root.shown}/{_CHROME}", str(why)))


def _cookie_store(data: Path) -> Optional[tuple[str, ...]]:
    """Find the folder of the one cookie file in the profile, by names alone.

    Returns:
        The folders below ``data``, or None when the profile has no session.

    Raises:
        Refused: The profile is in use, or it is not one that can be judged.
    """
    stores: list[tuple[str, ...]] = []
    active = unfinished = strange = False
    for below in ((_CHROME,), (_CHROME, "Default"), (_CHROME, "Default", "Network")):
        try:
            with _walk(data, below) as opened:
                folder = opened[-1]
                if len(below) < 3:
                    active = active or any(_exists(name, folder) for name in _ACTIVE)
                if len(below) == 1:
                    # Names only: which profiles there are, not what is in them.
                    names = os.listdir(folder)
                    strange = _exists(_COOKIES, folder) or any(
                        fnmatch.fnmatchcase(n, p) for n in names for p in _OTHER_PROFILES
                    )
                    continue
                unfinished = unfinished or any(_exists(name, folder) for name in _SIDE_FILES)
                if _exists(_COOKIES, folder):
                    stores.append(below)
        except FileNotFoundError:
            break  # no profile at all, or an empty one
    if strange:
        raise Refused(LAYOUT)
    if not stores and not unfinished:
        return None
    if active or unfinished:
        raise Refused(IN_USE)
    if len(stores) > 1:
        raise Refused(SEVERAL)
    return stores[0]


# -- removing -----------------------------------------------------------------


def by_file(residues: Sequence[Residue]) -> list[list[Residue]]:
    """Group what is in the same file, because a file is changed once."""
    groups: dict[tuple[str, tuple[str, ...], str], list[Residue]] = {}
    for residue in residues:
        key = (residue._root.role, residue._below, residue._name)
        groups.setdefault(key, []).append(residue)
    return list(groups.values())


def remove(residues: Sequence[Residue], store_check: Callable[[], None]) -> None:
    """Remove what a person has confirmed from one file.

    A file of its own is deleted. From ``config.json`` only the fields go.

    Args:
        residues: Things from one inventory that are in the same file.
        store_check: Raises when the keychain can't be used. A credential goes only
            when there is a place for the one that replaces it. It is called before
            anything is written, and again right before the change.

    Raises:
        NotReady: ``store_check`` raised. Nothing was changed.
        Refused: Nothing was changed, except as ``STRANDED`` says.
    """

    def check_ready() -> None:
        try:
            store_check()
        except Exception:  # noqa: BLE001 - any doubt is a no, and its text stays here
            raise NotReady from None

    first = residues[0]
    if first.blocked:
        raise Refused(first.blocked)
    check_ready()
    try:
        with (
            _walk(first._root.path, first._below) as opened,
            _file(first._name, opened[-1]) as fd,
        ):
            _lock(fd)

            def last_check() -> None:
                check_ready()
                _compare(first, opened, fd)

            _compare(first, opened, fd)
            if first._field is None:
                last_check()
                _delete(first._name, opened[-1])
            else:
                fields = {residue._field for residue in residues}
                _replace(_without(first._content or b"", fields), opened[-1], last_check)
    except FileNotFoundError:
        raise Refused(CHANGED) from None
    except OSError:
        raise Refused(WRITE_FAILED) from None


def _lock(fd: int) -> None:
    """Keep out programs that ask first. The lock ends when the file is closed.

    Raises:
        Refused: One of them has it, or this disk has no locks.
    """
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Refused(BUSY) from None


def _compare(residue: Residue, opened: Sequence[int], fd: int) -> None:
    """Refuse unless everything is still as it was when the person saw it.

    Args:
        residue: What was shown.
        opened: The folders on the way, open.
        fd: The file, open.
    """
    root = residue._root
    if root.role == "data" and _cookie_store(root.path) != residue._below:
        raise Refused(CHANGED)
    # Again from the top: an open folder stays the same one after it is moved away.
    with _walk(root.path, residue._below) as again:
        if not _way(again) == _way(opened) == residue._way:
            raise Refused(CHANGED)
        blocked = _blocked(root, again, len(residue._below)) or _file_blocked(fd)
        if blocked:
            raise Refused(blocked)
        named = os.stat(residue._name, dir_fd=again[-1], follow_symlinks=False)
    if not _stamp(named) == _stamp(os.fstat(fd)) == residue._seen:
        raise Refused(CHANGED)
    if residue._content is not None and _content(fd) != residue._content:
        raise Refused(CHANGED)


def _delete(name: str, folder: int) -> None:
    os.unlink(name, dir_fd=folder)
    _settle(folder)


def _settle(folder: int) -> None:
    """Ask the disk to keep the change. It is already made, so an error means nothing."""
    try:
        os.fsync(folder)
    except OSError:
        pass


def _without(content: bytes, fields: set[Optional[str]]) -> bytes:
    """Return ``config.json`` without some of its fields and with all the others.

    Raises:
        Refused: The rest can't be written back exactly.
    """
    values, exact = _parse(content)
    if values is None or not exact:
        raise Refused(INEXACT)
    kept = {name: value for name, value in values.items() if name not in fields}
    try:
        new = json.dumps(kept, indent=2, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:  # half of a character, which only an escape can write
        new = json.dumps(kept, indent=2).encode("utf-8")
    if _parse(new) != (kept, True):
        raise Refused(INEXACT)
    return new


def _replace(new: bytes, folder: int, last_check: Callable[[], None]) -> None:
    """Put a new ``config.json`` in place of the old one in a single step.

    Args:
        new: The whole content.
        folder: The config folder, open.
        last_check: Raises when the old file must stay. Called right before the step.
    """
    temp = _TEMP.format(os.urandom(8).hex())
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(temp, flags, 0o600, dir_fd=folder)
    try:
        try:
            rest = memoryview(new)
            while rest:
                rest = rest[os.write(fd, rest) :]
            os.fsync(fd)
            last_check()
            named = os.stat(temp, dir_fd=folder, follow_symlinks=False)
            written = os.fstat(fd)
            if (
                _stamp(named) != _stamp(written)
                or written.st_nlink != 1
                or written.st_mode & 0o177
                or _content(fd) != new
            ):
                raise Refused(CHANGED)
            os.replace(temp, _CONFIG, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException as why:  # also Ctrl+C: the copy must not stay behind
            if not _discard(temp, fd, folder) and isinstance(why, Exception):
                raise Refused(STRANDED) from None
            raise
    finally:
        os.close(fd)
    _settle(folder)


def _discard(temp: str, fd: int, folder: int) -> bool:
    """Delete our own temporary file. One that took its name is not ours and stays.

    Returns:
        Whether nothing of it is left.
    """
    try:
        named = os.stat(temp, dir_fd=folder, follow_symlinks=False)
        if _id(named) != _id(os.fstat(fd)):
            return False
        os.unlink(temp, dir_fd=folder)
    except FileNotFoundError:
        # Moved into place, or taken away with what it holds.
        return os.fstat(fd).st_nlink == 0 or _is_in_place(fd, folder)
    except OSError:
        return False
    return True


def _is_in_place(fd: int, folder: int) -> bool:
    try:
        return _id(os.stat(_CONFIG, dir_fd=folder, follow_symlinks=False)) == _id(os.fstat(fd))
    except OSError:
        return False


# -- the hint at the start of the server --------------------------------------


def may_have_residues() -> bool:
    """Whether a name that an earlier version used is there.

    For the start of the server, so it knows less than the command: it opens no file,
    lists no folder and does not enter the browser profile. A ``config.json`` with
    nothing but preferences is enough for a yes. An error is a no.
    """
    try:
        if not is_supported():
            return False
        names = {
            "config": (_CONFIG, *(f"{key}.json" for key in _TOKENS), _AUTH_PAGE),
            "data": (_CHROME,),
        }
        return any(_has_any(root, names[root.role]) for root in roots() if not root.problem)
    except Exception:  # noqa: BLE001 - a hint must never stop the server or say why
        return False


def _has_any(root: _Root, names: Sequence[str]) -> bool:
    try:
        with _walk(root.path) as opened:
            return any(_exists(name, opened[-1]) for name in names)
    except (OSError, Refused):
        return False
