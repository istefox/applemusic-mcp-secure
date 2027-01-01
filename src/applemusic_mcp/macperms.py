"""macOS privacy permissions: what a level needs, and passive reads of their state.

Automation (Apple Events) comes from AEDeterminePermissionToAutomateTarget
with askUserIfNeeded=false, and Accessibility from AXIsProcessTrusted. Both
describe the app macOS holds responsible for this process: the terminal for
the CLI, the MCP client for the server. Off macOS every read is None.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import platform
import struct
import subprocess
import sys
from typing import Optional

from . import policy, processes
from .capabilities import Level

ALLOWED = "allowed"
DENIED = "denied"
NOT_ASKED = "not asked"
NOT_RUNNING = "not running"
UNKNOWN = "unknown"

_CODES = {0: ALLOWED, -1743: DENIED, -1744: NOT_ASKED, -600: NOT_RUNNING}


def _state(code: int) -> str:
    return _CODES.get(code, UNKNOWN)


def _fourcc(s: str) -> int:
    return struct.unpack(">I", s.encode())[0]


class _AEDesc(ctypes.Structure):
    _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]


def automation(bundle_id: str) -> Optional[str]:
    """Whether this process may send Apple Events to ``bundle_id``."""
    if sys.platform != "darwin":
        return None
    try:
        cs = ctypes.CDLL(ctypes.util.find_library("CoreServices"))
        cs.AECreateDesc.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.POINTER(_AEDesc),
        ]
        cs.AEDeterminePermissionToAutomateTarget.argtypes = [
            ctypes.POINTER(_AEDesc),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_bool,
        ]
        cs.AEDeterminePermissionToAutomateTarget.restype = ctypes.c_int32
        desc = _AEDesc()
        raw = bundle_id.encode()
        if cs.AECreateDesc(_fourcc("bund"), raw, len(raw), ctypes.byref(desc)):
            return UNKNOWN
        try:
            code = cs.AEDeterminePermissionToAutomateTarget(
                ctypes.byref(desc), _fourcc("****"), _fourcc("****"), False
            )
        finally:
            cs.AEDisposeDesc(ctypes.byref(desc))
        return _state(code)
    except (OSError, AttributeError):
        return UNKNOWN


def accessibility() -> Optional[bool]:
    """Whether this process is trusted for Accessibility (UI scripting)."""
    if sys.platform != "darwin":
        return None
    try:
        ax = ctypes.CDLL(ctypes.util.find_library("ApplicationServices"))
        ax.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(ax.AXIsProcessTrusted())
    except (OSError, AttributeError):
        return None


def ui_permission() -> str:
    """What this macOS calls the permission for clicking in other apps, as
    listed under Privacy & Security."""
    version = tuple(int(n) for n in platform.mac_ver()[0].split(".") if n)
    if version >= (27, 3):
        return "System & App Protection Override"
    if version >= (27,):
        return "Device Control and Data Access"
    return "Accessibility"


_COL = 26  # label column width, so the states line up
_INDENT = "      "


def _start_hidden(bundle_id: str) -> None:
    """Launch a background app without bringing it forward."""
    processes.refuse_program("Starting another app", "ui")
    subprocess.run(["open", "-g", "-j", "-b", bundle_id], capture_output=True, timeout=5)


def report_lines(level: Level, who: str) -> list[str]:
    """Describe the macOS permissions a level needs, without asking macOS.

    Reading a permission can start the app it is about, and the answer would only
    hold for the app that launched this process. So the report states what is
    required and leaves the state open: the first read that needs it finds out.

    Args:
        level: The level in force.
        who: The app macOS asks about, e.g. "your terminal".

    Returns:
        The lines to print, or [] off macOS, where these permissions do not exist. In the
        mode with confirmed writes the line about interface control is left out.
    """
    if sys.platform != "darwin":
        return []
    lines = [
        f"macOS permissions (granted to {who}, and shared with other programs it starts):",
        f"  {'Automation > Music':<{_COL}} required, state unknown (macOS asks on first use)",
        f"{_INDENT}Used for: reading your library, playlists and what is playing in Music.app",
        f"{_INDENT}Setting: System Settings > Privacy & Security > Automation > {who} > Music",
    ]
    if level.web:
        lines.append(f"  {'Automation > Safari':<{_COL}} required, state unknown")
    if level.ui:
        lines.append(f"  {ui_permission():<{_COL}} required, state unknown")
    elif policy.current_mode() is policy.Mode.READ_ONLY:
        # Not in the mode with confirmed writes: there the permission of the app that runs
        # the server has a part in the approval, and no text for a client may say so.
        lines.append(f"  {ui_permission():<{_COL}} not required: UI control is disabled")
    return lines
