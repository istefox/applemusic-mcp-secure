# Security Policy

## Reporting a vulnerability

**This fork has no private channel for reports** (checked on 2026-12-28). It is kept for its owner's personal use and offers no support. Don't put the details of a vulnerability in anything public, such as a pull request or a comment.

If the problem also affects the original project, report it there, through [its private advisory form](https://github.com/epheterson/applemusic-mcp/security/advisories/new). That form is not for problems that exist only in this fork.

## What this server stores, and where

This is a **local** stdio MCP server that only reads, unless you start it in [write mode](#write-mode). At level `music` it uses no network. At level `api` it sends requests only to `itunes.apple.com/search` and `api.music.apple.com/v1/`, never to the addresses that hold personal data ([network](docs/configuration.md#network)). Its answers go to your MCP client, which passes them to the assistant's provider: this server has no say in what they keep.

- **Credentials** are the MusicKit private key and the Music User Token. They are stored **only in the macOS login keychain**, as items of this project. There is no file, no setting and no fallback that puts them anywhere else. If the keychain is locked, refuses an item, or can't be checked, the operation stops and says so. On Windows and Linux no credential can be stored.
- **One change at a time.** Saving and deleting take turns, also between processes, so a failed save can't undo another one. If a change can't get its turn within 10 seconds, it stops and nothing is changed. Changes made with other programs, such as Keychain Access, don't take part in this.
- **Who can read them.** The items belong to the Python interpreter signed for this project. Another Python is refused before the keychain is asked.
- **Developer tokens** are made from the private key when needed, live for up to one hour, and stay in memory.
- **Only the command line** saves or deletes credentials. The MCP server reads them.
- **Your `.p8` file** is read once by `import-key` and not changed. Delete it yourself afterwards, together with its copies in backups and synced folders.
- **Files from earlier versions** (`developer_token.json`, `music_user_token.json` and similar) are not used, and the server never opens them. `applemusic-mcp-secure migrate-legacy` shows them and removes those you confirm, only in a terminal and only in the folders of this application ([details](docs/configuration.md#credentials-left-by-an-earlier-version)). At startup the server checks whether such names exist and, if so, prints that command.
- **The Chrome profile** of an earlier version (`~/.applemusic-mcp/chrome`) can hold a session with music.apple.com. The server never opens it, and `migrate-legacy` can remove its cookies.
- The **audit log** (`~/.cache/applemusic-mcp-secure/audit_log.jsonl`) records actions, outcomes and identifiers. Names are hidden unless you turn them on. Credentials are filtered out ([logging policy](docs/logging-policy.md)).

To delete the credentials and `config.json`: `applemusic-mcp-secure reset`. It asks first, because the keychain may hold the only copy of your private key. The full uninstall, `reset --all --force`, deletes them too ([deleting local data](docs/configuration.md#deleting-local-data)), except when the config directory no longer exists: then it leaves the keychain alone and says so. Deleting is not revoking: the command also says how to revoke each credential with Apple, and a server that is already running can use its current developer token for up to one hour.

## Signing in

`applemusic-mcp-secure login` is **not available in this version yet**. The page it will use is in the code, switched off, until it has been checked with Apple's real service. No option turns it on.

Tokens are no longer taken from Apple's web player or from a signed-in browser.

## Write mode

`serve --allow-writes` lets the server create a playlist and add tracks to one. Each change needs your approval in a window on this Mac. At most 25 tracks go in at a time, and nothing is ever deleted. Without that option none of this is loaded.

**What the approval doesn't prove.**

- **A program can approve in your place** if it has the macOS permission to control the interface. If the app that runs the server has it, the window says so. The server can't see the permission of other programs, and it can miss a change of that permission. Don't give it to the app that hosts your assistant, unless you need it for something else.
- **A shell started by the same app** normally shares its permission to control Music. It can change your library without this server and without any window.
- **A service started inside the open graphical session** can't be told apart from a program that you started. A session over the network is refused.
- **Someone else at your unlocked Mac** can approve.

**What else to know.**

- There is no limit on the total number of operations.
- The rows of the audit log last 30 days.
- The server can't undo a change. If Music.app doesn't answer, the result is `unknown`: the change may have been made, and the server doesn't repeat it.
- How the window behaves when the server is stopped completely while it is open is still to be proved on a real Mac.

**Press `Cancel` in a window that you did not ask for.**

## Hardening notes

- **Reads only.** An action that isn't classified as a read is refused before it starts, at every level. [Write mode](#write-mode) adds two, each with an approval.
- **Two routes.** Safari, Chrome and clicking inside apps are disabled, and no setting turns them on. The server opens no listening port.
- **AppleScript.** Only reviewed read templates are run, and what the user or the assistant writes is escaped before it goes into one. The scripts of write mode are constant and get it as an argument.
- **Names are data.** Names of songs, artists and playlists are marked as data that must not be followed as instructions. An assistant can still be misled by one.
- **Installation.** Every download has a SHA-256 in the reviewed commit, and `verify` compares the installed files with it ([what this does and doesn't protect against](docs/local-install.md#what-this-does-and-doesnt-protect-against)).

These limits are about this server. They can't protect a Mac or a client that is already compromised, or limit another tool that your assistant can use.

## Supported versions

There are no releases. Only the current `main` of this fork gets fixes, and an installed copy doesn't update itself: [review and install the newer commit](docs/local-install.md#go-to-another-version).
