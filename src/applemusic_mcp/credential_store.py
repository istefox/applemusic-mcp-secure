"""Credential storage in the macOS login keychain, and nowhere else.

This module owns all Keychain access (ADR 0001, section 5): nothing else in the
project imports ``keyring``. There is no fallback. When the Keychain cannot be
used, every function raises a :class:`StoreError` that says why, and the caller
stops. Error messages are fixed text: they never contain a stored value.
"""

from __future__ import annotations

import calendar
import configparser
import ctypes
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import byref, c_char_p, c_int32, c_ubyte, c_uint32, c_void_p
from ctypes.util import find_library
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Protocol

try:
    import fcntl
    import pwd
except ImportError:  # pragma: no cover - Windows: the module loads, no store opens
    fcntl = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

from . import destructive, policy
from .redaction import register_secret

SERVICE = "applemusic-mcp-secure"
PRIVATE_KEY = "musickit-private-key"
USER_TOKEN = "music-user-token"
KINDS = (PRIVATE_KEY, USER_TOKEN)

# The identifier that the ad hoc signature of the project's own interpreter carries.
INTERPRETER_IDENTIFIER = "io.github.istefox.applemusic-mcp-secure.python"

SCHEMA = 1
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_MACOS_BACKEND = "keyring.backends.macOS.Keyring"

_ERR_ITEM_NOT_FOUND = -25300  # errSecItemNotFound
_UNLOCKED_BIT = 1  # kSecUnlockStateStatus

LOCK_WAIT = 10.0  # seconds that a change waits for another one; a save takes far less
_LOCK_POLL = 0.05

_LABELS = {PRIVATE_KEY: "MusicKit private key", USER_TOKEN: "Music User Token"}
_HOW_TO_ADD = {
    PRIVATE_KEY: "Import it with `applemusic-mcp-secure import-key`.",
    # To change together with sign_in.AVAILABLE.
    USER_TOKEN: "Signing in (`applemusic-mcp-secure login`) is not available in this version yet.",
}


# --- Errors -------------------------------------------------------------------


class StoreError(Exception):
    """A credential operation stopped. ``str()`` is safe to show to the user."""

    def __str__(self) -> str:
        return f"{type(self).__name__}: {super().__str__()}"


class StoreLocked(StoreError):
    """The login keychain is locked."""


class StoreStateUnknown(StoreError):
    """The state of the keychain cannot be established."""


class StoreAccessDenied(StoreError):
    """The keychain is unlocked and macOS refuses the item."""


class StoreInterpreterRejected(StoreError):
    """The running Python is not the project's own, or is not isolated."""


class StoreBackendRejected(StoreError):
    """The platform or the environment would change where secrets go."""


class StoreDeleteRefused(StoreError):
    """An item is still in the keychain after an attempt to delete it."""


class StoreChangeBlocked(StoreError):
    """Another change is running, or this one cannot be kept apart from others."""


class StoreReplaceFailed(StoreError):
    """A save failed after the old value was deleted.

    Attributes:
        restored: True if the old value is back. False if it is lost, or if another
            program has saved a newer one, which stays. The message says which.
    """

    def __init__(self, message: str, restored: bool) -> None:
        super().__init__(message)
        self.restored = restored


class CredentialMissing(StoreError, FileNotFoundError):
    """There is no item for this credential.

    Also a ``FileNotFoundError``: callers already treat that as "not set up yet",
    which is a normal state, unlike every other error here.
    """


class CredentialExpired(StoreError):
    """The credential is past its expiry, or Apple refused it."""


class CredentialInvalid(StoreError):
    """The stored document is damaged or has an unknown schema."""


def _locked() -> StoreLocked:
    return StoreLocked(
        "The login keychain is locked. Unlock it, for example in Keychain Access, and try again."
    )


def _state_unknown(why: str) -> StoreStateUnknown:
    return StoreStateUnknown(
        f"{why} Credentials are not used. The items can still be deleted in Keychain Access."
    )


def _change_blocked(why: str) -> StoreChangeBlocked:
    return StoreChangeBlocked(f"{why} Nothing was changed.")


def _denied(kind: str) -> StoreAccessDenied:
    return StoreAccessDenied(
        f"macOS refused access to the {_LABELS[kind]} item. This version of the tool cannot use "
        "an item saved by another one. After a Python update, follow the update procedure."
    )


def _delete_refused(kind: str) -> StoreDeleteRefused:
    return StoreDeleteRefused(
        f"The {_LABELS[kind]} is still in the keychain. Delete the item {kind!r} of "
        f"{SERVICE!r} in Keychain Access, then repeat the command."
    )


def _invalid(kind: str) -> CredentialInvalid:
    return CredentialInvalid(
        f"The stored {_LABELS[kind]} is damaged or has an unknown format. {_HOW_TO_ADD[kind]}"
    )


# --- Stored document ------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    """One stored credential. The value is left out of ``repr`` on purpose.

    Attributes:
        kind: ``PRIVATE_KEY`` or ``USER_TOKEN``.
        value: The secret.
        created_at: UTC time of the save.
        expires_at: UTC expiry, only when it is known.
        team_id: Apple team ID, private key only.
        key_id: MusicKit key ID, private key only.
    """

    kind: str
    value: str = field(repr=False)
    created_at: str
    expires_at: Optional[str] = None
    team_id: Optional[str] = None
    key_id: Optional[str] = None

    def to_json(self) -> str:
        """Return the document saved in the keychain."""
        doc: dict[str, Any] = {
            "schema": SCHEMA,
            "kind": self.kind,
            "value": self.value,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }
        # The three always change together, so they share one item.
        if self.kind == PRIVATE_KEY:
            doc.update(team_id=self.team_id, key_id=self.key_id)
        return json.dumps(doc)

    @property
    def expired(self) -> bool:
        """Whether a known expiry is past."""
        return self.expires_at is not None and _timestamp(self.expires_at) <= time.time()


def _timestamp(text: str) -> float:
    return calendar.timegm(time.strptime(text, _TIME_FORMAT))


def _parse(kind: str, raw: str) -> Credential:
    """Turn a stored document into a Credential.

    Raises:
        CredentialInvalid: The document is damaged or has an unknown schema.
    """
    try:
        doc = json.loads(raw)
        texts = [doc["value"], doc["created_at"]]
        if kind == PRIVATE_KEY:
            texts += [doc["team_id"], doc["key_id"]]
        valid = (
            type(doc["schema"]) is int
            and doc["schema"] == SCHEMA
            and doc["kind"] == kind
            and all(isinstance(t, str) and t for t in texts)
        )
        _timestamp(doc["created_at"])
        if doc["expires_at"] is not None:
            _timestamp(doc["expires_at"])
    except (ValueError, KeyError, TypeError):
        valid = False
    # Raised outside the handler: a JSONDecodeError keeps the whole document, and
    # chaining it here would carry the secret along.
    if not valid:
        raise _invalid(kind)
    return Credential(
        kind=kind,
        value=doc["value"],
        created_at=doc["created_at"],
        expires_at=doc["expires_at"],
        team_id=doc.get("team_id"),
        key_id=doc.get("key_id"),
    )


def _is_valid(kind: str, raw: str) -> bool:
    try:
        _parse(kind, raw)
    except CredentialInvalid:
        return False
    return True


@dataclass(frozen=True)
class ItemStatus:
    """What is known about one item, without its value.

    Attributes:
        state: ``present``, ``missing``, ``expired`` or ``not readable``.
        error: Why the item is not usable, or None when it is present.
    """

    state: str
    error: Optional[StoreError] = None


# --- macOS calls ------------------------------------------------------------------


class Backend(Protocol):
    """The part of a keyring backend that the store uses."""

    def get_password(self, service: str, username: str) -> Optional[str]: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def delete_password(self, service: str, username: str) -> None: ...


class SecurityCalls(Protocol):
    """Direct Security framework calls that keyring does not offer."""

    def has_project_identity(self) -> bool: ...

    def disable_dialogs(self) -> bool: ...

    def unlocked(self) -> Optional[bool]: ...

    def default_is_login(self) -> Optional[bool]: ...


class MacSecurity:
    """Security framework through ctypes, as keyring itself does."""

    def __init__(self) -> None:
        sec = ctypes.CDLL(find_library("Security"))
        cf = ctypes.CDLL(find_library("CoreFoundation"))
        ref_out = ctypes.POINTER(c_void_p)
        # Without argtypes ctypes passes 32-bit ints, which cuts pointers in half.
        for lib, name, args, result in (
            (cf, "CFStringCreateWithCString", [c_void_p, c_char_p, c_uint32], c_void_p),
            (cf, "CFRelease", [c_void_p], None),
            (sec, "SecCodeCopySelf", [c_uint32, ref_out], c_int32),
            (sec, "SecRequirementCreateWithString", [c_void_p, c_uint32, ref_out], c_int32),
            (sec, "SecCodeCheckValidity", [c_void_p, c_uint32, c_void_p], c_int32),
            (sec, "SecKeychainSetUserInteractionAllowed", [c_ubyte], c_int32),
            (sec, "SecKeychainGetStatus", [c_void_p, ctypes.POINTER(c_uint32)], c_int32),
            (sec, "SecKeychainCopyDefault", [ref_out], c_int32),
            (sec, "SecKeychainCopyLogin", [ref_out], c_int32),
            (sec, "SecKeychainGetPath", [c_void_p, ctypes.POINTER(c_uint32), c_char_p], c_int32),
        ):
            function = getattr(lib, name)
            function.argtypes = args
            function.restype = result
        self._sec = sec
        self._cf = cf

    def has_project_identity(self) -> bool:
        """Whether this process carries the project's signature.

        Asks macOS about the running process instead of looking at a path.
        """
        utf8 = 0x08000100
        text = self._cf.CFStringCreateWithCString(
            None, f'identifier "{INTERPRETER_IDENTIFIER}"'.encode(), utf8
        )
        code, requirement = c_void_p(), c_void_p()
        try:
            return bool(
                self._sec.SecCodeCopySelf(0, byref(code)) == 0
                and self._sec.SecRequirementCreateWithString(text, 0, byref(requirement)) == 0
                and self._sec.SecCodeCheckValidity(code, 0, requirement) == 0
            )
        finally:
            for ref in (text, code.value, requirement.value):
                if ref:
                    self._cf.CFRelease(ref)

    def disable_dialogs(self) -> bool:
        """Keep Keychain dialogs away from this process. True on success."""
        return bool(self._sec.SecKeychainSetUserInteractionAllowed(0) == 0)

    def unlocked(self) -> Optional[bool]:
        """Whether the default keychain is unlocked, None if macOS cannot say."""
        bits = c_uint32(0)
        if self._sec.SecKeychainGetStatus(None, byref(bits)) != 0:
            return None
        return bool(bits.value & _UNLOCKED_BIT)

    def default_is_login(self) -> Optional[bool]:
        """Whether items go to the login keychain, None if macOS cannot say."""
        default = self._path(self._sec.SecKeychainCopyDefault)
        login = self._path(self._sec.SecKeychainCopyLogin)
        if default is None or login is None:
            return None
        return default == login

    def _path(self, copy: Callable[..., int]) -> Optional[bytes]:
        keychain = c_void_p()
        if copy(byref(keychain)) != 0:
            return None
        try:
            size, buffer = c_uint32(1024), ctypes.create_string_buffer(1024)
            if self._sec.SecKeychainGetPath(keychain, byref(size), buffer) != 0:
                return None
            return buffer.value
        finally:
            self._cf.CFRelease(keychain)


def _macos_backend() -> Backend:
    # Imported here, after the checks: the class reads KEYCHAIN_PATH at import time.
    # Named directly, because keyring's own selection can be steered from outside.
    from keyring.backends.macOS import Keyring

    backend: Backend = Keyring()  # type: ignore[no-untyped-call]
    return backend


# --- Checks at start ----------------------------------------------------------------


def _is_isolated() -> bool:
    return bool(sys.flags.isolated)


def _keyring_config_path() -> Path:
    # Same rule as keyring.util.platform_ on macOS, without importing keyring yet.
    root = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(root, "python_keyring", "keyringrc.cfg")


def _check_platform() -> None:
    if sys.platform != "darwin":
        raise StoreBackendRejected("Credentials are kept only in the macOS login keychain.")


def _check_environment() -> None:
    """Refuse variables and files that change what the libraries do.

    Raises:
        StoreBackendRejected: One is present. The message names it, never its content.
    """
    fixed = ("PYTHON_KEYRING_BACKEND", "SSLKEYLOGFILE", "KEYCHAIN_PATH")
    names = [n for n in os.environ if n in fixed or n.startswith("KEYRING_PROPERTY_")]
    if names:
        raise StoreBackendRejected(
            f"Remove from the environment, then try again: {', '.join(sorted(names))}."
        )

    path = _keyring_config_path()
    config = configparser.RawConfigParser()
    try:
        with open(path, encoding="utf-8") as f:
            config.read_file(f)
        chosen = config.get("backend", "default-keyring", fallback=_MACOS_BACKEND).strip()
        harmless = chosen == _MACOS_BACKEND and not config.has_option("backend", "keyring-path")
    except (FileNotFoundError, NotADirectoryError):
        return
    except (OSError, ValueError, configparser.Error):
        harmless = False  # it cannot be judged, so it is not trusted
    if not harmless:
        raise StoreBackendRejected(
            f"The file {path} changes how keyring works. Remove it, then try again."
        )


def _check_interpreter(security: SecurityCalls) -> None:
    if not _is_isolated():
        raise StoreInterpreterRejected(
            "Python is not in isolated mode. Start the tool with the project's own command."
        )
    if not security.has_project_identity():
        raise StoreInterpreterRejected(
            "This Python is not the project's own. Start the tool with the project's own "
            "command. If that does not help, repeat the installation."
        )


# --- One change at a time -------------------------------------------------------------

# A replacement takes several keychain calls, and macOS offers no transaction around
# them. Two changes at once could undo each other, so they take turns: threads through
# the first lock, processes through the second one. The first can be taken again by the
# thread that holds it, which would otherwise wait for itself.
_thread_lock = threading.RLock()
_lock_depth = 0


def _lock_folder() -> Path:
    """The folder that every process of this user locks: ``~/Library``.

    It comes from the account and not from ``HOME`` or this project's settings. Those
    can differ between two processes that share one keychain. Only the user can open
    this folder, so another user cannot hold the lock.
    """
    return Path(pwd.getpwuid(os.geteuid()).pw_dir, "Library")


def _lock_processes(deadline: float) -> int:
    """Take the lock between processes, and return the descriptor that holds it.

    The lock is on the folder itself: no file is created. macOS drops it when the
    descriptor closes, also when the process is killed.

    Raises:
        StoreChangeBlocked: The time is over, or the folder cannot be locked.
    """
    unusable = "Changes to the credentials cannot be kept apart from those of other programs."
    if fcntl is None:
        raise _change_blocked(unusable)
    try:
        fd = os.open(_lock_folder(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (OSError, KeyError):  # KeyError: the account is unknown
        raise _change_blocked(unusable) from None
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise _change_blocked(unusable)
        while True:
            # Asked again and again instead of waiting in the call, which has no time limit.
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _busy() from None
            except OSError:
                raise _change_blocked(unusable) from None
            time.sleep(_LOCK_POLL)
    except BaseException:  # also Ctrl-C during the wait
        os.close(fd)
        raise


def _busy() -> StoreChangeBlocked:
    return _change_blocked("Another command is changing the credentials. Try again in a moment.")


@contextmanager
def _one_change_at_a_time() -> Iterator[None]:
    """Keep every other change by this project out, in this process and in others.

    Raises:
        StoreChangeBlocked: Not possible within ``LOCK_WAIT``. Nothing was touched.
    """
    global _lock_depth
    deadline = time.monotonic() + LOCK_WAIT
    if not _thread_lock.acquire(timeout=LOCK_WAIT):
        raise _busy()
    fd = None
    try:
        if _lock_depth == 0:
            fd = _lock_processes(deadline)
        _lock_depth += 1
        try:
            yield
        finally:
            _lock_depth -= 1
    finally:
        if fd is not None:
            os.close(fd)  # also releases the lock
        _thread_lock.release()


# --- Store ----------------------------------------------------------------------------


class _Slot(Enum):
    """What a failed save left behind."""

    RESTORED = "restored"
    LOST = "lost"
    NEWER = "newer"  # a value that another program saved meanwhile


class CredentialStore:
    """The two items of this project in the login keychain.

    Args:
        security: Security framework calls. Only tests pass their own.
        backend_factory: Creates the keyring backend, called after the checks. Only
            tests pass their own.

    Raises:
        StoreBackendRejected: Wrong platform, variable or configuration file.
        StoreInterpreterRejected: Wrong interpreter, or Python is not isolated.
        StoreStateUnknown: The Security framework calls are not usable.
    """

    def __init__(
        self,
        security: Optional[SecurityCalls] = None,
        backend_factory: Optional[Callable[[], Backend]] = None,
    ) -> None:
        _check_platform()
        _check_environment()
        if security is None:
            try:
                security = MacSecurity()
            except (OSError, AttributeError, TypeError):
                # The keychain calls are deprecated: one day macOS may drop them.
                raise _state_unknown("macOS does not offer the keychain calls.") from None
        _check_interpreter(security)
        if not security.disable_dialogs():
            raise _state_unknown("Keychain dialogs cannot be switched off.")
        self._security = security
        # Looked up now, not in the signature, so the guard of the tests can replace it.
        self._backend = (backend_factory or _macos_backend)()

    # -- public operations --

    def read(self, kind: str) -> Credential:
        """Return a credential.

        Raises:
            CredentialMissing: There is no such item.
            CredentialInvalid: The document is damaged.
            CredentialExpired: Its known expiry is past.
            StoreLocked, StoreStateUnknown, StoreAccessDenied: See the class docs.
        """
        self._require_ready()
        raw = self._find(kind)
        if raw is None:
            # "Not found" is also the answer when the keychain went away meanwhile.
            self._require_ready()
            raise CredentialMissing(f"There is no {_LABELS[kind]}. {_HOW_TO_ADD[kind]}")
        credential = _parse(kind, raw)
        if kind == USER_TOKEN:  # it has no shape of its own; also an expired one counts
            register_secret(credential.value)
        if credential.expired:
            raise CredentialExpired(f"The {_LABELS[kind]} has expired. {_HOW_TO_ADD[kind]}")
        return credential

    def status(self, kind: str) -> ItemStatus:
        """Describe an item without returning its value. Never raises a StoreError."""
        try:
            self.read(kind)
        except CredentialMissing as error:
            return ItemStatus("missing", error)
        except CredentialExpired as error:
            return ItemStatus("expired", error)
        except StoreError as error:
            return ItemStatus("not readable", error)
        return ItemStatus("present")

    def delete(self, kind: str) -> bool:
        """Delete an item and check that it is gone.

        Returns:
            True if an item was deleted, False if there was none.

        Raises:
            StoreDeleteRefused: The item is still there.
            StoreLocked, StoreStateUnknown, StoreChangeBlocked: Nothing was deleted.
            DestructiveOperationDenied: A client's call led here.
        """
        if policy.keeps_credentials():
            destructive.deny()
        with _one_change_at_a_time():
            # A locked keychain does not stop a deletion in macOS, so this check must.
            self._require_ready()
            return self._remove(kind)

    def save(
        self,
        kind: str,
        value: str,
        *,
        expires_at: Optional[float] = None,
        team_id: Optional[str] = None,
        key_id: Optional[str] = None,
    ) -> None:
        """Save a credential, replacing the old one.

        Changes by this project take turns, across threads and processes. A program
        that does not take part, such as Keychain Access, can still come in between.

        Args:
            kind: ``PRIVATE_KEY`` or ``USER_TOKEN``.
            value: The secret.
            expires_at: Expiry as a Unix time, only when it is known.
            team_id: Apple team ID, required for the private key.
            key_id: MusicKit key ID, required for the private key.

        Raises:
            ValueError: A required field is empty.
            StoreChangeBlocked: Another change did not end in time. Nothing changed.
            StoreDeleteRefused: The old item cannot be deleted. Nothing changed.
            StoreReplaceFailed: Failed after the old value was deleted. Its
                ``restored`` attribute says whether the old value is back. A value
                that another program saved meanwhile is left alone.
            StoreError: Any other reason. Nothing changed.
        """
        if kind not in KINDS or not value or (kind == PRIVATE_KEY and not (team_id and key_id)):
            raise ValueError("A credential field is missing.")
        if kind == USER_TOKEN:  # before anything can fail and quote it
            register_secret(value)
        new = Credential(
            kind=kind,
            value=value,
            created_at=_utc(time.time()),
            expires_at=None if expires_at is None else _utc(expires_at),
            team_id=team_id,
            key_id=key_id,
        ).to_json()
        with _one_change_at_a_time():  # the way back belongs to the same turn
            self._replace(kind, new)

    # -- moving the items to another Python (only _handover, during an update) --
    #
    # macOS ties an item to the Python that saved it, so an update to another Python has
    # to delete each item with the old one and save it with the new one. ``read`` and
    # ``save`` do not fit: they refuse an expired item and write a new creation time.

    def check_ready(self) -> None:
        """Raise a StoreError unless items can be read and changed right now."""
        self._require_ready()

    def take_all(self) -> dict[str, str]:
        """Return the stored document of every item, by kind, also when it has expired.

        Raises:
            CredentialInvalid: A document is damaged, so it is not worth moving.
            StoreLocked, StoreStateUnknown, StoreAccessDenied: See the class docs.
        """
        self._require_ready()
        found = {}
        for kind in KINDS:
            raw = self._find(kind)
            if raw is not None:
                self.check_document(kind, raw)
                found[kind] = raw
        # "Not found" is also the answer when the keychain went away meanwhile.
        self._require_ready()
        return found

    @staticmethod
    def check_document(kind: str, raw: str) -> None:
        """Raise ``CredentialInvalid`` unless ``raw`` is a valid document of this kind."""
        credential = _parse(kind, raw)
        if kind == USER_TOKEN:
            register_secret(credential.value)

    def holds(self, kind: str, raw: Optional[str]) -> bool:
        """Whether the item is exactly this document, or missing for None."""
        self._require_ready()
        same = self._find(kind) == raw
        self._require_ready()
        return same

    def remove_exact(self, kind: str, raw: str) -> None:
        """Delete an item, only if it still is this document.

        Raises:
            StoreChangeBlocked: It is another document, or another change is running.
            StoreError: As for ``delete``.
        """
        if policy.keeps_credentials():
            destructive.deny()
        with _one_change_at_a_time():
            if not self.holds(kind, raw):
                raise _change_blocked(f"The {_LABELS[kind]} changed meanwhile.")
            self._remove(kind)

    def add_exact(self, kind: str, raw: str) -> None:
        """Save this document into an empty slot. An existing item is never replaced.

        Raises:
            StoreChangeBlocked: There is an item, or another change is running.
            StoreError: The save failed. What it left, if anything, is this document.
        """
        self.check_document(kind, raw)
        with _one_change_at_a_time():
            if not self.holds(kind, None):
                raise _change_blocked(f"There already is a {_LABELS[kind]}.")
            self._add(kind, raw)

    # -- steps --

    def _replace(self, kind: str, new: str) -> None:
        self._require_ready()
        # Read first: an old value that cannot be read could not be put back.
        old = self._find(kind)
        self._require_ready()
        still_there = False
        try:
            if old is not None:
                try:
                    self._remove(kind)
                except StoreError:
                    still_there = True
                    raise
            self._add(kind, new)
        except BaseException as failure:  # Ctrl-C here would lose the old value too
            if still_there:
                raise
            left = self._put_back(kind, old, new)
            if old is None and left is _Slot.RESTORED:
                raise  # nothing was stored before, and nothing is now
            raise self._replace_failed(kind, old, left, failure) from None

    def _require_ready(self) -> None:
        """Stop unless the default keychain is the login one and is unlocked."""
        unlocked = self._security.unlocked()
        if unlocked is None:
            raise _state_unknown("The state of the keychain cannot be read.")
        is_login = self._security.default_is_login()
        if is_login is None:
            raise _state_unknown("The default keychain cannot be identified.")
        if not is_login:
            raise _state_unknown(
                "The default keychain is not the login keychain. Make login the default again."
            )
        if not unlocked:
            raise _locked()

    def _refused(self, kind: str) -> StoreError:
        """Name a refusal. macOS gives one code for locked and denied, the state does not."""
        try:
            self._require_ready()
        except StoreError as error:
            return error
        return _denied(kind)

    def _find(self, kind: str) -> Optional[str]:
        """Return the raw document, or None if there is no item."""
        damaged = False
        try:
            return self._backend.get_password(SERVICE, kind)
        except UnicodeDecodeError:
            damaged = True  # this exception keeps the bytes, so it must not be chained
        except Exception as exc:
            if _os_status(exc) == _ERR_ITEM_NOT_FOUND:
                return None
        raise _invalid(kind) if damaged else self._refused(kind)

    def _remove(self, kind: str) -> bool:
        """Delete an item and look for it again. False if there was none."""
        refused = False
        try:
            self._backend.delete_password(SERVICE, kind)
        except Exception as exc:
            if _os_status(exc) == _ERR_ITEM_NOT_FOUND:
                return False
            refused = True
        if refused:
            # macOS refuses only for an item that exists: no second read is needed.
            error = self._refused(kind)
            raise _delete_refused(kind) if isinstance(error, StoreAccessDenied) else error
        try:
            gone = self._find(kind) is None
        except StoreError:
            gone = False
        if not gone:
            raise _delete_refused(kind)
        return True

    def _add(self, kind: str, raw: str) -> None:
        """Write into an empty slot and read back."""
        # keyring deletes before it adds. The slot is already empty here, so a failure
        # is a failure to add. A locked keychain has to be caught before the call.
        self._require_ready()
        refused = False
        try:
            self._backend.set_password(SERVICE, kind, raw)
        except Exception:
            refused = True
        if refused:
            raise self._refused(kind)
        if self._find(kind) != raw:
            raise _invalid(kind)

    def _put_back(self, kind: str, old: Optional[str], new: str) -> _Slot:
        """Return the slot to what it held before a save. Tried once.

        Removes only what the failed save can have left: its own document, or a damaged
        one. A valid document of someone else is newer than ``old`` and stays.
        """
        try:
            self._require_ready()
            current = self._find(kind)
            if current == old:
                return _Slot.RESTORED
            if current is not None:
                if current != new and _is_valid(kind, current):
                    return _Slot.NEWER
                self._remove(kind)
            if old is not None:
                self._add(kind, old)
            return _Slot.RESTORED
        except (StoreError, KeyboardInterrupt):  # a second Ctrl-C must still be reported
            return _Slot.LOST

    def _replace_failed(
        self, kind: str, old: Optional[str], left: _Slot, failure: BaseException
    ) -> StoreReplaceFailed:
        label = _LABELS[kind]
        if left is _Slot.NEWER:
            # Without the reason: the read-back would call the other value damaged.
            return StoreReplaceFailed(
                f"The new {label} was not saved. Another program saved one at the same time, "
                "and that one was kept.",
                restored=False,
            )
        if left is _Slot.RESTORED:
            outcome = f"The previous {label} is still stored."
        elif old is not None:
            outcome = f"The previous {label} is lost. {_HOW_TO_ADD[kind]}"
        else:
            outcome = f"An unverified item may be left. Delete {kind!r} in Keychain Access."
        reason = str(failure) if isinstance(failure, StoreError) else "The save was interrupted."
        return StoreReplaceFailed(
            f"The new {label} was not saved. {outcome} Reason: {reason}",
            restored=left is _Slot.RESTORED,
        )


def _utc(moment: float) -> str:
    return time.strftime(_TIME_FORMAT, time.gmtime(moment))


def _os_status(exc: BaseException) -> Optional[int]:
    """The OSStatus behind a keyring error. The message text is not a stable source."""
    args = exc.__cause__.args if exc.__cause__ is not None else ()
    return args[0] if args and isinstance(args[0], int) else None


_store: Optional[CredentialStore] = None


def get_store() -> CredentialStore:
    """Return the store of this process, making its checks on first use.

    A failed check is not remembered as success: the next call makes it again.

    Raises:
        StoreError: One of the checks at start failed.
    """
    global _store
    if _store is None:
        _store = CredentialStore()
    return _store
