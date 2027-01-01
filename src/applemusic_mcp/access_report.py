"""What this server may reach right now, as text for ``status`` (ADR 0003).

The command line and the ``config`` tool print the same report. It is built from
the startup settings and this server's own files. With the network on it also looks up
whether the login keychain holds the credentials. It opens no app, sends no request
and asks for no permission. So it states what is required and never claims a
permission is granted.
"""

from __future__ import annotations

from typing import Any, Final

from . import auth, capabilities, macperms, policy, redaction
from .capabilities import Level
from .credential_store import PRIVATE_KEY, CredentialMissing

# What each credential tier of ADR 0001 stands for.
_TIERS: Final = (
    "no usable Apple developer credential",
    "Apple developer credential",
    "Apple developer credential and Music User Token",
)

# Off at every level: these change something, or belong to a route that is off.
_ALWAYS_OFF: Final = (
    ("Playback, queue and AirPlay control", "this server is read-only"),
    ("Library and playlist changes", "this server is read-only"),
)


def _row(name: str, problem: str, note: str) -> str:
    return f"  {name}: disabled ({problem})" if problem else f"  {name}: enabled ({note})"


def _routes(level: Level, *, music_app: bool, tier: int) -> list[tuple[str, str, str]]:
    """Every route as (name, why it is off or "", what it needs)."""
    no_network = "" if level.network else capabilities.reason("network")
    no_key = no_network or ("" if tier >= 1 else "no usable Apple developer credential is stored")
    no_user = no_network or ("" if level.account else capabilities.reason("account"))
    no_user = no_user or no_key or ("" if tier >= 2 else "no Music User Token is stored")
    return [
        (
            "Music.app",
            "" if music_app else "Music.app can be read on macOS only",
            "needs Automation permission for Music",
        ),
        ("Public iTunes Search", no_network, "no credential needed"),
        ("Apple Music catalog", no_key, "uses the developer credential"),
        ("Apple Music account data", no_user, "uses the Music User Token"),
        (
            "Safari, Chrome and web sign-in",
            "" if level.web else capabilities.reason("web"),
            "needs a browser",
        ),
        (
            "Accessibility control",
            "" if level.ui else capabilities.reason("ui"),
            "needs Accessibility permission",
        ),
        *((name, why, "") for name, why in _ALWAYS_OFF),
    ]


def route_lines(level: Level, *, music_app: bool, tier: int) -> list[str]:
    """Describe every route, whether it is on, and what it needs.

    Args:
        level: The capability record in force.
        music_app: Whether Music.app can be reached on this system.
        tier: Credential tier of ADR 0001 (0, 1 or 2).

    Returns:
        One line for each route.
    """
    return [_row(*route) for route in _routes(level, music_app=music_app, tier=tier)]


def mode(level: Level) -> str:
    """The engine mode in force: the saved one, or "auto" when it can't be used."""
    try:
        saved = str(auth.get_user_preferences().get("mode") or "auto").lower()
    except (OSError, RuntimeError, ValueError, AttributeError):
        return "auto"
    return saved if saved in capabilities.allowed_modes(level) else "auto"


def mode_line(level: Level) -> str:
    """Describe the saved engine mode, and say so when it is not honoured."""
    try:
        saved = str(auth.get_user_preferences().get("mode") or "auto").lower()
    except (OSError, RuntimeError, ValueError, AttributeError):
        return "Mode: auto (the saved preferences could not be read)"
    if saved in capabilities.allowed_modes(level):
        return f"Mode: {saved}"
    # Not repeated as it is: the value comes from a file, and it reaches the model.
    shown = saved if saved in ("api", "web", "safari", "chrome") else "an unknown value"
    return f"Mode: auto (the saved mode, {shown}, is ignored: it is not available here)"


def access_line() -> str:
    """Say whether this server can change something in Apple Music."""
    if policy.current_mode() is policy.Mode.READ_ONLY:
        return "Access: read-only (this server changes nothing in Apple Music)"
    return "Access: changes need the approval of the person at the Mac, one at a time"


def report(level: Level, who: str) -> str:
    """Build the whole report.

    Args:
        level: The capability record in force.
        who: The app that macOS grants permissions to, e.g. "your terminal".

    Returns:
        The report, several lines.
    """
    # Imported late: the platform check lives there, and tests replace it there.
    from . import applescript

    try:
        tier = auth.official_tier()
        held = f"{_TIERS[tier]} (login keychain, not checked with Apple)"
        if not level.network:
            held = "not looked up (this level uses none)"
        elif tier < 1:
            problem = auth.credential_problem(PRIVATE_KEY)
            # "None" would send the user to import again a key that is there.
            if problem is not None and not isinstance(problem, CredentialMissing):
                held = f"could not be read ({redaction.safe_text(problem)})"
    except (OSError, RuntimeError, ValueError) as exc:
        tier, held = 0, f"could not be read ({redaction.safe_text(exc)})"
    origin = "set when the server started" if level.explicit else "the default"
    lines = [
        f"Permission level: {level.name} ({origin})",
        access_line(),
        mode_line(level),
        f"Credentials: {held}",
        "",
        "Routes:",
        *route_lines(level, music_app=applescript.is_available(), tier=tier),
    ]
    if permissions := macperms.report_lines(level, who):
        lines += ["", *permissions]
    return "\n".join(lines)


def rows(level: Level) -> list[dict[str, Any]]:
    """The facts of the report that a client gets: no reasons, and no error text.

    Args:
        level: The capability record in force.

    Returns:
        One row for the settings, then one for each route.
    """
    from . import applescript

    try:
        tier = auth.official_tier()
    except (OSError, RuntimeError, ValueError):
        tier = 0  # a store that can't be read opens no route
    routes = _routes(level, music_app=applescript.is_available(), tier=tier)
    return [
        {"type": "access", "level": level.name, "mode": mode(level), "tier": tier},
        *({"type": "route", "name": name, "enabled": not problem} for name, problem, _ in routes),
    ]
