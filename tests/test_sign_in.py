"""The sign-in page and its listener (ADR 0001, section 7.2). The listener is real, on a
loopback port. Apple, the browser and the keychain are not: what a browser does with the
page is check C8, made by hand in an isolated Mac."""

import http.client
import io
import json
import os
import queue
import re
import socket
import sys
import threading
import time
from pathlib import Path

import jwt
import pytest

from applemusic_mcp import apple_api, auth, sign_in
from applemusic_mcp import credential_store as cs

TOKEN = "FAKE-user-token+/="
NAVIGATION = {"Sec-Fetch-Mode": "navigate"}
FROM_APPLE = {**NAVIGATION, "Sec-Fetch-Site": "cross-site"}


class SignIn:
    """A sign-in that runs in a thread, and a browser made of plain requests."""

    def __init__(self, monkeypatch):
        listeners = queue.Queue()
        print_link = sign_in._print_link

        def shown(listener):
            print_link(listener)
            listeners.put(listener)

        monkeypatch.setattr(sign_in, "_print_link", shown)
        read_end, write_end = os.pipe()
        self.stdin, self.keyboard = os.fdopen(read_end), os.fdopen(write_end, "w")
        monkeypatch.setattr(sys, "stdin", self.stdin)
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.listener = listeners.get(timeout=5)
        self.page = None
        self.waiting = None

    def _run(self):
        try:
            sign_in.run()
        except BaseException as error:
            self.error = error

    def send(self, method, path, body=None, headers=None):
        """One request. Returns status, headers and body."""
        connection = http.client.HTTPConnection(*self.listener.server_address, timeout=5)
        connection.request(method, path, body, {"Host": self.listener.host, **(headers or {})})
        answer = connection.getresponse()
        result = answer.status, dict(answer.getheaders()), answer.read().decode()
        connection.close()
        return result

    def open_page(self, wait=True):
        """Use the one-time link, and keep the request of the page open."""
        status, _, text = self.send("GET", f"/?start={self.listener.link_value}")
        assert status == 200
        self.page = json.loads(re.search(r"const page = (.*);", text)[1])
        if wait:
            self.waiting = http.client.HTTPConnection(*self.listener.server_address, timeout=5)
            self.waiting.request("GET", "/wait", headers={"X-Page": self.page})
            until(lambda: self.listener.waiting == 1)
        return text

    def submit(self, headers=None, raw=None, **changes):
        """What the page sends at the end."""
        body = json.dumps({"page": self.page, "token": TOKEN, "left": 0, **changes})
        usual = {"Origin": self.listener.origin, "Content-Type": "application/json"}
        headers = {k: v for k, v in {**usual, **(headers or {})}.items() if v is not None}
        return self.send("POST", "/token", raw or body, headers)

    def result(self):
        return self.waiting.getresponse().read().decode()

    def close_apple_window(self):
        self.keyboard.write("\n")
        self.keyboard.flush()

    def end(self):
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()
        return self.error


def until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.01)


@pytest.fixture
def confirmed(monkeypatch):
    """Apple's answer to the check of the token, and the tokens that were checked."""
    checked = []

    def check(token):
        checked.append(token)
        return 200, "OK"

    monkeypatch.setattr(apple_api, "connection_status", check)
    return checked


@pytest.fixture
def signing_in(with_key, confirmed, monkeypatch):
    """A sign-in waiting for the browser."""
    monkeypatch.setattr(sign_in, "RECONNECT_SECONDS", 0.2)
    run = SignIn(monkeypatch)
    yield run
    run.listener.stop_accepting("end of the test")
    run.close_apple_window()
    run.thread.join(timeout=5)
    run.keyboard.close()
    run.stdin.close()
    if run.waiting:
        run.waiting.close()


def saved_token(keychain):
    """The token in the keychain, if any."""
    return cs.USER_TOKEN in keychain.items and cs.get_store().read(cs.USER_TOKEN).value


# --- a sign-in that works ----------------------------------------------------


def test_the_token_is_confirmed_and_saved(monkeypatch, confirmed, with_key, mock_config_dir, capfd):
    run = SignIn(monkeypatch)
    page = run.open_page()
    status, headers, _ = run.submit()
    assert status == 200 and headers["Clear-Site-Data"] == '"storage"'
    assert run.result() == "done"
    assert run.end() is None
    assert confirmed == [TOKEN] and saved_token(with_key) == TOKEN
    # It has stopped listening.
    with pytest.raises(OSError):
        run.send("GET", "/")
    # Nothing was written, and only the one-time link was shown.
    assert [p for p in mock_config_dir.rglob("*") if p.is_file()] == []
    out, err = capfd.readouterr()
    assert run.listener.link_value in out and "PRIVATE" in out and "history" in out
    developer_token = json.loads(re.search(r"developerToken: (.*),", page)[1])
    for secret in (TOKEN, developer_token, run.page):
        assert secret not in out + err


def test_the_token_is_not_saved_before_apple_confirms_it(with_key, monkeypatch):
    seen = []
    monkeypatch.setattr(
        apple_api,
        "connection_status",
        lambda token: seen.append(saved_token(with_key)) or (200, "OK"),
    )
    run = SignIn(monkeypatch)
    run.open_page()
    run.submit()
    assert run.end() is None
    assert seen == [False]


def test_the_page_token_is_short_lived_and_for_this_page_only(signing_in, with_key):
    page = signing_in.open_page()
    token = json.loads(re.search(r"developerToken: (.*),", page)[1])
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == 20 * 60 > sign_in.LIMIT_SECONDS
    assert claims["origin"] == [signing_in.listener.origin]
    assert signing_in.listener.origin.startswith("http://127.0.0.1:")
    assert token != auth.get_developer_token()


def test_each_sign_in_has_its_own_values(with_key):
    one, two = sign_in._Listener(), sign_in._Listener()
    try:
        values = {one.link_value, one.page_value, two.link_value, two.page_value}
        assert len(values) == 4 and min(map(len, values)) >= 43  # 256 bits
        assert one.host != two.host
    finally:
        one.server_close()
        two.server_close()


# --- the page ----------------------------------------------------------------


def test_the_page_is_restricted_and_not_cached(signing_in):
    status, headers, text = signing_in.send("GET", f"/?start={signing_in.listener.link_value}")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    policy = dict(part.split(" ", 1) for part in headers["Content-Security-Policy"].split("; "))
    nonce = re.search(r'<script nonce="([^"]+)">', text)[1]
    assert policy == {
        "default-src": "'none'",
        "script-src": f"'nonce-{nonce}' https://js-cdn.music.apple.com",
        "style-src": f"'nonce-{nonce}'",
        "connect-src": "'self' https://api.music.apple.com",
        "base-uri": "'none'",
        "form-action": "'none'",
        "frame-ancestors": "'none'",
    }
    # Either one would cut the way back from Apple's window.
    assert not {"Cross-Origin-Opener-Policy", "Referrer-Policy"} & set(headers)
    assert "@" not in re.sub(r"@media", "", text)  # every placeholder is filled


def test_the_page_protects_itself_before_it_loads_apples_library():
    page = sign_in._PAGE
    load = page.index("library.src")
    for first in ("history.replaceState", "new MemoryStorage()", "window.open ="):
        assert page.index(first) < load
    assert page.index("history.replaceState") < page.index("@PAGE_VALUE@")
    assert "persist: 'memory'" in page and page.count("<script") == 1


def test_apples_library_gets_no_storage_that_reaches_the_disk():
    page = sign_in._PAGE
    load = page.index("library.src")
    # Kept for the cleaning, then taken away from the library.
    kept = page.index("const { indexedDB, caches } = window;")
    gone = page.index("Object.defineProperty(window, name, { value: undefined })")
    assert kept < gone < load
    # Cookies: the real ones are read first, then replaced by some that live in memory.
    foreign = page.index("const foreign = new Set(cookies());")
    replaced = page.index("Object.defineProperty(document, 'cookie', {")
    assert page.index("const realCookie = ") < foreign < replaced < load
    assert "document.cookie" not in page  # it would reach the replacement


def test_apples_window_does_not_outlive_the_page():
    leaving = sign_in._PAGE.split("addEventListener('pagehide'", 1)[1].split("});", 1)[0]
    # Safari closes the window. Chrome does not, and only leaves Apple's address.
    assert leaving.index("closeAppleWindow();") < leaving.index("location.replace('about:blank')")
    assert "clearNow();" in leaving


def test_a_value_cannot_end_the_script():
    assert "</script>" not in sign_in._script_value("</script>")
    assert json.loads(sign_in._script_value("</script>")) == "</script>"


# --- the link works once -----------------------------------------------------


def test_the_link_works_once(signing_in):
    link = f"/?start={signing_in.listener.link_value}"
    assert signing_in.send("GET", "/")[0] == 204
    assert signing_in.send("GET", "/?start=wrong")[0] == 204
    assert signing_in.send("GET", "/?start=%C3%A9")[0] == 204
    assert signing_in.send("GET", link, headers={"Sec-Purpose": "prefetch;prerender"})[0] == 204
    signing_in.open_page()
    for headers in ({}, {**NAVIGATION, "Sec-Fetch-Site": "none"}):
        status, answer, body = signing_in.send("GET", link, headers=headers)
        assert (status, body) == (204, "")
        # WebKit reads the type first: without one it could start a download.
        assert answer["Content-Type"].startswith("text/html")
    assert not signing_in.listener.over.is_set()  # a reload is not an end


def test_other_names_for_this_address_are_refused(signing_in):
    link = f"/?start={signing_in.listener.link_value}"
    port = signing_in.listener.server_address[1]
    for host in ("evil.example", f"localhost:{port}", f"evil.example:{port}", "127.0.0.1:1"):
        status, _, body = signing_in.send("GET", link, headers={"Host": host})
        assert (status, body) == (403, "")
    signing_in.open_page()  # the link was not used up


def test_a_link_with_other_characters(signing_in):
    with socket.create_connection(signing_in.listener.server_address, timeout=5) as s:
        s.sendall(b"GET /?start=\xe9 HTTP/1.0\r\nHost: " + signing_in.listener.host.encode())
        s.sendall(b"\r\n\r\n")
        assert s.recv(100).split()[1] == b"204"


def test_a_request_without_a_host_is_refused(signing_in):
    with socket.create_connection(signing_in.listener.server_address, timeout=5) as s:
        s.sendall(f"GET /?start={signing_in.listener.link_value} HTTP/1.0\r\n\r\n".encode())
        assert s.recv(100).split()[1] == b"403"


def test_errors_do_not_repeat_the_request(signing_in, capfd):
    for method in ("OPTIONS", "PUT", "FAKE-method"):
        status, headers, body = signing_in.send(method, "/token?FAKE-value")
        assert (status, body) == (501, "")
        assert "Access-Control-Allow-Origin" not in headers and "Python" not in headers["Server"]
    out, err = capfd.readouterr()
    assert "FAKE" not in out + err


# --- submissions -------------------------------------------------------------


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"Host": "localhost:1"}, 403),
        ({"Origin": None}, 403),
        ({"Origin": "null"}, 403),
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": "http://127.0.0.1:1"}, 403),
        ({"Content-Type": None}, 415),
        ({"Content-Type": "application/x-www-form-urlencoded"}, 415),
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Length": "abc"}, 411),
        ({"Content-Length": "-1"}, 411),
        ({"Content-Length": "16385"}, 413),
    ],
)
def test_foreign_submissions_are_refused(signing_in, headers, status):
    signing_in.open_page()
    assert signing_in.submit(headers)[0] == status
    assert not signing_in.listener.over.is_set()


@pytest.mark.parametrize("raw", ["{", "[]", "[" * 10_000, '{"token": "FAKE"}', '{"page": 1}'])
def test_malformed_submissions_are_refused(signing_in, raw):
    signing_in.open_page()
    assert signing_in.submit(raw=raw)[0] in (400, 403)
    assert not signing_in.listener.over.is_set()


def test_a_submission_needs_the_value_of_the_page(signing_in, with_key):
    signing_in.open_page()
    for wrong in ("", "wrong", signing_in.listener.link_value, "\ud800", None):
        assert signing_in.submit(page=wrong)[0] == 403
    assert signing_in.send("POST", "/other")[0] == 403
    assert signing_in.send("GET", "/wait", headers={"X-Page": "wrong"})[0] == 403
    assert signing_in.send("GET", "/wait")[0] == 403
    assert not signing_in.listener.over.is_set()


def test_only_one_submission_is_accepted(with_key, monkeypatch):
    checking, go_on = threading.Event(), threading.Event()

    def check(token):
        checking.set()
        go_on.wait(5)
        return 200, "OK"

    monkeypatch.setattr(apple_api, "connection_status", check)
    run = SignIn(monkeypatch)
    run.open_page()
    assert run.submit()[0] == 200
    assert checking.wait(5)
    assert run.submit(token="FAKE-other")[0] == 409
    go_on.set()
    assert run.end() is None
    assert saved_token(with_key) == TOKEN


# --- every other end saves nothing -------------------------------------------


def assert_unfinished(run, keychain, out, reason):
    """The error, the advice, and nothing saved."""
    error = run.end()
    assert isinstance(error, sign_in.SignInIncomplete) and reason in str(error)
    assert saved_token(keychain) is False
    assert reason in out
    for advice in ("Close Apple's window", "revoke", "history", "Apps with Access"):
        assert advice in out
    assert TOKEN not in out and "Signed in" not in out


@pytest.mark.parametrize("token", [None, "", 1, "FAKE\nvalue", "FAKE value", "x" * 9000])
def test_no_usable_token(signing_in, with_key, confirmed, capsys, token):
    signing_in.open_page()
    assert signing_in.submit(token=token)[0] == 200
    assert signing_in.result() == "stopped"
    signing_in.close_apple_window()
    signing_in.end()
    assert_unfinished(signing_in, with_key, capsys.readouterr().out, "without a usable token")
    assert confirmed == []


@pytest.mark.parametrize("left", [1, -1, None, "0", False, 0.0])
def test_data_left_in_the_browser(signing_in, with_key, confirmed, capsys, left):
    signing_in.open_page()
    signing_in.submit(left=left)
    signing_in.close_apple_window()
    signing_in.end()
    out = capsys.readouterr().out
    assert_unfinished(signing_in, with_key, out, "discarded")
    assert "what the browser holds for 127.0.0.1" in out and confirmed == []


@pytest.mark.parametrize("answer", [(403, "UNAUTHORIZED"), (None, "ERROR"), (429, "RATE")])
def test_a_token_that_apple_does_not_confirm(signing_in, with_key, monkeypatch, capsys, answer):
    monkeypatch.setattr(apple_api, "connection_status", lambda token: answer)
    signing_in.open_page()
    signing_in.submit()
    assert signing_in.result() == "stopped"
    signing_in.close_apple_window()
    signing_in.end()
    assert_unfinished(signing_in, with_key, capsys.readouterr().out, answer[1])


def test_a_token_that_cannot_be_saved(signing_in, with_key, capsys):
    signing_in.open_page()
    with_key.is_unlocked = False
    signing_in.submit()
    signing_in.close_apple_window()
    assert isinstance(signing_in.end(), cs.StoreLocked)
    assert saved_token(with_key) is False
    out = capsys.readouterr().out
    assert "locked" in out and "Close Apple's window" in out and "Signed in" not in out


def test_the_old_token_survives_a_sign_in_that_fails(signed_in, monkeypatch, mock_user_token):
    monkeypatch.setattr(apple_api, "connection_status", lambda token: (403, "no"))
    run = SignIn(monkeypatch)
    run.open_page()
    run.submit()
    run.close_apple_window()
    assert isinstance(run.end(), sign_in.SignInIncomplete)
    assert saved_token(signed_in) == mock_user_token


def test_time_limit(with_key, confirmed, monkeypatch, capsys):
    monkeypatch.setattr(sign_in, "LIMIT_SECONDS", 0.5)
    run = SignIn(monkeypatch)
    run.open_page()
    assert run.result() == "stopped"  # so that the page closes Apple's window
    assert run.submit()[0] == 409
    run.close_apple_window()
    run.end()
    assert_unfinished(run, with_key, capsys.readouterr().out, "time for this sign-in is over")


def test_time_limit_before_the_link_is_used(with_key, confirmed, monkeypatch):
    monkeypatch.setattr(sign_in, "LIMIT_SECONDS", 0.2)
    run = SignIn(monkeypatch)
    # Apple's window was never opened, so there is nothing to wait for.
    assert isinstance(run.end(), sign_in.SignInIncomplete)


def test_the_page_was_closed(signing_in, with_key, capsys):
    signing_in.open_page()
    signing_in.waiting.close()
    until(signing_in.listener.over.is_set)
    signing_in.close_apple_window()
    signing_in.end()
    assert_unfinished(signing_in, with_key, capsys.readouterr().out, "page was closed")


def test_a_short_loss_of_the_connection_is_not_an_end(with_key, confirmed, monkeypatch):
    monkeypatch.setattr(sign_in, "RECONNECT_SECONDS", 5)
    run = SignIn(monkeypatch)
    run.open_page()
    run.waiting.close()
    until(lambda: run.listener.waiting == 0)
    run.waiting.request("GET", "/wait", headers={"X-Page": run.page})
    until(lambda: run.listener.waiting == 1)
    assert run.listener.page_gone_since is None
    run.submit()
    assert run.end() is None


@pytest.mark.parametrize("site", ["cross-site", "same-site", None])
def test_the_link_between_the_windows_was_lost(signing_in, with_key, capsys, site):
    signing_in.open_page()
    headers = {**NAVIGATION, **({"Sec-Fetch-Site": site} if site else {})}
    assert signing_in.send("GET", "/", headers=headers)[::2] == (204, "")
    assert signing_in.result() == "stopped"
    signing_in.close_apple_window()
    signing_in.end()
    assert_unfinished(signing_in, with_key, capsys.readouterr().out, "was lost")


def test_other_requests_from_other_sites_are_not_a_lost_link(signing_in):
    assert signing_in.send("GET", "/", headers=FROM_APPLE)[0] == 204  # link not used yet
    signing_in.open_page()
    image = {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Site": "cross-site"}
    assert signing_in.send("GET", "/image", headers=image)[0] == 204
    assert not signing_in.listener.over.is_set()


def test_ctrl_c_gives_the_advice(with_key, confirmed, monkeypatch, capsys):
    monkeypatch.setattr(sign_in, "_print_link", _interrupt)
    with pytest.raises(sign_in.SignInIncomplete, match="Stopped by the user"):
        sign_in.run()
    out = capsys.readouterr().out
    assert "Close Apple's window" in out and saved_token(with_key) is False


def test_an_unknown_error_gives_the_advice_and_not_its_text(signing_in, monkeypatch, capsys):
    def broken(token):
        raise RuntimeError(token)

    monkeypatch.setattr(apple_api, "connection_status", broken)
    signing_in.open_page()
    signing_in.submit()
    signing_in.close_apple_window()
    assert isinstance(signing_in.end(), RuntimeError)
    out = capsys.readouterr().out
    assert "Close Apple's window" in out and TOKEN not in out


def _interrupt(*args):
    raise KeyboardInterrupt


# --- the late stop -----------------------------------------------------------


def test_the_listener_stays_until_apples_window_is_closed(signing_in, with_key):
    signing_in.open_page()
    signing_in.submit(token=None)
    until(signing_in.listener.ended.is_set)
    # Apple's window comes back late: an empty answer, and no token is taken.
    assert signing_in.send("GET", "/", headers=FROM_APPLE)[::2] == (204, "")
    assert signing_in.submit()[0] == 409
    assert signing_in.thread.is_alive()
    signing_in.close_apple_window()
    assert isinstance(signing_in.end(), sign_in.SignInIncomplete)
    assert saved_token(with_key) is False
    with pytest.raises(OSError):
        signing_in.send("GET", "/")


def test_without_an_answer_it_stops_when_the_page_token_expires(monkeypatch, capsys):
    read_end, write_end = os.pipe()
    os.close(write_end)  # closed input: nobody can answer
    with os.fdopen(read_end) as closed:
        monkeypatch.setattr(sys, "stdin", closed)
        start = time.time()
        sign_in._wait_until_closed(start + 0.4)
    assert time.time() - start >= 0.4
    assert "Press Enter" in capsys.readouterr().out


def test_an_early_enter_is_not_an_answer(monkeypatch):
    import pty
    import termios

    main, terminal = pty.openpty()
    with os.fdopen(terminal) as stdin, os.fdopen(main, "wb", 0) as keyboard:
        monkeypatch.setattr(sys, "stdin", stdin)
        flush, flushed = termios.tcflush, []
        monkeypatch.setattr(termios, "tcflush", lambda *a: flushed.append(a) or flush(*a))
        keyboard.write(b"\n")
        time.sleep(0.1)
        start = time.time()
        sign_in._wait_until_closed(start + 0.4)
        assert time.time() - start >= 0.4 and flushed


def test_ctrl_c_stops_the_wait_too(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sign_in.select, "select", _interrupt)
    sign_in._wait_until_closed(time.time() + 60)
    assert "Make sure" in capsys.readouterr().out


# --- what comes before the page ----------------------------------------------


def test_without_a_key_nothing_listens(keychain, monkeypatch):
    monkeypatch.setattr(sign_in._Listener, "server_activate", _interrupt)
    with pytest.raises(cs.CredentialMissing):
        sign_in.run()


def test_no_free_port(with_key, monkeypatch):
    def refused(self):
        raise OSError("no port")

    monkeypatch.setattr(sign_in.socketserver.TCPServer, "server_bind", refused)
    with pytest.raises(OSError, match="no port"):
        sign_in.run()


def test_only_the_command_line_can_start_it():
    modules = Path(sign_in.__file__).parent.glob("*.py")
    users = [m.name for m in modules if re.search(r"import .*\bsign_in\b", m.read_text("utf-8"))]
    assert users == ["cli.py"]
