# Versions of this fork

This fork publishes nothing: no PyPI package, no MCP registry entry, no GitHub release, no tag. A version is a reviewed commit on `main`, and each user [installs it locally](docs/local-install.md).

`release.yml` and `publish.yml` are still there, without upstream's jobs, so that a sync that brings them back shows up as a conflict. They can only be started by hand, have no permissions and print one line. `scripts/check_versions.py` fails if a publishing step returns, and CI runs it.

## Change the version

1. Set the version in every place that `scripts/check_versions.py` lists: `pyproject.toml`, `src/applemusic_mcp/__init__.py`, `uv.lock` (with `uv lock`), `server.json`, `SKILL.md` and the plugin manifest. Copy `SKILL.md` to `plugin/skills/apple-music/SKILL.md`.
2. Add a section to `CHANGELOG.md`.
3. Run the script until everything agrees.

Do it in every pull request that changes what is installed, so that two versions in use can be told apart. `status` also shows the commit.

## Change what is installed

`scripts/local-install.json` lists the files of the package and the pinned downloads. Tests compare it with the package and with `uv.lock`.

- **A module is added or removed:** change `files`.
- **A dependency changes in `uv.lock`:** change its entry in `wheels`, with the address and the SHA-256 of the lock file. It must be a wheel for macOS on Apple silicon and Python 3.12.
- **Python or uv changes:** take the address and the SHA-256 from the project's own release, and check them against a second source. Another Python version makes users move their credentials, so try `update` on a disposable Mac first, with invented credentials.

## Before an installation is recommended

Run the suite in a disposable macOS VM, see [testing and CI](docs/TESTING_AND_CI.md), and there also `install`, `verify` and `update` of the commit, without a network. CI has no Music.app and no login keychain, so it can't try these.

`make preflight` and `make preflight-ui` come from upstream. They need a real account and change it, so they are not used in this fork.
