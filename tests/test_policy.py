"""Tests for the read-only policy: the table, the check, and what clients see.

Three layers. The table is compared with the dispatchers in the source, so an
action nobody classified fails here. The check is run in this process with
sentinels on process launch, HTTP and files. The real server is started over MCP
stdio with stand-ins for ``osascript`` and the network that record any use.
What may be reached at each level is in test_access_boundaries.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Optional

import pytest
import requests
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from applemusic_mcp import capabilities, destructive, policy, safe_output, server
from applemusic_mcp.policy import Access

from .fake_keychain import FakeKeychain, sign_in
from .served import answer as served_answer
from .served import is_constant, refusal, rows

SERVER_SOURCE = Path(server.__file__).read_text(encoding="utf-8")

# Every level setting that starts a server, with the value of APPLEMUSIC_ALLOW_UI. A
# value that asks for UI control stops the server: test_capabilities covers those.
LEVELS: list[tuple[str, str]] = [
    ("", ""),
    ("music", ""),
    ("music", "0"),
    ("api", ""),
    ("api", "0"),
    ("web", ""),
    ("full", ""),
]


# -- the table and the dispatchers --------------------------------------------


def _function(source: str, name: str) -> ast.FunctionDef:
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} is not in the source")


# Uses of an action variable that are not a branch: it is passed on, logged, or
# cut into the sub-action and its target. Anything else has to be looked at.
NOT_A_BRANCH = {
    "'status' if action in ('auth-status', 'auth_status', 'status') else action",
    "_rate_artist(action, artist)",
    "_rate_song_api(catalog_id, action)",
    "_rate_song_api(song.get('id'), action)",
    "sub.lower",
    "sub[7:]",
}


def _compared(source: str, function: str, variable: str) -> set[str]:
    """Return the strings ``variable`` is compared with inside ``function``.

    Fails when the variable is used in a way this can't read, so a dispatcher
    can't grow a branch that the coverage test silently misses.
    """
    node = _function(source, function)
    found: set[str] = set()
    understood: set[int] = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Compare) and _is_name(item.left, variable):
            assert len(item.ops) == 1 and isinstance(
                item.ops[0], (ast.Eq, ast.In, ast.NotIn)
            ), f"{function}: unreadable comparison on line {item.lineno}"
            value = ast.literal_eval(item.comparators[0])
            found |= {value} if isinstance(value, str) else set(value)
            understood.add(id(item.left))
        elif isinstance(item, ast.FormattedValue):  # error messages
            understood |= {id(n) for n in ast.walk(item)}
        elif isinstance(item, ast.Assign) and _is_name(item.targets[0], variable):
            understood |= {id(n) for n in ast.walk(item)}  # normalization
        elif isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute):
            if item.func.attr == "startswith" and _is_name(item.func.value, variable):
                found.add(ast.literal_eval(item.args[0]).strip())
                understood.add(id(item.func.value))
    unread = [
        n.lineno
        for parent in ast.walk(node)
        for n in ast.iter_child_nodes(parent)
        if isinstance(n, ast.Name)
        and n.id == variable
        and isinstance(n.ctx, ast.Load)
        and id(n) not in understood
        and ast.unparse(parent) not in NOT_A_BRANCH
        and not isinstance(parent, ast.Dict)  # an audit log entry
    ]
    assert not unread, f"{function}: '{variable}' is used in a new way on lines {unread}"
    return found


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _registered_in_source(source: str) -> set[str]:
    return {
        node.name
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(d, ast.Call) and _is_name(d.func, "_tool") for d in node.decorator_list)
    }


def test_every_tool_is_in_the_table() -> None:
    assert _registered_in_source(SERVER_SOURCE) == set(policy.TOOLS)
    assert set(server._registered_tools) == set(policy.TOOLS)


@pytest.mark.parametrize("tool", sorted(policy.TOOLS))
def test_every_action_is_classified(tool: str) -> None:
    # Equal in both directions: no action without a row, no row without an action.
    assert _compared(SERVER_SOURCE, tool, "action") == set(policy.TOOLS[tool])


@pytest.mark.parametrize(
    "action,function,variable",
    [
        ("replay", "library", "sub"),
        ("snapshot", "library", "sub_lower"),
        ("rate", "_library_rate", "action"),
    ],
)
def test_every_sub_action_is_classified(action: str, function: str, variable: str) -> None:
    rule = policy.TOOLS["library"][action]
    assert rule.sub is not None
    assert _compared(SERVER_SOURCE, function, variable) == set(rule.sub.values)


def test_an_unclassified_action_is_noticed() -> None:
    # Proof that the two tests above can fail.
    changed = SERVER_SOURCE.replace(
        '    elif action == "now_playing":',
        '    elif action == "eject":\n        return ""\n    elif action == "now_playing":',
    )
    assert changed != SERVER_SOURCE
    assert _compared(changed, "playback", "action") - set(policy.TOOLS["playback"]) == {"eject"}


def test_there_is_no_resource() -> None:
    declared = {
        d.args[0].value
        for node in ast.parse(SERVER_SOURCE).body
        if isinstance(node, ast.FunctionDef)
        for d in node.decorator_list
        if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "resource"
    }
    assert declared == set(policy.RESOURCES) == set()


def test_tools_are_registered_only_through_the_check() -> None:
    uses = [
        node.lineno
        for node in ast.walk(ast.parse(SERVER_SOURCE))
        if isinstance(node, ast.Attribute) and node.attr == "tool" and _is_name(node.value, "mcp")
    ]
    assert len(uses) == 1  # inside _tool


# The approved classification, written out so that changing the table alone fails.
APPROVED_READS = {
    "playlist": {"list", "tracks", "search", "folders", "tree", "path"},
    "library": {
        *("search", "recently_played", "recently_added", "browse", "favorites", "loved"),
        *("replay", "rate", "snapshot"),
    },
    "playback": {"now_playing"},
    "queue": {"list", "show", "up_next"},
    "config": {"info", "list-storefronts", "audit-log", "auth-status", "auth_status", "status"},
}


def test_approved_classification() -> None:
    for tool, rules in policy.TOOLS.items():
        reads = {name for name, rule in rules.items() if rule.access is Access.READ}
        assert reads == APPROVED_READS.get(tool, set(rules)), tool  # catalog, discover: all
    forbidden = {
        (t, a) for t, r in policy.TOOLS.items() for a in r if r[a].access is Access.FORBIDDEN
    }
    assert forbidden == {("config", a) for a in ("signin", "login", "logout", "reset")}
    subs = {
        action: {n for n, a in rule.sub.values.items() if a is Access.READ}
        for action, rule in policy.TOOLS["library"].items()
        if rule.sub is not None
    }
    assert subs == {"replay": {"recap"}, "rate": {"get"}, "snapshot": {"list", "history"}}


# -- the check ----------------------------------------------------------------


def _reads() -> list[tuple[str, dict[str, Any]]]:
    calls = []
    for tool, rules in policy.TOOLS.items():
        for action, rule in rules.items():
            if rule.access is not Access.READ:
                continue
            if rule.sub is None:
                calls.append((tool, {"action": action}))
                continue
            for name, access in rule.sub.values.items():
                if access is Access.READ:
                    calls.append((tool, {"action": action, rule.sub.parameter: name}))
    return calls


def _refused() -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for tool, rules in policy.TOOLS.items():
        for action, rule in rules.items():
            if rule.access is not Access.READ:
                calls.append((tool, {"action": action}))
            elif rule.sub is not None:
                calls += [
                    (tool, {"action": action, rule.sub.parameter: name})
                    for name, access in rule.sub.values.items()
                    if access is not Access.READ
                ]
        calls += [(tool, {"action": a}) for a in ("", "eject", "list; delete", "del\nete")]
    calls += [
        ("library", {"action": "rate"}),  # no sub-action given
        ("library", {"action": "rate", "rate_action": "gett"}),
        ("library", {"action": "snapshot"}),  # would save a first baseline
        ("library", {"action": "snapshot", "query": "yesterday"}),
        ("library", {"action": "snapshot", "query": "list all"}),
        ("library", {"action": "snapshot", "query": "delete a.json"}),
        ("library", {"action": "replay", "replay_action": "save"}),
        ("library", {"action": "search", "query": "x", "export": "csv"}),
        ("library", {"action": "favorites", "export": "JSON"}),
        ("catalog", {"action": "search", "query": "x", "export": "json"}),
        ("playlist", {"action": "tracks", "playlist": "x", "export": "csv"}),
        ("playlist", {"action": "tracks", "playlist": "x", "auto_add": True}),
        ("playlist", {"action": "tracks", "playlist": "x", "replace": "y"}),
        ("playlist", {"action": "tracks", "playlist": "x", "in_place": True}),
        ("playlist", {"action": "add", "playlist": "x", "track": "y", "dry_run": True}),
        ("playlist", {"action": "sort", "playlist": "x", "sort_by": "name", "dry_run": True}),
        ("playback", {"action": "now_playing", "add_to_library": True}),
        ("playback", {"action": " PLAY "}),
        ("playlist", {"action": "Create-Folder", "name": "x"}),
        ("config", {"action": " Set_Pref ", "preference": "auto_add", "value": True}),
        ("config", {"action": "CLEAR_TRACKS"}),
    ]
    return calls


# Refused with one fixed answer in every mode. Written out here instead of asking
# ``policy``, so that an operation dropped from its list fails these tests.
EXCLUDED_ACTIONS = {
    "playlist": {"delete", "remove", "rename", "copy", "move"},
    "library": {"remove"},
    "config": {"clear-tracks", "clear-exports", "clear-audit-log", "logout", "reset"},
}
EXCLUDED_SUBS = {"rate_action": {"love", "dislike", "set", "clear"}, "query": {"delete"}}


def _is_excluded(tool: str, arguments: dict[str, Any]) -> bool:
    action = arguments["action"].strip().lower().replace("_", "-")
    if action in EXCLUDED_ACTIONS.get(tool, set()):
        return True
    return action in ("rate", "snapshot") and any(
        str(arguments.get(name, "")).split()[:1] == [value]
        for name, values in EXCLUDED_SUBS.items()
        for value in values
    )


def _assert_refused(tool: str, arguments: dict[str, Any]) -> None:
    if _is_excluded(tool, arguments):
        served, _ = server._registered_tools[tool]
        assert is_constant(served(**arguments), "denied"), (tool, arguments)
        with pytest.raises(destructive.DestructiveOperationDenied, match=destructive.MESSAGE):
            policy.authorize(tool, _full_arguments(tool, arguments))
        return
    sent, answer = served_answer(tool, **arguments)
    assert is_constant(sent, "denied", "unavailable"), (tool, arguments, sent)
    assert answer.startswith("Error: "), (tool, arguments, answer)
    assert "read-only" in answer or "never available" in answer or "nothing was run" in answer


def _full_arguments(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    call = inspect.signature(getattr(server, tool)).bind(**arguments)
    call.apply_defaults()
    return dict(call.arguments)


@pytest.mark.parametrize("tool,arguments", _reads(), ids=str)
def test_reads_are_authorized_with_their_own_arguments(
    tool: str, arguments: dict[str, Any]
) -> None:
    full = _full_arguments(tool, arguments)
    assert policy.authorize(tool, full) == full


def test_an_omitted_action_is_a_read() -> None:
    for tool in policy.TOOLS:
        default = _full_arguments(tool, {})
        assert policy.authorize(tool, default)["action"] == default["action"]


@pytest.mark.parametrize(
    "tool,sent,used",
    [
        ("playlist", " LIST ", "list"),
        ("library", "Recently-Played", "recently_played"),
        ("config", "AUDIT_LOG", "audit-log"),
        ("config", "Auth-Status", "auth-status"),
        ("config", "auth_status", "auth_status"),
        ("queue", "up-next", "up_next"),
        # Catalog aliases do not all run the same code: each keeps its name.
        ("catalog", "Resolve-ISRC", "resolve_isrc"),
        ("catalog", "match", "match"),
        ("catalog", "MATCH-TRACKS", "match_tracks"),
        ("catalog", "resolve_tracks", "resolve_tracks"),
    ],
)
def test_the_dispatcher_gets_the_spelling_that_was_checked(tool: str, sent: str, used: str) -> None:
    assert policy.authorize(tool, {"action": sent})["action"] == used


def test_sub_actions_get_the_checked_spelling_too() -> None:
    def checked(**arguments: str) -> dict[str, Any]:
        return policy.authorize("library", arguments)

    assert checked(action="rate", rate_action=" GET ")["rate_action"] == "get"
    assert checked(action="snapshot", query=" List ")["query"] == "list"
    assert checked(action="replay", replay_action=" ")["replay_action"] == "recap"
    assert checked(action="search", query=" List ")["query"] == " List "  # a real search


@pytest.mark.parametrize("value", [None, 3, ["list"], {"action": "list"}, True])
def test_an_action_that_is_not_text_is_refused(value: object) -> None:
    with pytest.raises(policy.PolicyDenied):
        policy.authorize("playlist", {"action": value})
    with pytest.raises(policy.PolicyDenied):
        policy.authorize("library", {"action": "snapshot", "query": value})


def test_an_unknown_tool_is_refused() -> None:
    with pytest.raises(policy.PolicyDenied, match="nothing was run"):
        policy.authorize("mixer", {"action": "list"})


def test_empty_export_is_no_export() -> None:
    for value in ("", "none", " None ", None):
        assert (
            policy.authorize("library", {"action": "search", "export": value})["export"] == "none"
        )


def _message(tool: str, arguments: dict[str, Any]) -> str:
    expected: type[Exception] = policy.PolicyDenied
    if _is_excluded(tool, arguments):
        expected = destructive.DestructiveOperationDenied
    with pytest.raises(expected) as refusal:
        policy.authorize(tool, _full_arguments(tool, arguments))
    return str(refusal.value)


@pytest.mark.parametrize("tool,arguments", _refused(), ids=str)
def test_refusals_name_the_pair_and_no_way_around(tool: str, arguments: dict[str, Any]) -> None:
    text = _message(tool, arguments)
    if _is_excluded(tool, arguments):
        assert text == destructive.MESSAGE  # fixed: it repeats nothing of the call
    else:
        assert tool in text
    for hint in ("--", "applemusic-mcp-secure", "APPLEMUSIC", "config.json", "set-pref ", "login"):
        if hint == "login" and arguments["action"] == "login":
            continue
        assert hint not in text


def test_refusal_text() -> None:
    assert _message("playback", {"action": "PLAY"}) == (
        "playback action 'play' was not run (changes capability): this server is read-only."
    )
    assert _message("config", {"action": "login"}) == (
        "config action 'login' was not run (credentials capability): it is never available "
        "to an assistant."
    )
    assert "library action 'snapshot new'" in _message(
        "library", {"action": "snapshot", "query": "new"}
    )
    assert _message("library", {"action": "snapshot", "query": "delete a.json"}) == (
        "This operation is excluded from this release. Perform it manually in Music.app."
    )


def test_a_refusal_repeats_little_of_what_it_was_sent() -> None:
    text = _message("playlist", {"action": "x\n\x1b[31m<b>" + "y" * 5000})
    assert len(text) < 250 and "\n" not in text and "\x1b" not in text and "<" not in text


# -- mode ---------------------------------------------------------------------


@pytest.mark.parametrize("level,ui", LEVELS)
def test_no_level_or_preference_changes_the_mode(
    monkeypatch: pytest.MonkeyPatch, production_level: Any, level: str, ui: str
) -> None:
    _set_level(monkeypatch, level, ui)
    monkeypatch.setattr(server, "get_user_preferences", lambda: pytest.fail("read a preference"))
    assert policy.current_mode() is policy.Mode.READ_ONLY
    with pytest.raises(policy.PolicyDenied):
        policy.authorize("playlist", {"action": "add", "auto_add": None})


def test_the_check_has_no_rules_for_another_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy, "current_mode", lambda: "write")
    with pytest.raises(policy.PolicyError):
        policy.authorize("playlist", {"action": "list"})


# -- startup ------------------------------------------------------------------


def test_the_shipped_policy_is_valid() -> None:
    policy.validate(server._registered_tools)


def _broken_tables() -> dict[str, Any]:
    good = dict(policy.TOOLS)
    sub = policy.SubActions
    read = Access.READ

    def queue(rule: object) -> dict[str, Any]:
        return {**good, "queue": {"list": rule}}

    return {
        "missing": None,
        "not-a-table": 7,
        "no-tools": {},
        "missing-tool": {k: v for k, v in good.items() if k != "queue"},
        "extra-tool": {**good, "mixer": good["queue"]},
        "no-actions": {**good, "queue": {}},
        "no-rule": queue(None),
        "unknown-access": queue(policy.Rule("read")),  # type: ignore[arg-type]
        "alias-of-nothing": queue(policy.Rule(read, alias_of="gone")),
        "alias-differs": {
            **good,
            "queue": {**good["queue"], "show": policy.Rule(Access.WRITE, alias_of="list")},
        },
        "no-sub-actions": queue(policy.Rule(read, sub=sub("x", {}))),
        "unknown-sub-access": queue(
            policy.Rule(read, sub=sub("x", {"a": "read"}))  # type: ignore[dict-item]
        ),
        "unknown-implicit": queue(policy.Rule(read, sub=sub("x", {"a": read}, implicit="b"))),
    }


@pytest.mark.parametrize("damage", ["gone", "empty", "extra", "no-tool"])
def test_a_read_without_a_route_is_not_valid(monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    rows = dict(policy.ROUTES["playlist"])
    if damage == "gone":
        del rows["path"]
    elif damage == "empty":
        rows["path"] = ()
    elif damage == "extra":
        rows["delete"] = (policy.Route.MUSIC,)
    broken = {**policy.ROUTES, "playlist": rows}
    if damage == "no-tool":
        del broken["playlist"]
    monkeypatch.setattr(policy, "ROUTES", broken)
    with pytest.raises(policy.PolicyError):
        policy.validate(server._registered_tools)


@pytest.mark.parametrize("name", sorted(_broken_tables()))
def test_a_broken_policy_is_not_valid(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(policy, "TOOLS", _broken_tables()[name])
    with pytest.raises(policy.PolicyError):
        policy.validate(server._registered_tools)


@pytest.mark.parametrize("mode", [None, "", "read-only", "write"])
def test_an_unknown_mode_is_not_valid(monkeypatch: pytest.MonkeyPatch, mode: object) -> None:
    monkeypatch.setattr(policy, "current_mode", lambda: mode)
    with pytest.raises(policy.PolicyError, match="unknown mode"):
        policy.validate(server._registered_tools)


@pytest.mark.parametrize(
    "damage",
    [
        "policy.current_mode = lambda: 'write'",
        "policy.current_mode = lambda: None",
        "policy.TOOLS = None",
        "policy.TOOLS = {k: v for k, v in policy.TOOLS.items() if k != 'queue'}",
        "policy.TOOLS = {**policy.TOOLS, 'queue': {'list': policy.Rule('read')}}",
    ],
)
def test_the_server_does_not_start_on_a_broken_policy(tmp_path: Path, damage: str) -> None:
    script = f"from applemusic_mcp import policy, server\n{damage}\nserver.main()\n"
    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    done = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps(hello) + "\n",
        env={**os.environ, "APPLEMUSIC_MCP_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 2, done.stderr
    assert done.stdout == ""  # it never answered the client
    assert "can't start" in done.stderr


# -- nothing runs before the check --------------------------------------------


def _set_level(monkeypatch: pytest.MonkeyPatch, level: str, ui: str) -> None:
    """Set a level the way a client config does, for a test with ``production_level``."""
    if level:  # an empty value is not a level: the variable is left out
        monkeypatch.setenv("APPLEMUSIC_LEVEL", level)
    monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", ui)
    capabilities.freeze()
    expected = {"": "music", "web": "api", "full": "api"}.get(level, level)
    assert capabilities.current().name == expected  # not the record of conftest


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")
    }


@pytest.fixture
def effects(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record every process launch, HTTP request and file opened for writing."""
    seen: list[str] = []

    def record(kind: str) -> Callable[..., Any]:
        def refuse(*args: Any, **kwargs: Any) -> Any:
            seen.append(kind)
            raise RuntimeError(f"{kind} used")

        return refuse

    monkeypatch.setattr(subprocess.Popen, "__init__", record("process"))
    monkeypatch.setattr(requests.Session, "request", record("http"))
    home = Path(os.environ["APPLEMUSIC_MCP_HOME"])
    before = _tree(home)
    yield seen
    assert _tree(home) == before


@pytest.mark.parametrize("level,ui", LEVELS)
@pytest.mark.parametrize("auto_add", [False, True])
def test_refused_calls_have_no_effect(
    monkeypatch: pytest.MonkeyPatch,
    production_level: Any,
    effects: list[str],
    level: str,
    ui: str,
    auto_add: bool,
) -> None:
    _set_level(monkeypatch, level, ui)
    preferences = {"auto_add": auto_add, "clean_only": False, "fetch_explicit": False}
    preferences |= {"storefront": "us", "mode": "auto"}
    monkeypatch.setattr(server, "get_user_preferences", lambda: preferences)
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    for tool, arguments in _refused():
        _assert_refused(tool, arguments)
    assert effects == []


def test_the_sentinels_notice_a_write(monkeypatch: pytest.MonkeyPatch, effects: list[str]) -> None:
    # Control: the same write, called behind the check, does reach a process.
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server, "_playback_engine", lambda *a, **k: "native")
    try:
        server.playback(action="control", control="pause")
    except RuntimeError:
        pass
    assert "process" in effects


def test_positional_calls_are_checked(effects: list[str]) -> None:
    served, _ = server._registered_tools["playback"]
    assert is_constant(served("play", "Song"), "denied")
    assert effects == []


def test_the_registered_function_is_the_checked_one() -> None:
    for action in ("delete", "create"):
        result = asyncio.run(server.mcp.call_tool("playlist", {"action": action, "name": "x"}))
        assert '"code":"denied"' in str(result).replace("\\", "")


# -- reads with a second route ------------------------------------------------


def _serve(tool: str, **arguments: Any) -> str:
    return server._registered_tools[tool][0](**arguments)


@pytest.mark.parametrize("error", [FileNotFoundError("no token"), ValueError("no token")])
def test_catalog_search_never_uses_the_app(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def no_api(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server, "get_headers", no_api)
    monkeypatch.setattr(server, "_catalog_search", no_api)
    monkeypatch.setattr(server.asc, "ui_search_catalog", lambda q: pytest.fail("clicked"))
    monkeypatch.setattr(server.asc, "ui_clear_search", lambda: pytest.fail("clicked"))
    out = refusal("catalog", action="search", query="Strobe")
    assert out == "Error: catalog search needs the Apple Music API, which isn't available."


_SONG = {"name": "Strobe", "artist": "deadmau5", "playing": True, "state": "playing"}
_UP_NEXT = {
    "position": 0,
    "autoplay": False,
    "items": [{"index": 0, "id": "1", "name": "Strobe", "artist": "deadmau5"}],
}


class _Safari:
    """Answers the scripts sent to ``osascript`` as Safari would. It is the only
    thing replaced: the server, the engine choice and the scripts are the real ones."""

    def __init__(self, tab: str) -> None:
        self.tab = tab  # "closed", "loading", "signed-out", "silent" or "playing"
        self.scripts: list[str] = []

    def run(self, script: str) -> tuple[bool, str]:
        self.scripts.append(script)
        if "return n\n" in script:  # counts the open tabs
            return True, "0" if self.tab == "closed" else "1"
        if self.tab == "closed":
            return True, "no-tab" if 'return "no-tab"' in script else "opened"
        reasons = {"loading": "musickit-not-ready", "signed-out": "not-authorized"}
        if self.tab in reasons:
            return True, json.dumps({"ok": 0, "e": reasons[self.tab]})
        if "nowPlayingItem" in script and "autoplayEnabled" not in script:
            return True, json.dumps({"ok": 1, "v": _SONG if self.tab == "playing" else None})
        empty = {"position": -1, "autoplay": False, "items": []}
        return True, json.dumps({"ok": 1, "v": _UP_NEXT if self.tab == "playing" else empty})


@pytest.fixture
def no_chrome(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the browser engine is asked for anything."""
    from applemusic_mcp import browser

    def used(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("used Chrome")

    monkeypatch.setattr(browser._BrowserEngine, "_ensure_thread", used)
    monkeypatch.setattr(browser._BrowserEngine, "submit", used)
    monkeypatch.setattr(browser, "is_running", used)


def _open_safari(monkeypatch: pytest.MonkeyPatch, tab: str) -> _Safari:
    from applemusic_mcp import safari_player

    safari = _Safari(tab)
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    # Set by the last `play`, which this server never runs but other tests do.
    monkeypatch.setattr(server, "_active_playback_engine", "")
    monkeypatch.setattr(server.asc, "now_playing_if_running", lambda: None)
    monkeypatch.setattr(safari_player.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(safari_player, "run_applescript", safari.run)
    return safari


@pytest.mark.parametrize(
    "tab,up_next,playing",
    [
        ("playing", "Strobe", "Strobe"),
        ("silent", "Up Next is empty", "Nothing playing (Safari)"),
        ("closed", "Error: Apple Music isn't open in Safari", "Apple Music isn't open in Safari"),
        ("loading", "isn't ready yet", "isn't ready yet"),
        ("signed-out", "Not signed into Apple Music", "Not signed into Apple Music"),
    ],
)
def test_safari_is_read_only_if_it_is_open(
    monkeypatch: pytest.MonkeyPatch, no_chrome: None, tab: str, up_next: str, playing: str
) -> None:
    safari = _open_safari(monkeypatch, tab)
    sent, text = served_answer("queue", action="list", engine="safari")
    assert up_next in text and ("Strobe" in sent) is (tab == "playing")
    sent, text = served_answer("playback", action="now_playing", engine="safari")
    assert playing in text and ("Strobe" in sent) is (tab == "playing")
    assert safari.scripts
    for script in safari.scripts:
        assert script.startswith('if application "Safari" is not running then return')
        for change in ("make new document", "set URL", "activate", ".play(", ".pause("):
            assert change not in script


@pytest.mark.parametrize("engine", ["chrome", "browser"])
@pytest.mark.parametrize("saved", [False, True])
def test_chrome_is_never_read(
    monkeypatch: pytest.MonkeyPatch, no_chrome: None, engine: str, saved: bool
) -> None:
    safari = _open_safari(monkeypatch, "playing")
    chosen = {} if saved else {"engine": engine}
    if saved:
        preferences = {**server.get_user_preferences(), "mode": engine}
        monkeypatch.setattr(server, "get_user_preferences", lambda: preferences)
    up_next = refusal("queue", action="list", **chosen)
    assert up_next == f"Error: {server._CHROME_NOT_READ_MSG}" and safari.scripts == []
    _, playing = served_answer("playback", action="now_playing", **chosen)
    assert playing.startswith(server._CHROME_NOT_READ_MSG)
    # The tab that can be read is still reported, with a way to read it alone.
    assert "Strobe" in playing and "engine='native' | 'safari' to read" in playing


def test_without_the_check_chrome_is_still_used(monkeypatch: pytest.MonkeyPatch) -> None:
    # Control: the refusal above belongs to the read-only call, not to the engine.
    from applemusic_mcp import browser

    monkeypatch.setattr(browser, "queue_list", lambda: (True, _UP_NEXT))
    assert "Strobe" in server.queue(action="list", engine="chrome")


# In place of a level: the routes no level has, for the texts of the code behind them.
_DORMANT = "every route"


@pytest.mark.parametrize(
    "level,macos,tool,engine,expected",
    [
        ("", True, "queue", "native", "queue action 'list' was not run (browser capability)"),
        ("", True, "queue", "", "queue action 'list' was not run (browser capability)"),
        ("", True, "playback", "api", "engine='native'"),
        ("api", True, "playback", "api", "engine='native'"),
        ("music", True, "playback", "safari", "(browser capability)"),
        ("music", True, "playback", "chrome", "(browser capability)"),
        ("full", True, "playback", "safari", "(browser capability)"),
        ("", False, "queue", "", "(browser capability)"),
        ("", False, "queue", "safari", "(browser capability)"),
        ("", False, "playback", "safari", "(browser capability)"),
        ("", False, "playback", "", "Music.app can be read on macOS only"),
        (_DORMANT, True, "queue", "native", "engine='safari'"),
        (_DORMANT, False, "queue", "", "doesn't read the Chrome"),
        (_DORMANT, False, "queue", "safari", "needs macOS"),
        (_DORMANT, False, "playback", "safari", "needs macOS"),
    ],
)
def test_no_player_to_read(
    monkeypatch: pytest.MonkeyPatch,
    production_level: Any,
    no_chrome: None,
    level: str,
    macos: bool,
    tool: str,
    engine: str,
    expected: str,
) -> None:
    if level == _DORMANT:
        record = capabilities.Level("full", network=True, web=True, ui=True, explicit=False)
        monkeypatch.setattr(capabilities, "_frozen", record)
    else:
        _set_level(monkeypatch, level, "")
    safari = _open_safari(monkeypatch, "closed")
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", macos)
    action = "list" if tool == "queue" else "now_playing"
    answer = refusal(tool, action=action, engine=engine)
    assert expected in answer
    for change in ("Set mode", "to play", "install", "login"):
        assert change not in answer
    assert safari.scripts == []  # nothing was looked at to find that out


# -- the settings and sign-in reports -----------------------------------------

# Words that offer a change, whatever they are attached to.
_OFFERS = (
    "set via",
    "clear:",
    "reset:",
    "unrestricted",
    "(set --level",
    "writes",
    "edits",
    "ratings",
    "adding",
    "imports",
    "ask me to sign in",
)


def _assert_offers_no_change(text: str) -> None:
    """Every call the text suggests is one the server would run, and no phrase
    promises anything else."""
    for tool, written in re.findall(r"\b([a-z]+)\((\w+=[^()]*)\)", text):
        if tool in policy.TOOLS:
            policy.authorize(tool, dict(re.findall(r"(\w+)='([^']*)'", written)))
    for offer in _OFFERS:
        assert offer not in text.lower(), offer


def _report(
    monkeypatch: pytest.MonkeyPatch, tokens: bool, session: str, macos: bool
) -> list[object]:
    """Put the sign-in state the report describes in place, at its boundaries.

    Returns the requests made from then on."""
    sent: list[object] = []
    response = _json_response()
    response.status_code = {"ok": 200, "expired": 401, "throttled": 429}.get(session, 500)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: sent.append(a) or response)
    # A 429 is remembered for a while; it must not reach the next test.
    monkeypatch.setattr(server.amp_api, "note_status", lambda *a, **k: None)
    monkeypatch.setattr(server.amp_api, "throttled_recently", lambda *a, **k: False)
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server.amp_api, "_headers", lambda: {})
    if tokens:
        sign_in()
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", macos)
    monkeypatch.setattr(server.asc, "is_available", lambda: macos)
    return sent


_SIGN_IN_STATES = [
    (False, "", "There is no Music User Token"),
    (True, "ok", "API Connection: OK"),
    (True, "expired", "UNAUTHORIZED (401)"),
    (True, "throttled", "RATE-LIMITED (429)"),
    (True, "error", "FAILED (500)"),
]


@pytest.mark.parametrize("macos", [True, False])
@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize(
    "tokens,session,verdict",
    [
        (False, "", "Credentials: no usable Apple developer credential"),
        # The report reads what is stored: what Apple would answer can't change it.
        (True, "ok", "Credentials: Apple developer credential ("),
        (True, "expired", "Credentials: Apple developer credential ("),
        (True, "throttled", "Credentials: Apple developer credential ("),
        (True, "error", "Credentials: Apple developer credential ("),
    ],
)
def test_sign_in_state_offers_no_change(
    monkeypatch: pytest.MonkeyPatch,
    production_level: Any,
    macos: bool,
    forced: bool,
    tokens: bool,
    session: str,
    verdict: str,
) -> None:
    production_level("api")
    requests_sent = _report(monkeypatch, tokens, session, macos)
    if forced:
        monkeypatch.setenv("APPLEMUSIC_FORCE_TOKENLESS", "1")
    for action in ("auth-status", "auth_status", "status"):
        sent, answer = served_answer("config", action=action)
        assert rows(sent)[0]["level"] == "api"
        _assert_offers_no_change(sent)
        assert verdict in answer and "Access: read-only" in answer
        assert "not checked with Apple" in answer
        assert "Safari, Chrome and web sign-in: disabled" in answer
        assert "login" not in answer.replace("login keychain", "")  # signing in is the user's
        _assert_offers_no_change(answer)
    assert requests_sent == []


@pytest.mark.parametrize("tokens,session,verdict", _SIGN_IN_STATES)
def test_the_full_report_checks_the_sign_in(
    monkeypatch: pytest.MonkeyPatch, tokens: bool, session: str, verdict: str
) -> None:
    """The check itself is still there, for direct callers and with account data on."""
    _report(monkeypatch, tokens, session, False)
    answer = server.config(action="auth-status")
    assert verdict in answer
    if not tokens or session == "expired":
        assert "`applemusic-mcp-secure login`" in answer


@pytest.mark.parametrize("tokens", [False, True])
def test_sign_in_is_not_asked_for_where_it_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    production_level: Any,
    keychain: FakeKeychain,
    tokens: bool,
) -> None:
    production_level("music")
    _report(monkeypatch, tokens, "expired", True)
    keychain.calls.clear()
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("used HTTP"))
    sent, answer = served_answer("config", action="auth-status")
    assert "login" not in sent
    assert "Music.app: enabled" in answer and "login" not in answer
    off = "disabled (network access is off at level 'music'"
    for route in ("Public iTunes Search", "Apple Music catalog", "Apple Music account data"):
        assert f"{route}: {off}" in answer
    assert keychain.calls == []


@pytest.mark.parametrize("level,ui", LEVELS)
def test_settings_report_offers_no_change(
    monkeypatch: pytest.MonkeyPatch,
    production_level: Any,
    keychain: FakeKeychain,
    tmp_path: Path,
    level: str,
    ui: str,
) -> None:
    _set_level(monkeypatch, level, ui)
    sign_in()
    keychain.calls.clear()
    # The folders are in the home folder, as for a user, wherever pytest puts its own.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(server.paths, "cache_dir", lambda: tmp_path)
    server.format_output([{"name": "a"}], "none", "csv")  # there is something to clear
    (export,) = (path.name for path in (tmp_path / "exports").iterdir())
    for arguments in ({"action": "info"}, {}):
        sent, answer = served_answer("config", **arguments)
        _assert_offers_no_change(sent)
        for text in (sent, answer):  # a client gets no list of local files
            assert export not in text and str(tmp_path) not in text
        assert "Access: read-only" in answer
        assert "library(action='snapshot', query='history')" in answer
        _assert_offers_no_change(answer)
    assert keychain.calls == []
    assert export in server.config(action="info")  # the user's own report has it


def test_reports_outside_a_read_only_call_keep_their_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Control: the same checks fail on the text the server gave before, which
    # direct callers still get.
    _report(monkeypatch, True, "expired", False)
    monkeypatch.setattr(server, "_has_developer_token", lambda: False)
    for action, offer in (("info", "set-pref"), ("auth-status", "Writes:")):
        text = server.config(action=action)
        assert offer in text
        with pytest.raises((AssertionError, policy.PolicyDenied)):
            _assert_offers_no_change(text)


def test_the_read_only_mark_ends_with_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []
    nothing = safe_output.nothing("ok")
    monkeypatch.setattr(
        server, "_library_history", lambda: seen.append(policy.in_read_only_call()) or nothing
    )
    monkeypatch.setattr(server, "_macos_only", lambda *a: None)
    assert rows(_serve("library", action="snapshot", query="History")) == []
    assert seen == [True] and policy.in_read_only_call() is False

    def fails() -> str:
        raise KeyError("x")

    monkeypatch.setattr(server, "_library_history", fails)
    with pytest.raises(server.ToolFailed):
        _serve("library", action="snapshot", query="history")
    assert policy.in_read_only_call() is False


def test_reads_answer_as_they_do_without_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same data in, same text out, through the check and around it."""
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(
        server.asc, "get_playlists", lambda *a, **k: (True, [{"name": "Mix", "track_count": 2}])
    )
    monkeypatch.setattr(server.asc, "run_applescript", lambda *a, **k: (True, ""))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: _json_response())
    monkeypatch.setattr(server, "get_headers", lambda: {})
    withheld = 0
    for tool, arguments in _reads():
        if tool in ("playback", "queue"):
            continue  # covered above: these have a passive variant
        if arguments["action"] in ("info", "auth-status", "auth_status", "status"):
            continue  # covered above: these describe the read-only server
        direct = _outcome(lambda: getattr(server, tool)(**arguments))
        if arguments["action"] == "personal_station":
            # The one read that no level has: the check ends it before any request.
            with monkeypatch.context() as patch:
                patch.setattr(
                    requests.Session, "request", lambda *a, **k: pytest.fail("sent a request")
                )
                checked = refusal(tool, **arguments)
            assert checked.startswith("Error: discover action 'personal_station' was not run")
            assert "never sends that token there" in checked and checked != direct
            withheld += 1
            continue
        checked = _outcome(lambda: served_answer(tool, **arguments)[1])
        if arguments["action"] == "snapshot":
            # The one difference: only a direct caller is told how to take a snapshot.
            hint = re.compile(r"(?: —|(?<=\.)) [Tt]ake one\b.*library\(action='snapshot'\)")
            assert hint.search(direct) and "library(action=" not in checked, arguments
            direct = hint.sub("", direct)
        assert checked == direct, (tool, arguments)
    assert withheld == 1


def _outcome(call: Callable[[], str]) -> str:
    try:
        return call()
    except Exception as exc:  # the fake data may not suit every read
        return f"{type(exc).__name__}: {exc}"


def _json_response() -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"data": [], "results": {}}'
    return response


# -- what clients are told ----------------------------------------------------


@pytest.mark.parametrize("macos", [True, False])
@pytest.mark.parametrize("level,ui", LEVELS)
def test_descriptions_and_hints_match_the_mode(
    monkeypatch: pytest.MonkeyPatch, production_level: Any, level: str, ui: str, macos: bool
) -> None:
    _set_level(monkeypatch, level, ui)
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", macos)
    app = server.FastMCP("t")
    for name in server._registered_tools:
        app.tool(name=name)(lambda: "")
    server.apply_level(app)
    server.describe_tools(app)
    before = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    offered = {t.name: t for t in asyncio.run(app.list_tools())}
    assert set(offered) == set(policy.TOOLS) - server.hidden_tools(capabilities.current())
    for name, tool in offered.items():
        wire = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        old = before[name].model_dump(mode="json", by_alias=True, exclude_none=True)
        assert wire["inputSchema"] == old["inputSchema"]
        assert wire["annotations"]["title"] == old["annotations"]["title"]
        assert wire["annotations"]["readOnlyHint"] is True
        assert wire["annotations"]["destructiveHint"] is False
        text = wire["description"]
        actions = policy.available_actions(name, capabilities.current(), macos)
        assert actions and set(actions) <= set(policy.read_actions(name))
        assert f"Actions: {', '.join(actions)}." in text
        assert "add" not in policy.read_actions(name)
        assert "'chrome'" not in text and "'web'" not in text  # engines it can't read
        assert "Safari" not in text and "'safari'" not in text
        if name == "library":
            assert "unverified songs marked as Unknown" in text
            assert "matching playlist" in text and "without play counts" in text
        if name == "catalog":
            assert "An unrated catalog song is unverified" in text
    assert "queue" not in offered  # read from a web player only
    assert ("playback" in offered) is macos


def test_read_actions_can_include_aliases() -> None:
    assert policy.read_actions("queue") == ["list"]
    assert policy.read_actions("queue", aliases=True) == ["list", "show", "up_next"]


# -- the real server over stdio -----------------------------------------------


@pytest.fixture
def proxy() -> Iterator[tuple[str, list[bytes]]]:
    """A local address every HTTP client of the server is pointed at. It records
    whoever connects and answers nothing useful."""
    seen: list[bytes] = []
    listener = socket.create_server(("127.0.0.1", 0))

    def accept() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return  # closed at the end of the test
            with connection:
                seen.append(connection.recv(200))

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}", seen
    listener.close()


# Starts the server as its command does, in a process with two stand-ins: the
# osascript it would launch, and the network. The paths are fixed in the package and
# proxies are ignored, so no setting could do this from outside, which is the point.
_LAUNCHER = """
import runpy, socket, sys
from applemusic_mcp import processes

osascript, network, *arguments = sys.argv[1:]
processes.OSASCRIPT = osascript

def refuse(*args, **kwargs):
    with open(network, "a") as log:
        log.write(repr(args[-1:]))
    raise OSError("no network in this test")

socket.getaddrinfo = refuse
socket.socket.connect = refuse
sys.argv = ["applemusic_mcp", *arguments]
runpy.run_module("applemusic_mcp", run_name="__main__")
"""


def _offered(level: str, macos: bool) -> set[str]:
    """The tools a server started at ``level`` shows, from the policy table."""
    record = capabilities.resolve(level or None)
    return {name for name in policy.TOOLS if policy.available_actions(name, record, macos)}


def _run_server(
    arguments: list[str],
    home: Path,
    proxy_url: str,
    calls: list[tuple[str, dict[str, Any]]],
    osascript: Optional[str] = "exit 1",
    bare: bool = False,
) -> tuple[list[str], Path]:
    """Start the server, make ``calls`` and return the answers and the osascript log.
    ``osascript`` is the shell code that answers a script, passed as ``$2``; None
    stands for a system without it. ``bare`` starts the command without ``serve``.
    Fails if the server looked up a name or opened a connection."""
    log = home.parent / "osascript.log"
    network = home.parent / "network.log"
    programs = home.parent / "bin"
    programs.mkdir(exist_ok=True)
    fake = programs / "osascript"
    if osascript is not None:
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n{osascript}\n')
        fake.chmod(0o755)
    env = {
        **os.environ,
        "APPLEMUSIC_MCP_HOME": str(home),
        **{name: proxy_url for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")},
    }
    for name in ("APPLEMUSIC_LEVEL", "NO_PROXY", "no_proxy"):
        env.pop(name, None)
    serve = [] if bare else ["serve", *arguments]
    parameters = StdioServerParameters(
        command=sys.executable, args=["-c", _LAUNCHER, str(fake), str(network), *serve], env=env
    )

    async def talk() -> list[str]:
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                offered = {t.name for t in (await session.list_tools()).tools}
                answers = []
                for tool, sent in calls:
                    if tool in offered:
                        result = await session.call_tool(tool, sent)
                        answers.append(result.content[0].text)
                return answers

    answers = asyncio.run(talk())
    assert not network.exists(), network.read_text()
    return answers, log


@pytest.mark.parametrize(
    "level,ui,bare,osascript",
    [(level, ui, False, "exit 1") for level, ui in LEVELS]
    + [("", "", True, "exit 1"), ("", "", False, None)],
)
def test_refused_calls_over_stdio(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    proxy: tuple[str, list[bytes]],
    level: str,
    ui: str,
    bare: bool,
    osascript: Optional[str],
) -> None:
    url, connections = proxy
    home = tmp_path / "home"
    saved = home / ".config" / "applemusic-mcp-secure" / "config.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({"preferences": {"auto_add": True}}))
    before = saved.read_text()
    arguments = ["--level", level] if level else []
    if ui:
        monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", ui)

    answers, log = _run_server(arguments, home, url, _refused(), osascript, bare)

    # A tool with no read at this level isn't offered, so it can't be called at all.
    offered = _offered(level, sys.platform == "darwin" and osascript is not None)
    assert len(answers) == sum(tool in offered for tool, _ in _refused()) > 0
    # The client can't tell an excluded change from another refused one. That each has its
    # own reason is checked in test_refused_calls_have_no_effect.
    for answer in answers:
        assert is_constant(answer, "denied", "unavailable"), answer
    assert not log.exists()  # no AppleScript
    assert connections == []  # no HTTP
    assert saved.read_text() == before
    assert [p for p in home.rglob("*") if p.is_file()] == [saved]


def test_a_read_over_stdio_reaches_the_app(tmp_path: Path, proxy: tuple[str, list[bytes]]) -> None:
    # Control for the test above: a read does use the recorded osascript.
    if sys.platform != "darwin":
        pytest.skip("Music.app is only on macOS")
    home = tmp_path / "home"
    home.mkdir()
    answers, log = _run_server(
        ["--level", "music"], home, proxy[0], [("playlist", {"action": "list"})]
    )
    assert len(answers) == 1 and "read-only" not in answers[0]
    assert log.exists()


def test_tools_without_a_read_are_not_offered_over_stdio(
    tmp_path: Path, proxy: tuple[str, list[bytes]]
) -> None:
    # Without osascript there is no Music.app and no Safari, as off macOS.
    home = tmp_path / "home"
    home.mkdir()
    calls = [("queue", {}), ("playback", {"action": "now_playing"}), ("config", {})]
    answers, _ = _run_server([], home, proxy[0], calls, osascript=None)
    assert len(answers) == 1 and rows(answers[0])[0]["type"] == "server"  # only config is there


# Safari as osascript shows it. The first two answers are for a closed tab: the
# passive scripts say so, any other script would have opened one.
_SAFARI_CLOSED = """case "$2" in
  *'return "0"'*) echo 0;;
  *'return "no-tab"'*) echo no-tab;;
  *) echo opened; exit 1;;
esac"""
_SAFARI_PLAYING = f"""case "$2" in
  *'return "0"'*) echo 1;;
  *autoplayEnabled*) echo '{json.dumps({"ok": 1, "v": _UP_NEXT})}';;
  *nowPlayingItem*) echo '{json.dumps({"ok": 1, "v": _SONG})}';;
  *) exit 1;;
esac"""


@pytest.mark.parametrize("arguments", [["--allow-ui"], ["--level", "web", "--allow-ui"]])
def test_a_request_for_ui_control_stops_the_server(tmp_path: Path, arguments: list[str]) -> None:
    # These settings used to start a server that drives apps through Accessibility.
    done = subprocess.run(
        [sys.executable, "-m", "applemusic_mcp", "serve", *arguments],
        input="",
        env={**os.environ, "APPLEMUSIC_MCP_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 2 and done.stdout == ""
    assert "Accessibility" in done.stderr and "disabled in this version" in done.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="Safari is only on macOS")
@pytest.mark.parametrize("level", ["", "full"])
@pytest.mark.parametrize("ready", [True, False])
def test_web_reads_over_stdio(
    tmp_path: Path, proxy: tuple[str, list[bytes]], ready: bool, level: str
) -> None:
    # Safari is there, and the answer is the same whether or not it is playing:
    # nobody looked.
    home = tmp_path / "home"
    home.mkdir()
    answers, log = _run_server(
        ["--level", level] if level else [],
        home,
        proxy[0],
        [
            ("queue", {}),  # not offered, so not called
            ("playback", {"action": "now_playing", "engine": "safari"}),
            ("playback", {"action": "now_playing", "engine": "chrome"}),
        ],
        _SAFARI_PLAYING if ready else _SAFARI_CLOSED,
        bare=not level,
    )
    assert len(answers) == 2
    for answer in answers:
        assert is_constant(answer, "unavailable")
    assert not log.exists()
    assert proxy[1] == []
    assert not list(home.rglob("chrome"))  # no browser profile was created


@pytest.mark.parametrize("old_files", [False, True])
def test_reports_over_stdio_offer_no_change(
    tmp_path: Path, proxy: tuple[str, list[bytes]], old_files: bool
) -> None:
    home = tmp_path / "home"
    saved = home / ".config" / "applemusic-mcp-secure"
    saved.mkdir(parents=True)
    (saved / "config.json").write_text(json.dumps({"preferences": {"auto_add": True}}))
    if old_files:  # tokens of an earlier version: they are not read any more
        developer = {"token": "not-a-token", "expires": time.time() + 86400 * 90}
        (saved / "developer_token.json").write_text(json.dumps(developer))
        (saved / "music_user_token.json").write_text(json.dumps({"music_user_token": "none"}))
    calls = [("config", {}), ("config", {"action": "auth-status"})]
    answers, _ = _run_server([], home, proxy[0], calls, bare=True)
    assert len(answers) == 2
    for answer in answers:
        assert rows(answer)[0]["level"] == "music"
        _assert_offers_no_change(answer)
    assert "not-a-token" not in answers[1]
    assert proxy[1] == []
