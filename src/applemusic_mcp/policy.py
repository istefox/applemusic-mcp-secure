"""Read-only policy: what an MCP client may ask this server to do.

Every action of every tool, aliases and effective sub-actions included, has a
row in ``TOOLS``. A tool call is checked against that table once, in
``server._tool``, before the dispatcher runs and therefore before any
AppleScript, HTTP request or file access. Whatever has no row is refused.

The mode is a property of the running server, told by ``current_mode``. In both modes
these tools only read. The mode with confirmed writes adds one tool, ``operation``,
which has its own small table and can only ask for, follow or withdraw an approval.
Nothing a client sends, no permission level and no saved preference takes part.

A read that the mode allows still needs a way to its data. ``routes`` says which
ways each read has, and ``check_routes`` refuses the call when none of them is
available with this level, system and credentials (ADR 0003).

The module only looks at names and values. It reads and writes nothing; the
refusal of an excluded operation leaves one fixed line in the server's log.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Final, Optional

from . import capabilities, destructive
from .capabilities import Level
from .safe_output import MAX_LIMIT, TRUST_NOTICE


class Mode(Enum):
    """How the server runs."""

    READ_ONLY = "read-only"
    CONFIRMED_WRITES = "confirmed writes"  # a person approves each one (ADR 0002)


class Access(Enum):
    """What an action does, which decides who may start it."""

    READ = "read"
    WRITE = "controlled write"  # changes music data, playback, settings or files
    FORBIDDEN = "forbidden"  # credentials: command line only, in every mode (ADR 0001)


class PolicyError(RuntimeError):
    """The policy itself is not usable, so the server must not start."""


class PolicyDenied(RuntimeError):
    """The policy refuses this call. The message is safe to return to a client."""


@dataclass(frozen=True)
class SubActions:
    """A second parameter that decides what an action really does.

    Attributes:
        parameter: Name of the tool parameter that holds the sub-action.
        values: Access for each sub-action, by the spelling the dispatcher uses.
        implicit: Sub-action an empty value stands for, or "" when an empty
            value must be refused.
    """

    parameter: str
    values: Mapping[str, Access]
    implicit: str = ""


@dataclass(frozen=True)
class Rule:
    """One row of the table.

    Attributes:
        access: Access of the action. With ``sub`` it is the access of the
            action's read part, and the sub-action decides.
        alias_of: The advertised name, when this row is an alternative spelling.
        sub: The sub-actions, when the action has any.
    """

    access: Access
    alias_of: str = ""
    sub: Optional[SubActions] = None


_READ = Rule(Access.READ)
_WRITE = Rule(Access.WRITE)
_FORBIDDEN = Rule(Access.FORBIDDEN)


def _alias(name: str, access: Access = Access.READ) -> Rule:
    return Rule(access, alias_of=name)


# Keys are spelled the way the dispatcher compares them, because the checked
# spelling is also the one handed to the dispatcher: the two can never disagree.
# An alias keeps its own spelling, since the catalog routes some differently.
TOOLS: Final[Mapping[str, Mapping[str, Rule]]] = MappingProxyType(
    {
        "playlist": {
            "list": _READ,
            "tracks": _READ,
            "search": _READ,
            "folders": _READ,
            "tree": _alias("folders"),
            "path": _READ,
            "create": _WRITE,
            "add": _WRITE,
            "copy": _WRITE,
            "sort": _WRITE,
            "remove": _WRITE,
            "delete": _WRITE,
            "rename": _WRITE,
            "move": _WRITE,
            "create_folder": _WRITE,
        },
        "library": {
            "search": _READ,
            "recently_played": _READ,
            "recently_added": _READ,
            "browse": _READ,
            "favorites": _READ,
            "loved": _alias("favorites"),
            "replay": Rule(
                Access.READ,
                sub=SubActions(
                    "replay_action",
                    {"recap": Access.READ, "add": Access.WRITE},
                    implicit="recap",
                ),
            ),
            "rate": Rule(
                Access.READ,
                sub=SubActions(
                    "rate_action",
                    {
                        "get": Access.READ,
                        "love": Access.WRITE,
                        "dislike": Access.WRITE,
                        "set": Access.WRITE,
                        "clear": Access.WRITE,
                    },
                ),
            ),
            # The dispatcher takes an empty or unknown query as "compare with the
            # baseline", which saves files. So nothing is implicit here.
            "snapshot": Rule(
                Access.READ,
                sub=SubActions(
                    "query",
                    {
                        "list": Access.READ,
                        "history": Access.READ,
                        "new": Access.WRITE,
                        "delete": Access.WRITE,
                    },
                ),
            ),
            "add": _WRITE,
            "remove": _WRITE,
        },
        "catalog": {
            "search": _READ,
            "resolve": _READ,
            "resolve_isrc": _alias("resolve"),
            "match": _alias("resolve"),
            "match_tracks": _alias("resolve"),
            "resolve_tracks": _alias("resolve"),
            "album_tracks": _READ,
            "album_details": _READ,
            "song_details": _READ,
            "artist_details": _READ,
            "genres": _READ,
            "suggestions": _READ,
        },
        "discover": {
            "recommendations": _READ,
            "heavy_rotation": _READ,
            "personal_station": _READ,
            "charts": _READ,
            "top_songs": _READ,
            "similar_artists": _READ,
            "song_station": _READ,
        },
        "playback": {
            "now_playing": _READ,
            "play": _WRITE,
            "control": _WRITE,
            "settings": _WRITE,
            "reveal": _WRITE,
            "airplay": _WRITE,
        },
        "queue": {
            "list": _READ,
            "show": _alias("list"),
            "up_next": _alias("list"),
            "set": _WRITE,
            "play_next": _WRITE,
            "play_last": _WRITE,
            "remove": _WRITE,
            "clear": _WRITE,
            "jump": _WRITE,
            "autoplay": _WRITE,
        },
        "config": {
            "info": _READ,
            "list-storefronts": _READ,
            "audit-log": _READ,
            "auth-status": _READ,
            "auth_status": _alias("auth-status"),
            "status": _alias("auth-status"),
            "set-pref": _WRITE,
            "clear-tracks": _WRITE,
            "clear-exports": _WRITE,
            "clear-audit-log": _WRITE,
            "signin": _FORBIDDEN,
            "login": _alias("signin", Access.FORBIDDEN),
            "logout": _FORBIDDEN,
            "reset": _FORBIDDEN,
        },
    }
)

# The server offers no resource: exported files stay on this computer (ADR 0004).
RESOURCES: Final[Mapping[str, Access]] = MappingProxyType({})

# Parameters that add an effect to a call. The reads ignore most of them, but a
# client that sets one expects a change, so it gets an answer instead of silence.
EFFECT_PARAMETERS: Final = ("export", "auto_add", "replace", "in_place", "add_to_library")

# Actions that this release never runs, in any mode. Listed by their advertised
# name. They get the fixed answer of ``destructive`` instead of the read-only one,
# which would suggest that another way of starting the server allows them.
EXCLUDED: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        # copy is here because its repair of a failed copy deletes the new playlist.
        # move is here with any target: whether it goes through the API, which is excluded,
        # can depend on the kind of playlist, and that takes a look at the library.
        "playlist": frozenset({"delete", "remove", "rename", "copy", "move"}),
        "library": frozenset({"remove"}),
        "config": frozenset(
            {"clear-tracks", "clear-exports", "clear-audit-log", "logout", "reset"}
        ),
    }
)

# Same, for the sub-actions of an action that is otherwise allowed.
EXCLUDED_SUB_ACTIONS: Final[Mapping[tuple[str, str], frozenset[str]]] = MappingProxyType(
    {
        ("library", "rate"): frozenset({"love", "dislike", "set", "clear"}),
        ("library", "snapshot"): frozenset({"delete"}),
    }
)


# -- mode ---------------------------------------------------------------------


# Set once by ``enter_confirmed_writes``; nothing in the package sets it back.
_confirmed_writes = False


def enter_confirmed_writes() -> None:
    """Put this process in the mode with confirmed writes, until it ends.

    Only ``server.main`` calls it, for the startup option and after
    ``confirm_dialog.startup_check`` accepted it. It takes no value, so no
    setting, variable or preference can be passed through it by mistake."""
    global _confirmed_writes
    _confirmed_writes = True


def current_mode() -> Mode:
    """Return the mode of this server. It is read-only unless the startup changed it."""
    return Mode.CONFIRMED_WRITES if _confirmed_writes else Mode.READ_ONLY


_in_read_only_call: ContextVar[bool] = ContextVar("applemusic_read_only_call", default=False)


@contextmanager
def read_only_call() -> Iterator[None]:
    """Mark the code that runs inside as part of an authorized read.

    A few reads have a second route with an effect, such as opening a browser
    tab first. They ask ``in_read_only_call`` and leave that route out.
    """
    token = _in_read_only_call.set(True)
    try:
        yield
    finally:
        _in_read_only_call.reset(token)


def in_read_only_call() -> bool:
    """Whether the current code runs inside ``read_only_call``."""
    return _in_read_only_call.get()


def keeps_credentials() -> bool:
    """Whether the current code may not delete a credential or the browser profile.

    A read says so through its context, which a new thread does not inherit. The thread
    that makes an approved change is such a thread, so in that mode the answer is the
    same for the whole process. The command line runs in another process, in no mode
    with confirmed writes, and can still delete them.
    """
    return in_read_only_call() or current_mode() is not Mode.READ_ONLY


# -- check --------------------------------------------------------------------


def normalize(value: str) -> str:
    """Return ``value`` without outer spaces, in lower case, with ``_`` for ``-``."""
    return value.strip().lower().replace("-", "_")


def _shown(value: object) -> str:
    """Return caller text that is safe and short enough to repeat in a message."""
    return re.sub(r"[^\w -]", "?", str(value))[:40]


def _match(value: object, spellings: Collection[str]) -> Optional[str]:
    """Return the table spelling equal to ``value`` once both are normalized.

    Two rows can be equal once normalized ("auth-status", "auth_status"): the
    one spelled like ``value`` comes first."""
    if not isinstance(value, str):
        return None
    if (plain := value.strip().lower()) in spellings:
        return plain
    wanted = normalize(value)
    return next((s for s in spellings if normalize(s) == wanted), None)


def _refusal(tool: str, action: str, access: Access) -> PolicyDenied:
    if access is Access.FORBIDDEN:
        return PolicyDenied(
            f"{tool} action '{action}' was not run (credentials capability): it is never "
            "available to an assistant."
        )
    return PolicyDenied(
        f"{tool} action '{action}' was not run (changes capability): this server is read-only."
    )


def read_actions(tool: str, *, aliases: bool = False) -> list[str]:
    """Return the actions of ``tool`` that this server runs, in table order."""
    return [
        name
        for name, rule in TOOLS[tool].items()
        if rule.access is Access.READ and (aliases or not rule.alias_of)
    ]


def _check_sub_action(tool: str, action: str, sub: SubActions, value: object) -> str:
    """Return the canonical sub-action, or raise when it is not a read."""
    if isinstance(value, str) and not value.strip() and sub.implicit:
        value = sub.implicit
    name = _match(value, sub.values)
    if name is None and isinstance(value, str) and value.split():
        # "delete FILE" carries its target in the same parameter. Only used to
        # name the refusal: a read has to match in full.
        first = _match(value.split()[0], sub.values)
        if first is not None and sub.values[first] is not Access.READ:
            name = first
    if name is None:
        reads = ", ".join(n for n, a in sub.values.items() if a is Access.READ)
        raise PolicyDenied(
            f"{tool} action '{action}' was not run (changes capability): this server is "
            f"read-only and accepts it only with {sub.parameter} set to: {reads}."
        )
    if sub.values[name] is not Access.READ:
        raise _refusal(tool, f"{action} {name}", sub.values[name])
    return name


class InvalidChange(PolicyDenied):
    """A change that can be prepared was asked for with a wrong or foreign parameter."""


def is_excluded(tool: str, action: str, arguments: Mapping[str, Any]) -> bool:
    """Return whether a call asks for an operation that this release never runs.

    Args:
        tool: Name of the tool.
        action: The action, spelled as in ``TOOLS``.
        arguments: Every parameter of the call, defaults included.
    """
    rule = TOOLS[tool][action]
    if (rule.alias_of or action) in EXCLUDED.get(tool, frozenset()):
        return True

    if rule.sub is not None:
        value = arguments.get(rule.sub.parameter)
        names = EXCLUDED_SUB_ACTIONS.get((tool, action), frozenset())
        if isinstance(value, str) and value.split():
            # The first word is enough: "delete FILE" carries its target along.
            return _match(value.split()[0], names) is not None
        return False

    if tool != "playlist":
        return False
    if action == "add":  # replace swaps a track, so it also removes one
        return bool(arguments.get("replace"))
    if action == "sort":  # in_place empties the playlist and fills it again
        return bool(arguments.get("in_place"))
    if action == "create":  # inside a folder, a failed move deletes the new playlist
        return bool(arguments.get("name")) and bool(arguments.get("folder"))
    return False


def authorize(tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Check one tool call and return the arguments to run it with.

    Args:
        tool: Name of the tool.
        arguments: Every parameter of the call, defaults included.

    Returns:
        A copy of ``arguments`` where the action and the sub-action have the
        exact spelling that was checked.

    Raises:
        DestructiveOperationDenied: The call asks for an operation that this
            release never runs.
        PolicyDenied: The call is not a read, or the table does not know it.
        PolicyError: The server runs in a mode this function does not know.
    """
    if not isinstance(current_mode(), Mode):
        raise PolicyError("no rules exist for this mode")
    if tool == OPERATION:
        return _authorize_operation(arguments)

    rules = TOOLS.get(tool, {})
    requested = arguments.get("action")
    action = _match(requested, rules)
    if action is None:
        known = f" Read actions: {', '.join(read_actions(tool))}." if rules else ""
        raise PolicyDenied(
            f"{_shown(tool)} has no action '{_shown(requested)}'; nothing was run.{known}"
        )
    rule = rules[action]
    if is_excluded(tool, action, arguments):
        destructive.deny()
    if is_change(tool, action):
        return _authorize_change(tool, action, arguments)
    # An excluded call would be refused below as well: this check does not
    # depend on the one above.
    if rule.access is not Access.READ:
        raise _refusal(tool, action, rule.access)

    checked = dict(arguments)
    checked["action"] = action
    if rule.sub is not None:
        checked[rule.sub.parameter] = _check_sub_action(
            tool, action, rule.sub, arguments.get(rule.sub.parameter)
        )

    for name in EFFECT_PARAMETERS:
        value = arguments.get(name)
        # "none" is how the tools spell "no export".
        if not value or (name == "export" and _match(value, ("none", "")) is not None):
            continue
        raise PolicyDenied(
            f"{tool} action '{action}' was not run (changes capability): this server is "
            f"read-only and does not accept '{name}'."
        )
    if "export" in checked:
        checked["export"] = "none"
    return checked


# What can be prepared in the mode with confirmed writes, and the parameters that each one
# reads. Preparing writes nothing: only an approval of ``operation`` leads to a write.
CHANGES: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = MappingProxyType(
    {
        "playlist": MappingProxyType(
            {"create": ("name", "description"), "add": ("playlist", "track")}
        )
    }
)
# They only shape the answer of a read, so they promise nothing that would not happen.
# ``auto_add`` is here because no change adds a track to the library: the refusal names it.
_NO_EFFECT: Final = (
    "action",
    "limit",
    "offset",
    "format",
    "full",
    "fetch_explicit",
    "verify",
    "auto_add",
)


def is_change(tool: str, action: str) -> bool:
    """Whether this server prepares this action as a change that a person can approve."""
    return current_mode() is Mode.CONFIRMED_WRITES and action in CHANGES.get(tool, {})


def _authorize_change(tool: str, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Check the parameters of a change. Any other one that is set is refused, not ignored."""
    own = CHANGES[tool][action]
    checked: dict[str, Any] = {"action": action}
    for name, value in arguments.items():
        if name in _NO_EFFECT:
            continue
        if name == "dry_run":
            right = value is None or type(value) is bool
            value = value is True
        else:
            right = isinstance(value, str) or not value
        unset = not value or (name == "export" and _match(value, ("none",)) is not None)
        if not right or not (unset or name in own or name == "dry_run"):
            raise InvalidChange(f"{tool} action '{action}' does not accept this '{name}'.")
        if name in own or name == "dry_run":
            checked[name] = value or ("" if isinstance(value, str) or value is None else False)
    return checked


# The tool of the mode with confirmed writes, and all it can do. It is not in ``TOOLS``:
# it does not exist in the read-only mode, and none of its actions is a read or a write.
OPERATION: Final = "operation"
OPERATION_ACTIONS: Final = ("request_approval", "status", "cancel")
_OPERATION_ID_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _authorize_operation(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Check a call of ``operation``: its mode, its action, and its two arguments."""
    if current_mode() is not Mode.CONFIRMED_WRITES:
        raise PolicyDenied(
            f"{OPERATION} was not run (changes capability): this server is read-only."
        )
    action = _match(arguments.get("action"), OPERATION_ACTIONS)
    if action is None or set(arguments) != {"action", "operation_id"}:
        raise PolicyDenied(f"{OPERATION} has no such action; nothing was run.")
    operation_id = arguments["operation_id"]
    if not isinstance(operation_id, str) or not _OPERATION_ID_RE.fullmatch(operation_id):
        raise PolicyDenied(f"{OPERATION} needs the ID of an operation; nothing was run.")
    return {"action": action, "operation_id": operation_id}


# -- routes -------------------------------------------------------------------


class Route(Enum):
    """A way to the data of a read, and what it depends on."""

    LOCAL = "files of this server"
    MUSIC = "Music.app"  # macOS
    PUBLIC = "public iTunes Search"  # network, no credential
    DEVELOPER = "Apple Music catalog"  # network and tier 1 of ADR 0001
    USER = "Apple Music account data"  # network, account data on, tier 2 of ADR 0001
    WITHHELD = "account data outside /v1/me"  # refused whatever is stored
    WEB = "web player"  # disabled
    NO_PLAYER = "engine without a player"  # refused whatever the level


# The tier that a route needs, for the routes that need a credential.
_TIERS: Final[Mapping[Route, int]] = MappingProxyType({Route.DEVELOPER: 1, Route.USER: 2})

_MUSIC_OR_USER: Final = (Route.MUSIC, Route.USER)

# Every read, aliases left out. ``routes`` narrows a row by the other parameters.
ROUTES: Final[Mapping[str, Mapping[str, tuple[Route, ...]]]] = MappingProxyType(
    {
        "playlist": {
            "list": _MUSIC_OR_USER,
            "tracks": _MUSIC_OR_USER,
            "search": _MUSIC_OR_USER,
            "folders": (Route.MUSIC,),
            "path": (Route.MUSIC,),
        },
        "library": {
            "search": _MUSIC_OR_USER,
            "recently_played": (Route.USER,),
            "recently_added": (Route.USER,),
            "browse": _MUSIC_OR_USER,
            "favorites": (Route.MUSIC,),
            "replay": (Route.MUSIC,),
            "rate": (Route.MUSIC,),
            "snapshot": (Route.LOCAL,),
        },
        "catalog": {
            "search": (Route.DEVELOPER, Route.PUBLIC),
            "resolve": (Route.DEVELOPER,),
            "album_tracks": (Route.DEVELOPER,),
            "album_details": (Route.DEVELOPER,),
            "song_details": (Route.DEVELOPER,),
            "artist_details": (Route.DEVELOPER,),
            "genres": (Route.DEVELOPER,),
            "suggestions": (Route.DEVELOPER,),
        },
        "discover": {
            "recommendations": (Route.USER,),
            "heavy_rotation": (Route.USER,),
            # Its only address is in the catalog, where the user token never goes.
            "personal_station": (Route.WITHHELD,),
            "charts": (Route.DEVELOPER,),
            "top_songs": (Route.DEVELOPER,),
            "similar_artists": (Route.DEVELOPER,),
            "song_station": (Route.DEVELOPER,),
        },
        "playback": {"now_playing": (Route.MUSIC,)},
        "queue": {"list": (Route.WEB,)},
        "config": {
            "info": (Route.LOCAL,),
            "list-storefronts": (Route.DEVELOPER,),
            "audit-log": (Route.LOCAL,),
            "auth-status": (Route.LOCAL,),
        },
    }
)


def _text(value: object) -> str:
    return normalize(value) if isinstance(value, str) else ""


def routes(tool: str, action: str, arguments: Mapping[str, Any]) -> tuple[Route, ...]:
    """Return the routes of one authorized read.

    Args:
        tool: Name of the tool.
        action: Action, spelled as ``authorize`` returned it.
        arguments: The checked arguments. Some of them rule a route out.

    Returns:
        The routes, preferred first.
    """
    canonical = TOOLS[tool][action].alias_of or action
    found = ROUTES[tool][canonical]
    if tool == "library":
        if canonical == "browse" and _text(arguments.get("item_type")) not in ("songs", ""):
            return (Route.USER,)  # Music.app lists songs only
        if canonical == "search" and _text(arguments.get("types")) == "genre":
            return (Route.MUSIC,)  # Apple's library search has no genre filter
        if canonical == "rate" and not arguments.get("track") and arguments.get("artist"):
            return (Route.WEB,)  # favorite artists exist only in the web player's service
    if (tool, canonical) == ("catalog", "search"):
        songs = _text(arguments.get("types")) in ("songs", "")
        if not (songs and arguments.get("query")):
            return (Route.DEVELOPER,)
    if (tool, canonical) == ("playback", "now_playing"):
        if _text(arguments.get("engine")) == "api":
            return (Route.NO_PLAYER,)  # never another player in its place
        if _text(arguments.get("engine")) in ("safari", "chrome", "browser", "web"):
            return (Route.WEB,)
    return found


def _missing(route: Route, level: Level, music_app: bool) -> Optional[tuple[str, str]]:
    """Return the capability and the reason that rule a route out, or None.

    Credentials are left out: looking them up is I/O, so the caller does it last."""
    if route is Route.MUSIC and not music_app:
        return "Automation", "Music.app can be read on macOS only"
    if route is Route.WEB and not level.web:
        return "browser", capabilities.reason("web")
    if route in (Route.PUBLIC, Route.DEVELOPER, Route.USER) and not level.network:
        return "network", capabilities.reason("network")
    if route is Route.USER and not level.account:
        return "account", capabilities.reason("account")
    if route is Route.WITHHELD:
        return "account", (
            "the personal station is served from a catalog address that needs the Music "
            "User Token, and this server never sends that token there"
        )
    if route is Route.NO_PLAYER:
        return "playback", (
            "engine 'api' has no player, and no other one is read in its place; "
            "Music.app is read with engine='native'"
        )
    return None


def available_actions(tool: str, level: Level, music_app: bool) -> list[str]:
    """Return the reads of ``tool`` that this level and system can run at all.

    Args:
        tool: Name of the tool.
        level: The capability record in force.
        music_app: Whether Music.app can be reached on this system.

    Returns:
        Action names in table order. One that lacks only a credential is included:
        the user can add it while the server runs.
    """
    return [
        action
        for action in read_actions(tool)
        if any(_missing(r, level, music_app) is None for r in ROUTES[tool][action])
    ]


def check_routes(
    tool: str,
    arguments: Mapping[str, Any],
    level: Level,
    *,
    music_app: bool,
    tier: Callable[[], int],
) -> tuple[Route, ...]:
    """Refuse an authorized read that has no way to its data.

    Args:
        tool: Name of the tool.
        arguments: What ``authorize`` returned.
        level: The capability record in force.
        music_app: Whether Music.app can be reached on this system.
        tier: Reads the credential tier (ADR 0001). Called only when it decides.

    Returns:
        The routes that are available, preferred first.

    Raises:
        PolicyDenied: No route is available. The text gives each reason.
    """
    action = arguments["action"]
    usable: list[Route] = []
    why: list[tuple[str, str]] = []
    held: Optional[int] = None
    for route in routes(tool, action, arguments):
        problem = _missing(route, level, music_app)
        needed = _TIERS.get(route, 0)
        # A stored credential decides only when no earlier route needs none.
        if problem is None and needed and not usable:
            held = tier() if held is None else held
            if held < needed:
                problem = (
                    ("catalog credential", "no usable Apple developer credential is stored")
                    if held < 1
                    else ("account credential", "no Music User Token is stored")
                )
        if problem is None:
            usable.append(route)
        elif problem not in why:
            why.append(problem)
    if usable:
        return tuple(usable)
    names = ", ".join(name for name, _ in why)
    noun = "capability" if len(why) == 1 else "capabilities"
    raise PolicyDenied(
        f"{tool} action '{action}' was not run ({names} {noun}): "
        f"{'; '.join(reason for _, reason in why)}."
    )


# -- startup ------------------------------------------------------------------


def validate(tools: Iterable[str]) -> None:
    """Check that the policy is complete before the server answers anyone.

    Args:
        tools: Names of the tools that the server registered.

    Raises:
        PolicyError: The mode or a row is missing or has an unknown value, or
            the table and the registered tools do not match.
    """
    try:
        if not isinstance(current_mode(), Mode):
            raise PolicyError("unknown mode")
        expected = set(TOOLS)
        if current_mode() is Mode.CONFIRMED_WRITES:
            expected.add(OPERATION)
        if (registered := set(tools)) != expected:
            names = ", ".join(sorted(registered ^ expected))
            raise PolicyError(f"tools and policy do not match: {names}")
        for tool, rules in TOOLS.items():
            if not rules:
                raise PolicyError(f"{tool} has no actions")
            for action, rule in rules.items():
                _validate_rule(f"{tool} action '{action}'", rule, rules)
            if set(ROUTES[tool]) != set(read_actions(tool)) or not all(ROUTES[tool].values()):
                raise PolicyError(f"{tool} has a read without a route")
    except PolicyError:
        raise
    except Exception as exc:  # a malformed table can fail in any way: never start on it
        raise PolicyError(f"policy could not be read ({type(exc).__name__})") from exc


def _validate_rule(where: str, rule: Rule, rules: Mapping[str, Rule]) -> None:
    if not isinstance(rule, Rule) or not isinstance(rule.access, Access):
        raise PolicyError(f"{where} has no known access")
    if rule.alias_of and rules[rule.alias_of].access is not rule.access:
        raise PolicyError(f"{where} differs from the action it is an alias of")
    if rule.sub is None:
        return
    if not rule.sub.values or not all(isinstance(a, Access) for a in rule.sub.values.values()):
        raise PolicyError(f"{where} has a sub-action with no known access")
    if rule.sub.implicit and rule.sub.implicit not in rule.sub.values:
        raise PolicyError(f"{where} has an unknown implicit sub-action")


# -- what clients are told ----------------------------------------------------

_SUMMARY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "playlist": "Your playlists and playlist folders.",
        "library": "Your library.",
        "catalog": "Apple Music catalog, through Apple's official services.",
        "discover": "Personalized discovery and charts.",
        "playback": "What is playing now.",
        "queue": "The Up Next queue of a web player.",
        "config": "Server settings, sign-in state and activity log.",
    }
)

# (text, needs the network, needs a web player). A line that needs something the
# level does not reach is left out, so the text never promises more than it does.
_DETAILS: Final[Mapping[str, tuple[tuple[str, bool, bool], ...]]] = MappingProxyType(
    {
        "playlist": (
            ("list shows the playlists; filter narrows them.", False, False),
            (
                "tracks shows the songs of a playlist (name or ID), paged with limit and "
                "offset; sort_by only changes the order they are shown in.",
                False,
                False,
            ),
            ("search looks for query inside a playlist.", False, False),
            ("folders shows the folder tree and path where a playlist is (macOS).", False, False),
        ),
        "library": (
            (
                "search covers the user's own library only. types can be 'songs' (default), "
                "'artists', 'albums', 'all', or 'genre' (macOS: tracks whose genre matches "
                "query).",
                False,
                False,
            ),
            ("favorites lists the songs marked Favorite in Music.app (macOS).", False, False),
            (
                "replay reads the top songs in Replay playlists already in Music.app (macOS), "
                "in playlist order and without play counts. Use year='latest' for the most "
                "recent playlist, 'list' for available periods, or a year or 'all-time' for "
                "its matching playlist.",
                False,
                False,
            ),
            (
                "clean_only removes confirmed explicit songs and keeps unverified songs marked "
                "as Unknown. Online verification uses the official catalog with a developer "
                "credential.",
                False,
                False,
            ),
            ("rate needs rate_action='get': the rating of a track (macOS).", False, False),
            (
                "snapshot needs query='list' (saved snapshot files) or query='history' "
                "(recorded library changes) (macOS).",
                False,
                False,
            ),
        ),
        "catalog": (
            (
                "search is discovery: one query in, a ranked list out. Without a stored "
                "developer credential it finds songs only, through public iTunes Search; every "
                "other action needs that credential.",
                True,
                False,
            ),
            (
                "For songs, clean_only removes confirmed explicit results and leaves unverified "
                "results marked as Unknown. An unrated catalog song is unverified.",
                True,
                False,
            ),
            (
                "resolve turns identifiers into catalog IDs; use it instead of repeated "
                "searches. resolve(isrcs=...) is exact, 25 per request. resolve(tracks=...) "
                "matches titles and artists and reports how sure each match is, one request "
                "per track, capped at 25 (raise with max_tracks). limit cuts the rows of the "
                "answer.",
                True,
                False,
            ),
        ),
        "discover": (
            (
                "song_station returns the details of a station; it does not play it.",
                True,
                False,
            ),
            (
                "Every action needs a stored developer credential.",
                True,
                False,
            ),
        ),
        "playback": (
            (
                "Reports the track and the player state. Music.app is the native player (macOS).",
                False,
                False,
            ),
            (
                "engine='safari' reads Apple Music in Safari instead, only if a tab is already "
                "open and signed in; it is never opened. Chrome is not read.",
                True,
                True,
            ),
        ),
        "queue": (
            (
                "list shows Up Next (▶ marks the current item; indices are 0-based). It reads "
                "Apple Music in Safari (macOS), only if a tab is already open and signed in; it "
                "is never opened. Chrome is not read.",
                True,
                True,
            ),
        ),
        "config": (
            (
                "info: version, level, mode, storefront and what is stored. auth-status: what this "
                "server may reach and which permissions that needs, without asking macOS or "
                "Apple. audit-log: past changes made by this server.",
                False,
                False,
            ),
        ),
    }
)


_PREPARES: Final = (
    "It changes nothing in Apple Music by itself. create (name, description) and add "
    "(playlist, track) only prepare a change and return its preview and operation_id; the "
    "change is made only if the person at the Mac approves it through the operation tool. "
    "With dry_run=True they return the preview alone. create makes an empty playlist and "
    "stops if the name is taken. For add, playlist is an ID from list, or a name that only "
    "one playlist has; track is one or more exact track IDs, separated by commas, at most "
    "25. A track that is not in the library refuses the whole request, also with auto_add."
)


def describe(tool: str, level: Level, music_app: bool = True) -> str:
    """Return the tool description for this mode, permission level and system."""
    details = [
        text
        for text, network, web in _DETAILS[tool]
        if (level.network or not network) and (level.web or not web)
    ]
    effect = (
        "Read-only: it changes nothing in Apple Music. The server still updates its own "
        "cache and audit log."
    )
    if current_mode() is Mode.CONFIRMED_WRITES and tool in CHANGES:
        effect = _PREPARES
    return " ".join(
        [
            _SUMMARY[tool],
            effect,
            f"Answers are JSON: ok, code, message, data.items, meta. {TRUST_NOTICE} "
            f"limit is 1 to {MAX_LIMIT}; meta.more says whether rows are left.",
            f"Actions: {', '.join(available_actions(tool, level, music_app))}.",
            *details,
        ]
    )
