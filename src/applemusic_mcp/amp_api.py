"""amp-api operations — the cross-platform ``api`` engine.

These are the library/playlist operations that the music.apple.com web player
performs, against ``amp-api.music.apple.com`` (more permissive than the public
``api.music.apple.com`` — e.g. it accepts playlist DELETE where the public host
401s). Every call here was captured/verified against the live web player.

Web player auth: none in this version. The host accepts only the token of Apple's web player,
and ADR 0001 (section 3.2) sends credentials only to ``api.music.apple.com``. Every
web player operation therefore ends in an explicit error before any request.
Catalog content ratings use the official API below.

This module is engine-agnostic — it has no AppleScript and works on any platform
once the user has signed in. The server routes here in ``api`` mode (and in
``auto`` when native isn't the better fit).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import apple_api, auth, capabilities, destructive, redaction
from . import transport as requests
from .credential_store import StoreError

AMP = "https://amp-api.music.apple.com/v1"
ORIGIN = "https://music.apple.com"
TIMEOUT = 30
_OK = (200, 201, 202, 204)

logger = redaction.get_logger(__name__)


# --- rate-limit state ------------------------------------------------------
#
# Apple throttles on a ROLLING 60-MINUTE window and returns no ``Retry-After``
# or ``X-Rate-Limit`` header on the web-player path, so remaining quota is
# unobservable — you only learn you're over by getting a 429 (#42). Two
# consequences this state exists to handle:
#
#   1. The reads below swallow non-200 and return empty, so a throttle looks
#      exactly like "no such song". Callers that would otherwise report a
#      false "not found" ask ``throttled_recently()`` instead. (Two
#      exceptions: ``get_tracks`` returns None on a failed read, and the song
#      searches raise SearchError on any failure but a 429.)
#   2. Probing to find out (``session_status()``) costs a REQUEST, and every
#      request inside a rolling window pushes the recovery further out. So a
#      known-recent 429 short-circuits the probe rather than spending one.

_THROTTLE_STICKY_SECONDS = 120.0

# Tracked PER RAIL, because the two hosts don't share a quota: the public
# ``api.music.apple.com`` path uses the user's own developer token, amp-api would
# use the web player's. Those are separate budgets, so a 200 on one rail must NOT
# clear a live 429 on the other — that would resurrect the false "not found" this
# exists to kill.
WEB = "web"  # amp-api.music.apple.com
API = "api"  # api.music.apple.com, developer token
_last_429_at: dict[str, float] = {WEB: 0.0, API: 0.0}


def note_status(code: int, rail: str = WEB) -> None:
    """Record an HTTP status seen on ``rail``, so an empty result can later be
    attributed to a throttle rather than to "not found".

    The marker means "the last thing Apple told us on this rail was 429" — a
    success on the SAME rail clears it, so a genuine no-such-song is never
    mislabelled just because a throttle happened a minute ago."""
    if 200 <= code < 300:
        _last_429_at[rail] = 0.0
    elif code == 429:
        _last_429_at[rail] = time.monotonic()
        logger.warning(
            "Apple Music returned HTTP 429 (rate limited) on the %s rail. Apple's window "
            "is rolling and ~60 min long, and no Retry-After header is sent. Results may "
            "come back EMPTY rather than as errors until it clears. For bulk catalog work "
            "resolve by ISRC to spend 25x fewer requests.",
            rail,
        )


def throttled_recently(
    within: float = _THROTTLE_STICKY_SECONDS, rail: Optional[str] = None
) -> bool:
    """True if a 429 was seen in the last ``within`` seconds — on ``rail`` if
    given, otherwise on either rail (the caller doesn't always know which rail
    produced the empty result it's trying to explain)."""
    now = time.monotonic()
    rails = [rail] if rail else list(_last_429_at)
    return any(_last_429_at[r] > 0 and (now - _last_429_at[r]) < within for r in rails)


def reset_throttle_state() -> None:
    """Clear the sticky 429 markers (tests, and after a confirmed-good call)."""
    for r in _last_429_at:
        _last_429_at[r] = 0.0


# Apple's wording for conditions the callers tell apart. When a response contains one
# of these, the phrase written here is reported, never the text it was found in.
_KNOWN_REASONS = ("Unable to set parent", "Unable to update tracks")
_ERROR_CODE_RE = re.compile(r"\d{3,8}")
_ERROR_ID_RE = re.compile(r"[A-Za-z0-9-]{8,64}")
_ERROR_TITLE_RE = re.compile(r"[A-Za-z0-9 ,.'()/-]{1,100}")


def _allowed(value: object, shape: re.Pattern[str]) -> str:
    """``value`` when it has the expected shape and nothing to redact, else ""."""
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if shape.fullmatch(text) and redaction.safe_text(text) == text else ""


def _apple_error(body: str) -> str:
    """Describe an Apple error response by its code, title and identifier.

    Args:
        body: The raw response body. Only the first error is described.

    Returns:
        For example ``Apple code 50001, Upstream Service Error, id ABC123XYZ``, or
        "" when the body isn't an Apple error document or no field is acceptable.
    """
    try:
        first = json.loads(body)["errors"][0]
        fields = {k: first.get(k) for k in ("code", "title", "detail", "id")}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        return ""
    parts = []
    if code := _allowed(fields["code"], _ERROR_CODE_RE):
        parts.append(f"Apple code {code}")
    if title := _allowed(fields["title"], _ERROR_TITLE_RE):
        parts.append(title)
    # ``detail`` is free text that can quote the request, so it is only searched.
    searched = f"{fields['title']} {fields['detail']}"
    parts += [known for known in _KNOWN_REASONS if known in searched and known not in parts]
    if error_id := _allowed(fields["id"], _ERROR_ID_RE):
        parts.append(f"id {error_id}")
    return ", ".join(parts)


def _err(r: requests.Response, action: str) -> str:
    """Describe a failed amp-api response, for the user and for the diagnostic log.

    Both get the HTTP status and what ``_apple_error`` allows: enough to tell a
    transient 500 from a bad request without repeating the response body.

    Args:
        r: The failed response.
        action: The operation that failed, a fixed name chosen by the caller.

    Returns:
        A reason that starts with ``status <code>``; callers match on that prefix.
    """
    body = (r.text or "").strip()
    apple = _apple_error(body)
    elapsed = getattr(r, "elapsed", None)
    took = f"{elapsed / timedelta(milliseconds=1):.0f} ms" if elapsed else "unknown duration"
    logger.warning(
        "amp-api %s: HTTP %s at %s after %s, %s",
        action,
        r.status_code,
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        took,
        apple or ("(no usable error details)" if body else "(empty body)"),
    )
    note_status(r.status_code)
    reason = f"status {r.status_code}"
    if r.status_code in (401, 403):
        reason += " — not authorized, re-run `applemusic-mcp-secure login`"
    if r.status_code == 429:
        reason += " — rate limited; wait (Apple's window is rolling, up to ~60 min)"
    return f"{reason}: {apple}" if apple else reason


class WebRouteUnavailable(Exception):
    """This operation exists only on the web player's route, which is not used.

    Reads raise it instead of returning empty, or a caller would report "not found".
    """


def _headers() -> dict[str, str]:
    # Every operation asks for its headers first, so nothing is sent.
    capabilities.require("web", "The web player's service")
    raise WebRouteUnavailable(
        "This operation needs Apple's web player route, which this version does not use. "
        "Nothing was sent. Do it in Music.app or on music.apple.com."
    )


def _loose_eq(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


def session_status() -> str:
    """Cheap one-request probe of the live session: ``ok`` | ``expired`` |
    ``throttled`` | ``error``. The reads below swallow errors and return empty,
    so a resolver can't tell "genuinely not found" from "your token expired".
    Call this on the failure path to turn a misleading "not found" into the
    real cause (an expired session or a 429), at the cost of one extra GET.

    A 429 seen in the last couple of minutes answers without spending that GET:
    during a rolling-window throttle the probe would both fail and add to the
    very count that's keeping us throttled."""
    if throttled_recently():
        return "throttled"
    if not capabilities.current().web:
        # The probe asks the web player's service, which is off. The official API
        # keeps its own record of a throttle; anything else stays unexplained.
        return "throttled" if throttled_recently(rail=API) else "error"
    try:
        r = requests.get(
            f"{AMP}/me/library/playlists", headers=_headers(), params={"limit": 1}, timeout=TIMEOUT
        )
        note_status(r.status_code)
        if r.status_code == 200:
            return "ok"
        if r.status_code in (401, 403):
            return "expired"
        if r.status_code == 429:
            return "throttled"
        return "error"
    except Exception:
        return "error"


# --- reads -----------------------------------------------------------------


def list_playlists() -> list[dict]:
    """All library playlists: [{id, name, canEdit}]. Paginates. (canEdit is
    amp-api's API-created flag; callers decide whether to filter on it.)"""
    out: list[dict] = []
    url: Optional[str] = f"{AMP}/me/library/playlists?limit=100"
    try:
        h = _headers()
        while url:
            r = requests.get(url, headers=h, timeout=TIMEOUT)
            note_status(r.status_code)
            if r.status_code != 200:
                break
            data = r.json()
            for pl in data.get("data", []):
                attrs = pl.get("attributes", {})
                out.append(
                    {
                        "id": pl.get("id"),
                        "name": attrs.get("name", ""),
                        "canEdit": attrs.get("canEdit", True),
                        # globalId tells a USER playlist (pl.u-…) from an
                        # Apple-curated one (catalog hash) — see playlist_kind.
                        "globalId": (attrs.get("playParams") or {}).get("globalId") or "",
                    }
                )
            nxt = data.get("next")
            url = (
                (ORIGIN.replace("music.apple.com", "amp-api.music.apple.com") + nxt)
                if nxt
                else None
            )
    except WebRouteUnavailable:
        raise
    except Exception:
        pass
    return out


def playlist_kind(pl: dict) -> str:
    """Classify a library playlist by ORIGIN — what determines who can write it:

      ``api``    — canEdit=True: created via the API; the generated developer token
                   can write it (and the web/native rails can too).
      ``user``   — canEdit=False with no catalog globalId, or a ``pl.u-…`` one: the
                   user's OWN Music.app playlist. Writable via AppleScript on macOS;
                   the amp-api REST add 500s on these (verified 2026-06-28), so the
                   dev-token rail can't, and cross-platform support needs the
                   in-page web player.
      ``apple``  — canEdit=False with a CATALOG globalId (``pl.<hash>``): an
                   Apple-curated playlist added to the library. Read-only — NO rail
                   can add tracks to it.

    (Smart playlists also surface as ``user`` here; callers on macOS detect those
    via AppleScript's ``smart`` flag and reject the add separately.)"""
    if pl.get("canEdit", True):
        return "api"
    gid = pl.get("globalId") or ""
    if gid and not gid.startswith("pl.u-"):
        return "apple"
    return "user"


def is_api_created(pl: dict) -> bool:
    """True only for API-created playlists (the dev-token rail can write these).
    Thin wrapper over ``playlist_kind`` for the common two-way check."""
    return playlist_kind(pl) == "api"


def resolve_playlist(name: str, api_created_only: bool = True) -> Optional[dict]:
    """Resolve a library playlist by name to its full ``{id, name, canEdit}`` dict
    — exact match first, then loose substring. Returns the dict (so callers can
    see ``canEdit`` / origin), or None.

    ``api_created_only`` (default) considers only API-created playlists, because
    the generated-dev-token rail can only write those. Pass ``False`` to also
    match Music.app-made playlists — the web session can write those, and any rail
    can read/play them."""
    loose = None
    wanted_id = name.strip()
    rows = [pl for pl in list_playlists() if not api_created_only or is_api_created(pl)]
    # A library playlist id (p.xxx) names it exactly (ids are case-sensitive), and
    # wins over a playlist that happens to be named like an id.
    for pl in rows:
        if pl.get("id") == wanted_id:
            return pl
    for pl in rows:
        if _loose_eq(pl["name"], name):
            return pl
        if name.strip().lower() in pl["name"].strip().lower():
            loose = loose or pl
    return loose


def resolve_playlist_id(name: str, api_created_only: bool = True) -> Optional[str]:
    """Library playlist id (p.xxxx) by name. Thin wrapper over resolve_playlist."""
    pl = resolve_playlist(name, api_created_only=api_created_only)
    return pl["id"] if pl else None


def get_tracks(playlist_id: str) -> Optional[list[dict]]:
    """Tracks in a playlist: [{relationship_id, name, artist, catalog_id}]. Paginates.

    All or nothing: None when any page fails (a 429, a timeout), never the pages
    read so far, which would look like the whole playlist. [] is an empty
    playlist: Apple answers one with 404."""
    out: list[dict] = []
    url: Optional[str] = f"{AMP}/me/library/playlists/{playlist_id}/tracks?limit=100"
    try:
        h = _headers()
        while url:
            r = requests.get(url, headers=h, timeout=TIMEOUT)
            note_status(r.status_code)
            if r.status_code == 404 and not out:
                return []
            if r.status_code != 200:
                return None
            data = r.json()
            for t in data.get("data", []):
                a = t.get("attributes", {})
                pp = a.get("playParams", {})
                out.append(
                    {
                        "relationship_id": t.get("id"),  # i.xxx — needed for remove
                        "name": a.get("name", ""),
                        "artist": a.get("artistName", ""),
                        "catalog_id": pp.get("catalogId") or pp.get("id"),
                        # For playlist(action='sort').
                        "album": a.get("albumName", ""),
                        "disc": a.get("discNumber") or 0,
                        "track": a.get("trackNumber") or 0,
                        "year": (a.get("releaseDate") or "")[:4],
                    }
                )
            nxt = data.get("next")
            url = ("https://amp-api.music.apple.com" + nxt) if nxt else None
    except WebRouteUnavailable:
        raise
    except Exception:
        return None
    return out


class SearchError(Exception):
    """A search failed, so whether the song exists is unknown; ``str()`` is the
    user-facing reason."""


def _search_error(where: str, e: Exception) -> SearchError:
    reason = redaction.safe_text(e)
    if isinstance(e, requests.exceptions.RequestException):
        reason = f"no usable reply from Apple Music ({e.__class__.__name__})"
    return SearchError(f"{where} search failed: {reason}")


def search_library_songs(term: str, limit: int = 25) -> list[dict]:
    """Search the user's library: [{id, name, artist, catalog_id}]. The ``id`` is
    the library-song id (i.xxx) needed to remove it from the library."""
    try:
        r = requests.get(
            f"{AMP}/me/library/search",
            headers=_headers(),
            params={"term": term, "types": "library-songs", "limit": min(limit, 25)},
            timeout=TIMEOUT,
        )
        note_status(r.status_code)
        if r.status_code == 429:
            return []
        if r.status_code != 200:
            raise SearchError(f"library search failed: {_err(r, 'search_library_songs')}")
        songs = r.json().get("results", {}).get("library-songs", {}).get("data", [])
        out = []
        for s in songs:
            a = s.get("attributes", {})
            pp = a.get("playParams", {})
            out.append(
                {
                    "id": s.get("id"),  # library-song id (i.xxx) — needed for removal
                    "name": a.get("name", ""),
                    "artist": a.get("artistName", ""),
                    "catalog_id": pp.get("catalogId") or "",  # playParams.id is the library id
                }
            )
        return out
    except (SearchError, WebRouteUnavailable):
        raise
    except Exception as e:
        raise _search_error("library", e) from e


def search_catalog_songs(term: str, limit: int = 5) -> list[dict]:
    """Catalog song search: [{id, name, artist}]."""
    try:
        store = auth.get_user_preferences().get("storefront", "us")
        r = requests.get(
            f"{AMP}/catalog/{store}/search",
            headers=_headers(),
            params={"term": term, "types": "songs", "limit": min(limit, 25)},
            timeout=TIMEOUT,
        )
        # An empty return on a 429 is indistinguishable from "no such song",
        # which is how a throttle turns into a bulk run full of false negatives
        # (#42). Record the status so the caller can name the real cause.
        note_status(r.status_code)
        if r.status_code == 429:
            return []
        if r.status_code != 200:
            raise SearchError(f"catalog search failed: {_err(r, 'search_catalog_songs')}")
        songs = r.json().get("results", {}).get("songs", {}).get("data", [])
        return [
            {
                "id": s["id"],
                "name": s["attributes"].get("name", ""),
                "artist": s["attributes"].get("artistName", ""),
            }
            for s in songs
        ]
    except (SearchError, WebRouteUnavailable):
        raise
    except Exception as e:
        raise _search_error("catalog", e) from e


# --- mutations -------------------------------------------------------------


def create_playlist(name: str, description: str = "") -> tuple[bool, str]:
    """Create a library playlist. Returns (ok, playlist_id or error)."""
    attrs: dict = {"name": name}
    if description:
        attrs["description"] = description
    try:
        r = requests.post(
            f"{AMP}/me/library/playlists",
            headers=_headers(),
            json={"attributes": attrs},
            timeout=TIMEOUT,
        )
        if r.status_code in _OK:
            return True, r.json()["data"][0]["id"]
        return False, _err(r, "create_playlist")
    except Exception as e:
        return False, redaction.safe_text(e)


def rename_playlist(playlist_id: str, name: str) -> tuple[bool, str]:
    """Rename a library playlist (PATCH attributes.name)."""
    destructive.deny()
    try:
        r = requests.patch(
            f"{AMP}/me/library/playlists/{playlist_id}",
            headers=_headers(),
            json={"attributes": {"name": name}},
            timeout=TIMEOUT,
        )
        return (r.status_code in _OK), (
            f"Renamed to {name}" if r.status_code in _OK else _err(r, "rename_playlist")
        )
    except Exception as e:
        return False, redaction.safe_text(e)


def add_tracks(playlist_id: str, items: list) -> tuple[bool, str]:
    """Add songs to a playlist. ``items`` is a list of either catalog ids (str →
    ``type: songs``) or ``(id, type)`` tuples — e.g. ``(lib_id, "library-songs")``
    to add a song already in the library."""
    if not items:
        return False, "no track ids"
    data = [
        {"id": it[0], "type": it[1]} if isinstance(it, tuple) else {"id": it, "type": "songs"}
        for it in items
    ]
    try:
        r = requests.post(
            f"{AMP}/me/library/playlists/{playlist_id}/tracks",
            headers=_headers(),
            json={"data": data},
            timeout=TIMEOUT,
        )
        return (r.status_code in _OK), (
            f"Added {len(items)} track(s)" if r.status_code in _OK else _err(r, "add_tracks")
        )
    except Exception as e:
        return False, redaction.safe_text(e)


def remove_track(playlist_id: str, relationship_id: str) -> tuple[bool, str]:
    """Remove ONE track from a playlist — the web player's real per-track call:
    DELETE .../tracks?ids[library-songs]={relationshipId}&mode=all (the id is the
    playlist-track relationship id, i.xxx, from get_tracks)."""
    destructive.deny()
    try:
        r = requests.delete(
            f"{AMP}/me/library/playlists/{playlist_id}/tracks",
            headers=_headers(),
            params={"ids[library-songs]": relationship_id, "mode": "all"},
            timeout=TIMEOUT,
        )
        return (r.status_code in _OK), (
            "Removed" if r.status_code in _OK else _err(r, "remove_track")
        )
    except Exception as e:
        return False, redaction.safe_text(e)


def remove_from_library(library_song_id: str) -> tuple[bool, str]:
    """Remove ONE song from the user's library — the web player's real call,
    verified live: DELETE /me/library/songs/{libraryId} (the id is the
    library-song id, i.xxx, from search_library_songs/get_tracks). Returns 204."""
    destructive.deny()
    try:
        r = requests.delete(
            f"{AMP}/me/library/songs/{library_song_id}", headers=_headers(), timeout=TIMEOUT
        )
        if r.status_code in _OK:
            return True, "Removed from library"
        return False, _err(r, "remove_from_library")
    except Exception as e:
        return False, redaction.safe_text(e)


def delete_playlist(playlist_id: str) -> tuple[bool, str]:
    """Delete a library playlist (amp-api accepts it; the public host 401s)."""
    destructive.deny()
    try:
        r = requests.delete(
            f"{AMP}/me/library/playlists/{playlist_id}", headers=_headers(), timeout=TIMEOUT
        )
        if r.status_code in _OK:
            return True, "Deleted"
        return False, _err(r, "delete_playlist")
    except Exception as e:
        return False, redaction.safe_text(e)


# --- folders (incl. moves the web UI doesn't even expose) ------------------

ROOT_FOLDER = "p.playlistsroot"
_FOLDER_TYPE = "library-playlist-folders"


def create_folder(name: str, parent_id: str = ROOT_FOLDER) -> tuple[bool, str]:
    """Create a playlist folder under ``parent_id`` (default the library root).
    Pass another folder's id to nest. Returns (ok, folder_id or error)."""
    try:
        r = requests.post(
            f"{AMP}/me/library/playlist-folders",
            headers=_headers(),
            json={
                "attributes": {"name": name},
                "relationships": {"parent": {"data": [{"id": parent_id, "type": _FOLDER_TYPE}]}},
            },
            timeout=TIMEOUT,
        )
        if r.status_code in _OK:
            return True, r.json()["data"][0]["id"]
        return False, _err(r, "create_folder")
    except Exception as e:
        return False, redaction.safe_text(e)


def delete_folder(folder_id: str) -> tuple[bool, str]:
    destructive.deny()
    try:
        r = requests.delete(
            f"{AMP}/me/library/playlist-folders/{folder_id}", headers=_headers(), timeout=TIMEOUT
        )
        return (r.status_code in _OK), (
            "Deleted" if r.status_code in _OK else _err(r, "delete_folder")
        )
    except Exception as e:
        return False, redaction.safe_text(e)


def list_folders() -> list[dict]:
    """Top-level folders: [{id, name}]."""
    try:
        r = requests.get(
            f"{AMP}/me/library/playlist-folders/{ROOT_FOLDER}/children",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            return []
        return [
            {"id": c["id"], "name": c["attributes"].get("name", "")}
            for c in r.json().get("data", [])
            if c.get("type") == _FOLDER_TYPE
        ]
    except WebRouteUnavailable:
        raise
    except Exception:
        return []


def resolve_folder_id(name: str) -> Optional[str]:
    for f in list_folders():
        if _loose_eq(f["name"], name):
            return f["id"]
    return None


def move_playlist_to_folder(playlist_id: str, folder_id: str = ROOT_FOLDER) -> tuple[bool, str]:
    """Move a playlist into a folder (or the root) — PUT the parent relationship.
    Note: the web player UI has no 'move to folder', so this goes beyond it."""
    destructive.deny()
    try:
        r = requests.put(
            f"{AMP}/me/library/playlists/{playlist_id}/parent",
            headers=_headers(),
            json={"data": [{"id": folder_id, "type": _FOLDER_TYPE}]},
            timeout=TIMEOUT,
        )
        return (r.status_code in _OK), (
            "Moved" if r.status_code in _OK else _err(r, "move_playlist_to_folder")
        )
    except Exception as e:
        return False, redaction.safe_text(e)


# --- ratings (love / dislike) ----------------------------------------------


def get_rating(catalog_id: str, content_type: str = "songs") -> Optional[int]:
    """Current rating for a catalog item: 1 (loved), -1 (disliked), or None if
    unrated. Lets a caller snapshot a rating before changing it and restore it
    afterward (the live test gate uses this to leave no residue). Returns None
    on any error rather than raising."""
    try:
        r = requests.get(
            f"{AMP}/me/ratings/{content_type}/{catalog_id}", headers=_headers(), timeout=TIMEOUT
        )
        if r.status_code != 200:
            return None  # 404 = unrated
        data = r.json().get("data", [])
        if not data:
            return None
        return data[0].get("attributes", {}).get("value")
    except WebRouteUnavailable:
        raise
    except Exception:
        return None


def rate(catalog_id: str, value: int, content_type: str = "songs") -> tuple[bool, str]:
    """Love (value=1) or dislike (value=-1) a catalog item. value=0 clears."""
    destructive.deny()
    try:
        if value == 0:
            r = requests.delete(
                f"{AMP}/me/ratings/{content_type}/{catalog_id}", headers=_headers(), timeout=TIMEOUT
            )
        else:
            r = requests.put(
                f"{AMP}/me/ratings/{content_type}/{catalog_id}",
                headers=_headers(),
                json={"attributes": {"value": 1 if value > 0 else -1}},
                timeout=TIMEOUT,
            )
        rv = 1 if value > 0 else (-1 if value < 0 else 0)
        label = {1: "Loved", -1: "Disliked", 0: "Cleared rating"}[rv]
        return (r.status_code in _OK), (label if r.status_code in _OK else _err(r, "rate"))
    except Exception as e:
        return False, redaction.safe_text(e)


def artist_in_favorites(artist_id: str, storefront: str = "us") -> Optional[bool]:
    """Whether the catalog artist is one of the user's Favorites, or None if unknown."""
    try:
        r = requests.get(
            f"{AMP}/catalog/{storefront}/artists/{artist_id}",
            headers=_headers(),
            params={"extend": "inFavorites"},
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            _err(r, "artist_in_favorites")  # logs the status and notes a 429
            return None
        data = r.json().get("data", [])
        return data[0].get("attributes", {}).get("inFavorites") if data else None
    except WebRouteUnavailable:
        raise
    except Exception:
        return None


def favorite_artist(artist_id: str, on: bool = True) -> tuple[bool, str]:
    """Favorite (on=True) or un-favorite a catalog artist: the red star in Music."""
    destructive.deny()
    try:
        send = requests.post if on else requests.delete
        r = send(
            f"{AMP}/me/favorites",
            headers=_headers(),
            params={"ids[artists]": artist_id},
            timeout=TIMEOUT,
        )
        label = "Favorited" if on else "Removed from favorites"
        return (r.status_code in _OK), (
            label if r.status_code in _OK else _err(r, "favorite_artist")
        )
    except Exception as e:
        return False, redaction.safe_text(e)


_CATALOG_RATING_BATCH_SIZE = 300


def catalog_storefront(value: object) -> Optional[str]:
    """Validate a storefront before using it as a catalog path segment."""
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z]{2}", value):
        return value.lower()
    return None


def is_decimal_catalog_id(value: object) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdecimal()


def content_rating(attributes: object) -> str:
    """Return a three-state rating from Apple's song attributes."""
    value = attributes.get("contentRating") if isinstance(attributes, dict) else None
    if value == "explicit":
        return "Yes"
    if value == "clean":
        return "No"
    return "Unknown"


def catalog_content_ratings(catalog_ids: list[str], storefront: str = "us") -> dict[str, str]:
    """Read verified ratings by ID from the official catalog.

    Omitted IDs, unclassified songs and failed batches contribute no rating.
    """
    region = catalog_storefront(storefront)
    ids = list(dict.fromkeys(cid for cid in catalog_ids if is_decimal_catalog_id(cid)))
    if not ids or not region or not capabilities.current().network:
        return {}
    url = f"{apple_api.ORIGIN}v1/catalog/{region}/songs"
    out: dict[str, str] = {}
    for start in range(0, len(ids), _CATALOG_RATING_BATCH_SIZE):
        chunk = ids[start : start + _CATALOG_RATING_BATCH_SIZE]
        try:
            r = apple_api.get(
                url,
                headers={"Authorization": f"Bearer {auth.get_developer_token()}"},
                params={"ids": ",".join(chunk)},
                timeout=TIMEOUT,
            )
            note_status(r.status_code, API)
            if r.status_code != 200:
                continue
            body = r.json()
        except (
            StoreError,
            FileNotFoundError,
            ValueError,
            RecursionError,
            capabilities.CapabilityDenied,
            requests.exceptions.RequestException,
        ):
            continue
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            continue
        requested = set(chunk)
        ratings: dict[str, str] = {}
        for song in data:
            cid = song.get("id") if isinstance(song, dict) else None
            if not isinstance(cid, str) or cid not in requested:
                continue
            rating = (
                content_rating(song.get("attributes")) if song.get("type") == "songs" else "Unknown"
            )
            ratings[cid] = rating if ratings.get(cid, rating) == rating else "Unknown"
        out.update((cid, rating) for cid, rating in ratings.items() if rating != "Unknown")
    return out


# --- Replay ----------------------------------------------------------------
#
# Apple Music Replay (the yearly listening recap). The public API documents only
# ``/me/music-summaries?filter[year]=latest``; the web player's Replay page uses
# the fuller amp-api surface below, which lists every year the user has plus
# all-time, and returns each period's top songs, albums and artists with the
# items inline. Shapes verified live on 2026-12-06.

REPLAY_VIEWS = {"songs": "top-songs", "albums": "top-albums", "artists": "top-artists"}
_REPLAY_INCLUDES = {
    "include[song-period-summaries]": "song",
    "include[album-period-summaries]": "album",
    "include[artist-period-summaries]": "artist",
    "include[music-summaries]": "playlist",
}


_UNEXPECTED = "Apple Music returned an unexpected Replay response"
_REPLAY_MAX_PAGES = 50  # Replay lists are at most a few hundred entries


def _dicts(value) -> list[dict]:
    """The dict items of a JSON list; anything else is malformed."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ReplayError(_UNEXPECTED)
    return [v for v in value if isinstance(v, dict)]


def _obj(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReplayError(_UNEXPECTED)
    return value


class ReplayError(Exception):
    """A Replay read failed; ``str()`` is the user-facing reason."""

    def __init__(self, reason: str, status: Optional[int] = None):
        super().__init__(reason)
        self.status = status


def _replay_get(url: str, params: Optional[dict], action: str) -> Optional[dict]:
    """GET a Replay URL. None on 404 (no such period); ReplayError otherwise."""
    try:
        headers = _headers()
        r = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
    except WebRouteUnavailable as e:
        raise ReplayError(redaction.safe_text(e)) from e
    except requests.exceptions.RequestException as e:
        raise ReplayError(f"could not reach Apple Music ({e.__class__.__name__})") from e
    if r.status_code not in (200, 404):
        raise ReplayError(_err(r, action), r.status_code)  # _err records the status
    note_status(r.status_code)
    if r.status_code == 404:
        return None
    try:
        data = r.json()
    except ValueError as e:
        raise ReplayError("Apple Music returned an unreadable Replay response") from e
    if not isinstance(data, dict):
        raise ReplayError(_UNEXPECTED)
    return data


def replay_periods() -> list[dict]:
    """Every Replay period the user has, newest year first, all-time first of all.

    Each is ``{"id": "year-2018" | "all-time", "period": "year" | "all-time",
    "year": int | None, "name": str, "playlist_id": str | None,
    "playlist_name": str | None}``; the playlist is that period's "Replay 2018".
    [] means Replay has nothing for this account (Replay off, or too new to
    have a summary)."""
    data = _replay_get(
        f"{AMP}/me/music-summaries/search",
        {
            "period": "year,all-time",
            "fields[music-summaries]": "period,year,month,name",
            "include[music-summaries]": "playlist",
        },
        "Replay periods",
    )
    out = []
    for d in _dicts((data or {}).get("data")):
        a = _obj(d.get("attributes"))
        pid = d.get("id")
        period = a.get("period")
        if not pid or period not in ("year", "all-time"):
            continue
        year = a.get("year") if period == "year" else None
        if period == "year" and not isinstance(year, int):
            continue
        pls = _dicts(_obj(_obj(d.get("relationships")).get("playlist")).get("data"))
        pl = pls[0] if pls else {}
        out.append(
            {
                "id": pid,
                "period": period,
                "year": year,
                "name": a.get("name") or pid,
                "playlist_id": pl.get("id"),
                "playlist_name": _obj(pl.get("attributes")).get("name"),
            }
        )
    out.sort(key=lambda p: (p["period"] != "all-time", -(p["year"] or 0)))
    return out


def replay_summary(period_id: str, kinds: list[str]) -> Optional[dict]:
    """One Replay period with the requested top lists, every page followed.

    Returns ``{"attributes": {...}, "playlist": {...} | None, "views": {kind: [entry]}}``
    where each entry is the raw ``*-period-summaries`` resource (rank = list
    order). None when the period doesn't exist."""
    params = {"views": ",".join(REPLAY_VIEWS[k] for k in kinds), **_REPLAY_INCLUDES}
    data = _replay_get(f"{AMP}/me/music-summaries/{period_id}", params, "Replay summary")
    if data is None:
        return None
    items = _dicts(data.get("data"))
    if not items:
        raise ReplayError("Apple Music returned an empty Replay summary")
    summary = items[0]
    playlist_data = _dicts(_obj(_obj(summary.get("relationships")).get("playlist")).get("data"))
    views: dict[str, list] = {}
    for kind in kinds:
        view = _obj(_obj(summary.get("views")).get(REPLAY_VIEWS[kind]))
        entries = _dicts(view.get("data"))
        cursor, seen = view.get("next"), set()
        while cursor:
            # Follow only Apple's own relative Replay cursors, once each.
            if (
                not isinstance(cursor, str)
                or not cursor.startswith("/v1/me/music-summaries")
                or cursor in seen
            ):
                raise ReplayError("Apple Music returned an invalid Replay page cursor")
            if len(seen) >= _REPLAY_MAX_PAGES:
                raise ReplayError("Apple Music sent too many Replay pages")
            seen.add(cursor)
            page = _replay_get("https://amp-api.music.apple.com" + cursor, None, "Replay page")
            if page is None:
                # The first page pointed here, so a 404 means a short list.
                raise ReplayError("Apple Music lost a Replay page partway through")
            entries.extend(_dicts(page.get("data")))
            cursor = page.get("next")
        views[kind] = entries
    return {
        "attributes": _obj(summary.get("attributes")),
        "playlist": playlist_data[0] if playlist_data else None,
        "views": views,
    }
