"""Audit log for Apple Music MCP operations.

Records every destructive or modifying operation as one JSON object per line:
timestamp (UTC), action, outcome, details, and optional undo_info.

Operations logged:
- add_to_library: Adding tracks to library
- remove_from_library: Removing tracks from library
- add_to_playlist: Adding tracks to a playlist
- remove_from_playlist: Removing tracks from a playlist
- create_playlist: Creating a new playlist
- create_folder: Creating a new folder
- delete_playlist: Deleting a playlist
- delete_folder: Deleting a folder
- rename_playlist: Renaming a playlist
- rename_folder: Renaming a folder
- move_to_folder: Moving a playlist into a folder
- copy_playlist: Copying a playlist
- rating: Rating changes (love/dislike/stars)
- set_preference: Configuration preference changes

What a row may hold, for how long and who can read it is set in
docs/logging-policy.md. In short: counts, opaque IDs and fixed words by default;
track, artist and playlist names only with ``APPLEMUSIC_AUDIT_NAMES=1``;
credentials never.
"""

import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from . import destructive, paths, redaction

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = redaction.get_logger(__name__)

MAX_LOG_SIZE = 10 * 1024 * 1024  # 10 MiB, for the current file and for its one copy
RETENTION = timedelta(days=30)
# How far ahead of the clock a row may be: enough for a clock that was set back a little.
CLOCK_TOLERANCE = timedelta(hours=24)
NAMES_ENV = "APPLEMUSIC_AUDIT_NAMES"
HIDDEN = "[hidden]"
_log_lock = threading.Lock()

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_ACTION_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SECRET_KEY_RE = re.compile(r"token|secret|password|authorization|cookie|credential", re.I)

# An ID is recognised by the key it is stored under, never by its shape alone: a
# playlist, track or artist can be called "2468135790". The shapes still exclude
# free text, in case a caller passes a name under an ID key.
_ID_RE = re.compile(r"[a-z]{1,2}\.[A-Za-z0-9-]{1,64}|\d{1,20}|[0-9A-F]{16}")
# Under any other key, only an ID that the calling code labelled as one.
_LABELLED_ID_RE = re.compile(r"catalog_id:\d{1,20}")
_ID_KEY_RE = re.compile(r"(?:.*_)?ids?")

# Keys whose value is a word from the code, and every word they can take. Anything
# else under them is free text and is hidden.
_WORD_KEYS = frozenset(
    "via method mode type control sort_by repeat shuffle preference old_value new_value "
    "removed failed".split()
)
_WORDS = frozenset(
    # rails and engines
    "api api_fallback applescript browser safari chrome web native auto library "
    # modes and sources
    "unified catalog_ids ui_catalog ui_search deep_link "
    # ratings
    "love dislike clear get set set_stars "
    # playback
    "play pause playpause stop next previous seek on off true false all one none songs "
    # sort keys and preferences
    "artist album title year fetch_explicit clean_only auto_add storefront mode "
    # credential slots (their names, never their content)
    "developer_token music_user_token harvested_token config.json".split()
)
# "source" holds an engine for playback but a playlist's name for a copy, so only the
# engine labels are kept there; "library" or "api" could be a name.
_SOURCE_WORDS = frozenset(("deep_link", "ui_catalog", "ui_search"))
# Whether the app that hosts the server had the permission for interface control when an
# operation was approved. It has words of its own, so that they mean nothing under another
# key and nothing else is accepted here. Only the file shows it: a client gets no row with
# this field, because it would tell the assistant that the permission matters.
HOST_STATE_KEY = "host_state"
_HOST_STATES = ("absent", "present")
# How an approved operation ended, and why (``confirmation.State`` and its reasons). Each key
# has its own words, for the same reason as the one above.
_RESULT_WORDS = {
    "approval_state": frozenset(
        "executed partial failed rejected expired cancelled refused".split()
    ),
    "approval_reason": frozenset(
        "host session channel storage changed too_long too_fast window_error".split()
    ),
    "approval_outcomes": frozenset(
        "added created already_present not_found failed unknown not_attempted".split()
    ),
}
_STOREFRONT_RE = re.compile(r"[a-z]{2}")

_OUTCOMES = ("ok", "partial", "error")


def _now() -> datetime:
    """Current UTC time. The one clock of this module, so that tests can replace it."""
    return datetime.now(timezone.utc)


def _in_period(when: datetime, now: datetime) -> bool:
    """Whether a row is within the retention period, both ends included.

    The file is maintained and read with the same rule.

    Args:
        when: Time of the row, in UTC.
        now: Current time, read once for the whole operation.

    Returns:
        True when the row may be kept and shown.
    """
    return now - RETENTION <= when <= now + CLOCK_TOLERANCE


def names_enabled() -> bool:
    """True when the user opted in to track, artist and playlist names."""
    return os.environ.get(NAMES_ENV, "").strip().lower() in ("1", "true", "yes", "on")


# --- content policy ---------------------------------------------------------


def _clean_value(key: str, value: Any, names: bool) -> Any:
    """Apply the content policy to one value.

    Args:
        key: The key the value is stored under; it decides which shapes are allowed.
        value: Any JSON-like value.
        names: Whether names and free text may be kept.

    Returns:
        The value, or a marker in its place. Lists keep their length, so counts
        stay readable when their items are hidden.
    """
    if key == HOST_STATE_KEY:  # first: here a number or a list is no valid value either
        return next((word for word in _HOST_STATES if value == word), HIDDEN)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return _clean_details(value, names)
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean_value(key, item, names) for item in value]
    text = value if isinstance(value, str) else str(value)
    if key in _RESULT_WORDS:
        return text if text in _RESULT_WORDS[key] else HIDDEN
    if text in (_SOURCE_WORDS if key == "source" else _WORDS if key in _WORD_KEYS else ()):
        return text
    if _SECRET_KEY_RE.search(key):
        return redaction.REDACTED
    if names:
        return redaction.redact_text(text)
    if key in ("old_value", "new_value") and _STOREFRONT_RE.fullmatch(text):
        return text
    if redaction.redact_text(text) == text:
        shape = _ID_RE if _ID_KEY_RE.fullmatch(key) else _LABELLED_ID_RE
        if shape.fullmatch(text):
            return text
    return HIDDEN


def _clean_details(details: Any, names: bool) -> dict[str, Any]:
    if not isinstance(details, dict):
        return {}
    return {
        key: _clean_value(key, value, names)
        for key, value in details.items()
        # A key that isn't an identifier could itself carry content.
        if isinstance(key, str) and _KEY_RE.fullmatch(key) and redaction.redact_text(key) == key
    }


def _without_host_state(value: Any) -> Any:
    """Copy a cleaned value without the field that only the file shows, at every depth."""
    if isinstance(value, dict):
        return {
            key: _without_host_state(item) for key, item in value.items() if key != HOST_STATE_KEY
        }
    if isinstance(value, list):
        return [_without_host_state(item) for item in value]
    return value


def _outcome(details: Any) -> str:
    """Outcome of an operation, read from what its caller recorded."""
    if not isinstance(details, dict):
        return "ok"
    if details.get("error"):
        return "error"
    return "partial" if details.get("failed") else "ok"


def _parse_time(value: Any) -> Optional[datetime]:
    """Parse a row's timestamp as UTC, or None when it isn't one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _clean_entry(row: dict[str, Any], when: datetime, names: bool) -> dict[str, Any]:
    """Apply the content policy to a whole row, new or read back from disk.

    Args:
        row: The row; fields the policy doesn't know are left out.
        when: The row's parsed timestamp.
        names: Whether names and free text may be kept.

    Returns:
        A new row that is safe to store or show.

    Raises:
        Exception: If any part can't be checked. The caller leaves the row out.
    """
    action = row.get("action")
    if not (isinstance(action, str) and _ACTION_RE.fullmatch(action)):
        action = "unknown"
    elif redaction.redact_text(action) != action:
        action = "unknown"
    outcome = row.get("outcome")
    entry: dict[str, Any] = {
        "timestamp": when.isoformat(),
        "action": action,
        "outcome": outcome if outcome in _OUTCOMES else _outcome(row.get("details")),
        "details": _clean_details(row.get("details"), names),
    }
    if row.get("undo_info"):
        entry["undo_info"] = _clean_details(row["undo_info"], names)
    return entry


# --- files ------------------------------------------------------------------


def _copy_path(log_path: Path) -> Path:
    return log_path.with_suffix(".jsonl.1")


def _temp_path(log_path: Path) -> Path:
    return log_path.with_suffix(".jsonl.tmp")


def _folder(log_path: Path) -> paths.Folder:
    """The register's folder. It opens no link, and keeps folder and files private."""
    return paths.Folder(log_path.parent)


@contextmanager
def _locked(log_path: Path) -> Iterator[None]:
    """Hold the register for this thread and this process.

    The CLI and several MCP servers can share one register, and a retention pass
    replaces the file: without the lock it could drop a row another process has
    just appended.

    Args:
        log_path: The current file. Its directory must exist.

    Yields:
        Nothing.
    """
    with _log_lock:
        if fcntl is None:  # pragma: no cover - Windows
            yield
            return
        fd = _folder(log_path).open_lock(log_path.with_suffix(".lock").name)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # also releases the lock


def _apply_retention(path: Path, now: datetime) -> None:
    """Drop rows outside the period or without a date, and trim a file to the size limit.

    Args:
        path: The current file or its copy. A missing file is fine.
        now: Current time, the same for both files.

    Raises:
        OSError: If the file can't be read or replaced.
    """
    folder = _folder(path)
    try:
        data = folder.read_bytes(path.name)
    except FileNotFoundError:
        return
    kept: list[bytes] = []
    for line in data.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        # A row without a readable date can't be shown to be within the period.
        when = _parse_time(row.get("timestamp")) if isinstance(row, dict) else None
        if when is not None and _in_period(when, now):
            kept.append(line + b"\n")
    size = sum(map(len, kept))
    drop = 0
    while size > MAX_LOG_SIZE:
        size -= len(kept[drop])
        drop += 1
    result = b"".join(kept[drop:])
    if result == data:
        return
    if not result:
        folder.unlink(path.name)
        return
    # Written beside the original and moved over it, so a crash leaves one of the
    # two complete. The fixed name lets ``_maintain`` find what a crash left behind.
    temp = _temp_path(path if path.suffix == ".jsonl" else path.with_suffix(""))
    folder.unlink(temp.name)
    folder.write(path.name, result, temp=temp.name)


def _maintain(log_path: Path, now: datetime) -> None:
    """Apply permissions, retention and size to the current file and its copy.

    Args:
        log_path: The current file.
        now: Current time.
    """
    try:
        # Left behind only by a crash; it would otherwise escape retention.
        _folder(log_path).unlink(_temp_path(log_path).name)
    except OSError as e:
        logger.warning("Failed to apply audit log retention: %s", e)
    for path in (log_path, _copy_path(log_path)):
        try:
            _apply_retention(path, now)
        except OSError as e:
            logger.warning("Failed to apply audit log retention: %s", e)


def _rotate_if_needed(log_path: Path, incoming: int = 0) -> bool:
    """Make room for ``incoming`` bytes, replacing the copy when the file is full.

    Args:
        log_path: The current file.
        incoming: Size of the row about to be written.

    Returns:
        True when the row fits, False when the file couldn't be rotated.
    """
    try:
        folder = _folder(log_path)
        info = folder.stat(log_path.name)
        if info is not None and info.st_size + incoming > MAX_LOG_SIZE:
            folder.rename(log_path.name, _copy_path(log_path).name)
            logger.info("Rotated audit log (%d byte limit)", MAX_LOG_SIZE)
        return True
    except OSError as e:
        logger.warning("Failed to rotate audit log: %s", e)
        return False


def get_audit_log_path() -> Path:
    """Get the audit log file path (env-overridable; see paths.cache_dir)."""
    return paths.cache().ensure() / "audit_log.jsonl"


def _encode(entry: dict[str, Any]) -> bytes:
    return json.dumps(entry).encode("utf-8") + b"\n"


class AuditUnavailable(RuntimeError):
    """A row that has to be written was not. The text is constant."""


def _append(row: dict[str, Any]) -> bool:
    """Clean a row and write it. Returns False when it does not fit the size limit."""
    entry = _clean_entry(row, _now(), names_enabled())
    line = _encode(entry)
    if len(line) > MAX_LOG_SIZE:
        entry["details"] = {"truncated": True}
        entry.pop("undo_info", None)
        line = _encode(entry)
    log_path = get_audit_log_path()
    with _locked(log_path):
        # Not the time of the row: the wait for the lock could have been long.
        _maintain(log_path, _now())
        if len(line) > MAX_LOG_SIZE or not _rotate_if_needed(log_path, len(line)):
            return False
        _folder(log_path).append(log_path.name, line)
    return True


def require_writable() -> None:
    """Check that a row could be written now, without writing one.

    Raises:
        AuditUnavailable: The log can't be opened, locked or extended.
    """
    try:
        log_path = get_audit_log_path()
        with _locked(log_path):
            _folder(log_path).append(log_path.name, b"")
    except Exception as e:  # noqa: BLE001 - whatever it is, a row would be lost
        raise AuditUnavailable("the audit log can't be written") from e


def record(action: str, details: dict[str, Any]) -> None:
    """Write a row that the caller depends on. Unlike ``log_action``, it raises.

    Args:
        action: The action type.
        details: Action-specific details.

    Raises:
        AuditUnavailable: The row is not in the log.
    """
    try:
        written = _append({"action": action, "details": details})
    except Exception as e:  # noqa: BLE001 - whatever it is, the row is not there
        raise AuditUnavailable("the audit log can't be written") from e
    if not written:
        raise AuditUnavailable("the audit log is full")


def log_action(
    action: str,
    details: dict[str, Any],
    undo_info: Optional[dict[str, Any]] = None,
) -> None:
    """Log an action to the audit log.

    Never raises: a row that can't be checked or written is left out, and the
    failure is reported in the diagnostic log.

    Args:
        action: The action type (e.g., "add_to_library", "remove_from_playlist")
        details: Action-specific details (tracks involved, playlist names, etc.)
        undo_info: Optional information about the state before this action
    """
    try:
        if not _append({"action": action, "details": details, "undo_info": undo_info}):
            logger.warning("Audit log entry not written: it doesn't fit the size limit")
    except Exception as e:  # noqa: BLE001 - auditing must not break the operation
        logger.warning("Failed to write audit log: %s", e)


def get_recent_entries(limit: int = 50) -> list[dict]:
    """Get the most recent audit log entries, as the current policy allows them.

    Rows written under an earlier policy are filtered here, so turning names off
    also hides the names already on disk. The state of the hosting app is left out: these
    entries are what ``config`` returns to a client.

    Args:
        limit: Maximum number of entries to return

    Returns:
        List of audit log entries (most recent first)
    """
    log_path = get_audit_log_path()
    names = names_enabled()
    entries: list[dict] = []
    try:
        folder = _folder(log_path)
        if not any(folder.stat(p.name) for p in (log_path, _copy_path(log_path))):
            return []
        with _locked(log_path):
            now = _now()
            _maintain(log_path, now)
            try:
                data = folder.read_bytes(log_path.name)
            except FileNotFoundError:
                data = b""
        # Newest first, so only the rows that are shown need to be cleaned.
        for line in reversed(data.splitlines()):
            if len(entries) >= limit:
                break
            try:
                row = json.loads(line)
                when = _parse_time(row["timestamp"])
                # Checked again here: the file may have been impossible to rewrite.
                if when is not None and _in_period(when, now):
                    entries.append(_without_host_state(_clean_entry(row, when, names)))
            except Exception:  # noqa: BLE001 - skip what can't be read or checked
                continue
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to read audit log: %s", e)
        return []
    return entries


def _track_lines(details: dict[str, Any], sign: str) -> tuple[int, list[str]]:
    """Count of a row's tracks, and the display lines for those that can be shown.

    Args:
        details: The row's details; ``tracks`` is a list, or just a count.
        sign: The mark in front of each track.

    Returns:
        The number of tracks, and at most five lines plus a remainder line.
    """
    tracks = details.get("tracks", [])
    if not isinstance(tracks, list):
        return (tracks if isinstance(tracks, int) else 0), []
    shown = [t for t in tracks if t != HIDDEN]
    lines = [f"    {sign} {t}" for t in shown[:5]]
    if len(shown) > 5:
        lines.append(f"    ... and {len(shown) - 5} more")
    return len(tracks), lines


def format_entries_for_display(entries: list[dict], limit: int = 20) -> str:
    """Format audit log entries for human-readable display.

    Args:
        entries: List of audit log entries
        limit: Maximum entries to show

    Returns:
        Formatted string representation
    """
    if not entries:
        return "No audit log entries found."

    lines = [f"Audit Log ({len(entries)} recent entries):"]
    lines.append("-" * 60)

    for entry in entries[:limit]:
        ts = entry.get("timestamp", "unknown")
        # Parse and format timestamp more nicely
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            ts_display = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
        except Exception:
            ts_display = ts

        action = entry.get("action", "unknown")
        details = entry.get("details", {})

        # Format based on action type
        if action == "add_to_library":
            count, track_lines = _track_lines(details, "+")
            lines.append(f"[{ts_display}] ADD TO LIBRARY: {count} track(s)")
            lines.extend(track_lines)

        elif action == "remove_from_library":
            count, track_lines = _track_lines(details, "-")
            lines.append(f"[{ts_display}] REMOVE FROM LIBRARY: {count} track(s)")
            lines.extend(track_lines)

        elif action == "add_to_playlist":
            playlist = details.get("playlist", "unknown")
            count, track_lines = _track_lines(details, "+")
            lines.append(f"[{ts_display}] ADD TO PLAYLIST '{playlist}': {count} track(s)")
            lines.extend(track_lines)

        elif action == "remove_from_playlist":
            playlist = details.get("playlist", "unknown")
            count, track_lines = _track_lines(details, "-")
            lines.append(f"[{ts_display}] REMOVE FROM PLAYLIST '{playlist}': {count} track(s)")
            lines.extend(track_lines)

        elif action == "create_playlist":
            name = details.get("name", "unknown")
            playlist_id = details.get("playlist_id", "")
            lines.append(f"[{ts_display}] CREATE PLAYLIST: '{name}' (ID: {playlist_id})")

        elif action == "delete_playlist":
            name = details.get("name", "unknown")
            track_count = details.get("track_count", 0)
            lines.append(f"[{ts_display}] DELETE PLAYLIST: '{name}' ({track_count} tracks)")

        elif action == "copy_playlist":
            source = details.get("source", "unknown")
            dest = details.get("destination", "unknown")
            track_count = details.get("track_count", 0)
            lines.append(
                f"[{ts_display}] COPY PLAYLIST: '{source}' -> '{dest}' ({track_count} tracks)"
            )

        elif action == "rating":
            track = details.get("track", "unknown")
            rating_type = details.get("type", "unknown")
            value = details.get("value", "")
            lines.append(f"[{ts_display}] RATING: {rating_type} '{track}' {value}")

        elif action == "create_folder":
            name = details.get("name", "unknown")
            lines.append(f"[{ts_display}] CREATE FOLDER: '{name}'")

        elif action == "delete_folder":
            name = details.get("name", "unknown")
            lines.append(f"[{ts_display}] DELETE FOLDER: '{name}'")

        elif action == "rename_folder":
            old = details.get("old_name", "unknown")
            new = details.get("new_name", "unknown")
            lines.append(f"[{ts_display}] RENAME FOLDER: '{old}' -> '{new}'")

        elif action == "move_to_root":
            playlist = details.get("playlist", "unknown")
            lines.append(f"[{ts_display}] MOVE TO ROOT: '{playlist}'")

        elif action == "move_to_folder":
            playlist = details.get("playlist", "unknown")
            folder = details.get("folder", "unknown")
            lines.append(f"[{ts_display}] MOVE TO FOLDER: '{playlist}' -> '{folder}'")

        elif action == "set_preference":
            pref = details.get("preference", "unknown")
            old_val = details.get("old_value")
            new_val = details.get("new_value")
            lines.append(f"[{ts_display}] SET PREFERENCE: {pref} = {new_val} (was: {old_val})")

        elif action == "playlist_query":
            playlist = details.get("playlist", "unknown")
            track_count = details.get("track_count", 0)
            duration = details.get("duration_sec", 0)
            cache_hits = details.get("cache_hits", 0)
            cache_misses = details.get("cache_misses", 0)
            api_calls = details.get("api_calls", 0)
            lines.append(f"[{ts_display}] PLAYLIST QUERY: '{playlist}' ({track_count} tracks)")
            lines.append(
                f"    {duration}s | Cache: {cache_hits} hits, {cache_misses} misses | API: {api_calls} calls"
            )

        else:
            lines.append(f"[{ts_display}] {action.upper()}: {json.dumps(details)}")

        if entry.get("outcome", "ok") != "ok":
            lines.append(f"    outcome: {entry['outcome']}")
        lines.append("")

    if len(entries) > limit:
        lines.append(
            f"... {len(entries) - limit} more entries (use config(action='audit-log', limit=N) for more)"
        )

    return "\n".join(lines)


def clear_audit_log() -> bool:
    """Delete the audit log: the current file and its copy.

    Returns:
        True only if nothing is left, False if any file couldn't be deleted.
    """
    destructive.deny()
    try:
        log_path = get_audit_log_path()
        if not log_path.parent.exists():
            return True
        cleared = True
        with _locked(log_path):
            for path in (log_path, _copy_path(log_path), _temp_path(log_path)):
                try:
                    _folder(log_path).unlink(path.name)
                except OSError as e:
                    # Go on: one file that stays is no reason to keep the others.
                    logger.warning("Failed to clear audit log: %s", e)
                    cleared = False
        return cleared
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to clear audit log: %s", e)
        return False
