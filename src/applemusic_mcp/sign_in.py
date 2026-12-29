"""The sign-in page of ADR 0001, section 7.2. Only the command line may start it.

The user opens a one-time link in a browser of their choice and signs in on Apple's
own page. Our page hands the Music User Token to a listener on 127.0.0.1, which lives
in this process for this one sign-in. The page is built in memory. A token is saved
only after Apple has accepted it: every other end saves nothing and says what to do.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import select
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import urlsplit

from . import __version__, apple_api, auth, redaction
from .credential_store import StoreError, StoreLocked, StoreReplaceFailed

# Closed until the supervised sign-in (check C9, section 7.3) has passed. There is no
# option or variable that opens it.
AVAILABLE = False
# The browsers in which that check passed.
TESTED_BROWSERS: tuple[str, ...] = ()

# The page token lives longer (auth.SIGN_IN_TOKEN_SECONDS), so it outlives a sign-in.
LIMIT_SECONDS = 10 * 60
# Browsers may drop and reopen a connection of a page in the background.
RECONNECT_SECONDS = 3.0
# How long a finished sign-in waits for the page to hear about it.
GOODBYE_SECONDS = 2.0

LIBRARY_URL = "https://js-cdn.music.apple.com/musickit/v3/musickit.js"
_MAX_POST_BYTES = 16_384  # a user token is well under 1 KB
_TOKEN = re.compile(r"[\x21-\x7e]{1,8192}")

REVOKE = (
    "Music app, profile button, Privacy & Access, Apps with Access. A web sign-in may "
    "not be listed there; then revoke the key."
)


class SignInIncomplete(StoreError):
    """The sign-in did not finish, and the new token was not saved."""


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Apple Music sign-in</title>
<style nonce="@NONCE@">
body { font: 17px/1.5 -apple-system, BlinkMacSystemFont, sans-serif; max-width: 36rem;
  margin: 3rem auto; padding: 0 1rem; color-scheme: light dark; }
button { font: inherit; padding: .6rem 1.2rem; }
</style>
</head>
<body>
<h1>Apple Music sign-in</h1>
<p>You sign in on Apple's own page, which opens in a second window.
<strong>Keep this page open until it says that the sign-in is over.</strong></p>
<button id="start" disabled>Sign in with Apple Music</button>
<p id="status" role="status">Loading Apple's library…</p>
<script nonce="@NONCE@">
(() => {
  'use strict';
  // First of all: the one-time value, and anything added to the address, must be gone
  // before Apple's code runs. That code takes a user token from the address.
  history.replaceState(null, '', '/');

  const page = @PAGE_VALUE@;
  const button = document.getElementById('start');
  const say = (text) => { document.getElementById('status').textContent = text; };
  let appleWindow = null;
  let over = false;

  // Apple's library gets a storage that lives in memory only.
  class MemoryStorage {
    #items = new Map();
    get length() { return this.#items.size; }
    key(index) { return [...this.#items.keys()][index] ?? null; }
    getItem(name) { return this.#items.get(String(name)) ?? null; }
    setItem(name, value) { this.#items.set(String(name), String(value)); }
    removeItem(name) { this.#items.delete(String(name)); }
    clear() { this.#items.clear(); }
  }
  const storages = [];
  for (const name of ['localStorage', 'sessionStorage']) {
    try {
      storages.push(window[name]);
      Object.defineProperty(window, name, { value: new MemoryStorage() });
    } catch { /* refused by the browser: what is left is counted at the end */ }
  }

  // Databases and caches have no memory version, and a page that closes has no time to
  // delete them. The library does not get them at all.
  const { indexedDB, caches } = window;
  for (const name of ['indexedDB', 'caches']) {
    try { Object.defineProperty(window, name, { value: undefined }); } catch { /* counted */ }
  }

  // Cookies live in memory too: a browser can write one to disk with the state of the tab
  // before the page deletes it. Real cookies do not depend on the port, so those of other
  // local programs are visible here: they are not ours and stay as they are.
  const realCookie = Object.getOwnPropertyDescriptor(Document.prototype, 'cookie');
  const cookies = () => realCookie.get.call(document).split('; ').filter(Boolean);
  const foreign = new Set(cookies());
  const ownCookies = () => cookies().filter((cookie) => !foreign.has(cookie));
  const cookieJar = new Map();
  Object.defineProperty(document, 'cookie', {
    get: () => [...cookieJar].map(([name, value]) => name + '=' + value).join('; '),
    set: (text) => {
      const [pair, ...rules] = String(text).split(';');
      const [name, ...value] = pair.split('=');
      const expired = rules.some((rule) => {
        const [key, when] = rule.trim().split('=');
        return (/^max-age$/i.test(key) && Number(when) <= 0)
          || (/^expires$/i.test(key) && Date.parse(when) <= Date.now());
      });
      if (expired) cookieJar.delete(name.trim());
      else cookieJar.set(name.trim(), value.join('=').trim());
    },
  });

  function clearNow() {
    for (const storage of storages) { try { storage.clear(); } catch { /* counted */ } }
    for (const cookie of ownCookies()) {
      realCookie.set.call(document, cookie.split('=')[0] + '=; Max-Age=0; path=/');
    }
  }

  async function clearAndCount() {
    clearNow();
    try {
      let left = ownCookies().length;
      for (const storage of storages) left += storage.length;
      if (indexedDB) {
        for (const { name } of await indexedDB.databases()) {
          await new Promise((resolve) => {
            const request = indexedDB.deleteDatabase(name);
            request.onsuccess = request.onerror = request.onblocked = resolve;
          });
        }
        left += (await indexedDB.databases()).length;
      }
      if (caches) {
        for (const name of await caches.keys()) await caches.delete(name);
        left += (await caches.keys()).length;
      }
      return left;
    } catch {
      return 1; // what cannot be counted is not empty
    }
  }

  function closeAppleWindow() { try { appleWindow?.close(); } catch { /* gone */ } }
  const open = window.open.bind(window);
  window.open = (...args) => (appleWindow = open(...args));

  addEventListener('beforeunload', (event) => {
    if (!over) { event.preventDefault(); event.returnValue = ''; }
  });
  addEventListener('pagehide', () => {
    closeAppleWindow();
    // Chrome does not carry out a close() from a page that is going away itself.
    try { appleWindow?.location.replace('about:blank'); } catch { /* gone */ }
    clearNow();
  });

  async function finish(result) {
    over = true;
    button.disabled = true;
    closeAppleWindow();
    await clearAndCount();
    say(result === 'done'
      ? 'The sign-in is over. Go back to the terminal, then close this window.'
      : "The sign-in did not finish and nothing was saved. If Apple's window is still "
        + 'open, close it without approving. Then follow the advice in the terminal.');
  }

  // One request stays open for the whole sign-in. The program notices when it ends,
  // and its answer is the result.
  (async () => {
    for (let attempt = 0; attempt < 4; attempt += 1) {
      try {
        const answer = await fetch('/wait', { headers: { 'X-Page': page }, cache: 'no-store' });
        const result = await answer.text();
        if (result) return finish(result);
      } catch { /* try again */ }
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    return finish('stopped');
  })();

  async function report(token) {
    const left = await clearAndCount();
    try {
      await fetch('/token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ page, token, left }),
      });
    } catch { /* the program has stopped: the request above notices */ }
  }

  document.addEventListener('musickitloaded', async () => {
    try {
      const music = await MusicKit.configure({
        developerToken: @DEVELOPER_TOKEN@,
        app: { name: 'applemusic-mcp-secure', build: @VERSION@ },
        persist: 'memory', // not a value the library knows, so it stores no token
      }) ?? MusicKit.getInstance();
      button.onclick = async () => {
        button.disabled = true;
        say("Sign in in Apple's window. Keep this page open.");
        let token = null;
        try { token = await music.authorize(); } catch { /* reported as no token */ }
        say('Checking the sign-in…');
        await report(token);
      };
      button.disabled = over;
      if (!over) say('Ready.');
    } catch {
      await report(null);
    }
  });
  const library = document.createElement('script');
  library.src = @LIBRARY@;
  library.onerror = () => report(null);
  document.head.append(library);
})();
</script>
</body>
</html>
"""


def _script_value(value: str) -> str:
    # "<" could end the script element.
    return json.dumps(value).replace("<", "\\u003c")


def _same(value: str, secret: str) -> bool:
    return hmac.compare_digest(value.encode("utf-8", "replace"), secret.encode())


class _Listener(ThreadingHTTPServer):
    """The listener of one sign-in, and what it has learnt so far."""

    # A second program must not be able to share the port.
    allow_reuse_address = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler, bind_and_activate=False)
        try:
            # Not HTTPServer's own method: that one looks up the name of the host.
            socketserver.TCPServer.server_bind(self)
        except OSError:
            self.server_close()
            raise
        self.host = f"127.0.0.1:{self.server_address[1]}"
        self.origin = f"http://{self.host}"
        self.link_value = secrets.token_urlsafe(32)
        self.page_value = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.link_used = False
        self.waiting = 0  # open /wait requests
        self.page_gone_since: Optional[float] = None
        self.token: Optional[str] = None
        self.data_left = False
        self.problem = ""
        self.over = threading.Event()  # a token or a problem: nothing more is accepted
        self.result = ""  # for the page, once the sign-in has ended
        self.ended = threading.Event()
        self._page = b""
        self.policy = ""

    def build_page(self, developer_token: str) -> None:
        """Build the page and its content security policy, in memory."""
        nonce = secrets.token_urlsafe(16)
        library = urlsplit(LIBRARY_URL)
        page = _PAGE
        for name, value in (
            ("@NONCE@", nonce),
            ("@PAGE_VALUE@", _script_value(self.page_value)),
            ("@DEVELOPER_TOKEN@", _script_value(developer_token)),
            ("@VERSION@", _script_value(__version__)),
            ("@LIBRARY@", _script_value(LIBRARY_URL)),
        ):
            page = page.replace(name, value)
        self._page = page.encode()
        self.policy = (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}' {library.scheme}://{library.netloc}; "
            f"style-src 'nonce-{nonce}'; "
            f"connect-src 'self' {apple_api.ORIGIN.rstrip('/')}; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )

    def use_link(self, value: str) -> Optional[bytes]:
        """Return the page for the right value, the first time only."""
        with self.lock:
            if self.link_used or self.over.is_set() or not _same(value, self.link_value):
                return None
            self.link_used = True
            return self._page

    def stop_accepting(self, problem: str) -> None:
        """End the sign-in without a token, unless it is already over."""
        with self.lock:
            if not self.over.is_set():
                self.problem = problem
                self.over.set()

    def submit(self, token: Any, left: Any) -> bool:
        """Take the only submission. Returns False if there was an end already."""
        with self.lock:
            if self.over.is_set():
                return False
            self.data_left = type(left) is not int or left != 0
            if not (isinstance(token, str) and _TOKEN.fullmatch(token)):
                self.problem = "Apple's sign-in ended without a usable token."
            elif self.data_left:
                self.problem = "The browser kept data of the sign-in, so its token was discarded."
            else:
                self.token = token
            self.over.set()
            return True

    def page_waits(self, change: int) -> None:
        """Count the open connections of the page."""
        with self.lock:
            self.waiting += change
            self.page_gone_since = None if self.waiting else time.monotonic()

    def page_is_gone(self) -> bool:
        """Say whether the page was closed, allowing for a reconnection."""
        with self.lock:
            since = self.page_gone_since
        return since is not None and time.monotonic() - since > RECONNECT_SECONDS

    def tell_page(self, result: str) -> None:
        """Answer the waiting request of the page."""
        self.result = result
        self.ended.set()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Print nothing: a traceback could show what the browser sent."""


class _Handler(BaseHTTPRequestHandler):
    server: _Listener
    server_version = "sign-in"
    sys_version = ""
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing: request lines hold the one-time value."""

    def send_error(self, code: int, message: Any = None, explain: Any = None) -> None:
        """Answer with the status only: the default text repeats the request."""
        self._answer(code)

    def _answer(self, code: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(code)
        # Also without a body: WebKit reads the type before the status, and could
        # take an empty answer for a download.
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        if code != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _is_page_value(self, value: Any) -> bool:
        return isinstance(value, str) and _same(value, self.server.page_value)

    def do_GET(self) -> None:
        """Serve the page once, hold its open request, answer 204 to the rest."""
        # Another name for this address means another site (DNS rebinding).
        if self.headers.get("Host") != self.server.host:
            return self._answer(403)
        if self.path == "/wait":
            return self._wait()
        # A browser that loads a link ahead of time must not use it up.
        ahead = any(
            word in (self.headers.get(name) or "").lower()
            for name in ("Sec-Purpose", "Purpose", "X-Purpose")
            for word in ("prefetch", "preview")
        )
        page = None if ahead else self.server.use_link(self.path.removeprefix("/?start="))
        if page is not None:
            # No header here may cut the link to Apple's window or hide our origin from
            # it (Cross-Origin-Opener-Policy, Referrer-Policy): see ADR 7.2.
            return self._answer(200, page, Content_Security_Policy=self.server.policy)
        self._answer(204)
        # Apple's window comes back here, with the token in the address, when it has
        # lost our page. A reload of our page is not such a case.
        if (
            self.server.link_used
            and self.headers.get("Sec-Fetch-Mode") == "navigate"
            and self.headers.get("Sec-Fetch-Site") not in ("same-origin", "none")
        ):
            self.server.stop_accepting("The link between the page and Apple's window was lost.")

    def _wait(self) -> None:
        if not self._is_page_value(self.headers.get("X-Page")):
            return self._answer(403)
        self.server.page_waits(+1)
        try:
            while not self.server.ended.wait(0.1):
                # The page sends nothing more, so "readable" means closed.
                if select.select([self.connection], [], [], 0)[0]:
                    return None
            return self._answer(200, self.server.result.encode())
        finally:
            self.server.page_waits(-1)

    def do_POST(self) -> None:
        """Accept one submission, from our own page only."""
        if (
            self.path != "/token"
            or self.headers.get("Host") != self.server.host
            or self.headers.get("Origin") != self.server.origin
        ):
            return self._answer(403)
        if self.headers.get("Content-Type") != "application/json":
            return self._answer(415)
        length = self.headers.get("Content-Length") or ""
        if not re.fullmatch(r"[0-9]{1,9}", length):
            return self._answer(411)
        if int(length) > _MAX_POST_BYTES:
            return self._answer(413)
        try:
            data = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            return self._answer(400)
        if not (isinstance(data, dict) and self._is_page_value(data.get("page"))):
            return self._answer(403)
        if not self.server.submit(data.get("token"), data.get("left")):
            return self._answer(409)
        return self._answer(200, Clear_Site_Data='"storage"')


def _print_link(listener: _Listener) -> None:
    print("Open this link in a PRIVATE window of your browser. It works once, for 10 minutes:")
    print(f"\n  {listener.origin}/?start={listener.link_value}\n")
    print("In a normal window, the addresses of the sign-in stay in the browser history.")
    print(f"Tested browsers: {', '.join(TESTED_BROWSERS) or 'none yet'}")
    print("Keep the page open until it says that the sign-in is over. Ctrl+C cancels.\n")


def _print_advice(data_left: bool) -> None:
    print("Nothing was saved. Do this now:")
    print("  - Close Apple's window without approving.")
    print("  - If you already approved, revoke the access and delete the browser history")
    print(f"    of this sign-in. To revoke: {REVOKE}")
    if data_left:
        print("  - Delete what the browser holds for 127.0.0.1.")


def _wait_until_closed(expires: float) -> None:
    """Keep the listener up until Apple's window can no longer come back with a token.

    Args:
        expires: When the page token expires. Apple's window is useless after that.
    """
    until = time.strftime("%H:%M", time.localtime(expires))
    print(f"\nPress Enter when Apple's window is closed (otherwise this waits until {until}).")
    if sys.stdin.isatty():
        import termios

        # An Enter pressed earlier is not an answer to this question.
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    can_answer = True
    try:
        while (left := expires - time.time()) > 0:
            if not can_answer:
                time.sleep(min(left, 1))
            elif select.select([sys.stdin], [], [], min(left, 1))[0]:
                if sys.stdin.readline():
                    return
                can_answer = False  # closed input
    except KeyboardInterrupt:
        print("\nStopped. Make sure that Apple's window is closed.")


@redaction.operation()
def _get_and_save_token(listener: _Listener) -> None:
    """Wait for the token, have Apple confirm it, and only then save it."""
    # Wall clock, as in the expiry of the token: the other clock stops during sleep.
    deadline = time.time() + LIMIT_SECONDS
    _print_link(listener)
    while not listener.over.wait(0.1):
        if time.time() >= deadline:
            listener.stop_accepting("The time for this sign-in is over.")
        elif listener.page_is_gone():
            listener.stop_accepting("The page was closed before the end.")
    if listener.token is None:
        raise SignInIncomplete(listener.problem)
    redaction.register_secret(listener.token)  # not in the keychain yet
    code, text = apple_api.connection_status(listener.token)
    if code != 200:
        raise SignInIncomplete(f"Apple did not confirm the new token. {text}")
    failure = "The credential store could not save the sign-in."
    try:
        auth.save_user_token(listener.token)
    except StoreLocked:
        error = StoreLocked(f"{failure} The login keychain is locked. Unlock it and try again.")
    except StoreReplaceFailed as exc:
        restored = exc.restored is True
        outcome = (
            "The previous Music User Token is still stored."
            if restored
            else "The previous Music User Token could not be confirmed."
        )
        error = StoreReplaceFailed(f"{failure} {outcome}", restored=restored)
    except StoreError:
        error = StoreError(failure)
    else:
        return
    # Raise outside the handler so provider details are absent from the exception chain.
    raise error


def _serve(listener: _Listener, expires: float) -> None:
    """Run the sign-in on a listener that is already serving."""
    try:
        _get_and_save_token(listener)
    except BaseException as end:  # whatever it is, the user may have approved already
        stopped = isinstance(end, KeyboardInterrupt)
        error = SignInIncomplete("Stopped by the user.") if stopped else end
        listener.stop_accepting("")
        listener.tell_page("stopped")
        # Only our own errors have a text that is known to hold no secret.
        print(f"\nThe sign-in did not finish. {error if isinstance(error, StoreError) else ''}")
        _print_advice(listener.data_left)
        if listener.link_used:  # otherwise Apple's window was never opened
            _wait_until_closed(expires)
        raise error from None
    listener.tell_page("done")
    give_up = time.monotonic() + GOODBYE_SECONDS
    while listener.waiting and time.monotonic() < give_up:
        time.sleep(0.05)
    print("Signed in: the Music User Token is in the login keychain.")
    print("If the window was not private, delete the browser history of this sign-in now.")


def run() -> None:
    """Sign in through the user's browser and save the Music User Token.

    Raises:
        SignInIncomplete: The sign-in did not finish. The new token was not saved.
        StoreError: The keychain cannot be used, or refused the token.
        ValueError: The stored private key does not work.
        OSError: There is no free local port.
    """
    listener = _Listener()
    try:
        # Bound, but not listening until the keychain has given the key. The port is
        # needed first, because the token is tied to the address of the page.
        expires = time.time() + auth.SIGN_IN_TOKEN_SECONDS
        listener.build_page(auth.make_sign_in_token(listener.origin))
        listener.server_activate()
        threading.Thread(target=listener.serve_forever, args=(0.1,), daemon=True).start()
        try:
            _serve(listener, expires)
        finally:
            listener.shutdown()
    finally:
        listener.server_close()
