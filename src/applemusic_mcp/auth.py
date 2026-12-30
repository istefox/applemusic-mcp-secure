"""Authentication and token management for Apple Music API."""

import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from . import capabilities, paths, redaction
from .credential_store import (
    PRIVATE_KEY,
    USER_TOKEN,
    Credential,
    CredentialMissing,
    StoreError,
    get_store,
)

logger = redaction.get_logger(__name__)

DEFAULT_CONFIG_DIR = paths.config_dir()


def _folder() -> paths.Folder:
    """The config folder, ready for use. Files in it are opened without links."""
    return paths.Folder(get_config_dir())


API_TOKEN_SECONDS = 60 * 60
SIGN_IN_TOKEN_SECONDS = 20 * 60
# Made again this long before expiry, so that no request leaves with a dying token.
_RENEW_BEFORE_SECONDS = 5 * 60


# --- Credentials ---------------------------------------------------------------
# Secrets are kept by credential_store, in the login keychain only. Nothing here
# writes one to a file or takes one from the environment or from a web page.


def _sign_developer_token(key: Credential, seconds: int, origin: Optional[str] = None) -> str:
    """Make a developer token (JWT) from the private key.

    Args:
        key: The private key.
        seconds: Life of the token.
        origin: The only web origin that may use the token, if it is for a page.

    Raises:
        ValueError: The key does not work. The message holds no part of it.
    """
    now = int(time.time())
    claims: dict[str, object] = {"iss": key.team_id, "iat": now, "exp": now + seconds}
    if origin:
        claims["origin"] = [origin]
    try:
        return jwt.encode(
            claims,
            key.value,
            algorithm="ES256",
            headers={"kid": key.key_id},
        )
    except Exception:
        pass  # raised below: a parser error may quote its input
    raise ValueError("The stored MusicKit private key does not work. Import it again.")


class _DeveloperToken:
    """The developer token of one running server or one command, for at most one hour."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._expires = 0.0

    def get(self) -> str:
        """Return a valid token, making one when needed."""
        with self._lock:
            if self._token is None or time.time() >= self._expires - _RENEW_BEFORE_SECONDS:
                self._make()
            assert self._token is not None
            return self._token

    def replace(self, refused: str) -> Optional[str]:
        """Return a token to use instead of a refused one, or None if it was not ours."""
        with self._lock:
            if self._token is None or not refused:
                return None
            if self._token == refused:
                self._make()
            # Otherwise another thread has already replaced it.
            return self._token

    def forget(self) -> None:
        """Drop the token."""
        with self._lock:
            self._token = None

    def _make(self) -> None:
        self._token = None  # a failure must not leave the old one in use
        expires = time.time() + API_TOKEN_SECONDS
        # The key is a temporary: it is read, used and dropped here.
        self._token = _sign_developer_token(get_store().read(PRIVATE_KEY), API_TOKEN_SECONDS)
        self._expires = expires


# ADR 0001, section 6.2: the token may stay between requests, but not in a global
# variable. This one only leads the code of a running server or command to the holder
# that ``developer_token_lifetime`` made for it. Anywhere else it is empty.
_developer_token: ContextVar[Optional[_DeveloperToken]] = ContextVar(
    "applemusic_developer_token", default=None
)


@contextmanager
def developer_token_lifetime() -> Iterator[None]:
    """Let the code inside use one developer token again and again, then drop it.

    One running server or one command is a lifetime. Without one, each call makes a
    token and keeps nothing.
    """
    holder = _DeveloperToken()
    previous = _developer_token.set(holder)
    try:
        yield
    finally:
        _developer_token.reset(previous)
        # A task or a thread started inside may still hold a copy of the context.
        holder.forget()


def _holder() -> _DeveloperToken:
    return _developer_token.get() or _DeveloperToken()  # the second one is not kept


def get_developer_token() -> str:
    """Return the developer token for api.music.apple.com.

    Raises:
        CredentialMissing: No private key was imported.
        StoreError: The keychain cannot be used.
        ValueError: The stored key does not work.
    """
    return _holder().get()


def replace_refused_developer_token(refused: str) -> Optional[str]:
    """Return a new developer token after Apple refused one.

    Args:
        refused: The token that was sent.

    Returns:
        The token to use instead, or None if this server or command did not make the
        refused one.
    """
    return _holder().replace(refused)


def forget_developer_token() -> None:
    """Drop the developer token from memory, after the private key has changed."""
    _holder().forget()


def make_sign_in_token(origin: str) -> str:
    """Return a separate, short-lived developer token for the sign-in page.

    Args:
        origin: Web origin of the page. Apple accepts the token from there only.

    Raises:
        CredentialMissing: No private key was imported.
        StoreError: The keychain cannot be used.
        ValueError: The stored key does not work.
    """
    return _sign_developer_token(get_store().read(PRIVATE_KEY), SIGN_IN_TOKEN_SECONDS, origin)


def import_private_key(pem: str, team_id: str, key_id: str) -> None:
    """Check a MusicKit private key and save it in the keychain.

    Args:
        pem: Content of the ``.p8`` file.
        team_id: Apple team ID.
        key_id: MusicKit key ID.

    Raises:
        ValueError: Not a usable key, or an ID is missing. Nothing changed.
        StoreError: The key was not saved.
    """
    team_id, key_id = team_id.strip(), key_id.strip()
    if not (team_id and key_id):
        raise ValueError("The team ID and the key ID are both required.")
    try:
        key = load_pem_private_key(pem.encode(), password=None)
        # ES256 needs this curve; another one would fail only at the first request.
        valid = isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1"
    except Exception:
        valid = False
    if not valid:  # raised outside the handler: a parser error may quote its input
        raise ValueError("This is not a MusicKit private key (an unencrypted .p8 file).")
    get_store().save(PRIVATE_KEY, pem, team_id=team_id, key_id=key_id)
    forget_developer_token()


def get_user_token() -> str:
    """Return the Music User Token.

    Raises:
        CapabilityDenied: Account data is off.
        CredentialMissing: Nobody has signed in.
        StoreError: The keychain cannot be used.
    """
    # Before the store: the item is not looked up while account data is off.
    capabilities.require("account", "The Music User Token")
    # A line break makes requests raise an error that quotes the token.
    return "".join(get_store().read(USER_TOKEN).value.split())


def save_user_token(token: str) -> None:
    """Save the Music User Token in the keychain.

    Raises:
        StoreError: The token was not saved.
    """
    # Apple documents no expiry, so none is recorded.
    get_store().save(USER_TOKEN, token)


def credential_problem(kind: str) -> Optional[StoreError]:
    """Return why a credential cannot be used, or None if it can.

    Args:
        kind: ``PRIVATE_KEY`` or ``USER_TOKEN``.
    """
    try:
        return get_store().status(kind).error
    except StoreError as error:  # a check at start failed
        return error


def _usable(kind: str) -> bool:
    problem = credential_problem(kind)
    if problem is not None and not isinstance(problem, CredentialMissing):
        # Music.app keeps working without credentials, so this is not an error here,
        # but it must not look like "never set up".
        logger.warning("%s", problem)
    return problem is None


def has_user_token() -> bool:
    """Whether there is a Music User Token this server may use.

    False without looking when account data is off: ADR 0001 (D3) admits only a token
    from the approved sign-in, and that is still closed."""
    return capabilities.current().account and _usable(USER_TOKEN)


def has_developer_token() -> bool:
    """Whether a developer token can be made. Nothing is made to answer this."""
    return _usable(PRIVATE_KEY)


def official_tier() -> int:
    """Return the credential tier of ADR 0001 that the stored credentials allow.

    Nothing is made, saved or sent. It runs before a call is accepted, so it must not
    have effects of its own. Without network no credential is of use, so the keychain
    is left alone. One that cannot be read counts as empty: what needs no credential
    keeps working, and ``credential_problem`` says why.

    Returns:
        2 with a private key and a Music User Token that may be used, 1 with a private
        key only, 0 without one.
    """
    if not capabilities.current().network or credential_problem(PRIVATE_KEY) is not None:
        return 0
    return 2 if has_user_token() else 1


def get_config_dir() -> Path:
    """Get or create the config directory (0700)."""
    config_dir = DEFAULT_CONFIG_DIR
    try:
        return paths.ensure_root(config_dir, "config")
    except OSError as exc:
        # A clear, actionable message beats a raw traceback (e.g. an unwritable
        # APPLEMUSIC_MCP_HOME, or a root-owned mount under a non-root user).
        reason = (
            str(exc)
            if isinstance(exc, paths.PathRefused)
            else f"{exc.strerror or type(exc).__name__}."
        )
        raise RuntimeError(
            f"Can't create the config directory at {redaction.display_path(config_dir)}: "
            f"{reason} "
            "Check that the path is writable (or set APPLEMUSIC_MCP_HOME to one that is)."
        ) from exc


_config_cache: "Optional[tuple[float, dict]]" = None


def load_config() -> dict:
    """Load config.json (empty dict if absent). Cached by file mtime — `_engine()`
    reads prefs many times per tool call, so this avoids re-parsing on every read;
    a `set-pref` write changes the mtime and invalidates the cache automatically."""
    global _config_cache
    folder = _folder()
    info = folder.stat("config.json")
    if info is None:
        _config_cache = None
        return {}
    cached = _config_cache  # read once: another thread may empty it meanwhile
    if cached is not None and cached[0] == info.st_mtime:
        return cached[1]
    data = json.loads(folder.read_text("config.json"))
    _config_cache = (info.st_mtime, data)
    return data


PREFERENCES_WAIT = 5.0  # seconds that a change waits for another one; a write takes far less
_PREFERENCES_POLL = 0.02


@contextmanager
def _config_locked(folder: paths.Folder) -> Iterator[None]:
    """Let one change of ``config.json`` at a time read the file and replace it.

    The lock is on the folder: ``config.json`` is replaced by every write, so a lock on it
    would end up on the old file, and a lock file would first have to be created. Each call
    opens the folder again, so it keeps threads apart as well as processes. The system
    drops it when the descriptor closes, also when the process is killed.

    Args:
        folder: The config folder. It must exist.

    Yields:
        Nothing.

    Raises:
        RuntimeError: The lock was not free within ``PREFERENCES_WAIT``, or this system or
            disk has none. Nothing was changed.
    """
    unusable = "This change cannot be kept apart from others. The preferences were not changed."
    if fcntl is None:
        raise RuntimeError(unusable)
    deadline = time.monotonic() + PREFERENCES_WAIT
    fd = folder.open_folder()
    try:
        while True:
            # Asked again and again: waiting inside the call has no time limit.
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Another change of the preferences is in progress. "
                        "The preferences were not changed. Try again in a moment."
                    ) from None
            except OSError:
                raise RuntimeError(unusable) from None
            time.sleep(_PREFERENCES_POLL)
        yield
    finally:
        os.close(fd)  # also releases the lock


def set_preference(name: str, value: object) -> object:
    """Save one preference and leave everything else in ``config.json`` as it is.

    Args:
        name: The preference. The caller has checked name and value.
        value: Its new value.

    Returns:
        The value it had before, or None.

    Raises:
        RuntimeError: The lock was not available. Nothing was changed.
        ValueError: ``config.json`` is not valid JSON. It stays as it is.
        OSError: The file can't be read or replaced. It stays as it is.
    """
    folder = _folder()
    with _config_locked(folder):
        # From the disk and not through ``load_config``: its copy can be older than what
        # another change has just written.
        try:
            config = json.loads(folder.read_text("config.json"))
        except FileNotFoundError:
            config = {}
        preferences = config.setdefault("preferences", {})
        old_value = preferences.get(name)
        preferences[name] = value
        # Replaced in one step, so a concurrent reader never sees half a file.
        folder.write("config.json", json.dumps(config, indent=2))
    return old_value


def get_user_preferences() -> dict:
    """Get user preferences with defaults.

    Returns:
        dict with keys:
        - fetch_explicit: bool (default False)
        - clean_only: bool (default False)
        - auto_add: bool (default False)
        - storefront: str (default "us")
    """
    try:
        config = load_config()
        prefs = config.get("preferences", {})
    except (FileNotFoundError, json.JSONDecodeError):
        prefs = {}

    # Return with defaults
    return {
        "fetch_explicit": prefs.get("fetch_explicit", False),
        "clean_only": prefs.get("clean_only", False),
        # Default FALSE (don't modify the library without permission). `auto_search`
        # is the old name for this key and is still honored from existing configs.
        "auto_add": prefs.get("auto_add", prefs.get("auto_search", False)),
        "storefront": prefs.get("storefront", "us"),  # Apple Music region (default: US)
        # Single engine mode, governs BOTH data ops and playback: "auto"
        # (native Music.app on macOS, web API + Chrome web player elsewhere),
        # "native" (all-in on the local Music.app, macOS, no token), or "web"
        # (all-in on the cross-platform Apple Music web API + web player, so a Mac
        # not signed into Music.app, or on a different account, stays fully web).
        # "api" is accepted as a back-compat alias for "web". Playback always
        # follows the engine, so there is no separate playback preference.
        "mode": prefs.get("mode", "auto"),
    }
