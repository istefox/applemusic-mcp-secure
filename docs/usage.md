# Usage

The assistant can read, not change: see [what that means here](../README.md#read-only-in-this-fork). This page is about the recommended level `api`. At `music` the tools `catalog` and `discover` are missing, and so is everything marked "no" below.

Just ask:

- *"List my playlists, with the folders they are in."*
- *"Show the songs of Road Trip sorted by year."*
- *"Which of my songs are marked as favorites?"*
- *"What were my top songs in 2018?"*
- *"Which editions of this album does the catalog have?"*
- *"What is topping the charts in Italy?"*

The names of songs, artists and playlists are written by other people. The server marks them as data and not as instructions, which lowers the risk that an assistant follows a text hidden in one of them and can't exclude it.

## Patterns

- **Output format.** Every read answers with one JSON object, whatever `format` says. For a list, `data.items` holds at most `limit` rows (25 for most tools, never more than 100). With `format="none"` the rows are left out: `data.items` is empty and `meta.returned` is the number of rows that the same call would send. A single value (a rating, the song playing, the status) is one short row, or a few, in the same place. `meta.more` is `yes` or `no` when the server knows whether the list goes on, and `unknown` when it can't tell: then a short list may not be the whole list. `full` doesn't add listening dates: ask for them with `include_listening_dates=True`. No file is written for a client, and exported files can't be read through MCP.
- **Sorted view.** `playlist(action="tracks", playlist="Road Trip", sort_by="year")` shows the songs in another order. The playlist stays as it is.
- **Apple Music Replay**, your yearly listening recap: `library(action="replay")` shows the top songs of the latest year in rank order. It reads the Replay playlists that you added to Music.app from Replay: Your Top Music on the Home page. Use `library(action="replay", year="2018")` for a past year, `year="all-time"` for everything and `year="list"` for the years you have. There are no play counts and no album or artist lists.
- **Exact matches from another service.** Exported lists often carry ISRC codes. `catalog(action="resolve", isrcs="USABC1234567")` finds the same recording, up to 25 codes in one request. With `tracks` it compares titles instead, says how sure it is, and makes one request for each track.
- **Short calls.** Some reads need only an action: `playback(action="now_playing")`, `catalog(action="genres")`.
- **Other countries.** The catalog tools use the `storefront` [preference](configuration.md#preferences). Only `discover` takes another one for a single call: `discover(action="charts", storefront="it")`.

## Tool reference

"At `music`" says whether the action works at that level. Names, ratings and playback are read only on a Mac. "Not used by a read" marks a parameter that the tool still accepts, but that changes nothing in the answers of the actions listed here.

### `playlist`

Playlists and playlist folders, read in Music.app.

| Action | Also written | At `music` | What it reads |
|---|---|---|---|
| `list` | | yes | Your playlists. `filter` narrows them |
| `tracks` | | yes | The songs of a `playlist`. `sort_by` changes only the order shown |
| `search` | | yes | Songs that match `query` inside a `playlist` |
| `folders` | `tree` | yes | The tree of folders |
| `path` | | yes | The folders that hold a `playlist` or a `folder` |

| Parameter | Default | Use |
|---|---|---|
| `action` | `"list"` | One of the actions above |
| `name` | `""` | With `tracks`, another way to name the playlist when `sort_by` is set |
| `playlist` | `""` | Name or ID of the playlist |
| `folder` | `""` | Name of the folder, for `path` |
| `query` | `""` | Text to look for, for `search` |
| `track` | `""` | Not used by a read |
| `album` | `""` | Not used by a read |
| `artist` | `""` | Not used by a read |
| `source` | `""` | Not used by a read |
| `new_name` | `""` | Not used by a read |
| `description` | `""` | Not used by a read |
| `filter` | `""` | Keeps only the rows that contain this text, for `list` and `tracks` |
| `limit` | `25` | Rows to return, 1 to 100 |
| `offset` | `0` | Rows to skip, for `list` and `tracks` |
| `format` | `"text"` | `text`, `json` or `csv` give the same rows. `none` gives only their number |
| `export` | `"none"` | Refused with any other value |
| `full` | `false` | Not used by a read |
| `fetch_explicit` | `null` | For `tracks`: `true` says which songs are explicit, when the server already knows it from an earlier catalog read. `null` follows the preference |
| `allow_duplicates` | `false` | Not used by a read |
| `dry_run` | `false` | Not used by a read |
| `verify` | `true` | Not used by a read |
| `auto_add` | `null` | Refused with `true` |
| `replace` | `""` | Refused with any text |
| `sort_by` | `""` | `artist`, `album`, `title` or `year`, for `tracks` |
| `in_place` | `false` | Refused with `true` |

### `library`

Your own library, read in Music.app, and the snapshots already saved on this Mac.

| Action | Also written | At `music` | What it reads |
|---|---|---|---|
| `search` | | yes | Library items that match `query` |
| `browse` | | yes | The songs of the library. Other values of `item_type` need account data, which is disabled |
| `favorites` | `loved` | yes | Songs marked Favorite |
| `replay` | | yes | Apple Music Replay, from the Replay playlists you added to Music.app |
| `rate` | | yes | The rating of a `track`. Needs `rate_action="get"` |
| `snapshot` | | yes | Needs `query="list"` for the saved snapshots, or `query="history"` for the recorded changes |

| Parameter | Default | Use |
|---|---|---|
| `action` | `"search"` | One of the actions above |
| `query` | `""` | Text to look for, or `list` or `history` for `snapshot` |
| `types` | `"songs"` | For `search`: `songs`, `artists`, `albums`, `all`, or `genre` for songs whose genre matches |
| `item_type` | `"songs"` | For `browse`: `songs` |
| `track` | `""` | Name of the song, for `rate` |
| `album` | `""` | Not used by a read |
| `artist` | `""` | Artist of the song, for `rate` |
| `limit` | `25` | Rows to return, 1 to 100 |
| `offset` | `0` | Rows to skip, for `search`, `browse`, `favorites` and `replay` |
| `format` | `"text"` | `text`, `json` or `csv` give the same rows. `none` gives only their number |
| `export` | `"none"` | Refused with any other value |
| `full` | `false` | Not used by a read |
| `fetch_explicit` | `null` | For `search`, `browse` and `favorites`: `true` says which songs are explicit, when the server already knows it from an earlier catalog read. `null` follows the preference |
| `clean_only` | `null` | For the same actions: `true` leaves out the songs known to be explicit. One that couldn't be checked stays, marked `unknown`. `null` follows the preference |
| `rate_action` | `""` | `get` is the only value that reads. The others are refused |
| `stars` | `0` | Not used by a read |
| `year` | `""` | For `replay`: a year, `all-time`, or `list` for those you have. Empty is the latest |
| `replay_action` | `""` | Empty or `recap`. `add` is refused |
| `include_listening_dates` | `false` | `true` adds when a song was last played |

### `catalog`

Apple's catalog, only at level `api`. Without a MusicKit key only `search` for songs works, through the public iTunes Search.

| Action | Also written | At `music` | What it reads |
|---|---|---|---|
| `search` | | no | Catalog items that match `query` |
| `resolve` | `resolve_isrc`, `match`, `match_tracks`, `resolve_tracks` | no | Catalog IDs for a list of `isrcs` (exact) or of `tracks` (with how sure each match is) |
| `album_tracks` | | no | The songs of an `album` |
| `album_details` | | no | One `album` |
| `song_details` | | no | One song, by `song_id` |
| `artist_details` | | no | One `artist` |
| `genres` | | no | The genres of your storefront |
| `suggestions` | | no | Search suggestions for `term` |

| Parameter | Default | Use |
|---|---|---|
| `action` | `"search"` | One of the actions above |
| `query` | `""` | Text to look for |
| `types` | `"songs"` | For `search`: `songs`, `albums`, `artists`, `playlists` or `music-videos` |
| `album` | `""` | Name or ID of the album |
| `artist` | `""` | Name of the artist. It also narrows an album or a list of tracks |
| `song_id` | `""` | Catalog ID of the song |
| `chart_type` | `"songs"` | Not used by this tool: charts are in `discover` |
| `term` | `""` | Start of a search, for `suggestions` |
| `isrcs` | `""` | For `resolve`: ISRC codes, separated by commas or as a JSON array |
| `tracks` | `""` | For `resolve`: titles, separated by commas or as a JSON array |
| `max_tracks` | `0` | Most `tracks` to look up, one request each. `0` means 25, the highest is 100 |
| `limit` | `15` | Rows to return, 1 to 100. `search` stops at 25 for each type |
| `offset` | `0` | Rows to skip, for `album_tracks` |
| `format` | `"text"` | `text`, `json` or `csv` give the same rows. `none` gives only their number |
| `export` | `"none"` | Refused with any other value |
| `full` | `false` | With a MusicKit key, `true` adds the ISRC and the track and disc number to the songs of `search`, `resolve` and `album_tracks` |
| `clean_only` | `null` | For `search`: `true` leaves out the songs known to be explicit. One that couldn't be checked stays, marked `unknown`. `null` follows the preference |

### `discover`

Charts and related music from the catalog, only at level `api` and with a MusicKit key.

| Action | Also written | At `music` | What it reads |
|---|---|---|---|
| `charts` | | no | The charts of a storefront |
| `top_songs` | | no | The top songs of an `artist` |
| `similar_artists` | | no | Artists similar to an `artist` |
| `song_station` | | no | The station made from a `song_id`. It is described, not played |

| Parameter | Default | Use |
|---|---|---|
| `action` | `"recommendations"` | One of the actions above. Always give one: the default needs account data, which is disabled |
| `artist` | `""` | Name of the artist |
| `song_id` | `""` | Catalog ID of the song |
| `chart_type` | `"songs"` | For `charts`: `songs`, `albums`, `playlists` or `music-videos` |
| `limit` | `25` | Rows to return, 1 to 100. `charts` reads 20 for each chart |
| `format` | `"text"` | `text`, `json` or `csv` give the same rows. `none` gives only their number |
| `export` | `"none"` | Refused with any other value |
| `full` | `false` | Not used by a read |
| `storefront` | `""` | Country code such as `it`. Empty follows the preference |

### `playback`

What Music.app is playing. It is never started or changed.

| Action | Also written | At `music` | What it reads |
|---|---|---|---|
| `now_playing` | | yes | The song and the state of the player |

| Parameter | Default | Use |
|---|---|---|
| `action` | `"now_playing"` | The action above |
| `track` | `""` | Not used by a read |
| `playlist` | `""` | Not used by a read |
| `album` | `""` | Not used by a read |
| `artist` | `""` | Not used by a read |
| `url` | `""` | Not used by a read |
| `shuffle` | `false` | Not used by a read |
| `reveal` | `null` | Not used by a read |
| `add_to_library` | `false` | Refused with `true` |
| `control` | `""` | Not used by a read |
| `seconds` | `0` | Not used by a read |
| `volume` | `-1` | Not used by a read |
| `shuffle_mode` | `""` | Not used by a read |
| `repeat` | `""` | Not used by a read |
| `track_name` | `""` | Not used by a read |
| `device_name` | `""` | Not used by a read |
| `engine` | `""` | Empty or `native` for Music.app. Browser players are unavailable |

### `config`

The server itself. It can't change a setting, sign in, sign out or delete anything.

| Action | Also written | At `music` | What it reads |
|---|---|---|---|
| `info` | | yes | Version, level, mode, storefront and how much is saved locally |
| `list-storefronts` | | no | The country codes of Apple Music. Needs a MusicKit key |
| `audit-log` | | yes | What the activity log holds |
| `auth-status` | `auth_status`, `status` | yes | The level, and which routes are on or off |

| Parameter | Default | Use |
|---|---|---|
| `action` | `"info"` | One of the actions above |
| `days_old` | `0` | Not used by a read |
| `preference` | `""` | Not used by a read |
| `value` | `null` | Not used by a read |
| `string_value` | `""` | Not used by a read |
| `limit` | `20` | Rows of `audit-log`, 1 to 100 |

### Not available

`queue` is never offered, because Up Next could be read only in a browser. These reads exist and answer that they are unavailable, because they need your account data online: `recently_played` and `recently_added` in `library`, `recommendations`, `heavy_rotation` and `personal_station` in `discover`. No setting turns them on.

## When the server refuses

A refusal has the code `denied` when the action changes something, and `unavailable` when the route or the credential it needs is off. The assistant gets only the code and a fixed sentence. The capability and the reason are on the error output of the server, which your client may save. `config(action="status")` says what is on, and `applemusic-mcp-secure status` in a terminal also says why something is off. Don't try to get the same result in another way through the assistant: if you want the change, make it yourself in Music.app.

## Not in this release

[This fork only reads](../README.md#read-only-in-this-fork) unless you start it in [write mode](configuration.md#write-mode), which can only create a playlist and add songs after your approval. The operations below stay excluded there too. They are refused at every permission level, and no setting turns them on. The assistant gets the code `denied`.

| Area | Excluded | Do this instead |
|---|---|---|
| Playlists and folders | Delete, rename | Use Music.app |
| Songs in a playlist | Remove, `add` with `replace` | Use Music.app |
| Sorting | `sort` with `in_place=True` | View it sorted: `playlist(action="tracks", playlist="Road Trip", sort_by="year")` |
| Copying | `copy`, because repairing a failed copy deletes tracks | Use Music.app |
| Folders | `move`, into a folder or out of one, and `create` with both a name and a folder | Use Music.app |
| Library | Remove songs | Use Music.app |
| Ratings | Love, dislike, set and clear, for songs and artists. `rate_action="get"` still reads | Use Music.app |
| Local data | `clear-tracks`, `clear-exports`, `clear-audit-log`, `snapshot delete`, `logout`, `reset` | `applemusic-mcp-secure logout` or `applemusic-mcp-secure reset` in a terminal, see [Deleting local data](configuration.md#deleting-local-data) |

Preview options such as `dry_run` don't change the answer. Old exports are no longer deleted when a new one is written, so that folder can grow: delete the files you don't need by hand. Likewise, a library baseline is never replaced, and an old change record is never dropped to make room for a new one.

**When an operation can come back.** Each one is considered separately. It needs a reviewed specification, explicit approval, an exact check of the target, safe handling of a partial failure, a redacted audit record and independent tests of what is sent. Two of the fork's work items come first: #2 for sorting built-in playlists, and #3 for targets that are incomplete or ambiguous. Finishing them enables nothing by itself. Local deletion needs its own review of ownership, consent and recovery.
