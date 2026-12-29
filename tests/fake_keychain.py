"""In-memory stand-in for the macOS login keychain. Tests never use the real one."""

from __future__ import annotations

import time
from functools import lru_cache
from typing import Callable, Optional
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from applemusic_mcp import auth
from applemusic_mcp import credential_store as cs

DENIED = -25293  # also the code for "locked"
NOT_FOUND = -25300
DELETE_DENIED = -25244


class FakeKeychain:
    """Backend and Security calls in one object, with the failures seen on macOS.

    ``fail[op]`` is a list of outcomes, one per call: an OSStatus to raise, a function
    to run instead of the operation, or None to let the call through.
    """

    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.is_unlocked: Optional[bool] = True
        self.is_login: Optional[bool] = True
        self.identity = True
        self.dialogs_off = True
        self.fail: dict[str, list] = {}
        self.calls: list[str] = []
        # The exact item of each call: operation, service and account.
        self.targets: list[tuple[str, str, str]] = []

    # Security framework
    def has_project_identity(self) -> bool:
        return self.identity

    def disable_dialogs(self) -> bool:
        return self.dialogs_off

    def unlocked(self) -> Optional[bool]:
        return self.is_unlocked

    def default_is_login(self) -> Optional[bool]:
        return self.is_login

    # keyring backend
    def get_password(self, service: str, username: str) -> Optional[str]:
        def find() -> Optional[str]:
            if username in self.items and not self.is_unlocked:
                self._raise(DENIED)
            return self.items.get(username)

        self.targets.append(("get", service, username))
        return self._run("get", service, find)

    def set_password(self, service: str, username: str, password: str) -> None:
        def add() -> None:
            # As keyring does: the old item goes first, also when the keychain is locked.
            self.items.pop(username, None)
            if not self.is_unlocked:
                self._raise(DENIED)
            self.items[username] = password

        self.targets.append(("set", service, username))
        self._run("set", service, add)

    def delete_password(self, service: str, username: str) -> None:
        def remove() -> None:
            if username not in self.items:
                self._raise(NOT_FOUND)
            del self.items[username]

        self.targets.append(("delete", service, username))
        self._run("delete", service, remove)

    def _run(self, op: str, service: str, action: Callable):
        assert service == "applemusic-mcp-secure"
        self.calls.append(op)
        queue = self.fail.get(op)
        outcome = queue.pop(0) if queue else None
        if callable(outcome):
            return outcome()
        if outcome is not None:
            self._raise(outcome)
        return action()

    @staticmethod
    def _raise(status: int) -> None:
        # keyring wraps its own error, and the OSStatus is only in the cause.
        try:
            raise ValueError(status, "Unknown Error")
        except ValueError as cause:
            raise RuntimeError(f"Can't use the keychain: {cause}") from cause

    def unchecked_store(self) -> cs.CredentialStore:
        """A store on any platform and interpreter, for tests that are not about them."""
        with (
            patch.object(cs, "_check_platform", lambda: None),
            patch.object(cs, "_check_environment", lambda: None),
            patch.object(cs, "_check_interpreter", lambda security: None),
        ):
            return self.store()

    def store(self) -> cs.CredentialStore:
        return cs.CredentialStore(security=self, backend_factory=lambda: self)


@lru_cache(maxsize=None)
def signing_pem() -> str:
    """A real P-256 key, made for this run only."""
    return (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


def sign_in(
    developer_token: Optional[str] = "TEST_DEV_TOKEN", user_token: Optional[str] = "TEST_USER_TOKEN"
) -> None:
    """Put credentials in the in-memory store of the test. None leaves one out.

    The developer token is the given one, already made; the key can make another.
    """
    store = cs.get_store()
    if developer_token is not None:
        store.save(cs.PRIVATE_KEY, signing_pem(), team_id="TEAM123456", key_id="KEY1234567")
        # The one of the test: conftest gives each test its own, as a server has.
        held = auth._developer_token.get()
        assert held is not None
        held._token = developer_token
        held._expires = time.time() + auth.API_TOKEN_SECONDS
    if user_token is not None:
        store.save(cs.USER_TOKEN, user_token)
