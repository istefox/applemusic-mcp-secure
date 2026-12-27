"""The token of Apple's web player is never fetched, stored or used (ADR 0001, 3.2)."""

import ast
from pathlib import Path

import pytest
import responses

import applemusic_mcp
from applemusic_mcp import amp_api, auth
from applemusic_mcp.credential_store import CredentialMissing


@responses.activate
def test_no_key_does_not_fall_back_to_the_web_player():
    # No address is registered, so any request would fail with another error.
    with pytest.raises(CredentialMissing):
        auth.get_developer_token()
    assert auth.has_developer_token() is False
    assert len(responses.calls) == 0


@responses.activate
def test_web_route_stops_before_any_request(signed_in):
    """Also with both credentials: they are not for this route."""
    signed_in.calls.clear()
    with pytest.raises(amp_api.WebRouteUnavailable, match="Nothing was sent"):
        amp_api.list_playlists()
    assert len(responses.calls) == 0
    assert signed_in.calls == []


def test_no_module_looks_for_the_web_player_token():
    for path in Path(applemusic_mcp.__file__).parent.glob("*.py"):
        names = {
            n.name for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.FunctionDef)
        }
        assert not [n for n in names if "harvest" in n or n == "resolve_web_token"], path.name
