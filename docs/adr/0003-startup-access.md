# ADR 0003: Server access at startup

- **Status:** Accepted on 2026-12-27
- **Date:** 2026-12-27
- **Backlog item:** AM-007
- **Scope:** what the server may reach, who decides it and when. It builds on [ADR 0001](0001-credential-storage-and-access-routes.md) (credentials and routes) and [ADR 0002](0002-write-confirmation.md) (write confirmation).

## Decision in short

1. The user sets what the server may reach, before it starts. Nothing changes it while the server runs.
2. With no setting the server reaches Music.app only, without the network.
3. A capability that is off is refused before anything happens, and the answer names it and gives the reason.
4. The network, other programs and files each pass through one module that enforces the rules.

The labels REQ-01 to REQ-07 are the ones the source code cites. They match the acceptance criteria AC1 to AC7 of AM-007.

## Permission level (REQ-01, REQ-02, REQ-03)

One record is resolved at startup and then frozen. `serve --level` wins over `APPLEMUSIC_LEVEL`, and a missing value means `music`. Names are trimmed and lowercased; an empty or unknown one stops the start. `web` and `full` mean `api` and give one warning on standard error, which keeps standard output for MCP messages.

The only increase on offer is the network, with `api`. No setting turns on a browser, clicks in apps, playback control or changes. `--allow-ui` and an affirmative `APPLEMUSIC_ALLOW_UI` stop the start with the reason. `APPLEMUSIC_BROWSER_NO_SANDBOX` and `APPLEMUSIC_USER_TOKEN` have no effect.

The read-only policy is applied first, then the level, the system and the stored credential. The same table decides which tools are listed, how they are described and which calls are refused. A refused call ends before any probe, cache change or attempt with another engine.

The [capability matrix](../configuration.md#capability-matrix) lists each capability with its purpose, what it needs and the reason for its default. `status` reports the same facts from the settings and the server's own files only: it opens no app, sends no request and asks macOS nothing, so it states that a permission is required and never that it is granted. It also works when a setting is invalid, to help find the mistake.

The Automation permission belongs to the app that starts the server, so it can cover other programs that app starts.

## Personal data online

ADR 0001 (D3) admits a Music User Token only from a sign-in that passed the gate of its section 7.3. No such sign-in exists yet, so reads of personal data online are off at every level:

- a user token found in a file or in the environment is not used, because nothing records where it came from;
- addresses under `/v1/me` are refused;
- Music.app and catalog reads work without it.

`personal_station` stays refused even after that gate. Its only address is in the catalog, and the user token is never sent outside `/v1/me`. A request without the token would answer about nobody, so none is made, and there is no fallback.

AM-003B owns the credentials and the sign-in. The transport already holds the contract it will rely on, tested with made-up tokens: the user token leaves only for `/v1/me` and what is below it.

## Network (REQ-04)

Every request goes through one internal transport:

- GET only, over HTTPS on port 443, with certificates verified;
- `itunes.apple.com/search` with public search fields and no credential, or `api.music.apple.com/v1/` with the developer token;
- the address is checked before the request is built and again on what is about to be sent, page links included;
- a redirect is always a refusal;
- proxies, saved logins, cookies and extra headers from the environment or the caller are not used.

At `music` nothing is sent and no name is looked up. Other HTTP clients in the process are refused. This covers the server's own requests, not those of Music.app or of the package installer. The server opens no listener. Only the sign-in of AM-003B may open one, from the command line, on 127.0.0.1 and for at most 20 minutes.

## Programs (REQ-05)

One module starts one program, `/usr/bin/osascript`, with separate arguments, without a shell and with a time limit. It runs only reviewed scripts for Music.app, and data is kept apart from the instructions. Nothing is started at import, at startup or by `status`.

[ADR 0002](0002-write-confirmation.md) adds three uses, and only for a server started in write mode. `osascript` also draws the approval window, with one constant script and the text as an argument. A second program, the Python interpreter of the server, runs one fixed file of this package that reads two macOS permissions of the app that runs the server: at startup, and around each approval. It gets no data and a limit of 2 seconds, and less while the window is open (ADR 0002, Loop). Last, `osascript` runs the constant scripts of `music_app.py`, which read the library for a request and make the approved change. Names and IDs are arguments, and each program has a limit of its own.

## Files (REQ-06)

State lives in dedicated folders, by default `~/.config/applemusic-mcp`, `~/.cache/applemusic-mcp` and `~/.applemusic-mcp`, or in folders the user names at startup. They are fixed at startup. Shared folders, links and names that lead elsewhere are refused; folders and files are private to the user; files are replaced as a whole. `reset` deletes only the sign-ins and `config.json`. `reset --all` deletes whole folders, a browser profile in them included, but only folders that this version created and marked and that hold nothing else; otherwise it deletes nothing. On a system without the file operations this needs, Windows among them, the server does not start.

## Replay and explicit labels (REQ-07)

Replay is read from the `Replay YYYY` playlists in Music.app, whatever credentials are stored, and a missing playlist is reported as missing. An explicit or clean label comes from the cache or from a bounded lookup of a single track in the catalog. A track with no match stays unknown. Bulk labels and the latest official Replay belong to AM-014.

## Consequences

- An installation that set no level used to have every route. It now has Music.app only.
- Off the Mac only the catalog and the public search are left, at `api`. Playlists, the library and playback are not available there; `library` is still offered for snapshots saved earlier.
- The checks of ADR 0002 are unchanged, and a level alone never allows a write. The rule for the confirmation window is in [Programs](#programs-req-05).
- The code of the disabled routes stays, behind the checks, to keep merges from upstream small.

## Alternatives considered

- **Keep `web` and `full` as they were.** Rejected: it keeps access to the interface without an explicit choice.
- **One switch for each engine.** Rejected: it creates combinations nobody tests.
- **Only wrap the HTTP library.** Rejected: it misses other ways out. One module for each boundary costs more work and is easier to check.

These controls rely on the server's own code and on the client configuration. They are not an operating system sandbox.

## Rollback

Stop the server. For a problem with the network only, restart it at `music` and check a local read. For a problem with a local control, keep it stopped and correct or revert the change through a reviewed pull request. An older version with wider defaults is not a way to recover.
