# Local installation

This is how to install this fork's own code on a Mac. It is published nowhere: no package index, registry or plugin has it. You choose one commit, review it, and install exactly that.

**Requirements:** an Apple silicon Mac with macOS 27 or later, `git`, any `python3` from version 3.9, and about 2 GB of free space. Run everything as the user who will use the server, without `sudo`.

## 1. Choose a commit

```bash
git clone https://github.com/istefox/applemusic-mcp-secure.git
cd applemusic-mcp-secure
git switch --detach COMMIT_SHA
```

Replace `COMMIT_SHA` with the full 40-character hash of the commit you reviewed, here and below. A branch, a tag or a short hash is refused, because it can change or be ambiguous. `scripts/local-install.json` lists every file and every download that this commit installs. Checking the commit out matters only for the script itself: it refuses to run if it isn't the one of that commit. Everything it installs is read from Git, so local changes and extra files don't get in.

## 2. Get the pinned files

```bash
python3 -I scripts/install_local.py stage --commit COMMIT_SHA --output ~/applemusic-staged
```

Cloning and this step use the network, the later ones don't. `stage` downloads uv, Python and the packages from the addresses in `scripts/local-install.json`, and keeps a file only if its SHA-256 is the one written there. Run it again to complete an interrupted download.

## 3. Install

```bash
python3 -I scripts/install_local.py install --offline --commit COMMIT_SHA --input ~/applemusic-staged
python3 -I scripts/install_local.py verify --commit COMMIT_SHA
```

`install` checks every file again, builds the new version in a folder of its own, starts it once, and only then makes it the active one. If a step fails, the version from before stays active. `verify` compares the installed files, the signature and the launcher with the commit, and prints the version and the commit.

Everything is in `~/Library/Application Support/applemusic-mcp-secure`, readable only by you. Afterwards you can delete the downloaded files.

## 4. Set up your client

The client needs the full path of the launcher. Replace `YOU` with your user name:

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

`api` is the recommended level: Music.app, plus Apple's public song search and, with a key of your own, the official catalog. Write `music` to stay without a network: see [permission level](configuration.md#permission-level). The entry needs nothing else: don't add credentials or an `env` section to it. Where the file is depends on the client, see [settings](configuration.md#settings).

Remove any server entry or plugin of the original project (`applemusic-mcp`) from the client, or it keeps running next to this one. The path stays the same after an update.

In a terminal, commands such as `status` and `import-key` are run with the same launcher:

```bash
"$HOME/Library/Application Support/applemusic-mcp-secure/applemusic-mcp-secure" status
```

The rest of the documentation writes `applemusic-mcp-secure` for that path. The installer doesn't change `PATH`.

`status` started this way describes the terminal's own settings, so without `APPLEMUSIC_LEVEL` it reports level `music`. The next step shows the level of the server itself.

## 5. Try it without an assistant

This starts the server as a client does, and you talk to it by hand. Nothing here contacts Music.app or Apple. The last line looks in the login keychain for the credentials of this project.

```bash
"$HOME/Library/Application Support/applemusic-mcp-secure/applemusic-mcp-secure" serve --level api
```

The server waits for messages, one JSON object per line. Paste these lines one at a time and press Enter after each:

```text
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"terminal","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"config","arguments":{"action":"status"}}}
```

| Line | What to look for in the answer |
|---|---|
| 1 | The server's name is `io.github.istefox/applemusic-mcp-secure` |
| 2 | There is no answer |
| 3 | Six tools: `playlist`, `library`, `catalog`, `discover`, `playback`, `config` |
| 4 | Level `api`, and the routes with `enabled` true or false. "Library and playlist changes" is false |

Press Ctrl+D on an empty line to stop the server. The first start also creates the [config folder](configuration.md#files). The others are made when they are needed.

## Go to another version

Quit every client that uses the server first. If one is still running, nothing is changed.

Get the new commits, review the difference, then check out the one you chose:

```bash
git fetch origin
git log --oneline HEAD..origin/main
git diff HEAD COMMIT_SHA
git switch --detach COMMIT_SHA
```

Look with care at `pyproject.toml`, `uv.lock` and `scripts/local-install.json`: they decide which dependencies are installed. Then run `stage` for that commit, `update` in place of `install`, and `verify`:

```bash
python3 -I scripts/install_local.py stage --commit COMMIT_SHA --output ~/applemusic-staged
python3 -I scripts/install_local.py update --offline --commit COMMIT_SHA --input ~/applemusic-staged
python3 -I scripts/install_local.py verify --commit COMMIT_SHA
```

Going back to an earlier commit works in the same way. The version from before stays on disk until the next update.

If the pinned Python is the same, only the application changes and the keychain isn't opened. If it is another one, `update` also moves the stored credentials, because macOS ties them to the Python that saved them. Before that:

- Make sure that you still have the `.p8` file, or that you can make a new key at Apple. A power cut in that short moment can lose the stored one.
- Unlock the login keychain, and don't turn the Mac off.

If the credentials can't be moved, they are put back and the old version stays active.

If you press Ctrl-C or close the terminal, run `verify` with the new commit to see whether it is active. Before the switch everything is undone. After it the new version stays.

## If an update stops halfway

The credentials could not all be put back, or the Mac lost power in the middle. The file `recovery-required.json` in the installation folder says so. Until it is gone, the server and its commands don't start, and nothing can be installed. No credential is written in it.

1. Quit every client that uses the server.
2. Delete `recovery-required.json` by hand.
3. Run `applemusic-mcp-secure reset`. It deletes both credentials and `config.json`, and asks first. If it can't delete an item, delete the items called `applemusic-mcp-secure` in the Keychain Access app.
4. Run `applemusic-mcp-secure import-key "/Users/YOU/Downloads/AuthKey_ABC123.p8"` with the full path of your key file. If you don't have it any more, [make a new key](sign-in.md#import-the-private-key) and revoke the old one at Apple.
5. Run `update` again if you still want the other version.

To start over instead, [remove the installation](#remove-it) and install again.

## Errors

| Message | What to do |
|---|---|
| Exit code 3, "these old folders are still there" | The new version is active. Delete the listed folders by hand |
| "The server is running, or another install is" | Quit the clients, then try again |
| "was not downloaded" | Check the network and run `stage` again. Nothing was kept from that file |
| "is not the pinned file" | Delete that file from the staging folder and run `stage` again. If it happens again, don't install: the download isn't what was reviewed |
| "The installation is damaged" | Run `verify` to see what differs. Then move the installation folder away and install again |

## Folders of the original project

This fork uses `~/.config/applemusic-mcp-secure`, `~/.cache/applemusic-mcp-secure` and `~/.applemusic-mcp-secure`. Those of the original project, or of an earlier version of this fork, end in `applemusic-mcp`. The server doesn't read, move or delete them. Only `applemusic-mcp-secure migrate-legacy`, which you start yourself, looks there for [credentials left by an earlier version](configuration.md#credentials-left-by-an-earlier-version) and removes those you confirm. Don't copy the old `config.json`: it may hold a token. To keep your preferences, set them again by hand in the `config.json` of the new folder. If you don't use the original project any more, look inside the old folders and delete them yourself: they may contain tokens and a private key.

## Remove it

Keep this order: without the installed Python, the credentials can be deleted only in the Keychain Access app.

1. Remove the server from your clients and quit them.
2. Delete the credentials and the local data. The command asks you to type a sentence, see [deleting local data](configuration.md#deleting-local-data):

   ```bash
   "$HOME/Library/Application Support/applemusic-mcp-secure/applemusic-mcp-secure" reset --all --force
   ```

3. Read how the command ended. Only "Full reset complete" means that it deleted the credentials and the folders:

   - "The reset did not include the keychain", exit code 0: the config folder didn't exist. The other folders are deleted, the keychain wasn't touched.
   - "none of the directories exists", exit code 1: there was no folder to delete, and the keychain wasn't touched. A credential can still be there.
   - Any other refusal, or an incomplete reset: see [deleting local data](configuration.md#deleting-local-data) before you go on.

   In every case, also after exit code 1, check both keychain items. Run both commands: one item can be gone and the other still there. They only look, and don't show what is stored:

   ```bash
   security find-generic-password -s applemusic-mcp-secure -a musickit-private-key
   security find-generic-password -s applemusic-mcp-secure -a music-user-token
   ```

   Each must answer "The specified item could not be found in the keychain". If one is still there, run `applemusic-mcp-secure reset`, which can create the config folder again, then repeat step 2 to delete that folder, and look again. You can also delete the items called `applemusic-mcp-secure` in Keychain Access. Don't run `status` after this: it creates the config folder too.
4. Delete `~/Library/Application Support/applemusic-mcp-secure`.
5. Delete what you made during the installation: the cloned folder, `~/applemusic-staged` and, if you built an archive, `~/applemusic-build`.
6. If you no longer need the MusicKit key, [revoke it with Apple](configuration.md#removed-here-is-not-revoked-with-apple): deleting it here doesn't. Turn off the Automation permission too, if [nothing else needs it](configuration.md#macos-permissions).

This doesn't reach backups, synced folders, or what your client and the assistant's provider have saved.

## What this does and doesn't protect against

- It protects against installing something else than the reviewed commit and the pinned files: another package with the same name, a moved branch, a changed download, local changes.
- It doesn't replace the review. The commit decides what is installed, the pins included.
- The signature is made on your Mac and has no developer certificate. It lets the keychain tell this Python apart from others. It doesn't protect against a program that already runs as your user.

## Check an archive

`build` writes the application's files as one archive, with a list of their hashes. Two builds of the same commit are equal, byte by byte, so two people can compare them. The installer doesn't need it.

```bash
python3 -I scripts/install_local.py build --commit COMMIT_SHA --output ~/applemusic-build
```

To compare an archive with the commit, add `--archive` and the path of the `.zip` file to [`verify`](configuration.md#installer-script). The command checks the archive first and then the installation, so it fails if nothing is installed, even when the archive is right. Without an installation, compare the hash that `build` prints with the one from the other person.
