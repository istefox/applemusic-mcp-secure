"""Tests for the login keychain store (ADR 0001, sections 5 and 8, checks C6 and C7)."""

import ast
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import types
from pathlib import Path

import pytest

import applemusic_mcp
from applemusic_mcp import credential_store as cs

from .fake_keychain import DELETE_DENIED, DENIED, NOT_FOUND, FakeKeychain

# The fixture of every test replaces them with a refusal.
REAL_SECURITY, REAL_BACKEND = cs.MacSecurity, cs._macos_backend
REAL_LOCK_FOLDER = cs._lock_folder

OLD, NEW = "FAKE-old-secret", "FAKE-new-secret"


@pytest.fixture(autouse=True)
def project_process(monkeypatch, tmp_path):
    """A process that passes the checks at start, on any platform."""
    monkeypatch.setattr(cs.sys, "platform", "darwin")
    monkeypatch.setattr(cs, "_is_isolated", lambda: True)
    monkeypatch.setattr(cs, "_store", None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for name in list(os.environ):
        if name.startswith("KEYRING_PROPERTY_") or name in (
            "PYTHON_KEYRING_BACKEND",
            "SSLKEYLOGFILE",
            "KEYCHAIN_PATH",
        ):
            monkeypatch.delenv(name)


@pytest.fixture
def keychain():
    return FakeKeychain()


@pytest.fixture
def with_old(keychain):
    """A keychain that already holds a user token, with its call log cleared."""
    keychain.store().save(cs.USER_TOKEN, OLD)
    keychain.calls.clear()
    return keychain


def assert_no_secret(error, *captured):
    """Neither the error, nor its chain, nor any output may quote a value."""
    text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    seen, link = [], error
    while link is not None:
        seen += [str(link), repr(link), repr(link.args), repr(vars(link))]
        link = link.__cause__ or link.__context__
    for part in (text, *seen, *captured):
        assert OLD not in part and NEW not in part


# --- Normal use ---


def test_save_and_read_user_token(keychain):
    store = keychain.store()
    store.save(cs.USER_TOKEN, NEW)
    credential = store.read(cs.USER_TOKEN)
    assert (credential.kind, credential.value) == (cs.USER_TOKEN, NEW)
    assert credential.expires_at is None
    assert NEW not in repr(credential)
    assert set(keychain.items) == {"music-user-token"}


def test_private_key_keeps_its_ids_in_the_same_item(keychain):
    store = keychain.store()
    store.save(cs.PRIVATE_KEY, NEW, team_id="TEAM", key_id="KEY")
    credential = store.read(cs.PRIVATE_KEY)
    assert (credential.value, credential.team_id, credential.key_id) == (NEW, "TEAM", "KEY")
    doc = json.loads(keychain.items["musickit-private-key"])
    assert set(doc) == {
        "schema", "kind", "value", "created_at", "expires_at", "team_id", "key_id",
    }  # fmt: skip


@pytest.mark.parametrize(
    "kind, value, extra",
    [
        ("other", NEW, {}),
        (cs.USER_TOKEN, "", {}),
        (cs.PRIVATE_KEY, NEW, {"team_id": "TEAM"}),
        (cs.PRIVATE_KEY, NEW, {"key_id": "KEY"}),
    ],
)
def test_save_refuses_incomplete_credentials(keychain, kind, value, extra):
    with pytest.raises(ValueError) as caught:
        keychain.store().save(kind, value, **extra)
    assert_no_secret(caught.value)
    assert keychain.calls == []


def test_save_replaces_the_old_value(with_old):
    with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.store().read(cs.USER_TOKEN).value == NEW


def test_delete_reports_whether_there_was_an_item(with_old):
    store = with_old.store()
    assert store.delete(cs.USER_TOKEN) is True
    assert store.delete(cs.USER_TOKEN) is False
    assert with_old.items == {}


def test_status_never_returns_the_value(with_old):
    store = with_old.store()
    present = store.status(cs.USER_TOKEN)
    assert present == cs.ItemStatus("present")
    assert store.status(cs.PRIVATE_KEY).state == "missing"
    store.save(cs.USER_TOKEN, NEW, expires_at=time.time() - 5)
    assert store.status(cs.USER_TOKEN).state == "expired"
    with_old.is_unlocked = False
    locked = store.status(cs.USER_TOKEN)
    assert locked.state == "not readable"
    assert isinstance(locked.error, cs.StoreLocked)
    assert NEW not in repr(locked)


def test_future_expiry_is_kept(keychain):
    store = keychain.store()
    store.save(cs.USER_TOKEN, NEW, expires_at=time.time() + 3600)
    assert store.read(cs.USER_TOKEN).expires_at.endswith("Z")


# --- Checks at start (C6) ---


def refused_at_start(keychain, error):
    """The store refuses, and neither creates a backend nor touches an item."""
    made = []
    with pytest.raises(error) as caught:
        cs.CredentialStore(security=keychain, backend_factory=lambda: made.append(1))
    assert made == [] and keychain.calls == []
    return str(caught.value)


@pytest.mark.parametrize(
    "name",
    [
        "PYTHON_KEYRING_BACKEND",
        "KEYRING_PROPERTY_KEYCHAIN",
        "KEYRING_PROPERTY_ANYTHING",
        "SSLKEYLOGFILE",
        "KEYCHAIN_PATH",
    ],
)
@pytest.mark.parametrize("content", ["hidden-content", ""])
def test_refuses_each_variable(keychain, monkeypatch, name, content):
    monkeypatch.setenv(name, content)
    message = refused_at_start(keychain, cs.StoreBackendRejected)
    assert name in message and "hidden-content" not in message


@pytest.mark.parametrize(
    "text",
    [
        "[backend]\ndefault-keyring=keyring.backends.null.Keyring\n",
        "[backend]\nkeyring-path=/hidden-content\n",
        "[backend]\ndefault-keyring=keyring.backends.macOS.Keyring\nkeyring-path=/x\n",
        "not a configuration file",
        b"[backend]\n\xff\xfe",
    ],
)
def test_refuses_each_config_file(keychain, text):
    path = cs._keyring_config_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    message = refused_at_start(keychain, cs.StoreBackendRejected)
    assert str(path) in message and "hidden-content" not in message


def test_accepts_a_config_file_that_names_the_macos_backend(keychain):
    path = cs._keyring_config_path()
    path.parent.mkdir(parents=True)
    path.write_text("[backend]\ndefault-keyring=keyring.backends.macOS.Keyring\n")
    keychain.store()


def test_config_path_is_the_one_keyring_uses(monkeypatch):
    from keyring.util import platform_

    # The Linux rule is the one keyring applies on macOS.
    for value in ("/some/where", ""):
        monkeypatch.setenv("XDG_CONFIG_HOME", value)
        assert cs._keyring_config_path().parent == platform_._config_root_Linux()


def test_refuses_another_platform(keychain, monkeypatch):
    monkeypatch.setattr(cs.sys, "platform", "linux")
    refused_at_start(keychain, cs.StoreBackendRejected)


def test_refuses_python_that_is_not_isolated(keychain, monkeypatch):
    monkeypatch.setattr(cs, "_is_isolated", lambda: False)
    refused_at_start(keychain, cs.StoreInterpreterRejected)


def test_isolated_mode_comes_from_the_running_python(monkeypatch):
    monkeypatch.undo()
    assert cs._is_isolated() is bool(sys.flags.isolated)


def test_refuses_an_interpreter_without_the_project_signature(keychain):
    keychain.identity = False
    refused_at_start(keychain, cs.StoreInterpreterRejected)


def test_refuses_when_dialogs_stay_on(keychain):
    keychain.dialogs_off = False
    refused_at_start(keychain, cs.StoreStateUnknown)


@pytest.mark.parametrize("error", [OSError, AttributeError, TypeError])
def test_refuses_when_macos_lacks_the_calls(monkeypatch, error):
    def gone():
        raise error("symbol")

    monkeypatch.setattr(cs, "MacSecurity", gone)
    with pytest.raises(cs.StoreStateUnknown):
        cs.CredentialStore(backend_factory=lambda: pytest.fail("backend created"))


def test_get_store_checks_again_after_a_refusal(keychain, monkeypatch):
    monkeypatch.setattr(cs, "MacSecurity", lambda: keychain)
    monkeypatch.setattr(cs, "_macos_backend", lambda: keychain)
    keychain.identity = False
    with pytest.raises(cs.StoreInterpreterRejected):
        cs.get_store()
    keychain.identity = True
    assert cs.get_store() is cs.get_store()


def test_only_the_store_imports_keyring():
    root = Path(applemusic_mcp.__file__).parent
    users = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(n.split(".")[0] == "keyring" for n in names):
                users.add(path.name)
    assert users == {"credential_store.py"}


# --- State of the keychain ---


@pytest.mark.parametrize(
    "unlocked, is_login, error",
    [
        (False, True, cs.StoreLocked),
        (None, True, cs.StoreStateUnknown),
        (True, None, cs.StoreStateUnknown),
        (True, False, cs.StoreStateUnknown),
    ],
)
@pytest.mark.parametrize("operation", ["read", "delete", "save"])
def test_nothing_is_touched_unless_login_is_default_and_unlocked(
    with_old, unlocked, is_login, error, operation
):
    # macOS itself deletes from a locked keychain, so only this check protects the item.
    store, before = with_old.store(), dict(with_old.items)
    with_old.is_unlocked, with_old.is_login = unlocked, is_login
    with pytest.raises(error):
        args = (NEW,) if operation == "save" else ()
        getattr(store, operation)(cs.USER_TOKEN, *args)
    assert with_old.calls == [] and with_old.items == before


def lock(keychain, status=DENIED):
    """An outcome during which the keychain gets locked."""

    def outcome():
        keychain.is_unlocked = False
        keychain._raise(status)

    return outcome


def test_same_code_is_named_after_the_state(with_old):
    store = with_old.store()
    with_old.fail["get"] = [DENIED, lock(with_old)]
    with pytest.raises(cs.StoreAccessDenied):
        store.read(cs.USER_TOKEN)
    with pytest.raises(cs.StoreLocked):
        store.read(cs.USER_TOKEN)


def test_missing_is_not_reported_when_the_default_keychain_changed(keychain):
    def moved():
        keychain.is_login = False
        return None

    keychain.fail["get"] = [moved]
    with pytest.raises(cs.StoreStateUnknown):
        keychain.store().read(cs.USER_TOKEN)


def test_missing_item(keychain):
    keychain.fail["get"] = [None, NOT_FOUND]
    for _ in range(2):
        with pytest.raises(cs.CredentialMissing, match="applemusic-mcp-secure login"):
            keychain.store().read(cs.USER_TOKEN)


# --- Documents ---


def document(**changes):
    doc = {
        "schema": 1,
        "kind": cs.USER_TOKEN,
        "value": OLD,
        "created_at": "2026-12-27T00:00:00Z",
        "expires_at": None,
    }
    doc.update(changes)
    return json.dumps(doc)


@pytest.mark.parametrize(
    "raw",
    [
        OLD,
        f'{{"value": "{OLD}"',
        json.dumps([OLD]),
        json.dumps({"value": OLD}),
        document(schema=2),
        document(schema=True),
        document(kind=cs.PRIVATE_KEY),
        document(value=""),
        document(value=[OLD]),
        document(created_at="yesterday"),
        document(expires_at="soon"),
        document(expires_at=5),
    ],
)
def test_damaged_document(keychain, raw, caplog, capsys):
    keychain.items[cs.USER_TOKEN] = raw
    with pytest.raises(cs.CredentialInvalid) as caught:
        keychain.store().read(cs.USER_TOKEN)
    assert_no_secret(caught.value, caplog.text, *capsys.readouterr())


def test_private_key_without_its_ids_is_damaged(keychain):
    keychain.items[cs.PRIVATE_KEY] = document(kind=cs.PRIVATE_KEY)
    with pytest.raises(cs.CredentialInvalid):
        keychain.store().read(cs.PRIVATE_KEY)


def test_bytes_that_are_not_text(with_old):
    def garbled():
        (OLD.encode() + b"\xff").decode("utf-8")

    with_old.fail["get"] = [garbled]
    with pytest.raises(cs.CredentialInvalid) as caught:
        with_old.store().read(cs.USER_TOKEN)
    assert_no_secret(caught.value)
    assert not isinstance(caught.value.__context__, UnicodeDecodeError)


def test_expired_document(keychain):
    keychain.items[cs.USER_TOKEN] = document(expires_at="2020-01-01T00:00:00Z")
    with pytest.raises(cs.CredentialExpired):
        keychain.store().read(cs.USER_TOKEN)


# --- Deletion ---


def test_refused_deletion_says_the_item_is_still_there(with_old):
    before = dict(with_old.items)
    with_old.fail["delete"] = [DELETE_DENIED]
    with pytest.raises(cs.StoreDeleteRefused, match="music-user-token"):
        with_old.store().delete(cs.USER_TOKEN)
    assert with_old.items == before
    assert with_old.calls == ["delete"], "a second read could open a dialog"


def test_deletion_refused_because_the_keychain_was_locked_meanwhile(with_old):
    with_old.fail["delete"] = [lock(with_old)]
    with pytest.raises(cs.StoreLocked):
        with_old.store().delete(cs.USER_TOKEN)


@pytest.mark.parametrize("after", [None, DENIED])
def test_deletion_reported_as_done_is_checked(with_old, after):
    # macOS says "done", and then the item is found, or the answer is unclear.
    with_old.fail["delete"] = [lambda: None]
    with_old.fail["get"] = [after]
    with pytest.raises(cs.StoreDeleteRefused):
        with_old.store().delete(cs.USER_TOKEN)


# --- Replacement (C7) ---


def test_unreadable_old_item_stops_the_save(with_old):
    before = dict(with_old.items)
    with_old.fail["get"] = [DENIED]
    with pytest.raises(cs.StoreAccessDenied):
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.items == before and with_old.calls == ["get"]


def test_old_item_that_cannot_be_deleted_stops_the_save(with_old):
    before = dict(with_old.items)
    with_old.fail["delete"] = [DELETE_DENIED]
    with pytest.raises(cs.StoreDeleteRefused):
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.items == before and "set" not in with_old.calls


def test_failed_write_puts_the_old_value_back(with_old, caplog, capsys):
    before = dict(with_old.items)
    with_old.fail["set"] = [DENIED]
    with pytest.raises(cs.StoreReplaceFailed, match="still stored") as caught:
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert caught.value.restored is True
    assert with_old.items == before
    assert_no_secret(caught.value, caplog.text, *capsys.readouterr())


def test_wrong_read_back_puts_the_old_value_back(with_old):
    before = dict(with_old.items)

    def truncated():
        with_old.items[cs.USER_TOKEN] = NEW[:4]

    with_old.fail["set"] = [truncated]
    with pytest.raises(cs.StoreReplaceFailed) as caught:
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert caught.value.restored is True and with_old.items == before


def test_failed_restore_is_tried_once_and_declared_lost(with_old, caplog, capsys):
    with_old.fail["set"] = [DENIED, DENIED]
    with pytest.raises(cs.StoreReplaceFailed, match="is lost") as caught:
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert caught.value.restored is False
    assert with_old.items == {} and with_old.calls.count("set") == 2
    assert_no_secret(caught.value, caplog.text, *capsys.readouterr())


def test_lock_between_delete_and_add_is_declared_lost(with_old):
    def delete_then_lock():
        with_old.items.clear()
        with_old.is_unlocked = False

    with_old.fail["delete"] = [delete_then_lock]
    with pytest.raises(cs.StoreReplaceFailed, match="is lost.*StoreLocked") as caught:
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert caught.value.restored is False
    assert "set" not in with_old.calls


def interrupted():
    raise KeyboardInterrupt


def test_ctrl_c_between_delete_and_add_does_not_lose_the_old_value(with_old):
    before = dict(with_old.items)
    with_old.fail["set"] = [interrupted]
    with pytest.raises(cs.StoreReplaceFailed, match="interrupted") as caught:
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert caught.value.restored is True and with_old.items == before


def test_second_ctrl_c_is_declared_lost(with_old):
    with_old.fail["set"] = [interrupted, interrupted]
    with pytest.raises(cs.StoreReplaceFailed, match="is lost"):
        with_old.store().save(cs.USER_TOKEN, NEW)


def test_failed_first_save_leaves_nothing(keychain):
    def truncated():
        keychain.items[cs.USER_TOKEN] = NEW[:4]

    keychain.fail["set"] = [DENIED, truncated]
    with pytest.raises(cs.StoreAccessDenied):
        keychain.store().save(cs.USER_TOKEN, NEW)
    with pytest.raises(cs.CredentialInvalid):
        keychain.store().save(cs.USER_TOKEN, NEW)
    assert keychain.items == {}


def test_failed_first_save_that_cannot_be_cleaned_up_says_so(keychain):
    def truncated():
        keychain.items[cs.USER_TOKEN] = NEW[:4]

    keychain.fail["set"] = [truncated]
    keychain.fail["delete"] = [DELETE_DENIED]
    with pytest.raises(cs.StoreReplaceFailed, match="unverified item"):
        keychain.store().save(cs.USER_TOKEN, NEW)


def test_item_deleted_by_someone_else_during_a_save(with_old):
    def vanished():
        with_old.items.clear()
        with_old._raise(NOT_FOUND)

    with_old.fail["delete"] = [vanished]
    with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.store().read(cs.USER_TOKEN).value == NEW


# --- Changes at the same time (C7) ---

OTHER = "FAKE-other-secret"


def change(store, operation):
    if operation == "save":
        store.save(cs.USER_TOKEN, NEW)
    else:
        store.delete(cs.USER_TOKEN)


def value_in(keychain):
    return json.loads(keychain.items[cs.USER_TOKEN])["value"]


@pytest.mark.parametrize("had_old", [True, False])
def test_failed_save_keeps_the_value_of_a_program_that_takes_no_turns(
    keychain, had_old, caplog, capsys
):
    if had_old:
        keychain.store().save(cs.USER_TOKEN, OLD)
    elsewhere = FakeKeychain()
    elsewhere.store().save(cs.USER_TOKEN, OTHER)

    def other_value_then_failure():
        keychain.items.update(elsewhere.items)
        keychain._raise(DENIED)

    keychain.fail["set"] = [other_value_then_failure]
    with pytest.raises(cs.StoreReplaceFailed, match="that one was kept") as caught:
        keychain.store().save(cs.USER_TOKEN, NEW)
    assert value_in(keychain) == OTHER
    assert caught.value.restored is False and "lost" not in str(caught.value)
    assert_no_secret(caught.value, caplog.text, *capsys.readouterr())
    assert OTHER not in str(caught.value) + caplog.text


def test_other_value_found_by_the_read_back_is_kept(with_old):
    elsewhere = FakeKeychain()
    elsewhere.store().save(cs.USER_TOKEN, OTHER)
    with_old.fail["set"] = [lambda: with_old.items.update(elsewhere.items)]
    with pytest.raises(cs.StoreReplaceFailed, match="that one was kept"):
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert value_in(with_old) == OTHER


def test_own_document_is_removed_when_it_cannot_be_checked(with_old):
    before = dict(with_old.items)
    with_old.fail["get"] = [None, None, DENIED]  # the third read is the read-back
    with pytest.raises(cs.StoreReplaceFailed, match="still stored"):
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.items == before


def test_failed_save_keeps_a_save_made_inside_it(with_old):
    """The thread that holds the lock does not wait for itself."""

    def second_save_then_failure():
        with_old.store().save(cs.USER_TOKEN, OTHER)
        with_old._raise(DENIED)

    with_old.fail["set"] = [second_save_then_failure]
    with pytest.raises(cs.StoreReplaceFailed, match="that one was kept"):
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert value_in(with_old) == OTHER


@pytest.mark.parametrize("operation", ["save", "delete"])
def test_change_in_another_thread_waits_its_turn_or_stops(with_old, monkeypatch, operation):
    before = dict(with_old.items)
    errors = []

    def other_change():
        try:
            change(with_old.store(), operation)
        except cs.StoreError as error:
            errors.append(error)

    def other_thread_then_failure():
        calls = list(with_old.calls)
        monkeypatch.setattr(cs, "LOCK_WAIT", 0.05)
        thread = threading.Thread(target=other_change)
        thread.start()
        thread.join()
        assert with_old.calls == calls, "it touched the keychain out of turn"
        with_old._raise(DENIED)

    with_old.fail["set"] = [other_thread_then_failure]
    with pytest.raises(cs.StoreReplaceFailed, match="still stored"):
        with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.items == before
    assert [type(e) for e in errors] == [cs.StoreChangeBlocked]
    assert "Nothing was changed" in str(errors[0])


def test_change_in_another_thread_goes_on_after_a_failed_save(with_old):
    thread = threading.Thread(target=lambda: with_old.store().save(cs.USER_TOKEN, OTHER))

    def start_other_then_fail():
        thread.start()
        with_old._raise(DENIED)

    with_old.fail["set"] = [start_other_then_fail]
    with pytest.raises(cs.StoreReplaceFailed, match="still stored"):
        with_old.store().save(cs.USER_TOKEN, NEW)
    thread.join(20)
    assert value_in(with_old) == OTHER


# A second process of this project, stopped in the middle of a save. It takes the real
# lock; only the account's home is a test folder. It says when it is there, then waits.
OTHER_PROCESS = """
import sys, types
from applemusic_mcp import credential_store as cs
from tests.fake_keychain import DENIED, FakeKeychain

cs.pwd = types.SimpleNamespace(getpwuid=lambda uid: types.SimpleNamespace(pw_dir=sys.argv[1]))
keychain = FakeKeychain()

def in_the_middle():
    print("in the middle", flush=True)
    if sys.stdin.readline().strip() == "fail":
        keychain._raise(DENIED)

keychain.fail["set"] = [in_the_middle]
keychain.unchecked_store().save(cs.USER_TOKEN, "FAKE-child-secret")
"""


@pytest.fixture
def account(monkeypatch, tmp_path):
    """The home of the account, with the real choice of the folder to lock."""
    home = tmp_path / "account"
    (home / "Library").mkdir(parents=True)
    entry = types.SimpleNamespace(pw_dir=str(home))
    monkeypatch.setattr(cs, "pwd", types.SimpleNamespace(getpwuid=lambda uid: entry))
    monkeypatch.setattr(cs, "_lock_folder", REAL_LOCK_FOLDER)
    return home


@pytest.mark.parametrize("end", ["fail", "kill"])
@pytest.mark.parametrize("operation", ["save", "delete"])
def test_processes_with_different_folders_take_turns(
    with_old, account, tmp_path, monkeypatch, operation, end
):
    before = dict(with_old.items)
    root = Path(__file__).parents[1]
    env = {
        **os.environ,
        # Everything that a user can set differs from this process.
        "HOME": str(tmp_path / "other-home"),
        "APPLEMUSIC_MCP_HOME": str(tmp_path / "other-state"),
        "PYTHONPATH": os.pathsep.join([str(root / "src"), str(root)]),
    }
    child = subprocess.Popen(
        [sys.executable, "-c", OTHER_PROCESS, str(account)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert child.stdout.readline() == "in the middle\n"
        monkeypatch.setattr(cs, "LOCK_WAIT", 0.1)
        with pytest.raises(cs.StoreChangeBlocked, match="Another command"):
            change(with_old.store(), operation)
        assert with_old.items == before and with_old.calls == []

        if end == "kill":
            child.kill()
        else:
            child.stdin.write("fail\n")
            child.stdin.flush()
        assert child.wait(20) != 0
    finally:
        child.kill()
        child.communicate()
    change(with_old.store(), operation)
    assert with_old.items != before
    assert list((account / "Library").iterdir()) == [], "the lock leaves no file"


def test_waiting_change_starts_when_the_other_process_ends(with_old, account, monkeypatch):
    held = os.open(account / "Library", os.O_RDONLY)  # another process, seen from here
    cs.fcntl.flock(held, cs.fcntl.LOCK_EX)
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            os.close(held)

    monkeypatch.setattr(cs.time, "sleep", wait)
    with_old.store().save(cs.USER_TOKEN, NEW)
    assert len(waits) == 2 and value_in(with_old) == NEW


def _no_folder(monkeypatch, account):
    (account / "Library").rmdir()


def _link(monkeypatch, account):
    (account / "Library").rename(account / "elsewhere")
    (account / "Library").symlink_to(account / "elsewhere")


def _unknown_account(monkeypatch, account):
    monkeypatch.setattr(cs, "pwd", types.SimpleNamespace(getpwuid=lambda uid: {}[uid]))


def _another_owner(monkeypatch, account):
    monkeypatch.setattr(cs.os, "geteuid", lambda: os.getuid() + 1)


def _no_locks_on_this_disk(monkeypatch, account):
    def unsupported(fd, how):
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(cs.fcntl, "flock", unsupported)


def _no_locks_in_python(monkeypatch, account):
    monkeypatch.setattr(cs, "fcntl", None)


@pytest.mark.parametrize("operation", ["save", "delete"])
@pytest.mark.parametrize(
    "broken",
    [
        _no_folder,
        _link,
        _unknown_account,
        _another_owner,
        _no_locks_on_this_disk,
        _no_locks_in_python,
    ],
)
def test_without_a_lock_nothing_is_touched(with_old, account, monkeypatch, broken, operation):
    before = dict(with_old.items)
    broken(monkeypatch, account)
    with pytest.raises(cs.StoreChangeBlocked, match="cannot be kept apart"):
        change(with_old.store(), operation)
    assert with_old.items == before and with_old.calls == []


def test_ctrl_c_during_the_wait_changes_nothing_and_frees_the_lock(with_old, account, monkeypatch):
    held = os.open(account / "Library", os.O_RDONLY)
    cs.fcntl.flock(held, cs.fcntl.LOCK_EX)
    with monkeypatch.context() as patched:
        patched.setattr(cs.time, "sleep", lambda seconds: interrupted())
        with pytest.raises(KeyboardInterrupt):
            with_old.store().save(cs.USER_TOKEN, NEW)
    assert with_old.calls == []
    os.close(held)
    with_old.store().save(cs.USER_TOKEN, NEW)
    assert value_in(with_old) == NEW


# --- Calls to macOS ---


class FakeFrameworks:
    """The functions of Security and CoreFoundation that ``MacSecurity`` calls.

    Every function returns ``status[name]``, 0 by default. ``live`` counts the
    references not released yet.
    """

    def __init__(self):
        self.status, self.live, self.bits = {}, 0, 1 | 2 | 4
        self.paths = {"SecKeychainCopyDefault": b"/login", "SecKeychainCopyLogin": b"/login"}
        self.requirement = self.dialogs = None
        self.refs = {}

    def __getattr__(self, name):
        if not name.startswith(("Sec", "CF")):
            raise AttributeError(name)

        # A new plain function each time would lose argtypes, so it is kept.
        def call(*args):
            status = self.status.get(name, 0)
            if status == 0:
                getattr(self, f"_{name}", lambda *a: None)(*args)
            return self._new_ref() if name == "CFStringCreateWithCString" else status

        setattr(self, name, call)
        return call

    def _new_ref(self, value=None):
        self.live += 1
        ref = 1000 + len(self.refs)
        self.refs[ref] = value
        return ref

    def _CFRelease(self, ref):
        assert getattr(ref, "value", ref) in self.refs
        self.live -= 1

    def _CFStringCreateWithCString(self, allocator, text, encoding):
        self.requirement = text

    def _SecCodeCopySelf(self, flags, out):
        out._obj.value = self._new_ref()

    def _SecRequirementCreateWithString(self, text, flags, out):
        out._obj.value = self._new_ref()

    def _SecKeychainSetUserInteractionAllowed(self, allowed):
        self.dialogs = allowed

    def _SecKeychainGetStatus(self, keychain, out):
        assert keychain is None  # the default one
        out._obj.value = self.bits

    def _SecKeychainCopyDefault(self, out):
        out._obj.value = self._new_ref(self.paths["SecKeychainCopyDefault"])

    def _SecKeychainCopyLogin(self, out):
        out._obj.value = self._new_ref(self.paths["SecKeychainCopyLogin"])

    def _SecKeychainGetPath(self, keychain, size, buffer):
        buffer.value = self.refs[keychain.value]


@pytest.fixture
def macos(monkeypatch):
    frameworks = FakeFrameworks()
    monkeypatch.setattr(cs, "find_library", lambda name: name)
    monkeypatch.setattr(cs.ctypes, "CDLL", lambda path: frameworks)
    yield frameworks
    assert frameworks.live == 0


def test_calls_declare_their_types(macos):
    REAL_SECURITY()
    assert macos.SecKeychainGetPath.argtypes[0] is ctypes.c_void_p
    assert macos.CFStringCreateWithCString.restype is ctypes.c_void_p


def test_identity_is_asked_about_the_running_process(macos):
    assert REAL_SECURITY().has_project_identity() is True
    assert macos.requirement == f'identifier "{cs.INTERPRETER_IDENTIFIER}"'.encode()


@pytest.mark.parametrize(
    "call", ["SecCodeCopySelf", "SecRequirementCreateWithString", "SecCodeCheckValidity"]
)
def test_identity_is_refused_when_a_call_fails(macos, call):
    macos.status[call] = -67050
    assert REAL_SECURITY().has_project_identity() is False


def test_dialogs_are_switched_off(macos):
    security = REAL_SECURITY()
    assert security.disable_dialogs() is True and macos.dialogs == 0
    macos.status["SecKeychainSetUserInteractionAllowed"] = -1
    assert security.disable_dialogs() is False


def test_lock_state(macos):
    security = REAL_SECURITY()
    assert security.unlocked() is True
    macos.bits = 2 | 4  # readable and writable, not unlocked
    assert security.unlocked() is False
    macos.status["SecKeychainGetStatus"] = -25294
    assert security.unlocked() is None


def test_default_keychain(macos):
    security = REAL_SECURITY()
    assert security.default_is_login() is True
    macos.paths["SecKeychainCopyDefault"] = b"/other"
    assert security.default_is_login() is False


@pytest.mark.parametrize(
    "call", ["SecKeychainCopyDefault", "SecKeychainCopyLogin", "SecKeychainGetPath"]
)
def test_default_keychain_unknown(macos, call):
    macos.status[call] = -25307
    assert REAL_SECURITY().default_is_login() is None


def test_backend_is_named_directly(monkeypatch):
    """Not through keyring's selection, which the environment can steer."""
    module = types.SimpleNamespace(Keyring=lambda: "the macOS backend")
    monkeypatch.setitem(sys.modules, "keyring.backends.macOS", module)
    assert REAL_BACKEND() == "the macOS backend"


def test_a_normal_run_cannot_reach_the_real_keychain(keychain):
    """Checks on the real one are separate programs, started by hand in a test Mac."""
    for real in (
        cs.MacSecurity,
        cs._macos_backend,
        cs.CredentialStore,
        cs.get_store,
        lambda: cs.CredentialStore(security=keychain),
    ):
        with pytest.raises(pytest.fail.Exception, match="Blocked the real macOS keychain"):
            real()


# --- readiness without an item ------------------------------------------------


@pytest.mark.parametrize(
    "unlocked,login,error",
    [
        (True, True, None),
        (False, True, cs.StoreLocked),
        (None, True, cs.StoreStateUnknown),
        (True, False, cs.StoreStateUnknown),
        (True, None, cs.StoreStateUnknown),
    ],
)
def test_readiness_is_checked_without_touching_an_item(with_old, unlocked, login, error):
    store = with_old.store()
    with_old.is_unlocked, with_old.is_login = unlocked, login
    before = dict(with_old.items)
    if error is None:
        assert store.check_ready() is None
    else:
        with pytest.raises(error):
            store.check_ready()
    assert with_old.calls == [] and with_old.items == before
