"""Requests that carry a credential (ADR 0001, section 3.2)."""

import ast
import re
from pathlib import Path

import pytest
import requests
import responses

import applemusic_mcp
from applemusic_mcp import (
    amp_api,
    apple_api,
    auth,
    capabilities,
    cli,
    destructive,
    server,
    transport,
)
from applemusic_mcp import credential_store as cs
from applemusic_mcp.credential_store import CredentialMissing, StoreLocked

from .served import answer as served_answer
from .served import is_constant, refusal, rows

CATALOG = "https://api.music.apple.com/v1/catalog/us/songs/1"
PERSONAL = "https://api.music.apple.com/v1/me/library/playlists"


HEADERS = {"Authorization": "Bearer FAKE-developer"}  # what a caller always passes


@pytest.fixture(autouse=True)
def real_transport(monkeypatch):
    """Send through ``transport``, as in production, with account data on.

    No startup level turns it on. These tests are about what would happen then."""
    monkeypatch.setattr(apple_api, "requests", transport)


@pytest.fixture
def web():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


@pytest.mark.parametrize("url", [PERSONAL, "https://api.music.apple.com/v1/me"])
def test_user_token_goes_with_personal_requests(web, signed_in, mock_user_token, url):
    web.get(url, json={})
    assert apple_api.get(url, headers=HEADERS).status_code == 200
    assert web.calls[0].request.headers["Music-User-Token"] == mock_user_token


@pytest.mark.parametrize("url", [CATALOG, "https://api.music.apple.com/v1/melody"])
def test_user_token_stays_home_otherwise(web, signed_in, url):
    """Neither the stored token nor one passed by a caller leaves, and none is read."""
    web.get(url, json={})
    signed_in.calls.clear()
    apple_api.get(url, headers={**HEADERS, "music-user-token": "FAKE-passed"})
    assert "Music-User-Token" not in web.calls[0].request.headers
    assert signed_in.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://api.music.apple.com/v1/me",
        "https://amp-api.music.apple.com/v1/me",
        "https://api.music.apple.com.example.com/v1/me",
        "https://api.music.apple.com@example.com/v1/me",
        "https://user@api.music.apple.com/v1/me",
        "https://api.music.apple.com:8443/v1/me",
        "https://example.com/v1/me",
        "https://api.music.apple.com/v1/catalog/../me",
        "https://api.music.apple.com/v1/me/./library",
    ],
)
def test_other_addresses_are_refused(web, signed_in, url):
    """And the user token is not even read for one."""
    signed_in.calls.clear()
    with pytest.raises(transport.TransportRefused):
        apple_api.get(url, headers=HEADERS)
    assert len(web.calls) == 0 and signed_in.calls == []


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_not_followed(web, signed_in, status):
    web.get(PERSONAL, status=status, headers={"Location": "https://example.com/"})
    with pytest.raises(transport.TransportRefused, match="redirect"):
        apple_api.get(PERSONAL, headers=HEADERS)
    assert len(web.calls) == 1


def test_environment_is_ignored(web, signed_in, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.music.apple.com login u password p\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/nonexistent")
    seen = {}

    def answer(request):
        seen.update(request.req_kwargs, auth=request.headers.get("Authorization"))
        return 200, {}, "{}"

    web.add_callback(responses.GET, CATALOG, callback=answer)
    apple_api.get(CATALOG, headers=HEADERS)
    assert seen["auth"] == HEADERS["Authorization"]  # not the one of the netrc file
    assert not seen["proxies"] and seen["verify"] is True


@pytest.fixture
def looked_up(monkeypatch, keychain):
    """The names of the keychain items that were looked up, in order."""
    names = []
    real = keychain.get_password

    def get_password(service, username):
        names.append(username)
        return real(service, username)

    monkeypatch.setattr(keychain, "get_password", get_password)
    return names


class TestLevels:
    """What each startup level looks up and sends, with both credentials stored."""

    @pytest.mark.parametrize("url", [PERSONAL, CATALOG])
    def test_music_looks_up_and_sends_nothing(self, production_level, web, signed_in, url):
        production_level("music")
        signed_in.calls.clear()
        with pytest.raises(capabilities.CapabilityDenied, match="capability"):
            apple_api.get(url, headers=HEADERS)
        assert auth.official_tier() == 0 and auth.has_user_token() is False
        code, text = apple_api.connection_status()
        assert code is None and "network access is off at level 'music'" in text
        assert len(web.calls) == 0 and signed_in.calls == []

    def test_music_answers_its_tools_without_the_keychain(
        self, production_level, monkeypatch, web, signed_in, capsys
    ):
        production_level("music")
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
        monkeypatch.setattr(
            server.asc, "get_playlists", lambda *a, **k: (True, [{"name": "Mix", "track_count": 2}])
        )
        signed_in.calls.clear()
        serve = {name: tool for name, (tool, _) in server._registered_tools.items()}
        assert "Mix" in serve["playlist"](action="list")
        for action in ("status", "info"):
            sent, text = served_answer("config", action=action)
            assert "Permission level: music" in text and rows(sent)[0]["level"] == "music"
        assert "capability" in refusal("discover", action="charts")
        assert cli.cmd_status(None) == 0
        assert "Credentials: not looked up" in capsys.readouterr().out
        assert len(web.calls) == 0 and signed_in.calls == []

    def test_api_reads_the_catalog_with_the_developer_token_alone(
        self, production_level, web, signed_in, looked_up
    ):
        production_level("api")
        web.get(re.compile("https://api.music.apple.com/v1/catalog/.*"), json={"results": {}})
        sent, answer = served_answer("discover", action="charts")
        assert "capability" not in answer and not is_constant(sent, "denied", "unavailable")
        assert len(web.calls) == 1
        sent = web.calls[0].request.headers
        assert sent["Authorization"].startswith("Bearer ey") and "Music-User-Token" not in sent
        assert cs.PRIVATE_KEY in looked_up and cs.USER_TOKEN not in looked_up

    def test_api_keeps_account_data_off_whatever_is_stored(
        self, production_level, web, signed_in, looked_up
    ):
        production_level("api")
        assert auth.official_tier() == 1
        with pytest.raises(capabilities.CapabilityDenied, match="account capability"):
            apple_api.get(PERSONAL, headers=HEADERS)
        with pytest.raises(capabilities.CapabilityDenied, match="account capability"):
            apple_api.request("GET", PERSONAL, headers=HEADERS, new_user_token="FAKE-new")
        code, text = apple_api.connection_status("FAKE-new")
        assert code is None and "account capability" in text
        assert len(web.calls) == 0 and cs.USER_TOKEN not in looked_up

    def test_a_locked_keychain_is_named_where_the_key_is_needed(
        self, production_level, web, signed_in
    ):
        """Not reported as "nothing stored", which would mean importing the key again.
        What needs no credential still answers."""
        production_level("api")
        signed_in.is_unlocked = False
        assert "locked" in refusal("discover", action="charts")
        _, status = served_answer("config", action="status")
        assert "Credentials: could not be read" in status and "locked" in status
        web.get("https://itunes.apple.com/search", json={"results": []})
        sent, text = served_answer("catalog", action="search", query="Strobe")
        assert "locked" not in text and rows(sent) == []
        assert [call.request.url.split("?")[0] for call in web.calls] == [
            "https://itunes.apple.com/search"
        ]


class TestRefusedDeveloperToken:
    def _get(self, url=CATALOG):
        return apple_api.get(url, headers={"Authorization": f"Bearer {auth.get_developer_token()}"})

    def test_is_made_again_once(self, web, signed_in):
        # A signature differs each time, so the two tokens do too.
        web.get(CATALOG, status=401)
        web.get(CATALOG, status=200, json={})
        assert self._get().status_code == 200
        first, second = (c.request.headers["Authorization"] for c in web.calls)
        assert first != second

    def test_second_refusal_is_the_answer(self, web, signed_in):
        web.get(CATALOG, status=401)
        assert self._get().status_code == 401
        assert len(web.calls) == 2

    @pytest.mark.parametrize("status", [403, 429, 500])
    def test_nothing_else_is_repeated(self, web, signed_in, status):
        web.get(CATALOG, status=status)
        assert self._get().status_code == status
        assert len(web.calls) == 1

    def test_unknown_token_is_not_replaced(self, web, signed_in):
        web.get(CATALOG, status=401)
        apple_api.get(CATALOG, headers={"Authorization": "Bearer someone-elses"})
        assert len(web.calls) == 1


def test_store_errors_reach_the_caller(web, signed_in):
    signed_in.is_unlocked = False
    with pytest.raises(StoreLocked):
        apple_api.get(PERSONAL, headers=HEADERS)
    assert len(web.calls) == 0


def test_missing_sign_in_sends_nothing(web, with_key):
    with pytest.raises(CredentialMissing):
        apple_api.get(PERSONAL, headers=HEADERS)
    assert len(web.calls) == 0


@pytest.mark.parametrize("bad", ["FAKE\nTOKEN", "FAKE-\u2603"])
def test_malformed_header_is_not_quoted(web, signed_in, bad):
    # The second one fails later, when http.client encodes it.
    web.get(CATALOG, body=UnicodeEncodeError("latin-1", bad, 5, 6, "not in range"))
    with pytest.raises(requests.exceptions.InvalidHeader) as caught:
        apple_api.get(CATALOG, headers={"Authorization": f"Bearer {bad}"})
    assert "FAKE" not in str(caught.value) and caught.value.__context__ is None


def test_get_passes_its_options(web, signed_in):
    web.get(PERSONAL, json={"ok": 1})
    assert apple_api.get(PERSONAL, headers=HEADERS, params={"a": "b"}).json() == {"ok": 1}
    assert web.calls[0].request.url.endswith("?a=b")


@pytest.mark.parametrize("verb", ["post", "put", "delete"])
def test_every_other_method_is_refused(web, signed_in, verb):
    with pytest.raises((transport.TransportRefused, destructive.DestructiveOperationDenied)):
        getattr(apple_api, verb)(PERSONAL, headers=HEADERS)
    assert len(web.calls) == 0


@pytest.mark.usefixtures("upstream_bodies")
def test_delete_without_its_guard_is_refused_too(web, signed_in):
    test_every_other_method_is_refused(web, signed_in, "delete")


@pytest.mark.parametrize(
    "status,expected",
    [(200, "OK"), (401, "developer token"), (403, "Music User Token"), (429, "RATE"), (500, "500")],
)
def test_connection_status(web, signed_in, status, expected):
    web.get(PERSONAL, status=status, json={})
    code, text = apple_api.connection_status()
    assert code == status and expected in text


def test_connection_status_without_an_answer(web, signed_in):
    web.get(PERSONAL, body=requests.ConnectionError("no route"))
    assert apple_api.connection_status() == (None, "ERROR. no route")


def test_a_new_token_is_checked_without_the_saved_one(web, signed_in, mock_user_token):
    """The sign-in asks Apple about a token before it is saved."""
    web.get(PERSONAL, json={})
    signed_in.calls.clear()
    assert apple_api.connection_status("FAKE-new")[0] == 200
    assert web.calls[0].request.headers["Music-User-Token"] == "FAKE-new"
    assert cs.USER_TOKEN not in str(signed_in.calls)
    assert auth.get_user_token() == mock_user_token


def test_a_new_token_follows_the_same_rules(web, with_key):
    web.get(CATALOG, json={})
    apple_api.request("GET", CATALOG, headers=HEADERS, new_user_token="FAKE-new")
    assert "Music-User-Token" not in web.calls[0].request.headers
    with pytest.raises(transport.TransportRefused):
        apple_api.request("GET", "https://example.com/v1/me", new_user_token="FAKE-new")


def test_every_request_with_a_credential_goes_through_this_module():
    """No other module may send a header with a credential on its own."""
    package = Path(applemusic_mcp.__file__).parent
    for path in package.glob("*.py"):
        text = path.read_text()
        # transport picks the headers; amp_api stops in _headers.
        if path.name in ("apple_api.py", "amp_api.py", "transport.py"):
            continue
        tree = ast.parse(text)
        names = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
        assert "Music-User-Token" not in names, path.name  # a docstring may name it
        for call in ast.walk(tree):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "requests"
            ):
                source = ast.get_source_segment(text, call)
                assert not re.search("headers|BASE_URL|api.music", source), (path.name, source)


@pytest.mark.parametrize(
    "error", [StoreLocked("fixed text"), amp_api.WebRouteUnavailable("fixed text")]
)
def test_tools_answer_with_a_constant_and_log_the_reason(monkeypatch, error):
    """A client reads a fixed code, not a protocol error. The reason stays in the log."""

    def broken(*args):
        raise error

    monkeypatch.setattr(server, "_auth_action", broken)
    assert refusal("config", action="auth-status") == f"Error: {error}"
