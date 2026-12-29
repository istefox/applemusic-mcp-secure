"""``reset --all``: it deletes only directories it can prove are its own.

The command runs in its own process on a real pseudo-terminal, because a patched
``input`` would not show that a terminal is needed. Every directory is a fixture
below ``tmp_path``, and so are HOME and the documents that must survive.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from applemusic_mcp import (
    audit_log,
    auth,
    browser,
    cli,
    destructive,
    full_reset,
    paths,
    server,
    track_cache,
)
from applemusic_mcp.credential_store import KINDS

# The autouse fixture in conftest replaces it; this is the one users run.
_real_audit_log_path = audit_log.get_audit_log_path

PHRASE = "delete all applemusic-mcp-secure data"
PROMPT = "to go on: "
REFUSED = "Nothing was deleted"
EXPORT = "export_20260101_101010_1a2b3c4d.csv"
# Without a controlling terminal, Ctrl+C is only a character and interrupts nothing.
TAKE_TERMINAL = "import fcntl, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0)"
RUN = "from applemusic_mcp import cli; import sys; sys.argv = ['x', 'reset', *A]; cli.main()"
# The fixtures of conftest do not reach another process. This goes first in every one: a
# store that holds nothing, and an exit with a code of its own if the real one is built.
REAL_KEYCHAIN = 97
NO_KEYCHAIN = f"""
import os
from applemusic_mcp import credential_store as cs
cs.MacSecurity = cs._macos_backend = lambda *a, **k: os._exit({REAL_KEYCHAIN})
class Empty:
    def delete(self, kind):
        return False
cs._store = Empty()
"""


def _digest(root: Path) -> dict[str, str]:
    """Return what every entry below ``root`` is, by content and not by date."""
    found = {}
    for path in sorted(root.rglob("*")):
        name = str(path.relative_to(root))
        if path.is_symlink():
            found[name] = f"link {os.readlink(path)}"
        elif path.is_file():
            found[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            found[name] = "directory" if path.is_dir() else "special"
    return found


class Sandbox:
    """A home directory with documents, and the state directories to delete."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.documents = self.home / "Documents"
        self.documents.mkdir(parents=True)
        (self.documents / "thesis.txt").write_text("keep")
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "PYTHONPATH": str(Path(cli.__file__).parents[1]),
            "PYTHONUTF8": "1",
            "TERM": "dumb",
        }
        base = self.home
        self.config = base / ".config" / "applemusic-mcp-secure"
        self.data = base / ".applemusic-mcp-secure"
        self.cache = base / ".cache" / "applemusic-mcp-secure"

    @property
    def roots(self) -> tuple[Path, Path, Path]:
        return self.config, self.data, self.cache

    def fill(self) -> "Sandbox":
        """Create the three directories as the application does, with one of everything."""
        for role, root in zip(paths.ROLES, self.roots):
            paths.ensure_root(root, role)
        for name in ("config.json", "music_user_token.json", "AuthKey_TEST.p8"):
            (self.config / name).write_text("{}")
        profile = self.data / "chrome" / "Default"
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("x")
        # Chrome leaves links in its profile. This one leads out of it.
        (self.data / "chrome" / "SingletonLock").symlink_to(self.documents)
        for name in ("track_cache.json", "audit_log.jsonl", "songs_20260101_101010.csv"):
            (self.cache / name).write_text("x")
        (self.cache / "snapshots").mkdir()
        (self.cache / "snapshots" / "diff-20260101-101010.json").write_text("{}")
        (self.cache / "exports").mkdir()
        for name in (EXPORT, "export_20260101_101010_0a1b2c3d.json"):
            (self.cache / "exports" / name).write_text("x")
        return self

    def run(
        self,
        answer: str | None = PHRASE + "\n",
        while_asking: Callable[[], None] = lambda: None,
        code: str = "",
        arguments: tuple[str, ...] = ("--all", "--force"),
    ) -> tuple[int, str]:
        """Run the command on a terminal.

        Args:
            answer: What is typed at the question. None closes the input.
            while_asking: Called while the command waits for the answer.
            code: Python to run first in the same process.
            arguments: Arguments of ``reset``.

        Returns:
            The exit code and everything it printed.
        """
        ours, theirs = pty.openpty()
        script = f"{TAKE_TERMINAL}\n{NO_KEYCHAIN}\nA = {list(arguments)!r}\n{code}\n{RUN}"
        process = subprocess.Popen(
            [sys.executable, "-c", script],
            env=self.env,
            cwd=self.home,
            stdin=theirs,
            stdout=theirs,
            stderr=theirs,
            start_new_session=True,
        )
        os.close(theirs)
        output, answered, deadline = b"", False, time.monotonic() + 60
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
                if not answered and output.endswith(PROMPT.encode()):
                    answered = True
                    while_asking()
                    os.write(ours, b"\x04" if answer is None else answer.encode())
            return process.wait(timeout=10), output.decode()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(ours)


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def _assert_refused(result: tuple[int, str], reason: str) -> None:
    code, output = result
    assert code == 1, output
    assert REFUSED in output and reason in output, output
    assert output.count("Excluded operation denied") == 1, output
    assert "Traceback" not in output


# -- what it deletes ----------------------------------------------------------


def test_reset_deletes_its_directories_and_nothing_else(sandbox: Sandbox) -> None:
    documents = _digest(sandbox.documents)
    sandbox.fill()
    code, output = sandbox.run()
    assert code == 0, output
    assert not any(root.exists() for root in sandbox.roots)
    assert _digest(sandbox.documents) == documents
    assert (sandbox.home / ".config").is_dir() and (sandbox.home / ".cache").is_dir()
    for root in sandbox.roots:  # it said what it was about to delete
        assert str(root) in output.split(PROMPT)[0]
    assert ".p8" in output.split(PROMPT)[0]
    assert "Excluded operation denied" not in output


def test_reset_deletes_what_the_exporter_writes(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exporter makes the directory and names the files, so a new name fails here."""
    documents = _digest(sandbox.documents)
    monkeypatch.setenv("APPLEMUSIC_CACHE_DIR", str(sandbox.cache))
    rows = [{"id": "1", "name": "Made-up song", "artist": "Nobody", "album": "Nothing"}]
    names = {server._write_export(rows, kind) for kind in ("csv", "json")}
    assert {path.name for path in (sandbox.cache / "exports").iterdir()} == names
    assert {name.rpartition(".")[2] for name in names} == {"csv", "json"}
    code, output = sandbox.run()
    assert code == 0, output
    assert not sandbox.cache.exists()
    assert _digest(sandbox.documents) == documents


def test_reset_with_the_base_moved(sandbox: Sandbox) -> None:
    base = sandbox.home / "elsewhere"
    sandbox.env["APPLEMUSIC_MCP_HOME"] = str(base)
    sandbox.config = base / ".config" / "applemusic-mcp-secure"
    sandbox.data = base / ".applemusic-mcp-secure"
    sandbox.cache = base / ".cache" / "applemusic-mcp-secure"
    sandbox.fill()
    code, output = sandbox.run()
    assert code == 0, output
    assert not any(root.exists() for root in sandbox.roots) and base.is_dir()


def test_reset_with_each_directory_moved(sandbox: Sandbox) -> None:
    sandbox.config, sandbox.data, sandbox.cache = (sandbox.home / n for n in ("c", "d", "k"))
    for name, root in zip(("CONFIG", "DATA", "CACHE"), sandbox.roots):
        sandbox.env[f"APPLEMUSIC_{name}_DIR"] = str(root)
    sandbox.fill()
    code, output = sandbox.run()
    assert code == 0, output
    assert not any(root.exists() for root in sandbox.roots)
    assert sandbox.documents.is_dir()


def test_reset_with_only_one_directory(sandbox: Sandbox) -> None:
    paths.ensure_root(sandbox.cache, "cache")
    code, output = sandbox.run()
    assert code == 0, output
    assert not sandbox.cache.exists()
    assert str(sandbox.config) not in output


def test_reset_can_be_repeated_after_starting_again(sandbox: Sandbox) -> None:
    for _ in range(2):
        code, output = sandbox.fill().run()
        assert code == 0, output
    _assert_refused(sandbox.run(), "none of the directories exists")


def test_the_application_marks_what_it_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each place that creates a directory goes through the marker."""
    roots = {role: tmp_path / "state" / role for role in paths.ROLES}
    for role, root in roots.items():
        monkeypatch.setenv(f"APPLEMUSIC_{role.upper()}_DIR", str(root))
    monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", roots["config"])
    monkeypatch.setattr(browser, "PROFILE_DIR", roots["data"] / "chrome")
    creators: list[tuple[str, Callable[[], object]]] = [
        ("config", auth.get_config_dir),
        ("cache", track_cache.get_cache_dir),
        ("cache", _real_audit_log_path),
        ("cache", server._get_snapshot_dir),
    ]
    for role, create in creators:
        if roots[role].exists():
            shutil.rmtree(roots[role])
        create()
        assert _is_marked(roots[role], role), create


def _is_marked(root: Path, role: str) -> bool:
    fd = os.open(root, paths.OPEN_DIR_FLAGS)
    try:
        return paths.has_valid_marker(fd, role)
    finally:
        os.close(fd)


def test_a_directory_that_was_there_is_never_marked(tmp_path: Path) -> None:
    (tmp_path / "mine").mkdir()
    assert paths.ensure_root(tmp_path / "mine", "cache") == tmp_path / "mine"
    assert list((tmp_path / "mine").iterdir()) == []
    (tmp_path / "file").write_text("x")
    with pytest.raises(FileExistsError):
        paths.ensure_root(tmp_path / "file", "cache")


def test_a_directory_of_the_upstream_project_is_never_proven(sandbox: Sandbox) -> None:
    """A variable can point here at what the original project owns, marker included."""
    upstream = sandbox.home / "moved" / "music"
    paths.ensure_root(upstream, "cache")
    # The marker is right for this role and this very folder, but has the name that the
    # original project gives to its own.
    (upstream / paths.MARKER_NAME).rename(upstream / "applemusic-mcp-owner")
    marker = json.loads((upstream / "applemusic-mcp-owner").read_text())
    marker["application"] = "applemusic-mcp"
    (upstream / "applemusic-mcp-owner").write_text(json.dumps(marker))
    (upstream / "track_cache.json").write_text("x")
    # Its default place is refused by name, before any proof is looked for.
    default = sandbox.home / ".cache" / "applemusic-mcp"
    paths.ensure_root(default, "cache")
    (default / "track_cache.json").write_text("x")
    sandbox.fill()
    sandbox.env["APPLEMUSIC_CACHE_DIR"] = str(upstream)
    before = _digest(sandbox.home)
    _assert_refused(sandbox.run(), NO_PROOF)
    assert _digest(sandbox.home) == before
    sandbox.env["APPLEMUSIC_CACHE_DIR"] = str(default)
    _assert_refused(sandbox.run(), UPSTREAM)
    assert _digest(sandbox.home) == before
    # Without the variable, reset deletes the folders of this project and only those.
    del sandbox.env["APPLEMUSIC_CACHE_DIR"]
    kept = _digest(upstream), _digest(default)
    code, _ = sandbox.run()
    assert code == 0 and not any(root.exists() for root in sandbox.roots)
    assert (_digest(upstream), _digest(default)) == kept


def test_a_marker_that_cannot_be_written_does_not_stop_the_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: object) -> None:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(paths, "_write_marker", full)
    root = paths.ensure_root(tmp_path / "new", "cache")
    assert root.is_dir() and not _is_marked(root, "cache")


def test_the_marker_is_not_shown_as_an_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPLEMUSIC_CACHE_DIR", str(tmp_path / "cache"))
    root = track_cache.get_cache_dir()
    assert (root / paths.MARKER_NAME).is_file()
    assert paths.MARKER_NAME not in server.config(action="list-exports")


# -- what it refuses ----------------------------------------------------------


def _rewrite(root: Path, **changes: object) -> None:
    marker = root / paths.MARKER_NAME
    marker.write_text(json.dumps({**json.loads(marker.read_text()), **changes}))


def _swap_markers(s: Sandbox) -> None:
    one, two = s.config / paths.MARKER_NAME, s.cache / paths.MARKER_NAME
    first, second = one.read_text(), two.read_text()
    one.write_text(second)
    two.write_text(first)


def _copy_of_marked(s: Sandbox) -> None:
    s.cache.rename(s.cache.with_name("original"))
    shutil.copytree(s.cache.with_name("original"), s.cache)


def _marker_link(s: Sandbox) -> None:
    marker = s.cache / paths.MARKER_NAME
    marker.rename(s.home / "marker")
    marker.symlink_to(s.home / "marker")


def _marker_hard_link(s: Sandbox) -> None:
    os.link(s.cache / paths.MARKER_NAME, s.home / "marker")


def _marker_pipe(s: Sandbox) -> None:
    (s.cache / paths.MARKER_NAME).unlink()
    os.mkfifo(s.cache / paths.MARKER_NAME, 0o600)


def _root_link(s: Sandbox) -> None:
    s.cache.rename(s.home / "real-cache")
    s.cache.symlink_to(s.home / "real-cache")


def _parent_link(s: Sandbox) -> None:
    s.cache.parent.rename(s.home / "real-parent")
    s.cache.parent.symlink_to(s.home / "real-parent")


def _export_as(make: Callable[[Path, Path], object]) -> Callable[[Sandbox], None]:
    """Put something that is no plain file under a name the exporter gives."""

    def damage(s: Sandbox) -> None:
        make(s.cache / "exports" / EXPORT.replace("1a2b", "ffff"), s.documents / "thesis.txt")

    return damage


def _exports_as(make: Callable[[Path, Path], object]) -> Callable[[Sandbox], None]:
    """Put something else in the place of the exports folder."""

    def damage(s: Sandbox) -> None:
        shutil.rmtree(s.cache / "exports")
        make(s.cache / "exports", s.documents)

    return damage


def _put(root: str, name: str) -> Callable[[Sandbox], None]:
    def damage(s: Sandbox) -> None:
        path = getattr(s, root) / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("mine")

    return damage


NO_PROOF = "no valid ownership marker"
FOREIGN = "did not put there"
NOT_PLAIN = "holds a link or a special file"
UPSTREAM = "default directory of the original project"

DAMAGE: list[tuple[str, Callable[[Sandbox], object], str]] = [
    ("no marker", lambda s: (s.cache / paths.MARKER_NAME).unlink(), NO_PROOF),
    (
        "no marker in the last one checked",
        lambda s: (s.data / paths.MARKER_NAME).unlink(),
        NO_PROOF,
    ),
    ("empty marker", lambda s: (s.cache / paths.MARKER_NAME).write_text(""), NO_PROOF),
    ("marker of a list", lambda s: (s.cache / paths.MARKER_NAME).write_text("[1]"), NO_PROOF),
    ("other version", lambda s: _rewrite(s.cache, version=2), NO_PROOF),
    ("other application", lambda s: _rewrite(s.cache, application="x"), NO_PROOF),
    ("other user", lambda s: _rewrite(s.cache, uid=0), NO_PROOF),
    ("other volume", lambda s: _rewrite(s.cache, device=1), NO_PROOF),
    ("other directory", lambda s: _rewrite(s.cache, inode=1), NO_PROOF),
    ("extra field", lambda s: _rewrite(s.cache, extra=1), NO_PROOF),
    ("swapped roles", _swap_markers, NO_PROOF),
    ("copied with its marker", _copy_of_marked, NO_PROOF),
    ("marker is a link", _marker_link, NO_PROOF),
    ("marker has a second name", _marker_hard_link, NO_PROOF),
    ("marker is a pipe", _marker_pipe, NO_PROOF),
    ("marker others can read", lambda s: (s.cache / paths.MARKER_NAME).chmod(0o644), NO_PROOF),
    ("directory is a link", _root_link, "goes through a link"),
    ("parent is a link", _parent_link, "goes through a link"),
    ("others can write", lambda s: s.config.chmod(0o777), "other users can write"),
    ("a document", _put("config", "notes.txt"), FOREIGN),
    ("a document of the data role", _put("data", "notes.txt"), FOREIGN),
    ("a similar name", _put("cache", "songs_20260101_101010.csv.bak"), FOREIGN),
    ("a name with a line break", _put("cache", "cache.json\nx"), FOREIGN),
    ("a folder", lambda s: (s.cache / "photos").mkdir(), FOREIGN),
    ("a folder with a known name", lambda s: (s.config / "x.p8").mkdir(), FOREIGN),
    ("a document among the snapshots", _put("cache", "snapshots/letter.json"), FOREIGN),
    ("Finder's file", _put("cache", ".DS_Store"), FOREIGN),
    ("a document among the exports", _put("cache", "exports/letter.csv"), FOREIGN),
    ("an old name among the exports", _put("cache", "exports/songs_20260101_101010.csv"), FOREIGN),
    ("an export with a suffix", _put("cache", f"exports/{EXPORT}.bak"), FOREIGN),
    (
        "an export with capitals",
        _put("cache", f"exports/{EXPORT.replace('1a2b', 'FFFF')}"),
        FOREIGN,
    ),
    (
        "an export with digits of another script",
        _put("cache", f"exports/{EXPORT.replace('2026', chr(0xFF12) + '026')}"),
        FOREIGN,
    ),
    (
        "an export with an impossible date",
        _put("cache", f"exports/{EXPORT.replace('0101_', '0230_')}"),
        FOREIGN,
    ),
    (
        "an export with an impossible time",
        _put("cache", f"exports/{EXPORT.replace('_101010_', '_251010_')}"),
        FOREIGN,
    ),
    ("an export with a line break", _put("cache", f"exports/{EXPORT}\n"), FOREIGN),
    ("an export outside its folder", _put("cache", f"snapshots/{EXPORT}"), FOREIGN),
    ("a folder among the exports", lambda s: (s.cache / "exports" / "old").mkdir(), FOREIGN),
    ("a folder named as an export", _export_as(lambda at, _: at.mkdir()), FOREIGN),
    ("an export is a link", _export_as(lambda at, to: at.symlink_to(to)), NOT_PLAIN),
    ("an export is a broken link", _export_as(lambda at, _: at.symlink_to("gone")), NOT_PLAIN),
    ("an export has a second name", _export_as(lambda at, to: os.link(to, at)), NOT_PLAIN),
    ("an export is a pipe", _export_as(lambda at, _: os.mkfifo(at)), NOT_PLAIN),
    ("the exports folder is a link", _exports_as(lambda at, to: at.symlink_to(to)), FOREIGN),
    ("the exports folder is a file", _exports_as(lambda at, _: at.write_text("x")), FOREIGN),
    ("exports in the config folder", lambda s: (s.config / "exports").mkdir(), FOREIGN),
    ("exports in the data folder", lambda s: (s.data / "exports").mkdir(), FOREIGN),
]


@pytest.mark.parametrize("damage,reason", [d[1:] for d in DAMAGE], ids=[d[0] for d in DAMAGE])
def test_one_bad_directory_stops_everything(
    sandbox: Sandbox, damage: Callable[[Sandbox], object], reason: str
) -> None:
    sandbox.fill()
    damage(sandbox)
    before = _digest(sandbox.home)
    result = sandbox.run(code=_trace_code())
    _assert_refused(result, reason)
    assert PROMPT not in result[1]  # nothing to confirm
    assert _trace(result[1]) == []  # the keychain is not opened either
    assert _digest(sandbox.home) == before


@pytest.mark.parametrize(
    "name,value,reason",
    [
        ("APPLEMUSIC_CACHE_DIR", "", "is set but empty"),
        ("APPLEMUSIC_MCP_HOME", "  ", "is set but empty"),
        ("APPLEMUSIC_CACHE_DIR", "relative/cache", "not an absolute path"),
        ("APPLEMUSIC_CACHE_DIR", "/", "home directory or contains it"),
        ("APPLEMUSIC_CACHE_DIR", "{home}", "home directory or contains it"),
        ("APPLEMUSIC_CACHE_DIR", "{home}/..", "contains '..'"),
        ("APPLEMUSIC_CACHE_DIR", "{home}/Documents", NO_PROOF),
        ("APPLEMUSIC_CACHE_DIR", "{home}/Documents/thesis.txt", "not a directory"),
        ("APPLEMUSIC_CACHE_DIR", "{home}/.config/applemusic-mcp-secure", "the same one"),
        ("APPLEMUSIC_CACHE_DIR", "{home}/.applemusic-mcp-secure/chrome", "is inside"),
        ("APPLEMUSIC_CACHE_DIR", "{home}/.config/applemusic-mcp", UPSTREAM),
        ("APPLEMUSIC_CACHE_DIR", "{home}/.applemusic-mcp/chrome", UPSTREAM),
        ("APPLEMUSIC_CONFIG_DIR", "{home}/.CONFIG/AppleMusic-MCP", UPSTREAM),
        ("APPLEMUSIC_CACHE_DIR", "{home}/.config", "is inside"),
        ("APPLEMUSIC_CACHE_DIR", "~nobody-7f3a/cache", ""),
    ],
)
def test_a_wrong_variable_stops_everything(
    sandbox: Sandbox, name: str, value: str, reason: str
) -> None:
    sandbox.fill()
    sandbox.env[name] = value.replace("{home}", str(sandbox.home))
    before = _digest(sandbox.home)
    _assert_refused(sandbox.run(), reason)
    assert _digest(sandbox.home) == before


def test_the_account_home_is_protected_whatever_home_says(sandbox: Sandbox) -> None:
    sandbox.fill()
    code = (
        "import pwd, types, os\n"
        f"pwd.getpwuid = lambda uid: types.SimpleNamespace(pw_dir={str(sandbox.documents)!r})"
    )
    sandbox.env["APPLEMUSIC_CACHE_DIR"] = str(sandbox.documents)
    before = _digest(sandbox.home)
    _assert_refused(sandbox.run(code=code), "home directory or contains it")
    assert _digest(sandbox.home) == before


# -- consent ------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        "\n",
        "y\n",
        "yes\n",
        PHRASE.upper() + "\n",
        PHRASE + " \n",
        " " + PHRASE + "\n",
        None,
        "\x03",
    ],
    ids=["empty", "y", "yes", "capitals", "space after", "space before", "end of input", "Ctrl+C"],
)
def test_anything_but_the_phrase_deletes_nothing(sandbox: Sandbox, answer: str | None) -> None:
    before = _digest(sandbox.fill().home)
    _assert_refused(sandbox.run(answer), "not confirmed")
    assert _digest(sandbox.home) == before


# What ``python -m applemusic_mcp.cli`` runs. The arguments are those of the process.
AS_MODULE = "import runpy; runpy.run_module('applemusic_mcp.cli', run_name='__main__')"


@pytest.mark.parametrize("terminal", ["none", "input only", "output only"])
def test_a_script_cannot_confirm(sandbox: Sandbox, terminal: str) -> None:
    before = _digest(sandbox.fill().home)
    ours, theirs = pty.openpty()
    try:
        process = subprocess.Popen(
            [sys.executable, "-c", NO_KEYCHAIN + AS_MODULE, "reset", "--all", "--force"],
            env=sandbox.env,
            cwd=sandbox.home,
            stdin=theirs if terminal == "input only" else subprocess.PIPE,
            stdout=theirs if terminal == "output only" else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        given = None if terminal == "input only" else PHRASE + "\n"
        stdout, stderr = process.communicate(given, timeout=60)
        if terminal == "output only":
            stdout = os.read(ours, 4096).decode()
    finally:
        os.close(ours)
        os.close(theirs)
    assert process.returncode == 1
    assert "needs a person at a terminal" in stdout and PROMPT not in stdout
    assert stderr.count("Excluded operation denied") == 1
    assert _digest(sandbox.home) == before


def test_without_force_it_only_explains(sandbox: Sandbox) -> None:
    before = _digest(sandbox.fill().home)
    code, output = sandbox.run(arguments=("--all",))
    assert code == 1 and "--force" in output and PROMPT not in output
    assert "Excluded operation denied" not in output  # it explains, it refuses nothing
    assert _digest(sandbox.home) == before


def _replace_cache(s: Sandbox) -> None:
    s.cache.rename(s.home / "moved")
    paths.ensure_root(s.cache, "cache")  # even a valid one: it is not the one that was shown


@pytest.mark.parametrize(
    "change",
    [
        _replace_cache,
        _root_link,
        _parent_link,
        _put("cache", "letter.txt"),
        _put("cache", "exports/letter.csv"),
        _export_as(lambda at, to: at.symlink_to(to)),
        lambda s: (s.cache / paths.MARKER_NAME).unlink(),
        lambda s: s.cache.rename(s.home / "moved"),
        lambda s: s.config.parent.rename(s.home / "moved"),
    ],
    ids=[
        "replaced",
        "linked",
        "parent linked",
        "document",
        "document among the exports",
        "export linked",
        "no marker",
        "moved",
        "parent moved",
    ],
)
def test_a_change_during_the_question_stops_everything(
    sandbox: Sandbox, change: Callable[[Sandbox], object]
) -> None:
    sandbox.fill()
    after: dict[str, str] = {}

    def act() -> None:
        change(sandbox)
        after.update(_digest(sandbox.home))

    _assert_refused(sandbox.run(while_asking=act), "")
    assert _digest(sandbox.home) == after


def test_a_directory_that_appears_during_the_question_stops_everything(sandbox: Sandbox) -> None:
    paths.ensure_root(sandbox.cache, "cache")
    result = sandbox.run(while_asking=lambda: paths.ensure_root(sandbox.data, "data") and None)
    _assert_refused(result, "changed while waiting")
    assert sandbox.cache.exists() and sandbox.data.exists()


# -- keychain, order and errors -----------------------------------------------

_TRACE = """
import os
from applemusic_mcp import browser, cli, credential_store as cs
def say(text):
    os.write(1, ("\\n@" + text + "\\n").encode())
browser._engine.shutdown = lambda *a, **k: say("engine")
browser.clear_session = lambda: say("clear_session")
class Store:
    def delete(self, kind):
        say("keychain " + kind)
        if kind in KEPT:
            raise cs.StoreDeleteRefused("kept")
        return True
cs._store = Store()
_get_store = cli.get_store
cli.get_store = lambda: (say("open"), _get_store())[1]
_rmdir = os.rmdir
def rmdir(path, **k):
    say("rmdir " + os.path.basename(str(path)))
    _rmdir(path, **k)
os.rmdir = rmdir
os.supports_dir_fd.add(rmdir)
"""


def _trace_code(kept: tuple[str, ...] = ()) -> str:
    """Return ``_TRACE`` for a keychain that does not let ``kept`` be deleted."""
    return f"KEPT = {kept!r}\n{_TRACE}"


def _trace(output: str) -> list[str]:
    return [line[1:].strip() for line in output.splitlines() if line.startswith("@")]


@pytest.mark.skipif(sys.platform != "darwin", reason="the store stops before the keychain")
def test_a_real_keychain_would_end_the_process(sandbox: Sandbox) -> None:
    """Control: the guard of this file is in place and is not swallowed."""
    # Building the store checks the platform and the environment first, then calls macOS.
    code, output = sandbox.fill().run(code="cs._store = None")
    assert code == REAL_KEYCHAIN, output


KEY, TOKEN = KINDS
ITEMS = ["open", f"keychain {KEY}", "open", f"keychain {TOKEN}"]


def test_order_of_the_steps(sandbox: Sandbox) -> None:
    code, output = sandbox.fill().run(code=_trace_code())
    assert code == 0, output
    steps = _trace(output)
    assert steps[:5] == ["engine", *ITEMS]
    assert steps[5] == steps[-1] == "rmdir applemusic-mcp-secure"
    assert "clear_session" not in steps
    assert "ONLY copy" in output.split(PROMPT)[0]  # said before the question
    assert "To revoke" in output.split(PROMPT)[1]


def test_no_step_begins_before_the_consent(sandbox: Sandbox) -> None:
    _, output = sandbox.fill().run("no\n", code=_trace_code())
    assert _trace(output) == []


def test_the_keychain_is_kept_without_the_sign_in_directory(sandbox: Sandbox) -> None:
    """It is not even opened, and the command that does delete the items is named."""
    paths.ensure_root(sandbox.cache, "cache")
    code, output = sandbox.run(code=_trace_code())
    assert code == 0, output
    assert not any(step.startswith(("open", "keychain")) for step in _trace(output))
    before, after = output.split(PROMPT)
    for text in (before, after):  # before the consent, and again at the end
        assert "keychain is not read or changed" in text and "`applemusic-mcp-secure reset`" in text
    assert "Full reset complete" not in output and "ONLY copy" not in output


@pytest.mark.parametrize("kept,tried", [(KEY, 1), (TOKEN, 2)])
def test_a_keychain_that_keeps_a_secret_stops_the_reset(
    sandbox: Sandbox, kept: str, tried: int
) -> None:
    before = _digest(sandbox.fill().home)
    code, output = sandbox.run(code=_trace_code((kept,)))
    assert code == 2 and "incomplete" in output and "Full reset complete" not in output
    assert _trace(output) == ["engine", *ITEMS[: 2 * tried]]
    assert output.count(": deleted") == tried - 1 and output.count("NOT deleted") == 1
    assert _digest(sandbox.home) == before


_FAILS_LATE = """
import errno, os
_unlink = os.unlink
def unlink(path, **k):
    if path == "track_cache.json":
        raise OSError(errno.EIO, "Input/output error")
    _unlink(path, **k)
os.unlink = unlink
os.supports_dir_fd.add(unlink)
"""


def test_a_late_error_is_reported_and_can_be_repeated(sandbox: Sandbox) -> None:
    sandbox.fill()
    code, output = sandbox.run(code=_FAILS_LATE)
    assert code == 2, output
    assert "incomplete" in output and "Input/output error" in output
    assert "Full reset complete" not in output and "Traceback" not in output
    assert not sandbox.config.exists()  # what was done is not hidden or undone
    assert (sandbox.cache / "track_cache.json").exists()
    assert (sandbox.cache / paths.MARKER_NAME).exists()  # deleted last, so this works:
    code, output = sandbox.run()
    assert code == 0, output
    assert not sandbox.cache.exists() and sandbox.documents.is_dir()


def test_an_unsupported_platform_is_refused(sandbox: Sandbox) -> None:
    before = _digest(sandbox.fill().home)
    code = "from applemusic_mcp import full_reset\nfull_reset.is_supported = lambda: False"
    _assert_refused(sandbox.run(code=code), "not available on this platform")
    assert _digest(sandbox.home) == before


def test_no_descriptor_stays_open(sandbox: Sandbox) -> None:
    sandbox.fill()
    wanted = list(zip(paths.ROLES, sandbox.roots))
    with full_reset.checked_targets(wanted) as targets:
        fds = [fd for target in targets for fd in (target.fd, target.parent_fd)]
        full_reset.recheck(wanted, targets)
        for fd in fds:
            os.fstat(fd)
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


# The same outcomes in this process, for what a terminal cannot show.


class _Terminal:
    def isatty(self) -> bool:
        return True


class _Closed:
    def isatty(self) -> bool:
        raise ValueError("closed")


@pytest.mark.parametrize("stream", [None, _Closed()])
def test_a_missing_or_closed_stream_is_no_terminal(stream: object) -> None:
    assert cli._is_terminal(stream) is False  # type: ignore[arg-type]
    assert cli._is_terminal(_Terminal()) is True  # type: ignore[arg-type]


@pytest.fixture
def here(sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    """The sandbox for a reset that runs in this process."""
    monkeypatch.delenv("APPLEMUSIC_MCP_HOME")
    monkeypatch.setenv("HOME", str(sandbox.home))
    monkeypatch.setattr(cli, "_is_terminal", lambda stream: True)
    monkeypatch.setattr(browser._engine, "shutdown", lambda *a, **k: None)
    monkeypatch.setattr("builtins.input", lambda prompt: PHRASE)
    return sandbox.fill()


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("private text")])
def test_a_stop_halfway_is_reported_as_incomplete(
    here: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
) -> None:
    def stop(target: full_reset.Target) -> None:
        raise error

    monkeypatch.setattr(full_reset, "remove", stop)
    assert cli._full_reset() == 2
    output = capsys.readouterr().out
    assert "incomplete" in output and "private text" not in output


def test_a_failed_check_is_a_refusal(
    here: Sandbox, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines: list[int] = []
    monkeypatch.setattr(destructive, "log_refusal", lambda: lines.append(1))

    def broken() -> None:
        raise KeyError("private text")

    monkeypatch.setattr(full_reset, "snapshot", broken)
    before = _digest(here.home)
    assert cli._full_reset() == 1
    assert "KeyError" in (output := capsys.readouterr().out) and "private text" not in output
    assert lines == [1] and _digest(here.home) == before


def _wanted(sandbox: Sandbox) -> list[tuple[str, Path]]:
    return list(zip(paths.ROLES, sandbox.roots))


@pytest.mark.parametrize("damage,reason", [d[1:] for d in DAMAGE], ids=[d[0] for d in DAMAGE])
def test_one_bad_directory_opens_no_target(
    here: Sandbox, damage: Callable[[Sandbox], object], reason: str
) -> None:
    damage(here)
    before = _digest(here.home)
    with pytest.raises(full_reset.UnsafeTarget) as refused:
        with full_reset.checked_targets(_wanted(here)):
            pass
    assert reason in str(refused.value)
    assert _digest(here.home) == before


@pytest.mark.parametrize(
    "value,reason",
    [
        ("", "is set but empty"),
        ("relative/cache", "not an absolute path"),
        ("~nobody-7f3a/cache", "no usable home directory"),
        ("{home}/..", "contains '..'"),
        ("{home}/.config/applemusic-mcp", UPSTREAM),
        ("{home}", "home directory or contains it"),
        ("/", "home directory or contains it"),
        ("{home}/Documents/thesis.txt", "not a directory"),
        ("{home}/.config/applemusic-mcp-secure", "the same one"),
        ("{home}/.applemusic-mcp-secure/chrome", "is inside"),
    ],
)
def test_a_wrong_variable_opens_no_target(
    here: Sandbox, monkeypatch: pytest.MonkeyPatch, value: str, reason: str
) -> None:
    monkeypatch.setenv("APPLEMUSIC_CACHE_DIR", value.replace("{home}", str(here.home)))
    before = _digest(here.home)
    with pytest.raises(full_reset.UnsafeTarget) as refused:
        with full_reset.checked_targets(full_reset.snapshot()):
            pass
    assert reason in str(refused.value)
    assert _digest(here.home) == before


def test_a_user_without_an_account_still_has_a_protected_home(
    here: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    def unknown(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", unknown)
    # The folder is gone. What is above it stays protected.
    monkeypatch.setenv("HOME", str(here.home / "gone"))
    protected = full_reset._protected()
    for place in (here.home, *here.home.parents):
        assert full_reset._identity(os.stat(place)) in protected
    assert full_reset._identity(os.stat(here.documents)) not in protected


def test_nothing_to_delete_is_said(sandbox: Sandbox) -> None:
    with pytest.raises(full_reset.NoTargets):
        with full_reset.checked_targets(_wanted(sandbox)):
            pass


def test_a_check_that_the_system_stops_is_a_refusal(
    here: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(target: full_reset.Target) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", "private name")

    monkeypatch.setattr(full_reset, "_check", fail)
    with pytest.raises(full_reset.UnsafeTarget, match="Permission denied") as refused:
        with full_reset.checked_targets(_wanted(here)):
            pass
    assert "private name" not in str(refused.value)


def test_directories_of_another_user_are_refused(
    here: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = os.geteuid() + 1
    with monkeypatch.context() as patched:
        patched.setattr(full_reset.os, "geteuid", lambda: other)
        with pytest.raises(full_reset.UnsafeTarget, match="belongs to another user"):
            with full_reset.checked_targets(_wanted(here)):
                pass


@pytest.mark.parametrize("replaced", [False, True])
def test_a_directory_that_moves_after_the_check_is_refused(here: Sandbox, replaced: bool) -> None:
    wanted = _wanted(here)
    with full_reset.checked_targets(wanted) as targets:
        here.cache.rename(here.home / "moved")
        if replaced:
            paths.ensure_root(here.cache, "cache")
        [cache] = [target for target in targets if target.role == "cache"]
        with pytest.raises(full_reset.UnsafeTarget, match="changed while it was being checked"):
            full_reset._check(cache)
        with pytest.raises(full_reset.UnsafeTarget, match="changed while waiting"):
            full_reset.recheck(wanted, targets)
    assert (here.home / "moved" / "track_cache.json").exists()


def test_checked_directories_go_and_the_rest_stays(here: Sandbox) -> None:
    documents = _digest(here.documents)
    with full_reset.checked_targets(_wanted(here)) as targets:
        assert len(targets) == 3
        for target in targets:
            full_reset.remove(target)
    assert not any(root.exists() for root in here.roots)
    # The browser profile had a link to them, which was deleted and not followed.
    assert _digest(here.documents) == documents


def test_a_directory_that_takes_the_place_of_a_target_stays(here: Sandbox) -> None:
    with full_reset.checked_targets(_wanted(here)) as targets:
        here.cache.rename(here.home / "moved")
        here.cache.mkdir()
        (here.cache / "letter.txt").write_text("mine")
        with pytest.raises(full_reset.IncompleteReset, match="was replaced"):
            full_reset.remove(targets[-1])
    assert (here.cache / "letter.txt").read_text() == "mine"


def test_a_deletion_that_the_system_stops_is_incomplete(
    here: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EBUSY, "Resource busy")

    with full_reset.checked_targets(_wanted(here)) as targets, monkeypatch.context() as patched:
        patched.setattr(full_reset.os, "unlink", fail)
        with pytest.raises(full_reset.IncompleteReset, match="Resource busy"):
            full_reset.remove(targets[-1])
    # The marker goes last, so the reset can be repeated.
    assert (here.cache / paths.MARKER_NAME).exists()
