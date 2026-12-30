# ADR 0006: Local installation from a reviewed commit

- **Status:** Accepted on 2026-12-27
- **Date:** 2026-12-27
- **Backlog item:** AM-013
- **Scope:** how this fork's code gets onto a Mac and which names it uses. It provides the signed Python that [ADR 0001](0001-credential-storage-and-access-routes.md) requires. The limits of [ADR 0003](0003-startup-access.md) stay as they are; only the folder names in its REQ-06 change, to those below.

## Decision in short

1. The fork is installed from the full hash of a reviewed commit, by a script in that commit. It is published nowhere.
2. Every downloaded file has a SHA-256 in the commit. Installing needs no network.
3. The server runs under a private Python, signed on the user's Mac.
4. The fork has its own names, and what upstream's names point to is left alone.

The labels REQ-01 to REQ-08 match the acceptance criteria AC1 to AC8 of AM-013.

## Options

| Option | Result |
|---|---|
| A private environment built from a commit | **Chosen.** Each installed file can be compared with Git, and no build tool runs |
| A wheel built locally | Put off. The build tools would have to be pinned and checked too |
| A package under another name on an index | Rejected. It needs a release process, and the fork is for personal use |

## Source and archive (REQ-01, REQ-04)

The script takes a full commit hash only. It reads the files from Git's objects, hashes each one again and compares the list with the reviewed one in `scripts/local-install.json`. The working tree is not used. The files go into an uncompressed ZIP with fixed dates and permissions, so that two builds are identical. After the installation they are compared again, before the first import. `status` takes the commit from a receipt in the installation, never from the current folder.

## Names (REQ-02)

- Project, launcher and private folders: `applemusic-mcp-secure`. Server: `io.github.istefox/applemusic-mcp-secure`. The Python module is still `applemusic_mcp`, to stay close to upstream.
- Ownership files have the new name too, so `reset --all` never accepts one of upstream's folders as its own. The plain `reset` stops, before any change, at upstream's default config folder and at a folder with upstream's ownership file. A folder that was moved and has no such file can't be recognised.
- Upstream's folders are not read, moved or deleted.
- There is no console script, and the plugin starts no server. The launcher uses no `PATH`.

## Python and packages (REQ-03)

uv, CPython and the packages are pinned for macOS 27 on Apple silicon. uv runs without configuration, network or an existing cache, and installs only wheels, with hashes. The installed set must be exactly the pinned one.

## Signature and update (REQ-06, REQ-07)

The private Python gets an ad hoc signature with the identifier `io.github.istefox.applemusic-mcp-secure.python` before anything uses it. `signing` in `local-install.json` selects the mode, and this release uses `adhoc`: a local signature without the Hardened Runtime and without entitlements. It gives the Python this project's identity and lets `verify` check that the signed executable is intact. It doesn't protect against code that already runs as the same user, including through the environment variables in [ADR 0001, section 9](0001-credential-storage-and-access-routes.md#9-threat-model). No entitlement is added. The mode has to be decided again before any credential is stored. A new Python has to pass checks of native imports, launch, keychain and update before its pin changes.

Each version is built in a folder of its own, and one small file says which is active. A running server holds a lock that keeps an update out.

macOS ties a keychain item to the program that saved it, so another Python can't read it. In that case the old and the new Python run side by side: the old one reads and deletes an item, the new one saves it and reads it back. The values pass through private pipes and are never written to a file, an argument or a log. If a step fails before the new version is active, everything goes back; once it is active, a later error or interruption leaves it in place. If going back fails too, both versions are kept and the server doesn't start until the user has [recovered](../local-install.md#if-an-update-stops-halfway).

## Publication (REQ-05, REQ-08)

The two publishing workflows have one job without permissions that prints a line. They stay disabled on GitHub as well. `scripts/check_versions.py` checks this, the names and the versions in CI.

## Limits

- The keychain has no transaction across two programs. A power cut between a deletion and a save can lose an item, so the user needs the original key or a way to make another.
- A local signature doesn't protect against code that already runs as the same user.
- The installer supports one platform. Elsewhere the source can be run for development, without stored credentials.
