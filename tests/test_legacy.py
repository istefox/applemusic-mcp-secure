"""``migrate-legacy``: credentials that earlier versions left in files.

Every folder is a fixture below ``tmp_path``, HOME included, and every credential is made
up. What needs a terminal runs in its own process on a real one. ``acN`` in a name is the
acceptance criterion of the ticket that the test is about.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import logging
import os
import pty
import select
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from applemusic_mcp import cli, legacy, paths, provenance, server

from .fake_keychain import FakeKeychain

ROOT = Path(__file__).parents[1]
VARIABLES = ("MCP_HOME", "CONFIG_DIR", "DATA_DIR", "CACHE_DIR")
QUESTION = "or press Enter to leave it: "

# Made up. The parts are different, so that a piece of one is recognised too.
SECRET = "Qz7fakeLegacyToken.Xw9middlePart.Vk3endOfIt"
RECORDS: dict[str, dict[str, Any]] = {
    "developer_token": {
        "token": SECRET,
        "created": 1700000000,
        "expires": 1715552000,
        "team_id": "TEAM123456",
        "key_id": "KEY1234567",
    },
    "music_user_token": {"music_user_token": SECRET, "created": "2025-12-19T20:51:07Z"},
    "harvested_token": {"token": SECRET, "expires": 1715552000, "source": "harvested"},
}
PREFERENCES = {"team_id": "TEAM123456", "private_key_path": "~/k.p8", "auto_search": True}


def assert_no_secret(*texts: str) -> None:
    """No text holds the made-up credential, or eight characters in a row of it."""
    pieces = {SECRET[i : i + 8] for i in range(len(SECRET) - 7)}
    for text in texts:
        assert not [piece for piece in pieces if piece in text]


def snapshot(root: Path) -> dict[str, tuple[object, ...]]:
    """Return kind, mode, date and content of everything below ``root``, and of itself."""
    found: dict[str, tuple[object, ...]] = {}
    for path in (root, *sorted(root.rglob("*"))):
        info = path.lstat()
        if path.is_symlink():
            content = os.readlink(path)
        elif path.is_file():
            content = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            content = ""
        found[str(path.relative_to(root))] = (info.st_mode, info.st_mtime_ns, content)
    return found


def make(path: Path, content: object = None, mode: int = 0o644) -> Path:
    """Write a file, and its folders as an old version did: others can read them."""
    missing = [p for p in path.parents if not p.exists()]
    for parent in reversed(missing):
        parent.mkdir()
        parent.chmod(0o755)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content if isinstance(content, str) else json.dumps(content, indent=2))
    path.chmod(mode)
    return path


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty home folder, with no setting that moves anything."""
    folder = tmp_path / "home"
    folder.mkdir()
    folder.chmod(0o755)
    for name in VARIABLES:
        monkeypatch.delenv(f"APPLEMUSIC_{name}", raising=False)
    monkeypatch.setenv("HOME", str(folder))
    return folder


@pytest.fixture
def old(home: Path) -> Path:
    """A home folder with one of everything, and things that must stay."""
    config, profile = _config(home), home / ".applemusic-mcp" / "chrome" / "Default"
    for name, record in RECORDS.items():
        make(config / f"{name}.json", record)
    make(config / "config.json", {**PREFERENCES, "music_user_token": SECRET})
    make(config / "auth.html", f"<script>{SECRET}</script>")
    make(config / "AuthKey_TEST.p8", "private key")
    make(profile / "Cookies", SECRET)
    make(profile / "Preferences", "{}")
    make(profile.parent / "Local State", "{}")
    make(home / "Documents" / "letter.txt", "mine")
    return home


def _config(home: Path) -> Path:
    return home / ".config" / "applemusic-mcp"


def _profile(home: Path) -> Path:
    return home / ".applemusic-mcp" / "chrome" / "Default"


def earlier_marker(root: Path, role: str, **changes: object) -> Path:
    """Write the ownership file that an earlier version put in a folder it made."""
    info = root.stat()
    says = {
        "version": 1,
        "application": "applemusic-mcp",
        "role": role,
        "uid": info.st_uid,
        "device": info.st_dev,
        "inode": info.st_ino,
    }
    return make(root / "applemusic-mcp-owner", {**says, **changes}, mode=0o600)


def look() -> legacy.Inventory:
    return legacy.inspect(legacy.roots())


@pytest.fixture
def command(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str]]:
    """Run the command in this process, as if it was on a terminal."""

    def run(*arguments: str, answer: Callable[[str], str] | str = "") -> tuple[int, str]:
        def reply(prompt: str) -> str:
            print(prompt)
            return answer(prompt) if callable(answer) else answer

        monkeypatch.setattr(cli, "_is_terminal", lambda stream: True)
        monkeypatch.setattr("builtins.input", reply)
        monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "migrate-legacy", *arguments])
        with pytest.raises(SystemExit) as stop:
            cli.main()
        shown = capsys.readouterr()
        assert_no_secret(shown.out, shown.err)
        return int(stop.value.code or 0), shown.out + shown.err

    return run


# -- a process of its own -------------------------------------------------------

# Without a controlling terminal, Ctrl+C is only a character and interrupts nothing.
TAKE_TERMINAL = "import fcntl, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
# The fixtures of conftest do not reach another process. There, the keychain, the network
# and another program end it with a code of their own.
GUARDS = """
import os, socket, subprocess, sys
from applemusic_mcp import credential_store as cs
cs.MacSecurity = cs._macos_backend = lambda *a, **k: os._exit(97)
socket.socket.connect = lambda *a, **k: os._exit(98)
subprocess.Popen.__init__ = lambda *a, **k: os._exit(99)
"""
# Prints the name of everything that is opened, from here on.
OPENED = """
def _opened(event, args):
    if event == "open" or event in ("os.listdir", "os.scandir"):
        os.write(2, f"@{event} {args[0]}\\n".encode())
sys.addaudithook(_opened)
"""
READY = """
class Ready:
    def check_ready(self):
        os.write(1, b"@ready\\n")
cs._store = Ready()
"""
AS_MODULE = "import runpy; runpy.run_module('applemusic_mcp.cli', run_name='__main__')"


def _environment(home: Path, **more: str) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TERM": "dumb",
        **more,
    }


def on_terminal(
    home: Path, *arguments: str, answers: tuple[str, ...] = (), code: str = "", **env: str
) -> tuple[int, str]:
    """Run the real entry point on a terminal, and type one answer per question."""
    ours, theirs = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", TAKE_TERMINAL + GUARDS + code + AS_MODULE, *arguments],
        env=_environment(home, **env),
        cwd=home,
        stdin=theirs,
        stdout=theirs,
        stderr=theirs,
        start_new_session=True,
    )
    os.close(theirs)
    output, asked, deadline = b"", 0, time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if select.select([ours], [], [], 0.1)[0]:
                try:
                    chunk = os.read(ours, 4096)
                except OSError as exc:  # Linux reports a closed terminal like this
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                output += chunk
            elif process.poll() is not None:
                break
            if output.count(QUESTION.encode()) > asked:
                assert asked < len(answers), output.decode()
                os.write(ours, answers[asked].encode())
                asked += 1
        code_, text = process.wait(timeout=10), output.decode()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(ours)
    assert_no_secret(text)
    assert "Traceback" not in text
    return code_, text


# -- AC1: what is found ---------------------------------------------------------


def test_ac1_every_kind_is_shown_by_type_and_place(old: Path) -> None:
    found = look()
    assert found.problems == ()
    assert [(item.kind, item.place) for item in found.residues] == [
        ("developer token", "~/.config/applemusic-mcp/developer_token.json"),
        ("Music User Token", "~/.config/applemusic-mcp/music_user_token.json"),
        ("token of Apple's web player", "~/.config/applemusic-mcp/harvested_token.json"),
        ("Music User Token", "~/.config/applemusic-mcp/config.json, field music_user_token"),
        ("old sign-in page", "~/.config/applemusic-mcp/auth.html"),
        ("browser session", "~/.applemusic-mcp/chrome/Default/Cookies"),
    ]
    assert not any(item.blocked for item in found.residues)
    assert_no_secret(repr(found))  # also if one ends up in a log


def test_ac1_the_command_shows_what_was_found(old: Path, command: Callable[..., Any]) -> None:
    code, output = command()
    assert code == 0
    for item in look().residues:
        assert f"  - {item.kind}: {item.place}\n" in output
    assert "AuthKey_TEST" not in output and "can't be moved to the keychain" in output
    assert "migrate-legacy --apply" in output


MALFORMED: dict[str, bytes] = {
    "empty": b"",
    "not JSON": SECRET.encode(),
    "cut": json.dumps(RECORDS["developer_token"]).encode()[:-5],
    "list": json.dumps([SECRET]).encode(),
    "text": json.dumps(SECRET).encode(),
    "same name twice": f'{{"token": "x", "token": "{SECRET}"}}'.encode(),
    "NaN": f'{{"token": "{SECRET}", "expires": NaN}}'.encode(),
    "not UTF-8": b'{"token": "\xff' + SECRET.encode() + b'"}',
    "no token": b'{"created": 1}',
    "empty token": b'{"token": "  "}',
    "number for a token": b'{"token": 7}',
    "other field": json.dumps({"token": SECRET, "note": "x"}).encode(),
    "wrong date": json.dumps({"token": SECRET, "expires": "soon"}).encode(),
    "true for a date": json.dumps({"token": SECRET, "expires": True}).encode(),
    "number for a team": json.dumps({"token": SECRET, "team_id": 7}).encode(),
    "too deep": b"[" * 200_000,
    "too large": json.dumps({"token": SECRET}).encode() + b" " * (1024 * 1024),
}


@pytest.mark.parametrize("content", MALFORMED.values(), ids=MALFORMED.keys())
def test_ac1_a_strange_file_is_only_reported(
    home: Path, command: Callable[..., Any], content: bytes
) -> None:
    make(_config(home) / "developer_token.json", content)
    before = snapshot(home)
    code, output = command("--apply", answer="remove")
    assert code == 1
    assert "developer token: ~/.config/applemusic-mcp/developer_token.json" in output
    assert legacy.UNKNOWN in output and QUESTION not in output
    assert snapshot(home) == before


@pytest.mark.parametrize("name", RECORDS)
def test_ac1_a_token_in_the_settings_is_found_in_both_forms(home: Path, name: str) -> None:
    for value in (SECRET, RECORDS[name]):
        make(_config(home) / "config.json", {**PREFERENCES, name: value})
        found = look()
        assert [item.place for item in found.residues] == [
            f"~/.config/applemusic-mcp/config.json, field {name}"
        ]
        assert found.problems == ()


@pytest.mark.parametrize(
    "extra",
    [
        {"api_token": SECRET},
        {"Session_Cookies": [SECRET]},
        {"deep": {"list": [{"client_secret": SECRET}]}},
        {"developer_token": {"unknown": SECRET}},
        {"music_user_token": [SECRET]},
    ],
)
def test_ac1_an_unknown_credential_field_is_reported_without_its_name(
    home: Path, extra: dict[str, Any]
) -> None:
    make(_config(home) / "config.json", {**PREFERENCES, **extra})
    found = look()
    assert found.residues == ()
    assert [(p.place, p.why) for p in found.problems] == [
        ("~/.config/applemusic-mcp/config.json", legacy.UNSUPPORTED)
    ]


def test_ac1_plain_settings_are_no_credentials(home: Path, command: Callable[..., Any]) -> None:
    make(_config(home) / "config.json", {**PREFERENCES, "token_warnings": True, "secret": ""})
    make(_config(home) / "AuthKey_TEST.p8", "private key")
    code, output = command()
    assert code == 0 and "No credentials" in output and "--apply" not in output


def test_ac1_an_interrupted_change_is_reported(home: Path) -> None:
    make(_config(home) / ".config.json.migrate-0011223344556677.tmp", {"a": SECRET})
    make(_config(home) / "config.json.tmp", {"a": SECRET})
    assert [p.why for p in look().problems] == [legacy.LEFTOVER] * 2


# -- AC2: looking changes nothing -----------------------------------------------


def test_ac2_looking_changes_nothing(old: Path) -> None:
    before = snapshot(old)
    for _ in range(2):
        code, output = on_terminal(old, "migrate-legacy")
        assert code == 0, output
        assert "Nothing was changed." in output and QUESTION not in output
        assert snapshot(old) == before


def test_ac2_looking_at_nothing_creates_nothing(home: Path) -> None:
    before = snapshot(home)
    for arguments in ((), ("--apply",)):
        code, output = on_terminal(home, "migrate-legacy", *arguments)
        assert code == 0 and "No credentials" in output, output
    assert snapshot(home) == before


@pytest.mark.parametrize("answer", ["\n", "y\n", "yes\n", "REMOVE\n", "remove \n", "\x04", "\x03"])
def test_ac2_anything_but_the_word_leaves_everything(old: Path, answer: str) -> None:
    before = snapshot(old)
    asked = (answer,) * len(look().residues)
    code, output = on_terminal(old, "migrate-legacy", "--apply", answers=asked, code=READY)
    assert snapshot(old) == before
    assert "@ready" not in output  # the keychain is not even asked about
    stopped = answer in ("\x04", "\x03")
    assert code == (1 if stopped else 0), output
    assert ("Stopped." if stopped else "Nothing was removed.") in output


@pytest.mark.parametrize("terminal", ["none", "input only", "output only"])
@pytest.mark.parametrize("arguments", [(), ("--apply",)])
def test_ac2_without_a_terminal_nothing_is_opened(
    old: Path, terminal: str, arguments: tuple[str, ...]
) -> None:
    before = snapshot(old)
    ours, theirs = pty.openpty()
    try:
        done = subprocess.run(
            [sys.executable, "-c", GUARDS + OPENED + AS_MODULE, "migrate-legacy", *arguments],
            env=_environment(old),
            cwd=ROOT,  # Python lists the current folder when it looks for modules
            stdin=theirs if terminal == "input only" else subprocess.DEVNULL,
            stdout=theirs if terminal == "output only" else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
    finally:
        os.close(ours)
        os.close(theirs)
    assert done.returncode == 2, done.stderr
    assert "needs a person at a terminal" in done.stderr
    assert not [
        line
        for line in done.stderr.splitlines()
        if line.startswith("@") and (line.endswith("applemusic-mcp") or str(old) in line)
    ]
    assert snapshot(old) == before


def test_ac2_cleaning_twice_finds_nothing_the_second_time(old: Path) -> None:
    asked = ("remove\n",) * len(look().residues)
    code, output = on_terminal(old, "migrate-legacy", "--apply", answers=asked, code=READY)
    assert code == 0, output
    assert output.count("  Removed: ") == len(asked)
    after = snapshot(old)
    for arguments in ((), ("--apply",)):
        code, output = on_terminal(old, "migrate-legacy", *arguments)
        assert code == 0 and "No credentials" in output, output
    assert snapshot(old) == after


# -- AC3: leave, or remove when it can be replaced ------------------------------


def test_ac3_only_what_was_confirmed_goes(
    old: Path, command: Callable[..., Any], keychain: FakeKeychain
) -> None:
    removed = _config(old) / "developer_token.json"
    before = snapshot(old)
    code, output = command("--apply", answer=_only("developer token: ~/.config", then="remove"))
    assert code == 0, output
    assert not removed.exists()
    after = snapshot(old)
    changed = {name for name in before if before[name] != after.get(name)}
    assert changed == {".config/applemusic-mcp", ".config/applemusic-mcp/developer_token.json"}
    assert output.count("Left as it is") == 5
    assert "not revoked with Apple" in output and "revoke the key" in output
    assert keychain.calls == []  # no item was looked up, saved or deleted


def _only(*wanted: str, then: str) -> Callable[[str], str]:
    """Answer ``then`` to the questions about ``wanted``. The question itself is the same
    for all, so the order of the residues says which one it is."""
    order = iter([f"{item.kind}: {item.place}" for item in look().residues])
    return lambda _: then if next(order).startswith(wanted) else ""


def test_ac3_the_settings_keep_everything_else(
    home: Path, command: Callable[..., Any], keychain: FakeKeychain
) -> None:
    kept = {
        "text": "caffè ☕ \ud83c",
        "big": 12345678901234567890123,
        "real": 0.1,
        "nothing": None,
        "deep": {"b": [1, {"a": False}], "a": ""},
    }
    path = _config(home) / "config.json"
    make(path, {"developer_token": SECRET, **kept, "harvested_token": RECORDS["harvested_token"]})
    code, output = command("--apply", answer="remove")
    assert code == 0, output
    assert json.loads(path.read_text()) == kept
    assert list(json.loads(path.read_text())) == list(kept)
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["config.json"]
    assert keychain.calls == []


def test_ac3_one_field_can_stay(home: Path, command: Callable[..., Any]) -> None:
    path = _config(home) / "config.json"
    make(path, {"developer_token": SECRET, "music_user_token": SECRET, "a": 1})
    code, _ = command("--apply", answer=_only("developer token", then="remove"))
    assert code == 0
    assert json.loads(path.read_text()) == {"music_user_token": SECRET, "a": 1}


@pytest.mark.parametrize("number", ["1.0e3", "1e400", "-0.0e0", "1.10"])
def test_ac3_a_number_that_would_change_stops_the_removal(
    home: Path, command: Callable[..., Any], number: str
) -> None:
    text = f'{{"developer_token": "{SECRET}", "n": {number}}}'
    path = make(_config(home) / "config.json", text)
    code, output = command("--apply", answer="remove")
    assert code == 1 and legacy.INEXACT in output and QUESTION not in output
    assert path.read_text() == text


@pytest.mark.parametrize("state", ["locked", "unknown", "not login", "error"])
def test_ac3_without_a_ready_keychain_nothing_goes(
    old: Path,
    command: Callable[..., Any],
    keychain: FakeKeychain,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    if state == "locked":
        keychain.is_unlocked = False
    elif state == "unknown":
        keychain.is_unlocked = None
    elif state == "not login":
        keychain.is_login = False
    else:

        def broken() -> None:
            raise RuntimeError(SECRET)

        monkeypatch.setattr(cli, "get_store", broken)
    before = snapshot(old)
    code, output = command("--apply", answer="remove")
    assert code == 1
    assert output.count("NOT removed: the keychain is not ready") == 1  # it stops there
    assert "  Removed: " not in output and "Nothing was removed." in output
    assert snapshot(old) == before
    assert keychain.calls == []


@pytest.mark.parametrize("name", ["developer_token.json", "config.json"])
def test_ac3_a_keychain_that_locks_meanwhile_stops_the_change(old: Path, name: str) -> None:
    """The second check is right before the change, after the new file was written."""
    before = snapshot(_config(old))
    checks: list[int] = []

    def check() -> None:
        checks.append(1)
        if len(checks) == 2:
            raise RuntimeError(SECRET)

    with pytest.raises(legacy.NotReady) as refusal:
        legacy.remove([_residue(name)], check)
    assert len(checks) == 2 and refusal.value.__cause__ is None
    after = snapshot(_config(old))
    before.pop("."), after.pop(".")  # its date: a temporary file came and went
    assert after == before


def _residue(name: str) -> legacy.Residue:
    return next(item for item in look().residues if name in item.place)


def ready() -> None:
    """A keychain that can be used."""


@pytest.mark.parametrize("call", ["write", "fsync", "replace"])
def test_ac3_a_failed_write_leaves_the_original(
    old: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    item, before = _residue("config.json"), snapshot(_config(old))

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, SECRET)

    monkeypatch.setattr(legacy.os, call, fail)
    with pytest.raises(legacy.Refused) as refusal:
        legacy.remove([item], ready)
    monkeypatch.undo()
    assert str(refusal.value) == legacy.WRITE_FAILED
    after = snapshot(_config(old))
    before.pop("."), after.pop(".")
    assert after == before


def test_ac3_an_interrupted_write_leaves_the_original(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, names = _residue("config.json"), sorted(os.listdir(_config(old)))

    def stop(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(legacy.os, "replace", stop)
    with pytest.raises(KeyboardInterrupt):
        legacy.remove([item], ready)
    assert sorted(os.listdir(_config(old))) == names
    assert SECRET in (_config(old) / "config.json").read_text()


def test_ac3_a_copy_that_stays_behind_is_reported(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _residue("config.json")

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EIO, SECRET)

    with monkeypatch.context() as broken:
        broken.setattr(legacy.os, "replace", fail)
        broken.setattr(legacy.os, "unlink", fail)
        with pytest.raises(legacy.Refused, match="temporary copy"):
            legacy.remove([item], ready)
    assert legacy.LEFTOVER in [problem.why for problem in look().problems]


def test_ac3_a_temporary_file_that_was_replaced_is_not_deleted(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _residue("config.json")

    def swap(temp: str, *args: object, **kwargs: object) -> None:
        (_config(old) / temp).rename(old / "moved")
        (_config(old) / temp).write_text("mine")
        raise OSError(errno.EIO, "x")

    monkeypatch.setattr(legacy.os, "replace", swap)
    with pytest.raises(legacy.Refused, match="temporary copy"):
        legacy.remove([item], ready)
    left = [p for p in _config(old).iterdir() if ".migrate-" in p.name]
    assert [p.read_text() for p in left] == ["mine"]


def test_ac3_what_went_before_a_failure_is_reported(
    old: Path, command: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    real, done = legacy.remove, []

    def once(items: list[legacy.Residue], check: Callable[[], None]) -> None:
        if done:
            raise legacy.NotReady
        real(items, check)
        done.append(items)

    monkeypatch.setattr(legacy, "remove", once)
    code, output = command("--apply", answer="remove")
    assert code == 1
    assert output.count("  Removed: ") == 1 and output.count("NOT removed") == 1
    assert "not revoked with Apple" in output
    assert not (_config(old) / "developer_token.json").exists()
    assert (_config(old) / "music_user_token.json").exists()


# -- AC4: only our own places ---------------------------------------------------


def test_ac4_the_rest_of_the_folders_stays(old: Path, command: Callable[..., Any]) -> None:
    names = {str(p.relative_to(old)) for p in old.rglob("*") if p.is_file()}
    code, output = command("--apply", answer="remove")
    assert code == 0, output
    config, profile = ".config/applemusic-mcp", ".applemusic-mcp/chrome/Default"
    assert names - {str(p.relative_to(old)) for p in old.rglob("*") if p.is_file()} == {
        *(f"{config}/{name}.json" for name in RECORDS),
        f"{config}/auth.html",
        f"{profile}/Cookies",
    }
    assert json.loads((_config(old) / "config.json").read_text()) == PREFERENCES
    assert (_config(old) / "AuthKey_TEST.p8").read_text() == "private key"


def test_ac4_this_version_has_folders_of_its_own(home: Path) -> None:
    assert paths.config_dir() == home / ".config" / "applemusic-mcp-secure"
    assert paths.data_dir() == home / ".applemusic-mcp-secure"
    assert paths.cache_dir() == home / ".cache" / "applemusic-mcp-secure"


def test_ac4_a_moved_base_has_the_same_names(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paths, "_pinned", None)
    for base in (home / "base", home):  # also when it is the home folder itself
        monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(base))
        assert paths.config_dir() == base / ".config" / "applemusic-mcp-secure"
        assert paths.data_dir() == base / ".applemusic-mcp-secure"
        assert paths.cache_dir() == base / ".cache" / "applemusic-mcp-secure"
        monkeypatch.setattr(paths, "_pinned", None)
        paths.pin()
        monkeypatch.setattr(paths, "_pinned", None)


def test_ac4_the_old_names_under_a_moved_base(
    home: Path, monkeypatch: pytest.MonkeyPatch, command: Callable[..., Any]
) -> None:
    """Only the command looks there, and it needs the proof of an earlier version."""
    base = home / "base"
    token = make(_config(base) / "developer_token.json", RECORDS["developer_token"])
    cookies = make(_profile(base) / "Cookies", "x")
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(base))
    shown = [
        "$APPLEMUSIC_MCP_HOME/.config/applemusic-mcp/developer_token.json",
        "$APPLEMUSIC_MCP_HOME/.applemusic-mcp/chrome/Default/Cookies",
    ]
    assert [(i.place, i.blocked) for i in look().residues] == [(p, legacy.NO_MARKER) for p in shown]
    code, output = command("--apply", answer="remove")
    assert code == 1 and QUESTION not in output and str(home) not in output, output
    assert token.exists() and cookies.exists()
    earlier_marker(token.parent, "config")
    earlier_marker(base / ".applemusic-mcp", "data")
    assert [(item.place, item.blocked) for item in look().residues] == [(p, None) for p in shown]
    code, output = command("--apply", answer="remove")
    assert code == 0, output
    assert not token.exists() and not cookies.exists()


@pytest.mark.parametrize(
    "name,value",
    [
        ("CONFIG_DIR", "~/.config/applemusic-mcp"),
        ("CONFIG_DIR", "~/.CONFIG/AppleMusic-MCP"),
        ("CONFIG_DIR", "~/.config/applemusic-mcp/mine"),
        ("DATA_DIR", "~/.applemusic-mcp"),
        ("DATA_DIR", "~/.applemusic-mcp/chrome"),
        ("CACHE_DIR", "~/.cache/applemusic-mcp"),
        ("CACHE_DIR", "~/.config/applemusic-mcp"),
    ],
)
def test_ac4_the_server_refuses_the_original_folders(
    old: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    before = snapshot(old)
    monkeypatch.setenv(f"APPLEMUSIC_{name}", value)
    monkeypatch.setattr(paths, "_pinned", None)
    with pytest.raises(paths.PathRefused, match="original project"):
        paths.pin()
    assert snapshot(old) == before  # no folder was made private or created


def test_ac4_another_way_to_the_original_folder_is_refused(old: Path) -> None:
    (old / "alias").symlink_to(_config(old).parent)
    assert paths.is_upstream(old / "alias" / "applemusic-mcp")
    assert paths.is_upstream(old / "alias" / "applemusic-mcp" / "new")
    assert not paths.is_upstream(old / "alias" / "applemusic-mcp-secure")


def _linked_file(home: Path) -> None:
    path = _config(home) / "developer_token.json"
    path.rename(home / "Documents" / "real")
    path.symlink_to(home / "Documents" / "real")


def _second_name(home: Path) -> None:
    os.link(_config(home) / "developer_token.json", home / "Documents" / "real")


def _pipe(home: Path) -> None:
    (_config(home) / "developer_token.json").unlink()
    os.mkfifo(_config(home) / "developer_token.json")


def _folder(home: Path) -> None:
    (_config(home) / "developer_token.json").unlink()
    (_config(home) / "developer_token.json").mkdir()


def _linked_root(home: Path) -> None:
    _config(home).rename(home / "Documents" / "real")
    _config(home).symlink_to(home / "Documents" / "real")


def _linked_parent(home: Path) -> None:
    (home / ".config").rename(home / "Documents" / "real")
    (home / ".config").symlink_to(home / "Documents" / "real")


def _open_parent(home: Path) -> None:
    (home / ".config").chmod(0o777)


def _open_root(home: Path) -> None:
    _config(home).chmod(0o777)


@pytest.mark.parametrize(
    "damage",
    [
        _linked_file,
        _second_name,
        _pipe,
        _folder,
        _linked_root,
        _linked_parent,
        _open_parent,
        _open_root,
    ],
)
def test_ac4_an_unsafe_place_is_not_touched(
    home: Path, command: Callable[..., Any], damage: Callable[[Path], None]
) -> None:
    make(_config(home) / "developer_token.json", RECORDS["developer_token"])
    make(home / "Documents" / "letter.txt", "mine")
    damage(home)
    before = snapshot(home)
    code, output = command("--apply", answer="remove")
    assert code == 1 and QUESTION not in output, output
    assert snapshot(home) == before


def test_ac4_files_of_another_user_are_not_touched(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = os.geteuid() + 1
    monkeypatch.setattr(legacy.os, "geteuid", lambda: other)
    found = look()
    assert found.residues == ()
    assert {problem.why for problem in found.problems} == {legacy.NOT_OURS}


# The cookie file in its two places, with every folder of the profile on the way to it.
ON_THE_WAY = [
    (name, folder)
    for name, folders in (
        ("Default/Cookies", ("", "Default")),
        ("Default/Network/Cookies", ("", "Default", "Default/Network")),
    )
    for folder in folders
]


@pytest.mark.parametrize("mode", [0o770, 0o702], ids=["group", "others"])
@pytest.mark.parametrize("name,folder", ON_THE_WAY)
def test_ac4_a_profile_folder_that_others_can_write_to_is_not_touched(
    home: Path, command: Callable[..., Any], name: str, folder: str, mode: int
) -> None:
    chrome = _profile(home).parent
    make(chrome / name, SECRET)
    (chrome / folder).chmod(mode)
    before = snapshot(home)
    assert [item.blocked for item in look().residues] == [legacy.OPEN_TO_OTHERS]
    code, output = command("--apply", answer="remove")
    assert code == 1 and QUESTION not in output, output
    assert snapshot(home) == before


@pytest.mark.parametrize("mode", [0o770, 0o702], ids=["group", "others"])
@pytest.mark.parametrize("name,folder", ON_THE_WAY)
def test_ac4_a_profile_folder_that_opens_after_the_answer_stops_the_removal(
    home: Path, name: str, folder: str, mode: int
) -> None:
    """The last look is after the last question to the keychain, right before the change."""
    chrome, checks = _profile(home).parent, []
    cookies = make(chrome / name, SECRET)

    def check() -> None:
        checks.append(1)
        if len(checks) == 2:
            (chrome / folder).chmod(mode)

    with pytest.raises(legacy.Refused, match=legacy.OPEN_TO_OTHERS):
        legacy.remove([_residue("Cookies")], check)
    assert len(checks) == 2 and cookies.read_text() == SECRET


class _OtherOwner:
    """``os``, except that one folder belongs to somebody else. Only root can do it for real."""

    def __init__(self, folder: Path) -> None:
        self._inode = folder.stat().st_ino

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def _told(self, info: os.stat_result) -> Any:
        fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        if info.st_ino == self._inode:
            fields["st_uid"] += 1
        return SimpleNamespace(**fields)

    def stat(self, *args: Any, **kwargs: Any) -> Any:
        return self._told(os.stat(*args, **kwargs))

    def fstat(self, fd: int) -> Any:
        return self._told(os.fstat(fd))


@pytest.mark.parametrize("name,folder", ON_THE_WAY)
def test_ac4_a_profile_folder_of_another_user_is_not_touched(
    home: Path, monkeypatch: pytest.MonkeyPatch, name: str, folder: str
) -> None:
    chrome = _profile(home).parent
    make(chrome / name, SECRET)
    item, before = _residue("Cookies"), snapshot(home)
    monkeypatch.setattr(legacy, "os", _OtherOwner(chrome / folder))
    found = look()
    assert found.residues == ()
    assert [problem.why for problem in found.problems] == [legacy.NOT_OURS]
    with pytest.raises(legacy.Refused, match=legacy.NOT_OURS):
        legacy.remove([item], ready)
    assert snapshot(home) == before


# What is removed, with every folder on the way to it and itself, seen from the home folder.
WITH_A_LIST = [
    (name, "/".join(name.split("/")[:end]))
    for name in (
        ".config/applemusic-mcp/developer_token.json",
        ".config/applemusic-mcp/config.json",
        ".applemusic-mcp/chrome/Default/Cookies",
        ".applemusic-mcp/chrome/Default/Network/Cookies",
    )
    for end in range(name.count("/") + 2)
]


def _give(home: Path, name: str) -> Path:
    content = {"music_user_token": SECRET} if name.endswith("config.json") else SECRET
    if name.endswith("developer_token.json"):
        content = RECORDS["developer_token"]
    return make(home / name, content)


def _claim_a_list(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Say that one file or folder has an access list that allows changes."""
    from applemusic_mcp import access_list

    inode = path.stat().st_ino
    monkeypatch.setattr(access_list, "allows_change", lambda fd: bool(os.fstat(fd).st_ino == inode))


@pytest.mark.parametrize("name,place", WITH_A_LIST)
def test_ac4_an_access_list_that_allows_changes_stops_the_removal(
    home: Path,
    command: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    place: str,
) -> None:
    _give(home, name)
    before = snapshot(home)
    _claim_a_list(monkeypatch, home / place)
    assert [item.blocked for item in look().residues] == [legacy.ACCESS_LIST]
    code, output = command("--apply", answer="remove")
    assert code == 1 and QUESTION not in output, output
    assert snapshot(home) == before


@pytest.mark.parametrize("name,place", WITH_A_LIST)
def test_ac4_an_access_list_added_after_the_answer_stops_the_removal(
    home: Path, monkeypatch: pytest.MonkeyPatch, name: str, place: str
) -> None:
    path, checks = _give(home, name), []
    before = path.read_bytes()

    def check() -> None:
        checks.append(1)
        if len(checks) == 2:
            _claim_a_list(monkeypatch, home / place)

    with pytest.raises(legacy.Refused, match=legacy.ACCESS_LIST):
        legacy.remove([_residue(path.name)], check)
    assert len(checks) == 2 and path.read_bytes() == before
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


on_macos = pytest.mark.skipif(sys.platform != "darwin", reason="these lists are only on macOS")


@pytest.fixture
def real_list(home: Path) -> Iterator[Callable[[Path, str], None]]:
    """Put a real list on something below the home folder of the test, and take it away."""
    changed: list[Path] = []

    def give(path: Path, entry: str) -> None:
        assert path == home or home in path.parents
        subprocess.run(["/bin/chmod", "+a", entry, str(path)], check=True, timeout=10)
        changed.append(path)

    yield give
    for path in changed:  # with "deny delete" the folder of the test would stay forever
        if path.exists():
            subprocess.run(["/bin/chmod", "-N", str(path)], check=True, timeout=10)


def _real_lists(home: Path) -> str:
    command = ["/bin/ls", "-leaR", str(home)]
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=10).stdout


@on_macos
@pytest.mark.parametrize("name,place", WITH_A_LIST)
def test_ac4_a_real_access_list_that_allows_changes_stops_the_removal(
    home: Path,
    command: Callable[..., Any],
    real_list: Callable[[Path, str], None],
    name: str,
    place: str,
) -> None:
    _give(home, name)
    target = home / place
    real_list(target, f"everyone allow {'add_file,delete_child' if target.is_dir() else 'write'}")
    before, lists = snapshot(home), _real_lists(home)
    assert "everyone allow" in lists or target == home
    code, output = command("--apply", answer="remove")
    assert code == 1 and QUESTION not in output and "access list" in output, output
    assert (snapshot(home), _real_lists(home)) == (before, lists)


@on_macos
@pytest.mark.parametrize("name,place", WITH_A_LIST)
def test_ac4_a_real_access_list_added_after_the_answer_stops_the_removal(
    home: Path, real_list: Callable[[Path, str], None], name: str, place: str
) -> None:
    path, target, checks = _give(home, name), home / place, []
    before = path.read_bytes()

    def check() -> None:
        checks.append(1)
        if len(checks) == 2:
            real_list(target, f"everyone allow {'delete_child' if target.is_dir() else 'delete'}")

    with pytest.raises(legacy.Refused, match=legacy.ACCESS_LIST):
        legacy.remove([_residue(path.name)], check)
    assert len(checks) == 2 and path.read_bytes() == before


@on_macos
@pytest.mark.parametrize("name", sorted({name for name, _ in WITH_A_LIST}))
def test_ac4_a_real_access_list_that_only_denies_or_lets_read_is_no_reason(
    home: Path, command: Callable[..., Any], real_list: Callable[[Path, str], None], name: str
) -> None:
    """macOS itself puts "everyone deny delete" on a home folder."""
    path = _give(home, name)
    real_list(home, "everyone deny delete")
    real_list(path.parent, "everyone allow list,search,readattr,readextattr,readsecurity")
    real_list(path, "everyone allow read,readattr")
    code, output = command("--apply", answer="remove")
    assert code == 0 and QUESTION in output, output
    assert SECRET not in path.read_text() if path.name == "config.json" else not path.exists()


@pytest.mark.parametrize("mode", [0o700, 0o755])
@pytest.mark.parametrize("name", ["Default/Cookies", "Default/Network/Cookies"])
def test_ac4_a_private_profile_is_cleaned(
    home: Path, command: Callable[..., Any], name: str, mode: int
) -> None:
    cookies = make(_profile(home).parent / name, SECRET)
    for folder in cookies.parents:
        if folder == home:
            break
        folder.chmod(mode)
    code, output = command("--apply", answer="remove")
    assert code == 0 and QUESTION in output and not cookies.exists(), output


@pytest.mark.parametrize(
    "variables",
    [
        {"CONFIG_DIR": "relative"},
        {"CONFIG_DIR": "~/.config"},
        {"CONFIG_DIR": "~"},
        {"CONFIG_DIR": "~/a/../b"},
        {"CONFIG_DIR": "~nobody-7f3a/x"},
        {"CONFIG_DIR": "~/.config/applemusic-mcp/inside"},
        {"CONFIG_DIR": "~/.config/APPLEMUSIC-MCP"},
        {"CONFIG_DIR": "~/one", "DATA_DIR": "~/one/two"},
        {"CONFIG_DIR": "~/one", "CACHE_DIR": "~/one"},
    ],
)
def test_ac4_an_unusable_setting_is_refused(
    old: Path, monkeypatch: pytest.MonkeyPatch, variables: dict[str, str]
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(f"APPLEMUSIC_{name}", value)
    before = snapshot(old)
    found = look()
    assert not [item for item in found.residues if item.kind != "browser session"]
    assert legacy.BAD_PLACE in [problem.why for problem in found.problems]
    assert snapshot(old) == before


def test_ac4_a_moved_folder_replaces_the_one_at_home(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(old / "moved" / "music_user_token.json", RECORDS["music_user_token"])
    monkeypatch.setenv("APPLEMUSIC_CONFIG_DIR", str(old / "moved"))
    found = look()
    assert [item.place for item in found.residues] == [
        "$APPLEMUSIC_CONFIG_DIR/music_user_token.json",
        "~/.applemusic-mcp/chrome/Default/Cookies",  # nothing moved this one
    ]
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(old / "nothing"))
    assert len(look().residues) == 1


@pytest.mark.parametrize(
    "marker",
    [None, "earlier", "this version", "both", "other role", "copied", "other name", "open", "link"],
)
def test_ac4_a_moved_folder_needs_proof(
    home: Path, monkeypatch: pytest.MonkeyPatch, command: Callable[..., Any], marker: Optional[str]
) -> None:
    root = home / "moved"
    if marker in ("this version", "both"):
        paths.ensure_root(root, "config")
    path = make(root / "developer_token.json", RECORDS["developer_token"])
    if marker in ("earlier", "both"):
        earlier_marker(root, "config")
    elif marker == "other role":
        earlier_marker(root, "cache")
    elif marker == "copied":
        earlier_marker(root, "config", inode=root.stat().st_ino + 1)
    elif marker == "other name":
        earlier_marker(root, "config", application="applemusic-mcp-secure")
    elif marker == "open":
        earlier_marker(root, "config").chmod(0o644)
    elif marker == "link":
        real = earlier_marker(root, "config")
        real.rename(home / "real")
        real.symlink_to(home / "real")
    monkeypatch.setenv("APPLEMUSIC_CONFIG_DIR", str(root))
    code, output = command("--apply", answer="remove")
    proved = marker == "earlier"
    assert path.exists() is not proved
    assert code == (0 if proved else 1)
    assert (legacy.NO_MARKER in output) is not proved


def test_ac4_a_setting_that_spells_out_the_default_is_the_default(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = [(item.place, item.blocked) for item in look().residues]
    monkeypatch.setenv("APPLEMUSIC_MCP_HOME", str(old))
    assert [(item.place, item.blocked) for item in look().residues] == expected


SENTINELS = [
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "DevToolsActivePort",
    "lockfile",
    "Default/lock",
    "Default/Cookies-journal",
    "Default/Cookies-wal",
    "Default/Cookies-shm",
    "Default/Network/Cookies-journal",
]


@pytest.mark.parametrize("name", SENTINELS)
def test_ac4_a_profile_in_use_is_not_touched(home: Path, name: str) -> None:
    make(_profile(home) / "Cookies", "x")
    path = _profile(home).parent / name
    path.parent.mkdir(exist_ok=True)
    path.symlink_to("nowhere")  # as Chrome does: it leads to no file
    before = snapshot(home)
    found = look()
    assert found.residues == ()
    assert [problem.why for problem in found.problems] == [legacy.IN_USE]
    assert snapshot(home) == before


@pytest.mark.parametrize(
    "files,why",
    [
        (["Default/Cookies", "Default/Network/Cookies"], legacy.SEVERAL),
        (["Default/Cookies", "Profile 1/Preferences"], legacy.LAYOUT),
        (["Default/Cookies", "Guest Profile/Preferences"], legacy.LAYOUT),
        (["Cookies"], legacy.LAYOUT),
        (["Default/Preferences"], None),
        (["Local State"], None),
    ],
)
def test_ac4_the_layout_of_the_profile(home: Path, files: list[str], why: Optional[str]) -> None:
    for name in files:
        make(_profile(home).parent / name, "x")
    found = look()
    assert found.residues == ()
    assert [problem.why for problem in found.problems] == ([why] if why else [])


def test_ac4_the_newer_place_of_the_cookies(home: Path, command: Callable[..., Any]) -> None:
    path = make(_profile(home) / "Network" / "Cookies", "x")
    make(path.with_name("Trust Tokens"), "x")
    code, output = command("--apply", answer="remove")
    assert code == 0 and not path.exists() and path.with_name("Trust Tokens").exists()
    assert "for\n  all sites" in output and "turn the network off" in output


def _rewritten(path: Path) -> None:
    path.write_text(path.read_text() + " ")


def _same_text_other_file(path: Path) -> None:
    text = path.read_text()
    path.rename(path.with_name("old"))
    path.write_text(text)


def _same_folder_other_place(path: Path) -> None:
    folder = path.parent
    folder.rename(folder.with_name("old"))
    folder.mkdir()
    make(folder / path.name, (folder.with_name("old") / path.name).read_text())


def _became_a_link(path: Path) -> None:
    path.rename(path.with_name("old"))
    path.symlink_to(path.with_name("old"))


def _gone(path: Path) -> None:
    path.unlink()


@pytest.mark.parametrize(
    "change", [_rewritten, _same_text_other_file, _same_folder_other_place, _became_a_link, _gone]
)
@pytest.mark.parametrize("name", ["developer_token.json", "config.json", "Cookies"])
def test_ac4_a_change_after_it_was_shown_stops_the_removal(
    old: Path, name: str, change: Callable[[Path], None]
) -> None:
    item = _residue(name)
    change((_profile(old) if name == "Cookies" else _config(old)) / name)
    before = snapshot(old)
    with pytest.raises(legacy.Refused):
        legacy.remove([item], ready)
    assert snapshot(old) == before


@pytest.mark.parametrize("name", ["developer_token.json", "config.json", "Cookies"])
def test_ac4_a_change_during_the_last_check_stops_the_removal(old: Path, name: str) -> None:
    """The folders are walked again from the top, so moving one away is seen."""
    item, checks = _residue(name), []
    folder = _profile(old) if name == "Cookies" else _config(old)

    def check() -> None:
        checks.append(1)
        if len(checks) == 2:
            _same_folder_other_place(folder / name)

    with pytest.raises(legacy.Refused):
        legacy.remove([item], check)
    assert (folder / name).exists() and (folder.with_name("old") / name).exists()


def test_ac4_a_browser_that_opens_meanwhile_stops_the_removal(old: Path) -> None:
    item, checks = _residue("Cookies"), []

    def check() -> None:
        checks.append(1)
        if len(checks) == 2:
            (_profile(old).parent / "SingletonLock").symlink_to("nowhere")

    with pytest.raises(legacy.Refused, match="browser profile is open"):
        legacy.remove([item], check)
    assert (_profile(old) / "Cookies").exists()


def test_ac4_a_file_that_a_program_holds_is_not_touched(old: Path) -> None:
    import fcntl

    item = _residue("developer_token.json")
    with (_config(old) / "developer_token.json").open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(legacy.Refused, match="another program"):
            legacy.remove([item], ready)
    legacy.remove([item], ready)
    assert not (_config(old) / "developer_token.json").exists()


def test_ac4_no_descriptor_stays_open(old: Path) -> None:
    def opened() -> int:
        return len(os.listdir("/dev/fd"))

    before = opened()
    for item in look().residues:
        legacy.remove([item], ready)
    look()
    assert opened() == before


def test_ac4_a_system_without_the_calls_is_refused(
    old: Path, command: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(legacy, "fcntl", None)
    before = snapshot(old)
    code, output = command("--apply", answer="remove")
    assert code == 1 and "not available on this system" in output
    assert not legacy.may_have_residues()
    assert snapshot(old) == before


# -- AC5: nothing of a credential is shown --------------------------------------


@pytest.mark.parametrize("arguments", [(), ("--apply",)])
def test_ac5_a_credential_is_in_no_output(
    home: Path,
    command: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    arguments: tuple[str, ...],
) -> None:
    """In the content, in the name of a folder and in the name of a field."""
    caplog.set_level(logging.DEBUG)
    root = home / SECRET
    make(root / "config.json", {"developer_token": SECRET, f"token{SECRET}": SECRET})
    make(root / "music_user_token.json", SECRET)
    make(root / "harvested_token.json", RECORDS["harvested_token"])
    monkeypatch.setenv("APPLEMUSIC_CONFIG_DIR", str(root))
    code, output = command(*arguments, answer="remove")  # it checks the output too
    assert code == 1 and "$APPLEMUSIC_CONFIG_DIR/config.json" in output
    assert_no_secret(caplog.text)


def test_ac5_an_unexpected_error_is_not_quoted(
    old: Path, command: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(legacy, "remove", broken)
    code, output = command("--apply", answer="remove")
    assert code == 1 and "unexpected error" in output and "RuntimeError" not in output
    monkeypatch.setattr(legacy, "inspect", broken)
    assert command()[0] == 1


@pytest.mark.parametrize(
    "arguments", [(SECRET,), (f"--{SECRET}",), (f"--apply={SECRET}",), ("--app",), ("--force",)]
)
def test_ac5_a_wrong_argument_is_not_quoted(
    old: Path, command: Callable[..., Any], arguments: tuple[str, ...]
) -> None:
    before = snapshot(old)
    code, output = command(*arguments)
    assert code == 2 and output == "usage: applemusic-mcp-secure migrate-legacy [--apply]\n"
    assert snapshot(old) == before


def test_ac5_a_reason_holds_no_cause(home: Path) -> None:
    make(_config(home) / "config.json", SECRET)
    with pytest.raises(legacy.Refused) as refusal:
        legacy._without(SECRET.encode(), {"developer_token"})
    assert refusal.value.__cause__ is None and refusal.value.__context__ is None


def test_ac5_a_busy_installation_stops_it_before_anything_is_read(
    old: Path, monkeypatch: pytest.MonkeyPatch, command: Callable[..., Any]
) -> None:
    def busy() -> None:
        raise provenance.InstallationError("The installation is being changed.")

    def refuse(*args: object) -> None:
        raise AssertionError("it looked at the old files")

    monkeypatch.setattr(provenance, "hold", busy)
    monkeypatch.setattr(legacy, "roots", refuse)
    before = snapshot(old)
    code, output = command("--apply", answer="remove")
    assert (code, output) == (2, "applemusic-mcp-secure: The installation is being changed.\n")
    assert snapshot(old) == before


# -- AC6: the hint of the server ------------------------------------------------


@pytest.fixture
def start(
    production_level: Callable[..., object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Callable[[], tuple[str, str]]]:
    """Start the server up to the point where it would answer a client."""
    monkeypatch.setattr(server.mcp, "run", lambda: None)
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr("signal.signal", lambda *a: None)
    monkeypatch.setattr("atexit.register", lambda *a, **k: None)
    monkeypatch.setattr(server.capabilities, "install_network_guard", lambda: None)
    for name in ("apply_level", "describe_tools"):
        monkeypatch.setattr(server, name, lambda mcp: None)

    def run() -> tuple[str, str]:
        monkeypatch.setattr(paths, "_pinned", None)
        server.main()
        shown = capsys.readouterr()
        return shown.out, shown.err

    yield run


def test_ac6_the_hint_is_the_command_and_nothing_else(
    old: Path, start: Callable[[], tuple[str, str]], command: Callable[..., Any]
) -> None:
    before = snapshot(_config(old)), snapshot(old / ".applemusic-mcp")
    assert start() == ("", "applemusic-mcp-secure migrate-legacy\n")
    assert (snapshot(_config(old)), snapshot(old / ".applemusic-mcp")) == before


@pytest.mark.parametrize(
    "name",
    [
        ".config/applemusic-mcp/config.json",
        ".config/applemusic-mcp/developer_token.json",
        ".config/applemusic-mcp/music_user_token.json",
        ".config/applemusic-mcp/harvested_token.json",
        ".config/applemusic-mcp/auth.html",
        ".applemusic-mcp/chrome/Local State",
    ],
)
def test_ac6_one_name_is_enough_and_no_file_is_opened(
    home: Path, monkeypatch: pytest.MonkeyPatch, keychain: FakeKeychain, name: str
) -> None:
    assert not legacy.may_have_residues()
    make(home / name, SECRET, mode=0o000)
    opened: list[object] = []
    real = os.open

    def record(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened.append(path)
        assert flags & os.O_DIRECTORY
        return real(path, flags, *args, **kwargs)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the hint lists or reads something")

    assert legacy.is_supported()
    with monkeypatch.context() as watched:
        # It looks for ``os.open`` itself among the calls that take a folder.
        watched.setattr(legacy, "is_supported", lambda: True)
        watched.setattr(legacy.os, "open", record)
        for call in ("listdir", "scandir", "read", "chmod", "fchmod", "mkdir"):
            watched.setattr(legacy.os, call, refuse)
        assert legacy.may_have_residues()
    assert "chrome" not in opened
    assert keychain.calls == []


@pytest.mark.parametrize("left", ["config.json", "chrome/Local State", None])
def test_ac6_the_hint_only_looks_at_names_in_a_real_process(
    home: Path, left: Optional[str]
) -> None:
    """Nothing is replaced here: Python itself reports what is opened or listed."""
    if left:
        folder = home / ".applemusic-mcp" if "/" in left else _config(home)
        make(folder / left, SECRET)
    before = snapshot(home)
    look_for = "from applemusic_mcp import legacy\n"
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            GUARDS + look_for + OPENED + "print(legacy.may_have_residues())",
        ],
        env=_environment(home),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == str(left is not None)
    seen = [line[1:].split(" ", 1) for line in done.stderr.splitlines() if line.startswith("@")]
    # Folders on the way, one name at a time. No file, no profile and no listing.
    assert {event for event, _ in seen} == {"open"}
    allowed = {*home.parts, ".config", "applemusic-mcp", ".applemusic-mcp"}
    assert {name for _, name in seen} <= allowed
    assert_no_secret(done.stdout, done.stderr)
    assert snapshot(home) == before


def test_ac6_after_a_removal_there_is_no_hint(
    home: Path, start: Callable[[], tuple[str, str]], command: Callable[..., Any]
) -> None:
    make(_config(home) / "developer_token.json", RECORDS["developer_token"])
    assert "migrate-legacy" in start()[1]
    assert command("--apply", answer="remove")[0] == 0
    assert start() == ("", "")


@pytest.mark.parametrize("damage", [_linked_root, _linked_parent, _open_parent])
def test_ac6_an_unsafe_place_gives_no_hint_and_no_error(
    home: Path, damage: Callable[[Path], None]
) -> None:
    make(_config(home) / "developer_token.json", RECORDS["developer_token"])
    make(home / "Documents" / "letter.txt", "mine")
    assert legacy.may_have_residues()
    damage(home)
    assert not legacy.may_have_residues()


def test_ac6_an_error_never_stops_the_start(
    home: Path, monkeypatch: pytest.MonkeyPatch, start: Callable[[], tuple[str, str]]
) -> None:
    def broken() -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(legacy, "roots", broken)
    assert start() == ("", "")


# -- AC7: what people are told --------------------------------------------------


def test_ac7_the_help_explains_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for arguments in (["--help"], ["migrate-legacy", "--help"]):
        monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", *arguments])
        with pytest.raises(SystemExit) as stop:
            cli.main()
        assert stop.value.code == 0
        text = " ".join(capsys.readouterr().out.split())
        assert "migrate-legacy" in text
    assert "--apply" in text and "The default is to leave it" in text and "Exit code" in text


@pytest.mark.parametrize(
    "words",
    [
        "applemusic-mcp-secure migrate-legacy --apply",
        "~/.config/applemusic-mcp-secure",
        "~/.applemusic-mcp-secure",
        "~/.cache/applemusic-mcp-secure",
        "Time Machine",
        "https://developer.apple.com/help/account/keys/revoke-edit-and-download-keys/",
        "https://support.apple.com/guide/music/mus03fb2d36/mac",
    ],
)
def test_ac7_the_documentation_covers_it(words: str) -> None:
    assert words in (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")


def test_ac7_no_guide_tells_to_copy_the_old_settings() -> None:
    """They may hold a credential, which a copy would carry into the new folder."""
    text = (ROOT / "docs" / "local-install.md").read_text(encoding="utf-8")
    assert "Don't copy the old `config.json`" in text
    assert "copy `config.json` by hand" not in text


def test_ac7_every_kind_says_how_to_revoke_it(old: Path) -> None:
    kinds = {item.kind for item in look().residues} - {legacy.PAGE}
    assert kinds == set(cli._LEGACY_REVOKE)


# -- what goes wrong between two steps ------------------------------------------


@pytest.fixture
def folder(tmp_path: Path) -> Iterator[tuple[Path, int]]:
    """A folder with two files, and its descriptor."""
    place = tmp_path / "folder"
    make(place / "one", "1")
    make(place / "two", "2")
    fd = os.open(place, os.O_RDONLY)
    yield place, fd
    os.close(fd)


@pytest.mark.parametrize(
    ("meanwhile", "why"),
    [
        (lambda place: (place / "one").unlink(), legacy.CHANGED),
        (lambda place: (place / "two").replace(place / "one"), legacy.CHANGED),
        (
            lambda place: ((place / "one").unlink(), (place / "one").symlink_to("two")),
            legacy.UNREADABLE,
        ),
    ],
    ids=["gone", "another file", "a link"],
)
def test_a_file_that_changes_before_it_is_opened_is_refused(
    folder: tuple[Path, int], meanwhile: Callable[[Path], object], why: str
) -> None:
    place, fd = folder

    def looked_at(mode: int) -> bool:  # called after the look and before the opening
        meanwhile(place)
        return True

    with pytest.raises(legacy.Refused) as refusal:
        legacy._open("one", legacy._FILE, fd, looked_at)
    assert str(refusal.value) == why


def test_a_name_that_cannot_be_looked_up_is_refused(folder: tuple[Path, int]) -> None:
    with pytest.raises(legacy.Refused, match=legacy.UNREADABLE):
        legacy._open("one\0", legacy._FILE, folder[1], lambda mode: True)
    with pytest.raises(legacy.Refused, match=legacy.UNREADABLE):
        legacy._exists("x" * 300, folder[1])  # too long for any disk: not "it is free"


def test_only_a_whole_file_of_a_known_size_is_read(
    folder: tuple[Path, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    place, fd = folder
    with pytest.raises(legacy.Refused, match=legacy.UNREADABLE):
        legacy._content(fd)  # a folder has no content to read
    (place / "one").write_bytes(b"x" * (legacy._MAX_BYTES + 1))
    with (place / "one").open("rb") as large, pytest.raises(legacy.Refused, match=legacy.UNKNOWN):
        legacy._content(large.fileno())

    real = os.read

    def read(source: int, size: int) -> bytes:
        found = real(source, size)
        with (place / "two").open("a") as file:
            file.write("more")
        return found if len(found) < 2 else b""

    with (place / "two").open("rb") as growing, monkeypatch.context() as patched:
        patched.setattr(legacy.os, "read", read)
        with pytest.raises(legacy.Refused, match=legacy.CHANGED):
            legacy._content(growing.fileno())


def test_a_folder_that_cannot_be_read_is_reported(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object) -> None:
        raise PermissionError(errno.EACCES, SECRET)

    monkeypatch.setattr(legacy, "_walk", fail)
    found = look()
    assert found.residues == ()
    assert [(p.kind, p.why) for p in found.problems] == [("folder", legacy.UNREADABLE)] * 2


def test_a_profile_that_goes_away_meanwhile_is_reported(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(legacy, "_cookie_store", lambda data: ("chrome", "Gone"))
    found = look()
    assert not [item for item in found.residues if item.is_session]
    assert [(p.kind, p.why) for p in found.problems] == [(legacy.SESSION, legacy.CHANGED)]


def test_a_cache_folder_without_a_home_stops_nothing(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> Path:
        raise RuntimeError("no home")

    before = legacy.roots()
    monkeypatch.setattr(paths, "cache_dir", fail)
    assert legacy.roots() == before


def test_a_disk_that_does_not_confirm_keeps_the_removal(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def fail(fd: int) -> None:
        calls.append(fd)
        raise OSError(errno.EIO, SECRET)

    item = _residue("developer_token.json")
    monkeypatch.setattr(legacy.os, "fsync", fail)
    legacy.remove([item], ready)
    assert calls and not (_config(old) / "developer_token.json").exists()


def test_other_content_than_the_shown_one_stops_the_removal(old: Path) -> None:
    """Even when the size and the dates are the same."""
    item = dataclasses.replace(_residue("developer_token.json"), _content=b"other")
    with pytest.raises(legacy.Refused, match=legacy.CHANGED):
        legacy.remove([item], ready)
    assert (_config(old) / "developer_token.json").exists()


def test_settings_are_written_back_exactly_or_not_at_all() -> None:
    kept = legacy._without(b'{"half": "\\ud800", "token": "x"}', {"token"})
    assert json.loads(kept) == {"half": "\ud800"}
    for content in (b'{"number": 1.0e1, "token": "x"}', b"[]"):
        with pytest.raises(legacy.Refused, match=legacy.INEXACT):
            legacy._without(content, {"token"})


@pytest.mark.parametrize(
    ("meanwhile", "nothing_left"),
    [
        (lambda place: (place / "one").unlink(), True),
        (lambda place: (place / "one").rename(place / "config.json"), True),
        (lambda place: (place / "one").rename(place / "elsewhere"), False),
        (lambda place: (place / "two").replace(place / "one"), False),
    ],
    ids=["gone", "in place", "moved away", "replaced"],
)
def test_a_temporary_file_is_only_forgotten_when_nothing_is_left(
    folder: tuple[Path, int], meanwhile: Callable[[Path], object], nothing_left: bool
) -> None:
    place, fd = folder
    with (place / "one").open("rb") as ours:
        meanwhile(place)
        assert legacy._discard("one", ours.fileno(), fd) is nothing_left
