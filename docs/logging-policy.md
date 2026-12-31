# Logging policy

What the server writes about its own work, where, for how long, and how to remove it. The server sends none of it over the network. Your MCP client can save the error output, and receives the audit rows when `config` is asked for them, so its own rules and those of the assistant's provider apply there.

| | Diagnostic log | Audit log |
|---|---|---|
| Purpose | Find out why something failed | See what the server changed |
| Destination | stderr, which your MCP client may save | `audit_log.jsonl` in the cache directory |
| Content | Operation, status, error type | Action, outcome, counts, opaque IDs, UTC time |
| Retention | Set by the MCP client | 30 days |

stdout carries only the MCP protocol.

## What is never written

These are removed from log messages, exceptions, tracebacks and audit rows, at every level including `DEBUG`:

- `Authorization` and `Cookie` / `Set-Cookie` headers, bearer tokens and JWTs
- the Music User Token and every other credential the process has read or stored
- values labelled as a token, secret, password, credential or key; private keys; user names and passwords in URLs
- paths inside a home directory, or that carry the user name

A value is replaced whole, by `[REDACTED]` or `[PATH]`. No part of it is kept, not even the last characters. If a message can't be checked, it is not written.

Error text from Apple's web API, the browser and Safari engines, request setup, sign-in and the file operations of the `config` tool goes through the same rules before it appears in a tool response. `config(action="info")` shows file locations as `~/...`, or with `[PATH]` in place of a directory that names a user.

### Credentials from the Keychain

The rules above don't depend on where a credential comes from. For those in the login keychain, the server also limits where the value can be:

- **One operation.** A tool call or a command that reads the Music User Token knows its value only until it ends. During that time the value is replaced wherever it appears, with or without a label. After that the server no longer holds it, so there is nothing left to write. The private key is dropped as soon as it has signed a token. The key and the signed tokens are recognised by their shape at any time.
- **One developer token.** It stays in memory between requests, for one hour at most, and belongs to the running server or to the single command. It is dropped when that ends.
- **Errors.** An unexpected error in a tool, or in a command other than `serve`, is reported with its redacted text only. The original error, its cause and its traceback don't reach the MCP client or the terminal.

At level `music` no status report opens the keychain. At level `api` it checks whether the private key is there: `config(action="status")`, or `APPLEMUSIC_LEVEL=api applemusic-mcp-secure status` in a terminal.

## Errors from Apple

A failed request is logged with the operation, the UTC time, the duration and the HTTP status. From Apple's answer only three fields are used: the numeric error code, the title and the error identifier, each one only if it has the expected format and holds nothing to redact. The body and its `detail` text are never written. If the answer can't be read, the HTTP status is reported alone.

## Audit log

Each line is one JSON object. This one is from an earlier version that could still write:

```json
{"timestamp": "2026-06-15T12:00:00+00:00", "action": "add_to_playlist", "outcome": "ok", "details": {"playlist": "[hidden]", "playlist_id": "p.AbC123", "tracks": ["[hidden]", "catalog_id:1440857781"], "via": "api"}}
```

`outcome` is `ok`, `partial` or `error`, as far as the operation reported it.

**Names are off by default.** Track, artist and playlist names, and any other free text, appear as `[hidden]`. That includes a name made only of digits: a value counts as an ID only when its field is an ID field (`playlist_id`) or the server labelled it (`catalog_id:`). To record and show them, set `APPLEMUSIC_AUDIT_NAMES=1` (also `true`, `yes` or `on`) in the server's environment. Credentials stay redacted either way.

The setting applies when a row is written and again when it is shown. Turning it off therefore also hides names recorded earlier, but they stay in the file until the row expires or the log is cleared. A row written with names off doesn't get them back when the setting is turned on. Rows from earlier versions stay readable and are filtered in the same way when shown; the file is not migrated.

**State of the hosting app.** `host_state` says whether the app that runs the server had the macOS permission for interface control when a change was approved. Its only values are `absent` and `present`; anything else is written as `[hidden]`. `absent` is about that app alone, and does not prove that a person answered. The field is in the file only: `config(action="audit-log")` returns the row without it, whatever the setting for names. This version writes no such row, because it changes nothing in Apple Music.

**Retention is 30 days**, for the current file and its copy. It is applied whenever the log is read or written. There is no timer, so while the server is not in use an expired row can stay on disk until the next read or write; it is never shown. A row without a readable date is treated as expired.

**Size.** Each file holds at most 10 MiB. When the current file is full it becomes `audit_log.jsonl.1`, replacing the previous copy, so the log never takes more than 20 MiB. A single row that wouldn't fit is reduced to its action, outcome and time.

**Access.** On macOS and Linux the directory has mode `0700` and the files `0600` from the moment they are created. Files from earlier versions are corrected on the next read or write. On Windows the permissions of your user profile apply.

**Deletion.** MCP cannot clear the audit log. Automatic expiry and rotation continue on normal audit access. A refused operation produces a fixed diagnostic on stderr, subject to filtering and client retention. It adds no audit row.

## For contributors

- Get a logger with `redaction.get_logger(__name__)`, never with `logging.getLogger`. A test checks this.
- Pass exception text through `redaction.safe_text` before returning it from a tool.
- Register a new kind of credential with `redaction.register_secret` where it is read. This works only inside `redaction.operation()`, which every tool call has. Never open one around something that lasts as long as the server.
- A new audit detail that is neither a number nor an ID is hidden until its fixed values are added to the allowlist in `audit_log.py`.
