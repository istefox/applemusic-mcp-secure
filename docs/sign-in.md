# Credentials and signing in

Music.app needs no credential, at any [permission level](../README.md#choose-how-much-it-can-reach). Song search at level `api` needs none either: it uses Apple's public iTunes Search. The rest of Apple Music needs one or two credentials, and both are kept only in the macOS login keychain.

| Credential | Unlocks | How to add it |
|---|---|---|
| MusicKit private key | The rest of the official catalog: albums, artists, charts, genres, matching by ISRC, at level `api` | `applemusic-mcp-secure import-key` |
| Music User Token | Your account data online | `applemusic-mcp-secure login`, **not available in this version yet** |

They can be stored only on a Mac, and only by the Python interpreter signed for this project. The [local installation](local-install.md) sets it up, and `applemusic-mcp-secure` on this page stands for the full path of its launcher. Another Python gets `StoreInterpreterRejected`. Everywhere else, the tools that need no credential keep working.

## Import the private key

You need an [Apple Developer Program](https://developer.apple.com/programs/) membership.

1. [Developer Portal → Keys](https://developer.apple.com/account/resources/authkeys/list) → **+** → check **MusicKit** → Register → download the `.p8` (one time). Make a key only for this tool, with only the media service enabled. Note your **Key ID** and **Team ID**.
2. Run `applemusic-mcp-secure import-key AuthKey_ABC123.p8`. It asks for the two IDs (or pass `--team-id` and `--key-id`), checks the key, and stores it in the login keychain. With `-` instead of a path it reads the key from standard input.
3. Delete the `.p8` file and empty the Trash. Think of copies in backups and synced folders too.
4. Start the server at level `api`, and check with `APPLEMUSIC_LEVEL=api applemusic-mcp-secure status`.

The server makes a developer token from the key when it needs one. The token lives for up to one hour and stays in memory. At level `music` the server never opens the keychain. If the keychain is locked, a read that needs the key says so, and song search goes on through the public service.

## Your account data

Recently played, recommendations and the library without a Mac need a sign-in as well. These reads are disabled at every level: [ADR 0001](adr/0001-credential-storage-and-access-routes.md) admits a user token only from a sign-in that has passed its checks. `applemusic-mcp-secure login` stops with an error until then.

**Signing in through a browser is disabled in this fork.** The options `--safari`, `--chrome` and `--dev` are gone. `--port` is refused too, because the page that `login` will use takes a random free port. The server doesn't read the browser's cookies and doesn't get tokens from Apple's web player.

## If you were signed in with an earlier version

Token files from earlier versions are not used, and a token in `APPLEMUSIC_USER_TOKEN` isn't either: remove the variable from your configuration. None of them can be moved to the keychain. Import your private key for the catalog.

To see what was left in files, run `applemusic-mcp-secure migrate-legacy` in a terminal. With `--apply` it asks about each credential and removes the ones you confirm. See [credentials left by an earlier version](configuration.md#credentials-left-by-an-earlier-version).

## Remove credentials

- `applemusic-mcp-secure logout` deletes the Music User Token. The private key stays.
- `applemusic-mcp-secure reset` deletes both credentials and `config.json`, after a confirmation. If you deleted the `.p8` file, the keychain may hold the only copy.
- `applemusic-mcp-secure reset --all --force` is the full uninstall. It deletes both credentials only if the config directory still exists, see [Deleting local data](configuration.md#deleting-local-data).
- `applemusic-mcp-secure migrate-legacy --apply` removes credentials that an earlier version left in files, one by one.

Deleting a credential here does not make it invalid with Apple. The commands say how to revoke what they deleted.

## Which service answers

| Read | Music.app | Public iTunes Search | Apple Music API |
|---|:---:|:---:|:---:|
| Library, playlists, folders, ratings, Replay playlists, now playing | ✓ | ✗ | ✗ |
| Song search | ✗ | ✓ | ✓ |
| Albums, artists, charts, genres, ISRC | ✗ | ✗ | ✓ with a developer token |
| Recently played, recommendations, personal station | ✗ | ✗ | disabled |

Changes are refused on every one of them.
