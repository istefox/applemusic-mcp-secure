# About this fork

`istefox/applemusic-mcp-secure` is a fork of [`epheterson/applemusic-mcp`](https://github.com/epheterson/applemusic-mcp) ("upstream").

## Purpose

The fork exists for **safe personal use** by its owner (decided 2026-12-26). It is not a separate public product: it publishes no package and no releases, and it offers no support. Anyone looking for the maintained project should use upstream.

Fixes made here may also be proposed to upstream. The rule for each change:

| Change | Where it goes |
|---|---|
| Generic fix: a bug or weakness that affects any user | Lands here, and is a candidate for upstream |
| Personal policy: stricter defaults, disabled features, repository settings | Stays here |

**State on 2026-12-28**, version 0.25.3, with server code based on upstream 0.25.1:

- **Read-only** (AM-004, AM-006). Each action is classified in `src/applemusic_mcp/policy.py`, and only reads are run, unless the server is started in [write mode](configuration.md#write-mode). Destructive operations are also refused where they would start: see [what this release excludes](usage.md#not-in-this-release).
- **Two routes** (AM-007, [ADR 0003](adr/0003-startup-access.md)): Music.app and, at level `api`, Apple's public search and official catalog. The browser, control of the interface and personal data online are disabled.
- **Credentials only in the macOS login keychain** (AM-003B, AM-003C, [ADR 0001](adr/0001-credential-storage-and-access-routes.md)), with a command that helps remove those left in files.
- **Filtered logs and answers** (AM-008A, AM-008B): see the [logging policy](logging-policy.md) and the [output format](usage.md#patterns).
- **Installed from a reviewed commit** (AM-013, [local installation](local-install.md)), with a private signed Python and names of its own.

How changes are tested: [testing and CI](TESTING_AND_CI.md). What is marked "Planned" below is not there yet. Update this list and the table when a work item lands.

## Risks

"AM-..." are the fork's internal work items.

| Risk the fork targets | Status |
|---|---|
| **Wrong deletion target.** A delete or edit reaches a playlist, folder or track other than the intended one. Upstream already refuses some ambiguous and built-in targets; the fork aims to go further. | In place: AM-004 (only reads are run), AM-006 (destructive operations are blocked), AM-005A/B/C (in write mode, a preview and an approval in a window before each change) |
| **Hostile instructions in names.** Text in a track, artist or playlist name is read by the assistant as a command. | In place: AM-008B (names are marked as data in every answer, and can't start a write). This lowers the risk, it can't exclude it. AM-005A/B/C (a change needs an approval outside the chat) |
| **Token exposure.** Apple Music credentials leak through files, logs or output. | In place: AM-003B (credentials only in the login keychain, [details](sign-in.md)), AM-003C (help to remove credentials of earlier versions), AM-008A (log redaction) |

Not covered, now or by this plan:

- A Mac, user account or MCP client that is already compromised.
- Weaknesses in Music.app, macOS, Safari, Chrome or Apple's services.
- What the assistant's provider does with the data the assistant reads.
- Mistakes in a change the user has reviewed and approved.
- Changes or outages in Apple's unofficial web API.
- Recovery of deleted music: keep your own backup of the library.

## Recommended permission level

Use `--level api`, written in the client's config. It covers what the fork is for: your library in Music.app, and Apple's catalog. Compared with `music` it adds requests to two services of Apple, which receive the search text and the identifiers of what is looked up, and it uses the MusicKit key if you stored one.

Use `--level music` if you don't need the catalog. The server itself then uses no network. It is also what you get without `--level`.

No setting turns on a browser or clicking inside apps: `--allow-ui` and `APPLEMUSIC_ALLOW_UI=1` stop the server at startup, and the old levels `web` and `full` mean `api`.

Each access, its reason and its macOS permission are in the [capability matrix](configuration.md#capability-matrix).

If you used an earlier version, you can turn off the macOS permissions that this one doesn't use: see [macOS permissions](configuration.md#macos-permissions).

> **Levels limit the routes the server uses. Read-only mode limits what it does.** At every level the server runs only the actions classified as reads, and no tool, preference or level changes that.

## Install this fork's code

Follow [local installation](local-install.md). The fork has its own names, so it can't be confused with upstream's package: the project, the launcher and the private folders are called `applemusic-mcp-secure`, and the server identifies itself as `io.github.istefox/applemusic-mcp-secure`. `status` shows the version and the commit that are running.

The package called `applemusic-mcp` on PyPI and the plugin of that name are **upstream's**, and can change your library. Remove any such entry from your client, or it keeps running next to the fork.

## Sync with upstream

Upstream changes enter through a pull request in the fork. `main` accepts nothing else: see [fork repository settings](fork-repository-settings.md).

Compare first, in a clone that you don't use for the installation:

```bash
# Once per clone; the second command makes an accidental push to upstream fail
git remote add upstream https://github.com/epheterson/applemusic-mcp.git
git remote set-url --push upstream DISABLED

# For each comparison
git fetch upstream
git log --oneline origin/main..upstream/main
git diff origin/main...upstream/main
```

Read the changes before any of that code is run. Then merge `upstream/main` into a new branch made from `origin/main`, and open a pull request in the fork, against its `main`.

- Always pass `--repo`: in a fork, `gh` can pick upstream as the target of a pull request.
- Merge the pull request with a merge commit, not a squash. A squash hides the shared history, and the next sync conflicts again.
- Check that the sync has not weakened a fork protection or brought back a publishing step, a plugin that starts a server, or upstream's names. Read every workflow, not only the changed ones. `scripts/check_versions.py` catches part of this.
- Check each dependency that changed: why it is needed, and that `uv.lock` and `scripts/local-install.json` name the same version and the same SHA-256, see [change what is installed](../RELEASING.md#change-what-is-installed).
- What you install afterwards is the reviewed commit of the fork, with [`update`](local-install.md#go-to-another-version), never upstream's.

## Propose a fix to upstream

Nothing goes to upstream by default. Each proposal needs the fork owner's explicit go-ahead, for that specific change. Never push to the upstream repository: a proposal is a pull request opened from a branch of the fork.

1. Start from upstream's code, so nothing specific to the fork comes along: `git switch -c fix/short-description upstream/main`.
2. Add only the generic fix and its regression test.
3. After the go-ahead, push the branch to the fork (`origin`) and open the pull request against `epheterson/applemusic-mcp`.

**Security issues are different.** This repository is public, so don't describe an unfixed vulnerability in a branch, commit, issue or pull request, here or upstream. The [security policy](../SECURITY.md#reporting-a-vulnerability) says which channel exists. A private report to upstream also needs the owner's go-ahead.
