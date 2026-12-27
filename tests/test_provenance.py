"""The receipt of an installation, and the lock between a server and an update."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from applemusic_mcp import __version__, cli, provenance

fcntl = pytest.importorskip("fcntl")

COMMIT = "0123456789abcdef0123456789abcdef01234567"
NAME = "0123456789ab-00000001"


@pytest.fixture
def venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The Python environment of a complete installation that is active."""
    monkeypatch.setattr(provenance, "_held", None)
    monkeypatch.delenv(provenance.LOCK_FD_VARIABLE, raising=False)
    venv = tmp_path / "generations" / NAME / "venv"
    venv.mkdir(parents=True)
    _receipt(venv)
    for name, text in ((provenance.LOCK_NAME, ""), (provenance.CURRENT_NAME, NAME + "\n")):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o600)
    yield venv
    if provenance._held is not None:
        os.close(provenance._held)


def _receipt(venv: Path, **changes: object) -> Path:
    path = venv / provenance.RECEIPT_NAME
    path.write_text(
        json.dumps({"schema": 1, "commit": COMMIT, "version": __version__, **changes})
    )
    path.chmod(0o600)
    return path


def _busy(root: Path) -> bool:
    """Whether an installer would be kept out."""
    with open(root / provenance.LOCK_NAME) as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def test_without_a_receipt_the_commit_is_unknown(tmp_path: Path) -> None:
    assert provenance.current(tmp_path) == provenance.Provenance(__version__, None)


def test_the_receipt_names_the_commit(venv: Path) -> None:
    assert provenance.current(venv) == provenance.Provenance(__version__, COMMIT)


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": 2},
        {"schema": True},
        {"commit": COMMIT[:12]},
        {"commit": COMMIT.upper()},
        {"commit": None},
        {"version": "0.0.1"},
    ],
)
def test_a_changed_receipt_is_an_error(venv: Path, changes: dict) -> None:
    _receipt(venv, **changes)
    with pytest.raises(provenance.InstallationError):
        provenance.current(venv)


def test_a_receipt_that_is_not_private_or_not_a_file_is_an_error(venv: Path) -> None:
    path = _receipt(venv)
    path.chmod(0o622)
    with pytest.raises(provenance.InstallationError):
        provenance.current(venv)
    path.write_text("[]")
    path.chmod(0o600)
    with pytest.raises(provenance.InstallationError):
        provenance.current(venv)
    path.write_text("x" * (provenance._RECEIPT_MAX_BYTES + 1))
    with pytest.raises(provenance.InstallationError):
        provenance.current(venv)
    path.rename(venv / "elsewhere")
    path.symlink_to(venv / "elsewhere")
    with pytest.raises(provenance.InstallationError):
        provenance.current(venv)


def test_development_needs_no_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provenance, "_held", None)
    provenance.hold(tmp_path)
    assert provenance._held is None


def test_a_running_server_keeps_an_update_out(venv: Path) -> None:
    root = venv.parents[2]
    assert not _busy(root)
    provenance.hold(venv)
    assert _busy(root)
    provenance.hold(venv)  # a second call changes nothing


def test_nothing_starts_during_an_update(venv: Path) -> None:
    with open(venv.parents[2] / provenance.LOCK_NAME) as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        with pytest.raises(provenance.InstallationError, match="being changed"):
            provenance.hold(venv)
    assert provenance._held is None


def test_the_installer_can_start_what_it_has_locked(
    venv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = venv.parents[2]
    (root / provenance.CURRENT_NAME).unlink()  # it is not active yet
    with open(root / provenance.LOCK_NAME) as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        monkeypatch.setenv(provenance.LOCK_FD_VARIABLE, str(file.fileno()))
        provenance.hold(venv)
        # Any other file proves nothing.
        with open(root / "other", "w") as other:
            monkeypatch.setenv(provenance.LOCK_FD_VARIABLE, str(other.fileno()))
            with pytest.raises(provenance.InstallationError):
                provenance.hold(venv)
        monkeypatch.setenv(provenance.LOCK_FD_VARIABLE, "99999")
        with pytest.raises(provenance.InstallationError):
            provenance.hold(venv)


@pytest.mark.parametrize("name", ["", "0123456789ab-00000002"])
def test_a_version_that_was_replaced_does_not_start(venv: Path, name: str) -> None:
    (venv.parents[2] / provenance.CURRENT_NAME).write_text(name)
    with pytest.raises(provenance.InstallationError, match="Another version"):
        provenance.hold(venv)
    assert not _busy(venv.parents[2])


def test_nothing_starts_after_an_uncertain_update(venv: Path) -> None:
    (venv.parents[2] / provenance.RECOVERY_NAME).write_text("{}")
    with pytest.raises(provenance.InstallationError, match="recovery steps"):
        provenance.hold(venv)


def test_missing_parts_stop_the_start(venv: Path) -> None:
    root = venv.parents[2]
    (root / provenance.CURRENT_NAME).unlink()
    with pytest.raises(provenance.InstallationError):
        provenance.hold(venv)
    (root / provenance.LOCK_NAME).unlink()
    with pytest.raises(provenance.InstallationError, match="no usable lock"):
        provenance.hold(venv)


# -- command line -------------------------------------------------------------------------


def _cli(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> object:
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", *arguments])
    with pytest.raises(SystemExit) as ended:
        cli.main()
    return ended.value.code


def test_status_says_what_runs(
    venv: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "prefix", str(venv))
    assert _cli(monkeypatch, "status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"Version: {__version__}" in lines and f"Commit: {COMMIT}" in lines


def test_status_of_a_checkout_has_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    assert _cli(monkeypatch, "status") == 0
    assert "Commit: unknown (not an installed copy)" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("command", [("status",), ("serve",), ("reset", "--all", "--force")])
def test_no_command_runs_from_a_damaged_installation(
    venv: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
) -> None:
    monkeypatch.setattr(sys, "prefix", str(venv))
    _receipt(venv, commit="x")
    code = _cli(monkeypatch, *command)
    shown = capsys.readouterr()
    assert code == 2
    # Standard output belongs to the protocol of a client.
    assert shown.out == "" and "damaged" in shown.err
