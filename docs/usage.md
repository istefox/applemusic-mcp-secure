# Usage patterns

> This page comes from the original project and also describes changes, playback, exports and web sign-in, which this fork [refuses](../README.md#read-only-in-this-fork).

Just talk to your assistant:

- *"Create a playlist called Road Trip and fill it with upbeat 90s alternative."*
- *"Add Hey Jude to my Road Trip playlist, and drop the last 3 tracks from my workout one."*
- *"Organize my playlists into Rock, Jazz, and Electronic folders."*
- *"Play my workout playlist on shuffle, and queue up Bohemian Rhapsody next."*
- *"Find songs similar to Bohemian Rhapsody and add them to my library."*
- *"What have I been listening to lately, and what's topping the charts?"*
- *"Export my library to CSV."*

## Patterns

- **`track` is one parameter that batches.** Pass a single name or ID, a comma- or newline-separated list, or a JSON array (`["A","B"]` or `[{"name":"A","artist":"X"}]`). Whole albums via `album`.
- **Importing a playlist from elsewhere? Resolve first, then add.** `catalog(action="resolve", …)` turns a track list into catalog IDs and writes nothing. Pass `isrcs=` when you have them — Spotify, Rekordbox, and Plex exports all carry ISRCs — and it matches *exactly*, 25 per request, instead of one fuzzy search per track (which is what puts a large import into `429` territory). Pass `tracks=` for titles/artists and it reports how confident each match is, so a wrong edition gets caught before it's written — that path costs one request per track, so it stops at 25 unless you raise `max_tracks`. Either way the IDs go straight to `playlist(action="add", track=…, auto_add=True)`, which also adds the songs you don't have to your library; with `auto_add` off those are skipped.
- **Previewing an add? `playlist(action="add", …, dry_run=True)`.** Same resolution the real add would do, plus a diff against what's already in the playlist, writing nothing. Ask for `Dont Let Me Down` without an artist and you get The Chainsmokers, not The Beatles — this is where you see that before it lands. It previews matching and duplicates only; it doesn't claim to predict whether the write itself succeeds.
- **Adding to a playlist** auto-searches the catalog and skips duplicates. Set the `auto_add` preference to `true` for "fill this playlist" workflows (default `false`). `track` also accepts a **catalog song id** (e.g. `1440857781`) to pin an exact edition when a name would be version-ambiguous. Adding by ID needs API access. An ID that isn't in your library is skipped unless `auto_add` is on, the same as a name.
- **Adding a not-yet-owned catalog track to a *Music.app-made* playlist is two-step.** The dev-token API can't write those playlists, so the tool adds the track to your library over the API, then attaches it locally once iCloud syncs it down (usually seconds). If the sync is slow you'll get "added to your library — re-run to attach"; just re-run the same add. Rarely, if the sync stalls past ~20s, Music.app briefly flashes as a last-resort sync nudge (focus returns to your previous app) — expected, not a glitch.
- **Output format.** Every read answers with one JSON object, whatever `format` says. For a list, `data.items` holds at most `limit` rows (25 for most tools, never more than 100). With `format="none"` the rows are left out: `data.items` is empty and `meta.returned` is the number of rows that the same call would send. A single value (a rating, the song playing, the status) is one short row, or a few, in the same place. `meta.more` is `yes` or `no` when the server knows whether the list goes on, and `unknown` when it can't tell: then a short list may not be the whole list. `full` doesn't add listening dates: ask for them with `include_listening_dates=True`. No file is written for a client, and exported files can't be read through MCP.
- **Apple Music Replay**, your yearly listening recap: `library(action="replay")` shows the top songs of the latest year in rank order. It reads the Replay playlists that you added to Music.app from Replay: Your Top Music on the Home page. Add `year="2018"` or `year="all-time"` for other periods (`year="list"` shows which you have). There are no play counts and no album or artist lists.
- **URL playback** handles albums, playlists, and songs: `playback(action="play", url="https://music.apple.com/...")`.
- **Storefronts:** catalog actions take an optional `storefront` (for example `storefront="it"`) to query other regions without changing your default.

## Not in this release

[This fork only reads](../README.md#read-only-in-this-fork) for now. The operations below stay excluded even when creating playlists and adding songs become available. They are refused at every permission level, and no setting turns them on. The reply is always "This operation is excluded from this release. Perform it manually in Music.app."

| Area | Excluded | Do this instead |
|---|---|---|
| Playlists and folders | Delete, rename | Use Music.app |
| Songs in a playlist | Remove, `add` with `replace` | Use Music.app |
| Sorting | `sort` with `in_place=True` | View it sorted: `playlist(action="tracks", sort_by=…)` |
| Copying | `copy`, because repairing a failed copy deletes tracks | Use Music.app |
| Folders | `move`, into a folder or out of one, and `create` with both a name and a folder | Use Music.app |
| Library | Remove songs | Use Music.app |
| Ratings | Love, dislike, set and clear, for songs and artists. `rate_action="get"` still reads | Use Music.app |
| Local data | `clear-tracks`, `clear-exports`, `clear-audit-log`, `snapshot delete`, `logout`, `reset` | `applemusic-mcp-secure logout` or `applemusic-mcp-secure reset` in a terminal, see [Deleting local data](configuration.md#deleting-local-data) |

Preview options such as `dry_run` don't change the answer. Old exports are no longer deleted when a new one is written, so that folder can grow: delete the files you don't need by hand. Likewise, a library baseline is never replaced, and an old change record is never dropped to make room for a new one.

Adding songs will follow the same rule: if it stops halfway, the ones already added stay. Nothing is removed to undo it: check the playlist and correct it in Music.app.

**When an operation can come back.** Each one is considered separately. It needs a reviewed specification, explicit approval, an exact check of the target, safe handling of a partial failure, a redacted audit record and independent tests of what is sent. Two of the fork's work items come first: #2 for sorting built-in playlists, and #3 for targets that are incomplete or ambiguous. Finishing them enables nothing by itself. Local deletion needs its own review of ownership, consent and recovery.
