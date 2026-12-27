"""The preflight of the live gate, against a simulated Apple. Nothing here is live."""

import importlib.util
import sys
from pathlib import Path

import pytest
import requests
import responses

from applemusic_mcp import redaction

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_live_env.py"
CATALOG = "https://api.music.apple.com/v1/catalog/us/search"
LIBRARY = "https://api.music.apple.com/v1/me/library/playlists"
FOUND = {"results": {"songs": {"data": [{"id": "1"}]}}}


@pytest.fixture
def check(monkeypatch, mock_config_dir):
    """The script's ``main``, loaded without running it."""
    monkeypatch.setattr("sys.path", list(sys.path))  # the script adds to it
    spec = importlib.util.spec_from_file_location("check_live_env", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


@pytest.fixture
def web():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


def test_ready(check, web, signed_in, mock_user_token, capsys):
    web.get(CATALOG, json=FOUND)
    web.get(LIBRARY, json={"data": []})
    assert check() == 0
    assert "Live API environment ready" in capsys.readouterr().out
    # The user token goes with the personal request only.
    sent = [call.request.headers.get("Music-User-Token") for call in web.calls]
    assert sent == [None, mock_user_token]


def test_nothing_stored(check, web, capsys):
    assert check() == 1
    out = capsys.readouterr().out
    assert "import-key" in out and "Music User Token" in out
    assert len(web.calls) == 0


def test_only_the_private_key(check, web, with_key, capsys):
    assert check() == 1
    out = capsys.readouterr().out
    assert "import-key" not in out and "Music User Token" in out
    assert len(web.calls) == 0


def test_locked_keychain(check, web, signed_in, capsys):
    signed_in.is_unlocked = False
    assert check() == 1
    assert "locked" in capsys.readouterr().out
    assert len(web.calls) == 0


@pytest.mark.parametrize(
    "answer, expected",
    [
        ({"json": {"results": {}}}, "found no known track"),
        ({"status": 500}, "HTTP 500"),
        ({"body": "<html>"}, "Catalog search failed"),
        ({"body": requests.exceptions.ConnectionError("no route")}, "no route"),
    ],
    ids=["nothing", "status", "not-json", "no-answer"],
)
def test_catalog_problem(check, web, signed_in, capsys, answer, expected):
    web.get(CATALOG, **answer)
    assert check() == 1
    assert expected in capsys.readouterr().out
    assert {call.request.url.split("?")[0] for call in web.calls} == {CATALOG}


def test_refused_sign_in(check, web, signed_in, capsys):
    web.get(CATALOG, json=FOUND)
    web.get(LIBRARY, status=403)
    assert check() == 1
    assert "Library access: UNAUTHORIZED (403)" in capsys.readouterr().out


def test_an_error_does_not_show_the_token(check, web, signed_in, mock_user_token, capsys):
    web.get(CATALOG, json=FOUND)
    error = requests.exceptions.ConnectionError(f"refused, sent {mock_user_token}")
    web.get(LIBRARY, body=error)
    assert check() == 1
    out = capsys.readouterr().out
    assert "refused, sent [REDACTED]" in out and mock_user_token not in out
    assert mock_user_token in redaction.redact_text(mock_user_token)  # forgotten by now


def test_an_unexpected_error_does_not_show_the_token(
    check, web, signed_in, mock_user_token, capsys, monkeypatch
):
    def broken(*args):
        raise RuntimeError(f"broken by {mock_user_token} end")

    web.get(CATALOG, json=FOUND)
    monkeypatch.setattr("applemusic_mcp.apple_api.connection_status", broken)
    assert check() == 1
    out = capsys.readouterr().out
    assert "unexpected RuntimeError: broken by [REDACTED] end" in out
    assert mock_user_token not in out
