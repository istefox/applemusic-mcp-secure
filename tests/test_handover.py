"""Moving the credentials between two Pythons, with every failure in between.

Two in-memory keychains share their items and, as macOS does, each refuses to read an
item that the other one saved, but does delete it.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

import applemusic_mcp
from applemusic_mcp import _handover, destructive, policy
from applemusic_mcp import credential_store as cs

from .fake_keychain import DENIED, FakeKeychain, signing_pem

SECRET = "FAKE-secret-token"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the installer is for macOS")


class OwnedKeychain(FakeKeychain):
    """What one Python sees of the shared keychain."""

    def __init__(self, name: str, items: dict[str, str], owners: dict[str, str]) -> None:
        super().__init__()
        self.name, self.items, self.owners = name, items, owners
        self.dead = False

    def get_password(self, service: str, username: str) -> Optional[str]:
        if username in self.items and self.owners[username] != self.name:
            self._raise(DENIED)
        return super().get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        super().set_password(service, username, password)
        self.owners[username] = self.name

    def _run(self, op: str, service: str, action: Callable) -> Any:
        if self.dead:
            self._raise(DENIED)
        return super()._run(op, service, action)


class ThreadWorker(_handover.Worker):
    """The real worker loop and the real pipes, in a thread in place of a process."""

    def __init__(self, role: str, keychain: OwnedKeychain, peer: int) -> None:
        self.role, self.alive, self._number = role, True, 0
        self._keychain = keychain
        orders, self._orders = os.pipe()
        self._replies, replies = os.pipe()
        peer = os.dup(peer)
        self._process: Any = self
        self.stdin, self.stdout = os.fdopen(self._orders, "wb"), os.fdopen(self._replies, "rb")

        def run() -> None:
            _handover._send(replies, {"ok": True, "protocol": _handover.PROTOCOL, "number": 0})
            try:
                _handover.work(role, orders, replies, peer, keychain.unchecked_store())
            except SystemExit:
                pass  # a test's way to make the process die
            finally:  # as at the end of a process
                for fd in (orders, replies, peer):
                    os.close(fd)

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def kill(self) -> None:
        self._keychain.dead = True  # a killed process does nothing more
        if not self.stdin.closed:
            self.stdin.close()

    def wait(self, timeout: Optional[float] = None) -> None:
        self.thread.join(5)
        assert not self.thread.is_alive()


class Move:
    """Two Pythons, one keychain and an installer."""

    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.owners: dict[str, str] = {}
        self.old = OwnedKeychain("old", self.items, self.owners)
        self.new = OwnedKeychain("new", self.items, self.owners)
        self.events: list[str] = []
        self.activate: Callable[[], None] = lambda: None

    def fill(self, *kinds: str) -> dict[str, str]:
        for kind in kinds:
            if kind == cs.PRIVATE_KEY:
                self.old.unchecked_store().save(
                    kind, signing_pem(), team_id="TEAM123456", key_id="KEY1234567"
                )
            else:
                # Expired long ago: it moves with its dates, and nothing renews it.
                self.old.unchecked_store().save(kind, SECRET)
                stored = json.loads(self.items[kind])
                stored.update(created_at="2020-01-01T00:00:00Z", expires_at="2020-07-01T00:00:00Z")
                self.items[kind] = json.dumps(stored)
        self.old.calls.clear()
        return dict(self.items)

    def run(self) -> int:
        keychains = {"old": self.old, "new": self.new}

        def activate() -> None:
            self.events.append("activate")
            self.activate()

        return _handover.move(
            [],
            [],
            env={},
            before_change=lambda: self.events.append("change"),
            activate=activate,
            notify=self.events.append,
            start=lambda role, command, peer, env: ThreadWorker(role, keychains[role], peer),
        )


@pytest.fixture
def move(monkeypatch: pytest.MonkeyPatch) -> Move:
    for name in ("_UNLOCK_POLL", "_ORPHAN_POLL"):
        monkeypatch.setattr(_handover, name, 0.01)
    monkeypatch.setattr(_handover, "UNLOCK_WAIT", 0.5)
    monkeypatch.setattr(_handover, "REPLY_WAIT", 5.0)
    return Move()


BOTH = (cs.PRIVATE_KEY, cs.USER_TOKEN)


@pytest.mark.parametrize("kinds", [BOTH, (cs.PRIVATE_KEY,), (cs.USER_TOKEN,), ()])
def test_everything_moves_unchanged(move: Move, kinds: tuple[str, ...]) -> None:
    before = move.fill(*kinds)
    assert move.run() == len(kinds)
    assert move.items == before
    assert set(move.owners.values()) <= {"new"}
    assert move.events == ["change", "activate"]


@pytest.mark.parametrize("who, op", [("old", "delete"), ("new", "set")])
@pytest.mark.parametrize("kinds, call", [(BOTH, 0), (BOTH, 1), ((cs.USER_TOKEN,), 0)])
def test_a_failed_step_puts_everything_back(
    move: Move, kinds: tuple[str, ...], who: str, op: str, call: int
) -> None:
    before = move.fill(*kinds)
    getattr(move, who).fail[op] = [None] * call + [DENIED]
    with pytest.raises(_handover.HandOverFailed) as failed:
        move.run()
    assert SECRET not in str(failed.value)
    assert move.items == before and set(move.owners.values()) == {"old"}
    assert "activate" not in move.events


@pytest.mark.parametrize("error", [RuntimeError("no launch"), KeyboardInterrupt()])
def test_a_version_that_does_not_start_puts_everything_back(
    move: Move, error: BaseException
) -> None:
    before = move.fill(*BOTH)

    def activate() -> None:
        assert set(move.owners.values()) == {"new"}
        raise error

    move.activate = activate
    with pytest.raises(_handover.HandOverFailed):
        move.run()
    assert move.items == before and set(move.owners.values()) == {"old"}


def test_a_save_that_stores_something_else_is_found(move: Move) -> None:
    before = move.fill(cs.USER_TOKEN)

    def wrong() -> None:
        other = {**json.loads(before[cs.USER_TOKEN]), "value": "FAKE-other"}
        move.items[cs.USER_TOKEN] = json.dumps(other)
        move.owners[cs.USER_TOKEN] = "new"

    move.new.fail["set"] = [wrong]
    # What is there now is not what either side saved, so nobody deletes it.
    with pytest.raises(_handover.RecoveryRequired):
        move.run()
    assert "FAKE-other" in move.items[cs.USER_TOKEN]


@pytest.mark.parametrize("who", ["old", "new"])
def test_a_locked_keychain_stops_it_before_any_change(move: Move, who: str) -> None:
    before = move.fill(*BOTH)
    getattr(move, who).is_unlocked = False
    with pytest.raises(_handover.HandOverFailed, match="not touched"):
        move.run()
    assert move.items == before and set(move.owners.values()) == {"old"}
    assert move.events == [] and "delete" not in move.old.calls


def test_a_keychain_locked_halfway_is_waited_for(move: Move) -> None:
    before = move.fill(cs.USER_TOKEN)

    def lock() -> None:
        for keychain in (move.old, move.new):
            keychain.is_unlocked = False
        raise RuntimeError("no launch")

    def notify(text: str) -> None:
        move.events.append(text)
        if "Unlock" in text:
            for keychain in (move.old, move.new):
                keychain.is_unlocked = True

    move.activate = lock
    move.events = Events(notify)
    with pytest.raises(_handover.HandOverFailed):
        move.run()
    assert move.items == before and move.owners == {cs.USER_TOKEN: "old"}


class Events(list):
    """A list that also tells somebody."""

    def __init__(self, tell: Callable[[str], None]) -> None:
        super().__init__()
        self._tell = tell
        self._busy = False

    def append(self, text: str) -> None:
        super().append(text)
        if not self._busy:
            self._busy = True
            self._tell(text)
            self._busy = False


def test_a_keychain_that_stays_locked_asks_for_recovery(move: Move) -> None:
    move.fill(cs.USER_TOKEN)

    def lock() -> None:
        move.old.is_unlocked = move.new.is_unlocked = False
        raise RuntimeError("no launch")

    move.activate = lock
    with pytest.raises(_handover.RecoveryRequired):
        move.run()
    assert cs.USER_TOKEN in move.items


def _outcome(move: Move) -> Any:
    """What a move returns or raises. A Ctrl-C that gets out must not end the test run."""
    try:
        return move.run()
    except BaseException as error:
        return type(error)


@pytest.mark.parametrize("error", [BrokenPipeError(), KeyboardInterrupt()])
def test_the_items_go_back_whatever_happens_to_the_message(
    move: Move, error: BaseException
) -> None:
    before = move.fill(*BOTH)

    def lock() -> None:
        move.old.is_unlocked = move.new.is_unlocked = False
        raise RuntimeError("no launch")

    def notify(text: str) -> None:
        if "Unlock" in text:
            move.old.is_unlocked = move.new.is_unlocked = True
            raise error

    move.activate = lock
    move.events = Events(notify)
    assert _outcome(move) is _handover.HandOverFailed
    assert move.items == before and set(move.owners.values()) == {"old"}


def test_an_interrupted_wait_for_the_keychain_goes_on(
    move: Move, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = move.fill(*BOTH)
    interrupted = []

    def lock() -> None:
        move.old.is_unlocked = move.new.is_unlocked = False
        raise RuntimeError("no launch")

    def sleep(seconds: float) -> None:
        if threading.current_thread() is not threading.main_thread():
            return time.sleep(seconds)  # a worker's own wait
        interrupted.append(seconds)
        move.old.is_unlocked = move.new.is_unlocked = True
        raise KeyboardInterrupt

    move.activate = lock
    clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=sleep)
    monkeypatch.setattr(_handover, "time", clock)
    assert _outcome(move) is _handover.HandOverFailed
    assert interrupted
    assert move.items == before and set(move.owners.values()) == {"old"}


def test_an_interruption_after_a_finished_move_changes_nothing(
    move: Move, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = move.fill(*BOTH)
    real, waits = ThreadWorker.wait, []

    def wait(self: ThreadWorker, timeout: Optional[float] = None) -> None:
        waits.append(self.role)
        if len(waits) == 2:  # the first one has ended, the second one not yet
            raise KeyboardInterrupt
        real(self, timeout)

    monkeypatch.setattr(ThreadWorker, "wait", wait)
    assert _outcome(move) == 2
    assert waits == ["old", "new", "new"]
    assert move.items == before and set(move.owners.values()) == {"new"}


def test_a_foreign_item_stops_it_before_any_change(move: Move) -> None:
    before = move.fill(*BOTH)
    move.owners[cs.USER_TOKEN] = "somebody"
    with pytest.raises(_handover.HandOverFailed):
        move.run()
    assert move.items == before and move.owners[cs.USER_TOKEN] == "somebody"


def test_a_damaged_document_stops_it_before_any_change(move: Move) -> None:
    move.fill(*BOTH)
    move.items[cs.USER_TOKEN] = "{"
    before = dict(move.items)
    with pytest.raises(_handover.HandOverFailed):
        move.run()
    assert move.items == before and "change" not in move.events


def test_an_item_changed_meanwhile_is_kept(move: Move) -> None:
    move.fill(cs.USER_TOKEN)
    changed = json.dumps({**json.loads(move.items[cs.USER_TOKEN]), "value": "FAKE-newer"})

    def notice(text: str) -> None:
        if text == "change":
            move.items[cs.USER_TOKEN] = changed

    move.events = Events(notice)
    with pytest.raises(_handover.RecoveryRequired):
        move.run()
    assert move.items == {cs.USER_TOKEN: changed}


def test_an_old_version_that_dies_leaves_the_item_with_the_new_one(
    move: Move, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = move.fill(cs.USER_TOKEN)

    def die() -> None:
        del move.items[cs.USER_TOKEN]
        move.old.dead = True
        raise SystemExit  # ends the thread without an answer

    move.old.fail["delete"] = [die]
    monkeypatch.setattr(_handover, "REPLY_WAIT", 0.5)
    with pytest.raises(_handover.RecoveryRequired):
        move.run()
    assert move.items == before and move.owners == {cs.USER_TOKEN: "new"}


def test_a_new_version_that_dies_leaves_the_item_with_the_old_one(
    move: Move, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = move.fill(cs.USER_TOKEN)

    def die() -> None:
        move.new.dead = True
        raise SystemExit

    move.new.fail["set"] = [die]
    monkeypatch.setattr(_handover, "REPLY_WAIT", 0.5)
    with pytest.raises(_handover.HandOverFailed):
        move.run()
    assert move.items == before and move.owners == {cs.USER_TOKEN: "old"}


# -- worker -------------------------------------------------------------------------------


def _worker(role: str, keychain: OwnedKeychain) -> tuple[threading.Thread, int, int, int]:
    orders, tell = os.pipe()
    hear, replies = os.pipe()
    peer, feed = os.pipe()
    thread = threading.Thread(
        target=_handover.work, args=(role, orders, replies, peer, keychain.unchecked_store())
    )
    thread.start()
    return thread, tell, hear, feed


def test_a_new_version_without_installer_saves_what_only_it_holds(move: Move) -> None:
    before = move.fill(cs.USER_TOKEN)
    thread, tell, hear, feed = _worker("new", move.new)
    _handover._send(feed, {"kind": cs.USER_TOKEN, "document": before[cs.USER_TOKEN]})
    _handover._send(tell, {"step": "receive", "kind": cs.USER_TOKEN, "number": 1})
    assert _handover._receive(hear) == {"ok": True, "number": 1}
    move.items.clear()  # the old version deleted it, and then the installer died
    os.close(tell)
    thread.join(5)
    assert move.items == before and move.owners == {cs.USER_TOKEN: "new"}


def test_a_new_version_without_installer_replaces_nothing(move: Move) -> None:
    before = move.fill(cs.USER_TOKEN)
    thread, tell, hear, feed = _worker("new", move.new)
    _handover._send(feed, {"kind": cs.USER_TOKEN, "document": before[cs.USER_TOKEN]})
    _handover._send(tell, {"step": "receive", "kind": cs.USER_TOKEN})
    _handover._receive(hear)
    os.close(tell)
    thread.join(5)
    assert move.owners == {cs.USER_TOKEN: "old"}


@pytest.mark.parametrize(
    "role, order",
    [
        ("new", {"step": "remove", "kind": cs.USER_TOKEN}),
        ("new", {"step": "take"}),
        ("old", {"step": "add", "kind": cs.USER_TOKEN}),
        ("old", {"step": "__init__"}),
        ("old", {"step": "remove", "kind": "other"}),
        ("old", {"step": "send", "kind": cs.USER_TOKEN}),
        ("old", {}),
    ],
)
def test_a_worker_does_only_its_own_steps(move: Move, role: str, order: dict) -> None:
    before = move.fill(cs.USER_TOKEN)
    thread, tell, hear, feed = _worker(role, getattr(move, role))
    _handover._send(tell, order)
    answer = _handover._receive(hear)
    _handover._send(tell, {"step": "bye"})
    thread.join(5)
    assert answer is not None and answer["ok"] is False and SECRET not in str(answer)
    assert move.items == before


@pytest.mark.parametrize(
    "message",
    [
        {"kind": cs.PRIVATE_KEY, "document": "{}"},
        {"kind": cs.USER_TOKEN, "document": 5},
        {"kind": cs.USER_TOKEN, "document": SECRET},
    ],
)
def test_a_wrong_document_is_refused_without_quoting_it(move: Move, message: dict) -> None:
    thread, tell, hear, feed = _worker("new", move.new)
    _handover._send(feed, message)
    _handover._send(tell, {"step": "receive", "kind": cs.USER_TOKEN})
    answer = _handover._receive(hear)
    _handover._send(tell, {"step": "bye"})
    thread.join(5)
    assert answer is not None and answer["ok"] is False and SECRET not in str(answer)


def test_frames_have_a_limit_and_a_deadline() -> None:
    out, into = os.pipe()
    with pytest.raises(ValueError):
        _handover._send(into, {"x": "x" * _handover._MAX_FRAME})
    with pytest.raises(TimeoutError):
        _handover._receive(out, time.monotonic() + 0.01)
    os.write(into, _handover._LENGTH.pack(_handover._MAX_FRAME + 1))
    with pytest.raises(ValueError):
        _handover._receive(out)
    os.write(into, _handover._LENGTH.pack(len(SECRET)) + SECRET.encode())
    with pytest.raises(ValueError) as wrong:
        _handover._receive(out)
    assert wrong.value.__context__ is None  # the JSON error would quote the text
    os.write(into, _handover._LENGTH.pack(5) + b"x")
    os.close(into)
    assert _handover._receive(out) is None
    os.close(out)


def test_no_client_call_can_move_a_credential(move: Move) -> None:
    before = move.fill(cs.USER_TOKEN)
    with policy.read_only_call(), pytest.raises(destructive.DestructiveOperationDenied):
        move.old.unchecked_store().remove_exact(cs.USER_TOKEN, before[cs.USER_TOKEN])
    assert move.items == before


def test_the_installer_can_load_it_without_any_package() -> None:
    tree = ast.parse(Path(_handover.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add(node.module)
    # sys.stdlib_module_names is there from Python 3.10 on, the oldest supported one.
    assert names <= sys.stdlib_module_names


# -- real processes ---------------------------------------------------------------------------

# The keychain of these processes is a file. DIE names a step at which one kills itself.
PROCESS = """
import json, os, sys
from pathlib import Path
from applemusic_mcp import _handover, credential_store as cs
path, me, die = Path(sys.argv[1]), sys.argv[3], sys.argv[2]
class Store:
    def _all(self): return json.loads(path.read_text())
    def _write(self, items): path.write_text(json.dumps(items))
    def check_ready(self): print("noise")
    def check_document(self, kind, raw): pass
    def take_all(self):
        assert all(owner == me for owner, _ in self._all().values())
        return {kind: raw for kind, (_, raw) in self._all().items()}
    def holds(self, kind, raw):
        item = self._all().get(kind)
        assert item is None or item[0] == me
        return (item and item[1]) == raw
    def remove_exact(self, kind, raw):
        assert self.holds(kind, raw)
        items = self._all(); del items[kind]; self._write(items)
        if die == me: os._exit(9)
    def add_exact(self, kind, raw):
        assert self._all().get(kind) is None
        if die == me: os._exit(9)
        self._write({**self._all(), kind: [me, raw]})
cs.CredentialStore = Store
sys.exit(_handover.main(sys.argv[3:]))
"""


def _move_processes(tmp_path: Path, die: str) -> dict[str, list[str]]:
    keychain = tmp_path / "keychain.json"
    keychain.write_text(json.dumps({kind: ["old", SECRET + kind] for kind in cs.KINDS}))
    command = [sys.executable, "-c", PROCESS, str(keychain), die]
    env = {"PYTHONPATH": str(Path(applemusic_mcp.__file__).parents[1]), "HOME": str(tmp_path)}
    try:
        _handover.move(
            command,
            command,
            env=env,
            before_change=lambda: None,
            activate=lambda: None,
            notify=lambda text: None,
        )
    finally:
        result = json.loads(keychain.read_text())
    return result


def test_two_real_processes_move_everything(tmp_path: Path) -> None:
    assert _move_processes(tmp_path, "") == {kind: ["new", SECRET + kind] for kind in cs.KINDS}


def test_a_killed_new_process_changes_nothing(tmp_path: Path) -> None:
    with pytest.raises(_handover.HandOverFailed):
        _move_processes(tmp_path, "new")
    items = json.loads((tmp_path / "keychain.json").read_text())
    assert items == {kind: ["old", SECRET + kind] for kind in cs.KINDS}


def test_a_killed_old_process_loses_nothing(tmp_path: Path) -> None:
    with pytest.raises(_handover.RecoveryRequired):
        _move_processes(tmp_path, "old")
    items = json.loads((tmp_path / "keychain.json").read_text())
    assert {kind: raw for kind, (_, raw) in items.items()} == {
        kind: SECRET + kind for kind in cs.KINDS
    }


@pytest.mark.parametrize("arguments", [[], ["old"], ["old", "x"], ["old", "99"], ["other", "0"]])
def test_nobody_else_can_start_a_worker(arguments: list[str]) -> None:
    env = {"PYTHONPATH": str(Path(applemusic_mcp.__file__).parents[1])}
    done = subprocess.run(
        [sys.executable, "-m", "applemusic_mcp._handover", *arguments],
        input=b"",
        capture_output=True,
        env=env,
    )
    assert done.returncode == 2 and done.stdout == b""
    assert b"only the installer" in done.stderr


def test_a_worker_reads_nothing_from_a_file(tmp_path: Path) -> None:
    env = {"PYTHONPATH": str(Path(applemusic_mcp.__file__).parents[1])}
    with open(os.devnull) as nothing:
        done = subprocess.run(
            [sys.executable, "-m", "applemusic_mcp._handover", "old", "1"],
            stdin=nothing,
            capture_output=True,
            env=env,
        )
    assert done.returncode == 2


# -- a worker in this process -----------------------------------------------------------------


@contextlib.contextmanager
def _started_by_an_installer() -> Iterator[tuple[int, int, int]]:
    """Put pipes where a worker expects them.

    Yields:
        Where to write orders, where to read answers, and the pipe between the workers.
    """
    kept = os.dup(0), os.dup(1)
    orders, tell = os.pipe()
    hear, replies = os.pipe()
    peer, feed = os.pipe()
    try:
        os.dup2(orders, 0)
        os.dup2(replies, 1)
        yield tell, hear, peer
    finally:  # whatever happened, the test run gets its own back
        os.dup2(kept[0], 0)
        os.dup2(kept[1], 1)
        for fd in (*kept, orders, tell, hear, replies, peer, feed):
            os.close(fd)


def test_a_worker_says_hello_and_works_until_it_is_dismissed(
    move: Move, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = move.fill(cs.USER_TOKEN)
    opened = move.old.unchecked_store()  # built before the class is replaced below

    def store() -> Any:
        os.write(1, b"noise of a library")  # must not end up among the answers
        return opened

    monkeypatch.setattr(cs, "CredentialStore", store)
    with _started_by_an_installer() as (tell, hear, peer):
        _handover._send(tell, {"step": "take", "number": 1})
        _handover._send(tell, {"step": "bye", "number": 2})
        assert _handover.main(["old", str(peer)]) == 0
        deadline = time.monotonic() + 5
        hello = _handover._receive(hear, deadline)
        answer = _handover._receive(hear, deadline)
    assert hello == {"ok": True, "protocol": _handover.PROTOCOL, "number": 0}
    assert answer == {"ok": True, "kinds": [cs.USER_TOKEN], "number": 1}
    assert move.items == before


def test_a_worker_without_a_keychain_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise cs.StoreError("a fixed text")

    monkeypatch.setattr(cs, "CredentialStore", fail)
    with _started_by_an_installer() as (_, hear, peer):
        assert _handover.main(["new", str(peer)]) == 1
        answer = _handover._receive(hear, time.monotonic() + 5)
    assert answer == {
        "ok": False,
        "error": "StoreError",
        "text": "StoreError: a fixed text",
        "number": 0,
    }


@pytest.mark.parametrize("arguments", [[], ["old"], ["old", "x"], ["old", "9999"], ["other"]])
def test_a_worker_with_wrong_arguments_opens_no_keychain(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    opened: list[int] = []
    monkeypatch.setattr(cs, "CredentialStore", lambda: opened.append(1))
    with _started_by_an_installer() as (_, _, peer):
        if arguments == ["other"]:
            arguments = ["other", str(peer)]
        assert _handover.main(arguments) == 2
    assert opened == []
    assert "only the installer uses this module" in capsys.readouterr().err


@pytest.mark.parametrize("broken", ["orders", "answers"])
def test_a_worker_ends_when_a_pipe_is_no_use(move: Move, broken: str) -> None:
    before = move.fill(cs.USER_TOKEN)
    thread, tell, hear, _ = _worker("old", move.old)
    if broken == "orders":
        os.write(tell, _handover._LENGTH.pack(1) + b"x")
    else:
        os.close(hear)
        _handover._send(tell, {"step": "take", "number": 1})
    thread.join(5)
    assert not thread.is_alive()
    os.close(tell)
    assert move.items == before and move.owners == {cs.USER_TOKEN: "old"}


# -- the installer's side of a worker ---------------------------------------------------------


@pytest.fixture
def worker(move: Move) -> Iterator[ThreadWorker]:
    """The old version, with one credential."""
    move.fill(cs.USER_TOKEN)
    peer, feed = os.pipe()
    started = ThreadWorker("old", move.old, feed)
    try:
        assert started.answer()["number"] == 0
        yield started
    finally:
        started.dismiss()
        os.close(peer)
        os.close(feed)


def test_an_answer_to_an_earlier_order_is_skipped(worker: ThreadWorker) -> None:
    worker.order("add", cs.USER_TOKEN)  # refused, and nobody reads that
    assert worker.ask("take")["kinds"] == [cs.USER_TOKEN]
    with pytest.raises(_handover._WorkerError) as refused:
        worker.ask("add", cs.USER_TOKEN)
    assert refused.value.name == "ValueError" and worker.alive


def test_a_worker_that_does_not_answer_is_stopped(
    worker: ThreadWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_handover, "REPLY_WAIT", 0.01)
    with pytest.raises(_handover._WorkerError, match="did not answer"):
        worker.answer()  # nothing was asked
    assert not worker.alive


def test_an_order_to_a_worker_that_ended_is_an_error(worker: ThreadWorker) -> None:
    worker.order("bye")
    worker.wait()
    with pytest.raises(_handover._WorkerError, match="The old version stopped"):
        worker.order("take")
    assert not worker.alive


def test_a_version_with_another_protocol_moves_nothing(
    move: Move, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = move.fill(*BOTH)
    monkeypatch.setattr(ThreadWorker, "answer", lambda self: {"ok": True, "protocol": 99})
    with pytest.raises(_handover.HandOverFailed, match="another protocol"):
        move.run()
    assert move.items == before and set(move.owners.values()) == {"old"}
    assert move.events == []
