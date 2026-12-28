# Security Policy

## Reporting a vulnerability

Please report security issues privately via [GitHub Security Advisories](https://github.com/epheterson/applemusic-mcp/security/advisories/new) (or open a minimal issue asking for a private channel — don't include details publicly). You'll get an acknowledgement as soon as possible.

## What this server stores, and where

This is a **local** stdio MCP server. It talks to Apple Music on your behalf and holds the credentials needed to do so. Nothing is sent anywhere except Apple's own endpoints (`amp-api.music.apple.com`, `api.music.apple.com`, `music.apple.com`) and, for catalog resolution, the public iTunes Search API.

- **Credentials** are the MusicKit private key and the Music User Token. They are stored **only in the macOS login keychain**, as items of this project. There is no file, no setting and no fallback that puts them anywhere else. If the keychain is locked, refuses an item, or can't be checked, the operation stops and says so. On Windows and Linux no credential can be stored.
- **One change at a time.** Saving and deleting take turns, also between processes, so a failed save can't undo another one. If a change can't get its turn within 10 seconds, it stops and nothing is changed. Changes made with other programs, such as Keychain Access, don't take part in this.
- **Who can read them.** The items belong to the Python interpreter signed for this project. Another Python is refused before the keychain is asked.
- **Developer tokens** are made from the private key when needed, live for up to one hour, and stay in memory.
- **Only the command line** saves or deletes credentials. The MCP server reads them.
- **Your `.p8` file** is read once by `import-key` and not changed. Delete it yourself afterwards, together with its copies in backups and synced folders.
- **Files from earlier versions** (`developer_token.json`, `music_user_token.json` and similar) are not used, and the server never opens them. `applemusic-mcp-secure migrate-legacy` shows them and removes those you confirm, only in a terminal and only in the folders of this application ([details](docs/configuration.md#credentials-left-by-an-earlier-version)). At startup the server checks whether such names exist and, if so, prints that command.
- **The Chrome profile** of an earlier version (`~/.applemusic-mcp/chrome`) can hold a session with music.apple.com. The server never opens it, and `migrate-legacy` can remove its cookies.
- The **audit log** (`~/.cache/applemusic-mcp-secure/audit_log.jsonl`) records actions (e.g. "deleted playlist X") and library content — never tokens, cookies, or headers.

To delete the credentials and `config.json`: `applemusic-mcp-secure reset`. It asks first, because the keychain may hold the only copy of your private key. The full uninstall, `reset --all --force`, deletes them too ([deleting local data](docs/configuration.md#deleting-local-data)), except when the config directory no longer exists: then it leaves the keychain alone and says so. Deleting is not revoking: the command also says how to revoke each credential with Apple, and a server that is already running can use its current developer token for up to one hour.

## Signing in

`applemusic-mcp-secure login` is **not available in this version yet**. The page it will use is in the code, switched off, until it has been checked with Apple's real service. No option turns it on.

Tokens are no longer taken from Apple's web player or from a signed-in browser.

## Hardening notes

- Browser features (playback, queue) drive a **local** Chrome via Playwright. The server never opens a network-listening port.
- User input routed into AppleScript is escaped. Values passed to the Chrome/Playwright engine are sent as `page.evaluate` arguments rather than interpolated into a script body. The Safari engine does interpolate JS into an AppleScript literal, where the value is `json.dumps`-encoded (with `ensure_ascii`, so line separators stay escaped) and then AppleScript-quoted.

## Supported versions

Fixes land on the latest released version. Please update before reporting.
