"""The short child process that reads two macOS permission checks (ADR 0002).

``processes.read_host_permissions`` starts this file on its own, without the package. A
process that is already running can keep an old answer of ``AXIsProcessTrusted``, so each
reading needs a new one. It takes no argument, no input and no variable, prints one line and
ends. Neither check asks for a permission or sends anything.
"""

from __future__ import annotations

import ctypes
import sys

_FRAMEWORKS = "/System/Library/Frameworks/"
_WORDS = {0: "false", 1: "true"}


def line(trusted: int, posts: int) -> str:
    """Return the one line of the answer.

    Args:
        trusted: What ``AXIsProcessTrusted`` returned.
        posts: What ``CGPreflightPostEventAccess`` returned.

    Returns:
        The line, with its end.

    Raises:
        KeyError: A value is not 0 or 1. The process then ends with an error.
    """
    return f'{{"controls_interface": {_WORDS[trusted]}, "posts_events": {_WORDS[posts]}}}\n'


def _read(framework: str, name: str) -> int:
    check = getattr(ctypes.CDLL(f"{_FRAMEWORKS}{framework}.framework/{framework}"), name)
    # One byte, as macOS defines it: read as a C int, the rest could be anything.
    check.restype, check.argtypes = ctypes.c_ubyte, []
    return int(check())


def main(arguments: list[str]) -> int:
    """Read both checks once.

    Args:
        arguments: The arguments of the process. There must be none.

    Returns:
        The exit code.
    """
    if arguments:
        return 64
    trusted = _read("ApplicationServices", "AXIsProcessTrusted")
    sys.stdout.write(line(trusted, _read("CoreGraphics", "CGPreflightPostEventAccess")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
