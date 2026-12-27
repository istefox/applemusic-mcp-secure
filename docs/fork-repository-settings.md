# Fork repository settings

These controls live in the GitHub settings of `istefox/applemusic-mcp-secure`, not in the code. The workflow files differ from upstream only where [Pinned build tools](#pinned-build-tools) says so: check those lines when syncing.

## Controls

**Ruleset on `main`.** It applies to everyone, administrators included, with no bypass:

- Changes arrive through a pull request. No approving review is required (0 approvals).
- Force pushes and branch deletion are blocked.
- These GitHub Actions checks must pass before merging:
  - `pytest (Python 3.10)`
  - `pytest (Python 3.11)`
  - `pytest (Python 3.12)`
  - `pytest (Python 3.13)`
  - `fresh pip install (unpinned resolution)`
  - `pytest against mcp 2.x`

The names must match the job names in `.github/workflows/test.yml`. If a job is renamed, update the ruleset too.

**Ruleset on `v*` tags.** Nobody can create a tag matching `v*`, with no bypass.

**Disabled workflows.** `release.yml` and `publish.yml` are disabled manually in the repository's Actions settings, so the fork does not publish releases or packages. The files in the repository have no publishing steps either, see [versions of this fork](../RELEASING.md). `scorecard.yml` has a scheduled run, which GitHub disables by default on forks; it has not been enabled.

**Code scanning.** `codeql.yml` is enabled. It analyzes the Python source and the workflows on every push and pull request to `main`, weekly, and on demand. It is not a required check. GitHub's default CodeQL setup stays off: the workflow replaces it.

**Dependabot.** Alerts and security updates are enabled. [`.github/dependabot.yml`](../.github/dependabot.yml) turns off routine version updates, so Dependabot opens pull requests only for security updates.

**Allowed actions.** Workflows may use only the actions listed here, and every action must be pinned to a full commit SHA. The list covers all the workflow files, including the disabled ones:

- `actions/checkout`, `actions/setup-python`, `actions/upload-artifact`, `actions/download-artifact`
- `actions/attest-build-provenance`, and `actions/attest`, which it calls
- `astral-sh/setup-uv`
- `anchore/sbom-action`
- `pypa/gh-action-pypi-publish`, which also calls `actions/setup-python`
- `github/codeql-action/init`, `github/codeql-action/analyze`, `github/codeql-action/upload-sarif`
- `ossf/scorecard-action`

Before adding an action to a workflow, add it to the list, together with any action it calls. Otherwise the run fails.

`test.yml` is active. Its `pytest on macOS (Python 3.12)` job runs on a standard GitHub-hosted runner and is not a required check.

## Pinned build tools

These live in the repository, not in the GitHub settings.

- **uv.** Every `setup-uv` step sets `version` and `checksum`. The checksum is the SHA-256 of the release archive the runner downloads: `uv-x86_64-unknown-linux-gnu.tar.gz` on Linux, `uv-aarch64-apple-darwin.tar.gz` in the macOS job. Change version and checksums together.
- **Lockfile.** The `pytest` jobs use `--locked`, so they fail when `uv.lock` does not match `pyproject.toml`. `fresh-install` and `mcp-2x` resolve without the lockfile on purpose.
- **Local installation.** uv, Python and the packages it uses are pinned in `scripts/local-install.json`, see [versions of this fork](../RELEASING.md#change-what-is-installed).
- **Wheel build.** The build backend and its dependencies are in `build-constraints.txt`, with hashes. To update them, edit `build-constraints.in` and run the command in the header of `build-constraints.txt` with `--upgrade`. Nothing publishes the wheel, and the local installation doesn't use it.

To try the build:

```bash
uv build --no-cache --build-constraints build-constraints.txt --require-hashes -o "$(mktemp -d)"
```

## Verify

Use a `gh` login with admin access to the repository: `bypass_actors` is only returned to users who can edit the ruleset.

```bash
REPO=istefox/applemusic-mcp-secure

# List the rulesets and note their ids
gh api "repos/$REPO/rulesets" --jq '.[] | {id, name, target, enforcement}'

# Inspect one ruleset: replace RULESET_ID, run once per id
gh api "repos/$REPO/rulesets/RULESET_ID" --jq '{name, target, enforcement, bypass_actors, conditions, rules}'

# Rules in effect on main
gh api "repos/$REPO/rules/branches/main"

# Workflow states
gh api "repos/$REPO/actions/workflows" --jq '.workflows[] | {path, state}'

# Actions policy, then the allowed actions
gh api "repos/$REPO/actions/permissions"
gh api "repos/$REPO/actions/permissions/selected-actions"

# Latest CodeQL run on main
gh run list -R "$REPO" -w codeql.yml -b main -L 1

# Dependabot alerts: 204 when enabled, 404 when disabled
gh api -i "repos/$REPO/vulnerability-alerts"

# Dependabot security updates
gh api "repos/$REPO/automated-security-fixes"
```

Expected:

- Both rulesets have `enforcement: "active"` and an empty `bypass_actors`.
- The `branch` ruleset has the rules `pull_request` (`required_approving_review_count: 0`), `required_status_checks` (the six checks above), `non_fast_forward` and `deletion`.
- The `tag` ruleset covers `refs/tags/v*` and has the rule `creation`.
- `release.yml` and `publish.yml` have the state `disabled_manually`; `scorecard.yml` has the state `disabled_fork`; `codeql.yml` and `test.yml` are `active`. GitHub also lists its own `dynamic/dependabot/` workflows.
- `actions/permissions` returns `"enabled": true`, `"allowed_actions": "selected"` and `"sha_pinning_required": true`. `selected-actions` returns `false` for `github_owned_allowed` and `verified_allowed`, and in `patterns_allowed` the 13 actions above, each followed by `@*`.
- The latest CodeQL run succeeded for both `analyze (python)` and `analyze (actions)`.
- `vulnerability-alerts` returns 204 and `automated-security-fixes` returns `"enabled": true`.

## Roll back

Each step is independent. Undo only what you need.

```bash
REPO=istefox/applemusic-mcp-secure

# Delete a ruleset: replace RULESET_ID
gh api -X DELETE "repos/$REPO/rulesets/RULESET_ID"

# Re-enable a workflow
gh api -X PUT "repos/$REPO/actions/workflows/scorecard.yml/enable"

# Allow every action again, without requiring a full commit SHA
gh api -X PUT "repos/$REPO/actions/permissions" -F enabled=true -f allowed_actions=all -F sha_pinning_required=false

# Turn off CodeQL (use /enable to turn it back on)
gh api -X PUT "repos/$REPO/actions/workflows/codeql.yml/disable"

# Turn off Dependabot security updates
gh api -X DELETE "repos/$REPO/automated-security-fixes"

# Turn off Dependabot alerts; security updates depend on them
gh api -X DELETE "repos/$REPO/vulnerability-alerts"
```

The pinned build tools are ordinary file changes: revert the pull request that introduced them.

Keep `release.yml` and `publish.yml` disabled: see [versions of this fork](../RELEASING.md).
