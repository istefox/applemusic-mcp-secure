"""The only way out to the network for this package (ADR 0003, REQ-04).

The module has the shape of ``requests`` where the package uses it (``get``,
``exceptions``, ``Response``), so call sites read as they do upstream. What it
sends is much narrower:

* HTTPS on port 443, GET, to two services: public iTunes Search, which never sees
  a credential, and Apple's official Music API. ``/v1/me`` is refused while account
  data is off, and the Music User Token never leaves for any other address.
* Every request has its own clean session: no proxy, netrc or CA setting from the
  environment, no cookies, no adapter or header chosen by a caller.
* A redirect is an answer we refuse, never a second request.

The target is checked twice: as the caller wrote it, before anything is built,
and again as ``requests`` prepared it, right before the connection. A refusal
therefore happens before any name is resolved.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Generator, Mapping
from typing import Any, Final
from urllib.parse import parse_qsl, urlsplit

import requests as _requests
from requests import Response, exceptions
from requests.adapters import HTTPAdapter

from . import capabilities, destructive

__all__ = [
    "Response",
    "TransportRefused",
    "delete",
    "exceptions",
    "get",
    "install_guard",
    "patch",
    "post",
    "put",
]

OFFICIAL_HOST: Final = "api.music.apple.com"
PUBLIC_HOST: Final = "itunes.apple.com"

# Hosts and the paths allowed on each: a prefix when it ends with "/", else exact.
_ROUTES: Mapping[str, str] = {OFFICIAL_HOST: "/v1/", PUBLIC_HOST: "/search"}
_METHODS: tuple[str, ...] = ("GET",)

# What the public search may be asked. Nothing here describes the user.
_PUBLIC_FIELDS: Final = frozenset(
    {"term", "country", "media", "entity", "attribute", "limit", "lang", "explicit"}
)

_DEVELOPER: Final = "authorization"
_USER: Final = "music-user-token"
# Added by ``requests`` itself or harmless. Anything else in a prepared request
# came from somewhere we did not expect.
_PLAIN_HEADERS: Final = frozenset(
    {"accept", "accept-encoding", "connection", "content-type", "content-length", "user-agent"}
)

# "%2e", "%2f", "%5c", "%25", "%00": another way to write "..", "/", "\", "%" or an
# end of string. A server may decode them after our check, so they never pass.
_ENCODED_ESCAPE: Final = re.compile(r"%(2e|2f|5c|25|00)", re.IGNORECASE)
_UNSAFE_CHARACTER: Final = re.compile(r"[\x00-\x20\x7f\\]")

# Asks the catalog about the signed-in person, outside "/v1/me".
_PERSONAL_FILTER: Final = "filter[identity]"

_DEFAULT_TIMEOUT: Final = 30.0


class TransportRefused(capabilities.CapabilityDenied):
    """The request was refused by a transport rule. Safe to show: no URL, no token."""


def _refuse(why: str) -> TransportRefused:
    return TransportRefused(f"The network request was refused (network capability): {why}.")


def _check_target(method: str, url: str) -> str:
    """Return the host of an allowed target.

    Args:
        method: HTTP method.
        url: Absolute URL, before or after ``requests`` prepared it.

    Returns:
        The approved host name.

    Raises:
        CapabilityDenied: The network or account data is off, or a rule refuses the
            target.
    """
    capabilities.require("network", "Apple's online catalog and account data")
    if method.upper() not in _METHODS:
        raise _refuse("this server only reads")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise _refuse("the address is not valid") from None
    if _UNSAFE_CHARACTER.search(url) or "#" in url:
        raise _refuse("the address is not valid")
    if parts.scheme != "https":
        raise _refuse("only HTTPS is allowed")
    # Compared whole: a user name, another port, a trailing dot or an extra label
    # makes the authority a different string, so there is nothing to parse wrong.
    host = parts.netloc.lower().removesuffix(":443")
    allowed = _ROUTES.get(host)
    if allowed is None:
        raise _refuse("the destination is not an approved Apple service")
    path = parts.path
    if (
        _ENCODED_ESCAPE.search(path)
        or "//" in path
        or any(segment in (".", "..") for segment in path.split("/"))
        or not (path.startswith(allowed) if allowed.endswith("/") else path == allowed)
    ):
        raise _refuse("the path is outside the approved service")
    if host == PUBLIC_HOST:
        fields = {name for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
        if not fields <= _PUBLIC_FIELDS:
            raise _refuse("public search takes public fields only")
        return host
    if _is_personal(url):
        capabilities.require("account", "Apple Music account data")
    if any(name == _PERSONAL_FILTER for name, _ in parse_qsl(parts.query, keep_blank_values=True)):
        # Without the token the answer would be about nobody, so nothing is asked.
        raise _refuse("the personal station needs a token that is never sent to the catalog")
    return host


def _is_personal(url: str) -> bool:
    path = urlsplit(url).path
    return path == "/v1/me" or path.startswith("/v1/me/")


def _credentials(host: str, url: str, headers: Mapping[str, str] | None) -> dict[str, str]:
    """Return the headers this target may receive, out of those a caller prepared.

    Callers build one header set for every request. Choosing here means a new call
    site cannot send the user's token to the catalogue by oversight."""
    if host == PUBLIC_HOST:
        return {}
    given = {name.lower(): value for name, value in (headers or {}).items() if value}
    if _DEVELOPER not in given:
        raise FileNotFoundError("Developer token not available: this read needs one.")
    kept = {"Authorization": given[_DEVELOPER]}
    if _is_personal(url):
        if _USER not in given:
            raise FileNotFoundError(
                "Music User Token not available: reading account data needs a sign-in."
            )
        kept["Music-User-Token"] = given[_USER]
    return kept


def _check_prepared(request: _requests.PreparedRequest) -> None:
    """Apply the rules to what is really about to be sent."""
    url = request.url or ""
    host = _check_target(request.method or "", url)
    names = {name.lower() for name in request.headers}
    allowed = set(_PLAIN_HEADERS)
    if host != PUBLIC_HOST:
        allowed.add(_DEVELOPER)
        if _is_personal(url):
            allowed.add(_USER)
    if not names <= allowed:
        raise _refuse("it carried a header this destination may not receive")


class _GuardedAdapter(HTTPAdapter):
    """Last check, on the prepared request, before a connection is opened."""

    def send(self, request: _requests.PreparedRequest, *args: Any, **kwargs: Any) -> Response:
        """Send ``request`` once it passes the rules again."""
        _check_prepared(request)
        return super().send(request, *args, **kwargs)


class _Session(_requests.Session):
    """A session for one request, with nothing taken from the environment."""

    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False
        self.verify = True
        self.adapters.clear()
        self.mount("https://", _GuardedAdapter())

    def resolve_redirects(self, *args: Any, **kwargs: Any) -> Generator[Response, None, None]:
        """Follow nothing, and prepare nothing.

        ``requests`` reads the target of a redirect even when told not to follow
        it, and a bad target raises there. ``_send`` has to see the answer itself,
        so that it refuses every redirect the same way.
        """
        yield from ()


def _send(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Any = None,
    json: Any = None,
    timeout: float | None = None,
) -> Response:
    """Send one request and return its answer.

    Args:
        method: HTTP method.
        url: Absolute URL.
        headers: Credentials the caller holds. The transport picks what goes out.
        params: Query fields.
        json: Body, for the dormant write code. No write passes ``_check_target``.
        timeout: Seconds, 30 by default.

    Returns:
        The response, whatever its status, unless it is a redirect.

    Raises:
        CapabilityDenied: A rule refuses the request or its answer.
        FileNotFoundError: A credential the target needs is missing.
    """
    host = _check_target(method, url)
    with _Session() as session:
        response = session.request(
            method,
            url,
            headers=_credentials(host, url, headers),
            params=params,
            json=json,
            timeout=timeout or _DEFAULT_TIMEOUT,
            allow_redirects=False,
        )
    if 300 <= response.status_code < 400:
        raise _refuse("the service answered with a redirect")
    return response


def get(url: str, **options: Any) -> Response:
    """Send a GET request. See ``_send`` for the options and the errors."""
    return _send("GET", url, **options)


# The write code that upstream has and this server refuses. The names stay so that
# it still imports; each one ends in the method check.
def post(url: str, **options: Any) -> Response:
    """Refused by ``_check_target``: this server only reads."""
    return _send("POST", url, **options)


def put(url: str, **options: Any) -> Response:
    """Refused by ``_check_target``: this server only reads."""
    return _send("PUT", url, **options)


def patch(url: str, **options: Any) -> Response:
    """Refused by ``_check_target``: this server only reads."""
    return _send("PATCH", url, **options)


def delete(url: str, **options: Any) -> Response:
    """Refused before anything is looked at, and by ``_check_target`` after that."""
    destructive.deny()
    return _send("DELETE", url, **options)


def install_guard() -> None:
    """Refuse every ``requests`` session that is not ours, in the whole process.

    ``Session.send`` is covered too, since a prepared request skips ``request``.
    Installing twice changes nothing.
    """
    for name in ("request", "send"):
        original = getattr(_requests.Session, name)
        if getattr(original, "_applemusic_guard", False):
            continue
        setattr(_requests.Session, name, _only_ours(original))


def _only_ours(original: Any) -> Any:
    @functools.wraps(original)
    def guarded(self: _requests.Session, *args: Any, **kwargs: Any) -> Response:
        if not isinstance(self, _Session):
            capabilities.require("network", "Direct network access")
            raise _refuse("it did not go through this server's transport")
        return original(self, *args, **kwargs)

    guarded._applemusic_guard = True  # type: ignore[attr-defined]
    return guarded
