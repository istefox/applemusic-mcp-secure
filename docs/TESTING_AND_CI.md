# Testing and CI

How to check a change to this fork. The tests need no Apple account, no credential and no real music library.

## What is checked, and where

| Control | Where | How |
|---|---|---|
| Permission levels, capability matrix, status text | Test suite | Every level name, a missing one and every refused setting; each status row for each set of credentials |
| Refusal before any effect | Test suite | Stand-ins for the network and for `osascript` record each attempt, so a test can show that there was none |
| Network rules | Test suite | Approved and refused addresses, redirects, page links, headers, proxies and saved logins, with made-up credentials |
| Personal data online | Test suite | A saved token and one in the environment have no effect. The rule for a future sign-in is tested with a hand-built record that no setting can produce |
| Programs | Test suite | The only program is `osascript`, by full path, with separate arguments and no shell |
| Files | Test suite | Temporary folders, with links and names that lead outside, and a file outside that must not change |
| Default installation | Disposable macOS VM | Install without the optional packages, start the server, read `status` and check that no browser was added |
| macOS permission question | Disposable macOS VM with a desktop session | Start with no settings, list the tools and read `status`: no question. Then `playlist(action="list")`: one question, for Music |

The tests of the access rules are in `tests/test_access_boundaries.py`. Tests that take the `production_level` fixture start from the real startup path. The other tests use a record with every route on, so that the disabled code kept from upstream stays tested. They say nothing about what the server may reach.

## Run the suite

Use a disposable macOS VM: [the baseline](baseline.md) explains how to create it, block its network, copy the code in and delete it. Then, inside the VM:

```bash
export UV_OFFLINE=1 UV_LOCKED=1
unset TEST_API TEST_UI
uv run --no-sync pytest tests/test_access_boundaries.py -q -rs --tb=short
uv run --no-sync pytest tests/ -q -rs --tb=short --cov=applemusic_mcp --cov-report=term-missing
uv run --no-sync python scripts/check_versions.py
```

- The default selection leaves out the `slow`, `ui` and `ui_live` tests. `TEST_API` and `TEST_UI` turn on tests against a real account and the real app: keep them unset.
- Coverage must stay at 90% or more.
- Compare the totals and the skipped tests with [the baseline](baseline.md), and explain each new skip.
- Don't remove, skip or loosen a test to make a change pass. If the behavior changed on purpose, say so in the pull request, with the list of the tests that changed.

## Check the permission question

The simulated tests can't show what macOS asks. Use a fresh VM where nobody has answered for Music yet, in its desktop session, with the network blocked and only made-up data. Don't answer the question: take a screenshot inside the VM and let the read end by itself. A locked session, or a VM where the question was already answered, proves nothing.

Delete the VM when you are done, and leave the template as it was.

## GitHub Actions

| Workflow | What it runs |
|---|---|
| `tests` | The suite on Linux with Python 3.10 to 3.13 and on macOS with Python 3.12, a default `pip` install, and the suite with MCP 2.x |
| `CodeQL` | Analysis of the Python code and of the workflows |

Both run on pull requests to `main`, drafts included, and on pushes to `main`. The release and publishing workflows are disabled in this fork and have no publishing steps, see [versions of this fork](../RELEASING.md). They use standard hosted runners and no Apple credential. Everything in a pull request, logs included, is public.

Before a merge, check that the runs belong to the current head of the pull request and that every required job passed. Results of an earlier commit don't count. The settings of the repository are in [fork repository settings](fork-repository-settings.md).
