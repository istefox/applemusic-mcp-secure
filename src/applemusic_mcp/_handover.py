"""Move the stored credentials from one Python of this project to another (update only).

macOS ties a keychain item to the Python that saved it. When an update brings another
Python, each item has to be deleted by the old one and saved by the new one, and for a
moment it exists only in memory. This module keeps that moment short and undoes it on
any failure.

Three processes take part. ``scripts/install_local.py`` runs ``move``. It starts one
worker with each Python, tells them what to do and never sees a credential. The two
workers share a pipe of their own, and the documents go through that pipe only: not
through a file, an argument, a variable, a log or the installer.

There is no command for this. A worker needs open pipes from the process that starts it.

The top of this file uses only the standard library, because the installer loads it in a
Python that has none of the packages. A worker imports the credential store itself.
"""

from __future__ import annotations

import json
import os
import select
import stat
import struct
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Final, Mapping, Optional, Sequence

if TYPE_CHECKING:
    from .credential_store import CredentialStore

PROTOCOL: Final = 1
_MAX_FRAME: Final = 256 * 1024  # a document is a few hundred bytes
_LENGTH: Final = struct.Struct(">I")

REPLY_WAIT = 30.0  # seconds; longer than a worker waits for the credential lock
UNLOCK_WAIT = 120.0  # how long an undo waits for the user to unlock the keychain
_UNLOCK_POLL = 2.0
_ORPHAN_TRIES = 5
_ORPHAN_POLL = 1.0


class HandOverFailed(Exception):
    """The move did not happen, and every item is as it was. Safe to show."""


class RecoveryRequired(Exception):
    """Where the items are is not certain. Both Pythons must stay. Safe to show."""


class _WorkerError(Exception):
    """A worker refused, or is gone. ``name`` is the class of the error it reported."""

    def __init__(self, message: str, name: str = "") -> None:
        super().__init__(message)
        self.name = name


# -- frames ---------------------------------------------------------------------------


def _send(fd: int, message: Mapping[str, Any]) -> None:
    data = json.dumps(message).encode()
    if len(data) > _MAX_FRAME:
        raise ValueError("The message is too long.")
    data = _LENGTH.pack(len(data)) + data
    while data:
        data = data[os.write(fd, data) :]


def _receive(fd: int, deadline: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Read one message, or None at the end of the pipe.

    Raises:
        TimeoutError: ``deadline`` (monotonic time) is over.
        ValueError: The other side does not speak this protocol.
    """

    def exactly(size: int) -> Optional[bytes]:
        data = b""
        while len(data) < size:
            if deadline is not None:
                left = max(0.0, deadline - time.monotonic())
                if not select.select([fd], [], [], left)[0]:
                    raise TimeoutError
            part = os.read(fd, size - len(data))
            if not part:
                return None
            data += part
        return data

    head = exactly(_LENGTH.size)
    if head is None:
        return None
    (size,) = _LENGTH.unpack(head)
    if size > _MAX_FRAME:
        raise ValueError("The message is too long.")
    body = exactly(size)
    if body is None:
        return None
    broken = False
    try:
        message = json.loads(body)
    except ValueError:  # it keeps the text, which can be a credential: not chained
        broken = True
    if broken or not isinstance(message, dict):
        raise ValueError("The message is not valid.")
    return message


# -- worker ---------------------------------------------------------------------------


class _Hands:
    """What one worker can do with the items its Python owns."""

    def __init__(self, store: CredentialStore, peer: int) -> None:
        self._store = store
        self._peer = peer
        self.documents: dict[str, str] = {}

    def check(self, kind: str) -> dict[str, Any]:
        self._store.check_ready()
        return {}

    def take(self, kind: str) -> dict[str, Any]:
        self.documents = self._store.take_all()
        return {"kinds": sorted(self.documents)}

    def send(self, kind: str) -> dict[str, Any]:
        _send(self._peer, {"kind": kind, "document": self.documents[kind]})
        return {}

    def receive(self, kind: str) -> dict[str, Any]:
        message = _receive(self._peer)
        if message is None or message.get("kind") != kind:
            raise ValueError("The other worker sent something else.")
        document = message.get("document")
        if not isinstance(document, str):
            raise ValueError("The other worker sent something else.")
        self._store.check_document(kind, document)
        self.documents[kind] = document
        return {}

    def remove(self, kind: str) -> dict[str, Any]:
        self._store.remove_exact(kind, self.documents[kind])
        return {}

    def add(self, kind: str) -> dict[str, Any]:
        self._store.add_exact(kind, self.documents[kind])
        return {}

    def back_out(self, kind: str) -> dict[str, Any]:
        """Undo ``add``, whatever it managed to do."""
        if not self._store.holds(kind, None):
            self._store.remove_exact(kind, self.documents[kind])
        return {}

    def put_back(self, kind: str) -> dict[str, Any]:
        """Undo ``remove``, whatever it managed to do."""
        if not self._store.holds(kind, self.documents[kind]):
            self._store.add_exact(kind, self.documents[kind])
        return {}

    def verify(self, kind: str) -> dict[str, Any]:
        """Compare the whole keychain with what this worker holds in memory."""
        if self._store.take_all() != self.documents:
            raise ValueError("The stored credentials are not the expected ones.")
        return {}


# Which worker may be asked what. The old one never saves over anything and the new one
# never deletes anything but its own save.
_STEPS: Final = {
    "old": ("take", "send", "remove", "put_back", "verify"),
    "new": ("check", "receive", "add", "back_out", "verify"),
}


def work(role: str, orders: int, replies: int, peer: int, store: CredentialStore) -> None:
    """Carry out orders until ``bye``.

    Args:
        role: ``old`` or ``new``.
        orders: Descriptor to read orders from.
        replies: Descriptor to write answers to.
        peer: Descriptor of the pipe between the workers.
        store: The keychain, seen by this Python.
    """
    from .credential_store import KINDS, StoreError

    hands = _Hands(store, peer)
    while True:
        try:
            order = _receive(orders)
        except ValueError:
            order = None
        if order is None:
            break  # the installer is gone
        step, kind = order.get("step"), order.get("kind", "")
        if step == "bye":
            return
        try:
            if step not in _STEPS[role] or kind not in ("", *KINDS):
                raise ValueError("The order is not known.")
            answer = {"ok": True, **getattr(hands, step)(kind)}
        except StoreError as error:  # fixed texts, never with a value
            answer = {"ok": False, "error": type(error).__name__, "text": str(error)}
        except Exception as error:  # its text could quote a document
            answer = {"ok": False, "error": type(error).__name__, "text": "The step failed."}
        try:
            # The number lets the installer skip the answer to an order it gave up on.
            _send(replies, {**answer, "number": order.get("number")})
        except OSError:
            break
    if role == "new":
        _save_orphans(hands, store)


def _save_orphans(hands: _Hands, store: CredentialStore) -> None:
    """Save what may exist only in this process, after the installer disappeared.

    An item that is still there, of whichever Python, makes the save fail and stays.
    The old worker may be in the middle of a deletion, hence more than one attempt.
    """
    for attempt in range(_ORPHAN_TRIES):
        if attempt:
            time.sleep(_ORPHAN_POLL)
        for kind, document in hands.documents.items():
            try:
                store.add_exact(kind, document)
            except Exception:  # there is nobody left to tell
                continue


def main(argv: Sequence[str]) -> int:
    """Run a worker. Only ``move`` starts one.

    Args:
        argv: The role, and the descriptor of the pipe between the workers.
    """
    refused = "applemusic-mcp-secure: only the installer uses this module."
    try:
        role, peer = argv[0], int(argv[1])
        known = role in _STEPS
        # Never a terminal or a file: what goes through these must not be kept or seen.
        pipes = all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in (0, 1, peer))
    except (IndexError, ValueError, OSError, OverflowError):
        known = pipes = False
    if not (known and pipes):
        print(refused, file=sys.stderr)
        return 2
    # A stray print of a library must not end up among the answers.
    replies = os.dup(1)
    with open(os.devnull, "w") as nowhere:
        os.dup2(nowhere.fileno(), 1)

    from .credential_store import CredentialStore, StoreError

    try:
        store = CredentialStore()
    except StoreError as error:
        text = str(error)
        _send(replies, {"ok": False, "error": type(error).__name__, "text": text, "number": 0})
        return 1
    _send(replies, {"ok": True, "protocol": PROTOCOL, "number": 0})
    work(role, 0, replies, peer, store)
    return 0


# -- installer side --------------------------------------------------------------------


class Worker:
    """One worker process, seen from the installer.

    Args:
        role: ``old`` or ``new``.
        command: How to start it, without the arguments of ``main``.
        peer: Descriptor to pass on.
        env: Its whole environment.
    """

    def __init__(
        self, role: str, command: Sequence[str], peer: int, env: Mapping[str, str]
    ) -> None:
        self.role = role
        self.alive = True
        self._number = 0
        self._process = subprocess.Popen(
            [*command, role, str(peer)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # A traceback could quote a document, so it goes nowhere.
            stderr=subprocess.DEVNULL,
            pass_fds=(peer,),
            env=dict(env),
            bufsize=0,
            # Ctrl-C reaches the installer alone, which then undoes the move in order.
            start_new_session=True,
        )
        assert self._process.stdin is not None and self._process.stdout is not None
        self._orders = self._process.stdin.fileno()
        self._replies = self._process.stdout.fileno()

    def order(self, step: str, kind: str = "") -> None:
        """Send an order without waiting for the answer."""
        self._number += 1
        try:
            _send(self._orders, {"step": step, "kind": kind, "number": self._number})
        except OSError:
            self.stop()
            raise _WorkerError(f"The {self.role} version stopped.") from None

    def answer(self) -> dict[str, Any]:
        """Wait for an answer.

        Raises:
            _WorkerError: The worker refused, stopped or did not answer in time.
        """
        deadline = time.monotonic() + REPLY_WAIT
        try:
            message = _receive(self._replies, deadline)
            # Ctrl-C can have left the answer to an earlier order unread.
            while message is not None and message.get("number") != self._number:
                message = _receive(self._replies, deadline)
        except (OSError, ValueError):  # TimeoutError is an OSError
            message = None
        if message is None:
            # Without an answer nobody knows what it did. It must do nothing more.
            self.stop()
            raise _WorkerError(f"The {self.role} version stopped or did not answer.")
        if message.get("ok") is not True:
            raise _WorkerError(str(message.get("text", "")), str(message.get("error", "")))
        return message

    def ask(self, step: str, kind: str = "") -> dict[str, Any]:
        """Send an order and wait for the answer."""
        self.order(step, kind)
        return self.answer()

    def stop(self) -> None:
        """End the process at once, with what it holds in memory."""
        self.alive = False
        self._process.kill()
        self._process.wait()

    def dismiss(self) -> None:
        """Let the worker end by itself: nothing depends on it any more."""
        if self.alive:
            try:
                self.order("bye")
                self._process.wait(timeout=REPLY_WAIT)
            except (_WorkerError, subprocess.TimeoutExpired, KeyboardInterrupt):
                # Ctrl-C here is too late to undo a finished move, so it only ends the wait.
                self.stop()
        self.alive = False
        for pipe in (self._process.stdin, self._process.stdout):
            if pipe is not None:
                pipe.close()


def move(
    old_command: Sequence[str],
    new_command: Sequence[str],
    *,
    env: Mapping[str, str],
    before_change: Callable[[], None],
    activate: Callable[[], None],
    notify: Callable[[str], None],
    start: Callable[[str, Sequence[str], int, Mapping[str, str]], Any] = Worker,
) -> int:
    """Move every stored credential to the new Python.

    Args:
        old_command: How to start a worker with the Python that owns the items.
        new_command: How to start one with the Python that takes over.
        env: The whole environment of both workers.
        before_change: Called once, just before the first deletion.
        activate: Checks and activates the new version. If it raises, it must have left
            the old version active, and the items go back.
        notify: Shows a line to the user.
        start: Starts a worker. Only tests pass their own.

    Returns:
        How many items were moved.

    Raises:
        HandOverFailed: It did not work, and everything is as before.
        RecoveryRequired: It did not work, and not everything could be undone.
    """
    peer_out, peer_in = os.pipe()
    workers = []
    try:
        try:
            old = start("old", old_command, peer_in, env)
            workers.append(old)
            new = start("new", new_command, peer_out, env)
            workers.append(new)
        finally:
            # A worker sees the end of this pipe only if nobody else keeps it open.
            os.close(peer_in)
            os.close(peer_out)
        try:
            for worker in workers:
                if worker.answer().get("protocol") != PROTOCOL:
                    raise _WorkerError(f"The {worker.role} version speaks another protocol.")
            kinds = [str(kind) for kind in old.ask("take")["kinds"]]
            new.ask("check")
            for kind in kinds:
                # Both at once: a pipe holds little, so one waits for the other.
                old.order("send", kind)
                new.order("receive", kind)
                old.answer()
                new.answer()
            before_change()
        except (_WorkerError, OSError) as error:
            raise HandOverFailed(f"The credentials were not touched. Reason: {error}") from None

        touched: list[str] = []
        try:
            for kind in kinds:
                touched.append(kind)
                old.ask("remove", kind)
                new.ask("add", kind)
            new.ask("verify")
            activate()
        except BaseException as failure:  # also Ctrl-C: an item may be in memory only
            reason = str(failure) or type(failure).__name__
            if _undo(old, new, touched, notify):
                raise HandOverFailed(
                    f"The credentials are where they were. Reason: {reason}"
                ) from None
            raise RecoveryRequired(
                "The update stopped, and the credentials could not all be put back. "
                f"Reason: {reason}"
            ) from None
        return len(kinds)
    finally:
        for worker in workers:
            worker.dismiss()


def _undo(old: Any, new: Any, touched: list[str], notify: Callable[[str], None]) -> bool:
    """Put the items back, the last one first. True if the old state is proven."""
    for kind in reversed(touched):
        if old.alive:
            # A new version that is gone cannot undo its save. The old one then finds
            # an item it cannot read, leaves it alone, and the state is uncertain.
            if new.alive:
                _insist(new, "back_out", kind, notify)
            if old.alive:
                _insist(old, "put_back", kind, notify)
        if not old.alive and new.alive:
            # The old memory is gone. What only the new one still holds must be saved.
            _insist(new, "add", kind, notify)
    return bool(old.alive and _insist(old, "verify", "", notify))


def _insist(worker: Any, step: str, kind: str, notify: Callable[[str], None]) -> bool:
    """Ask, and ask again while the keychain is locked. True if it worked."""
    deadline = time.monotonic() + UNLOCK_WAIT
    told = False
    while True:
        try:
            try:
                worker.ask(step, kind)
                return True
            except _WorkerError as error:
                if error.name != "StoreLocked" or time.monotonic() >= deadline:
                    return False
            if not told:
                told = True
                _notify_safely(
                    notify,
                    "Unlock the login keychain now, so that the credentials can be put back.",
                )
            time.sleep(_UNLOCK_POLL)
        except KeyboardInterrupt:
            continue  # stopping here would lose what is in memory; every step can be repeated


def _notify_safely(notify: Callable[[str], None], text: str) -> None:
    """Show a line if somebody still reads the output. The items must go back anyway."""
    try:
        notify(text)
    except OSError:
        pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
