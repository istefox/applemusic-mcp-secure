"""The only place that starts another program (ADR 0003, REQ-05).

A read-only server starts one program, ``/usr/bin/osascript``, by absolute path so that
``PATH`` cannot choose another one, with separate arguments and never through a shell.

A server with confirmed writes (ADR 0002) also starts the window of the approval, a copy of the
running Python that reads two permission checks, and the constant scripts of ``music_app``.
What comes from a caller reaches them as an argument, never as part of a script.

AppleScript is itself a way to run programs and to reach other apps, so the
script is checked before it starts: it may address Music.app and nothing else.
Scripts for Safari and for Accessibility exist in the upstream code; they pass
only if their capability is on, which no startup setting can do today.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Optional

from . import capabilities

OSASCRIPT: Final = "/usr/bin/osascript"
TIMEOUT: Final = 30.0

WINDOW_TITLE: Final = "Apple Music MCP"
WINDOW_SECONDS: Final = 120
# The constant of ADR 0002. It names no app, and the text arrives as an argument: data only.
WINDOW_SCRIPT: Final = """on run argv
	set dialogTitle to item 1 of argv
	set dialogText to item 2 of argv
	set waitSeconds to (item 3 of argv) as integer
	set answer to display dialog dialogText with title dialogTitle buttons {"Cancel", "Approve"} default button "Cancel" cancel button "Cancel" with icon caution giving up after waitSeconds
	if (gave up of answer) is false and (button returned of answer) is "Approve" then return "approved"
	return "refused"
end run
"""  # noqa: E501 - byte for byte the constant of the ADR
HOST_TIMEOUT: Final = 2.0  # at most, with the end of a child that is too slow
_HOST_CLEANUP: Final = 0.1  # kept free of that time, to end the child
_HOST_READER: Final = Path(__file__).with_name("_host_permissions.py")
# Nothing of the environment of the server reaches the commands of write mode.
_BARE_ENVIRONMENT: Final = {"PATH": "/usr/bin:/bin", "LC_CTYPE": "UTF-8"}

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


def start_window(text: str) -> subprocess.Popen[str]:
    """Open the approval window, without waiting for it.

    Args:
        text: What it says.

    Returns:
        The process that draws it. It inherits no open file, so it can't hold a lock.

    Raises:
        OSError: It did not start.
    """
    return subprocess.Popen(
        [OSASCRIPT, "-e", WINDOW_SCRIPT, WINDOW_TITLE, text, str(WINDOW_SECONDS)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd="/",
        env=_BARE_ENVIRONMENT,
        close_fds=True,
        encoding="utf-8",
        errors="replace",
    )


def start_music(script: str, arguments: Sequence[str]) -> subprocess.Popen[bytes]:
    """Start one script of ``music_app``, without waiting for it.

    The caller has to end it: ``run_applescript`` can't be used for a write, because its
    answer doesn't tell a program that never started from one that was stopped halfway.

    Args:
        script: The constant source. It is checked like every other one.
        arguments: Its data. The first one must not start with a hyphen.

    Returns:
        The process. It inherits no open file, so it can't hold a lock.

    Raises:
        CapabilityDenied: ``check_script`` refuses the script. Nothing was started.
        OSError: It did not start.
        ValueError: An argument can't be passed to a program. Nothing was started.
    """
    check_script(script)
    return subprocess.Popen(
        [OSASCRIPT, "-e", script, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        # It can hold names. Whoever calls needs only the exit code.
        stderr=subprocess.DEVNULL,
        cwd="/",
        env=_BARE_ENVIRONMENT,
        close_fds=True,
    )


def read_host_permissions(limit: Optional[float] = None) -> Optional[bytes]:
    """Read two permission checks of the app that hosts this server, in a new process.

    It is a plain child, so macOS holds the same app responsible for it.

    Args:
        limit: Seconds that this call may take, if that is less than ``HOST_TIMEOUT``.

    Returns:
        What the child printed, or None when it did not start, end well or end in time.
        Without the time to end a child, none is started.
    """
    if not sys.executable or not os.path.isabs(sys.executable):
        return None
    allowed = HOST_TIMEOUT if limit is None else min(limit, HOST_TIMEOUT)
    if allowed <= _HOST_CLEANUP:
        return None
    until = time.monotonic() + allowed  # one moment for start, read and end together
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(_HOST_READER)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=_BARE_ENVIRONMENT,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    # Not ``subprocess.run``: after the signal it waits for the child without a limit, and
    # the caller has a window to close.
    try:
        left = until - _HOST_CLEANUP - time.monotonic()
        if left <= 0:  # the start took it all
            return None
        output, _ = child.communicate(timeout=left)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    finally:
        if child.returncode is None:
            child.kill()
            try:
                child.wait(max(0.0, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass  # Python collects it when it starts the next one
            if child.stdout is not None:
                child.stdout.close()
    # ``communicate`` can return late, for example after the Mac slept.
    return output if child.returncode == 0 and time.monotonic() <= until else None


def refuse_program(feature: str, cap: str) -> None:
    """Stop dormant code that starts any other program.

    Args:
        feature: What the program would have done, for the message.
        cap: The capability the dormant feature belongs to.

    Raises:
        CapabilityDenied: ``cap`` is off, which is every production start.
    """
    capabilities.require(cap, feature)
