#!/usr/bin/env python3
"""Install one reviewed commit of this fork for the current user of a Mac.

    python3 -I scripts/install_local.py stage   --commit SHA --output DIR   (online, once)
    python3 -I scripts/install_local.py install --offline --commit SHA --input DIR
    python3 -I scripts/install_local.py verify  --commit SHA
    python3 -I scripts/install_local.py update  --offline --commit SHA --input DIR
    python3 -I scripts/install_local.py build   --commit SHA --output DIR

docs/local-install.md has the whole procedure. What the script relies on:

* The trust starts at a full commit hash that somebody reviewed. Every Git object is read
  by its hash and hashed again here. Nothing comes from the working tree.
* Tools, Python and packages are pinned by SHA-256 in ``local-install.json`` of that commit.
* Each installation is built in a folder of its own and never changed afterwards. The file
  ``current`` names the active one and changes last, so a failure leaves the old one active.
* The Python is a private copy with the project's own signature, which macOS ties the
  stored credentials to. Another Python version takes over through ``update``.

Standard library only. This process never sees a credential.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import pwd
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import types
import zipfile
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence
from urllib.parse import urlsplit

import fcntl

NAME = "applemusic-mcp-secure"
SERVER_NAME = f"io.github.istefox/{NAME}"
IDENTIFIER = f"io.github.istefox.{NAME}.python"
PACKAGE = "applemusic_mcp"
SOURCE = f"src/{PACKAGE}/"

# The same names are in src/applemusic_mcp/provenance.py (a test compares them).
RECEIPT_NAME = f"{NAME}.json"
RECEIPT_SCHEMA = 1
LOCK_NAME = "lock"
CURRENT_NAME = "current"
RECOVERY_NAME = "recovery-required.json"
LOCK_FD_VARIABLE = "APPLEMUSIC_MCP_INSTALL_LOCK_FD"

GIT = "/usr/bin/git"
CODESIGN = "/usr/bin/codesign"
CURL = "/usr/bin/curl"

_MAX_DOWNLOAD = 100 * 1024 * 1024
_FREE_SPACE = 1024 * 1024 * 1024
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # the earliest a ZIP can hold
_SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")
_GENERATION = re.compile(r"[0-9a-f]{12}-[0-9a-f]{8}")
_RUNTIME = re.compile(r"cpython-3\.\d+\.\d+-(adhoc|runtime)-[0-9a-f]{8}")

DOCS = "See docs/local-install.md."


class InstallError(Exception):
    """The command stopped. What was active before is still active."""


class CleanupIncomplete(InstallError):
    """The new version is active, and something old could not be removed."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- the reviewed commit ----------------------------------------------------------------


class Commit:
    """The files of one commit, read from the Git database and checked against its hash.

    Args:
        repository: The checkout to read from.
        commit: The full hash, in lower case.

    Raises:
        InstallError: It is not a full hash, or the repository has no such commit.
    """

    def __init__(self, repository: Path, commit: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise InstallError("Give the full commit hash: 40 characters, in lower case.")
        self.repository = repository
        self.commit = commit
        head = self._object(commit, "commit").split(b"\n", 1)[0]
        match = re.fullmatch(rb"tree ([0-9a-f]{40})", head)
        if match is None:
            raise InstallError("The commit cannot be read.")
        # path -> (Git mode, object hash)
        self.entries: dict[str, tuple[str, str]] = dict(self._walk(match[1].decode(), ""))

    def _object(self, oid: str, kind: str) -> bytes:
        """Return a Git object, after checking that its content has this very hash."""
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/var/empty",
            # Git can be told to answer with another object, or to fetch a missing one.
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        run = subprocess.run(
            [GIT, "-C", str(self.repository), "cat-file", kind, oid],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
        )
        content = run.stdout
        header = f"{kind} {len(content)}\0".encode()
        # Git names objects by SHA-1. It is the name that was reviewed, not a choice.
        name = hashlib.sha1(header + content, usedforsecurity=False).hexdigest()
        if run.returncode != 0 or name != oid:
            raise InstallError(f"Git has no intact {kind} {oid}. Check the hash and fetch again.")
        return content

    def _walk(self, tree: str, prefix: str) -> Iterator[tuple[str, tuple[str, str]]]:
        data = self._object(tree, "tree")
        while data:
            head, data = data.split(b"\0", 1)
            oid, data = data[:20].hex(), data[20:]
            mode, raw_name = head.split(b" ", 1)
            path = prefix + raw_name.decode("utf-8", "surrogateescape")
            if mode == b"40000":
                yield from self._walk(oid, path + "/")
            else:
                yield path, (mode.decode(), oid)

    def read(self, path: str) -> bytes:
        """Return a regular file of the commit.

        Raises:
            InstallError: It is missing, or a link or a submodule.
        """
        mode, oid = self.entries.get(path, ("", ""))
        if mode not in ("100644", "100755"):
            raise InstallError(f"The commit has no regular file {path}.")
        return self._object(oid, "blob")


@dataclass(frozen=True)
class Release:
    """Everything the commit says about an installation.

    Attributes:
        commit: The full hash.
        version: The version of the package.
        pins: The content of ``local-install.json``.
        files: What gets installed, by path in the archive.
        lock: ``uv.lock``.
        project: ``pyproject.toml``.
        launcher: The template of the launcher.
        handover: The module that moves the credentials.
        archive: ``files`` as a ZIP.
    """

    commit: str
    version: str
    pins: dict[str, Any]
    files: dict[str, bytes]
    lock: bytes
    project: bytes
    launcher: bytes
    handover: bytes
    archive: bytes

    def manifest(self) -> dict[str, Any]:
        """Describe the archive, for a comparison with another build or with Git."""
        return {
            "schema": 1,
            "name": NAME,
            "version": self.version,
            "commit": self.commit,
            "archive_sha256": sha256(self.archive),
            "lock_sha256": sha256(self.lock),
            "files": [
                {"path": path, "mode": "0644", "size": len(data), "sha256": sha256(data)}
                for path, data in sorted(self.files.items())
            ],
        }


def check_names(names: Sequence[str]) -> None:
    """Refuse names that could leave the folder or meet on a Mac disk.

    Raises:
        InstallError: A name is absolute, has a special part, or exists twice. Upper and
            lower case count as the same, as they do on the default file system.
    """
    seen = set()
    for name in names:
        parts = name.split("/")
        if not all(_SAFE_NAME.fullmatch(part) for part in parts):
            raise InstallError(f"The file name {name!r} is not allowed.")
        if name.casefold() in seen:
            raise InstallError(f"The file name {name!r} exists twice.")
        seen.add(name.casefold())


def make_archive(files: Mapping[str, bytes]) -> bytes:
    """Pack files so that equal content always gives equal bytes."""
    check_names(list(files))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, _ZIP_TIME)
            info.create_system = 3  # Unix, whatever system this runs on
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, files[name])
    return buffer.getvalue()


def load_release(repository: Path, commit: str) -> Release:
    """Read and check everything an installation takes from the commit.

    Raises:
        InstallError: The commit does not match its own list of files, or a pin is not
            the one in ``uv.lock``.
    """
    source = Commit(repository, commit)
    try:
        pins = json.loads(source.read("scripts/local-install.json"))
        listed = list(pins["files"])
        if pins["schema"] != 1 or pins["signing"] not in ("adhoc", "runtime"):
            raise ValueError
        for pin in (pins["uv"], pins["python"], *pins["wheels"]):
            check_pin(pin)
    except (ValueError, KeyError, TypeError):
        raise InstallError("scripts/local-install.json of this commit is not valid.") from None

    present = [path for path in source.entries if path.startswith(SOURCE)]
    if sorted(listed) != sorted(present):
        odd = ", ".join(sorted(set(listed) ^ set(present))) or "a repeated name"
        raise InstallError(f"The list of reviewed files does not match the commit: {odd}.")
    if any(not path.endswith(".py") for path in listed):
        raise InstallError("The list of reviewed files names something that is not Python.")
    files = {path[len("src/") :]: source.read(path) for path in listed}
    files["LICENSE"] = source.read("LICENSE")

    lock = source.read("uv.lock")
    locked = set(re.findall(r'url = "([^"]+)", hash = "sha256:([0-9a-f]{64})"', lock.decode()))
    for wheel in pins["wheels"]:
        if (wheel["url"], wheel["sha256"]) not in locked:
            raise InstallError(f"The pin of {wheel['name']} is not in uv.lock.")

    init = files[f"{PACKAGE}/__init__.py"].decode()
    found = re.findall(r'^__version__ = "([0-9.]+)"$', init, re.M)
    if len(found) != 1:
        raise InstallError("The version of this commit cannot be read.")
    return Release(
        commit=commit,
        version=found[0],
        pins=pins,
        files=files,
        lock=lock,
        project=source.read("pyproject.toml"),
        launcher=source.read("scripts/launch-local.sh"),
        handover=files[f"{PACKAGE}/_handover.py"],
        archive=make_archive(files),
    )


def check_pin(pin: Mapping[str, Any]) -> None:
    """Raise ValueError unless a pin has a plain name, an https address and a SHA-256."""
    parts = pin_path(pin).split("/")
    if not all(_SAFE_NAME.fullmatch(part) for part in parts):
        raise ValueError
    if urlsplit(pin["url"]).scheme != "https" or not re.fullmatch(r"[0-9a-f]{64}", pin["sha256"]):
        raise ValueError
    if not re.fullmatch(r"[0-9][0-9a-z.]*", pin["version"]):
        raise ValueError


def pin_path(pin: Mapping[str, Any]) -> str:
    """Where a pinned file is in the staging folder, relative to the folder of its kind."""
    return str(pin.get("file") or urlsplit(pin["url"]).path.rsplit("/", 1)[-1])


def staged_files(pins: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """Return every file of the staging folder, with its pin."""
    return [
        (pin_path(pins["uv"]), pins["uv"]),
        ("python-mirror/" + pin_path(pins["python"]), pins["python"]),
        *(("runtime-wheels/" + pin_path(wheel), wheel) for wheel in pins["wheels"]),
    ]


def check_running_script(repository: Path, commit: str) -> None:
    """Refuse to run a version of this script that is not the one in the commit."""
    path = "scripts/install_local.py"
    if Path(__file__).read_bytes() != Commit(repository, commit).read(path):
        raise InstallError(f"{path} is not the one of this commit. Check the commit out first.")


# -- files --------------------------------------------------------------------------------


def private_folder(path: Path, mode: int = 0o700) -> Path:
    """Create a folder for this user alone, or check that it is one.

    Raises:
        InstallError: It is a link, or somebody else can change it.
    """
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise InstallError(f"The folder {path} is not private to you.")
    return path


def write_file(path: Path, data: bytes, mode: int) -> None:
    """Put a complete file in place, or none. An existing one is replaced in one step."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            os.fchmod(file.fileno(), mode)
            file.flush()
            os.fsync(file.fileno())
        os.rename(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def read_file(path: Path) -> bytes:
    """Read a regular file of this user that nobody else can write.

    Raises:
        InstallError: It is missing, a link, or not private.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise InstallError(f"The installation is damaged: {path.name} is missing. {DOCS}") from None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise InstallError(f"The installation is damaged: {path.name} is not private. {DOCS}")
        return file.read()


def read_record(path: Path) -> dict[str, Any]:
    """Read a JSON object that this script wrote."""
    try:
        record = json.loads(read_file(path))
    except ValueError:
        record = None
    if not isinstance(record, dict) or record.get("schema") != RECEIPT_SCHEMA:
        raise InstallError(f"The installation is damaged: {path.name} is not valid. {DOCS}")
    return record


def to_json(record: Mapping[str, Any]) -> bytes:
    return (json.dumps(record, indent=1, sort_keys=True) + "\n").encode()


def tree_digest(folder: Path, leave_out: Sequence[str] = ()) -> str:
    """Return one hash over the names, modes and contents below a folder.

    Compiled files are left out: Python writes them when it runs.
    """
    lines = []
    for parent, folders, files in os.walk(folder):
        for name in list(folders):
            if (Path(parent) / name).is_symlink():
                files.append(name)
        for name in files:
            path = Path(parent) / name
            relative = path.relative_to(folder).as_posix()
            if relative in leave_out or _is_cache(path):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                lines.append(f"link {relative}\0{os.readlink(path)}")
            elif stat.S_ISREG(info.st_mode):
                mode = stat.S_IMODE(info.st_mode)
                lines.append(f"file {relative}\0{mode:o} {sha256(path.read_bytes())}")
            else:
                raise InstallError(f"The installation is damaged: {relative} is not a file. {DOCS}")
    return sha256("\n".join(sorted(lines)).encode("utf-8", "surrogateescape"))


def _is_cache(path: Path) -> bool:
    return path.parent.name == "__pycache__" and path.suffix == ".pyc" and not path.is_symlink()


# -- tools ----------------------------------------------------------------------------------


def run(command: Sequence[str], env: Mapping[str, str], **options: Any) -> str:
    """Run a tool with a clean environment and return what it printed.

    Raises:
        InstallError: It failed. The text has the end of its error output.
    """
    try:
        done = subprocess.run(
            list(command),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=600,
            **options,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError(f"{Path(command[0]).name} did not run: {error}") from None
    if done.returncode != 0:
        tail = "\n".join(done.stderr.strip().splitlines()[-8:])
        raise InstallError(f"{Path(command[0]).name} failed ({done.returncode}):\n{tail}")
    return done.stdout


def clean_environment() -> dict[str, str]:
    """The whole environment of every process started here: nothing of the caller's."""
    account = pwd.getpwuid(os.geteuid())
    return {
        "HOME": account.pw_dir,
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
    }


class Tools:
    """The programs an installation needs, all from the verified staging folder.

    Args:
        work: A private folder for this run, removed afterwards.
        release: What to install.
        staging: The folder that ``stage`` filled.
    """

    def __init__(self, work: Path, release: Release, staging: Path) -> None:
        self._release = release
        self._work = work
        self._env = {**clean_environment(), "TMPDIR": str(work)}
        self._mirror = work / "python-mirror"
        self._wheels = work / "runtime-wheels"
        for relative, pin in staged_files(release.pins):
            # Checked and copied from the same bytes, so a later change has no effect.
            data = read_staged(staging / relative, pin)
            if pin is release.pins["uv"]:
                self._uv = self._unpack_uv(data)
                continue
            target = work / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def _unpack_uv(self, data: bytes) -> Path:
        name = pin_path(self._release.pins["uv"]).removesuffix(".tar.gz") + "/uv"
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                member = archive.extractfile(name)
                content = member.read() if member is not None else b""
        except (KeyError, tarfile.TarError):
            content = b""
        if not content:
            raise InstallError("The uv archive has no uv.")
        path = self._work / "uv"
        path.write_bytes(content)
        path.chmod(0o500)
        return path

    def _run_uv(self, *arguments: str, **more: str) -> str:
        options = ("--no-config", "--offline", "--no-progress")
        cache = ("--cache-dir", str(self._work / "cache"))  # new, so nothing can be in it
        return run([str(self._uv), *options, *cache, *arguments], {**self._env, **more})

    def install_python(self, folder: Path) -> Path:
        """Unpack the pinned Python into a folder and return its executable."""
        version = self._release.pins["python"]["version"]
        self._run_uv(
            *("python", "install", "--no-bin", "--mirror", self._mirror.as_uri(), version),
            UV_PYTHON_INSTALL_DIR=str(folder),
        )
        minor = version.rsplit(".", 1)[0]
        found = [
            path
            for path in folder.glob(f"cpython-{version}-*/bin/python{minor}")
            if not path.is_symlink() and not path.parents[1].is_symlink()
        ]
        if len(found) != 1:
            raise InstallError("The installed Python cannot be identified.")
        return found[0]

    def make_environment(self, python: Path, venv: Path) -> None:
        """Create an environment with exactly the pinned packages."""
        no_download = "--no-python-downloads"
        self._run_uv(no_download, "venv", "--no-project", "--python", str(python), str(venv))
        project = self._work / "project"
        project.mkdir()
        (project / "pyproject.toml").write_bytes(self._release.project)
        (project / "uv.lock").write_bytes(self._release.lock)
        # uv decides which packages this Mac needs. Every one must be among the pins, or
        # the next step finds no file for it; every pin must be needed, or the final
        # comparison finds one too many.
        locked = self._run_uv(
            *(no_download, "export", "--project", str(project), "--python", str(python)),
            *("--frozen", "--no-emit-project", "--no-dev", "--no-header", "--no-annotate"),
        )
        requirements = self._work / "requirements.txt"
        requirements.write_text(locked)
        target = ("--python", str(venv / "bin" / "python"))
        self._run_uv(
            *(no_download, "pip", "install", *target, "--no-index", "--no-deps"),
            *("--find-links", str(self._wheels), "--only-binary", ":all:", "--require-hashes"),
            *("--link-mode", "copy", "-r", str(requirements)),
        )
        self._run_uv(no_download, "pip", "check", *target)
        listed = json.loads(self._run_uv(no_download, "pip", "list", "--format", "json", *target))
        have = sorted((normal_name(entry["name"]), entry["version"]) for entry in listed)
        want = sorted((normal_name(w["name"]), w["version"]) for w in self._release.pins["wheels"])
        if have != want:
            odd = ", ".join(sorted({"==".join(entry) for entry in set(have) ^ set(want)}))
            raise InstallError(f"The installed packages are not the pinned ones: {odd}.")


def normal_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_staged(path: Path, pin: Mapping[str, Any]) -> bytes:
    """Return a staged file, only if it is the pinned one."""
    try:
        data = path.read_bytes()
    except OSError:
        raise InstallError(f"{path.name} is not in the staging folder. Run stage again.") from None
    if sha256(data) != pin["sha256"]:
        raise InstallError(f"{path.name} is not the pinned file: its SHA-256 is another one.")
    return data


def sign(python: Path, mode: str) -> None:
    """Give a Python the signature of this project. Before any environment uses it."""
    options = ["--options", "runtime"] if mode == "runtime" else []
    run(
        [CODESIGN, "--force", "--sign", "-", "--identifier", IDENTIFIER, *options, str(python)],
        clean_environment(),
    )


def check_signature(python: Path, mode: str) -> None:
    """Raise unless a Python carries the intact signature of this project."""
    env = clean_environment()
    run([CODESIGN, "--verify", "--strict", str(python)], env)
    shown = subprocess.run(
        [CODESIGN, "-dv", "--verbose=4", str(python)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
    ).stderr  # where codesign writes this report
    flags = re.search(r"^CodeDirectory .*flags=0x[0-9a-f]+\(([a-z,-]*)\)", shown, re.M)
    hardened = flags is not None and "runtime" in flags[1].split(",")
    if f"Identifier={IDENTIFIER}" not in shown.splitlines() or hardened != (mode == "runtime"):
        raise InstallError("The Python does not carry the signature of this project.")


_IMPORTS = (
    "import ssl, sqlite3, Quartz, cryptography.hazmat.bindings._rust, pydantic_core, "
    "keyring.backends.macOS, applemusic_mcp; print(applemusic_mcp.__file__)"
)


def check_launch(venv: Path, folder: Path, release: Release, lock: int) -> None:
    """Start a new installation the way a client does, before it becomes the active one.

    Args:
        venv: Its environment.
        folder: The empty working directory.
        release: What it must say about itself.
        lock: The open lock of the installation, which the server accepts from here.
    """
    python = [str(venv / "bin" / "python"), "-I", "-B"]
    env = {**clean_environment(), LOCK_FD_VARIABLE: str(lock)}
    options: dict[str, Any] = {"cwd": folder, "pass_fds": (lock,)}
    imported = run([*python, "-c", _IMPORTS], env, **options).strip()
    if not Path(imported).is_relative_to(venv):
        raise InstallError("The new installation loads its code from somewhere else.")
    status = run([*python, "-m", PACKAGE, "status"], env, **options).splitlines()
    for line in (f"Version: {release.version}", f"Commit: {release.commit}"):
        if line not in status:
            raise InstallError("The new installation does not report its version and commit.")
    _check_protocol([*python, "-m", PACKAGE, "serve", "--level", "music"], env, options)


def _check_protocol(
    command: Sequence[str], env: Mapping[str, str], options: Mapping[str, Any]
) -> None:
    hello = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "install", "version": "1"},
    }
    server = subprocess.Popen(
        list(command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=dict(env),
        **options,
    )
    assert server.stdin is not None and server.stdout is not None
    timer = threading.Timer(60, server.kill)  # a silent server would block the reads below
    timer.start()
    try:

        def tell(method: str, params: Mapping[str, Any], number: Optional[int] = None) -> None:
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if number is not None:
                message["id"] = number
            server.stdin.write(json.dumps(message).encode() + b"\n")
            server.stdin.flush()

        def answer(number: int) -> Any:
            while True:
                message = json.loads(server.stdout.readline())  # empty at the end: ValueError
                if message.get("id") == number:
                    return message["result"]

        tell("initialize", hello, 1)
        info = answer(1)["serverInfo"]
        tell("notifications/initialized", {})
        tell("tools/list", {}, 2)
        tools = answer(2)["tools"]
    except (OSError, ValueError, KeyError, TypeError):
        raise InstallError("The new server does not answer.") from None
    finally:
        timer.cancel()
        server.kill()
        server.wait()
        server.stdin.close()
        server.stdout.close()
    # Its version is not compared: with mcp 1.x that field is the version of the library.
    # `status` has already given the version and the commit.
    if info.get("name") != SERVER_NAME or not tools:
        raise InstallError("The new server does not identify itself as this fork.")


# -- installation ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Generation:
    """One built installation.

    Attributes:
        path: Its folder.
        receipt: What is known about it.
        runtime: The folder of its Python.
        record: What is known about its Python.
    """

    path: Path
    receipt: dict[str, Any]
    runtime: Path
    record: dict[str, Any]

    @property
    def venv(self) -> Path:
        return self.path / "venv"

    @property
    def python(self) -> Path:
        return self.runtime / "python" / str(self.record["executable"])


class Installation:
    """The folder with every installed version of one user.

    Args:
        root: The folder. Its parent must exist.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.generations = root / "generations"
        self.runtimes = root / "runtimes"
        self.run = root / "run"
        self.launcher = root / NAME

    # -- state --

    def prepare(self) -> None:
        """Create the folders, or check them."""
        for folder in (self.root, self.generations, self.runtimes):
            private_folder(folder)
        private_folder(self.run, 0o500)
        if any(self.run.iterdir()):
            raise InstallError(f"The folder {self.run} must be empty.")

    @contextmanager
    def lock(self, *, exclusive: bool) -> Iterator[int]:
        """Keep servers and other installs out, or only installs.

        Yields:
            The descriptor that holds the lock.
        """
        flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if exclusive else 0)
        try:
            fd = os.open(self.root / LOCK_NAME, flags, 0o600)
        except OSError:
            raise InstallError(f"Nothing is installed here. {DOCS}") from None
        try:
            kind = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            try:
                fcntl.flock(fd, kind | fcntl.LOCK_NB)
            except OSError:
                raise InstallError(
                    "The server is running, or another install is. Quit every client that "
                    "uses it, then try again."
                    if exclusive
                    else "The installation is being changed. Try again when that has ended."
                ) from None
            yield fd
        finally:
            os.close(fd)

    def refuse_if_uncertain(self) -> None:
        """Raise if an update stopped while it was moving the credentials."""
        if os.path.lexists(self.root / RECOVERY_NAME):
            raise InstallError(
                "An update stopped while it was moving the credentials. Nothing is changed "
                f"until that is settled. Follow the recovery steps. {DOCS}"
            )

    def current(self) -> Optional[Generation]:
        """Return the active generation, None if there is none."""
        if not os.path.lexists(self.root / CURRENT_NAME):
            return None
        return self.load(read_file(self.root / CURRENT_NAME).decode("ascii", "replace").strip())

    def may_select(self, names: Sequence[str]) -> bool:
        """Whether one of these generations is active, or that can't be ruled out."""
        path = self.root / CURRENT_NAME
        try:
            return read_file(path).decode("ascii", "replace").strip() in names
        except (InstallError, OSError):
            return os.path.lexists(path)

    def load(self, name: str) -> Generation:
        """Read the receipts of a generation, without checking its files."""
        if not _GENERATION.fullmatch(name):
            raise InstallError(f"The installation is damaged: {CURRENT_NAME} is not valid. {DOCS}")
        path = private_folder(self.generations / name)
        receipt = read_record(path / "venv" / RECEIPT_NAME)
        runtime_name = str(receipt.get("runtime"))
        if not _RUNTIME.fullmatch(runtime_name):
            raise InstallError(f"The installation is damaged: its Python is unknown. {DOCS}")
        runtime = private_folder(self.runtimes / runtime_name)
        return Generation(path, receipt, runtime, read_record(runtime / "runtime.json"))

    def check(self, generation: Generation) -> None:
        """Compare every file with what the receipts say, and check the signature.

        Raises:
            InstallError: Something changed since the installation.
        """
        damaged = f"The installation is damaged: %s changed after the installation. {DOCS}"
        record, receipt = generation.record, generation.receipt
        if tree_digest(generation.runtime / "python") != record.get("digest"):
            raise InstallError(damaged % "its Python")
        if tree_digest(generation.venv, (RECEIPT_NAME,)) != receipt.get("digest"):
            raise InstallError(damaged % "a file")
        if (generation.venv / "bin" / "python").resolve() != generation.python.resolve():
            raise InstallError(damaged % "the link to its Python")
        check_signature(generation.python, str(record.get("signing")))

    def compare(self, generation: Generation, release: Release) -> None:
        """Compare an installation with a commit, file by file.

        Raises:
            InstallError: They differ.
        """
        if generation.receipt.get("commit") != release.commit:
            raise InstallError(f"The installed commit is {generation.receipt.get('commit')}.")
        if generation.receipt.get("manifest") != release.manifest():
            raise InstallError("The receipt does not describe this commit.")
        compare_files(generation.venv, release)

    # -- building --

    def build_runtime(self, release: Release, tools: Tools) -> Path:
        """Install and sign the pinned Python in a new folder."""
        pin, mode = release.pins["python"], release.pins["signing"]
        name = f"cpython-{pin['version']}-{mode}-{secrets.token_hex(4)}"
        runtime = private_folder(self.runtimes / name)
        try:
            python = tools.install_python(runtime / "python")
            sign(python, mode)
            check_signature(python, mode)
            record = {
                "schema": RECEIPT_SCHEMA,
                "version": pin["version"],
                "archive_sha256": pin["sha256"],
                "signing": mode,
                "executable": python.relative_to(runtime / "python").as_posix(),
                "digest": tree_digest(runtime / "python"),
            }
            # Last: a folder without it was never finished.
            write_file(runtime / "runtime.json", to_json(record), 0o400)
        except BaseException:
            shutil.rmtree(runtime)
            raise
        return runtime

    def build_generation(self, release: Release, runtime: Path, tools: Tools) -> Generation:
        """Build the environment and put the reviewed files into it."""
        record = read_record(runtime / "runtime.json")
        python = runtime / "python" / str(record["executable"])
        path = private_folder(
            self.generations / f"{release.commit[:12]}-{secrets.token_hex(4)}"
        )
        try:
            venv = path / "venv"
            tools.make_environment(python, venv)
            place_files(venv, release)
            compare_files(venv, release)
            receipt = {
                "schema": RECEIPT_SCHEMA,
                "commit": release.commit,
                "version": release.version,
                "runtime": runtime.name,
                "manifest": release.manifest(),
                "packages": {wheel["name"]: wheel["version"] for wheel in release.pins["wheels"]},
                "digest": tree_digest(venv, (RECEIPT_NAME,)),
            }
            write_file(venv / RECEIPT_NAME, to_json(receipt), 0o400)
            generation = self.load(path.name)
            self.check(generation)
        except BaseException:
            shutil.rmtree(path)
            raise
        return generation

    def activate(self, name: str) -> None:
        """Make a generation the one that the launcher starts."""
        write_file(self.root / CURRENT_NAME, name.encode() + b"\n", 0o600)

    def place_launcher(self, release: Release) -> None:
        """Write the launcher with the absolute path of this installation."""
        text = release.launcher.replace(b"@ROOT@", shlex.quote(str(self.root)).encode())
        write_file(self.launcher, text, 0o500)

    # -- removing --

    def prune(self, active: Generation, previous: Optional[Generation]) -> list[str]:
        """Remove what no longer has a use, and leftovers of failed runs.

        The version before stays if it has the same Python: going back to it is safe.
        A version with another Python could not use the credentials any more.

        Returns:
            The names of what could not be removed.
        """
        keep = {active.path.name}
        if previous is not None and previous.runtime == active.runtime:
            keep.add(previous.path.name)
        failed = []
        for folder, pattern, kept in (
            (self.generations, _GENERATION, keep),
            (self.runtimes, _RUNTIME, {active.runtime.name}),
        ):
            for path in folder.iterdir():
                # Only folders that this script made: it alone uses these names here.
                if not pattern.fullmatch(path.name) or path.name in kept:
                    continue
                try:
                    shutil.rmtree(path)
                except OSError:
                    failed.append(str(path))
        return failed


def place_files(venv: Path, release: Release) -> None:
    """Copy the reviewed files out of the archive, next to the packages.

    Raises:
        InstallError: A package has files where the application goes, or code that runs
            at every start.
    """
    site = site_packages(venv)
    # uv puts its own one there. Any other would run code before the application.
    startup = {path.name for path in site.glob("*.pth")} - {"_virtualenv.pth"}
    if startup or os.path.lexists(site / PACKAGE):
        raise InstallError("A package brings files that do not belong there.")
    with zipfile.ZipFile(io.BytesIO(release.archive)) as archive:
        check_names(archive.namelist())
        for name in archive.namelist():
            target = (venv if name == "LICENSE" else site) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as file:
                file.write(archive.read(name))


def compare_files(venv: Path, release: Release) -> None:
    """Compare the installed application with the commit: the same files, no other.

    Raises:
        InstallError: They differ.
    """
    package = site_packages(venv) / PACKAGE
    if package.is_symlink():
        raise InstallError(f"The installed application is a link. {DOCS}")
    have = {"LICENSE": venv / "LICENSE"}
    for path in package.rglob("*"):
        if _is_cache(path) or (path.is_dir() and not path.is_symlink()):
            continue
        have[f"{PACKAGE}/{path.relative_to(package).as_posix()}"] = path
    if set(have) != set(release.files):
        odd = ", ".join(sorted(set(have) ^ set(release.files)))
        raise InstallError(f"The installed files are not the ones of the commit: {odd}.")
    for name, path in have.items():
        if read_file(path) != release.files[name]:
            raise InstallError(f"The installed file {name} is not the one of the commit.")


def site_packages(venv: Path) -> Path:
    found = list(venv.glob("lib/python3.*/site-packages"))
    if len(found) != 1:
        raise InstallError("The Python environment has an unexpected layout.")
    return found[0]


def load_handover(release: Release) -> types.ModuleType:
    """Load the hand-over module of the commit from its verified bytes."""
    module = types.ModuleType("applemusic_mcp_handover")
    exec(compile(release.handover, "_handover.py", "exec"), module.__dict__)
    return module


def _tell(text: str) -> None:
    # The output can close at any time. That is no reason to stop or undo a change.
    try:
        print(text)
    except OSError:
        pass


def install(
    installation: Installation,
    release: Release,
    staging: Path,
    *,
    update: bool,
    say: Callable[[str], None] = _tell,
) -> None:
    """Build a version and make it the active one.

    Args:
        installation: Where.
        release: What.
        staging: The folder that ``stage`` filled.
        update: Whether another Python may take over the stored credentials.
        say: Shows a line to the user.

    Raises:
        InstallError: It failed and the version from before is still active.
        CleanupIncomplete: The new version is active.
        BaseException: Whatever ``say`` raises, or Ctrl-C. The active version, old or new,
            is complete.
    """
    installation.prepare()
    with installation.lock(exclusive=True) as lock:
        installation.refuse_if_uncertain()
        previous = installation.current()
        if previous is None and update:
            raise InstallError("There is no installation to update. Use install.")
        if shutil.disk_usage(installation.root).free < _FREE_SPACE:
            raise InstallError("There is less than 1 GB of free space.")
        same_python = False
        if previous is not None:
            say("Checking the active version.")
            installation.check(previous)
            pins = release.pins
            wanted = (pins["python"]["sha256"], pins["signing"])
            record = previous.record
            same_python = (record.get("archive_sha256"), record.get("signing")) == wanted
            if not same_python and not update:
                raise InstallError(
                    "This version comes with another Python, which has to take over the "
                    "stored credentials. Use update."
                )
        work = private_folder(installation.root / f"work-{secrets.token_hex(4)}")
        built: list[Path] = []
        try:
            say("Checking the staged files.")
            tools = Tools(work, release, staging)
            if previous is not None and same_python:
                runtime = previous.runtime
            else:
                say(f"Installing Python {release.pins['python']['version']}.")
                runtime = installation.build_runtime(release, tools)
                built.append(runtime)
            say("Building the new version.")
            new = installation.build_generation(release, runtime, tools)
            built.append(new.path)

            old_launcher = read_file(installation.launcher) if previous is not None else b""

            def switch_back() -> None:
                if previous is None:
                    (installation.root / CURRENT_NAME).unlink(missing_ok=True)
                    installation.launcher.unlink(missing_ok=True)
                else:
                    installation.activate(previous.path.name)
                    write_file(installation.launcher, old_launcher, 0o500)

            def switch() -> None:
                check_launch(new.venv, installation.run, release, lock)
                try:
                    installation.place_launcher(release)
                    installation.activate(new.path.name)
                except BaseException:
                    switch_back()
                    raise

            if previous is None or same_python:
                switch()
            else:
                _hand_over(installation, release, previous, new, switch, switch_back, say)
        except BaseException:
            # Only what is certainly not in use goes. The error can also come after the
            # switch: ``current`` decides, not how far this function got. After an
            # uncertain hand-over both versions must stay.
            uncertain = os.path.lexists(installation.root / RECOVERY_NAME)
            if not uncertain and not installation.may_select([path.name for path in built]):
                for path in reversed(built):
                    shutil.rmtree(path, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        failed = installation.prune(new, previous)
    say(f"Installed {release.version} from commit {release.commit}.")
    say(f"Launcher: {installation.launcher}")
    if failed:
        raise CleanupIncomplete(
            "The new version is active, and these old folders are still there. Remove them "
            "by hand:\n" + "\n".join(failed)
        )


def _hand_over(
    installation: Installation,
    release: Release,
    previous: Generation,
    new: Generation,
    switch: Callable[[], None],
    switch_back: Callable[[], None],
    say: Callable[[str], None],
) -> None:
    """Let the new Python take over the stored credentials, then switch."""
    handover = load_handover(release)
    marker = installation.root / RECOVERY_NAME

    def note() -> None:
        # Survives a power cut. Names only: no value goes into a file.
        record = {"schema": 1, "from": previous.path.name, "to": new.path.name}
        write_file(marker, to_json(record), 0o600)

    def command(generation: Generation) -> list[str]:
        python = str(generation.venv / "bin" / "python")
        return [python, "-I", "-B", "-m", f"{PACKAGE}._handover"]

    say("Moving the stored credentials to the new Python. Do not turn the Mac off.")
    try:
        moved = handover.move(
            command(previous),
            command(new),
            env=clean_environment(),
            before_change=note,
            activate=switch,
            notify=say,
        )
    except handover.HandOverFailed as error:
        # Also right if Ctrl-C arrived just after the switch.
        switch_back()
        marker.unlink(missing_ok=True)
        raise InstallError(str(error)) from None
    except handover.RecoveryRequired as error:
        raise InstallError(f"{error}\nDo not start the server. Follow the recovery steps. {DOCS}")
    marker.unlink()
    say(f"Stored credentials moved: {moved}.")


# -- commands ----------------------------------------------------------------------------------


def stage(release: Release, folder: Path) -> None:
    """Download the pinned files. The only command that uses the network."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for relative, pin in staged_files(release.pins):
        target = folder / relative
        if target.exists():
            read_staged(target, pin)
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        part.unlink(missing_ok=True)  # of a run that was stopped
        run(
            [
                *(CURL, "--disable", "--fail", "--silent", "--show-error", "--location"),
                *("--proto", "=https", "--proto-redir", "=https", "--retry", "3"),
                *("--max-filesize", str(_MAX_DOWNLOAD), "--output", str(part)),
                *("--url", str(pin["url"])),
            ],
            clean_environment(),
        )
        # Not left to the exit code: curl can end with 0 and no file.
        if not part.is_file():
            raise InstallError(
                f"{target.name} was not downloaded, although curl reported success. Check "
                "the network, then run stage again."
            )
        try:
            read_staged(part, pin)
        except InstallError:
            with suppress(OSError):  # this error is the one to show
                part.unlink()
            raise
        part.rename(target)
    print(f"Staged {len(staged_files(release.pins))} files in {folder}")


def build(release: Release, folder: Path) -> None:
    """Write the archive of the application and its manifest, to compare two builds."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = f"{NAME}-{release.version}-{release.commit[:12]}"
    for name, data in (
        (f"{base}.zip", release.archive),
        (f"{base}.manifest.json", to_json(release.manifest())),
    ):
        try:
            with open(folder / name, "xb") as file:
                file.write(data)
        except FileExistsError:
            raise InstallError(f"{folder / name} exists already.") from None
        print(f"{sha256(data)}  {name}")


def verify(installation: Installation, release: Release, archive: Optional[Path]) -> None:
    """Compare the active version, and optionally an archive, with the commit."""
    if archive is not None and archive.read_bytes() != release.archive:
        raise InstallError(f"{archive.name} is not the archive of this commit.")
    with installation.lock(exclusive=False):
        installation.refuse_if_uncertain()
        active = installation.current()
        if active is None:
            raise InstallError(f"Nothing is installed here. {DOCS}")
        installation.compare(active, release)
        installation.check(active)
        launcher = release.launcher.replace(
            b"@ROOT@", shlex.quote(str(installation.root)).encode()
        )
        if read_file(installation.launcher) != launcher:
            raise InstallError("The launcher is not the one of this commit.")
    print(f"Version: {release.version}")
    print(f"Commit: {release.commit}")
    print(f"Python: {active.record['version']}, signature {active.record['signing']}")
    print(f"Files: {len(release.files)}, packages: {len(release.pins['wheels'])}, all as pinned")


def check_target(pins: Mapping[str, Any]) -> None:
    """Refuse a system on which this installation was never tried."""
    target = pins["target"]
    found = (platform.system(), platform.machine())
    major = platform.mac_ver()[0].split(".")[0]
    if found != (target["system"], target["machine"]) or not (
        major.isdecimal() and int(major) >= target["macos"]
    ):
        raise InstallError(
            f"This installation needs macOS {target['macos']} or later on Apple silicon."
        )
    if os.geteuid() == 0:
        raise InstallError("Run this as yourself, not as root.")


def default_root() -> Path:
    # From the account and not from HOME, which a caller can point elsewhere.
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    return home / "Library" / "Application Support" / NAME


def _interrupt(number: int, frame: Any) -> NoReturn:
    # The same way out as Ctrl-C: everything is undone in order.
    raise KeyboardInterrupt


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run one command and return its exit code."""
    parser = argparse.ArgumentParser(description="Install one reviewed commit of this fork.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("stage", "download the pinned files (online)"),
        ("build", "write the archive of the application and its manifest"),
        ("install", "install, or go to another version with the same Python"),
        ("verify", "compare the installation with the commit"),
        ("update", "go to another version, also with another Python"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--commit", required=True, help="the full hash of the commit")
        if name in ("stage", "build"):
            command.add_argument("--output", required=True, type=Path, help="folder to write to")
        else:
            command.add_argument("--root", type=Path, help="another place to install (for tests)")
        if name in ("install", "update"):
            command.add_argument("--input", required=True, type=Path, help="the staged files")
            command.add_argument(
                "--offline", required=True, action="store_true", help="these never use the network"
            )
        if name == "verify":
            command.add_argument("--archive", type=Path, help="also compare an archive from build")
    args = parser.parse_args(argv)

    os.umask(0o077)
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _interrupt)
    repository = Path(__file__).resolve().parent.parent
    try:
        if not sys.flags.isolated:
            raise InstallError("Start this script with python3 -I.")
        check_running_script(repository, args.commit)
        release = load_release(repository, args.commit)
        if args.command == "stage":
            stage(release, args.output.absolute())
        elif args.command == "build":
            build(release, args.output.absolute())
        else:
            check_target(release.pins)
            installation = Installation(args.root.absolute() if args.root else default_root())
            if args.command == "verify":
                verify(installation, release, args.archive)
            else:
                install(
                    installation, release, args.input.absolute(), update=args.command == "update"
                )
    except InstallError as error:
        print(f"install_local: {error}", file=sys.stderr)
        return 3 if isinstance(error, CleanupIncomplete) else 1
    except OSError as error:
        print(f"install_local: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # It can arrive before or after the switch.
        print(
            "install_local: interrupted. No version is half installed. Run verify to see "
            "whether the new one is active.",
            file=sys.stderr,
        )
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
