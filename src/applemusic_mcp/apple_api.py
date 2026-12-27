"""Requests to Apple's official Music API, with the credentials they need.

Everything goes out through ``transport``, which alone decides what may leave (ADR
0003). This module adds what ADR 0001 asks of a request with a credential: the user
token is read only for a personal request, and a developer token that Apple refuses is
made again once.

The functions take the same arguments as those of ``transport``.
"""

from __future__ import annotations

from typing import Any, Optional
from urllib.parse import urlsplit

from . import auth, capabilities, destructive, redaction
from . import transport as requests  # the only network route of this package
from .credential_store import StoreError

ORIGIN = "https://api.music.apple.com/"
_USER_TOKEN_HEADER = "Music-User-Token"
_PERSONAL_PATH = "/v1/me"


def request(
    method: str, url: str, *, new_user_token: Optional[str] = None, **kwargs: Any
) -> requests.Response:
    """Make one request to Apple.

    When Apple refuses the developer token (401), a new one is made and the request
    is repeated, once. A rate limit (429) is returned as it is.

    Args:
        method: HTTP method.
        url: Address under ``https://api.music.apple.com/``.
        new_user_token: For the sign-in only: the token to check before it is saved,
            used instead of the saved one and under the same rules.
        **kwargs: As for ``transport.get``.

    Returns:
        Apple's answer.

    Raises:
        CapabilityDenied: The network or account data is off, or ``transport`` refuses.
        StoreError: A personal request, and the user token cannot be read.
        requests.exceptions.RequestException: The request failed.
    """
    given = kwargs.pop("headers", None) or {}
    # A caller cannot attach the user token itself: it is added here, when needed.
    headers = {k: v for k, v in given.items() if k.lower() != _USER_TOKEN_HEADER.lower()}
    if _is_personal(url):
        # Before the store: with account data off the item is not even looked up.
        capabilities.require("account", "Apple Music account data")
        headers[_USER_TOKEN_HEADER] = new_user_token or auth.get_user_token()

    response = _send_once(method, url, headers, kwargs)
    if response.status_code == 401:
        sent = str(headers.get("Authorization", "")).removeprefix("Bearer ")
        fresh = auth.replace_refused_developer_token(sent)
        if fresh:
            headers["Authorization"] = f"Bearer {fresh}"
            response = _send_once(method, url, headers, kwargs)
    return response


def _is_personal(url: str) -> bool:
    """Whether the user token is needed. ``transport`` decides again whether it goes out;
    this only avoids reading it for an address that will be refused."""
    path = urlsplit(url).path
    return (
        url.startswith(ORIGIN)
        and (path == _PERSONAL_PATH or path.startswith(_PERSONAL_PATH + "/"))
        and not {".", ".."} & set(path.split("/"))
    )


def _send_once(
    method: str, url: str, headers: dict[str, str], kwargs: dict[str, Any]
) -> requests.Response:
    try:
        return getattr(requests, method.lower())(url, headers=headers, **kwargs)
    except (requests.exceptions.InvalidHeader, UnicodeError):
        pass  # both quote the header, so neither may be chained
    raise requests.exceptions.InvalidHeader("A saved credential is malformed.")


def get(url: str, **kwargs: Any) -> requests.Response:
    """GET, see :func:`request`."""
    return request("GET", url, **kwargs)


# The write code that upstream has and this server refuses, see ``transport``.
def post(url: str, **kwargs: Any) -> requests.Response:
    """POST, see :func:`request`. ``transport`` refuses it."""
    return request("POST", url, **kwargs)


def put(url: str, **kwargs: Any) -> requests.Response:
    """PUT, see :func:`request`. ``transport`` refuses it."""
    return request("PUT", url, **kwargs)


def delete(url: str, **kwargs: Any) -> requests.Response:
    """DELETE, see :func:`request`. Excluded from this release, like its callers."""
    destructive.deny()
    return request("DELETE", url, **kwargs)


_STATUS_TEXT = {
    200: "OK",
    401: "UNAUTHORIZED (401). Apple refused the developer token, or nobody with an Apple Music "
    "subscription is signed in. Check that the MusicKit key is not revoked, then re-run "
    "`applemusic-mcp-secure login`.",
    403: "UNAUTHORIZED (403). Apple refused the Music User Token, or its privacy terms are not "
    "accepted. Re-run `applemusic-mcp-secure login`.",
    429: "RATE-LIMITED (429). Wait up to an hour: retrying makes it longer.",
}


def connection_status(new_user_token: Optional[str] = None) -> tuple[Optional[int], str]:
    """Make one small personal request and say how it went.

    Args:
        new_user_token: For the sign-in only, see :func:`request`.

    Returns:
        Apple's HTTP status, None if there was no answer, and a text for the user.
    """
    try:
        # First, so that a level without network does not touch the keychain either.
        capabilities.require("network", "Checking the connection")
        response = get(
            f"{ORIGIN}v1/me/library/playlists",
            headers={"Authorization": f"Bearer {auth.get_developer_token()}"},
            params={"limit": 1},
            timeout=30,
            new_user_token=new_user_token,
        )
    except (
        StoreError,
        ValueError,
        capabilities.CapabilityDenied,
        requests.exceptions.RequestException,
    ) as error:
        return None, f"ERROR. {redaction.safe_text(error)}"
    code = response.status_code
    return code, _STATUS_TEXT.get(code, f"FAILED ({code})")
