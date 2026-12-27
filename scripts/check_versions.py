#!/usr/bin/env python3
"""Assert that the version and the identity of this fork are the same everywhere.

Two things drift without anyone noticing:

  * The version. ``uv.lock`` does not follow an edit to pyproject, and nothing else
    reads ``server.json`` or the plugin manifest.
  * The distribution. A sync from upstream can bring back a launcher, a registry
    package or a publishing job. Each of them would run or publish a package that is
    not the reviewed code of this fork. The only way to install it is
    ``scripts/install_local.py``.

Runs in CI, as a script and through ``tests/test_version_consistency.py``.

Exit 0 if consistent, 1 otherwise, listing every mismatch rather than the first.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

NAME = "applemusic-mcp-secure"
SERVER_NAME = f"io.github.istefox/{NAME}"

# Keys that let a client or a registry start or fetch something from a manifest.
_LAUNCH_KEYS = {
    "server.json": ("packages", "remotes"),
    "plugin/.claude-plugin/plugin.json": ("mcpServers", "hooks", "lspServers", "commands"),
}
_RETIRED_WORKFLOWS = (".github/workflows/publish.yml", ".github/workflows/release.yml")
# What the retired workflows must not hold, not even in a job that never runs.
_PUBLISHING = re.compile(
    r"\buses:|\bsecrets\b|\bGITHUB_TOKEN\b|:\s*write\b|write-all|\benvironment:|\bid-token\b"
    r"|\bgh\s|\bcurl\b|\btwine\b|mcp-publisher|\buv (build|publish)\b|\bgit (tag|push)\b"
)


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _pyproject_version() -> str:
    m = re.search(r'^version = "([^"]+)"', _read("pyproject.toml"), re.M)
    if not m:
        raise SystemExit('could not find `version = "..."` in pyproject.toml')
    return m.group(1)


def _surfaces(expected: str) -> list[tuple[str, str | None]]:
    """(label, found_version) for each surface. None means 'could not determine'."""
    out: list[tuple[str, str | None]] = []

    m = re.search(r'^__version__ = "([^"]+)"', _read("src/applemusic_mcp/__init__.py"), re.M)
    out.append(("src/applemusic_mcp/__init__.py __version__", m.group(1) if m else None))

    # The lockfile records the editable package's own version in its stanza.
    m = re.search(
        rf'\[\[package\]\]\nname = "{NAME}"\nversion = "([^"]+)"', _read("uv.lock")
    )
    out.append((f"uv.lock {NAME} stanza", m.group(1) if m else None))

    m = re.search(r"^version: (.+)$", _read("SKILL.md"), re.M)
    out.append(("SKILL.md frontmatter", m.group(1).strip() if m else None))

    server = json.loads(_read("server.json"))
    out.append(("server.json version", server.get("version")))

    plugin = json.loads(_read("plugin/.claude-plugin/plugin.json"))
    out.append(("plugin/.claude-plugin/plugin.json version", plugin.get("version")))
    # The plugin ships its own copy of the skill: the directory refuses symlinks.
    same = _read("plugin/skills/apple-music/SKILL.md") == _read("SKILL.md")
    out.append(("plugin/skills/apple-music/SKILL.md matches SKILL.md", expected if same else None))

    # A version without its section leaves the reader of an update without a reason.
    has_section = re.search(rf"^## \[{re.escape(expected)}\]", _read("CHANGELOG.md"), re.M)
    out.append(("CHANGELOG.md section heading", expected if has_section else None))

    return out


def _identity_problems() -> list[str]:
    """Surfaces that name another project, or that could launch or publish a package."""
    problems = []
    project = _read("pyproject.toml")
    if not re.search(rf'^name = "{NAME}"$', project, re.M):
        problems.append(f"  pyproject.toml name: expected {NAME}")
    if re.search(r"^\[project\.(scripts|gui-scripts|entry-points)", project, re.M):
        problems.append("  pyproject.toml: a generated launcher is back")

    for path, name in (
        ("server.json", SERVER_NAME),
        ("plugin/.claude-plugin/plugin.json", NAME),
        (".claude-plugin/marketplace.json", NAME),
    ):
        manifest = json.loads(_read(path))
        if manifest.get("name") != name:
            problems.append(f"  {path} name: {manifest.get('name')} (expected {name})")
        for key in _LAUNCH_KEYS.get(path, ()):
            if key in manifest:
                problems.append(f"  {path}: {key} is back, and it can start or fetch a package")
    if json.loads(_read(".claude-plugin/marketplace.json")).get("plugins") != []:
        problems.append("  .claude-plugin/marketplace.json: it offers a plugin again")
    if (ROOT / "plugin/.mcp.json").exists():
        problems.append("  plugin/.mcp.json: it starts a server")
    if f'SERVER_NAME = "{SERVER_NAME}"' not in _read("src/applemusic_mcp/server.py"):
        problems.append(f"  src/applemusic_mcp/server.py SERVER_NAME: expected {SERVER_NAME}")

    for path in _RETIRED_WORKFLOWS:
        # Comments may name what was removed.
        active = [line for line in _read(path).splitlines() if not line.lstrip().startswith("#")]
        if any(_PUBLISHING.search(line) for line in active):
            problems.append(f"  {path}: a publishing step is back")
        inert = r"^on:\n  workflow_dispatch:\n\npermissions: \{\}$"
        if not re.search(inert, "\n".join(active), re.M):
            problems.append(f"  {path}: expected only a manual trigger and no permissions")
    return problems


def main() -> int:
    expected = _pyproject_version()
    problems = _identity_problems()
    for label, found in _surfaces(expected):
        if found is None:
            problems.append(f"  {label}: NOT FOUND (expected {expected})")
        elif found != expected:
            problems.append(f"  {label}: {found} (expected {expected})")

    if problems:
        print(f"Version or identity surfaces disagree ({expected}):", file=sys.stderr)
        print("\n".join(problems), file=sys.stderr)
        print(
            "\nFix them, and remember `uv lock` is what updates uv.lock — editing "
            "pyproject.toml alone leaves it behind.",
            file=sys.stderr,
        )
        return 1

    print(f"Version surfaces all agree: {expected}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
