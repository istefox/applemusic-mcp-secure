"""Second barrier: operations that this release never starts, in any mode.

``policy`` decides what a client may ask for. This module does not know about
modes, permission levels, preferences or tools: code that deletes, replaces or
rewrites something calls ``deny`` as its first step and never gets further. The
two checks are independent, so a mistake in one does not open the other.

Call it as ``destructive.deny()``, always through the module, before anything is
resolved, validated with side effects, sent or repaired, and outside every
``try`` with a broad ``except``. ``tests/test_destructive_scan.py`` checks this.
"""

from __future__ import annotations

from typing import Final, NoReturn

from .redaction import get_logger

logger = get_logger(__name__)

MESSAGE: Final = "This operation is excluded from this release. Perform it manually in Music.app."


class DestructiveOperationDenied(RuntimeError):
    """An excluded operation was refused. The message is safe to show to anyone."""


def deny() -> NoReturn:
    """Refuse the operation that is about to start.

    It takes no arguments on purpose: a name, an ID or an error text that is
    never passed in cannot end up in a log or in a reply.

    Raises:
        DestructiveOperationDenied: Always.
    """
    log_refusal()
    raise DestructiveOperationDenied(MESSAGE)


def log_refusal() -> None:
    """Leave the one diagnostic line of a refusal.

    ``deny`` calls it. ``reset --all``, which is allowed but can refuse a
    directory, calls it directly. Nobody else needs it.
    """
    try:
        # One fixed line per refusal. Nothing goes to the audit log: that log
        # records changes, and here nothing changed.
        logger.warning("Excluded operation denied")
    except Exception:  # a broken log handler must not turn a refusal into a pass
        pass
