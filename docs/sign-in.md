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
2. Run `applemusic-mcp-secure import-key "/Users/YOU/Downloads/AuthKey_ABC123.p8"`, with the full path of your file in quotes. The launcher works in a folder of its own, so the file name alone is not found, even from the folder that holds it. The command asks for the two IDs (or pass `--team-id` and `--key-id`), checks the key, and stores it in the login keychain. With `-` instead of a path it reads the key from standard input.
3. Delete the `.p8` file and empty the Trash. Think of copies in backups and synced folders too.
4. Start the server at level `api`, and check with `APPLEMUSIC_LEVEL=api applemusic-mcp-secure status`.

The server makes a developer token from the key when it needs one. The token lives for up to one hour and stays in memory. At level `music` the server never opens the keychain. If the key can't be used, the assistant gets the code `unavailable` for a read that needs it, and song search goes on through the public service. `APPLEMUSIC_LEVEL=api applemusic-mcp-secure status` shows the reason in the terminal.

## Keychain dialogs and refusals

**Don't expect a Keychain dialog.** The server and its commands switch these dialogs off for themselves before they use a credential, and use none if that fails. When macOS would ask, they get a refusal instead. If a dialog asks for access to an item called `applemusic-mcp-secure`, it doesn't come from them: choose Deny. The question about controlling Music is a different one, see [macOS permissions](configuration.md#macos-permissions).

| Message in the terminal | What to do |
|---|---|
| "The login keychain is locked" | Unlock it, for example in Keychain Access, and try again |
| "macOS refused access to the MusicKit private key item" | The item was probably saved by the Python of another installed version. Follow the steps below |
| "The MusicKit private key is still in the keychain" | macOS refused to delete the item. Go to step 3 below |

macOS ties each item to the signed Python that saved it. When a new version comes with another Python, [`update`](local-install.md#go-to-another-version) moves the credentials while both are installed. An item can stay behind if you deleted the old installation by hand and then installed a version with another Python. `import-key` doesn't replace an item that it can't read: it stops and changes nothing. To recover:

1. If an update stopped halfway, follow [its own steps](local-install.md#if-an-update-stops-halfway) instead. If the old version is still the active one, run `update`.
2. Make sure that you have the `.p8` file, or [make a new key](#import-the-private-key) at Apple. Then run `applemusic-mcp-secure reset`, which also deletes `config.json`.
3. If `reset` can't delete the item, open Keychain Access, look in the login keychain for `applemusic-mcp-secure`, and delete the item with the account `musickit-private-key`. For a Music User Token the account is `music-user-token`.
4. Run `applemusic-mcp-secure import-key "/Users/YOU/Downloads/AuthKey_ABC123.p8"` again, with the full path of your file. If you made a new key, revoke the old one at Apple.

To take everything away instead, [remove the installation](local-install.md#remove-it), which also checks that both items are gone.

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
