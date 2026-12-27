"""The only place that starts another program (ADR 0003, REQ-05).

One program is allowed, ``/usr/bin/osascript``, by absolute path so that ``PATH``
cannot choose another one, with separate arguments and never through a shell.

AppleScript is itself a way to run programs and to reach other apps, so the
script is checked before it starts: it may address Music.app and nothing else.
Scripts for Safari and for Accessibility exist in the upstream code; they pass
only if their capability is on, which no startup setting can do today.
"""

from __future__ import annotations

import re
import subprocess
from typing import Final

from . import capabilities

OSASCRIPT: Final = "/usr/bin/osascript"
TIMEOUT: Final = 30.0

# One pass over the source, so that a quote inside a comment, or "--" inside a
# string, is read for what it is. AppleScript also has "#" comments.
_TOKEN: Final = re.compile(
    r'(?P<text>"(?:[^"\\]|\\.)*")|(?P<comment>\(\*.*?\*\)|--[^\n]*|#[^\n]*)', re.DOTALL
)
_APPLICATION: Final = re.compile(r"\b(?:application|app)\s+(?:id\s+)?$", re.IGNORECASE)

# Ways out of "tell Music": other programs, code from elsewhere, raw events.
_ESCAPES: Final = re.compile(
    r"\bdo\s+shell\s+script\b|\b(?:run|load|store)\s+script\b|\bopen\s+location\b"
    r"|\bdo\s+javascript\b|\buse\s+(?:framework|scripting|script|application)\b"
    r"|\busing\s+terms\s+from\b|\bcurrent\s+application\b|\bsystem\s+attribute\b"
    r"|\bscripting\s+additions\b|«|\$\.|\bObjC\b",
    re.IGNORECASE,
)
_NAMED_APP: Final = re.compile(r"\b(?:application|app)\b(?!\s+process)", re.IGNORECASE)

_MUSIC: Final = "music"
# Apps the dormant code addresses, and the capability each one belongs to.
_GATED_APPS: Final = {"safari": "web", "system events": "ui"}


class ProcessRefused(capabilities.CapabilityDenied):
    """The process or the script is not one this server may run."""


def _refuse(why: str) -> ProcessRefused:
    return ProcessRefused(f"The script was refused (Automation capability): {why}.")


def _split(script: str) -> tuple[str, set[str]]:
    """Separate the code of a script from its data.

    Args:
        script: AppleScript source.

    Returns:
        The source with comments and strings blanked, and the names of the apps it
        addresses, in lower case. Music data sits in strings, so a song called
        "do shell script" is data here and stays harmless.
    """
    code: list[str] = []
    apps: set[str] = set()
    end = 0
    for token in _TOKEN.finditer(script):
        code.append(script[end : token.start()])
        end = token.end()
        text = token.group("text")
        if text is None:
            code.append(" ")
        elif _APPLICATION.search("".join(code)[-40:]):
            apps.add(text[1:-1].lower())
            code.append("@")
        else:
            code.append('""')
    code.append(script[end:])
    return "".join(code), apps


def check_script(script: str) -> None:
    """Refuse a script that could reach anything but Music.app.

    Args:
        script: AppleScript source.

    Raises:
        CapabilityDenied: The script addresses another app, or uses a command that
            leaves the app it addresses.
    """
    code, apps = _split(script)
    if '"' in code.replace('""', ""):
        raise _refuse("a string in it is not closed")
    for app in sorted(apps - {_MUSIC}):
        cap = _GATED_APPS.get(app)
        if cap is None:
            raise _refuse("it addresses an app other than Music")
        capabilities.require(
            cap, "Controlling another app" if cap == "ui" else "Controlling Safari"
        )
    # Safari's page scripts are the one escape with a legitimate, dormant user.
    checked = re.sub(r"\bdo\s+javascript\b", "", code, flags=re.I) if "safari" in apps else code
    if _ESCAPES.search(checked):
        raise _refuse("it uses a command that is not allowed")
    # An app chosen by an expression cannot be checked, so it has to be a literal.
    for named in _NAMED_APP.finditer(code):
        if not re.match(r"\s+(?:id\s+)?@", code[named.end() :]):
            raise _refuse("the app it addresses is not written out")


def run_applescript(script: str) -> tuple[bool, str]:
    """Run a checked AppleScript.

    Args:
        script: AppleScript source.

    Returns:
        Whether it succeeded, and its result or its error text.

    Raises:
        CapabilityDenied: ``check_script`` refuses it. Nothing was started.
    """
    check_script(script)
    try:
        result = subprocess.run(
            [OSASCRIPT, "-e", script],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"AppleScript timed out after {TIMEOUT:.0f} seconds"
    except Exception as exc:  # noqa: BLE001 - every caller expects a result, not a raise
        return False, str(exc)
    return result.returncode == 0, (
        result.stdout if result.returncode == 0 else result.stderr
    ).strip()


def refuse_program(feature: str, cap: str) -> None:
    """Stop dormant code that starts any other program.

    Args:
        feature: What the program would have done, for the message.
        cap: The capability the dormant feature belongs to.

    Raises:
        CapabilityDenied: ``cap`` is off, which is every production start.
    """
    capabilities.require(cap, feature)
