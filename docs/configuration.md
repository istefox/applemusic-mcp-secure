# Configuration and access

What the server may reach is settled once, when it starts, by the settings in your MCP client's config. No tool call, saved preference or later change of the environment widens it. To change it, edit the config and restart the client.

This page describes this fork. It is read-only and has two routes: Music.app on your Mac, and Apple's official services over the internet when you choose level `api`.

## Permission level

The recommended level is `api`, written in the client's config as in [local installation](local-install.md#4-set-up-your-client). `music` is the local alternative, and what you get when nothing is set.

| `--level` | What it can reach |
|---|---|
| `music` (without a setting) | Music.app on this Mac. No network. |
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

## Write mode

**In write mode this server can create a playlist and add tracks to one, after you approve each change in a window on this Mac.** It can't delete, rename, reorder or replace anything. It is new and was tested only with simulated programs, so leave it out of your client's config unless you want to try it. Read [what it doesn't protect against](../SECURITY.md#write-mode) first. The design is in [ADR 0002](adr/0002-write-confirmation.md).

- Only `serve --allow-writes`, written in full, turns it on. No variable, preference or tool call does.
- It needs macOS and the level `music`. With another level the server doesn't start.
- It adds one tool, `operation`, which asks for the approval of a prepared change, follows it or withdraws it. Every other tool still only reads.
- `playlist` also takes `create` (`name`, `description`) and `add` (`playlist`, `track`). They only prepare a change and return its preview with an ID for `operation`; with `dry_run=True`, the preview alone. Any other option that would change the result is refused. `track` takes exact IDs, 25 at most. A track that is not in the library refuses the whole request, whatever `auto_add` says. A playlist whose name is already used is not created. Tracks go only into a normal playlist of yours: not a smart one, a folder, a built-in one or one added from Apple Music.
- Each change opens a window on this Mac with the complete list. Only `Approve` in that window counts, never a word in the chat. Without an answer it closes after 2 minutes and nothing changes.
- In the window, click `Cancel` or press `Return` to refuse: `Return` presses `Cancel` also when `Approve` has the focus ring. `Space` presses the button that has the focus. What `Esc` does is still to be checked on a real Mac, so don't count on it.
- A prepared change is made once. Asking again after it was made is refused, and `status` still tells the result. If Music.app doesn't answer within 20 seconds, the server stops waiting and doesn't try again. A result of `unknown` means that the change may have been made: look in Music.app before you ask again. If the program that asked Music.app can't be ended, further changes are answered with "busy" until it is gone. When the server refuses, the answer has a short code in `reason`, next to the state.
- If the app that runs the server has the macOS permission to control the interface, a program could press the button for you. The server then says so on its error output at startup, and the window says so too. If the permission can't be read, the server doesn't start.
- While it runs, this server can't delete a stored credential or the browser profile. `logout` and `reset` in the terminal still can.

## Capability matrix

"Default" is a server started with no settings. "Necessary" is about the local reads it offers.

| Capability | Purpose and representative caller | Permission or prerequisite | Necessary | Default and reason |
|---|---|---|---|---|
| Automation | Music library via applescript.get_playlists | Launcher → Music.app Automation | Yes | On demand for native reads only |
| Accessibility | UI search via ui_search_catalog and _post_mouse | Accessibility and System Events Automation | No | Off, reads require no clicks |
| Safari | safari and safari_player JavaScript | Safari Automation and JavaScript setting | No | Off under ADR 0001 |
| Chrome and Playwright | browser._cli_signin and musickit_js | Browser process and profile | No | Off under ADR 0001, no profile access |
| AppleScript | run_applescript for native queries | Same Music grant | Yes | On for reviewed Music read templates only. Write mode adds constant scripts that create a playlist or add a track after your approval |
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

A read that needs a disabled route is refused before anything starts. The assistant gets the code `unavailable`, and the server's error output names the capability and the reason. The server never tries another route that is also disabled. Tools with nothing to offer are left out of the list the assistant sees: `queue` always, `catalog` and `discover` at `music`, `playlist` and `playback` off the Mac. `library` stays there for the snapshots already saved.

`personal_station` is always refused. Apple serves it from a catalog address and needs the user token there, and this server never sends that token outside `/v1/me`. It makes no request without the token and looks for no other source.

The reasons behind these limits are in [ADR 0003](adr/0003-startup-access.md).

## macOS permissions

The server needs one permission: **Automation → Music**, under System Settings → Privacy & Security. macOS asks for it at the first read of your library, not when the server starts. Answer the question yourself.

- macOS gives the permission to the app that launches the server (your terminal, Claude Desktop, an editor). Other programs started by that app can share it.
- If you refused it, reads of Music.app answer `unavailable`. Turn on Music for that app under Automation.
- **Accessibility**, **Automation → System Events** and **Automation → Safari** are not used. If you granted them only for an earlier version of this server, you can turn them off. Check first that nothing else launched by the same app needs them.

## Check what is on

```bash
applemusic-mcp-secure status
```

It lists each route as enabled or disabled with the reason, the credentials in the keychain at level `api`, and the permissions needed. It contacts neither Music nor Apple, and asks for nothing. macOS permissions are shown as "state unknown", because finding out could itself bring up a question.

The command describes a server started from your terminal with the same settings. For the server your client runs, ask the assistant for `config(action="status")`.

## Network

At `music` the server sends nothing. At `api` the server only reads, only over HTTPS, and only from:

- `itunes.apple.com/search`, with the search text, the storefront and a limit, and no credential;
- `api.music.apple.com/v1/`, with the developer token. Addresses under `/v1/me`, which hold personal data, are refused.

Redirects are refused. Proxy settings and saved logins from the environment are ignored, so on a network that requires a proxy `api` does not work. This covers the server's own requests, not those of Music.app or of the installer's `stage` step.

What the server reads goes to your MCP client as answers. The client passes them to the assistant's provider, whose own terms say what it keeps. At both levels that can include the names of your playlists and songs.

## Files

| Folder | What is in it |
|---|---|
| `~/.config/applemusic-mcp-secure` | Preferences. Credentials are in the login keychain |
| `~/.cache/applemusic-mcp-secure` | Track cache, activity log, exports and snapshots |
| `~/.applemusic-mcp-secure` | Nothing in this version. It is the place of the browser player, which is disabled |

- New files can be read only by you.
- The folders of the original project and of earlier versions have the same names without `-secure`. The server doesn't use them, and nothing is copied from them: see [credentials left by an earlier version](#credentials-left-by-an-earlier-version).
- Token files and `private_key_path` from an older version are not read. See [credentials](sign-in.md).
- Links are refused, both for files and for any folder on the way.
- To move the folders set `APPLEMUSIC_MCP_HOME`, or one of `APPLEMUSIC_CONFIG_DIR`, `APPLEMUSIC_CACHE_DIR` and `APPLEMUSIC_DATA_DIR`. Each must be a full path to a folder used by nothing else. The home folder, shared folders and folders with other files in them stop the start. So do the folders of the original project and anything inside them, also with other capital letters: choose separate ones. Under `APPLEMUSIC_MCP_HOME` the folders are called `.config/applemusic-mcp-secure`, `.applemusic-mcp-secure` and `.cache/applemusic-mcp-secure`. Earlier versions left out `-secure` there too. The server doesn't use those folders: only [`migrate-legacy`](#credentials-left-by-an-earlier-version) looks in them.
- The server doesn't start on systems without the file protections this needs. Windows is one of them.

## Settings

**Config file:** Claude Desktop uses `~/Library/Application Support/Claude/claude_desktop_config.json`. Cursor, Cline, and Windsurf use the same `mcpServers` shape, see your client's docs.

**`mode` preference:** `auto` (default) or `native` (Music.app). It picks between routes that are on, and never turns one on. A saved `api`, `safari`, `chrome` or `web` is ignored, and `config(action="info")` says so. The assistant can't change preferences.

**Installation:** see [local installation](local-install.md). In the commands on this page, `applemusic-mcp-secure` stands for the full path of the launcher.

## Preferences

Preferences are optional. They are in `config.json`, in the config folder. Start the server or run `status` once before you create that file: the program makes that folder itself, and refuses one that you made. Then copy [`config.example.json`](../config.example.json) there as `config.json` and change what you need. The file holds preferences only, never a credential.

| Preference | Default | Status |
|---|---|---|
| `mode` | `"auto"` | `auto` or `native`, see above |
| `storefront` | `"us"` | Country of the catalog, for example `it` |
| `fetch_explicit` | `false` | `true` looks up which songs are explicit |
| `clean_only` | `false` | `true` leaves explicit songs out of searches |
| `auto_add` | `false` | No effect here: it belongs to adding songs, which is refused |
| `auto_search` | `false` | Old name of `auto_add`. No effect either |

## Command line

These are the commands of the launcher. `-h` or `--help` works on each one. Without a command the launcher prints its help.

| Command | Argument or option | Use |
|---|---|---|
| `serve` | `--level` | Starts the server at level `music` or `api`. Your client runs this |
| `serve` | `--allow-ui` | Refused: the server doesn't start |
| `serve` | `--allow-writes` | Starts in [write mode](#write-mode), where it can create a playlist or add tracks after you approve. Without it the server is read-only |
| `import-key` | `path` | The full path of the `.p8` file, in quotes, or `-` to read the key from standard input. A path that starts in the current folder is not found |
| `import-key` | `--team-id`, `--key-id` | The two IDs of the key. Without them the command asks. With `-` both are needed |
| `login`, `signin` | `--dev`, `--safari`, `--chrome`, `--port` | The command isn't available in this version, and refuses its old options too |
| `logout` | none | Deletes the Music User Token, keeps the private key |
| `status` | none | Shows [what is on](#check-what-is-on) |
| `reset` | `--all`, `--force` | Deletes the credentials and `config.json`. With both options, [everything](#deleting-local-data) |
| `migrate-legacy` | `--apply` | Shows [credentials of an earlier version](#credentials-left-by-an-earlier-version). With the option it asks about removing each one |

For example:

```bash
applemusic-mcp-secure serve --level api
APPLEMUSIC_LEVEL=api applemusic-mcp-secure status
```

## Installer script

`scripts/install_local.py` is run from a clone of the fork, always as `python3 -I`. The steps are in [local installation](local-install.md).

| Command | Argument or option | Use |
|---|---|---|
| `stage`, `build` | `--commit` | Full hash of the reviewed commit |
| `stage`, `build` | `--output` | Folder for the downloads of `stage`, or for the archive of `build` |
| `install`, `update` | `--commit` | Full hash of the reviewed commit |
| `install`, `update` | `--input` | The folder filled by `stage` |
| `install`, `update` | `--offline` | Required: confirms that nothing is downloaded |
| `install`, `update`, `verify` | `--root` | Another place for the installation. It is for tests: leave it out |
| `verify` | `--commit` | Full hash of the commit that should be installed |
| `verify` | `--archive` | Compares an archive made by `build` with the commit, in addition to the installation. It fails if nothing is installed |

## Environment variables

The recommended setup needs none of them. Don't put a credential in a variable.

"Setting" can be used. "Refused" stops something on purpose. "No effect" is left from routes that this fork has turned off. "Diagnostic" and "Internal" are listed so that you know the name if you meet it, not to be set.

| Variable | Status | Effect |
|---|---|---|
| `APPLEMUSIC_LEVEL` | Setting | The level, when `serve` has no `--level`. `status` uses it too |
| `APPLEMUSIC_MCP_HOME` | Setting | Moves the three [folders](#files) together |
| `APPLEMUSIC_CONFIG_DIR` | Setting | Moves the config folder |
| `APPLEMUSIC_CACHE_DIR` | Setting | Moves the cache folder |
| `APPLEMUSIC_DATA_DIR` | Setting | Moves the data folder |
| `APPLEMUSIC_AUDIT_NAMES` | Setting | Shows names in the [activity log](logging-policy.md#audit-log). Off by default |
| `APPLEMUSIC_ALLOW_UI` | Refused | Stops the start, unless it is empty or says `0`, `false`, `no` or `off` |
| `APPLEMUSIC_USER_TOKEN` | No effect | Ignored, with a notice at startup. Remove it |
| `APPLEMUSIC_BROWSER_NO_SANDBOX` | No effect | Chrome is never started |
| `APPLEMUSIC_FORCE_BROWSER_PLAYBACK` | No effect | Playback in a browser is disabled |
| `APPLEMUSIC_FORCE_API_MODE` | Diagnostic | For development. It turns no route on. Leave it unset |
| `APPLEMUSIC_FORCE_TOKENLESS` | Diagnostic | For development. It concerns only changes, which are refused here. Leave it unset |
| `APPLEMUSIC_MCP_INSTALL_LOCK_FD` | Internal | Set by the installer for its own second step |
| `USER`, `USERNAME` | From the system | Your user name, so that it can be removed from logs |
| `XDG_CONFIG_HOME` | From the system | Where a `python_keyring/keyringrc.cfg` file is looked for. If that file chooses another keychain, credentials are refused |
| `PYTHON_KEYRING_BACKEND`, `KEYCHAIN_PATH`, `KEYRING_PROPERTY_*` | Refused | They could move credentials elsewhere. While one is set, the keychain is not used |
| `SSLKEYLOGFILE` | Refused | It could record encrypted traffic. While it is set, the keychain is not used |

## Deleting local data

Only the command line deletes local data. The MCP server can't.

- `applemusic-mcp-secure logout` deletes the Music User Token from the keychain. The private key stays.
- `applemusic-mcp-secure reset` deletes the private key and the Music User Token from the keychain, then `config.json`. It asks first, because the keychain may hold the only copy of the key. If an item can't be deleted, `config.json` stays. Neither of the two touches a browser profile left by an older version.
  If `APPLEMUSIC_CONFIG_DIR` points at the original project's default config folder, or if the folder has that project's ownership file `applemusic-mcp-owner`, `reset` stops with exit code 2 before it deletes anything. It can't recognize such a folder that was moved and has no ownership file, so check the variable first.
- `applemusic-mcp-secure reset --all --force` deletes both keychain items and everything below, including any `.p8`. Apple lets you download a key only once.
- `applemusic-mcp-secure migrate-legacy` is for [credentials left by an earlier version](#credentials-left-by-an-earlier-version). None of the commands above touches the folders of the original project.

| Directory | Default | Moved by | What it may contain |
|---|---|---|---|
| Config | `~/.config/applemusic-mcp-secure` | `APPLEMUSIC_CONFIG_DIR` | `config.json`, `developer_token.json`, `music_user_token.json`, `harvested_token.json`, `auth.html`, `*.p8` |
| Data | `~/.applemusic-mcp-secure` | `APPLEMUSIC_DATA_DIR` | `chrome/` |
| Cache | `~/.cache/applemusic-mcp-secure` | `APPLEMUSIC_CACHE_DIR` | `cache.json`, `track_cache.json`, `audit_log.*`, `exports/` with files such as `export_20260101_120000_1a2b3c4d.csv`, `snapshots/` |

`APPLEMUSIC_MCP_HOME` moves all three at once. Set these variables before the first use.

`reset --all` runs in a terminal and asks you to type a sentence. It checks every directory first, and if one doesn't pass, nothing is deleted:

- The directory has the ownership file `applemusic-mcp-secure-owner`, written when this version created it. Copying the file or the directory doesn't work, and neither does creating the directory yourself.
- It contains only the names in the table. In `exports/` that means regular files named as the server names them, `export_<date>_<time>_<8 characters>` with a real date and `.csv` or `.json`, and no folder or link. Anything else stops the reset, including the `.DS_Store` that Finder adds and a temporary file left by a write that was interrupted.
- It belongs to you, other users can't write to it, and its path contains no links.
- It isn't your home directory or one that contains it, and no directory is inside another.

**If it refuses**, read the reason, look inside the directories, and delete them yourself. This is the normal case for directories made by an earlier version, moved to another disk, or restored from a backup, and on Windows, where `reset --all` isn't available.

**If it stops halfway**, it says that the reset is incomplete and exits with code 2. What was deleted isn't restored, and nothing is tried again. If the keychain doesn't let an item be deleted, the reset stops there and deletes no directory.

**If the config directory doesn't exist**, `reset --all` neither reads nor changes the keychain, because nothing shows that its items belong to the installation being removed. It deletes the other directories, says that a private key or a sign-in stored in the keychain stays, and exits with code 0. If no directory exists at all, nothing is deleted and it exits with code 1. To delete the keychain items, run `applemusic-mcp-secure reset`.

## Credentials left by an earlier version

Earlier versions and the original project kept credentials in files. `applemusic-mcp-secure migrate-legacy` finds them and helps you remove them. **It can't move any of them to the keychain**: this version accepts only a private key that you import and a sign-in that it made itself. Set it up by hand with [`import-key`](sign-in.md), and set your preferences again, because `config.json` is not copied either.

```bash
applemusic-mcp-secure migrate-legacy           # show what is there, change nothing
applemusic-mcp-secure migrate-legacy --apply   # ask about each one
```

Both need a terminal, so a script or an assistant can't run them, and there is no option that answers for you. With `--apply`, type `remove` to remove a credential. Enter, or anything else, leaves it. End of input and Ctrl+C stop the command, and what you had not confirmed stays.

| What it looks for | Where | What is removed |
|---|---|---|
| Developer token, Music User Token, token of Apple's web player | `developer_token.json`, `music_user_token.json`, `harvested_token.json` | The file |
| The same three as fields with those names | `config.json` | Only the field. Every other setting keeps its value |
| Old sign-in page | `auth.html` | The file |
| Session of the browser profile made for this program | `chrome/Default/Cookies` or `chrome/Default/Network/Cookies` | The cookie file, so every cookie in that profile, for all sites |

The files are looked for in `~/.config/applemusic-mcp`, the profile in `~/.applemusic-mcp`. If you moved a folder with a variable, the command looks there and not in your home folder. It shows the kind and the place, never a value, and it names a moved folder by its variable. Under `APPLEMUSIC_MCP_HOME` it looks for the same two names, without `-secure`.

It never lists or removes a `.p8` key, never opens your own browser, and doesn't read the cookies. The rest of the profile stays.

**Before removing a session**, close the browser window of that profile and turn the network off until the command ends. If the profile looks open or was not closed properly, it is left alone. Chrome can leave such signs, for example `Cookies-journal`, after it is closed: then remove the profile by hand.

**The keychain must be ready.** Before each removal the command checks that the login keychain is the default one and is unlocked, because that is where the new credential goes. It doesn't look at the items. If the check fails, nothing more is removed.

**What it doesn't touch, and says so:**

- a file whose content isn't what an earlier version wrote, or a field that may be a credential and isn't one of the three;
- a link, a file with a second name, a file of another user, and a folder that others can write to;
- a file, or a folder on the way to it, with a macOS access list (ACL) that allows changes, even if it names only you. To see it, run `ls -lde` on it;
- a folder you moved that doesn't have the ownership file of an earlier version, `applemusic-mcp-owner`, or that has the one of this version too. Most earlier versions wrote no such file, so this is normal;
- something that changed after it was shown.

Exit codes: 0 when it did what you asked, also when you chose to leave everything; 1 when something could not be judged or removed; 2 for a wrong option or no terminal. After a 1, run it again to see what is left. If a change was interrupted, a `.config.json.migrate-….tmp` file can stay next to `config.json`. It may hold a credential, so check it and delete it by hand.

**When the server starts** it prints `applemusic-mcp-secure migrate-legacy` on stderr if one of these names exists. It looks at names only, so the line also appears for a `config.json` without credentials or a profile without a session, and it stays until those are gone. It is only a reminder.

### Removed here is not revoked with Apple

- **Developer token:** it works until it expires. If the key is yours, you can revoke it in your [Apple Developer account](https://developer.apple.com/help/account/keys/revoke-edit-and-download-keys/). First create a new key and replace the old one in everything that uses it, because those services stop working. Revoking a key may not end every session at once.
- **Music User Token:** if the app is listed under Apps with Access, [remove its access](https://support.apple.com/guide/music/mus03fb2d36/mac) in the Music app. A sign-in made on a web page may not be listed.
- **Token of Apple's web player and browser session:** there is no way we could verify to make one of them invalid on its own.

Removing is not a secure erase. The data can stay on the disk for a while, because of how SSDs and APFS work, and in APFS snapshots, Time Machine, other backups and synced folders. Look for copies there too.
