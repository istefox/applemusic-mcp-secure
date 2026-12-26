# Fork repository settings

These controls live in the GitHub settings of `istefox/applemusic-mcp-secure`, not in the code. The workflow files are unchanged, so the fork stays aligned with upstream.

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

**Disabled workflows.** `release.yml` and `publish.yml` are disabled manually in the repository's Actions settings, so the fork does not publish releases or packages. `scorecard.yml` has a scheduled run, which GitHub disables by default on forks; it has not been enabled.

**Code scanning.** `codeql.yml` is enabled. It analyzes the Python source and the workflows on every push and pull request to `main`, weekly, and on demand. It is not a required check. GitHub's default CodeQL setup stays off: the workflow replaces it.

**Dependabot.** Alerts and security updates are enabled. [`.github/dependabot.yml`](../.github/dependabot.yml) turns off routine version updates, so Dependabot opens pull requests only for security updates.

`test.yml` is active.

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
- The latest CodeQL run succeeded for both `analyze (python)` and `analyze (actions)`.
- `vulnerability-alerts` returns 204 and `automated-security-fixes` returns `"enabled": true`.

## Roll back

Each step is independent. Undo only what you need.

```bash
REPO=istefox/applemusic-mcp-secure

# Delete a ruleset: replace RULESET_ID
gh api -X DELETE "repos/$REPO/rulesets/RULESET_ID"

# Re-enable a workflow: release.yml, publish.yml or scorecard.yml
gh api -X PUT "repos/$REPO/actions/workflows/scorecard.yml/enable"

# Turn off CodeQL (use /enable to turn it back on)
gh api -X PUT "repos/$REPO/actions/workflows/codeql.yml/disable"

# Turn off Dependabot security updates
gh api -X DELETE "repos/$REPO/automated-security-fixes"

# Turn off Dependabot alerts; security updates depend on them
gh api -X DELETE "repos/$REPO/vulnerability-alerts"
```

Read [RELEASING.md](../RELEASING.md) before re-enabling `release.yml` or `publish.yml`: once active, `release.yml` runs on every push to `main`.
