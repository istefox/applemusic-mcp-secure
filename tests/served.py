"""What a client gets for a call, and the text behind it.

A client reads a constant for every refusal and failure (ADR 0004). The reason stays on
this computer: in the log for a refusal, in the result of the function for a failure. The
tests that check which reason it was read it here, from the same, single, call.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

from applemusic_mcp import safe_output, server


def answer(tool: str, **arguments: Any) -> tuple[str, str]:
    """Call a tool as MCP does.

    Args:
        tool: Name of the tool.
        **arguments: Its arguments.

    Returns:
        The text a client gets, and the text behind it, which it doesn't.
    """
    behind: list[str] = []
    real_serialize, real_info = safe_output.serialize, server.log.info

    def serialize(result: object, call: safe_output.Call) -> str:
        behind.append(str(result))
        return real_serialize(result, call)

    def info(message: str, *values: Any, **options: Any) -> None:
        if message == "%s":  # the one line of a refusal
            behind.append(f"Error: {values[0]}")
        real_info(message, *values, **options)

    with patch.object(safe_output, "serialize", serialize), patch.object(server.log, "info", info):
        sent = server._registered_tools[tool][0](**arguments)
    assert len(behind) == 1, behind
    return sent, behind[0]


def is_constant(sent: str, *codes: str) -> bool:
    """Whether a client got one of these errors, with its fixed text and nothing else.

    Args:
        sent: The text a client gets.
        *codes: The codes it may have.

    Returns:
        True when it is exactly that constant.
    """
    decoded = json.loads(sent)
    code, limit = decoded["code"], decoded["meta"]["limit"]
    return code in codes and sent == safe_output.failure(code, limit)


def refusal(tool: str, **arguments: Any) -> str:
    """Call a tool that must fail with a constant.

    Args:
        tool: Name of the tool.
        **arguments: Its arguments.

    Returns:
        The reason, which the client doesn't get.
    """
    sent, reason = answer(tool, **arguments)
    assert is_constant(sent, *(set(safe_output.MESSAGES))), sent
    return reason


def rows(sent: str) -> list[dict[str, Any]]:
    """Return the rows of an answer that worked.

    Args:
        sent: The text a client gets.

    Returns:
        The content of ``data.items``.
    """
    decoded = json.loads(sent)
    assert decoded["code"] == "ok", sent
    items: list[dict[str, Any]] = decoded["data"]["items"]
    return items
