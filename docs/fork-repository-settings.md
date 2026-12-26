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

**Disabled workflows.** `release.yml` and `publish.yml` are disabled manually in the repository's Actions settings, so the fork does not publish releases or packages. `scorecard.yml` and `codeql.yml` have scheduled runs, which GitHub disables by default on forks; they have not been enabled. Neither is a required check. `test.yml` is active.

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
```

Expected:

- Both rulesets have `enforcement: "active"` and an empty `bypass_actors`.
- The `branch` ruleset has the rules `pull_request` (`required_approving_review_count: 0`), `required_status_checks` (the six checks above), `non_fast_forward` and `deletion`.
- The `tag` ruleset covers `refs/tags/v*` and has the rule `creation`.
- `release.yml` and `publish.yml` have the state `disabled_manually`; `scorecard.yml` and `codeql.yml` have the state `disabled_fork`; `test.yml` is `active`.

## Roll back

Each step is independent. Undo only what you need.

```bash
REPO=istefox/applemusic-mcp-secure

# Delete a ruleset: replace RULESET_ID
gh api -X DELETE "repos/$REPO/rulesets/RULESET_ID"

# Re-enable a workflow: release.yml, publish.yml or scorecard.yml
gh api -X PUT "repos/$REPO/actions/workflows/scorecard.yml/enable"
```

Read [RELEASING.md](../RELEASING.md) before re-enabling `release.yml` or `publish.yml`: once active, `release.yml` runs on every push to `main`.
