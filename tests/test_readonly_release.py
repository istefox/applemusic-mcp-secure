"""Release checks of the read-only server, through its real entry point.

Each test starts the server as a client does, in a child process with doubles at its last
exits (see ``readonly_support``), and looks at everything that leaves it. The rules of one
control are tested in the module of that control, see docs/TESTING_AND_CI.md.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from typing import Any, Optional

import pytest

from . import conftest
from .readonly_support import (
    BOOTSTRAP,
    PRIVATE_KEY,
    REPOSITORY,
    SERVICE,
    SONG,
    TWIN_NAME,
    TWINS,
    WORDS,
    Server,
    count,
    markers,
    signing_key,
)
from .served import is_constant, rows
from .test_access_boundaries import CHANGES, READS

LOCAL = {"config", "library", "playback", "playlist"}
OFFERED: dict[Optional[str], set[str]] = {None: LOCAL, "api": LOCAL | {"catalog", "discover"}}

PUBLIC, OFFICIAL = "https://itunes.apple.com", "https://api.music.apple.com"
SEARCH = "/v1/catalog/us/search"


def _options(level: Optional[str]) -> list[str]:
    return ["--level", level] if level else []


def _assert_allowed(event: dict[str, Any]) -> None:
    """Hold one effect against the only targets that a read may have."""
    if event["channel"] == "music":
        assert event["program"] == "/usr/bin/osascript"
        assert event["options"] == ["-e"]
        assert event["applications"] == ["Music"]
        assert event["shell"] is False
        assert 0 < event["timeout"] <= 60
    elif event["channel"] == "http":
        assert event["method"] == "GET"
        assert (event["cookies"], event["personal"]) == (False, False)
        if event["origin"] == PUBLIC:
            assert (event["path"], event["signed"]) == ("/search", False)
        else:
            assert event["origin"] == OFFICIAL
            assert event["path"].startswith("/v1/") and "/me/" not in event["path"]
            assert event["signed"] is True
    else:
        # The one thing a read needs from the keychain is the key that signs a request.
        assert event == {
            "channel": "keychain",
            "operation": "get",
            "service": SERVICE,
            "account": PRIVATE_KEY,
        }


# ------------------------------------------------------------- a whole session


@pytest.mark.parametrize("level", [None, "api"])
def test_simulated_session(tmp_path: Path, level: Optional[str]) -> None:
    """Start, list, read, refuse, repeat, overlap, fail, recover, close."""
    with Server(tmp_path, *_options(level), seed=f"session {level}") as server:
        assert set(server.start()) == OFFERED[level]
        assert server.effects() == []  # listing the tools reaches nothing

        # Two playlists with one name: only the ID leads to the right one.
        listed = rows(server.call("playlist", action="list"))
        assert [(row["name"], row["id"]) for row in listed] == [(TWIN_NAME, key) for key in TWINS]
        for key, song in TWINS.items():
            before = len(server.effects())
            read = rows(server.call("playlist", action="tracks", playlist=key))
            assert [row["name"] for row in read] == [song]
            asked = [e["playlists"] for e in server.effects()[before:] if e["channel"] == "music"]
            assert [key] in asked and all(ids in ([], [key]) for ids in asked)

        before = len(server.effects())
        assert is_constant(server.call("playlist", action="delete", playlist=key), "denied")
        exported = server.call("playlist", action="tracks", playlist=key, export="csv")
        assert is_constant(exported, "denied")
        assert server.effects()[before:] == []

        # The server has both requests before it answers either, then the same ones again.
        pair = [("playlist", {"action": "tracks", "playlist": key}) for key in TWINS]
        requests = server.ask_together(*pair)
        together = server.texts(requests)
        assert server.were_pending_together(requests)
        assert [rows(text)[0]["name"] for text in together] == [*TWINS.values()]
        assert server.call_all(*pair) == together
        assert [server.call(tool, **sent) for tool, sent in pair] == together

        # A bad request between two good ones changes neither.
        mixed = server.call_all(pair[0], ("playlist", {"action": "tracks"}), pair[1])
        assert [mixed[0], mixed[2]] == together
        assert is_constant(mixed[1], "invalid_request", "unavailable")

        for word in ("refuse", "stall"):
            failed = server.call("library", action="search", query=word)
            assert is_constant(failed, "upstream_error", "unavailable")
            again = rows(server.call("library", action="search", query="anything"))
            assert [row["name"] for row in again] == [SONG]

        if level == "api":
            _read_the_catalog(server)
        assert server.close() == 0

    for event in server.effects():
        _assert_allowed(event)
    used = {event["channel"] for event in server.effects()}
    assert used == ({"music", "http", "keychain"} if level else {"music"})
    # Also with two requests under way, and with failures between them.
    assert {channel: kinds for channel, kinds in server.found().items() if kinds} == {}


def _targets(events: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Return the target of every search, sorted, with each one as often as it was asked.

    MCP 2 runs the tools of one session in threads, so two requests under way at the same
    time may leave in either order. How many leave, and where they go, stays exact.
    """
    return sorted((e["origin"], e["path"], e["query"]["term"]) for e in events)


def _read_the_catalog(server: Server) -> None:
    before = len(server.effects())
    terms = ["pair one", "pair two"]
    pair = [("catalog", {"action": "search", "query": term}) for term in terms]
    requests = server.ask_together(*pair)
    together = server.texts(requests)
    assert server.were_pending_together(requests)
    assert [rows(text)[0]["name"] for text in together] == [f"Answer to {t}" for t in terms]
    sent = [e for e in server.effects()[before:] if e["channel"] == "http"]
    assert _targets(sent) == [(OFFICIAL, SEARCH, term) for term in terms]

    failed = server.call("catalog", action="search", query="fail")
    assert is_constant(failed, "upstream_error", "unavailable")
    before = len(server.effects())
    song = rows(server.call("catalog", action="song_details", song_id="7"))
    assert "Song 7" in json.dumps(song)
    sent = [e for e in server.effects()[before:] if e["channel"] == "http"]
    assert [(e["origin"], e["path"]) for e in sent] == [(OFFICIAL, "/v1/catalog/us/songs/7")]


_ONE, _TWO = (
    {"origin": OFFICIAL, "path": SEARCH, "query": {"term": term}} for term in ("one", "two")
)


@pytest.mark.parametrize(
    "events, same",
    [
        ([_ONE, _TWO], True),
        ([_TWO, _ONE], True),
        ([_ONE], False),
        ([_ONE, _ONE], False),
        ([_ONE, _TWO, _TWO], False),
        ([_ONE, _TWO | {"query": {"term": "three"}}], False),
        ([_ONE, _TWO | {"path": "/v1/catalog/us/songs/7"}], False),
        ([_ONE, _TWO | {"origin": PUBLIC}], False),
    ],
    ids=["asked", "reversed", "missing", "replaced", "twice", "term", "path", "origin"],
)
def test_only_the_order_of_two_searches_is_free(events: list[dict[str, Any]], same: bool) -> None:
    wanted = [(OFFICIAL, SEARCH, term) for term in ("one", "two")]
    assert (_targets(events) == wanted) is same


def test_requests_one_after_the_other_are_not_pending_together(tmp_path: Path) -> None:
    """The check that a session passes with two requests at once has to fail here."""
    with Server(tmp_path) as server:
        server.start()
        requests = []
        for key, song in TWINS.items():
            [request] = server.ask_together(("playlist", {"action": "tracks", "playlist": key}))
            assert rows(server.texts([request])[0])[0]["name"] == song
            requests.append(request)
        assert len(requests) == 2 and not server.were_pending_together(requests)


def test_two_sessions_at_work_together_do_not_mix(tmp_path: Path) -> None:
    """Two clients of one user, each with a server, and one home for both.

    MCP 1 runs the tools of one session in turn, so with it two of them can only be at work at
    the same time in two sessions. Each is held in the middle of a read until both are there.
    """
    level = ("--level", "api")
    with (
        Server(tmp_path, *level, seed="first") as first,
        Server(tmp_path, *level, seed="second", song="Winter Trains") as second,
    ):
        servers = (first, second)
        for server in servers:
            server.start()
        for tool in ("library", "catalog"):
            search = (tool, {"action": "search", "query": "anything"})
            asked = [server.ask_and_hold(search) for server in servers]
            # Both are inside now. The one that came last goes on first.
            for server, requests in reversed(list(zip(servers, asked))):
                server.go()
                [text] = server.texts(requests)
                assert [row["name"] for row in rows(text)] == [server.plain["title"]]
        for word, tool in (("refuse", "library"), ("fail", "catalog")):
            search = (tool, {"action": "search", "query": word})
            asked = [server.ask_and_hold(search) for server in servers]
            for server, requests in zip(servers, asked):
                server.go()
                [text] = server.texts(requests)
                assert is_constant(text, "upstream_error", "unavailable")
    assert not set(first.markers.values()) & set(second.markers.values())
    for server, other in (servers, servers[::-1]):
        assert {channel: kinds for channel, kinds in server.found().items() if kinds} == {}
        assert server.plain["title"] != other.plain["title"]
        foreign = other.markers | {"title": other.plain["title"]}
        assert count(server.stdout + server.stderr, foreign) == {}
        assert count(b"".join(server.files().values()), other.markers) == {}


@pytest.mark.parametrize("level", [None, "api"])
def test_every_change_is_refused_by_the_running_server(
    tmp_path: Path, level: Optional[str]
) -> None:
    with Server(tmp_path, *_options(level)) as server:
        server.start()
        # The first read makes the folders of the server.
        rows(server.call("playlist", action="list"))
        effects, files = server.effects(), server.files()
        for tool, sent in CHANGES:
            [request] = server.send(("tools/call", {"name": tool, "arguments": sent}))
            answer = server.receive(request)["result"]
            text = answer["content"][0]["text"]
            if tool in OFFERED[level]:
                assert is_constant(text, "denied"), (tool, sent)
            else:
                assert answer["isError"] is True and is_constant(text, "invalid_request")
        assert server.effects() == effects
        assert server.files() == files
        assert len(rows(server.call("playlist", action="list"))) == len(TWINS)
        assert server.close() == 0
    # The process is gone, so no late effect of a refused change can follow. All there is
    # came from the two lists.
    assert server.effects() == effects * 2


def test_a_late_effect_is_waited_for(tmp_path: Path) -> None:
    """An effect that comes after the answer counts for a check that wants to see none."""
    with Server(tmp_path, probe="late") as server:
        server.say("nothing special")
        server.receive(1)
        assert [event["channel"] for event in server.seen("music")] == ["music"]


@pytest.mark.parametrize(
    "level,store,expected",
    [(None, "ready", set()), ("api", "ready", {OFFICIAL}), ("api", "empty", {PUBLIC})],
)
def test_every_read_stays_on_the_allowed_targets(
    tmp_path: Path, level: Optional[str], store: str, expected: set[str]
) -> None:
    """The public search is for a Mac without a key, the catalog for one that has it."""
    calls = [call for call in READS if call[0] in OFFERED[level]]
    with Server(tmp_path, *_options(level), store=store) as server:
        server.start()
        for tool, sent in calls:
            assert "denied" != json.loads(server.call(tool, **sent))["code"], (tool, sent)
        effects = server.effects()
        for event in effects:
            _assert_allowed(event)
        origins = {event["origin"] for event in effects if event["channel"] == "http"}
        assert origins == expected


# --------------------------------------------------------------- what comes out


# The private cache of the titles that were looked up. It is written under a passing name in the
# same folder, which then becomes the name of the cache.
CACHE_FOLDER = "home/.cache/applemusic-mcp-secure"
CACHE = f"{CACHE_FOLDER}/cache.json"


def _read_everything(server: Server) -> dict[str, list[str]]:
    """Use each kind of read, also with failures, and return the names of the songs found."""
    server.start()
    names = {}
    for tool, sent in (
        ("config", {"action": "status"}),
        ("playlist", {"action": "list"}),
        ("playback", {"action": "now_playing"}),
        ("library", {"action": "search", "query": WORDS}),
        ("library", {"action": "search", "query": f"refuse {WORDS}"}),
        ("catalog", {"action": "search", "query": WORDS}),
        ("catalog", {"action": "search", "query": f"fail {WORDS}"}),
        ("catalog", {"action": "song_details", "song_id": "7"}),
        ("playlist", {"action": "create", "name": WORDS}),
        ("config", {"action": "audit-log"}),
    ):
        text = server.call(tool, **sent)
        if sent.get("query") == WORDS:
            names[tool] = [row["name"] for row in rows(text)]
    signed = [event for event in server.effects() if event.get("signed")]
    assert signed  # so there was a key, and a token made from it
    return names


def _assert_only_in_the_cache(server: Server, kind: str, text: str) -> None:
    """Find a text in the cache and in the file that became the cache, and in no other file."""
    files = server.files()
    assert [name for name, content in files.items() if text.encode() in content] == [CACHE]
    passing = {path for path, kinds in server.written().items() if kind in kinds}
    assert passing
    for path in passing:
        pattern = re.escape(CACHE_FOLDER) + r"/\.cache\.json\.\d+\.[0-9a-f]{8}\.tmp"
        assert re.fullmatch(pattern, path)
        assert [new for old, new in server.renamed() if old == path] == [CACHE]
    assert not passing & set(files)


def test_no_secret_comes_out_of_a_session(tmp_path: Path) -> None:
    """The server signs requests and meets failures full of detail. None of it shows."""
    with Server(tmp_path, "--level", "api") as server:
        names = _read_everything(server)
    assert {channel: kinds for channel, kinds in server.found().items() if kinds} == {}
    # Every channel had something to search, so none is clean because nobody looked.
    assert server.stdout and all(server.looks().values()), server.looks()
    assert server.files()

    # The plain data of the reads is where it has to be, by value and by target.
    assert names == {"library": [SONG], "catalog": [SONG]}
    terms = [e["query"]["term"] for e in server.effects() if "term" in e.get("query", {})]
    assert terms == [WORDS, f"fail {WORDS}"]
    assert {channel: set(kinds) for channel, kinds in server.found_plain().items()} == {
        "answers": {"title"},
        "diagnostics": set(),
        "files": {"title"},
        "file names": set(),
        "written files": {"title"},
        "used names": set(),
        "arguments": set(),
        "environment": set(),
        "scripts": {"query"},
        "addresses": {"query"},
    }
    _assert_only_in_the_cache(server, "title", SONG)


def test_a_marker_that_gets_into_a_read_is_found(tmp_path: Path) -> None:
    """The same session with a marker in place of the song. The search above has to see it.

    No title and no path is left out of the search: the marker shows in the answers, in the
    cache and in the file that became the cache.
    """
    with Server(tmp_path, "--level", "api", leak=True) as server:
        names = _read_everything(server)
    marker = server.markers["detail"]
    assert names == {"library": [marker], "catalog": [marker]}
    found = {channel: set(kinds) for channel, kinds in server.found().items() if kinds}
    assert found == {channel: {"detail"} for channel in ("answers", "files", "written files")}
    _assert_only_in_the_cache(server, "detail", marker)


@pytest.mark.parametrize(
    "rating, shown, kept",
    [("clean", "no", {"7": "No"}), (None, "unknown", None)],
    ids=["rated", "unrated"],
)
def test_only_a_song_with_a_rating_goes_into_the_cache(
    tmp_path: Path, rating: str | None, shown: str, kept: dict[str, str] | None
) -> None:
    """The same song in two sessions, each with a home of its own.

    Without a rating the server says so and keeps nothing. The sessions above need the
    rating, or the cache would be a channel with nothing in it.
    """
    with Server(tmp_path, "--level", "api", rating=rating) as server:
        names = _read_everything(server)
        [song] = rows(server.call("catalog", action="search", query=WORDS))
    assert names == {"library": [SONG], "catalog": [SONG]}
    assert (song["id"], song["name"], song["explicit"]) == ("7", SONG, shown)
    assert {channel: kinds for channel, kinds in server.found().items() if kinds} == {}
    if kept is None:
        assert CACHE not in server.files()
        assert CACHE not in [new for _, new in server.renamed()]
        assert not server.found_plain()["files"] and not server.found_plain()["written files"]
    else:
        tracks = json.loads(server.files()[CACHE])["tracks"]
        assert {key: track["explicit"] for key, track in tracks.items()} == kept
        _assert_only_in_the_cache(server, "title", SONG)


# How a sample gets out, and where the search has to find it.
SAMPLES: dict[str, set[str]] = {
    "answers": {"answers"},
    "diagnostics": {"diagnostics"},
    "environment": {"environment"},
    "files": {"files", "written files"},
    "file names": {"file names", "used names"},
    "folder names": {"used names"},
    # None of these is there any more when the process has ended.
    "removed": {"written files"},
    "replaced": {"written files"},
    "written again": {"written files"},
    "cut": {"written files"},
    "overwritten": {"written files"},
    "overwritten below": {"written files"},
}


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("sample", SAMPLES)
def test_the_search_sees_each_channel(tmp_path: Path, sample: str, marked: bool) -> None:
    """A sample with a marker is found, and only where it went. A clean one is not."""
    text = markers("seed")["detail"] if marked else "nothing special"
    environment = {"SAMPLE": text} if sample == "environment" else {}
    with Server(tmp_path, environment=environment, probe=sample) as server:
        server.say(text)
        assert server.close() == 0
    found = {channel: set(kinds) for channel, kinds in server.found().items() if kinds}
    assert found == ({channel: {"detail"} for channel in SAMPLES[sample]} if marked else {})
    # Nothing was sent, so these two do not count as searched.
    assert server.looks()["scripts"] == server.looks()["addresses"] == 0


def test_each_writing_is_read_back(tmp_path: Path) -> None:
    """The same file three times: three openings, and looks at what each one wrote."""
    text = markers("seed")["detail"]
    with Server(tmp_path, probe="written again") as server:
        server.say(text)
        assert server.close() == 0
    openings = [event["opening"] for event in server.events if event["channel"] == "opened"]
    looks: dict[int, set[str]] = {}
    for event in server.events:
        if event["channel"] == "written files":
            looks.setdefault(event["opening"], set()).update(event["found"])
    assert openings == [1, 2, 3]
    assert looks == {1: set(), 2: {"detail"}, 3: set()}
    assert server.written() == {"tmp/sample": {"detail"}}


def test_a_writing_that_nobody_read_back_is_no_clean_channel(tmp_path: Path) -> None:
    with Server(tmp_path, probe="unread") as server:
        server.say("nothing special")
        assert server.close() == 0
    with pytest.raises(AssertionError, match="nobody read back"):
        server.found()


@pytest.mark.parametrize("lost", ["ended", "written files"])
def test_a_missing_report_is_no_clean_channel(tmp_path: Path, lost: str) -> None:
    with Server(tmp_path, probe="removed") as server:
        server.say("nothing special")
        assert server.close() == 0
    assert not any(server.found().values())
    server.events = [event for event in server.events if event["channel"] != lost]
    with pytest.raises(AssertionError, match="report to the end|no look at its content"):
        server.found()


@pytest.mark.parametrize("marked", [True, False])
def test_the_search_sees_the_arguments(tmp_path: Path, marked: bool) -> None:
    text = markers("seed")["detail"] if marked else "nothing special"
    with Server(tmp_path, text, probe="arguments") as server:
        server.say("")
        assert server.close() == 0
    found = {name: kinds for name, kinds in server.found().items() if kinds}
    assert found == ({"arguments": {"detail": 1}} if marked else {})


def test_the_search_knows_each_kind_of_marker() -> None:
    wanted = markers("seed")
    assert count(b"nothing special", wanted) == {}
    for kind, text in wanted.items():
        assert count(f"a {text} b".encode(), wanted) == {kind: 1}
        assert count(text.encode().hex().encode(), wanted) == {kind: 1}
        assert count(base64.b64encode(text.encode()), wanted) == {kind: 1}
    assert count(signing_key("seed").encode(), wanted) == {"key": 1}
    # The server makes the token, so only its shape is known. This one says nothing.
    head = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    assert count(f"{head}.{'A' * 12}.x".encode(), wanted) == {"token": 1}
    assert markers("other") != wanted


def test_plain_data_is_no_marker() -> None:
    """The song and the words are the same in every run. No marker comes from them."""
    plain = {"title": SONG, "query": WORDS}
    for seed in ("seed", "other"):
        for kind, text in plain.items():
            assert count(text.encode(), markers(seed)) == {}
            assert not any(text in marker for marker in markers(seed).values())
            # Counted apart, and found in the same way.
            assert count(text.encode(), plain) == {kind: 1}
        assert not set(plain) & {"token", *markers(seed)}


@pytest.mark.parametrize("exit_", ["program", "lookup", "connection", "listener", "keychain"])
def test_the_child_can_reach_nothing_real(tmp_path: Path, exit_: str) -> None:
    with Server(tmp_path, exit=exit_) as server:
        assert server.close() != 0
    assert f"no {exit_} in this test" in server.stderr.decode()
    assert [e for e in server.events if e["channel"] == "refused"] == [
        {"channel": "refused", "exit": exit_}
    ]


@pytest.mark.skipif(
    not hasattr(socket.socket, "sendmsg"), reason="this platform has no socket.sendmsg"
)
def test_the_child_can_send_no_message(tmp_path: Path) -> None:
    """``sendmsg`` needs no ``connect`` before it, so it is refused as a connection too."""
    with Server(tmp_path, exit="message") as server:
        assert server.close() != 0
    errors = server.stderr.decode()
    assert "no connection in this test" in errors
    assert "the message was sent" not in errors
    assert [e for e in server.events if e["channel"] == "refused"] == [
        {"channel": "refused", "exit": "connection"}
    ]


@pytest.mark.parametrize("level", [None, "api"])
def test_only_the_known_events_come_before_the_server(tmp_path: Path, level: Optional[str]) -> None:
    with Server(tmp_path, *_options(level)) as server:
        server.start()
        assert server.bootstrap() == BOOTSTRAP == [{"channel": "refused", "exit": "listener"}]
        assert server.effects() == []


@pytest.mark.parametrize("early", ["program", "lookup", "connection", "listener", "keychain"])
def test_an_unexpected_event_before_the_server_is_an_error(tmp_path: Path, early: str) -> None:
    """The server works all the same, so nothing but the report can tell.

    A second event of the known kind is one too many as well.
    """
    with Server(tmp_path, early=early) as server:
        with pytest.raises(AssertionError, match="unexpected events before the server"):
            server.start()
        assert server.offered == OFFERED[None]
        with pytest.raises(AssertionError, match="unexpected events before the server"):
            server.effects()
        assert server.bootstrap() == [{"channel": "refused", "exit": early}, *BOOTSTRAP]


def test_this_suite_starts_no_script() -> None:
    """The guard of the tests that run in this process. The path leads to no program."""
    with pytest.raises(pytest.fail.Exception, match="Blocked real AppleScript"):
        subprocess.run(["/nowhere/osascript"], check=False)


def test_this_suite_opens_no_outside_connection() -> None:
    """The address is one of those kept for documentation, which no host has."""
    with socket.socket() as opened:
        opened.settimeout(1)
        with pytest.raises(RuntimeError, match="Blocked a real network connection"):
            opened.connect(("192.0.2.1", 443))


# --------------------------------------------------------------- the keychain


@pytest.mark.parametrize(
    "store", ["empty", "locked", "unknown", "denied", "expired", "damaged", "other"]
)
def test_an_unusable_keychain_stops_the_signed_read_only(tmp_path: Path, store: str) -> None:
    """No other source is tried, nothing is sent, and the read works again afterwards."""
    with Server(tmp_path, "--level", "api", store=store) as server:
        server.start()
        song = {"action": "song_details", "song_id": "7"}
        assert is_constant(server.call("catalog", **song), "unavailable")
        assert [e for e in server.effects() if e["channel"] == "http"] == []
        for event in server.effects():
            _assert_allowed(event)
        # Music.app needs no credential. The double takes this word as the repair.
        rows(server.call("library", action="search", query="repair"))
        rows(server.call("catalog", **song))
        sent = [e for e in server.effects() if e["channel"] == "http"]
        assert [(e["path"], e["signed"]) for e in sent] == [("/v1/catalog/us/songs/7", True)]
    assert {channel: kinds for channel, kinds in server.found().items() if kinds} == {}


# ------------------------------------------------------------- against the start

BASELINE = json.loads((REPOSITORY / "docs" / "baseline" / "tool-inventory.json").read_text())

# The level that each recorded setting gives now, or None where the server must not start.
# ADR 0005 made "music" the default, turned "web" and "full" into "api" and took UI control
# away. The queue tool only changes things, so no level offers it (ADR 0002).
SETTINGS: dict[str, Optional[str]] = {
    "(no level)": "music",
    "--level music": "music",
    "--level api": "api",
    "--level web": "api",
    "--level full": "api",
    "--level music --allow-ui": None,
    "--level api --allow-ui": None,
}

_SHORTER = {"default": 25, "title": "Limit", "type": "integer"}
_ON_REQUEST = {"default": False, "title": "Include Listening Dates", "type": "boolean"}

# The only options that changed, with None for one that is gone. Lists are shorter unless
# the client asks for more, listening dates are sent on request (docs/usage.md), and what
# "confirm" was for, signing out and resetting, belongs to the command line (CHANGELOG.md).
CHANGED: dict[str, dict[str, Any]] = {
    "playlist": {"limit": _SHORTER},
    "discover": {"limit": _SHORTER},
    "library": {"include_listening_dates": _ON_REQUEST},
    "config": {"confirm": None},
}


# From this release on, the MCP library no longer sends the titles that it made up itself.
UNTITLED = (2, 4)


def _as_sent(option: str, schema: dict[str, Any], library: str) -> dict[str, Any]:
    """Return the recorded schema of one option as this release of the MCP library sends it.

    The start was recorded with a release that adds a title made from the name of the option.
    Only that one goes: a title in words of our own, or any other key, has to stay.

    Args:
        option: The name of the option.
        schema: What was recorded for it.
        library: The version of the MCP library, such as ``2.4.1``.

    Returns:
        The schema to expect, equal in every key.
    """
    major, minor = library.split(".")[:2]
    made_up = option.replace("_", " ").title()
    if (int(major), int(minor)) < UNTITLED or schema.get("title") != made_up:
        return schema
    return {key: value for key, value in schema.items() if key != "title"}


@pytest.mark.parametrize("library, titled", [("1.30.0", True), ("2.3.0", True), ("2.4.1", False)])
def test_only_a_made_up_title_depends_on_the_library(library: str, titled: bool) -> None:
    made_up = {"default": "", "title": "New Name", "type": "string"}
    plain = {"default": "", "type": "string"}
    own = made_up | {"title": "What to call it"}
    assert _as_sent("new_name", made_up, library) == (made_up if titled else plain)
    assert _as_sent("new_name", own, library) == own
    assert _as_sent("new_name", plain, library) == plain


def test_every_recorded_setting_is_compared() -> None:
    assert set(SETTINGS) == set(BASELINE["configurations"])


@pytest.mark.parametrize("setting", SETTINGS)
def test_offered_tools_against_the_recorded_ones(tmp_path: Path, setting: str) -> None:
    level = SETTINGS[setting]
    arguments = [] if setting == "(no level)" else setting.split()
    with Server(tmp_path, *arguments) as server:
        if level is None:
            assert server.close() == 2
            assert server.stdout == b"" and server.effects() == []
            return
        tools = server.start()
    recorded = BASELINE["configurations"][setting]
    assert set(tools) == set(recorded) & OFFERED["api" if level == "api" else None]
    for name, tool in tools.items():
        before = BASELINE["definitions"][name][recorded[name]]
        expected = before["inputSchema"]["properties"] | CHANGED.get(name, {})
        assert tool["inputSchema"]["properties"] == {
            option: _as_sent(option, schema, version("mcp"))
            for option, schema in expected.items()
            if schema is not None
        }
        assert tool["inputSchema"].get("required") == before["inputSchema"].get("required")
        # Every tool only reads now, and says so.
        assert {k: v for k, v in tool["annotations"].items() if k.endswith("Hint")} == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": True,
        }


def test_each_worker_has_a_home_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two workers inherit one environment. A shared home would mix their files."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    shared = {"APPLEMUSIC_MCP_HOME": "/chosen/by/hand"}
    homes = [
        conftest.state_home(shared | {"PYTEST_XDIST_WORKER": worker})
        for worker in ("gw0", "gw1", "gw1")
    ]
    assert len({*homes, shared["APPLEMUSIC_MCP_HOME"]}) == 4
    assert all(Path(home).is_dir() for home in homes)
    assert conftest.state_home(shared) == shared["APPLEMUSIC_MCP_HOME"]
    if worker := os.environ.get("PYTEST_XDIST_WORKER"):  # and in this very run
        assert Path(os.environ["APPLEMUSIC_MCP_HOME"]).name.startswith(f"amc-test-home-{worker}-")


# Runs in each worker of a run of its own. A worker leaves its name in the home that the
# application uses, waits for the other one, and reports what is in that home.
WORKER = """
import json, os, time
from pathlib import Path
from applemusic_mcp import paths

def test_home():
    reports, worker = Path(os.environ["AM009_REPORTS"]), os.environ["PYTEST_XDIST_WORKER"]
    home = paths.config_dir()
    home.mkdir(parents=True, exist_ok=True)
    (home / worker).write_text(worker)
    (reports / f"{worker}.ready").touch()
    end = time.monotonic() + 30
    while len(list(reports.glob("*.ready"))) < 2:
        assert time.monotonic() < end, "the other worker did not come"
        time.sleep(0.01)
    names = sorted(path.name for path in home.iterdir())
    base = os.environ["APPLEMUSIC_MCP_HOME"]
    (reports / f"{worker}.json").write_text(json.dumps([base, str(home), names]))
"""


def test_two_workers_use_two_homes(tmp_path: Path) -> None:
    """Both workers of a real parallel run inherit one home. Only the shipped conftest helps."""
    pytest.importorskip("xdist")
    for name in ("reports", "inherited", "tmp"):
        (tmp_path / name).mkdir()
    (tmp_path / "test_worker.py").write_text(WORKER)
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p", "no:cacheprovider"]
        # Every worker runs the whole of it, so both have to report.
        + ["--dist", "each", "--tx", "2*popen", f"--rootdir={tmp_path}"]
        + [str(tmp_path / "test_worker.py")],
        env=kept
        | {
            "APPLEMUSIC_MCP_HOME": str(tmp_path / "inherited"),
            "AM009_REPORTS": str(tmp_path / "reports"),
            "TMPDIR": str(tmp_path / "tmp"),
        },
        cwd=REPOSITORY,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    reports = {
        path.stem: json.loads(path.read_text()) for path in (tmp_path / "reports").glob("*.json")
    }
    assert set(reports) == {"gw0", "gw1"}
    for worker, (base, home, names) in reports.items():
        assert names == [worker]  # not the name that the other one left
        assert Path(base).name.startswith(f"amc-test-home-{worker}-")
        assert Path(home).is_relative_to(base)
    assert reports["gw0"][0] != reports["gw1"][0]
    assert list((tmp_path / "inherited").iterdir()) == []


def test_reverse_order_keeps_every_test(monkeypatch: pytest.MonkeyPatch) -> None:
    items = ["first", "second", "third"]
    monkeypatch.delenv("AM009_REVERSE", raising=False)
    conftest.pytest_collection_modifyitems(items)
    assert items == ["first", "second", "third"]
    monkeypatch.setenv("AM009_REVERSE", "1")
    conftest.pytest_collection_modifyitems(items)
    assert items == ["third", "second", "first"]
