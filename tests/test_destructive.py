"""The second barrier: excluded operations never start, whoever calls them.

``inventory``: every guarded function and every request that leads to one.
``independent``: each barrier holds when the other one is broken.
``isolation``: only a test can take the barrier down, and only for itself.
``recovery``: operations that would delete while repairing stop before they start.
"""

from __future__ import annotations

import ast
import inspect
import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from applemusic_mcp import (
    amp_api,
    apple_api,
    applescript,
    audit_log,
    auth,
    browser,
    credential_store,
    destructive,
    full_reset,
    paths,
    policy,
    safe_output,
    server,
    track_cache,
    transport,
)

from .fake_keychain import FakeKeychain
from .served import answer as served_answer
from .served import is_constant, rows

PACKAGE = Path(server.__file__).parent
# What a client gets instead of any refused change (ADR 0004).
DENIED = safe_output.failure("denied")
# The text of the refusal itself, for direct callers.
REPLY = "Error: This operation is excluded from this release. Perform it manually in Music.app."
SECRET = "Private Name 7F3A"

LEVELS = [
    ("", ""),
    ("music", ""),
    ("music", "1"),
    ("api", ""),
    ("api", "1"),
    ("web", ""),
    ("full", ""),
]

# Functions that refuse whatever they are given.
ALWAYS: dict[Any, tuple[str, ...]] = {
    applescript: (
        "clear_playlist",
        "copy_playlist_tracks",
        "delete_folder",
        "delete_playlist",
        "delete_playlist_by_id",
        "dislike_track",
        "love_track",
        "move_to_folder",
        "move_to_root",
        "remove_from_library",
        "remove_track_from_playlist",
        "rename_playlist",
        "set_rating",
    ),
    amp_api: (
        "delete_folder",
        "delete_playlist",
        "favorite_artist",
        "move_playlist_to_folder",
        "rate",
        "remove_from_library",
        "remove_track",
        "rename_playlist",
    ),
    apple_api: ("delete",),
    audit_log: ("clear_audit_log",),
    transport: ("delete",),
    track_cache.TrackCache: ("clear", "clear_albums", "clear_tracks"),
    server: (
        "_folder_delete_api",
        "_gc_exports",
        "_library_remove",
        "_library_remove_api",
        "_library_snapshot_delete",
        "_playlist_copy",
        "_playlist_create_in_folder",
        "_playlist_delete",
        "_playlist_delete_api",
        "_playlist_delete_folder",
        "_playlist_move_api",
        "_playlist_move_to_root",
        "_playlist_remove",
        "_playlist_remove_api",
        "_playlist_rename",
        "_playlist_rename_api",
        "_playlist_rename_folder",
        "_playlist_swap",
        "_rate_song_api",
    ),
}

# Functions that also have an allowed use, with arguments for the excluded one.
SOMETIMES: list[tuple[Any, str, dict[str, Any]]] = [
    (server, "_playlist_sort", {"in_place": True}),
    (server, "_playlist_sort", {"in_place": True, "dry_run": True, "sort_by": "nonsense"}),
    (server, "_playlist_sort_native", {"in_place": True}),
    (server, "_playlist_sort_api", {"in_place": True}),
    *((server, "_library_rate", {"action": a}) for a in ("love", " Dislike ", "SET", "clear")),
    (server, "_library_rate", {"action": "love", "track": "", "artist": SECRET}),
    *((server, "_rate_artist", {"action": a}) for a in ("love", "clear")),
    *((server, "_auth_action", {"action": a}) for a in ("logout", " Reset ", "reset")),
]

# Functions whose guard depends on files or on who is calling; each has a test below.
BY_STATE = {
    (server, "_save_baseline"),
    (server, "_save_diff"),
    (server, "_library_snapshot_new"),
    (credential_store.CredentialStore, "delete"),
    (credential_store.CredentialStore, "remove_exact"),
    (browser, "clear_session"),
}
DISPATCHERS = {(server, "playlist"), (server, "library"), (server, "config")}

DIRECT = [(owner, name, {}) for owner, names in ALWAYS.items() for name in names] + SOMETIMES

# What a client can ask for. Every one gets the fixed reply.
REQUESTS: list[tuple[str, dict[str, Any]]] = [
    ("playlist", {"action": "delete", "name": SECRET}),
    ("playlist", {"action": "delete", "playlist": "p.AbC123"}),
    ("playlist", {"action": "delete", "playlist": "0123456789ABCDEF"}),
    ("playlist", {"action": " DELETE ", "folder": SECRET}),
    ("playlist", {"action": "delete"}),
    ("playlist", {"action": "remove", "playlist": SECRET, "track": SECRET}),
    ("playlist", {"action": "remove", "playlist": "p.AbC123", "track": "i.1"}),
    ("playlist", {"action": "add", "playlist": SECRET, "track": "a", "replace": SECRET}),
    ("playlist", {"action": "add", "playlist": "x", "track": "a", "replace": " ", "dry_run": True}),
    ("playlist", {"action": "sort", "playlist": SECRET, "in_place": True}),
    ("playlist", {"action": "sort", "playlist": SECRET, "in_place": True, "dry_run": True}),
    ("playlist", {"action": "copy", "source": SECRET, "new_name": "b"}),
    ("playlist", {"action": "copy"}),
    ("playlist", {"action": "move", "playlist": SECRET}),
    ("playlist", {"action": "move", "playlist": SECRET, "allow_duplicates": True}),
    ("playlist", {"action": "move", "playlist": SECRET, "folder": " Root "}),
    ("playlist", {"action": "move", "playlist": SECRET, "name": "root"}),
    ("playlist", {"action": " Move ", "playlist": SECRET, "folder": "Folder/Subfolder"}),
    ("playlist", {"action": "move", "playlist": SECRET, "name": "Folder"}),
    ("playlist", {"action": "rename", "playlist": SECRET, "new_name": "b"}),
    ("playlist", {"action": "rename", "folder": SECRET, "new_name": "b"}),
    ("playlist", {"action": "rename"}),
    ("playlist", {"action": "create", "name": SECRET, "folder": "a/b"}),
    ("library", {"action": "remove", "track": SECRET}),
    ("library", {"action": "Remove"}),
    *(
        ("library", {"action": "rate", "rate_action": a, "track": SECRET, "stars": 5})
        for a in ("love", "dislike", " Set ", "CLEAR")
    ),
    ("library", {"action": "rate", "rate_action": "love", "artist": SECRET}),
    ("library", {"action": "snapshot", "query": "delete a.json"}),
    ("library", {"action": "snapshot", "query": " Delete\t../../x"}),
    ("library", {"action": "snapshot", "query": "delete"}),
    ("config", {"action": "clear-tracks"}),
    ("config", {"action": " CLEAR_EXPORTS "}),
    ("config", {"action": "clear-exports", "days_old": 7}),
    ("config", {"action": "clear-audit-log"}),
    ("config", {"action": "logout"}),
    ("config", {"action": " Reset "}),
    ("config", {"action": "reset"}),
]


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")
    }


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    """Record every call of the diagnostic logger with its arguments."""
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(destructive.logger, "warning", lambda *a, **k: seen.append((a, k)))
    return seen


@pytest.fixture
def effects(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record every process, request, audit row and lookup; compare the files after."""
    seen: list[str] = []

    def record(kind: str) -> Callable[..., Any]:
        def refuse(*args: Any, **kwargs: Any) -> Any:
            seen.append(kind)
            raise RuntimeError(f"{kind} used")

        return refuse

    monkeypatch.setattr(subprocess.Popen, "__init__", record("process"))
    monkeypatch.setattr(requests.Session, "request", record("http"))
    monkeypatch.setattr(audit_log, "log_action", record("audit"))
    monkeypatch.setattr(audit_log, "get_recent_entries", record("audit read"))
    monkeypatch.setattr(server, "_resolve_playlist", record("lookup"))
    monkeypatch.setattr(server, "_resolve_track", record("lookup"))
    monkeypatch.setattr(server, "_write_rail", record("route"))
    home = Path(os.environ["APPLEMUSIC_MCP_HOME"])
    before = _tree(home)
    yield seen
    assert _tree(home) == before


def _call(owner: Any, name: str, given: dict[str, Any]) -> Any:
    """Call a function with synthetic values for the parameters that ``given`` leaves out."""
    function = getattr(owner, name)
    arguments: dict[str, Any] = {}
    for parameter in inspect.signature(function).parameters.values():
        if parameter.name == "self":
            arguments["self"] = SimpleNamespace()
        elif parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            continue
        elif parameter.default is parameter.empty:
            arguments[parameter.name] = SECRET
    return function(**{**arguments, **given})


def _served(tool: str, arguments: dict[str, Any]) -> str:
    return server._registered_tools[tool][0](**arguments)


ONE_WARNING = [(("Excluded operation denied",), {})]


# -- inventory ----------------------------------------------------------------


@pytest.mark.parametrize("macos", [True, False])
@pytest.mark.parametrize(
    "owner,name,given", DIRECT, ids=[f"{o.__name__}.{n}-{g}" for o, n, g in DIRECT]
)
def test_inventory_direct_calls_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    effects: list[str],
    warnings: list[Any],
    owner: Any,
    name: str,
    given: dict[str, Any],
    macos: bool,
) -> None:
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", macos)
    with pytest.raises(destructive.DestructiveOperationDenied) as refusal:
        _call(owner, name, given)
    assert f"Error: {refusal.value}" == REPLY
    assert refusal.value.__context__ is None  # no trace of another error, or of its text
    assert warnings == ONE_WARNING
    assert effects == []


@pytest.mark.parametrize("macos", [True, False])
@pytest.mark.parametrize("level,ui", LEVELS)
def test_inventory_requests_get_the_fixed_reply(
    monkeypatch: pytest.MonkeyPatch,
    effects: list[str],
    warnings: list[Any],
    level: str,
    ui: str,
    macos: bool,
) -> None:
    if level:
        monkeypatch.setenv("APPLEMUSIC_LEVEL", level)
    monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", ui)
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", macos)
    for tool, arguments in REQUESTS:
        warnings.clear()
        assert _served(tool, arguments) == DENIED, (tool, arguments)
        assert warnings == ONE_WARNING, (tool, arguments)
    assert effects == []


def _guarded_in_source() -> set[tuple[str, str]]:
    """Return (module, function) for every function that calls ``destructive.deny()``."""
    found = set()
    for path in PACKAGE.glob("*.py"):
        if path.stem in ("destructive", "policy"):
            continue
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef) and any(
                isinstance(node, ast.Call) and ast.unparse(node) == "destructive.deny()"
                for node in ast.walk(function)
            ):
                found.add((path.stem, function.name))
    return found


def test_inventory_has_no_missing_function() -> None:
    listed = {(o, n) for o, n, _ in DIRECT} | BY_STATE | DISPATCHERS
    names = {(getattr(o, "__module__", o.__name__).rpartition(".")[2], n) for o, n in listed}
    assert _guarded_in_source() == names


def test_inventory_has_a_request_for_every_excluded_action() -> None:
    asked = {(t, policy._match(a["action"], policy.TOOLS[t])) for t, a in REQUESTS}
    for tool, actions in policy.EXCLUDED.items():
        for action in actions:
            assert (tool, action) in asked
    for (tool, action), names in policy.EXCLUDED_SUB_ACTIONS.items():
        parameter = policy.TOOLS[tool][action].sub.parameter
        words = [
            a[parameter].lower().split()[0] for t, a in REQUESTS if t == tool and parameter in a
        ]
        assert names <= set(words)


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("playlist", {"action": "add", "playlist": "x", "track": "y"}),
        ("playlist", {"action": "sort", "playlist": "x"}),
        ("playlist", {"action": "create", "name": "x"}),
        ("playlist", {"action": "create", "folder": "x"}),
        ("queue", {"action": "remove", "index": 1}),
        ("queue", {"action": "clear"}),
        ("config", {"action": "signin"}),
        ("library", {"action": "snapshot", "query": "new"}),
    ],
    ids=str,
)
def test_inventory_leaves_other_changes_to_the_policy(
    effects: list[str], warnings: list[Any], tool: str, arguments: dict[str, Any]
) -> None:
    sent, answer = served_answer(tool, **arguments)
    assert sent == DENIED
    assert REPLY not in answer and "was not run" in answer
    assert warnings == [] and effects == []


@pytest.mark.parametrize(
    "item,folder",
    [("List", "Folder/Subfolder"), ("0123456789ABCDEF", "Folder")],
    ids=["name-nested-folder", "id-top-level-folder"],
)
def test_native_folder_move_stops_before_preparation(
    monkeypatch: pytest.MonkeyPatch,
    effects: list[str],
    warnings: list[Any],
    item: str,
    folder: str,
) -> None:
    for boundary in (
        "_escape_for_applescript",
        "_resolve_folder_path_applescript",
        "_unambiguous_playlist_applescript",
        "run_applescript",
    ):
        monkeypatch.setattr(
            applescript, boundary, lambda *a, _name=boundary, **k: pytest.fail(_name)
        )
    with pytest.raises(destructive.DestructiveOperationDenied) as refusal:
        applescript.move_to_folder(item, folder)
    assert f"Error: {refusal.value}" == REPLY
    assert warnings == ONE_WARNING
    assert effects == []


@pytest.mark.parametrize("entry", ["dispatcher", "mcp"])
@pytest.mark.parametrize("native", [True, False], ids=["macOS", "web"])
@pytest.mark.parametrize(
    "target",
    [
        {"folder": SECRET},
        {"name": SECRET},
        {"folder": "Folder/Subfolder"},
        {"folder": " Root "},
        {},
        {"allow_duplicates": True},
        {"playlist": "", "folder": "Folder"},
    ],
    ids=str,
)
def test_inventory_a_move_is_refused_before_its_route_is_known(
    monkeypatch: pytest.MonkeyPatch,
    effects: list[str],
    warnings: list[Any],
    native: bool,
    target: dict[str, Any],
    entry: str,
) -> None:
    """Both entry points refuse before selecting a route or looking up the playlist."""
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", native)
    for owner, names in {
        applescript: ("is_subscription_playlist", "playlist_name_by_id", "move_to_folder"),
        amp_api: ("resolve_playlist_id", "list_playlists"),
        server: (
            "_can_use_library_api",
            "_playlist_move",
            "_playlist_move_to_root",
            "_playlist_move_api",
        ),
    }.items():
        for name in names:
            monkeypatch.setattr(owner, name, lambda *a, _name=name, **k: pytest.fail(_name))
    arguments = {"action": " Move ", "playlist": SECRET, **target}
    if entry == "dispatcher":
        with pytest.raises(destructive.DestructiveOperationDenied) as refusal:
            server.playlist(**arguments)
        assert f"Error: {refusal.value}" == REPLY
    else:
        assert _served("playlist", arguments) == DENIED
    assert warnings == ONE_WARNING
    assert effects == []


@pytest.mark.parametrize("folder", ["y", ""], ids=["folder", "root"])
@pytest.mark.parametrize("apple_music", [False, True], ids=["own", "subscription"])
def test_independent_api_move_is_refused_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
    effects: list[str],
    warnings: list[Any],
    folder: str,
    apple_music: bool,
) -> None:
    for name in ("resolve_playlist_id", "list_playlists"):
        monkeypatch.setattr(amp_api, name, lambda *a, _name=name, **k: pytest.fail(_name))
    with pytest.raises(destructive.DestructiveOperationDenied) as refusal:
        server._playlist_move_api("List", folder, apple_music=apple_music)
    assert f"Error: {refusal.value}" == REPLY
    assert warnings == ONE_WARNING
    assert effects == []


def test_inventory_reads_still_run(monkeypatch: pytest.MonkeyPatch, warnings: list[Any]) -> None:
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(applescript, "get_rating", lambda *a: (True, 80))
    monkeypatch.setattr(
        applescript, "get_playlists", lambda *a, **k: (True, [{"name": "Mix", "track_count": 2}])
    )
    view = safe_output.Typed("sorted view", [{"name": "sorted view"}], more="no")
    monkeypatch.setattr(server, "_playlist_sorted_view", lambda *a: view)
    sent, text = served_answer("library", action="rate", rate_action="get", track="a")
    assert "80/100" in text and rows(sent)[0]["stars"] == 4
    assert "Mix" in _served("playlist", {"action": "list"})
    asked = {"action": "tracks", "playlist": "Mix", "sort_by": "artist"}
    assert rows(_served("playlist", asked)) == [{"name": "sorted view"}]
    assert warnings == []


def test_inventory_diagnostic_is_one_redacted_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        assert _served("playlist", {"action": "delete", "name": SECRET}) == DENIED
    assert [r.getMessage() for r in caplog.records] == ["Excluded operation denied"]
    assert SECRET not in caplog.text


def test_inventory_refusal_stands_when_logging_fails(
    monkeypatch: pytest.MonkeyPatch, effects: list[str]
) -> None:
    attempts: list[int] = []

    def broken(*args: Any, **kwargs: Any) -> None:
        attempts.append(1)
        raise OSError(SECRET)

    stderr = io.StringIO()
    with monkeypatch.context() as patched:
        patched.setattr(destructive.logger, "warning", broken)
        patched.setattr(sys, "stderr", stderr)
        with pytest.raises(destructive.DestructiveOperationDenied) as refusal:
            applescript.delete_playlist(SECRET)
        assert _served("library", {"action": "remove", "track": SECRET}) == DENIED
    assert SECRET not in str(refusal.value) and refusal.value.__context__ is None
    assert len(attempts) == 2 and stderr.getvalue() == ""
    assert effects == []


def test_inventory_refusal_stands_when_the_line_is_filtered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def drop(record: logging.LogRecord) -> bool:
        return False

    destructive.logger.addFilter(drop)
    try:
        assert _served("playlist", {"action": "delete", "name": SECRET}) == DENIED
    finally:
        destructive.logger.removeFilter(drop)
    assert caplog.records == []
    assert _served("playlist", {"action": "delete", "name": SECRET}) == DENIED
    assert len(caplog.records) == 1


# -- local files --------------------------------------------------------------


def test_inventory_audit_files_keep_their_bytes(mock_audit_log_for_all_tests: Path) -> None:
    current = mock_audit_log_for_all_tests
    copy = current.with_suffix(".jsonl.1")
    current.write_bytes(b'{"timestamp": "2001-01-01T00:00:00+00:00"}\n')
    copy.write_bytes(b"old\n")
    before = _tree(current.parent)
    with pytest.raises(destructive.DestructiveOperationDenied):
        audit_log.clear_audit_log()
    assert _served("config", {"action": "clear-audit-log"}) == DENIED
    assert _tree(current.parent) == before


@pytest.fixture
def cache_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "state-cache"
    monkeypatch.setenv("APPLEMUSIC_CACHE_DIR", str(root))
    return root


def test_inventory_a_new_export_deletes_no_old_one(cache_root: Path) -> None:
    cache_root.mkdir()
    folder = cache_root / "exports"
    folder.mkdir()
    old = [folder / f"export_2001010{n % 9 + 1}_{n:06d}_{n:08x}.csv" for n in range(60)]
    for path in old:
        path.write_text("x")
        os.utime(path, (1, 1))
    server.format_output([{"name": "a"}], export="json", file_prefix="songs")
    assert all(path.exists() for path in old)
    assert len(list(folder.glob("export_*"))) == 61


def test_inventory_a_first_baseline_is_saved_and_never_replaced(
    cache_root: Path, monkeypatch: pytest.MonkeyPatch, warnings: list[Any]
) -> None:
    snapshot = {"playlists": {}, "track_count": 1}
    monkeypatch.setattr(applescript, "library_snapshot", lambda: (True, snapshot))
    assert "Initial Library Baseline" in server._library_snapshot_new()
    before = _tree(cache_root)
    assert warnings == []
    monkeypatch.setattr(applescript, "library_snapshot", lambda: pytest.fail("read the library"))
    for refused in (server._library_snapshot_new, lambda: server._save_baseline(snapshot)):
        warnings.clear()
        with pytest.raises(destructive.DestructiveOperationDenied):
            refused()
        assert warnings == ONE_WARNING
    assert _tree(cache_root) == before


def test_inventory_a_change_record_never_pushes_out_an_old_one(cache_root: Path) -> None:
    folder = server._get_snapshot_dir()
    for n in range(server._DIFF_MAX_KEEP - 1):
        (folder / f"diff-20010101-{n:06d}.json").write_text("{}")
    assert server._save_diff({}).exists()
    before = _tree(cache_root)
    with pytest.raises(destructive.DestructiveOperationDenied):
        server._save_diff({})
    assert _tree(cache_root) == before


class _Interrupted:
    """Let another writer save a file right after the first listing of the snapshots."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, pattern: str, other: Path) -> None:
        listing = paths.Folder.names
        self.done = False

        def names(folder: paths.Folder, *asked: str) -> tuple[str, ...]:
            found = listing(folder, *asked)
            if asked == (pattern,) and not self.done:
                self.done = True
                other.write_text("other")
            return found

        monkeypatch.setattr(paths.Folder, "names", names)


@pytest.fixture
def one_second(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every file saved in the test the same time."""
    monkeypatch.setattr(server.time, "strftime", lambda *a: "20300101-000000")


@pytest.mark.parametrize("second", ["20300101-000000", "20300101-000001"], ids=["same", "next"])
def test_concurrent_baseline_of_another_writer_is_kept(
    cache_root: Path, monkeypatch: pytest.MonkeyPatch, one_second: None, second: str
) -> None:
    """Without the lock, as on Windows: the files protect themselves."""
    monkeypatch.setattr(server, "fcntl", None)
    other = server._get_snapshot_dir() / f"snapshot-{second}-baseline.json"
    interrupted = _Interrupted(monkeypatch, "snapshot-*-baseline.json", other)
    if second == "20300101-000000":
        with pytest.raises(destructive.DestructiveOperationDenied):
            server._save_baseline({})
    else:
        assert server._save_baseline({}) != other
    assert interrupted.done and other.read_text() == "other"


@pytest.mark.parametrize("second", ["20300101-000000", "20000101-000000"], ids=["same", "older"])
def test_concurrent_change_record_of_another_writer_is_kept(
    cache_root: Path, monkeypatch: pytest.MonkeyPatch, one_second: None, second: str
) -> None:
    monkeypatch.setattr(server, "fcntl", None)
    folder = server._get_snapshot_dir()
    old = [folder / f"diff-20010101-{n:06d}.json" for n in range(server._DIFF_MAX_KEEP - 1)]
    for path in old:
        path.write_text("old")
    other = folder / f"diff-{second}.json"
    interrupted = _Interrupted(monkeypatch, "diff-*.json", other)
    mine = server._save_diff({"n": 1})
    assert interrupted.done and mine != other
    assert other.read_text() == "other" and json.loads(mine.read_text()) == {"n": 1}
    assert all(path.read_text() == "old" for path in old)
    assert re.fullmatch(full_reset._SNAPSHOT_FILES, mine.name)  # reset --all knows the name


def test_concurrent_writers_wait_for_each_other(cache_root: Path) -> None:
    """The second writer looks only after the first one is done."""
    fcntl = pytest.importorskip("fcntl")
    folder = server._get_snapshot_dir()
    results: list[object] = []

    def save() -> None:
        try:
            results.append(server._save_baseline({}))
        except destructive.DestructiveOperationDenied as refusal:
            results.append(refusal)

    first = os.open(folder, os.O_RDONLY)  # another process, seen from here
    writer = threading.Thread(target=save, daemon=True)
    try:
        fcntl.flock(first, fcntl.LOCK_EX)
        writer.start()
        writer.join(0.5)
        assert writer.is_alive() and list(folder.iterdir()) == []
        (folder / "snapshot-20010101-000000-baseline.json").write_text("first")
    finally:
        os.close(first)
    writer.join(10)
    assert len(results) == 1 and isinstance(results[0], destructive.DestructiveOperationDenied)
    assert [p.read_text() for p in folder.iterdir()] == ["first"]


def test_concurrent_change_records_stop_at_the_limit(cache_root: Path, one_second: None) -> None:
    pytest.importorskip("fcntl")
    folder = server._get_snapshot_dir()
    old = [folder / f"diff-20010101-{n:06d}.json" for n in range(server._DIFF_MAX_KEEP - 3)]
    for path in old:
        path.write_text("old")
    start = threading.Barrier(8)

    def save(n: int) -> Path | None:
        start.wait(10)
        try:
            return server._save_diff({"n": n})
        except destructive.DestructiveOperationDenied:
            return None

    with ThreadPoolExecutor(8) as pool:
        saved = [path for path in pool.map(save, range(8)) if path is not None]
    assert len(set(saved)) == len(saved) == 3
    assert len({path.read_text() for path in saved}) == 3
    assert all(path.read_text() == "old" for path in old)


def test_concurrent_baseline_during_the_library_read_stops_the_new_one(
    cache_root: Path, monkeypatch: pytest.MonkeyPatch, warnings: list[Any]
) -> None:
    other = server._get_snapshot_dir() / "snapshot-20010101-000000-baseline.json"

    def read() -> tuple[bool, dict[str, Any]]:
        other.write_text('{"track_count": 1}')
        return True, {"track_count": 2, "playlists": {}}

    monkeypatch.setattr(applescript, "library_snapshot", read)
    with pytest.raises(destructive.DestructiveOperationDenied):
        server._library_snapshot_new()
    assert warnings == ONE_WARNING
    assert list(other.parent.iterdir()) == [other]
    assert other.read_text() == '{"track_count": 1}'


def test_inventory_a_read_moves_no_secret(
    signed_in: FakeKeychain, mock_user_token: str, mock_config_dir: Path, warnings: list[Any]
) -> None:
    """Neither the keychain nor a token file of an earlier version changes."""
    file = mock_config_dir / "music_user_token.json"
    file.write_text('{"token": "a"}')
    before = dict(signed_in.items)
    signed_in.calls.clear()
    with policy.read_only_call():
        assert auth.get_user_token() == mock_user_token
        assert auth.get_developer_token()
    assert signed_in.items == before and set(signed_in.calls) == {"get"}
    assert file.read_text() == '{"token": "a"}'
    assert warnings == []


def test_inventory_sign_out_helpers_are_for_the_command_line(
    signed_in: FakeKeychain, warnings: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = credential_store.get_store()
    before = dict(signed_in.items)
    signed_in.calls.clear()
    browser.PROFILE_DIR.mkdir(parents=True)
    monkeypatch.setattr(browser._engine, "shutdown", lambda: None)
    helpers = (
        lambda: store.delete(credential_store.PRIVATE_KEY),
        lambda: store.delete(credential_store.USER_TOKEN),
        browser.clear_session,
    )
    for helper in helpers:
        warnings.clear()
        with policy.read_only_call(), pytest.raises(destructive.DestructiveOperationDenied):
            helper()
        assert warnings == ONE_WARNING
    assert signed_in.items == before and signed_in.calls == []  # not even looked up
    assert browser.PROFILE_DIR.exists()

    warnings.clear()
    for kind in credential_store.KINDS:
        assert store.delete(kind) is True
        assert store.delete(kind) is False  # already gone
    browser.clear_session()
    assert signed_in.items == {} and not browser.PROFILE_DIR.exists()
    assert warnings == []


def test_inventory_a_locked_keychain_is_not_an_empty_one(signed_in: FakeKeychain) -> None:
    before = dict(signed_in.items)
    signed_in.is_unlocked = False
    for kind in credential_store.KINDS:
        with pytest.raises(credential_store.StoreLocked):
            credential_store.get_store().delete(kind)
    assert signed_in.items == before


# -- independent --------------------------------------------------------------


def test_independent_of_the_policy(
    monkeypatch: pytest.MonkeyPatch, effects: list[str], warnings: list[Any]
) -> None:
    """A policy that allows everything changes nothing."""
    monkeypatch.setattr(policy, "authorize", lambda tool, arguments: dict(arguments))
    monkeypatch.setattr(policy, "check_routes", lambda *args, **kwargs: ())
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    for tool, arguments in REQUESTS:
        warnings.clear()
        assert _served(tool, arguments) == DENIED, (tool, arguments)
        assert warnings == ONE_WARNING, (tool, arguments)
        with pytest.raises(destructive.DestructiveOperationDenied):
            getattr(server, tool)(**arguments)
    assert effects == []


@pytest.mark.usefixtures("upstream_bodies")
def test_independent_policy_refuses_on_its_own(effects: list[str]) -> None:
    """Without the second barrier the first one still lets none of them through."""
    for tool, arguments in REQUESTS:
        sent, answer = served_answer(tool, **arguments)
        assert is_constant(sent, "denied"), (tool, arguments)
        assert answer.startswith("Error: ") and "was not run" in answer, (tool, arguments)
    assert effects == []


def test_independent_guards_do_not_ask_the_policy() -> None:
    source = (PACKAGE / "destructive.py").read_text(encoding="utf-8")
    imported = [
        ast.unparse(n) for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)
    ]
    assert not any("policy" in line or "capabilities" in line for line in imported)


# -- isolation ----------------------------------------------------------------

_CLEAN_PROCESS = """
import sys
from applemusic_mcp import applescript, destructive, policy, server
assert "pytest" not in sys.modules and "conftest" not in sys.modules
def run(*a, **k):
    raise SystemExit("reached the transport")
applescript.run_applescript = run
try:
    applescript.delete_playlist("x")
except destructive.DestructiveOperationDenied:
    pass
else:
    raise SystemExit("not refused")
print(server._registered_tools["playlist"][0](action="delete", name="x"))
"""


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"APPLEMUSIC_LEVEL": "full", "APPLEMUSIC_ALLOW_UI": "1"},
        {"APPLEMUSIC_ALLOW_DESTRUCTIVE": "1", "APPLEMUSIC_MODE": "write", "TEST_API": "1"},
        {"PYTEST_CURRENT_TEST": "x", "TEST_UI": "1", "PYTHONOPTIMIZE": "2"},
    ],
    ids=str,
)
def test_isolation_no_environment_opens_it(tmp_path: Path, extra: dict[str, str]) -> None:
    config = tmp_path / ".config" / "applemusic-mcp-secure"
    config.mkdir(parents=True)
    wishes = {"mode": "write", "allow_destructive": True, "read_only": False}
    (config / "config.json").write_text(json.dumps({"preferences": wishes, **wishes}))
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "APPLEMUSIC_MCP_HOME": str(tmp_path),
        "APPLEMUSIC_NO_KEYRING": "1",
        "PYTHONPATH": str(PACKAGE.parent),
        **extra,
    }
    done = subprocess.run(
        [sys.executable, "-c", _CLEAN_PROCESS],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == DENIED  # stdout is the protocol: nothing else goes there
    assert done.stderr.count("Excluded operation denied") == 2


def test_isolation_no_argument_opens_it() -> None:
    assert not inspect.signature(destructive.deny).parameters
    for tool in ("playlist", "library", "config"):
        parameters = inspect.signature(getattr(server, tool)).parameters
        assert not {"force", "write_mode", "allow_destructive", "override"} & set(parameters)
    with pytest.raises(server.ToolFailed) as failed:
        _served("playlist", {"action": "delete", "name": "x", "allow_destructive": True})
    assert str(failed.value) == safe_output.failure("upstream_error")
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        inspect.signature(server._registered_tools["playlist"][0]).bind(allow_destructive=True)


def test_isolation_the_test_fixture_ends_with_its_test(
    monkeypatch: pytest.MonkeyPatch, warnings: list[Any]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(
        applescript, "run_applescript", lambda script, **k: ran.append(script) or (True, "ok")
    )
    with monkeypatch.context() as patched:
        patched.setattr(destructive, "deny", lambda: None)
        applescript.delete_playlist_by_id("0123456789ABCDEF")
        assert len(ran) == 1
    with pytest.raises(destructive.DestructiveOperationDenied):
        applescript.delete_playlist_by_id("0123456789ABCDEF")
    assert len(ran) == 1 and warnings == ONE_WARNING


def test_isolation_nothing_shipped_knows_the_test_fixture() -> None:
    for path in PACKAGE.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "upstream_bodies" not in source and "conftest" not in source
        for node in ast.walk(ast.parse(source)):
            # Nobody replaces the guard, and nobody takes it out of its module.
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                assert "destructive.deny" not in [ast.unparse(t) for t in targets]
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").rpartition(".")[2] != "destructive"
    guard = ast.parse((PACKAGE / "destructive.py").read_text(encoding="utf-8"))
    names = {n.id for n in ast.walk(guard) if isinstance(n, ast.Name)}
    assert not names & {"os", "sys", "environ", "getattr", "globals"}


# -- recovery -----------------------------------------------------------------


@pytest.mark.parametrize("macos", [True, False])
@pytest.mark.parametrize(
    "start",
    [
        lambda: server._playlist_create_in_folder("new", "folder"),
        lambda: server._playlist_copy("source", "new"),
        lambda: server._playlist_sort("source", in_place=True),
        lambda: server._playlist_swap("list", "new", "", "", "old", False, None),
        lambda: applescript.copy_playlist_tracks("1", "2"),
        lambda: applescript.move_to_root("list"),
    ],
    ids=["create in folder", "copy", "sort in place", "swap", "copy tracks", "move to root"],
)
def test_recovery_that_deletes_never_begins(
    monkeypatch: pytest.MonkeyPatch, macos: bool, start: Callable[[], Any]
) -> None:
    """Stopping halfway would leave an extra playlist, so the first step must not run."""
    steps: list[str] = []
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", macos)
    for owner, names in {
        applescript: ("run_applescript", "create_playlist", "create_folder_path"),
        amp_api: ("create_playlist", "create_folder", "add_tracks"),
        server: ("_folder_create_api", "_playlist_create_api", "_playlist_create", "_playlist_add"),
    }.items():
        for name in names:
            monkeypatch.setattr(
                owner, name, lambda *a, _n=name, **k: steps.append(_n) or (True, "x"), raising=False
            )
    with pytest.raises(destructive.DestructiveOperationDenied):
        start()
    assert steps == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "delete", "name": "x"},
        {"action": "move", "playlist": "List", "folder": "Folder"},
    ],
    ids=["delete", "move"],
)
def test_recovery_after_a_refusal_the_server_works(
    monkeypatch: pytest.MonkeyPatch, warnings: list[Any], arguments: dict[str, Any]
) -> None:
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    tree = safe_output.Typed("Folder", [{"name": "Folder"}], more="no")
    monkeypatch.setattr(applescript, "get_folder_tree", lambda: (True, tree))
    for _ in range(2):
        warnings.clear()
        assert _served("playlist", arguments) == DENIED
        assert warnings == ONE_WARNING
        assert rows(_served("playlist", {"action": "folders"})) == [{"name": "Folder"}]
        assert policy.in_read_only_call() is False
