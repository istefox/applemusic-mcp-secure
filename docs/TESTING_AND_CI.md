# Testing and CI

How to check a change to this fork. The tests need no Apple account, no credential and no real music library.

## What is checked, and where

| Control | Where | How |
|---|---|---|
| Permission levels, capability matrix, status text | Test suite | Every level name, a missing one and every refused setting; each status row for each set of credentials |
| Refusal before any effect | Test suite | Stand-ins for the network and for `osascript` record each attempt, so a test can show that there was none |
| Network rules | Test suite | Approved and refused addresses, redirects, page links, headers, proxies and saved logins, with made-up credentials |
| Personal data online | Test suite | A saved token and one in the environment have no effect. The rule for a future sign-in is tested with a hand-built record that no setting can produce |
| Programs | Test suite | The server starts only `osascript`, by full path, with separate arguments and no shell. In write mode it also starts its own Python, with one fixed file that reads two permissions. The reads and writes of a confirmed change run against a made-up program, which also hangs, fails and sends wrong answers. On macOS in CI, the script that lists the playlists also runs on made-up records, some without a property, and sends nothing to Music.app. No test shows how the real Music.app behaves |
| Files | Test suite | Temporary folders, with links and names that lead outside, and a file outside that must not change |
| A whole session | Test suite | The real server in a child process, with stand-ins for Music.app, the network and the keychain. It lists the tools, reads, refuses, repeats, gets a request while another one waits for its answer, fails and recovers. Two sessions of one user are also at work at the same moment. Each effect is compared with the targets that a read may have |
| Secrets in the output | Test suite | Made-up secrets, searched for in the answers, the diagnostics, the files and their names, the arguments, the environment, the scripts and the addresses. A file counts with what each writing left in it, also when it is overwritten, replaced or removed before the end. No place may hold one. A sample shows that the search works in each place |
| Tools offered to a client | Test suite | The tools, their options and their hints for each level, compared with `docs/baseline/tool-inventory.json`. Each difference is written out in the test |
| Default installation | Disposable macOS VM | Install without the optional packages, start the server, read `status` and check that no browser was added |
| macOS permission question | Disposable macOS VM with a desktop session | Start with no settings, list the tools and read `status`: no question. Then `playlist(action="list")`: one question, for Music |

The tests of the access rules are in `tests/test_access_boundaries.py`. Tests that take the `production_level` fixture start from the real startup path. The other tests use a record with every route on, so that the disabled code kept from upstream stays tested. They say nothing about what the server may reach.

The last three controls of the test suite are in `tests/test_readonly_release.py`. The child process and its stand-ins are in `tests/readonly_support.py`. The child refuses to start a program, look up a name, open a connection or load the keychain, and reports each attempt.

Some limits of these tests:

- A read is about plain test data: a song with a fixed name, and fixed words to search for. They are not among the made-up secrets, and the test names the places where each has to be: the song in the answers and in the private cache, the words in the scripts and the addresses. A second session has a made-up secret in place of the song. There the same search has to find it, in the answers, in the cache and in the file that became the cache.
- Two requests are with the server before it answers either: the first one is held at its exit until both have arrived. Each gets its own answer. The server then does the work of one after the other: that is how the installed version of the MCP package runs these tools. Work that really overlaps is checked with two sessions, each held in the middle of a read.
- A file is read back after each writing, also when the same opening overwrites it. What never leaves the buffer of a file object was not written, and is not looked at. A writing that Python code can't see, such as one through mapped memory, shows only in what the file holds at the next look.

## Run the suite

Use a disposable macOS VM: [the baseline](baseline.md) explains how to create it, block its network, copy the code in and delete it. Then, inside the VM:

```bash
export UV_OFFLINE=1 UV_LOCKED=1
unset TEST_API TEST_UI
uv run --no-sync pytest tests/test_access_boundaries.py -q -rs --tb=short
uv run --no-sync pytest tests/test_readonly_release.py -q -rs --tb=short
uv run --no-sync pytest tests/ -q -rs --tb=short --cov=applemusic_mcp --cov-report=term-missing
uv run --no-sync python scripts/check_versions.py
```

- The default selection leaves out the `slow`, `ui` and `ui_live` tests. `TEST_API` and `TEST_UI` turn on tests against a real account and the real app: keep them unset.
- To show that no test needs another one, run the suite again with `AM009_REVERSE=1`, which reverses the order, and with `-n 2 --dist load`, which uses two workers with a temporary home each. The same tests must pass.
- Coverage must stay at 90% or more.
- Compare the totals and the skipped tests with [the baseline](baseline.md), and explain each new skip.
- Don't remove, skip or loosen a test to make a change pass. If the behavior changed on purpose, say so in the pull request, with the list of the tests that changed.

## Check the permission question

The simulated tests can't show what macOS asks. Use a fresh VM where nobody has answered for Music yet, in its desktop session, with the network blocked and only made-up data. Don't answer the question: take a screenshot inside the VM and let the read end by itself. A locked session, or a VM where the question was already answered, proves nothing.

Delete the VM when you are done, and leave the template as it was.

## Check the reads of write mode

Only for the owner of the Mac, before a trial of `serve --allow-writes`. No test and no CI job runs it against Music.app. In the folder of the commit to try, with Python 3.10 or later:

```bash
python3 -I scripts/check_music_reads.py --read-my-library
```

It runs the three read scripts of write mode one time each: the playlists, the tracks of the shortest normal playlist that has some, and the first of those songs. It can start no other script, so it changes nothing. It opens Music if it is closed, and macOS can ask for permission to control it. It prints only this, with no name and no ID, and saves nothing:

```text
playlists: ok
track_ids: ok
song: ok
```

Instead of `ok`, a line can say `failed` with a reason or an error number such as `error -1728`, `nothing found`, or `not run` if an earlier read gave it nothing to work on. The exit code is 0 only with three times `ok`. This says that the reads work on that library. It says nothing about the two writes.

## GitHub Actions

| Workflow | What it runs |
|---|---|
| `tests` | The suite on Linux with Python 3.10 to 3.13 and on macOS with Python 3.12, a default `pip` install, and the suite with MCP 2.x |
| `CodeQL` | Analysis of the Python code and of the workflows |

Both run on pull requests to `main`, drafts included, and on pushes to `main`. The release and publishing workflows are disabled in this fork and have no publishing steps, see [versions of this fork](../RELEASING.md). They use standard hosted runners and no Apple credential. Everything in a pull request, logs included, is public.

Before a merge, check that the runs belong to the current head of the pull request and that every required job passed. Results of an earlier commit don't count. The settings of the repository are in [fork repository settings](fork-repository-settings.md).
