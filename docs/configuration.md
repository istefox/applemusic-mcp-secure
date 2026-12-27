# Configuration and access

What the server may reach is settled once, when it starts, by the settings in your MCP client's config. No tool call, saved preference or later change of the environment widens it. To change it, edit the config and restart the client.

This page describes this fork. It is read-only and has two routes: Music.app on your Mac, and Apple's official services over the internet when you choose level `api`.

## Permission level

| `--level` | What it can reach |
|---|---|
| `music` (the default) | Music.app on this Mac. No network. |
| `api` | The same, plus Apple's public iTunes Search and, with a stored MusicKit key, the catalog of the official Apple Music API |

- `serve --level` wins over the `APPLEMUSIC_LEVEL` variable. With neither, the level is `music`.
- Capital letters and spaces around the name don't matter. An empty or unknown level stops the start with an error.
- `web` and `full` are old names. They now mean `api`, and the server says so once on its error output. They don't turn on a browser or clicking in apps.
- `--allow-ui` and `APPLEMUSIC_ALLOW_UI=1` stop the start: control of the interface is disabled in this version. `APPLEMUSIC_ALLOW_UI=0` is accepted.
- `APPLEMUSIC_BROWSER_NO_SANDBOX` has no effect, because Chrome is never started.

At `api`, what a read can use depends on the credentials already stored:

| Stored credential | What it adds |
|---|---|
| None | Song search in the public iTunes Search service |
| MusicKit private key (`applemusic-mcp-secure import-key`) | The official catalog: albums, artists, charts, genres, matching by ISRC |

Your personal data online (recently played, recommendations, the library without a Mac) is disabled at every level. A Music User Token is not used, wherever it was saved, and `APPLEMUSIC_USER_TOKEN` has no effect: the server says so at startup, without printing the value. See [signing in](sign-in.md#your-account-data).

## Capability matrix

"Default" is a server started with no settings. "Necessary" is about the local reads it offers.

| Capability | Purpose and representative caller | Permission or prerequisite | Necessary | Default and reason |
|---|---|---|---|---|
| Automation | Music library via applescript.get_playlists | Launcher → Music.app Automation | Yes | On demand for native reads only |
| Accessibility | UI search via ui_search_catalog and _post_mouse | Accessibility and System Events Automation | No | Off, reads require no clicks |
| Safari | safari and safari_player JavaScript | Safari Automation and JavaScript setting | No | Off under ADR 0001 |
| Chrome and Playwright | browser._cli_signin and musickit_js | Browser process and profile | No | Off under ADR 0001, no profile access |
| AppleScript | run_applescript for native queries | Same Music grant | Yes | On for reviewed Music read templates only |
| External processes | Execute those templates via run_applescript | Execute /usr/bin/osascript | Yes | Only this helper, no launcher or installer needed |
| Files | paths.config_dir, TrackCache, audit_log | App-owned state under the user account | Yes for persisted state | Bounded local access for preferences, cache and permitted records |
| Public network | _resolve_catalog_track_itunes for public search | api, no credentials | No | Off to keep local mode offline |
| Official network | server.get_headers for catalog reads | api and a developer token | No | Off, remote lookups require explicit selection |
| Personal data | Local library and _playback_now_playing | Same Music grant | Yes for local library | Read only on request, no other app data |
| Remote personal data | Official library reads | A user token from an approved sign-in, which does not exist yet | No | Off under ADR 0001 (D3) |
| Playback | playback play/control/settings/reveal | Music control | No | Off, changes state |
| Queue | queue list or editing | Web player | No | Off, browser route excluded |
| AirPlay | _playback_airplay for device access | Music device control | No | Off, unrelated to reads |

"Off" for the public and official network means off until you choose `api`. Every other row that is off has no setting that turns it on.

A read that needs a disabled route is refused before anything starts, and the answer names the capability and the reason. The server never tries another route that is also disabled. Tools with nothing to offer are left out of the list the assistant sees: `queue` always, `catalog` and `discover` at `music`, `playlist` and `playback` off the Mac. `library` stays there for the snapshots already saved.

`personal_station` is always refused. Apple serves it from a catalog address and needs the user token there, and this server never sends that token outside `/v1/me`. It makes no request without the token and looks for no other source.

The reasons behind these limits are in [ADR 0003](adr/0003-startup-access.md).

## macOS permissions

The server needs one permission: **Automation → Music**, under System Settings → Privacy & Security. macOS asks for it at the first read of your library, not when the server starts. Answer the question yourself.

- macOS gives the permission to the app that launches the server (your terminal, Claude Desktop, an editor). Other programs started by that app can share it.
- If you refused it, reads say "Automation permission denied". Turn on Music for that app under Automation.
- **Accessibility**, **Automation → System Events** and **Automation → Safari** are not used. If you granted them only for an earlier version of this server, you can turn them off. Check first that nothing else launched by the same app needs them.

## Check what is on

```bash
applemusic-mcp-secure status
```

It lists each route as enabled or disabled with the reason, the credentials found on disk, and the permissions needed. It contacts neither Music nor Apple, and asks for nothing. macOS permissions are shown as "state unknown", because finding out could itself bring up a question.

The command describes a server started from your terminal with the same settings. For the server your client runs, ask the assistant for `config(action="status")`.

## Network

At `music` nothing is sent. At `api` the server only reads, only over HTTPS, and only from:

- `itunes.apple.com/search`, with the search text, the storefront and a limit, and no credential;
- `api.music.apple.com/v1/`, with the developer token. Addresses under `/v1/me`, which hold personal data, are refused.

Redirects are refused. Proxy settings and saved logins from the environment are ignored, so on a network that requires a proxy `api` does not work. This covers the server's own requests, not those of Music.app or of the tool that installs the package.

## Files

| Folder | What is in it |
|---|---|
| `~/.config/applemusic-mcp-secure` | Preferences. Credentials are in the login keychain. An older version may have left token files and a `.p8` key |
| `~/.cache/applemusic-mcp-secure` | Track cache, activity log, exports and snapshots |
| `~/.applemusic-mcp-secure` | A browser profile, only if an older version made one. It is never opened. If it has no ownership file, `reset --all` refuses to delete anything, see [deleting local data](#deleting-local-data) |

- The folders of the original project end in `applemusic-mcp`. They are [not read, moved or deleted](local-install.md#folders-of-the-original-project).
- Existing files in these folders keep working. New ones can be read only by you.
- Token files and `private_key_path` from an older version are not read. See [credentials](sign-in.md).
- Links are refused, both for files and for any folder on the way.
- To move the folders set `APPLEMUSIC_MCP_HOME`, or one of `APPLEMUSIC_CONFIG_DIR`, `APPLEMUSIC_CACHE_DIR` and `APPLEMUSIC_DATA_DIR`. Each must be a full path to a folder used by nothing else. The home folder, shared folders and folders with other files in them stop the start.
- The server doesn't start on systems without the file protections this needs. Windows is one of them.

## Settings

**Config file:** Claude Desktop uses `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows). Cursor, Cline, and Windsurf use the same `mcpServers` shape, see your client's docs.

**`mode` preference:** `auto` (default) or `native` (Music.app). It picks between routes that are on, and never turns one on. A saved `api`, `safari`, `chrome` or `web` is ignored, and `config(action="info")` says so. In this fork the assistant can't change preferences: edit `config.json` in the config folder.

**Installation:** see [local installation](local-install.md). In the commands on this page, `applemusic-mcp-secure` stands for the full path of the launcher. For development, `uv sync` and `uv run python -m applemusic_mcp` start the source; there `status` says that the commit is unknown, and no credential can be stored.

## Deleting local data

Only the command line deletes local data. The MCP server can't.

- `applemusic-mcp-secure logout` deletes the Music User Token from the keychain. The private key stays.
- `applemusic-mcp-secure reset` deletes the private key and the Music User Token from the keychain, then `config.json`. It asks first, because the keychain may hold the only copy of the key. If an item can't be deleted, `config.json` stays. Neither of the two touches a browser profile left by an older version.
  If `APPLEMUSIC_CONFIG_DIR` points at the original project's default config folder, or if the folder has that project's ownership file `applemusic-mcp-owner`, `reset` stops with exit code 2 before it deletes anything. It can't recognize such a folder that was moved and has no ownership file, so check the variable first.
- `applemusic-mcp-secure reset --all --force` deletes both keychain items and everything below, including any `.p8`. Apple lets you download a key only once.

| Directory | Default | Moved by | What it may contain |
|---|---|---|---|
| Config | `~/.config/applemusic-mcp-secure` | `APPLEMUSIC_CONFIG_DIR` | `config.json`, `developer_token.json`, `music_user_token.json`, `harvested_token.json`, `auth.html`, `*.p8` |
| Data | `~/.applemusic-mcp-secure` | `APPLEMUSIC_DATA_DIR` | `chrome/` |
| Cache | `~/.cache/applemusic-mcp-secure` | `APPLEMUSIC_CACHE_DIR` | `cache.json`, `track_cache.json`, `audit_log.*`, exports such as `songs_20260101_120000.csv`, `snapshots/` |

`APPLEMUSIC_MCP_HOME` moves all three at once. Set these variables before the first use.

`reset --all` runs in a terminal and asks you to type a sentence. It checks every directory first, and if one doesn't pass, nothing is deleted:

- The directory has the ownership file `applemusic-mcp-secure-owner`, written when this version created it. Copying the file or the directory doesn't work, and neither does creating the directory yourself.
- It contains only the names in the table. Anything else stops the reset, including the `.DS_Store` that Finder adds and a temporary file left by a write that was interrupted.
- It belongs to you, other users can't write to it, and its path contains no links.
- It isn't your home directory or one that contains it, and no directory is inside another.

**If it refuses**, read the reason, look inside the directories, and delete them yourself. This is the normal case for directories made by an earlier version, moved to another disk, or restored from a backup, and on Windows, where `reset --all` isn't available.

**If it stops halfway**, it says that the reset is incomplete and exits with code 2. What was deleted isn't restored, and nothing is tried again. If the keychain doesn't let an item be deleted, the reset stops there and deletes no directory.

**If the config directory doesn't exist**, `reset --all` neither reads nor changes the keychain, because nothing shows that its items belong to the installation being removed. It deletes the other directories, says that a private key or a sign-in stored in the keychain stays, and exits with code 0. If no directory exists at all, nothing is deleted and it exits with code 1. To delete the keychain items, run `applemusic-mcp-secure reset`.
