# applemusic-mcp-secure

[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![macOS](https://img.shields.io/badge/macOS-27-blue.svg)](docs/local-install.md)
[![MCP](https://img.shields.io/badge/MCP-server-purple.svg)](https://modelcontextprotocol.io/)

A read-only fork of [applemusic-mcp](https://github.com/epheterson/applemusic-mcp), for personal use. It is not published anywhere: [install it from reviewed source](docs/local-install.md).

MCP server for Apple Music. It gives any [MCP client](https://modelcontextprotocol.io/clients) (Claude, Cursor, Cline, Windsurf) control of your playlists, library, catalog, discovery, playback, and the Up Next queue. Runs on macOS, Windows, and Linux.

**A Mac or an Apple Music subscription is all you need.**

*"Create a playlist called Road Trip and fill it with upbeat 90s alternative."* · *"Play my workout playlist on shuffle, and queue up Bohemian Rhapsody next."* · *"What have I been listening to lately, and what's topping the charts?"*

## Read-only in this fork

In this fork the assistant can only read. It can list and search playlists, folders and the library, look things up in the catalog, see what is playing, and check the server's settings. Every other action is refused before anything runs, at every `--level` and whatever preferences are saved: editing playlists or the library, ratings, playback and queue control, exports, new snapshots, changing settings, signing in or out.

- The server uses two routes only: Music.app on your Mac and, at level `api`, Apple's official services.
- Safari, Chrome and clicking inside the Music app are disabled, and no setting turns them on. The Up Next queue could only be read in a browser, so `queue` is not offered.
- Developer token setup, signing out and resetting are done by you with the [CLI](#cli).

The rest of this page comes from the original project and also describes the actions and routes that this fork refuses. Where the two differ, the sections on [levels](#choose-how-much-it-can-reach), [setup](#setup) and the [configuration page](docs/configuration.md) apply.

## Choose how much it can reach

You decide what this server may touch, in your MCP client's config, before it starts. The assistant can't change it, and tools that need more than you allowed aren't offered to it at all.

| `--level` | It can reach | Good for |
|---|---|---|
| `music` (the default) | Only the Music app on your Mac. No network, no browser. | Reading your library, playlists, ratings, Replay playlists and what is playing |
| `api` | + Apple's public search and official catalog over the internet | Searching the catalog, charts |

The old levels `web` and `full` now mean `api`. `--allow-ui` stops the server at startup, because clicking inside apps is disabled. The [capability matrix](docs/configuration.md#capability-matrix) lists each access, why it exists and what it needs.

For a Mac app with a guided setup instead of a terminal command, consider the community fork [secure-applemusic-mcp-for-osx](https://github.com/jaminben/secure-applemusic-mcp-for-osx).

## Features

What each engine can do in the original project. This fork keeps the reads of the first column and the catalog reads of the second: library, recently played and recommendations through the API are disabled. `✓` supported, `✗` not possible there, `—` not applicable.

|Capability|Music.app (macOS) · `music`|Apple Music API (any OS) · `api`|Web player (Safari / Chrome) · disabled here|
|---|:---:|:---:|:---:|
|**Catalog search / browse**|✓|✓ (+ tokenless resolve)|—|
|Recommendations / charts / suggestions|✗|✓|—|
|**Library search / browse**|✓|✓|—|
|Genre search|✓|✗|—|
|Recently played / added|✓|✓|—|
|Apple Music Replay (every year, all-time)|Top songs, from Replay playlists you added|✗|—|
|**Add catalog → library**|✓|✓|✓ (in-page POST)|
|Remove from library|✓|✗|—|
|Love / dislike songs|✓|✓|—|
|Favorite an artist|✗|✗|—|
|**1–5 star ratings**|✓|✗|✗|
|Favorites list|✓|✗|✗|
|**Playlist** create / add / remove / rename|✓|Create and add|—|
|Playlist copy|✓|✗|—|
|Playlist sort (as a sorted copy, or in place)|✓|✗|—|
|Playlist delete|✓|✗|—|
|Folders: single level + move in/out|✓|✗|—|
|Folders: nested paths / tree / `path`|✓|✗|✗|
|**Playback**: play song / album / playlist / URL|✓|—|✓|
|Controls: pause / stop / next / prev / seek|✓|—|✓|
|Settings: volume / shuffle / repeat|✓|—|✓|
|now_playing|✓|—|✓|
|**Up Next queue**: view / next / last / remove / jump / clear / autoplay|✗|—|✓|
|Reveal in app|✓|—|✓ (navigates page)|
|AirPlay device select|✓|✗|✗|
|Library snapshot / integrity|✓|✗|✗|
|**Works with no Apple account**|✓|✗|✗|
|**Cross-platform (Win/Linux)**|✗|✓|✓|

Music.app's catalog search and catalog play click inside the app, so this fork doesn't run them. Song search at `api` works without an account, through Apple's public iTunes Search. How the routes are picked: [configuration](docs/configuration.md).

## Setup

**Requirements:** Python 3.10+ and a Mac. On Linux only the catalog works, at level `api`; the server doesn't start on Windows in this fork. No browser is needed or started.

**Install this fork** from a commit you have reviewed: [local installation](docs/local-install.md). `pip install applemusic-mcp`, `uvx applemusic-mcp` and the Claude Code plugin of that name install the **original project**, which has none of the limits described here.

Then add the server to your client, with the full path of the launcher. Replace `YOU` with your user name:

```json
{
  "mcpServers": {
    "Apple Music": {
      "command": "/Users/YOU/Library/Application Support/applemusic-mcp-secure/applemusic-mcp-secure",
      "args": ["serve", "--level", "music"]
    }
  }
}
```

Change `music` to `api` to [read the online catalog](#choose-how-much-it-can-reach). Off the Mac use `api`, since `music` needs Music.app; the installer is for the Mac only. Config file locations and storage folders: [configuration](docs/configuration.md).

Restart your client and try *"List my Apple Music playlists"* or *"What's playing?"* The first time it reads your library, macOS asks whether the app that runs the server may control Music. That is the only permission it needs.

### Credentials

Not needed for Music.app or for song search. Credentials are kept only in the macOS login keychain. There is no file and no fallback: on Windows and Linux, and wherever the keychain can't be used, the tools that need no credential keep working and the others say what is missing.

The keychain needs the signed Python that the [local installation](docs/local-install.md) sets up. In the commands below, `applemusic-mcp-secure` stands for the full path of the launcher.

| For | You need | Status |
|---|---|---|
| Your Music.app library and playback | Nothing | Works |
| Song search in Apple's public service (`--level api`) | Nothing | Works |
| The rest of the official catalog (`--level api`) | A MusicKit private key from an [Apple Developer Program](https://developer.apple.com/programs/) membership | Works |
| Your account data online: recently played, recommendations | The key, and a sign-in | **Disabled in this version** |

```bash
applemusic-mcp-secure import-key AuthKey_ABC123.p8   # asks for the Team ID and the Key ID
APPLEMUSIC_LEVEL=api applemusic-mcp-secure status    # what is on, what is off and why
```

Signing in through Safari or Chrome is disabled, and a token saved in a file by an earlier version is not read. Where the key comes from, and what to do with the `.p8` file afterwards: [credentials and signing in](docs/sign-in.md).

## Tools

Seven action-based tools keep the MCP context small. Each takes an `action` and routes to the right engine.

| Tool | Actions |
|---|---|
| `playlist` | list, folders, tracks, search, create, add, copy, sort, move, remove, delete, rename, path (playlists and folders) |
| `library` | search, add, browse, favorites, recently_played, recently_added, replay, rate, remove, snapshot |
| `catalog` | search, resolve, album_tracks, album_details, song_details, artist_details, genres, suggestions |
| `discover` | recommendations, heavy_rotation, charts, top_songs, similar_artists, personal_station, song_station |
| `playback` | play (track / album / playlist / URL), control, now_playing, settings, reveal, airplay |
| `queue` | list, set, play_next, play_last, remove, jump, clear, autoplay (Up Next — Safari on macOS, Chrome elsewhere; `engine=` to pick) |
| `config` | status, signin, logout, reset, info, set-pref, list-storefronts, audit-log, clear-audit-log, clear-tracks, clear-exports |

Batching, importing playlists, dry runs, export formats and storefronts: [usage patterns](docs/usage.md).

## CLI

```bash
applemusic-mcp-secure serve --level music   # run the MCP server (your client calls this)
applemusic-mcp-secure import-key KEY.p8     # store your MusicKit private key in the login keychain
applemusic-mcp-secure login                 # sign in for your account data (not available yet)
applemusic-mcp-secure logout                # remove the sign-in, keep the private key
applemusic-mcp-secure status                # permission level, routes, credentials, macOS permissions needed
applemusic-mcp-secure reset                 # delete every credential, the private key included, and config.json (asks first)
applemusic-mcp-secure reset --all --force   # full uninstall: also the browser profile and the cache (asks first)
applemusic-mcp-secure migrate-legacy        # show credentials left in files by an earlier version (--apply: remove, one by one)
```

## Good to know

- **Sorting a playlist makes a sorted copy by default.** `playlist(action="sort", playlist="Road Trip", sort_by="artist")` creates "Road Trip (sorted by artist)"; `action="tracks"` with `sort_by` just shows it sorted. `in_place=True` reorders the original instead: Apple can't reorder playlists, so it backs the playlist up, empties and refills it in order, then deletes the backup (kept if anything fails). Each song's date added becomes today, and the change syncs to your devices and anyone you share it with. Smart and Apple Music playlists sort only as a copy.
- **Brand-new playlists take a moment** to be addable over the API (cloud propagation). Existing ones are immediate.
- **Apple Music Replay comes from your playlists.** Add them yourself from **Replay: Your Top Music** on Music's Home page, and `library(action="replay")` reads them in rank order: top songs only, no play counts, albums or artists, at every level.
- A handful of user playlists silently revert AppleScript edits ([known Music.app bug](https://www.macscripter.net/t/add-current-track-from-apple-music-to-playlist/72058)); the server detects and surfaces the rollback.

---

## License

MIT · *Unofficial community project — not affiliated with or endorsed by Apple. Uses your own Apple Music account for personal use; follow Apple's terms.*

## Credits

[FastMCP](https://github.com/jlowin/fastmcp) · [Apple MusicKit](https://developer.apple.com/documentation/applemusicapi) · [Model Context Protocol](https://modelcontextprotocol.io/)

---

Built with ❤️ in California by [@epheterson](https://github.com/epheterson) and [Claude Code](https://claude.com/claude-code).
