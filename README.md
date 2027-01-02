# applemusic-mcp-secure

[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![macOS](https://img.shields.io/badge/macOS-27-blue.svg)](docs/local-install.md)
[![MCP](https://img.shields.io/badge/MCP-server-purple.svg)](https://modelcontextprotocol.io/)

A read-only [MCP](https://modelcontextprotocol.io/) server for Apple Music on the Mac. It lets an assistant look at your playlists, your library and Apple's catalog, and change nothing in them.

It is a fork of [applemusic-mcp](https://github.com/epheterson/applemusic-mcp) by Eric Pheterson, kept for its owner's personal use. It is published nowhere: you [install it from a commit that you have reviewed](docs/local-install.md). If you want the maintained project, or one that can edit playlists and control playback, use the original.

*"List my playlists."* · *"Which songs in Road Trip are from the nineties?"* · *"What is playing?"* · *"Which editions of this album are in the catalog?"* · *"What is topping the charts?"*

## Read-only in this fork

Unless you start it in [write mode](docs/configuration.md#write-mode), the server runs only the actions that it classifies as reads. Everything else is refused before it starts, at every level and whatever preferences are saved: editing playlists or the library, ratings, playback and queue control, exports, new snapshots, changing settings, signing in or out.

- It uses two routes only: Music.app on your Mac and, at level `api`, two official services of Apple.
- Safari, Chrome and clicking inside apps are disabled, and no setting turns them on. The Up Next queue could be read only in a browser, so the `queue` tool is not offered.
- It still writes files of its own on your Mac: a cache and an activity log. See [files](docs/configuration.md#files).
- Importing a key, signing out and deleting data are done by you, with the [command line](#cli).

## Choose how much it can reach

You decide this in your client's settings, before the server starts. The assistant can't change it, and a tool that needs more is not offered to it.

| `--level` | It can reach | What the server itself sends to Apple |
|---|---|---|
| `api` (recommended) | Music.app, Apple's public song search and, with a key of your own, the official catalog | The search text, the identifiers of what is looked up and the country of the catalog. Requests to the official catalog also carry a developer token as authorization |
| `music` (what you get without `--level`) | Music.app only | Nothing |

Choose `music` if you don't need the catalog. The [capability matrix](docs/configuration.md#capability-matrix) lists each access, why it exists and which permission it needs.

The developer token is made on your Mac from your key, lasts up to one hour and names your key and team. The private key itself is never sent. The [network section](docs/configuration.md#network) lists the addresses. Requests that Music.app makes on its own are not in this table.

**Your assistant's provider is a separate destination, at both levels.** The answers, with the names of your playlists and songs, go to your MCP client, and from there to the provider of the assistant you use. So `music` sends nothing to Apple, but it doesn't keep the answers on your Mac. This server has no say in what the client and the provider keep.

## Setup

You need an Apple silicon Mac with macOS 27 or later.

1. **Install** a reviewed commit: [local installation](docs/local-install.md). The original project's package and plugin have the same purpose and none of these limits. If your client starts one of them, remove it.
2. **Add the server to your client**, with the full path of the launcher. Replace `YOU` with your user name:

   ```json
   {
     "mcpServers": {
       "Apple Music": {
         "command": "/Users/YOU/Library/Application Support/applemusic-mcp-secure/applemusic-mcp-secure",
         "args": ["serve", "--level", "api"]
       }
     }
   }
   ```

   For the local profile write `music` in place of `api`. Never put a credential in this file.
3. **Restart the client** and ask *"List my Apple Music playlists"*. The first time, macOS asks whether the app that runs the server may control Music. That is the only permission it needs.

You can also [try the server without an assistant](docs/local-install.md#5-try-it-without-an-assistant).

### Credentials

| For | You need |
|---|---|
| Your library, playlists and what is playing, in Music.app | Nothing |
| Song search, at `api` | Nothing |
| Albums, artists, charts, genres and matching by ISRC, at `api` | A MusicKit private key from an [Apple Developer Program](https://developer.apple.com/programs/) membership |
| Your account data online: recently played, recommendations | Not available in this version |

The key is kept only in the macOS login keychain: see [credentials](docs/sign-in.md).

## Tools

| Tool | What it reads |
|---|---|
| `playlist` | Your playlists, their songs and folders |
| `library` | Your songs, favorites, ratings, Apple Music Replay and saved snapshots |
| `catalog` (at `api`) | Songs, albums, artists and genres in Apple's catalog |
| `discover` (at `api`) | Charts, top songs, similar artists and song stations |
| `playback` | What is playing in Music.app |
| `config` | Settings, access and activity log of the server |

Every action and parameter: [usage](docs/usage.md#tool-reference).

## CLI

`applemusic-mcp-secure` stands for the full path of the launcher.

```bash
applemusic-mcp-secure status                          # level, routes, credentials, permissions
applemusic-mcp-secure import-key "/Users/YOU/Downloads/AuthKey_ABC123.p8"    # store your MusicKit key in the login keychain
applemusic-mcp-secure logout                          # delete a stored sign-in, keep the key
applemusic-mcp-secure reset                           # delete the credentials and config.json, asks first
applemusic-mcp-secure migrate-legacy                  # show credentials left in files by an earlier version
```

Every command and option: [configuration](docs/configuration.md#command-line).

## Documentation

- [Local installation](docs/local-install.md): install, update, remove
- [Configuration and access](docs/configuration.md): levels, permissions, files, settings
- [Credentials](docs/sign-in.md): the MusicKit key and the keychain
- [Usage](docs/usage.md): what to ask, the tools, what is excluded
- [Logging policy](docs/logging-policy.md) and [security policy](SECURITY.md)
- [About this fork](docs/fork.md): purpose, risks, relation to the original

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2024 Eric Pheterson.

*Unofficial community project, not affiliated with or endorsed by Apple. It uses your own Apple Music account for personal use: follow Apple's terms.*

## Credits

The original [applemusic-mcp](https://github.com/epheterson/applemusic-mcp) was built in California by Eric Pheterson ([@epheterson](https://github.com/epheterson)) and [Claude Code](https://claude.com/claude-code).

[FastMCP](https://github.com/jlowin/fastmcp) · [Apple MusicKit](https://developer.apple.com/documentation/applemusicapi) · [Model Context Protocol](https://modelcontextprotocol.io/)
