# About this fork

`istefox/applemusic-mcp-secure` is a fork of [`epheterson/applemusic-mcp`](https://github.com/epheterson/applemusic-mcp) ("upstream").

## Purpose

The fork exists for **safe personal use** by its owner (decided 2026-12-26). It is not a separate public product: it publishes no package and no releases, and it offers no support. Anyone looking for the maintained project should use upstream.

Fixes made here may also be proposed to upstream. The rule for each change:

| Change | Where it goes |
|---|---|
| Generic fix: a bug or weakness that affects any user | Lands here, and is a candidate for upstream |
| Personal policy: stricter defaults, disabled features, repository settings | Stays here |

**State on 2026-12-27:** the server code is based on upstream 0.25.1. The MCP server is read-only (AM-004): each action is classified in `src/applemusic_mcp/policy.py`, and only reads are run. Destructive operations are also refused where they would start (AM-006), independently of that classification: see [what this release excludes](usage.md#not-in-this-release). The server reaches Music.app and, at level `api`, Apple's public search and official catalog; the browser routes, control of the interface and personal data online are disabled (AM-007, [ADR 0003](adr/0003-startup-access.md)). Credentials are kept only in the macOS login keychain (AM-003B, [ADR 0001](adr/0001-credential-storage-and-access-routes.md)). How changes are tested: [testing and CI](TESTING_AND_CI.md). The protections marked "Planned" below are not implemented yet. Update this line and the table below when a work item lands.

## Risks

"AM-..." are the fork's internal work items.

| Risk the fork targets | Status |
|---|---|
| **Wrong deletion target.** A delete or edit reaches a playlist, folder or track other than the intended one. Upstream already refuses some ambiguous and built-in targets; the fork aims to go further. | In place: AM-004 (only reads are run), AM-006 (destructive operations are blocked). Planned: AM-005A/B/C (preview and confirm writes) |
| **Hostile instructions in names.** Text in a track, artist or playlist name is read by the assistant as a command. | Planned: AM-008B (treat music metadata as untrusted), AM-005A/B/C |
| **Token exposure.** Apple Music credentials leak through files, logs or output. | In place: AM-003B (credentials only in the login keychain, [details](sign-in.md)). Planned: AM-003C (move credentials from earlier versions), AM-008A (log redaction) |

Not covered, now or by this plan:

- A Mac, user account or MCP client that is already compromised.
- Weaknesses in Music.app, macOS, Safari, Chrome or Apple's services.
- What the assistant's provider does with the data the assistant reads.
- Mistakes in a change the user has reviewed and approved.
- Changes or outages in Apple's unofficial web API.
- Recovery of deleted music: keep your own backup of the library.

## Recommended permission level

Use `--level music`. The server then reaches only the Music app on the Mac: no network, no web player, no clicking inside apps. It is also what you get without `--level`; setting it keeps your config clear and overrides an `APPLEMUSIC_LEVEL` in the environment.

Choose `api` only if you want the online catalog. No setting turns on a browser or clicking inside apps: `--allow-ui` and `APPLEMUSIC_ALLOW_UI=1` stop the server at startup, and the old levels `web` and `full` mean `api`. If your shell or client sets `APPLEMUSIC_ALLOW_UI=1`, remove it or set it to `0`, as in the example below.

Each access, its reason and its macOS permission are in the [capability matrix](configuration.md#capability-matrix).

If you used an earlier version, you can turn off the macOS permissions that this one doesn't use: see [macOS permissions](configuration.md#macos-permissions).

> **Levels limit the routes the server uses. Read-only mode limits what it does.** At every level the server runs only the actions classified as reads, and no tool, preference or level changes that.

## Install this fork's code

The package name and version are the same as upstream's, so `uvx applemusic-mcp`, `pip install applemusic-mcp` and the Claude Code plugin (including the copy in this repository, which currently runs `uvx applemusic-mcp==0.25.1`) all install **upstream's package from PyPI**. The plugin also sets no level, which upstream's package treats as unrestricted.

Install from the fork's Git URL instead, pinned to a commit you have reviewed. Get the current commit of `main`:

```bash
git ls-remote https://github.com/istefox/applemusic-mcp-secure.git refs/heads/main
```

Check that it builds and starts, replacing `COMMIT_SHA` with the full hash:

```bash
uvx --from "git+https://github.com/istefox/applemusic-mcp-secure@COMMIT_SHA" applemusic-mcp --help
```

Then use the same source in your MCP client's config:

```json
{
  "mcpServers": {
    "Apple Music": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/istefox/applemusic-mcp-secure@COMMIT_SHA",
        "applemusic-mcp",
        "serve",
        "--level",
        "music"
      ],
      "env": {
        "APPLEMUSIC_ALLOW_UI": "0"
      }
    }
  }
}
```

Or run it from a local clone. `--frozen` installs the dependency versions recorded in `uv.lock`; the Git URL above resolves them afresh.

```bash
git clone https://github.com/istefox/applemusic-mcp-secure.git
git -C applemusic-mcp-secure switch --detach COMMIT_SHA
uv run --frozen --no-dev --directory applemusic-mcp-secure applemusic-mcp --help
```

In the client config, set `command` to `uv` and pass the same arguments with the clone's absolute path, ending in `applemusic-mcp`, `serve`, `--level`, `music`. Keep the same `env` block.

Remove any earlier `applemusic-mcp` plugin or server entry from the client, or upstream's package keeps running next to the fork. The version number cannot tell the two apart; the configured source can.

## Sync with upstream

Upstream changes enter through a pull request in the fork. `main` accepts nothing else: see [fork repository settings](fork-repository-settings.md).

```bash
# Once per clone; the second command makes an accidental push to upstream fail
git remote add upstream https://github.com/epheterson/applemusic-mcp.git
git remote set-url --push upstream DISABLED

# For each sync
git fetch upstream
git log --oneline origin/main..upstream/main   # review what is coming in
git switch -c chore/sync-upstream origin/main
git merge upstream/main
git push -u origin chore/sync-upstream
gh pr create --repo istefox/applemusic-mcp-secure --base main
```

- Always pass `--repo`: in a fork, `gh` can pick upstream as the target of a pull request.
- Merge the pull request with a merge commit, not a squash. A squash hides the shared history, and the next sync conflicts again.
- Check that the sync has not weakened a fork protection or re-enabled a release workflow.

## Propose a fix to upstream

Nothing goes to upstream by default. Each proposal needs the fork owner's explicit go-ahead, for that specific change. Never push to the upstream repository: a proposal is a pull request opened from a branch of the fork.

1. Start from upstream's code, so nothing specific to the fork comes along: `git switch -c fix/short-description upstream/main`.
2. Add only the generic fix and its regression test.
3. After the go-ahead, push the branch to the fork (`origin`) and open the pull request against `epheterson/applemusic-mcp`.

**Security issues are different.** This repository is public, so do not describe an unfixed vulnerability in a branch, commit, issue or pull request here or upstream. Report it privately through [upstream's Security Advisory form](https://github.com/epheterson/applemusic-mcp/security/advisories/new), again only after the owner's go-ahead.
