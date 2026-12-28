"""Exported files: where they go, what is read back, and that no client reaches them."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from applemusic_mcp import capabilities, paths, policy, server

from .test_access_boundaries import home  # noqa: F401 - a fixture

GOOD = "export_20250101_120000_0123abcd"
TRACK = {
    "name": "Hyperballad",
    "duration": "5:21",
    "artist": "Björk",
    "album": "Post",
    "year": 1995,
    "genre": "Electronic",
    "explicit": "No",
    "id": "1001",
    "unexpected": "dropped",
}
HEADER = "name,duration,artist,album,year,genre,explicit,id"


@pytest.fixture
def folder(home: Path) -> Path:  # noqa: F811
    """The exports folder, as the writer creates it."""
    return paths.exports().ensure()


def _put(folder: Path, name: str, content: str | bytes) -> str:
    raw = content.encode() if isinstance(content, str) else content
    (folder / name).write_bytes(raw)
    return name


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("kind", ["csv", "json"])
def test_an_export_goes_to_its_own_private_folder(
    home: Path, kind: str, full: bool  # noqa: F811
) -> None:
    out = server.format_output([dict(TRACK)], "none", kind, full)
    folder = home / ".cache" / "applemusic-mcp-secure" / "exports"
    (file,) = folder.iterdir()
    assert str(home) not in out and "exports://" not in out
    assert file.name in out and server._is_export_name(file.name)
    assert file.stat().st_mode & 0o777 == 0o600
    assert folder.stat().st_mode & 0o777 == 0o700
    assert file.name in server.list_exports()
    text = server.read_export(file.name)
    assert "dropped" not in text
    if kind == "json":
        (row,) = json.loads(text)
        assert (row["name"], row["artist"]) == ("Hyperballad", "Björk")
    else:
        assert text.startswith(HEADER) and "Björk" in text


@pytest.mark.parametrize("kind", ["csv", "json"])
def test_rows_without_a_duration_are_exported(folder: Path, kind: str) -> None:
    server.format_output([{"id": "p.1", "name": "Mix", "track_count": 3}], "none", kind)
    (file,) = folder.iterdir()
    assert "Mix" in server.read_export(file.name)


def test_several_lists_in_one_second_do_not_collide(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "get_timestamp", lambda: "20250101_120000")
    songs = [{"rank": 1, "name": "S", "artist": "A", "id": "1", "plays": 3}]
    artists = [{"rank": 1, "name": "A", "id": "2", "plays": 3}]
    sections: dict[str, list[dict[str, Any]]] = {"songs": songs, "artists": artists}
    server._replay_output(
        "2025", {}, [], sections, {"songs": 1, "artists": 1}, 0, "none", "csv", False
    )
    files = sorted(file.name for file in folder.iterdir())
    assert len(files) == 2
    assert all("rank" in server.read_export(name) for name in files)


def test_an_existing_file_is_never_replaced(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "get_timestamp", lambda: "20250101_120000")
    monkeypatch.setattr(server.secrets, "token_hex", lambda size: "0123abcd")
    _put(folder, f"{GOOD}.csv", "mine")
    with pytest.raises(FileExistsError):
        server.format_output([dict(TRACK)], "none", "csv")
    assert (folder / f"{GOOD}.csv").read_text() == "mine"


@pytest.mark.parametrize(
    "name",
    [
        "cache.json",
        "audit_log.jsonl",
        "songs_20250101_120000.csv",
        "export_20250101_120000.csv",
        "export_20251301_120000_0123abcd.csv",
        f"{GOOD}.txt",
        f"../{GOOD}.csv",
        f"{GOOD}.csv\n",
        "..",
        "",
    ],
)
def test_another_name_is_not_an_export(folder: Path, name: str) -> None:
    if name and "/" not in name and name != "..":
        _put(folder, name, f"{HEADER}\nprivate,,,,,,,\n")
    assert server.read_export(name) == "Invalid path"
    assert server.list_exports() == "No exports found"


@pytest.mark.parametrize(
    ("suffix", "content"),
    [
        ("csv", "secret,name\nprivate,x\n"),
        ("csv", f"{HEADER}\nprivate\n"),
        ("csv", b"\xff\xfeprivate"),
        ("csv", ""),
        ("json", '[{"name": "private", "secret": 1}]'),
        ("json", '[{"name": "a", "name": "private"}]'),
        ("json", '[{"name": "private", "year": NaN}]'),
        ("json", '[{"name": "private", "year": 1e999}]'),
        ("json", '[{"name": ["private"]}]'),
        ("json", '{"name": "private"}'),
        ("json", "[" * 100_000),
    ],
)
def test_other_content_is_not_read_or_listed(
    folder: Path, suffix: str, content: str | bytes
) -> None:
    name = _put(folder, f"{GOOD}.{suffix}", content)
    assert server.read_export(name) == "Invalid export file"
    assert server.list_exports() == "No exports found"


def test_a_file_that_is_too_large_is_not_read(folder: Path) -> None:
    row = "private,,,,,,,\n"
    name = _put(folder, f"{GOOD}.csv", f"{HEADER}\n" + row * (1024 * 1024 // len(row) + 1))
    assert server.read_export(name) == "Invalid path"
    assert server.list_exports() == "No exports found"


def test_a_link_is_not_followed(folder: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.csv"
    outside.write_text(f"{HEADER}\nprivate,,,,,,,\n")
    (folder / f"{GOOD}.csv").symlink_to(outside)
    os.link(outside, folder / "export_20250101_120001_0123abcd.csv")
    for entry in folder.iterdir():
        assert server.read_export(entry.name) == "Invalid path"
    assert server.list_exports() == "No exports found"


def test_a_linked_folder_is_refused(home: Path, tmp_path: Path) -> None:  # noqa: F811
    outside = tmp_path / "outside"
    outside.mkdir()
    cache = home / ".cache" / "applemusic-mcp-secure"
    cache.mkdir(parents=True)
    (cache / "exports").symlink_to(outside)
    with pytest.raises(OSError):
        server.format_output([dict(TRACK)], "none", "csv")
    assert list(outside.iterdir()) == []


def test_reading_creates_nothing_and_old_exports_stay_put(home: Path) -> None:  # noqa: F811
    cache = home / ".cache" / "applemusic-mcp-secure"
    cache.mkdir(parents=True)
    old = cache / f"{GOOD}.csv"
    old.write_text(f"{HEADER}\nprivate,,,,,,,\n")
    assert server.list_exports() == "No exports found"
    assert server.read_export(old.name) == f"File not found: {old.name}"
    assert [entry.name for entry in cache.iterdir()] == [old.name]


def test_hidden_characters_go_when_read_back(folder: Path) -> None:
    name = _put(folder, f"{GOOD}.csv", f"{HEADER}\na\u202eb,,,,,,,\n")
    assert "\u202e" not in server.read_export(name)


@pytest.mark.parametrize("level", [None, "api"])
def test_no_level_offers_a_resource(
    level: str | None,
    folder: Path,
    production_level: Callable[..., capabilities.Level],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    production_level(level)
    monkeypatch.setattr(paths, "exports", lambda: pytest.fail("looked at the exports"))
    assert dict(policy.RESOURCES) == {}
    assert list(asyncio.run(server.mcp.list_resources())) == []
    assert list(asyncio.run(server.mcp.list_resource_templates())) == []
    for uri in ("exports://list", f"exports://{GOOD}.csv"):
        with pytest.raises(Exception):  # noqa: B017 - each SDK has its own class
            asyncio.run(_read(uri))
    json.loads(server._registered_tools["config"][0](action="info"))


async def _read(uri: str) -> None:
    """Read a resource to the end. SDK 1.x answers with a list."""
    for _ in await server.mcp.read_resource(uri):
        pass


def test_a_client_cannot_export(
    folder: Path,
    production_level: Callable[..., capabilities.Level],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    production_level("music")
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    call = server._registered_tools["playlist"][0]
    assert json.loads(call(action="list", export="csv"))["code"] == "denied"
    assert list(folder.iterdir()) == []
