"""``scripts/install_local.py``: what gets in, and that a failure changes nothing.

Git is the real one, on a small repository. uv, codesign, the pinned downloads and the
start of the server are replaced: only a Mac has them, and no test may use the network.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import types
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from applemusic_mcp import provenance

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the installer is for macOS")

if sys.platform != "win32":
    import fcntl

    _spec = importlib.util.spec_from_file_location(
        "install_local", ROOT / "scripts" / "install_local.py"
    )
    assert _spec is not None and _spec.loader is not None
    il: Any = importlib.util.module_from_spec(_spec)
    sys.modules["install_local"] = il  # dataclasses look their module up
    _spec.loader.exec_module(il)

PACKAGE = {
    "__init__.py": '__version__ = "1.2.3"\n',
    "server.py": "x = 1\n",
    "_handover.py": (
        "class HandOverFailed(Exception): ...\nclass RecoveryRequired(Exception): ...\n"
    ),
}


def _pin(name: str, url: str, version: str = "1.0") -> dict[str, str]:
    digest = hashlib.sha256(name.encode()).hexdigest()
    return {"name": name, "version": version, "url": url, "sha256": digest}


class Repo:
    """A repository with what an installation reads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q")
        self.pins: dict[str, Any] = {
            "schema": 1,
            "target": {"system": "Darwin", "machine": "arm64", "macos": 27},
            "uv": {**_pin("uv", "https://example.com/uv.tar.gz"), "file": "uv.tar.gz"},
            "python": {
                **_pin("python", "https://example.com/p%2B1.tar.gz", "3.12.13"),
                "file": "2026/p+1.tar.gz",
            },
            "signing": "adhoc",
            "files": [f"src/applemusic_mcp/{name}" for name in PACKAGE],
            "wheels": [_pin("one", "https://example.com/a/one-1.0-py3-none-any.whl")],
        }
        for name, text in PACKAGE.items():
            self.write(f"src/applemusic_mcp/{name}", text)
        self.write("LICENSE", "MIT\n")
        self.write("pyproject.toml", "[project]\n")
        self.write("scripts/launch-local.sh", (ROOT / "scripts/launch-local.sh").read_text())
        self.write("scripts/install_local.py", (ROOT / "scripts/install_local.py").read_text())
        wheel = self.pins["wheels"][0]
        self.write(
            "uv.lock", f'{{ url = "{wheel["url"]}", hash = "sha256:{wheel["sha256"]}", size = 1 }}'
        )

    def git(self, *arguments: str) -> str:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t",
        }
        command = ["git", "-C", str(self.path), *arguments]
        return subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout

    def write(self, name: str, text: str) -> None:
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self) -> str:
        self.write("scripts/local-install.json", json.dumps(self.pins))
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD").strip()

    def release(self) -> Any:
        return il.load_release(self.path, self.commit())


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


# -- the real list ------------------------------------------------------------------------


def test_the_reviewed_list_is_the_package_and_the_pins_are_the_locked_ones() -> None:
    pins = json.loads((ROOT / "scripts/local-install.json").read_text())
    files = [p.relative_to(ROOT).as_posix() for p in (ROOT / "src/applemusic_mcp").rglob("*.py")]
    assert sorted(pins["files"]) == sorted(files)
    lock = (ROOT / "uv.lock").read_text()
    for wheel in pins["wheels"]:
        assert f'url = "{wheel["url"]}", hash = "sha256:{wheel["sha256"]}"' in lock
    names = [name for name, _ in il.staged_files(pins)]
    il.check_names(names)
    for _, pin in il.staged_files(pins):
        il.check_pin(pin)
    assert len(names) == 42 and pins["python"]["version"] == "3.12.16"


def test_both_sides_use_the_same_names() -> None:
    for name in ("RECEIPT_NAME", "LOCK_NAME", "CURRENT_NAME", "RECOVERY_NAME", "LOCK_FD_VARIABLE"):
        assert getattr(il, name) == getattr(provenance, name)
    assert il.RECEIPT_SCHEMA == provenance.RECEIPT_SCHEMA


# -- the commit ---------------------------------------------------------------------------


def test_only_the_commit_counts_and_not_the_folder(repo: Repo) -> None:
    commit = repo.commit()
    repo.write("src/applemusic_mcp/server.py", "changed\n")
    repo.write("src/applemusic_mcp/extra.py", "new\n")
    repo.write(".env", "SECRET=1\n")
    release = il.load_release(repo.path, commit)
    assert sorted(release.files) == [
        "LICENSE",
        *(f"applemusic_mcp/{name}" for name in sorted(PACKAGE)),
    ]
    assert release.files["applemusic_mcp/server.py"] == b"x = 1\n"
    assert release.version == "1.2.3"


@pytest.mark.parametrize("name", ["HEAD", "main", "", "0" * 40, "--help", "A" * 40])
def test_a_name_that_can_move_is_refused(repo: Repo, name: str) -> None:
    repo.commit()
    with pytest.raises(il.InstallError):
        il.load_release(repo.path, name)
    with pytest.raises(il.InstallError):
        il.load_release(repo.path, repo.commit()[:12])


def test_a_replaced_object_is_not_used(repo: Repo) -> None:
    good = repo.commit()
    repo.write("src/applemusic_mcp/server.py", "bad\n")
    repo.git("replace", good, repo.commit())
    assert il.load_release(repo.path, good).files["applemusic_mcp/server.py"] == b"x = 1\n"


def test_an_object_with_other_content_is_refused(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = repo.commit()
    real = subprocess.run

    def changed(command: list[str], **options: Any) -> Any:
        done = real(command, **options)
        if command[-2] == "blob":
            done.stdout += b"#"
        return done

    monkeypatch.setattr(il.subprocess, "run", changed)
    with pytest.raises(il.InstallError, match="no intact blob"):
        il.load_release(repo.path, commit)


@pytest.mark.parametrize(
    "change, reason",
    [
        (lambda r: r.write("src/applemusic_mcp/new.py", ""), "new.py"),
        (lambda r: r.write("src/applemusic_mcp/data.txt", ""), "data.txt"),
        (lambda r: r.pins["files"].pop(), "does not match"),
        (lambda r: r.pins["files"].append(r.pins["files"][0]), "repeated"),
        (lambda r: r.pins["wheels"][0].update(sha256="0" * 64), "not in uv.lock"),
        (lambda r: r.pins["wheels"][0].update(url="http://example.com/x.whl"), "not valid"),
        (lambda r: r.pins["uv"].update(file="../uv"), "not valid"),
        (lambda r: r.pins["uv"].update(sha256="x"), "not valid"),
        (lambda r: r.pins["python"].update(version="--x"), "not valid"),
        (lambda r: r.pins.update(signing="none"), "not valid"),
        (lambda r: r.pins.pop("target") and r.pins.pop("uv"), "not valid"),
        (lambda r: r.write("src/applemusic_mcp/__init__.py", ""), "version"),
        (lambda r: (r.path / "LICENSE").unlink(), "LICENSE"),
    ],
)
def test_a_commit_that_does_not_agree_with_itself_is_refused(
    repo: Repo, change: Callable[[Repo], object], reason: str
) -> None:
    change(repo)
    with pytest.raises(il.InstallError, match=reason):
        repo.release()


def test_a_link_in_place_of_a_file_is_refused(repo: Repo) -> None:
    path = repo.path / "src/applemusic_mcp/server.py"
    path.unlink()
    path.symlink_to("/etc/passwd")
    with pytest.raises(il.InstallError, match="no regular file"):
        repo.release()


def test_another_version_of_the_script_does_not_run(repo: Repo) -> None:
    il.check_running_script(repo.path, repo.commit())
    repo.write("scripts/install_local.py", "other\n")
    with pytest.raises(il.InstallError, match="Check the commit out"):
        il.check_running_script(repo.path, repo.commit())


# -- the archive --------------------------------------------------------------------------


def test_two_builds_are_equal_and_say_what_they_hold(repo: Repo, tmp_path: Path) -> None:
    release = repo.release()
    again = il.load_release(repo.path, release.commit)
    for name, built in (("a", release), ("b", again)):
        il.build(built, tmp_path / name)
    names = sorted(path.name for path in (tmp_path / "a").iterdir())
    assert names == sorted(path.name for path in (tmp_path / "b").iterdir())
    for name in names:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()
    with zipfile.ZipFile(io.BytesIO(release.archive)) as archive:
        assert archive.namelist() == sorted(release.files)
        for info in archive.infolist():
            assert info.external_attr >> 16 == stat.S_IFREG | 0o644
            assert info.date_time == (1980, 1, 1, 0, 0, 0) and info.compress_type == 0
    manifest = json.loads((tmp_path / "a" / names[0]).read_text())
    assert manifest["commit"] == release.commit
    assert manifest["archive_sha256"] == hashlib.sha256(release.archive).hexdigest()
    with pytest.raises(il.InstallError, match="exists already"):
        il.build(release, tmp_path / "a")


@pytest.mark.parametrize(
    "names",
    [
        ["/a"],
        ["../a"],
        ["a/../b"],
        ["a//b"],
        ["a/."],
        [".hidden"],
        ["-x"],
        ["a\\b"],
        ["a", "a"],
        ["a.py", "A.py"],
        [""],
    ],
)
def test_names_that_could_escape_or_meet_are_refused(names: list[str]) -> None:
    with pytest.raises(il.InstallError):
        il.check_names(names)


# -- installing ---------------------------------------------------------------------------


class Machine:
    """A Mac without uv, codesign and a server."""

    def __init__(self, root: Path) -> None:
        self.installation = il.Installation(root)
        self.root = root
        self.fail: set[str] = set()
        self.signed: list[Path] = []
        self.said: list[str] = []
        self.moved: list[tuple[list[str], list[str]]] = []
        self.move: Callable[..., int] = self._move

    def step(self, name: str) -> None:
        if name in self.fail:
            raise il.InstallError(f"failed: {name}")

    def _move(self, old: list[str], new: list[str], **options: Any) -> int:
        self.moved.append((old, new))
        options["before_change"]()
        assert (self.root / il.RECOVERY_NAME).exists()
        options["activate"]()
        return 2

    def state(self) -> dict[str, str]:
        """Everything in the installation, with its content."""
        found = {}
        for path in sorted(self.root.rglob("*")):
            name = path.relative_to(self.root).as_posix()
            found[name] = (
                os.readlink(path)
                if path.is_symlink()
                else path.read_text() if path.is_file() else "folder"
            )
        found.pop("lock", None)
        return found

    def install(self, release: Any, update: bool = False) -> None:
        il.install(
            self.installation, release, self.root, update=update, say=self.said.append
        )

    def active(self) -> str:
        return (self.root / il.CURRENT_NAME).read_text().strip()


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    machine = Machine(tmp_path / "installed")

    class Tools:
        def __init__(self, work: Path, release: Any, staging: Path) -> None:
            machine.step("inputs")

        def install_python(self, folder: Path) -> Path:
            python = folder / "cpython-3.12.13-macos" / "bin" / "python3.12"
            python.parent.mkdir(parents=True)
            python.write_text("python")
            (folder / "cpython-3.12-macos").symlink_to("cpython-3.12.13-macos")
            machine.step("python")
            return python

        def make_environment(self, python: Path, venv: Path) -> None:
            site = venv / "lib" / "python3.12" / "site-packages"
            site.mkdir(parents=True)
            (venv / "bin").mkdir()
            (venv / "bin" / "python").symlink_to(python)
            (site / "_virtualenv.pth").write_text("")
            for name in ("evil.pth", "applemusic_mcp"):
                if name in machine.fail:
                    (site / name).write_text("")
            machine.step("packages")

    def check_launch(venv: Path, folder: Path, release: Any, lock: int) -> None:
        assert not any(folder.iterdir())
        machine.step("launch")

    monkeypatch.setattr(il, "Tools", Tools)
    monkeypatch.setattr(il, "sign", lambda python, mode: machine.signed.append(python))
    monkeypatch.setattr(il, "check_signature", lambda python, mode: machine.step("signature"))
    monkeypatch.setattr(il, "check_launch", check_launch)
    real = il.load_handover

    def load(release: Any) -> types.ModuleType:
        module = real(release)
        module.move = machine.move
        return module

    monkeypatch.setattr(il, "load_handover", load)
    return machine


def test_a_first_installation_is_complete_and_private(
    repo: Repo, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    release = repo.release()
    machine.install(release)
    assert sorted(path.name for path in machine.root.iterdir()) == sorted(
        [il.NAME, "current", "generations", "lock", "run", "runtimes"]
    )
    for path in machine.root.rglob("*"):
        if path.parent == machine.root:
            assert path.stat().st_mode & 0o077 == 0, path
    generation = machine.installation.current()
    assert generation.path.name.startswith(release.commit[:12])
    assert machine.signed == [generation.python]
    # The module of the running server reads what the installer wrote.
    receipt = json.loads((generation.venv / provenance.RECEIPT_NAME).read_text())
    assert (receipt["commit"], receipt["version"]) == (release.commit, "1.2.3")
    il.verify(machine.installation, release, None)
    assert f"Commit: {release.commit}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "step", ["inputs", "python", "signature", "packages", "launch", "evil.pth", "applemusic_mcp"]
)
def test_a_failed_first_installation_leaves_nothing_active(
    repo: Repo, machine: Machine, step: str
) -> None:
    machine.fail = {step}
    release = repo.release()
    with pytest.raises(il.InstallError):
        machine.install(release)
    assert machine.state() == {"generations": "folder", "run": "folder", "runtimes": "folder"}
    machine.fail = set()
    machine.install(release)


@pytest.mark.parametrize("step", ["inputs", "packages", "launch"])
def test_a_failed_change_of_version_keeps_the_active_one(
    repo: Repo, machine: Machine, step: str
) -> None:
    machine.install(repo.release())
    before = machine.state()
    repo.write("src/applemusic_mcp/server.py", "x = 2\n")
    machine.fail = {step}
    with pytest.raises(il.InstallError):
        machine.install(repo.release())
    assert machine.state() == before


def test_an_interrupted_switch_goes_back(
    repo: Repo, machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine.install(repo.release())
    before = machine.state()
    repo.write("scripts/launch-local.sh", "#!/bin/sh\n# another @ROOT@\n")
    real, calls = il.Installation.activate, []

    def once(self: Any, name: str) -> None:
        real(self, name)
        calls.append(name)
        if len(calls) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(il.Installation, "activate", once)
    with pytest.raises(KeyboardInterrupt):
        machine.install(repo.release())
    assert machine.state() == before


def _breaks_at(line: str, error: BaseException) -> Callable[[str], None]:
    def say(text: str) -> None:
        if text.startswith(line):
            raise error

    return say


ENDINGS = [BrokenPipeError(), KeyboardInterrupt()]


@pytest.mark.parametrize("error", ENDINGS)
@pytest.mark.parametrize("line", ["Stored credentials moved:", "Installed ", "Launcher:"])
def test_an_error_after_another_python_took_over_keeps_the_new_version(
    repo: Repo, machine: Machine, line: str, error: BaseException
) -> None:
    machine.install(repo.release())
    first = machine.installation.current()
    repo.pins["python"]["sha256"] = "1" * 64
    release = repo.release()
    with pytest.raises(type(error)):
        il.install(
            machine.installation, release, machine.root, update=True, say=_breaks_at(line, error)
        )
    active = machine.installation.current()
    assert active.runtime != first.runtime and active.python.is_file()
    assert len(machine.moved) == 1  # the credentials belong to the new Python, and stay there
    assert not (machine.root / il.RECOVERY_NAME).exists()
    il.verify(machine.installation, release, None)  # also the launcher and every file
    machine.install(release)
    assert [path.name for path in (machine.root / "runtimes").iterdir()] == [active.runtime.name]


@pytest.mark.parametrize("error", ENDINGS)
@pytest.mark.parametrize("line", ["Installed ", "Launcher:"])
@pytest.mark.parametrize("first", [True, False])
def test_an_error_after_the_switch_keeps_the_new_version(
    repo: Repo, machine: Machine, line: str, error: BaseException, first: bool
) -> None:
    if not first:
        machine.install(repo.release())
        repo.write("src/applemusic_mcp/server.py", "x = 2\n")
    release = repo.release()
    with pytest.raises(type(error)):
        il.install(
            machine.installation, release, machine.root, update=False, say=_breaks_at(line, error)
        )
    il.verify(machine.installation, release, None)


@pytest.mark.parametrize("error", ENDINGS)
@pytest.mark.parametrize("line", ["Installing Python", "Building", "Moving the stored"])
def test_an_error_before_the_switch_removes_the_new_version(
    repo: Repo, machine: Machine, line: str, error: BaseException
) -> None:
    machine.install(repo.release())
    before = machine.state()
    repo.pins["python"]["sha256"] = "1" * 64
    with pytest.raises(type(error)):
        il.install(
            machine.installation,
            repo.release(),
            machine.root,
            update=True,
            say=_breaks_at(line, error),
        )
    assert machine.state() == before and machine.moved == []


def test_a_switch_that_cannot_be_undone_keeps_what_is_active(
    repo: Repo, machine: Machine
) -> None:
    machine.install(repo.release())
    repo.write("src/applemusic_mcp/server.py", "x = 2\n")
    release = repo.release()
    real, calls = il.Installation.activate, []

    def interrupted(self: Any, name: str) -> None:
        calls.append(name)
        if len(calls) == 1:
            real(self, name)
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(il.Installation, "activate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            machine.install(release)
    assert len(calls) == 2 and machine.active() == calls[0]
    il.verify(machine.installation, release, None)


@pytest.mark.parametrize("active", ["new", "old", "unreadable"])
def test_an_unfinished_hand_over_keeps_both_versions(
    repo: Repo, machine: Machine, active: str
) -> None:
    machine.install(repo.release())
    old = machine.installation.current()
    repo.pins["python"]["sha256"] = "1" * 64

    def move(old: list[str], new: list[str], **options: Any) -> int:
        options["before_change"]()
        if active == "new":
            options["activate"]()
        if active == "unreadable":
            (machine.root / "current").chmod(0o666)
        raise KeyboardInterrupt

    machine.move = move
    with pytest.raises(KeyboardInterrupt):
        machine.install(repo.release(), update=True)
    assert (machine.root / il.RECOVERY_NAME).exists() and old.python.is_file()
    for name in ("generations", "runtimes"):
        assert len(list((machine.root / name).iterdir())) == 2


@pytest.mark.parametrize(
    "damage, kept",
    [
        (lambda path: None, True),
        (lambda path: path.write_text("0" * 12 + "-" + "0" * 8), False),
        (lambda path: path.chmod(0o666), True),
        (lambda path: path.unlink(), False),
    ],
)
def test_a_version_counts_as_active_unless_that_is_ruled_out(
    repo: Repo, machine: Machine, damage: Callable[[Path], object], kept: bool
) -> None:
    machine.install(repo.release())
    name = machine.active()
    damage(machine.root / "current")
    assert machine.installation.may_select([name]) is kept


def test_a_closed_output_does_not_stop_the_command(
    repo: Repo, machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Closed:
        def write(self, text: str) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            raise BrokenPipeError

    release = repo.release()
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", Closed())
        il.install(machine.installation, release, machine.root, update=False)
    il.verify(machine.installation, release, None)


def test_the_same_python_stays_and_so_does_one_version_to_go_back_to(
    repo: Repo, machine: Machine
) -> None:
    names = []
    for number in range(3):
        repo.write("src/applemusic_mcp/server.py", f"x = {number}\n")
        machine.install(repo.release())
        names.append(machine.active())
    assert len(machine.signed) == 1 and machine.moved == []
    kept = {path.name for path in (machine.root / "generations").iterdir()}
    assert kept == set(names[1:])


def test_another_python_takes_over_only_through_update(repo: Repo, machine: Machine) -> None:
    machine.install(repo.release())
    first = machine.installation.current()
    repo.pins["python"]["sha256"] = "1" * 64
    release = repo.release()
    before = machine.state()
    with pytest.raises(il.InstallError, match="Use update"):
        machine.install(release)
    assert machine.state() == before
    machine.install(release, update=True)
    second = machine.installation.current()
    assert second.runtime != first.runtime
    assert not first.runtime.exists() and not first.path.exists()
    assert not (machine.root / il.RECOVERY_NAME).exists()
    ((old, new),) = machine.moved
    assert old[0] == str(first.venv / "bin" / "python")
    assert new[0] == str(second.venv / "bin" / "python")
    assert old[1:] == new[1:] == ["-I", "-B", "-m", "applemusic_mcp._handover"]


def test_update_needs_something_to_update(repo: Repo, machine: Machine) -> None:
    with pytest.raises(il.InstallError, match="Use install"):
        machine.install(repo.release(), update=True)


def test_update_with_the_same_python_moves_nothing(repo: Repo, machine: Machine) -> None:
    machine.install(repo.release())
    machine.install(repo.release(), update=True)
    assert machine.moved == []


@pytest.mark.parametrize("certain", [True, False])
def test_a_failed_move_keeps_what_is_needed(
    repo: Repo, machine: Machine, certain: bool
) -> None:
    machine.install(repo.release())
    before = machine.state()
    repo.pins["python"]["sha256"] = "1" * 64
    release = repo.release()

    def move(old: list[str], new: list[str], **options: Any) -> int:
        options["before_change"]()
        module = sys.modules[move.__module__]
        assert module
        raise errors["HandOverFailed" if certain else "RecoveryRequired"]("reason")

    errors: dict[str, type[Exception]] = {}
    real = il.load_handover

    def load(which: Any) -> types.ModuleType:
        module = real(which)
        errors.update(vars(module))
        module.move = move
        return module

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(il, "load_handover", load)
        with pytest.raises(il.InstallError, match="reason"):
            machine.install(release, update=True)
    if certain:
        assert machine.state() == before
        return
    # Both Pythons stay, the old version is the active one, and nothing goes on.
    assert before.items() <= machine.state().items()
    assert len(list((machine.root / "runtimes").iterdir())) == 2
    for action in (
        lambda: machine.install(release, update=True),
        lambda: il.verify(machine.installation, release, None),
    ):
        with pytest.raises(il.InstallError, match="recovery"):
            action()


def test_a_running_server_keeps_every_change_out(repo: Repo, machine: Machine) -> None:
    release = repo.release()
    machine.install(release)
    before = machine.state()
    with open(machine.root / "lock") as server:
        fcntl.flock(server, fcntl.LOCK_SH)
        with pytest.raises(il.InstallError, match="Quit every client"):
            machine.install(release)
        il.verify(machine.installation, release, None)
        fcntl.flock(server, fcntl.LOCK_EX)
        with pytest.raises(il.InstallError, match="being changed"):
            il.verify(machine.installation, release, None)
    assert machine.state() == before


def _site(machine: Machine) -> Path:
    return il.site_packages(machine.installation.current().venv)


@pytest.mark.parametrize(
    "damage",
    [
        lambda m: (_site(m) / "applemusic_mcp" / "server.py").write_text("x = 3\n"),
        lambda m: (_site(m) / "applemusic_mcp" / "more.py").write_text(""),
        lambda m: (_site(m) / "more.pth").write_text("import evil"),
        lambda m: (_site(m) / "applemusic_mcp" / "server.py").unlink(),
        lambda m: m.installation.current().python.write_text("other"),
        lambda m: m.installation.launcher.chmod(0o700) or m.installation.launcher.write_text("x"),
        lambda m: m.fail.add("signature"),
        lambda m: _receipt(m, commit="1" * 40),
        lambda m: _receipt(m, manifest={}),
        lambda m: _receipt(m, runtime="../x"),
        lambda m: _receipt(m, schema=9),
        lambda m: (m.root / "current").write_text("../../x"),
        lambda m: (m.root / "current").chmod(0o666),
        lambda m: (m.root / "current").unlink(),
        lambda m: (m.root / "lock").unlink(),
        lambda m: m.root.chmod(0o755) or (m.root / "generations").chmod(0o755)
        or m.installation.current().path.chmod(0o755),
    ],
)
def test_verify_finds_every_change(
    repo: Repo, machine: Machine, damage: Callable[[Machine], object]
) -> None:
    release = repo.release()
    machine.install(release)
    il.verify(machine.installation, release, None)
    damage(machine)
    with pytest.raises(il.InstallError):
        il.verify(machine.installation, release, None)


def _receipt(machine: Machine, **changes: object) -> None:
    path = machine.installation.current().venv / il.RECEIPT_NAME
    path.chmod(0o600)
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def test_verify_accepts_compiled_files_and_checks_an_archive(
    repo: Repo, machine: Machine, tmp_path: Path
) -> None:
    release = repo.release()
    machine.install(release)
    cache = _site(machine) / "applemusic_mcp" / "__pycache__"
    cache.mkdir()
    (cache / "server.cpython-312.pyc").write_bytes(b"x")
    archive = tmp_path / "a.zip"
    archive.write_bytes(release.archive)
    il.verify(machine.installation, release, archive)
    archive.write_bytes(release.archive + b"x")
    with pytest.raises(il.InstallError, match="a.zip"):
        il.verify(machine.installation, release, archive)
    # Compiled files need their folder: elsewhere the name is no excuse.
    (cache.parent / "x.pyc").write_bytes(b"x")
    with pytest.raises(il.InstallError):
        il.verify(machine.installation, release, None)


def test_the_installation_folder_must_be_private(repo: Repo, machine: Machine) -> None:
    release = repo.release()
    machine.root.mkdir(mode=0o755)
    machine.root.chmod(0o755)
    with pytest.raises(il.InstallError, match="not private"):
        machine.install(release)
    machine.root.rmdir()
    (machine.root.parent / "elsewhere").mkdir(mode=0o700)
    machine.root.symlink_to(machine.root.parent / "elsewhere")
    with pytest.raises(il.InstallError, match="not private"):
        machine.install(release)


def test_the_working_directory_must_stay_empty(repo: Repo, machine: Machine) -> None:
    release = repo.release()
    machine.install(release)
    (machine.root / "run").chmod(0o700)
    (machine.root / "run" / "json.py").write_text("")
    with pytest.raises(il.InstallError, match="must be empty"):
        machine.install(release)


def test_a_full_disk_stops_it_first(
    repo: Repo, machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(il.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=1))
    with pytest.raises(il.InstallError, match="free space"):
        machine.install(repo.release())


def test_what_cannot_be_removed_is_reported(
    repo: Repo, machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine.install(repo.release())
    leftover = machine.root / "generations" / f"{'0' * 12}-{'0' * 8}"
    leftover.mkdir()
    own = machine.root / "generations" / "notes"  # not a name of this script
    own.mkdir()
    real = il.shutil.rmtree

    def rmtree(path: Path, **options: Any) -> None:
        if path == leftover:
            raise OSError
        real(path, **options)

    monkeypatch.setattr(il.shutil, "rmtree", rmtree)
    with pytest.raises(il.CleanupIncomplete, match=leftover.name):
        machine.install(repo.release())
    monkeypatch.setattr(il.shutil, "rmtree", real)
    machine.install(repo.release())
    assert not leftover.exists() and own.exists()


# -- the launcher -------------------------------------------------------------------------


@pytest.fixture
def launched(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An installation in a folder with an awkward name, with a Python that only reports."""
    root = tmp_path / "it's $HOME here"
    root.mkdir(mode=0o700)
    installation = il.Installation(root)
    for folder in (installation.generations, installation.run):
        folder.mkdir()
    name = f"{'a' * 12}-{'0' * 8}"
    python = installation.generations / name / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\npwd\nprintf "%s|" "$@"\n')
    python.chmod(0o700)
    installation.place_launcher(repo.release())
    installation.activate(name)
    yield root


def _launch(root: Path, *arguments: str) -> Any:
    return subprocess.run(
        [str(root / il.NAME), *arguments],
        cwd=root.parent,
        env={"PATH": "/nonexistent", "PYTHONPATH": "/evil"},
        capture_output=True,
        text=True,
    )


def test_the_launcher_starts_the_active_version_in_isolation(launched: Path) -> None:
    done = _launch(launched, "serve", "--level", "a b", "$(id)")
    folder, arguments = done.stdout.split("\n", 1)
    assert Path(folder).resolve() == (launched / "run").resolve()
    assert arguments == "-I|-m|applemusic_mcp|serve|--level|a b|$(id)|"


@pytest.mark.parametrize("content", [None, "", "../x\n", "a b\n", f"{'b' * 12}-{'0' * 8}\n"])
def test_the_launcher_says_nothing_on_standard_output(launched: Path, content: Any) -> None:
    current = launched / "current"
    if content is None:
        current.unlink()
    else:
        current.write_text(content)
    done = _launch(launched)
    assert done.returncode == 2 and done.stdout == ""
    assert done.stderr.startswith("applemusic-mcp-secure: ")


# -- tools --------------------------------------------------------------------------------


def _staging(repo: Repo, tmp_path: Path) -> Path:
    """The staged files, with content that matches the pins."""
    folder = tmp_path / "staged"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo("uv/uv")
        member.size = 2
        archive.addfile(member, io.BytesIO(b"uv"))
    for relative, pin in il.staged_files(repo.pins):
        data = buffer.getvalue() if pin is repo.pins["uv"] else pin["name"].encode()
        pin["sha256"] = hashlib.sha256(data).hexdigest()
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


class Uv:
    """Answers the calls of ``uv`` and keeps them."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.installed = [{"name": "One", "version": "1.0"}]

    def __call__(self, command: list[str], env: dict[str, str], **options: Any) -> str:
        assert "PYTHONPATH" not in env and "UV_INDEX_URL" not in env
        self.calls.append(command)
        if "install" in command and "--mirror" in command:
            home = Path(env["UV_PYTHON_INSTALL_DIR"]) / "cpython-3.12.13-x" / "bin"
            home.mkdir(parents=True)
            (home / "python3.12").write_text("")
        if "list" in command:
            return json.dumps(self.installed)
        return ""


def test_the_tools_work_offline_from_checked_copies(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, uv = _staging(repo, tmp_path), Uv()
    monkeypatch.setattr(il, "run", uv)
    monkeypatch.setenv("PYTHONPATH", "/evil")
    monkeypatch.setenv("UV_INDEX_URL", "https://evil.example")
    work = tmp_path / "work"
    work.mkdir()
    release = types.SimpleNamespace(pins=repo.pins, project=b"p", lock=b"l")
    tools = il.Tools(work, release, folder)
    python = tools.install_python(tmp_path / "pythons")
    tools.make_environment(python, tmp_path / "venv")
    assert all("--offline" in call and "--no-config" in call for call in uv.calls)
    (install,) = [call for call in uv.calls if "--require-hashes" in call]
    assert {"--no-index", "--no-deps", ":all:"} <= set(install)
    # From the private copy: the staging folder can change after the check.
    assert str(work / "runtime-wheels") in install and str(folder) not in str(uv.calls)

    uv.installed.append({"name": "two", "version": "2"})
    again = tmp_path / "again"
    again.mkdir()
    with pytest.raises(il.InstallError, match="two==2"):
        il.Tools(again, release, folder).make_environment(python, tmp_path / "venv")


def test_a_staged_file_that_is_not_the_pinned_one_is_refused(repo: Repo, tmp_path: Path) -> None:
    folder = _staging(repo, tmp_path)
    release = types.SimpleNamespace(pins=repo.pins)
    for number, (relative, _) in enumerate(il.staged_files(repo.pins)):
        path = folder / relative
        good = path.read_bytes()
        for bad in (good + b"x", None):
            path.unlink()
            if bad is not None:
                path.write_bytes(bad)
            work = tmp_path / f"work{number}{bad is None}"
            work.mkdir()
            with pytest.raises(il.InstallError, match="pinned|Run stage"):
                il.Tools(work, release, folder)
        path.write_bytes(good)


def test_stage_downloads_only_what_is_missing_and_keeps_nothing_wrong(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _staging(repo, tmp_path)
    release = types.SimpleNamespace(pins=repo.pins)
    by_url = {pin["url"]: source / relative for relative, pin in il.staged_files(repo.pins)}
    calls: list[list[str]] = []
    broken = [True]

    def curl(command: list[str], env: dict[str, str]) -> str:
        assert command[0] == "/usr/bin/curl" and command[1] == "--disable"
        calls.append(command)
        data = by_url[command[-1]].read_bytes()
        Path(command[command.index("--output") + 1]).write_bytes(b"x" if broken[0] else data)
        return ""

    monkeypatch.setattr(il, "run", curl)
    target = tmp_path / "target"
    with pytest.raises(il.InstallError, match="not the pinned file"):
        il.stage(release, target)
    assert [path for path in target.rglob("*") if path.is_file()] == []
    broken[0] = False
    calls.clear()
    il.stage(release, target)
    assert len(calls) == 3
    il.stage(release, target)
    assert len(calls) == 3
    (target / "uv.tar.gz").write_text("changed")
    with pytest.raises(il.InstallError):
        il.stage(release, target)


@pytest.mark.parametrize("leftover", [False, True])
@pytest.mark.parametrize(
    "content, message", [(None, "uv.tar.gz was not downloaded"), (b"x", "not the pinned file")]
)
def test_stage_tells_a_missing_download_from_a_wrong_one(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: Any,
    message: str,
    leftover: bool,
) -> None:
    good = (_staging(repo, tmp_path) / "uv.tar.gz").read_bytes()
    target = tmp_path / "target"
    if leftover:  # it must not count as the new download, not even with the right content
        target.mkdir(mode=0o700)
        (target / "uv.tar.gz.part").write_bytes(good)

    def curl(command: list[str], env: dict[str, str]) -> str:
        if content is not None:
            Path(command[command.index("--output") + 1]).write_bytes(content)
        return ""  # exit code 0 in both cases

    monkeypatch.setattr(il, "run", curl)
    with pytest.raises(il.InstallError, match=message):
        il.stage(types.SimpleNamespace(pins=repo.pins), target)
    assert [path for path in target.rglob("*") if path.is_file()] == []


def test_a_wrong_download_is_reported_even_if_it_cannot_be_removed(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _staging(repo, tmp_path)
    target = tmp_path / "target"

    def curl(command: list[str], env: dict[str, str]) -> str:
        Path(command[command.index("--output") + 1]).write_bytes(b"x")
        target.chmod(0o500)
        return ""

    monkeypatch.setattr(il, "run", curl)
    try:
        with pytest.raises(il.InstallError, match="not the pinned file"):
            il.stage(types.SimpleNamespace(pins=repo.pins), target)
    finally:
        target.chmod(0o700)
    assert not (target / "uv.tar.gz").exists()


def test_a_tool_that_fails_shows_why(tmp_path: Path) -> None:
    assert il.run(["/bin/echo", "x"], {}) == "x\n"
    with pytest.raises(il.InstallError, match="reason"):
        il.run(["/bin/sh", "-c", "echo reason >&2; exit 3"], {})
    with pytest.raises(il.InstallError, match="did not run"):
        il.run([str(tmp_path / "missing")], {})


@pytest.mark.parametrize(
    "report, mode, good",
    [
        ("Identifier={id}\nCodeDirectory v=1 flags=0x2(adhoc) hashes=1", "adhoc", True),
        ("Identifier={id}\nCodeDirectory v=1 flags=0x10002(adhoc,runtime) x", "runtime", True),
        ("Identifier={id}\nCodeDirectory v=1 flags=0x2(adhoc) x", "runtime", False),
        ("Identifier={id}\nCodeDirectory v=1 flags=0x10002(adhoc,runtime) x", "adhoc", False),
        ("Identifier={id}.other\nCodeDirectory v=1 flags=0x2(adhoc) x", "adhoc", False),
        ("", "adhoc", False),
    ],
)
def test_the_signature_must_be_the_one_of_the_project(
    monkeypatch: pytest.MonkeyPatch, report: str, mode: str, good: bool
) -> None:
    commands: list[Any] = []
    monkeypatch.setattr(il, "run", lambda command, env: commands.append(command))
    shown = types.SimpleNamespace(stderr=report.format(id=il.IDENTIFIER))
    monkeypatch.setattr(il.subprocess, "run", lambda *a, **k: shown)
    il.sign(Path("p"), mode)
    assert ("runtime" in commands[0]) == (mode == "runtime")
    if good:
        il.check_signature(Path("p"), mode)
    else:
        with pytest.raises(il.InstallError):
            il.check_signature(Path("p"), mode)


# -- the start of a new version ------------------------------------------------------------

SERVER = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        result = {"serverInfo": {"name": NAME, "version": "1.30.0"}}
    elif message["method"] == "tools/list":
        result = {"tools": [1]}
    else:
        continue
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
"""


@pytest.mark.parametrize(
    "code, good",
    [
        (f"NAME = 'io.github.istefox/applemusic-mcp-secure'\n{SERVER}", True),
        (f"NAME = 'other'\n{SERVER}", False),
        ("print('hello')", False),
        ("", False),
    ],
)
def test_a_server_must_say_who_it_is(tmp_path: Path, code: str, good: bool) -> None:
    arguments = ([sys.executable, "-c", code], {}, {"cwd": tmp_path})
    if good:
        il._check_protocol(*arguments)
    else:
        with pytest.raises(il.InstallError):
            il._check_protocol(*arguments)


def test_a_new_version_is_started_before_it_becomes_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = types.SimpleNamespace(version="1.2.3", commit="a" * 40)
    answers = {"-c": str(tmp_path / "x.py"), "-m": f"Version: 1.2.3\nCommit: {'a' * 40}\n"}

    def run(command: list[str], env: dict[str, str], **options: Any) -> str:
        assert command[1:3] == ["-I", "-B"] and options["pass_fds"] == (7,)
        assert env[il.LOCK_FD_VARIABLE] == "7"
        return answers[command[3]]

    monkeypatch.setattr(il, "run", run)
    monkeypatch.setattr(il, "_check_protocol", lambda *a: None)
    il.check_launch(tmp_path, tmp_path, release, 7)
    answers["-m"] = "Version: 1.2.3\n"
    with pytest.raises(il.InstallError, match="does not report"):
        il.check_launch(tmp_path, tmp_path, release, 7)
    answers["-c"] = "/elsewhere/x.py"
    with pytest.raises(il.InstallError, match="somewhere else"):
        il.check_launch(tmp_path, tmp_path, release, 7)


# -- command line ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "system, machine, version, good",
    [
        ("Darwin", "arm64", "27.3", True),
        ("Darwin", "arm64", "28.0", True),
        ("Darwin", "arm64", "26.4", False),
        ("Darwin", "x86_64", "27.3", False),
        ("Linux", "arm64", "", False),
    ],
)
def test_only_the_tried_system_is_accepted(
    monkeypatch: pytest.MonkeyPatch, system: str, machine: str, version: str, good: bool
) -> None:
    monkeypatch.setattr(il.platform, "system", lambda: system)
    monkeypatch.setattr(il.platform, "machine", lambda: machine)
    monkeypatch.setattr(il.platform, "mac_ver", lambda: (version, ("", "", ""), machine))
    monkeypatch.setattr(il.os, "geteuid", lambda: 501)
    pins = {"target": {"system": "Darwin", "machine": "arm64", "macos": 27}}
    if good:
        il.check_target(pins)
        monkeypatch.setattr(il.os, "geteuid", lambda: 0)
    with pytest.raises(il.InstallError):
        il.check_target(pins)


def _script(repo: Repo, *arguments: str, isolated: bool = True) -> Any:
    script = str(repo.path / "scripts" / "install_local.py")
    return subprocess.run(
        [sys.executable, *(["-I"] if isolated else []), script, *arguments],
        capture_output=True,
        text=True,
    )


def test_build_runs_from_the_command_line(repo: Repo, tmp_path: Path) -> None:
    commit = repo.commit()
    output = tmp_path / "out"
    done = _script(repo, "build", "--commit", commit, "--output", str(output))
    assert done.returncode == 0, done.stderr
    assert len(list(output.iterdir())) == 2
    refused = _script(
        repo, "build", "--commit", commit, "--output", str(tmp_path / "b"), isolated=False
    )
    assert refused.returncode == 1 and "python3 -I" in refused.stderr
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize("command", ["install", "update"])
def test_an_installation_says_that_it_is_offline(repo: Repo, command: str) -> None:
    done = _script(repo, command, "--commit", "0" * 40, "--input", "x")
    assert done.returncode == 2 and "--offline" in done.stderr


def test_the_default_place_ignores_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/evil")
    place = il.default_root()
    assert place.name == il.NAME and "evil" not in str(place)
