"""The version-surface check, run as a test.

Running `scripts/check_versions.py` here means CI catches drift on every PR, which is
where it slips in: 0.18.0 shipped with `uv.lock` still at 0.17.0, and `server.json` sat
at `1.0.0` through several releases before anyone looked. It also catches a launcher or
a publishing job that a sync from upstream brings back.

The second half of the file checks the checker. A guard that cannot fail is worse
than no guard, because it reads like coverage.
"""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_versions.py"


def _load():
    """Load the script as a module (it lives in scripts/, not the package)."""
    spec = importlib.util.spec_from_file_location("check_versions", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repo_version_surfaces_agree():
    """The real guard: every version surface matches pyproject.toml, right now."""
    assert _load().main() == 0


@pytest.mark.parametrize(
    "path_fragment,label",
    [
        ("uv.lock", "uv.lock"),
        ("server.json", "server.json"),
        ("SKILL.md", "SKILL.md"),
        ("__init__.py", "__init__.py"),
        ("plugin.json", "plugin.json"),
    ],
)
def test_detects_drift_in_each_surface(path_fragment, label, capsys):
    """Each surface is actually inspected — not just present in the list."""
    mod = _load()
    real_read = mod._read

    def stale(rel: str) -> str:
        text = real_read(rel)
        if path_fragment in rel:
            # Rewrite just this surface to a version that cannot match.
            return text.replace(mod._pyproject_version(), "0.0.1-stale")
        return text

    mod._read = stale
    assert mod.main() == 1, f"{label} drift went undetected"
    assert "0.0.1-stale" in capsys.readouterr().err


def test_detects_a_missing_changelog_section(capsys):
    """Without one, an update says nothing about what changed."""
    mod = _load()
    real_read = mod._read
    mod._read = lambda rel: (
        real_read(rel).replace("## [", "## x[") if rel.endswith("CHANGELOG.md") else real_read(rel)
    )
    assert mod.main() == 1
    assert "CHANGELOG" in capsys.readouterr().err


def test_reports_every_mismatch_not_just_the_first(capsys):
    """Fixing them one release at a time is how drift persists."""
    mod = _load()
    real_read = mod._read
    ver = mod._pyproject_version()
    mod._read = lambda rel: (
        real_read(rel).replace(ver, "0.0.1-stale")
        if ("uv.lock" in rel or "server.json" in rel)
        else real_read(rel)
    )
    assert mod.main() == 1
    err = capsys.readouterr().err
    assert "uv.lock" in err and "server.json" in err


def test_detects_a_stale_skill_copy_in_the_plugin(capsys):
    """The plugin's skill is a copy (the directory refuses symlinks): an edit to
    the root SKILL.md alone must fail the check."""
    mod = _load()
    real_read = mod._read

    def stale(rel: str) -> str:
        text = real_read(rel)
        return text + "\nedited" if rel == "SKILL.md" else text

    mod._read = stale
    assert mod.main() == 1
    assert "SKILL.md matches" in capsys.readouterr().err


def _main_with(change):
    """Run the check on the repository with ``change(path, text)`` applied to each file."""
    mod = _load()
    real_read = mod._read
    mod._read = lambda rel: change(rel, real_read(rel))
    return mod.main()


def _with_key(path, key, value):
    def change(rel, text):
        return json.dumps({**json.loads(text), key: value}) if rel == path else text

    return change


PLUGIN = "plugin/.claude-plugin/plugin.json"
MARKETPLACE = ".claude-plugin/marketplace.json"
UPSTREAM_LAUNCHER = {"applemusic": {"command": "uvx", "args": ["applemusic-mcp==0.25.1", "serve"]}}


@pytest.mark.parametrize(
    "path,key,value",
    [
        # Upstream's launcher, pinned or not, would run upstream's package.
        (PLUGIN, "mcpServers", UPSTREAM_LAUNCHER),
        (PLUGIN, "mcpServers", {}),
        ("server.json", "packages", [{"registryType": "pypi", "identifier": "applemusic-mcp"}]),
        ("server.json", "remotes", []),
        (MARKETPLACE, "plugins", [{"name": "applemusic-mcp", "source": "./plugin"}]),
        ("server.json", "name", "io.github.epheterson/applemusic-mcp"),
        (PLUGIN, "name", "applemusic-mcp"),
        (MARKETPLACE, "name", "applemusic-mcp"),
    ],
)
def test_detects_a_reactivated_launcher_or_upstream_name(path, key, value, capsys):
    assert _main_with(_with_key(path, key, value)) == 1
    assert path in capsys.readouterr().err


@pytest.mark.parametrize(
    "path,old,new",
    [
        ("pyproject.toml", 'name = "applemusic-mcp-secure"', 'name = "applemusic-mcp"'),
        ("pyproject.toml", "[project.urls]", '[project.scripts]\nx = "y:z"\n[project.urls]'),
        ("src/applemusic_mcp/server.py", "io.github.istefox/", "io.github.epheterson/"),
        ("uv.lock", 'name = "applemusic-mcp-secure"', 'name = "applemusic-mcp"'),
    ],
)
def test_detects_a_changed_identity(path, old, new, capsys):
    assert old in _load()._read(path)
    assert _main_with(lambda rel, text: text.replace(old, new) if rel == path else text) == 1
    assert path in capsys.readouterr().err


@pytest.mark.parametrize("workflow", ["publish", "release"])
@pytest.mark.parametrize(
    "old,new",
    [
        ("  workflow_dispatch:", '  workflow_dispatch:\n  push:\n    tags: ["v*"]'),
        ("permissions: {}", "permissions:\n  id-token: write"),
        ("permissions: {}", "permissions: write-all"),
        ("    steps:", "    environment: pypi\n    steps:"),
        ("        run: echo", "        uses: pypa/gh-action-pypi-publish@0000000\n        run: echo"),
        ("run: echo", "run: gh release create v1 #"),
        ("run: echo", "run: ./mcp-publisher publish server.json #"),
        ("run: echo", "run: uv publish #"),
        ("run: echo", "run: git push origin v1 #"),
        ("run: echo", "run: TOKEN=${{ secrets.PYPI }} echo"),
    ],
)
def test_detects_a_publishing_step(workflow, old, new, capsys):
    path = f".github/workflows/{workflow}.yml"
    assert old in _load()._read(path)
    assert _main_with(lambda rel, text: text.replace(old, new) if rel == path else text) == 1
    assert path in capsys.readouterr().err


def test_no_other_workflow_can_publish():
    """Every workflow file, so that a new one is looked at too."""
    folder = ROOT / ".github" / "workflows"
    active = {
        path.name: "\n".join(
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        for path in folder.iterdir()
    }
    assert set(active) == {
        "codeql.yml",
        "publish.yml",
        "release.yml",
        "scorecard.yml",
        "test.yml",
    }, "review the triggers and permissions of a new workflow, then add it here"
    for name, text in active.items():
        for step in ("pypi-publish", "mcp-publisher", "gh release", "uv publish", "twine", "git push"):
            assert step not in text, f"{name}: {step}"
        assert "contents: write" not in text and "packages: write" not in text, name
        # Scorecard signs its own report; nothing else may ask for an identity.
        assert "id-token: write" not in text or name == "scorecard.yml", name
