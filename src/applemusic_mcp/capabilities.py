"""What this server may reach, fixed by the user at launch (ADR 0003).

The level comes from the MCP client config (``serve --level api``) or from
``APPLEMUSIC_LEVEL``, never from the model. It is resolved once and then frozen:
a tool call, a saved preference or a later change of the environment cannot
widen it, so text inside a track or playlist name cannot either.

  music   Music.app through Automation. No network. The default.
  api     + public iTunes Search and the catalog of Apple's official Music API.

``web`` and ``full`` are old names that now mean ``api``. The Safari and Chrome
players and Accessibility control have no startup setting that turns them on:
their code is still here for upstream compatibility, behind ``require``. The same
goes for personal data online: ADR 0001 (D3) admits a Music User Token only from a
sign-in that passed its gate, and there is no such sign-in yet. A token found in a
file or in the environment has no known origin, so it is never read.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Mapping

LEVELS: Final = ("music", "api")
DEFAULT_LEVEL: Final = "music"
# Old level names, kept so that an existing client config still starts.
DEPRECATED_LEVELS: Final[Mapping[str, str]] = MappingProxyType({"web": "api", "full": "api"})
ENV_LEVEL: Final = "APPLEMUSIC_LEVEL"
ENV_UI: Final = "APPLEMUSIC_ALLOW_UI"
ENV_USER_TOKEN: Final = "APPLEMUSIC_USER_TOKEN"  # retired by ADR 0001

# Everything else in ENV_UI counts as a request to turn UI control on. An unclear
# value has to stop the server: guessing "off" would hide a mistake from the user.
_UI_OFF: Final = ("", "0", "false", "no", "off")

# Why a capability is not there. The text states the fact and stops: it reaches
# the model, so it must not read as advice to get the capability turned on.
_REASONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "network": "network access is off at level '{level}', set when the server started",
        "web": "the browser routes (Safari, Chrome and web sign-in) are disabled in this version",
        "ui": "controlling apps through macOS Accessibility is disabled in this version",
        "account": (
            "personal data online is disabled in this version, which has no approved "
            "sign-in for it, and a saved Music User Token is not used"
        ),
    }
)
_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {"network": "network", "web": "browser", "ui": "Accessibility", "account": "account"}
)


class CapabilityDenied(RuntimeError):
    """Raised when a call needs something this server may not reach."""


@dataclass(frozen=True)
class Level:
    """The capability record of one server run.

    Attributes:
        name: Effective level.
        network: Whether HTTP requests may leave the process.
        web: Whether the Safari and Chrome players may be driven. ``resolve``
            never sets it.
        ui: Whether Accessibility may be used. ``resolve`` never sets it.
        explicit: Whether the user chose the level, rather than the default.
        account: Whether a Music User Token may be read and sent. ``resolve`` never
            sets it: it waits for the gate of ADR 0001, section 7.3.
    """

    name: str
    network: bool
    web: bool
    ui: bool
    explicit: bool
    account: bool = False


def resolve(level: str | None = None, ui: str | None = None) -> Level:
    """Build the record from raw settings, without side effects.

    Args:
        level: Requested level, or None when the user set none.
        ui: Raw value of the retired UI switch, or None.

    Returns:
        The record these settings stand for.

    Raises:
        ValueError: The level is empty or unknown, or UI control is requested.
            Starting anyway would ignore a setting the user believes in.
    """
    if (ui or "").strip().lower() not in _UI_OFF:
        raise ValueError(
            "Accessibility (--allow-ui, APPLEMUSIC_ALLOW_UI) cannot be turned on: "
            f"{_REASONS['ui']}. Remove the setting to start the server."
        )
    if level is None:
        return Level(DEFAULT_LEVEL, False, False, False, False)
    name = level.strip().lower()
    name = DEPRECATED_LEVELS.get(name, name)
    if name not in LEVELS:
        raise ValueError(f"Unknown level {level!r}. Choose one of: {', '.join(LEVELS)}.")
    return Level(name, name == "api", False, False, True)


def deprecation_notice(level: str | None) -> str:
    """Return the warning for an old level name, or "" when there is nothing to say."""
    name = (level or "").strip().lower()
    if name not in DEPRECATED_LEVELS:
        return ""
    return (
        f"applemusic-mcp-secure: level '{name}' is deprecated and now means "
        f"'{DEPRECATED_LEVELS[name]}'. Web players and UI control stay disabled."
    )


def user_token_notice() -> str:
    """Return the warning for a user token in the environment, or "" without one.

    ADR 0001 asks for it: the variable has no effect. The value is not repeated."""
    if not os.environ.get(ENV_USER_TOKEN, "").strip():
        return ""
    return f"applemusic-mcp-secure: {ENV_USER_TOKEN} is ignored: {_REASONS['account']}."


# The record of this process. Written once by ``freeze``; nothing resets it.
_frozen: Level | None = None


def freeze(level: str | None = None, *, allow_ui: bool = False) -> Level:
    """Resolve the settings of this process once and keep the result.

    Args:
        level: Value of ``--level``. It wins over the environment.
        allow_ui: Whether the retired ``--allow-ui`` was given.

    Returns:
        The record in force. After the first call the arguments change nothing.

    Raises:
        ValueError: The settings are not usable (see ``resolve``).
    """
    global _frozen
    if _frozen is None:
        requested = level if level is not None else os.environ.get(ENV_LEVEL)
        record = resolve(requested, "1" if allow_ui else os.environ.get(ENV_UI))
        # stderr only: on stdio transport stdout carries the MCP messages.
        for notice in (deprecation_notice(requested), user_token_notice()):
            if notice:
                print(notice, file=sys.stderr)
        _frozen = record
    return _frozen


def current() -> Level:
    """Return the record of this process, freezing it if nothing did yet."""
    return _frozen if _frozen is not None else freeze()


def allowed_modes(level: Level) -> tuple[str, ...]:
    """Return the ``mode`` preference values that ``level`` can honour."""
    modes = ("auto", "native")
    if level.network and level.account:  # this mode reads the library online
        modes += ("api",)
    if level.web:
        modes += ("safari", "chrome", "web")
    return modes


def reason(cap: str) -> str:
    """Return why ``cap`` ("network", "web", "ui" or "account") is off in this process."""
    return _REASONS[cap].format(level=current().name)


def denied_message(feature: str, cap: str) -> str:
    """Return the refusal text: what was refused, the capability and the reason."""
    return f"{feature} is not available ({_NAMES[cap]} capability): {reason(cap)}."


def require(cap: str, feature: str) -> None:
    """Raise ``CapabilityDenied`` unless ``cap`` is on.

    Args:
        cap: "network", "web", "ui" or "account".
        feature: What the caller was about to do, for the message.

    Raises:
        CapabilityDenied: The capability is off.
    """
    if not getattr(current(), cap):
        raise CapabilityDenied(denied_message(feature, cap))


def install_network_guard() -> bool:
    """Put the transport rules in front of every ``requests`` session.

    Application code sends through ``transport``. This is the backstop for a call
    that does not: it meets the same rules on ``requests.Session.request``.

    Returns:
        Always True, because the rules apply at every level.
    """
    from . import transport

    transport.install_guard()
    return True
