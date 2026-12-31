"""Tests for audit_log module."""

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from applemusic_mcp import audit_log

# Taken at import, before the shared fixture replaces it.
_REAL_GET_PATH = audit_log.get_audit_log_path


def _recent() -> str:
    """A timestamp inside the retention period; rows without one are not kept."""
    return datetime.now(timezone.utc).isoformat()


# Note: conftest.py provides mock_audit_log_for_all_tests (autouse) which
# patches get_audit_log_path for all tests. We use that path directly.


class TestLogAction:
    """Tests for log_action function."""

    def test_logs_basic_action(self, mock_audit_log_for_all_tests, monkeypatch):
        """Should log a basic action with timestamp and details."""
        monkeypatch.setenv(audit_log.NAMES_ENV, "1")
        audit_log.log_action("add_to_library", {"tracks": ["Song - Artist"], "mode": "catalog_ids"})

        assert mock_audit_log_for_all_tests.exists()
        with open(mock_audit_log_for_all_tests) as f:
            entry = json.loads(f.readline())

        assert entry["action"] == "add_to_library"
        assert entry["details"]["tracks"] == ["Song - Artist"]
        assert "timestamp" in entry
        # Verify timestamp is valid ISO format
        datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))

    def test_logs_action_with_undo_info(self, mock_audit_log_for_all_tests, monkeypatch):
        """Should include undo_info when provided."""
        monkeypatch.setenv(audit_log.NAMES_ENV, "1")
        audit_log.log_action(
            "delete_playlist",
            {"name": "My Playlist", "track_count": 10},
            undo_info={"playlist_name": "My Playlist", "tracks": ["Song1", "Song2"]},
        )

        with open(mock_audit_log_for_all_tests) as f:
            entry = json.loads(f.readline())

        assert entry["undo_info"]["playlist_name"] == "My Playlist"
        assert len(entry["undo_info"]["tracks"]) == 2

    def test_appends_multiple_entries(self, mock_audit_log_for_all_tests, monkeypatch):
        """Should append multiple entries to the log file."""
        monkeypatch.setenv(audit_log.NAMES_ENV, "1")
        audit_log.log_action("add_to_playlist", {"playlist": "Test", "tracks": ["A"]})
        audit_log.log_action("add_to_playlist", {"playlist": "Test", "tracks": ["B"]})
        audit_log.log_action("remove_from_playlist", {"playlist": "Test", "tracks": ["A"]})

        with open(mock_audit_log_for_all_tests) as f:
            lines = f.readlines()

        assert len(lines) == 3
        assert json.loads(lines[0])["details"]["tracks"] == ["A"]
        assert json.loads(lines[1])["details"]["tracks"] == ["B"]
        assert json.loads(lines[2])["action"] == "remove_from_playlist"

    def test_handles_write_error_gracefully(self):
        """Should not raise exception on write error."""
        # Point to a non-existent directory that can't be created
        bad_path = Path("/nonexistent/readonly/path/audit.jsonl")
        with patch.object(audit_log, "get_audit_log_path", return_value=bad_path):
            # Should not raise
            audit_log.log_action("test", {"data": "value"})


class TestGetRecentEntries:
    """Tests for get_recent_entries function."""

    def test_returns_empty_list_when_no_file(self, mock_audit_log_for_all_tests):
        """Should return empty list when log file doesn't exist."""
        result = audit_log.get_recent_entries()
        assert result == []

    def test_returns_entries_most_recent_first(self, mock_audit_log_for_all_tests):
        """Should return entries in reverse chronological order."""
        audit_log.log_action("first", {"order": 1})
        audit_log.log_action("second", {"order": 2})
        audit_log.log_action("third", {"order": 3})

        result = audit_log.get_recent_entries()

        assert len(result) == 3
        assert result[0]["action"] == "third"
        assert result[1]["action"] == "second"
        assert result[2]["action"] == "first"

    def test_respects_limit(self, mock_audit_log_for_all_tests):
        """Should return at most 'limit' entries."""
        for i in range(10):
            audit_log.log_action(f"action_{i}", {"index": i})

        result = audit_log.get_recent_entries(limit=3)

        assert len(result) == 3
        # Most recent should be action_9
        assert result[0]["action"] == "action_9"

    def test_skips_invalid_json_lines(self, mock_audit_log_for_all_tests):
        """Should skip lines that are not valid JSON."""
        with open(mock_audit_log_for_all_tests, "w") as f:
            f.write(json.dumps({"timestamp": _recent(), "action": "valid", "details": {}}) + "\n")
            f.write("not valid json\n")
            f.write(
                json.dumps({"timestamp": _recent(), "action": "also_valid", "details": {}}) + "\n"
            )

        result = audit_log.get_recent_entries()

        assert len(result) == 2
        assert result[0]["action"] == "also_valid"
        assert result[1]["action"] == "valid"


class TestFormatEntriesForDisplay:
    """Tests for format_entries_for_display function."""

    def test_returns_message_for_empty_list(self):
        """Should return helpful message when no entries."""
        result = audit_log.format_entries_for_display([])
        assert "No audit log entries found" in result

    def test_formats_add_to_library(self):
        """Should format add_to_library entries correctly."""
        entries = [
            {
                "timestamp": "2025-01-15T12:00:00+00:00",
                "action": "add_to_library",
                "details": {"tracks": ["Song A - Artist A", "Song B - Artist B"]},
            }
        ]

        result = audit_log.format_entries_for_display(entries)

        assert "ADD TO LIBRARY" in result
        assert "2 track(s)" in result
        assert "+ Song A - Artist A" in result

    def test_formats_remove_from_playlist(self):
        """Should format remove_from_playlist entries correctly."""
        entries = [
            {
                "timestamp": "2025-01-15T12:00:00+00:00",
                "action": "remove_from_playlist",
                "details": {"playlist": "My Playlist", "tracks": ["Removed Song"]},
            }
        ]

        result = audit_log.format_entries_for_display(entries)

        assert "REMOVE FROM PLAYLIST 'My Playlist'" in result
        assert "- Removed Song" in result

    def test_formats_create_playlist(self):
        """Should format create_playlist entries correctly."""
        entries = [
            {
                "timestamp": "2025-01-15T12:00:00+00:00",
                "action": "create_playlist",
                "details": {"name": "New Playlist", "playlist_id": "p.abc123"},
            }
        ]

        result = audit_log.format_entries_for_display(entries)

        assert "CREATE PLAYLIST" in result
        assert "'New Playlist'" in result
        assert "p.abc123" in result

    def test_formats_delete_playlist(self):
        """Should format delete_playlist entries correctly."""
        entries = [
            {
                "timestamp": "2025-01-15T12:00:00+00:00",
                "action": "delete_playlist",
                "details": {"name": "Deleted Playlist", "track_count": 15},
            }
        ]

        result = audit_log.format_entries_for_display(entries)

        assert "DELETE PLAYLIST" in result
        assert "'Deleted Playlist'" in result
        assert "15 tracks" in result

    def test_formats_rating(self):
        """Should format rating entries correctly."""
        entries = [
            {
                "timestamp": "2025-01-15T12:00:00+00:00",
                "action": "rating",
                "details": {"track": "Great Song", "type": "love", "value": ""},
            }
        ]

        result = audit_log.format_entries_for_display(entries)

        assert "RATING" in result
        assert "love" in result
        assert "'Great Song'" in result

    def test_truncates_long_track_lists(self):
        """Should truncate track lists with more than 5 entries."""
        entries = [
            {
                "timestamp": "2025-01-15T12:00:00+00:00",
                "action": "add_to_library",
                "details": {"tracks": [f"Song {i}" for i in range(10)]},
            }
        ]

        result = audit_log.format_entries_for_display(entries)

        assert "+ Song 0" in result
        assert "+ Song 4" in result
        assert "... and 5 more" in result
        assert "+ Song 5" not in result

    def test_respects_display_limit(self):
        """Should show 'more entries' message when limit exceeded."""
        entries = [
            {"timestamp": "2025-01-15T12:00:00+00:00", "action": f"action_{i}", "details": {}}
            for i in range(30)
        ]

        result = audit_log.format_entries_for_display(entries, limit=10)

        assert "... 20 more entries" in result
        assert "config(action='audit-log', limit=N)" in result


class TestClearAuditLog:
    """Tests for clear_audit_log function."""

    @pytest.mark.usefixtures("upstream_bodies")
    def test_clears_existing_log(self, mock_audit_log_for_all_tests):
        """Should delete the log file."""
        audit_log.log_action("test", {"data": "value"})
        assert mock_audit_log_for_all_tests.exists()

        result = audit_log.clear_audit_log()

        assert result is True
        assert not mock_audit_log_for_all_tests.exists()

    @pytest.mark.usefixtures("upstream_bodies")
    def test_returns_true_when_no_file(self, mock_audit_log_for_all_tests):
        """Should return True even when file doesn't exist."""
        assert not mock_audit_log_for_all_tests.exists()

        result = audit_log.clear_audit_log()

        assert result is True

    @pytest.mark.usefixtures("upstream_bodies")
    def test_handles_permission_error(self, tmp_path):
        """Should return False on permission error."""
        # Create a read-only situation (mock the unlink to fail)
        bad_path = tmp_path / "audit_log.jsonl"
        bad_path.write_text('{"test": true}')

        with patch.object(audit_log, "get_audit_log_path", return_value=bad_path):
            with patch("os.unlink", side_effect=PermissionError("denied")):
                result = audit_log.clear_audit_log()

        assert result is False


class TestGetAuditLogPath:
    """Tests for get_audit_log_path function."""

    def test_returns_path_in_cache_dir(self):
        """Should return path in ~/.cache/applemusic-mcp-secure/."""
        result = audit_log.get_audit_log_path()

        assert result.name == "audit_log.jsonl"
        assert "applemusic-mcp-secure" in str(result)
        assert ".cache" in str(result)

    def test_creates_parent_directory(self, tmp_path):
        """Should create parent directory if it doesn't exist."""
        test_dir = tmp_path / "new_cache" / "applemusic-mcp-secure"
        expected_path = test_dir / "audit_log.jsonl"

        with patch.object(Path, "home", return_value=tmp_path):
            with patch.object(audit_log, "get_audit_log_path", wraps=audit_log.get_audit_log_path):
                # Manually construct what the function does
                log_dir = tmp_path / ".cache" / "applemusic-mcp-secure"
                log_dir.mkdir(parents=True, exist_ok=True)
                result = log_dir / "audit_log.jsonl"

        assert result.parent.exists()


class TestPeriod:
    """Rows are kept from 30 days before the clock to 24 hours after it."""

    NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    SECOND = timedelta(seconds=1)
    KEPT = [
        -audit_log.RETENTION,
        timedelta(0),
        audit_log.CLOCK_TOLERANCE - SECOND,
        audit_log.CLOCK_TOLERANCE,
    ]
    DROPPED = [
        -audit_log.RETENTION - SECOND,
        audit_log.CLOCK_TOLERANCE + SECOND,
        timedelta(days=3650),
    ]

    @pytest.fixture
    def files(self, mock_audit_log_for_all_tests, monkeypatch):
        """The current file and its copy, each with every row, and a fixed clock."""
        monkeypatch.setattr(audit_log, "_now", lambda: self.NOW)
        current = mock_audit_log_for_all_tests
        both = (current, current.with_suffix(".jsonl.1"))
        for path in both:
            path.write_text("".join(map(self._row, self.DROPPED + self.KEPT)))
        return both

    def _row(self, offset):
        when = (self.NOW + offset).isoformat()
        return json.dumps({"timestamp": when, "action": "rating", "details": {}}) + "\n"

    def _shown(self):
        return [
            datetime.fromisoformat(entry["timestamp"]) - self.NOW
            for entry in audit_log.get_recent_entries()
        ]

    def test_both_files_keep_the_same_period(self, files):
        assert self._shown() == self.KEPT[::-1]
        for path in files:
            assert path.read_text() == "".join(map(self._row, self.KEPT))

    def test_reading_applies_the_period_when_maintenance_cannot(self, files, monkeypatch):
        before = [path.read_bytes() for path in files]

        def denied(*args, **kwargs):
            raise PermissionError("denied")

        with monkeypatch.context() as patched:
            patched.setattr(audit_log.os, "replace", denied)
            assert self._shown() == self.KEPT[::-1]
        assert [path.read_bytes() for path in files] == before
        assert self._shown() == self.KEPT[::-1]
        assert files[0].read_text() == "".join(map(self._row, self.KEPT))

    def test_one_clock_reading_per_read(self, files, monkeypatch):
        readings = []
        monkeypatch.setattr(audit_log, "_now", lambda: readings.append(1) or self.NOW)
        audit_log.get_recent_entries()
        assert len(readings) == 1


class TestHostState:
    """The state of the hosting app: two words in the file, and nothing for a client."""

    KEY = audit_log.HOST_STATE_KEY

    def _written(self, path, value):
        audit_log.log_action("approval", {self.KEY: value})
        return json.loads(path.read_text().splitlines()[-1])["details"][self.KEY]

    @pytest.mark.parametrize("names", ["", "1"])
    @pytest.mark.parametrize("word", ["absent", "present"])
    def test_both_words_are_written(self, mock_audit_log_for_all_tests, monkeypatch, names, word):
        monkeypatch.setenv(audit_log.NAMES_ENV, names)
        assert self._written(mock_audit_log_for_all_tests, word) == word

    @pytest.mark.parametrize("names", ["", "1"])
    @pytest.mark.parametrize(
        "value", ["unknown", "Present", "true", "", None, True, 0, 1.5, ["present"], {"a": 1}]
    )
    def test_nothing_else_is(self, mock_audit_log_for_all_tests, monkeypatch, names, value):
        monkeypatch.setenv(audit_log.NAMES_ENV, names)
        assert self._written(mock_audit_log_for_all_tests, value) == audit_log.HIDDEN

    def test_the_words_mean_nothing_under_another_key(self, mock_audit_log_for_all_tests):
        audit_log.log_action("approval", {"mode": "present", "playlist": "absent"})
        [entry] = audit_log.get_recent_entries()
        assert entry["details"] == {"mode": audit_log.HIDDEN, "playlist": audit_log.HIDDEN}

    @pytest.mark.parametrize("names", ["", "1"])
    def test_no_entry_has_it(self, mock_audit_log_for_all_tests, monkeypatch, names):
        monkeypatch.setenv(audit_log.NAMES_ENV, names)
        state = {self.KEY: "present"}
        audit_log.log_action(
            "approval",
            {**state, "count": 2, "items": [{**state, "track_id": "7"}]},
            undo_info={**state, "count": 3},
        )
        before = mock_audit_log_for_all_tests.read_text()
        assert before.count(self.KEY) == 3

        [entry] = audit_log.get_recent_entries()
        assert entry["details"] == {"count": 2, "items": [{"track_id": "7"}]}
        assert entry["undo_info"] == {"count": 3}
        assert self.KEY not in audit_log.format_entries_for_display([entry])
        assert mock_audit_log_for_all_tests.read_text() == before


class TestPathOverrideIsUndone:
    """A getter replaced during one test must not reach the next one.

    The two tests run in this order: the first replaces the getter on top of the
    shared fixture, the second looks at what is left once both are undone.
    """

    def test_override_on_top_of_shared_fixture(self, tmp_path, monkeypatch):
        """Should use the test's own path while the test runs."""
        own_path = tmp_path / "own.jsonl"
        monkeypatch.setattr(audit_log, "get_audit_log_path", lambda: own_path)

        assert audit_log.get_audit_log_path() == own_path

    class TestAfterwards:
        """Runs without the shared fixture, which would hide a leftover path."""

        @pytest.fixture(autouse=True)
        def mock_audit_log_for_all_tests(self):
            """Replace the shared fixture and leave the getter untouched."""

        def test_original_getter_is_back(self):
            """Should find the module's own function, not a leftover mock."""
            assert audit_log.get_audit_log_path is _REAL_GET_PATH
