"""Which reviewed commit this process runs, and its place in the installation.

``scripts/install_local.py`` builds each installation in a folder of its own and writes
a receipt at the top of its Python environment. This module reads that receipt. It never
guesses from the working directory or from a Git checkout: without a receipt the commit
is unknown, which is normal in development, and a damaged receipt is an error.

It also holds the lock that keeps an update away from a running server. Both sides use
the file ``lock`` at the top of the installation. The credential store has another lock,
for another purpose.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Optional

from . import __version__

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: no installation, so no lock
    fcntl = None  # type: ignore[assignment]

RECEIPT_NAME: Final = "applemusic-mcp-secure.json"
RECEIPT_SCHEMA: Final = 1
_RECEIPT_MAX_BYTES: Final = 1024 * 1024

# At the top of the installation. scripts/install_local.py uses the same names.
LOCK_NAME: Final = "lock"
CURRENT_NAME: Final = "current"
RECOVERY_NAME: Final = "recovery-required.json"
# The installer starts the new version while it holds the lock itself. It passes the
# open lock on, and this variable says which descriptor it is.
LOCK_FD_VARIABLE: Final = "APPLEMUSIC_MCP_INSTALL_LOCK_FD"

_READ: Final = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


class InstallationError(Exception):
    """The installation is damaged or busy. The text is safe to show."""


@dataclass(frozen=True)
class Provenance:
    """What this process runs.

    Attributes:
        version: The version of the package.
        commit: The full commit it was installed from, None in development.
    """

    version: str
    commit: Optional[str]


def _read_private(path: Path) -> bytes:
    """Read a file that only this user can have written.

    Raises:
        FileNotFoundError: There is no such file.
        InstallationError: It is a link, too large, or others can write it.
    """
    try:
        fd = os.open(path, _READ)
    except FileNotFoundError:
        raise
    except OSError:
        raise InstallationError(f"The installation file {path.name} cannot be read.") from None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        # Windows has no getuid and no installation either.
        owner = getattr(os, "geteuid", lambda: info.st_uid)()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise InstallationError(f"The installation file {path.name} is not private.")
        data = file.read(_RECEIPT_MAX_BYTES + 1)
    if len(data) > _RECEIPT_MAX_BYTES:
        raise InstallationError(f"The installation file {path.name} is too large.")
    return data


def current(prefix: Optional[Path] = None) -> Provenance:
    """Return the version and commit of the running package.

    Args:
        prefix: The top of the Python environment. Only tests pass their own.

    Raises:
        InstallationError: There is a receipt, and it is damaged or of another version.
    """
    path = (prefix or Path(sys.prefix)) / RECEIPT_NAME
    try:
        data = _read_private(path)
    except FileNotFoundError:
        return Provenance(__version__, None)
    damaged = InstallationError("The receipt of this installation is damaged. Install it again.")
    try:
        receipt = json.loads(data)
        schema, commit, version = receipt["schema"], receipt["commit"], receipt["version"]
    except (ValueError, KeyError, TypeError):
        raise damaged from None
    if type(schema) is not int or schema != RECEIPT_SCHEMA:
        raise damaged
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise damaged
    if version != __version__:
        raise damaged
    return Provenance(__version__, commit)


# Open for the life of the process: closing it would give the lock up.
_held: Optional[int] = None


def hold(prefix: Optional[Path] = None) -> None:
    """Keep updates away for as long as this process runs. Nothing to do in development.

    Args:
        prefix: The top of the Python environment. Only tests pass their own.

    Raises:
        InstallationError: The installation is damaged, being changed, or another
            version took over between the launcher and this call.
    """
    global _held
    prefix = prefix or Path(sys.prefix)
    if current(prefix).commit is None or _held is not None:
        return
    # <root>/generations/<name>/venv
    root, generation = prefix.parents[2], prefix.parent.name
    if fcntl is None:  # pragma: no cover - the installer refuses such a system
        raise InstallationError("This system cannot lock the installation.")
    try:
        fd = os.open(root / LOCK_NAME, _READ)
    except OSError:
        raise InstallationError("The installation has no usable lock. Install it again.") from None
    try:
        if _passed_on(fd):
            os.close(fd)
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            raise InstallationError(
                "The installation is being changed. Try again when that has ended."
            ) from None
        # Only now is the answer final: an update could have ended since the launcher
        # looked, and it may have moved the credentials to another Python.
        if (root / RECOVERY_NAME).exists():
            raise InstallationError(
                "An update stopped halfway. Follow the recovery steps in docs/local-install.md."
            )
        try:
            chosen = _read_private(root / CURRENT_NAME).decode("ascii", "replace").strip()
        except FileNotFoundError:
            chosen = ""
        if chosen != generation:
            raise InstallationError("Another version was installed meanwhile. Start again.")
    except InstallationError:
        os.close(fd)
        raise
    _held = fd


def _passed_on(fd: int) -> bool:
    """Whether the installer started this process and gave it its own open lock."""
    text = os.environ.get(LOCK_FD_VARIABLE, "")
    if not text.isdecimal():
        return False
    try:
        return os.path.samestat(os.fstat(int(text)), os.fstat(fd))
    except (OSError, OverflowError):
        return False
