# Signing in

Music.app needs no sign-in, at any [permission level](../README.md#choose-how-much-it-can-reach). Song search at level `api` needs none either: it uses Apple's public iTunes Search.

**Signing in through a browser is disabled in this fork.** `applemusic-mcp login`, `login --safari` and `login --chrome` stop with the reason, and open neither browser. The server doesn't read the browser's cookies, get tokens from Apple's web player, or use them if an older version saved some.

## Apple Developer token

The rest of the official catalog (albums, artists, charts, genres, matching by ISRC) needs your own token, which comes with an [Apple Developer Program](https://developer.apple.com/programs/) membership:

1. [Developer Portal → Keys](https://developer.apple.com/account/resources/authkeys/list) → **+** → check **MusicKit** → Register → download the `.p8` (one time). Note your **Key ID** and **Team ID**.
2. Put the `.p8` file in the config folder, `~/.config/applemusic-mcp` unless you [moved it](configuration.md#files). A key anywhere else is not opened.
3. Run `applemusic-mcp login --dev`. It prompts for the Team ID, Key ID and `.p8` path (or pass `--team-id`, `--key-id`, `--key-path`), writes the config and makes a token that lasts 180 days.
4. Start the server at level `api`.

## Your account data

Recently played, recommendations and the library without a Mac need a user token as well. These reads are disabled at every level: [ADR 0001](adr/0001-credential-storage-and-access-routes.md) admits a user token only from a sign-in that has passed its checks, and there is no such sign-in yet.

A user token saved by an earlier version is not used, and neither is one in `APPLEMUSIC_USER_TOKEN`. Use `applemusic-mcp logout` to delete a saved one from this computer, and remove the variable from your configuration.

## Which service answers

| Read | Music.app | Public iTunes Search | Apple Music API |
|---|:---:|:---:|:---:|
| Library, playlists, folders, ratings, Replay playlists, now playing | ✓ | ✗ | ✗ |
| Song search | ✗ | ✓ | ✓ |
| Albums, artists, charts, genres, ISRC | ✗ | ✗ | ✓ with a developer token |
| Recently played, recommendations, personal station | ✗ | ✗ | disabled |

Changes are refused on every one of them.
