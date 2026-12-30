# ADR 0002: Write confirmation

- **Status:** Accepted on 2026-12-27, after the security review and the written approval of the maintainer
- **Amendment:** On 2026-12-28 the maintainer approved a change to implementation order only. All security decisions, acceptance criteria and stop conditions remain in force.
- **Clarification:** On 2026-12-30 the engine contract was completed. Added: the result `not_attempted`, the effects of a cancellation up to and after the first write, a time limit for every real write, the refusal of a new name that is not in its cleaned form, a count of the pause that stops at three, and a limit of 1,024 bytes for its record. The approved times, pauses and length limits are the same.
- **Date:** 2026-12-26
- **Backlog item:** AM-005A. Implemented by AM-005B (confirmation engine) and AM-005C (first two operations).
- **Scope:** how a person approves a change before this server makes it. No code changes in this document.

## Decision in short

1. A write needs an approval given in a **native macOS window opened by the server**. `Cancel` is the default button.
2. A tool parameter is never an approval, whatever its name. The assistant can only ask for the window to be shown.
3. The window shows the complete operation, built by the server: name and exact ID of the playlist, title, artist and album of every track, effects on the library.
4. An approval is used at once, by the operation that was shown, one time. It is never kept for later and never returned to the assistant. Only the audit log records that it was given.
5. No answer, a late answer, a locked screen, a missing graphical session, an error or any doubt is a refusal. There is no fallback to a weaker channel.
6. Write mode does not start when interface control is enabled in the server, or when the app that hosts the server has the macOS permission for it: a program could then press the button.

### Note of 2026-12-27: startup settings after AM-007

The decision does not change. Some examples below describe the startup settings of upstream 0.25.1, which AM-007 replaced ([configuration](../configuration.md)):

- With no level set, the level is now `music`. `web` and `full` are old names for `api`. None of them turns on interface control.
- `--allow-ui` and its variable stop the server at startup, in every mode. Refusals no longer suggest them.
- So `capabilities.current().ui` is `False` on every server that starts. The write-mode rule stays as written: it looks at the resulting capability, and it still refuses if the hosting app has the permission or if that is unknown.
- Read the startup tests in "Tests expected" and the AM-004 row in "Differences from the backlog items" this way: `full` and no level pass the check on interface control; `--allow-ui`, its variable, and a permission that is present or unknown still stop the start.

### Choices of the maintainer

The maintainer approved these values on 2026-12-27 and the rest of the document uses them. A later change of any of them needs a new approval, not a new mechanism.

| Point | Approved | Alternative not chosen |
|---|---|---|
| How long the window stays open | 2 minutes. There is time to read a list; the first tool call answers "waiting" and the result comes from a second call | 40 seconds. Usually everything happens in one call, but there is little time to read |
| Language of the window | English, like every other text of the server, with all strings in one table so that a translation can be added later | English and Italian, chosen from the macOS language |
| Tracks per operation | At most 25, and only if the whole list is visible in the window. On a small laptop screen this is about 10 to 15 tracks (estimate, see [Length limits](#length-limits)) | A fixed lower number, such as 10 |
| Write mode when interface control is enabled in the server: by `--allow-ui`, by its variable, by level `full` or because no level is set | Not possible, the server stops at startup. It is a new rule for AM-004 | Possible, with a warning for the person |
| Write mode when the app that hosts the server has the macOS permission to control the interface | Not possible, the server stops at startup. An app that holds the permission for another reason cannot host write mode until the permission is removed | Possible, with a warning for the person. An assistant that can use that permission could then press `Approve` |

## Context

The server gives an AI assistant tools that act on a personal Apple Music library. Some tools accept parameters such as `confirm` or `allow_duplicates`. The caller fills them in, and the caller is a language model. They help to avoid mistakes, but they do not show that a person agreed.

The fork is read-only by default (AM-004). Write mode is an explicit startup option and starts with two operations only: create a playlist and add tracks to a playlist (AM-005C).

Constraints that shape the decision:

- **Client time limits.** The shortest documented limit for a tool call is 60 seconds, the default of Codex [S11]. User reports give the same figure for local servers in Claude Desktop; there is no official figure for that case [S13]. Claude documents 240 seconds for remote connectors [S10]. Claude Code has no short limit for local servers [S9].
- **SDK behaviour.** With `mcp` 1.30.0 a synchronous tool runs on the event loop and blocks it. With `mcp` 2.x it runs in a worker thread. The project supports both [S14].
- **Responsible app.** macOS permissions belong to the app that starts the server, which is the MCP client, not to the server.

## Threat model

The confirmation governs the writes made **through this server**. It is not a protection for the whole account.

| Who or what | Covered | Why |
|---|---|---|
| Assistant that misunderstands the request | Yes | The window shows the playlist with its exact ID, and title, artist and album of every track |
| Assistant steered by hostile text, with only the tools of this server | Yes | It can ask for the window, it cannot answer it |
| Assistant that describes the change wrongly in the chat | Yes | The window text comes from the server and is complete on its own |
| Misleading names in playlists, tracks or albums | Yes | Names are data: cleaned, quoted and limited in length |
| Client that approves tool calls or answers prompts automatically | Yes | The client takes no part in the approval |
| Assistant that can control the screen, mouse or keyboard | No | It can press `Approve`. It can also operate Music directly. Write mode does not start when the hosting app has this permission, but the server cannot see the permissions of other programs |
| Assistant with a shell on the same account | In part | Pressing the button needs the macOS permission to control the interface, which a shell does not have by itself [S6] (to be proved, check 14). However, a shell started by the same app normally shares its Automation permission for Music, so it can change the library without this server and without any window |
| Assistant that can edit the files of the server | No | No confirmation inside the application is enough. The installation must be protected separately |
| Another person at the unlocked Mac | No | The window shows that someone at the unlocked session agreed, not who |

The "Yes" rows hold on two conditions: in write mode every write goes through the confirmation engine (AM-004), and no text from the caller reaches a script as code. AM-005B and AM-005C must prove both with tests.

Consequences for the project:

- Write mode starts only if interface control is off in the server. The rule looks at the resulting capability, `capabilities.current().ui`, and not at one option: `--allow-ui`, its variable, level `full` and no level at all turn it on today [S19]. Write mode therefore needs one of the levels `music`, `api` or `web`, and the project never asks for the permission that could press `Approve`.
- Write mode does not start if the app that hosts the server has the interface-control permission, or if the server cannot tell. The check is repeated before a window opens and while it is open. It does not stop an assistant that wants to get around the control, because with that permission it can operate Music directly. It prevents a different case: an assistant that only wants to finish its task presses `Approve`, and the audit log holds an approval that nobody gave.
- The reason is explained in full only to the person: on the standard error output of the server, which the client may keep in its log, and in the documents. No text returned by a tool connects the permission with the window. The command line tool can explain the rule, but it reads the permission of the terminal it runs in, not the one of another app.
- When write mode ships, `SECURITY.md` must state the cases that are not covered or covered in part, including a shell started by the same app, and advise against giving the interface-control permission to the app that hosts the assistant.

## Options compared

All sources were read on 2026-12-26 and are listed at the end. Cells without a source are our own analysis.

| Criterion | A. Native window opened by the server | B. Touch ID or password (LocalAuthentication) | C. MCP elicitation | D. Approval from a separate terminal |
|---|---|---|---|---|
| Who can answer | Someone at the unlocked graphical session | The owner of an enrolled finger or Apple Watch, or who knows the account password [S7] | Whatever the client decides. The specification mandates no interaction model [S12]; the SDK says that a client may generate the answer [S14]; Claude Code documents hooks that answer with no dialog [S9] | Anyone who can run a command with the same account |
| Shows the exact operation | Yes, within the size of the window | No. One short sentence: the list would need a second window [S7] | Yes, as drawn by the client | Yes, with no size limit |
| Depends on the client | No | No | Yes. Claude documents it for remote servers and for Claude Code; a local server in Claude Desktop is not covered [S10]. The Codex and ChatGPT pages do not mention it [S11][S16] | No |
| Assistant with MCP tools only | Cannot answer | Cannot answer | The server cannot tell a person from an automatic answer | Cannot answer |
| Assistant that controls the interface | Can press the button | Cannot supply a finger, can type a password that it knows | Can answer | Can type the command |
| Assistant with a shell only | Cannot press the button without the macOS permission to control the interface [S6] (to be proved, check 14) | Cannot answer | Can change the client configuration if it can write to it | Can run the approval command |
| Locked screen, SSH, no graphical session | No window, so refusal | No dialog, so refusal (to be verified) | An answer may arrive with nobody at the Mac | Works over SSH, so nobody has to be at the Mac |
| macOS permissions | None expected for the window [S1][S6] | None documented. Use from an unsigned Python process is not documented: insufficient data [S7] | None | None |
| New dependencies | None, `/usr/bin/osascript` is part of macOS | `pyobjc-framework-LocalAuthentication`. Version 13.1 needs Python 3.11, version 12.2.2 accepts 3.10 [S8] | None, but the current form needs `mcp` 2.x [S10] | None, but operations must be stored on disk and passed between processes |
| Client time limits | The wait is split over several calls | Same as A | The client has its own limit. Claude advises planning for 90 seconds in chat [S10] | Same as A, with longer waits |
| Effort | Small: one constant script and the engine | Medium: the engine, a new framework and a window for the list | Small in code, large in tests: each client and version behaves differently | Medium: a command, storage and a channel between processes |
| Result | **Chosen** | Possible extra step later | Not an approval | Rejected |

**Why A.** It is the only option that shows the complete operation, needs no client support, cannot be answered with the tools of this server and adds no dependency. Its weak point is an assistant that controls the interface. That assistant can also operate Music without this server, so a stronger window would not stop it.

**Why not B alone.** It proves more about who answers, but the person would approve a sentence and not a list. Apple also advises against asking for the account password at the request of an application [S7]. If the project ever allows destructive operations, B can be added after the window of option A, as a second step.

**Why not C.** The server cannot know whether a person answered. An answer received through elicitation never counts as an approval, not even when the window is unavailable.

**Why not D.** The approval becomes a command that any program of the same account can run, so it protects less than A against an assistant with a shell.

**Also considered.** MCP tasks help with long waits, not with proving that a person agreed, and depend on the client. A local web page opened by the server can be answered by any program that can reach it, and by browser automation.

### How the window is opened

| Mechanism for option A | Result |
|---|---|
| `display dialog` through `/usr/bin/osascript` | **First choice.** Default button, cancel button, their keys and the time limit are documented [S1][S2]. The window lives in a separate process that the server can end |
| `CFUserNotification` through PyObjC, already installed | First fallback. Made for programs with no interface [S4]. What `Esc` does is not documented |
| Small helper with an `NSAlert` and a scrollable list | Second fallback, if the size of the window or its position in front of the others is a problem |
| `choose from list` | Rejected. It cannot make `Cancel` the default choice |

If none of the three works, the choice goes back to the maintainer with an alternative. The channel is never changed by the implementer.

## Flow

```mermaid
sequenceDiagram
    participant M as Assistant (client)
    participant S as Server
    participant W as macOS window
    participant P as Person at the Mac
    M->>S: playlist(action="create" or "add", ...)
    S->>S: resolve names to exact IDs, freeze the operation
    S-->>M: preview and operation ID, nothing written
    M->>S: operation(action="request_approval", operation_id)
    S->>S: checks: host and session, lock, pause, log, playlist unchanged
    S->>W: open, text built by the server
    W->>P: complete operation, Cancel is the default
    alt Approve in time
        P->>W: presses Approve
        W-->>S: approved
        S->>S: check time, host and session, record the approval
        S->>S: compare the playlist, last read before the first write
        S->>S: write, using only the frozen operation
        S-->>M: report for each track
    else Cancel, no answer, error, locked screen
        W-->>S: anything else
        S-->>M: refused, nothing written
    end
    Note over M,S: If the answer takes longer than 45 s the call returns "waiting"<br/>and operation(action="status") gives the result
```

**Why two calls.** Looking up the tracks needs the network and takes a variable time. Keeping it out of the call that opens the window leaves the time limit of the client to the person. The complete preview is also in the chat before any window appears.

### The `operation` tool

It exists only in write mode. It accepts two parameters, `action` and `operation_id`, and nothing else.

| Action | Effect |
|---|---|
| `request_approval` | Asks the server to show the window for a prepared operation. It approves nothing |
| `status` | Returns the state and, at the end, the report. It waits up to 30 seconds for a change |
| `cancel` | Withdraws the operation, also after `request_approval` has answered: closes the window, or stops before the next track. It can only reduce the effects. See [Cancellation](#cancellation) |

The operation ID is a random value of 128 bits (`secrets.token_urlsafe(16)`). It identifies an operation and grants nothing: whoever has it can only ask for the window. **Each operation gets at most one window, ever.** After that window closes the operation is over, whatever the answer was. A new attempt starts from a new preview.

### States

| State | Final | Meaning |
|---|---|---|
| `prepared` | No | Resolved and frozen. Grants nothing |
| `awaiting_user` | No | The window is open |
| `executing` | No | Approved and checked again, writing |
| `executed` | Yes | Every track is confirmed as added, or the playlist exists |
| `partial` | Yes | Approved. Some tracks were added, or the result of some is unknown. The others failed or were not attempted |
| `failed` | Yes | Approved. Nothing was written |
| `rejected` | Yes | `Cancel`, `Return`, `Esc` or `Cmd+Period` |
| `expired` | Yes | No answer in time, answer too late, or preview too old |
| `cancelled` | Yes | Withdrawn by the client, by `cancel` or by the shutdown of the server, before the first write |
| `refused` | Yes | The server could not ask or could not accept the answer. A reason code says why |

Operations live only in memory. Finished ones can be read with `status` for one hour, 20 at most. After a restart every ID is unknown, so it is refused.

## What the approval is bound to

At preparation the server builds one immutable record. Execution reads this record and nothing else.

- Type of operation and write route. ADR 0001 defines the routes. No other route is tried after the approval.
- Playlist: persistent ID, name, ordered list of the track IDs it contains. For a new playlist: name, description and the number of playlists that already have that name.
- Tracks to add, in order: exact ID, title, artist, album, and whether the track also enters the library.
- Tracks left out because they are already in the playlist.

Rules:

- No parameter is accepted after the preparation. A different track, playlist or name means a new operation and a new window.
- Preparation only reads. Preparation and execution both ignore the `auto_add` preference, and execution never searches by name. A track that cannot be found by its ID is reported as not found and never replaced.
- The playlist is compared with the record before the window opens and again after the approval. Any difference is a refusal and needs a new preview.
- After `Approve` the order is fixed: time, host and session; approval in the audit log; playlist compared, as the last read; first write. A difference found here is recorded in the log next to the approval, as `refused: changed`.
- The approval is a transition inside the engine, from the answer of the window to the execution of the same record. It is not a token, so there is nothing to copy, store or use again.
- A write with an unknown result is never repeated automatically.

## Times

| Limit | Value | Reason |
|---|---|---|
| Preview | 10 minutes, checked when the window is requested | Time to read it in the chat. It grants nothing |
| Window | 2 minutes (`giving up after 120`) | Time to read the list |
| Deadline for the answer | 125 seconds from the start of the window process | Covers the closing of the window. Then the server ends the process |
| Earliest valid approval | 1 second after the window is visible. The server cannot see that moment, so the value is the longest opening time measured in check 1 plus 1 second. Until it is measured: 3 seconds from the start of the window process | An earlier click was not a decision |
| From approval to first write | 60 seconds at most, otherwise `expired` | The approval is not kept for later |
| Whole execution | 5 minutes, then stop before the next track: `partial` | The lock file must not stay busy without limit |
| One tool call | Answers within 45 seconds | Below the 60 seconds of the strictest documented client |
| `status` | Waits up to 30 seconds | Few calls, still below 60 seconds |

**Clock.** Deadlines use `time.clock_gettime(time.CLOCK_MONOTONIC)`, which keeps counting while the Mac sleeps. `time.monotonic()`, which `subprocess` uses for its timeouts, stops during sleep on macOS [S3][S15]. A timer alone would accept an answer given hours later. The server decides when it reads the answer: past the deadline, `Approve` is a refusal.

## The window

### Script

The script is a constant. Texts reach it as arguments, so a name can never become code.

```applescript
on run argv
	set dialogTitle to item 1 of argv
	set dialogText to item 2 of argv
	set waitSeconds to (item 3 of argv) as integer
	set answer to display dialog dialogText with title dialogTitle buttons {"Cancel", "Approve"} default button "Cancel" cancel button "Cancel" with icon caution giving up after waitSeconds
	if (gave up of answer) is false and (button returned of answer) is "Approve" then return "approved"
	return "refused"
end run
```

- The server runs `/usr/bin/osascript` by absolute path, with closed standard input and a minimal environment. The first argument is always the constant title.
- **Only one result is an approval:** exit code 0 and output exactly `approved`, plus the final newline. Everything else is a refusal, including an unknown output.
- `Cancel` ends the script with error -128 [S1]. The server uses it only to say "refused by the person" instead of "window unavailable". Both are refusals.
- `gave up` is read first because two Apple documents disagree on the button reported when the time runs out [S1][S2].
- The window never asks for a password or any other input.

### Text

The server builds the whole text. Nothing written by the assistant appears in it, except the name and description of a new playlist, which are shown as quoted data. Curly brackets mark the variable parts.

Title: `Apple Music MCP`

Add tracks:

```text
Add {n} tracks to the playlist "{playlist}"?

Asked by an assistant connected to Apple Music MCP.
Playlist ID: {id}
Tracks in the playlist now: {count}

Tracks to add, in this order:
1. "{title}", {artist}, "{album}"
2. [+library] "{title}", {artist}, "{album}"

[+library]: the track is also added to your Apple Music library.
[shortened]: a name is too long to be shown in full.
{k} requested tracks are already in the playlist and are skipped.

Nothing changes unless you press Approve.
This window closes by itself after 2 minutes, without changes.
```

Create a playlist:

```text
Create the playlist "{name}"?

Asked by an assistant connected to Apple Music MCP.
The playlist is empty and is added to your Apple Music library.
Description: "{description}"
{k} playlists with this name already exist. Another one is created.

Nothing changes unless you press Approve.
This window closes by itself after 2 minutes, without changes.
```

- With one element: `Add 1 track to the playlist "{playlist}"?`, `Track to add:`, `1 requested track is already in the playlist and is skipped.`, `1 playlist with this name already exists. Another one is created.`
- The lines about the library, the shortened names, the skipped tracks, the description and the existing playlists appear only when they apply.
- AM-005C decides whether a second playlist with the same name can be created. If it cannot, the operation stops at preparation and that line is not needed.
- Markers come before the names and outside the quotes, so a name cannot imitate them or push them out of sight.
- `[shortened]` marks every row with a shortened name, because the missing part can be the one that tells two tracks apart. In the first line it comes before the name of the playlist.
- The ID in the window is the one of the playlist. Track IDs stay in the record and in the audit log, because they say little to a person. A row shows its own, as `[ID {track ID}]`, only when two rows would look identical, as defined in [Names are data](#names-are-data), or the title is `(no name)`.
- If title, artist and album do not tell two editions apart, the row gets another marker before the names, such as `[explicit]`. AM-005C defines when.
- Duplicates are never added. If AM-005C ever allows them, those rows need a marker of their own.
- The preview in the chat uses the same text, without the last two lines. The person must trust the window and not the chat.

### Names are data

Applied to every name, in this order:

1. Every kind of space (category Zs, such as U+00A0, U+2003 and U+3000), line and paragraph separators, control characters, surrogates, private and unassigned characters become a normal space. So do the letters and symbols that are drawn blank: U+115F, U+1160, U+3164 and U+FFA0 [S17], U+2800, U+13441, U+13442 and U+1D159. With an older Python a recent emoji can be unassigned, and then it becomes a space.
2. Format characters are removed (category Cf, which includes the ones that change the writing direction), and so are the marks that Unicode defines as default ignorable [S17], which are normally not drawn, such as U+034F, U+17B4 and U+FE00. Some scripts and emoji need four of these characters, which may stay: U+FE0E and U+FE0F follow rule 4 like any other mark; U+200C and U+200D stay only between two letters, marks or symbols, and never next to a look-alike of a quotation mark or an apostrophe (rule 5).
3. The text is normalised to Unicode NFC.
4. At most 3 combining marks in a row are kept, and a U+200C or U+200D between them does not restart the count. None is kept at the start, after a space or after a look-alike of a quotation mark or an apostrophe (rule 5).
5. Every character that looks like a double quotation mark becomes `'`, so that a name cannot close its own quotes. These are the characters that Unicode lists as look-alikes of two or more apostrophes [S17], such as U+0022, U+201C, U+201D, U+02BA, U+02EE, U+05F4, U+2033 and U+2036, except the Hebrew letter U+05F2, plus some that are not in that list: U+00AB, U+00BB, U+02F5, U+1FCD, U+1FCE, U+1FDD, U+1FDE, U+201E, U+275D, U+275E, U+2760, U+2E42, U+301D to U+301F and U+1F676 to U+1F678. Then two or more look-alikes of one apostrophe in a row become one `'`. These are the characters that Unicode lists as such [S17], including its 11 modifier letters (category Lm), such as U+02B9 and U+02BC, plus U+02BF, U+0559, U+275B and U+275C. The other letters and the spacing marks of that list (Lo, Lu, Ll, Mc) are not touched. A single look-alike stays as it is, so the Hawaiian spelling with U+02BB does not change. The artist has no quotes of its own, but it always stands between the closing quote of the title and the opening quote of the album, and it cannot contain either.
6. Repeated spaces are joined and the ends are trimmed.
7. Rules 1 to 6 are repeated until the text stops changing, because removing a character can bring two others together. A text that still changes after 5 passes counts as empty.
8. A name with no letter, digit, punctuation mark or symbol left is shown as `(no name)`.
9. Names over the limit are shortened in the middle, with `…`, and the row gets the marker `[shortened]`. The last 20 characters are kept because they often hold the edition, such as "(Live)" or "(Remastered 2011)". A combining mark or a joiner is never left right after `…`.
10. The name is wrapped in U+2068 and U+2069, so that right-to-left text cannot reorder the rest of the row.

The code holds the two lists of look-alikes as fixed data, with the Unicode version they come from. The rules cannot catch every likeness, for example a letter drawn with a small tick or a letter of another alphabet that looks the same. What is left can make a name look odd, or two names look alike, but it cannot contain a line break, change the number of tracks in the first line or reach the script as code.

**Comparing names.** The window needs two comparisons: rows that look identical, and playlists that already have the name of the new one. Both names go through the rules above and then into a form used only to compare them: without any character that Unicode defines as default ignorable [S17], and with `'` in place of every look-alike of an apostrophe. Names with equal forms count as the same. The comparisons with the approved record never use this form: there every stored value must be exactly equal.

For a **new** playlist the cleaned name and description are also the ones written, so what is shown is what is created. If they are empty or over the limit, the operation is refused at preparation and not shortened. An empty description is accepted.

The engine applies rules 1 to 7 to both texts at preparation, and refuses the operation if one of them changes. It does not correct them: the caller passes them through the same function, `clean_text`, and sees the result in the preview. The names of playlists and tracks that already exist are not refused, because they are written by ID and only cleaned for the window.

### Length limits

| Text | Characters |
|---|---|
| Playlist name | 80 |
| Description of a new playlist | 200 |
| Track title | 120. Classical titles are long and the movement is often in the middle |
| Artist, album | 60 each |
| Tracks per operation | 25 |

The longest possible text, 25 tracks with names at the limit, is about 8,500 characters, counting every marker and the direction marks.

**Everything that will be written must be visible.** The text is never cut with "and 10 more". Apple does not document the size of the window, so the server estimates it before preparing the operation and again before opening the window:

```text
rows   = sum of ceil(columns of each line / COLUMNS), at least 1 per line
height = rows * ROW_HEIGHT + FRAME
allowed if height <= 0.95 * height in points of the smallest active display
```

Wide characters (East Asian width W or F) count as two columns; the direction marks added by the server count as zero. The starting values are assumptions, to be measured in AM-005B before use: `COLUMNS = 50`, `ROW_HEIGHT = 16`, `FRAME = 110`. With these values a display 900 points high fits about 14 tracks with names of usual length in a Latin alphabet, about 9 with wide characters, and 2 in the worst case: wide characters, all the names at the limit, every marker and every optional line. If the list does not fit, the operation is refused at preparation and the answer asks for a shorter list or, with one track, says that the text does not fit on this display.

The number of tracks in the first line and the numbered rows let the person notice a text that was cut by mistake.

## When there is no valid confirmation

Every row ends without writing. "Stays prepared" means that no window was shown and the operation can still expire or be requested again.

| Situation | Behaviour | State |
|---|---|---|
| **Before the window** | | |
| Server not in write mode | The `operation` tool does not exist and the write is refused | None |
| Write mode requested outside macOS, while interface control is enabled in the server, while the hosting app has the permission for it, or while that is unknown | The server stops at startup | None |
| The hosting app gets the permission after the startup, or it becomes unknown | Refused, no attempt to open a window | `refused: host` |
| `/usr/bin/osascript` missing | Refused | `refused: unsupported` |
| No graphical session: SSH, background service | Refused, no attempt to open a window | `refused: session` |
| Screen locked, or another user at the console | Refused | `refused: session` |
| Session data missing, incomplete or not readable | Treated as locked | `refused: session` |
| The user of the graphical session is not the user of the server | Refused | `refused: session` |
| Lock file, pause record or audit log cannot be opened or written | Refused | `refused: storage` |
| ID unknown, already used, or from before a restart | Refused | None |
| Preview older than 10 minutes | Refused | `expired` |
| Playlist different from the preview, or impossible to read | Refused, new preview needed | `refused: changed` |
| Text that does not fit in the window | Refused at preparation, or when the display has changed | `refused: too_long` |
| Another window open or another write running, in this server or in another one | Request refused as busy. No queue | Stays prepared |
| Pause active after windows closed without approval | Request refused as paused | Stays prepared |
| **While the window is open** | | |
| `Cancel`, `Return`, `Esc`, `Cmd+Period` | Refused | `rejected` |
| No answer in 2 minutes | The window closes by itself. If it does not, the server ends it at 125 seconds | `expired` |
| `Approve` after the deadline, for example after sleep | Refused | `expired` |
| `Approve` before the earliest valid time | Refused | `refused: too_fast` |
| Screen locked, user switched, or interface control now allowed to the hosting app | The server closes the window within about a second and checks again when it reads the answer | `refused: session` or `refused: host` |
| Window process that ends with an error or an unexpected output | Refused | `refused: window_error` |
| Request cancelled by the client, connection closed, server stopped | The server closes the window. If a cancellation and an `Approve` arrive together, the cancellation wins | `cancelled` |
| Server killed | The window may stay until its time runs out. Its buttons have no effect, because nothing reads the answer | Lost with the server |
| **After `Approve`** | | |
| Playlist changed while the window was open, or impossible to read | Refused, new preview needed | `refused: changed` |
| Approval that cannot be recorded in the audit log | Refused | `refused: storage` |
| More than 60 seconds before the first write | Refused | `expired` |

Once an approved write has started, a problem no longer means "nothing changed", and the report must say so:

- A track that fails does not stop the others. The report gives the result of each track, from the table below. The final state is `partial`, or `failed` if nothing was written.
- A cancellation stops the write before the next track. See [Cancellation](#cancellation).
- At shutdown the server finishes the current track, for at most 5 seconds, and stops.
- If the server is killed, the audit log holds an approval with no result. The answer for an unknown ID therefore says to check the playlist before trying again.

| Result | Meaning |
|---|---|
| `added` | Confirmed as added. For a new playlist: `created` |
| `already_present` | It was in the playlist already. Nothing was written for it |
| `not_found` | Its ID gives no track. Nothing was written for it |
| `failed` | The write was tried and is known to have changed nothing |
| `unknown` | The write was started and its result is not known. It may have happened, so it is never called a failure and never repeated |
| `not_attempted` | The write was never started, because of a cancellation, the shutdown or the limit of the whole execution. It is neither a failure nor unknown: nothing was written for this track |

### Cancellation

Three events look alike and have different effects:

| Event | Effect |
|---|---|
| `operation(action="cancel")` | Withdraws the operation at any moment, whether a call is open or has already answered |
| The client cancels a `request_approval` call that is still open | The same. The integration turns it into `cancel` |
| The call has answered, for example with "waiting", and the client asks nothing more | Nothing is withdrawn. The operation goes on to its end, or to one of its limits. If the server stops as well, the rule for the shutdown applies |

Withdrawn before the first write, the operation ends as `cancelled` and nothing is written. Withdrawn later, the current track is finished, the next ones are `not_attempted`, and the final state follows from the actual results, even when no further track remained. Nothing that was written is taken back.

### Time limit of the writes

The engine checks its limits between two tracks. It cannot interrupt a write, and the lock stays taken until that write returns. Every real write adapter must therefore:

- give each write a finite time limit of its own, shorter than the limit of the whole execution, that covers everything it waits for: a program, a connection, an answer;
- when that limit passes, end the program or the connection that it started before it returns to the engine, so that it starts nothing more once the lock is free;
- then report the result as unknown, by raising or with `unknown`, unless it knows for certain that nothing was written. It never tries again by itself.

AM-005C sets the values and tests them with a program and a connection that do not answer.

## Requests at the same time and repeated requests

- One window and one write at a time for each Mac user. A file lock (`fcntl.flock`, not blocking) is held from the window to the end of the write. The system releases it if the process dies.
- The lock and the pause record live in a folder of their own, `~/.applemusic-mcp-confirm`, open to that user only. The home folder comes from the account database (`pwd`) and not from the environment, so the variables that move the data folder [S19] cannot create a second lock. `reset` does not delete it. If it is not a real folder that belongs to the user, the request is refused.
- There is no queue. A queue would open a second window right after the first click.
- At most 5 prepared operations at a time. A sixth is refused until one ends, expires or is cancelled.
- Any window that closes without an approval starts a pause of 60 seconds. This includes windows closed by the client or by the assistant, so opening and closing them does not avoid the pause.
- From the third such window in a row the pause is 10 minutes. An approval resets the count. The count stops at three, because a higher one would change nothing. In the worst case an insistent assistant gets three windows, then at most one every 10 minutes.
- The pause belongs to the Mac user and not to one server process, so a restart of the server or a second client does not reset it. It cannot be changed by a tool, a preference or an environment variable.
- The pause record holds the number of windows closed in a row and the end of the pause on `CLOCK_MONOTONIC`. It is read and written only while holding the lock. It is written before the window opens, as if nobody had approved, with an end that covers the window and the pause, and it is corrected when the window closes. A server that is killed therefore leaves the pause behind it.
- A record with a higher count is read as three. A record that cannot be understood, or longer than 1,024 bytes, counts as the longest pause and is written again. A record is ignored if its end passed more than an hour ago, or if its end is further away than a window and a pause can last, which means that the Mac was restarted.
- `request_approval` repeated for the same operation joins the wait or returns the state. It never opens a second window and never writes twice.
- There is no "do not ask again" option.

## Abuse cases

| Abuse | Countermeasure |
|---|---|
| **The assistant declares the consent**, in the text or with a parameter such as `confirm=True` or `allow_duplicates=True` | No parameter is read as an approval. `operation` accepts only an action and an ID. The approval can come only from the window process started by the server |
| **It changes the parameters after the confirmation** | No parameter is accepted after the preparation. Execution reads only the frozen record. New parameters mean a new operation and a new window |
| **It uses a confirmation again** | The approval is never kept for later or returned. Each operation has one window and ends with it. Repeated calls return the state |
| **It floods the person with requests** | One window at a time, no queue, growing pauses that a restart or a second client does not reset, 5 prepared operations at most, `Cancel` as default |
| It guesses or copies an operation ID | 128 random bits. The ID grants nothing |
| It asks for the approval when nobody is there | Locked screen: refused. Unlocked: the window closes after 2 minutes and counts for the pause |
| It chooses the words of the window | Fixed text. Only the name and the description of a new playlist come from the caller, cleaned, quoted and limited |
| It describes the change wrongly in the chat | The window is complete on its own |
| A name imitates the text of the window | Cleaning rules, quotes, markers before the names |
| The playlist changes between preview and write | Compared twice, before the window and after the approval, as the last read before the first write. The moment between that read and the write remains. The operation only adds tracks by exact ID, so it cannot remove or replace what someone else has just added |
| The assistant presses `Approve` by itself | In write mode the server has no tool that controls the interface, and it does not start if the hosting app has the permission for it. Checks 14 and 15 prove both |
| The person presses a key or clicks by accident | `Return` and `Esc` refuse, and no single key approves. An `Approve` before the earliest valid time closes the window and is refused |
| The client approves or answers automatically | The client has no part in the approval. Elicitation is not used |
| Someone looks for a switch that turns the confirmation off | None exists: no option, preference or variable. Test doubles can be passed only from Python code |
| Another program shows a similar window | Its answer reaches nobody. Only the process started by the server counts |

## Text returned to the assistant

| Case | Text |
|---|---|
| Prepared | `Prepared. Nothing has changed.` Then the preview, the ID and how to ask for the window |
| Waiting | `Waiting for the person at the Mac. Nothing has changed. Only that person can answer the window.` |
| Refused by the person, or no answer | `Not approved. Nothing has changed. Do not prepare it again unless the user asks.` |
| Refused by the server | `Not possible: {reason}. Nothing has changed.` One short fixed sentence for each reason code |
| Busy | `Another change is waiting or running. Nothing has changed.` |
| Paused | `Approval requests are paused. Nothing has changed. Wait until the user asks again.` |
| Unknown ID | `Unknown or finished operation. This call changed nothing. Check the playlist before preparing it again.` |

These texts never explain how to approve without the person, how to enable write mode, how long a pause lasts or that a macOS permission has a part in the approval. The sentence for `refused: host` is `the setup of this Mac does not allow changes`. The status given by `config` follows the same rule: it lists the interface-control permission only when the level includes it (`macperms.report_lines()` [S19]), so never in write mode, and a test must keep it that way.

## macOS permissions

They belong to the app that starts the server, for example Claude Desktop or the terminal.

| Permission | Needed | Why |
|---|---|---|
| Automation, to control Music | Yes, already needed today | Reads and writes that go through Music |
| Any permission for the window | None expected | The script sends no command to other apps [S1][S6]. To be proved on a clean account (check 7) |
| Interface control, listed as "Accessibility". For macOS 27 the project uses the names "Device Control and Data Access" and, from 27.3, "System & App Protection Override" (`macperms.ui_permission()` [S19], not checked on an Apple page) | Must be absent | It would allow a program to press `Approve`. Write mode does not start if the hosting app has it |
| Screen Recording, Full Disk Access, Notifications, Keychain | No | The confirmation does not use them |

ADR 0001 keeps Automation for Music as the only macOS permission of the project, and this decision adds none. If the practical checks show that another permission is needed, work stops and the choice goes back to the maintainer.

## Feasibility

No window was opened and no permission was requested for this document.

**Verified, from documents and static checks:**

- Buttons, default button, cancel button, their keys and the time limit are documented [S1][S2].
- The script above compiles on macOS 27.2, with the same button as default and cancel.
- Arguments after the script reach it as a list of strings [S3].
- Outside a graphical session the session query returns nothing, and the project already treats that as a locked screen [S5].
- macOS has two checks that read the permission without asking for it: `AXIsProcessTrusted()`, already used by the project [S19], and `CGPreflightPostEventAccess()` for simulated keys and clicks [S18].
- The name rules, tried in a throwaway script on 400,000 random combinations of the characters listed above, with Python 3.9 (Unicode 13) and 3.15 (Unicode 17): no double quotation mark, no two look-alikes of an apostrophe in a row, no blank character and no more than 3 marks in a row are left, also when invisible characters stand between them, and applying the rules again changes nothing.
- In the code of `mcp` 1.30.0 an asynchronous tool can wait for a worker thread, and a cancellation reaches it while it waits [S14].

**Required evidence for AM-005B.** The isolated engine (#40) may be built while native feasibility (#27) remains open, once #29 and the other non-native dependencies are satisfied. AM-005B (#12) retains #27 as a blocker and keeps all its acceptance criteria. Complete checks 1–9, 14 and 15 before write integration, including AM-005C (#13). Run checks 10–13 on the integrated candidate before release.

Checks 9, 14 and 15 and the native dialog tests require direct observation on real macOS in a controlled environment before any write path becomes accessible. Record only what each test establishes. A fake clock or channel cannot prove native behavior, blanking a VM display cannot prove system sleep, and a permission snapshot cannot prove a transition. A dialog result alone does not measure writer invocations. If a stop condition applies, keep writes inaccessible and return the evidence to the maintainer.

| # | Check | Pass | If it fails |
|---|---|---|---|
| 1 | The window opens in front of the others when the server is started by each client in use, also over a full-screen app and with a Focus active | Visible within 2 seconds, with no action | Add `activate` for the script itself, then the next mechanism |
| 2 | `Return`, `Esc`, `Cmd+Period` and `Space`, with the macOS keyboard navigation on and off. The button that has the focus at the start is not documented | No single key approves | Next mechanism |
| 3 | `Approve` with the mouse, and with `Tab` then `Space` when keyboard navigation is on | `approved` only after a deliberate choice of that button | Next mechanism |
| 4 | Longest text accepted by the size rule, on the smallest display in use, also with very wide and tall characters (U+FDFD, emoji sequences) | All rows and both buttons visible. The three constants are measured here | Measure the text with `boundingRectWithSize:options:context:` instead of counting columns (AppKit comes with the Quartz package), or lower the limit, or helper with a list |
| 5 | Accents, emoji, Chinese, Arabic, Hebrew, Korean with blank letters, every kind of quote, apostrophe and space, backslash, leading hyphen in names | Shown as the name rules say and in the right order | Without U+2068 and U+2069 if they are drawn, else next mechanism |
| 6 | No answer | Closed at 2 minutes, refused | End the process from the server at 2 minutes |
| 7 | First use on a clean account | No permission request for the window | Stop, back to the maintainer |
| 8 | SSH, background service, locked screen, another user at the console | Refused, no window. With the screen locked, `CGSSessionScreenIsLocked` is seen to be true | Stop, the session check must be corrected |
| 9 | Screen locked and Mac asleep with the window open | The lock key becomes true, window closed, late `Approve` refused | Stop, the clock or session check must be corrected |
| 10 | Request cancelled in the client, with `mcp` 1.30.0 and 2.x | Window closed, refused | Rely on `cancel` and on the deadline, and document it |
| 11 | Window process ended, server ended, server killed | Nothing written. A window left open has no effect | Stop |
| 12 | A call that lasts 45 seconds, in each client in use | Accepted, and `status` returns the report | Lower the time of the call |
| 13 | Two clients, each with its own server and a different data folder. Then the server is killed with the window open and started again | The second gets "busy", one window only. The pause is still there after the new start | Stop, the lock or the pause must be corrected |
| 14 | A program started by an app without the interface-control permission tries to press `Approve`, once through System Events and once with simulated events (`CGEvent`) | Both fail | Stop. The comparison between A and D changes, so the choice goes back to the maintainer |
| 15 | The interface-control permission of the hosting app is given and removed, with the server running and after a new start | Both permission checks follow it, and write mode refuses while it is given | If only a new start shows the change, read both checks from a short-lived child process of the server and try again. If that does not follow it either, document it. If a value is wrong, stop, back to the maintainer |

## Constraints for AM-005B

- **Modules.** Proposed: `confirmation.py` for the engine (record, states, times, pauses, lock) and `confirm_dialog.py` for the window (text, script, process). Rules 1 to 7 for names are in `confirmation.py`, because the engine enforces them. `server.py` only gets the wiring.
- **Channel interface.** The engine receives the channel, the clock, the session check, the check of the hosting app and the folder of the lock as Python objects. Tests pass their own. Nothing outside the code can replace them. The test suite must fail if a test starts the real window process.
- **Runner.** `run_applescript` is not suitable for the window: it stops at 30 seconds and takes a whole script instead of arguments. The window needs its own runner.
- **Tool wrapper.** `_tool` registers a synchronous function, so an asynchronous tool needs its own branch, chosen with `inspect.iscoroutinefunction(fn)`, with the same handling of `CapabilityDenied`.
- **Waiting.** `await anyio.to_thread.run_sync(wait, abandon_on_cancel=True)`. On cancellation of the open call, call `cancel` in the engine and raise again. Do nothing when a call has already answered. Nothing blocks the event loop.
- **Worker.** One daemon thread runs window, second check and write as one job. Not `ThreadPoolExecutor`: Python waits for its threads before it runs the `atexit` handlers, so the window would hold the shutdown. An `atexit` handler closes the window, then waits at most 5 seconds for the current track.
- **Loop.** While the window is open the worker checks at least once a second: answer, deadline, cancellation, session, hosting app.
- **Session.** The engine has its own check, `session_ok()`. It is true only if all of these hold: `CGSessionCopyCurrentDictionary()` returns a dictionary; `kCGSSessionOnConsoleKey` is present and true; `kCGSSessionUserIDKey` is present and equal to `os.getuid()`; `CGSSessionScreenIsLocked` is absent or false. An exception or any other value is a refusal. The existing `is_screen_locked()` serves other features and is not used here. The lock key is not in the public header [S5], so checks 8 and 9 must see it change, and are repeated for each major version of macOS.
- **Hosting app.** `host_ok()` is true only if `macperms.accessibility()` is `False` and `CGPreflightPostEventAccess()`, called with `ctypes` like the first one, returns false. `None`, an error or a missing function counts as permission present. Neither call asks for a permission. It runs at startup, before the window, once a second while the window is open and when the answer is read.
- **Display.** The height comes from `CGGetActiveDisplayList` and `CGDisplayBounds`, in the Quartz package that the project already uses. If it cannot be read, the operation is refused.
- **Lock.** `fcntl` exists only on Unix: import it in the macOS path, because the package also runs on Windows. The window process must not inherit the lock.
- **Audit log.** The approval is recorded before the last comparison of the playlist, and the result after the last write, or `refused: changed` if nothing was written. `log_action` only logs a warning when it cannot write: approvals need a variant that raises.
- **Registration.** `operation` is registered only in write mode, at the same point where tools are hidden by level. At startup, write mode stops with an error on the standard error output unless `capabilities.current().ui` is `False` and `host_ok()` is true. The message names the levels that work.
- **Refusals by level.** For the features that need interface control, `capabilities.denied_message()` suggests `--allow-ui`. In write mode the server would then not start, so in that mode the text only says that the feature is not available at this level.
- **Annotations.** `readOnlyHint` and the others inform the client. They are not a control.

Tests expected: every row of the refusal and abuse tables with a fake channel and a fake clock; the exact text for one, several and the maximum number of tracks; the name rules, with the random combinations and with runs of apostrophe look-alikes, mixed and with invisible characters between them; both comparisons of names, with names that differ only in invisible characters; two engines on the same folder, with the pause kept after a new start; startup refused for `--allow-ui`, for its variable, for `full`, with no level and with the permission present or unknown; no refusal by level that suggests `--allow-ui` in write mode; no text returned by a tool names that permission; end to end over stdio, `operation` absent in read-only mode and refused when no window is possible. For write mode these end-to-end tests start the server from a small Python launcher inside the test folder, which passes the test objects: the real checks depend on the Mac that runs the tests.

## Steps to deliver

The first release (#18–#20) is read-only. Its installation artifacts and supported entry points must provide no way to enable writes or request approval. Its audit and release approval cover only that read-only artifact.

1. **Isolated engine (#40, blocked by #29).** Build `confirmation.py` and its tests using an injected fake channel, clock, playlist snapshot and write adapter. Exercise the internal API or a test-only launcher. Defer production registration, the write-mode startup option, reachable write adapters and approval endpoints until integration. No switch may enable writes in the app.
2. **Synthetic verification.** Test immutable previews and exact binding, single use and replay, expiry, cancellation, uncertain session state, host permission changes, the second snapshot comparison, audit failure, concurrency and restart. Measure exactly one fake writer invocation for a valid single-item approval and zero additional calls for denials or replay. Require at least 95% engine module coverage and verify that shipped MCP entry points remain read-only.
3. **Native feasibility (#27).** Complete checks 1–9, 14 and 15 with the constant script where applicable. Validate the three size constants and earliest valid approval time. Review the open window and keyboard findings before activation. Defer any window simplification to that review. The channel remains unchanged. A different mechanism requires a separate explicit decision.
4. **Integration after native feasibility.** Complete AM-005B with `confirm_dialog.py` and its tests, the `operation` tool, asynchronous branch, startup checks and end-to-end tests under the constraints above. Integrate only playlist creation and track addition in AM-005C. Run checks 10–13 on the integrated candidate.
5. **Write release.** Complete documentation (#37), including `SECURITY.md` and usage instructions, QA (#38) and audit (#39). Obtain explicit approval before enabling writes in a distributed app.

This amendment grants no permission to use real libraries, credentials or a new test environment, deliver changes through Git or activate writes.

## Differences from the backlog items

| Item | Before | With this decision |
|---|---|---|
| AM-004 | Not stated | Write mode starts only with level `music`, `api` or `web` and without interface control. Any other combination stops the server at startup |
| AM-005B | Not stated | Write mode does not start if the hosting app has the interface-control permission. The check is added to the startup rule of AM-004 |
| AM-005B | "Confirmed" is a state | It is not stored. The approval is used at once and recorded in the audit log |
| AM-005B | Six final states | Two more: `cancelled` and `refused`, the second with a reason code |
| AM-005B | One lifetime, 2 minutes suggested | 2 minutes for the window. The preview lasts 10 minutes and grants nothing |
| AM-005B | Pause after a refusal | Pause after any window closed without an approval, shared by all the servers of the same Mac user and kept after a restart of the server |
| AM-005B | Not stated | New `operation` tool, only in write mode |
| AM-005C | `create` and `add` write | They prepare an operation and return a preview with an ID. With `dry_run=True` they return the same preview without an ID |
| AM-005C | 25 tracks suggested | 25 is the maximum. The visible-list rule can lower it |

## Consequences

**Better.** The approval belongs to a person in front of the Mac and to one exact operation. It works in the same way with every client. A refusal is always the default result.

**What stops working.** In write mode, `create` and `add` no longer write in one call. Nothing can be written over SSH, in the background, with a locked screen or with nobody at the Mac. Scripts that call the server without a person cannot write. Write mode needs an explicit level, and a hosting app without the interface-control permission: an app that uses it for other functions cannot host write mode.

**What stays open.** An assistant that controls the interface, or that can edit the server, is outside this control (see [Threat model](#threat-model)). The client may ask for its own confirmation as well, so the person may answer twice. The size of the window and the key that reports the locked screen can change with a macOS update: checks 4, 8 and 9 must be repeated for each major version. While the window is open, its text, which holds names and an ID but no secret, is visible in the process list of the Mac.

## Sources

Read on 2026-12-26.

| | Source | Used for |
|---|---|---|
| S1 | [AppleScript Language Guide, commands](https://developer.apple.com/library/archive/documentation/AppleScript/Conceptual/AppleScriptLangGuide/reference/ASLR_cmds.html) | `display dialog`, error -128, `giving up after` |
| S2 | [Mac Automation Scripting Guide, dialogs and alerts](https://developer.apple.com/library/archive/documentation/LanguagesUtilities/Conceptual/MacAutomationScriptingGuide/DisplayDialogsandAlerts.html) (2016) | Default and cancel buttons, keys |
| S3 | `man osascript` and `man clock_gettime`, macOS 27.2 | Arguments, clocks and sleep |
| S4 | [CFUserNotification](https://developer.apple.com/documentation/corefoundation/cfusernotification) and its header in the macOS SDK | First fallback |
| S5 | `CGSession.h` in the macOS SDK; [TN2083, Daemons and Agents](https://developer.apple.com/library/archive/technotes/tn2083/_index.html) (no longer updated) | Graphical session, SSH, background services |
| S6 | [NSAppleEventsUsageDescription](https://developer.apple.com/documentation/bundleresources/information-property-list/nsappleeventsusagedescription); [Accessibility access on Mac](https://support.apple.com/guide/mac-help/allow-accessibility-apps-to-access-your-mac-mh43185/mac) | Permissions |
| S7 | [LAContext](https://developer.apple.com/documentation/localauthentication/lacontext), [Logging a user into your app](https://developer.apple.com/documentation/localauthentication/logging-a-user-into-your-app-with-face-id-or-touch-id) and the `LAContext.h` header | Option B |
| S8 | [pyobjc-framework-LocalAuthentication on PyPI](https://pypi.org/pypi/pyobjc-framework-LocalAuthentication/json) | Python versions |
| S9 | Claude Code: [environment variables](https://code.claude.com/docs/en/env-vars), [MCP](https://code.claude.com/docs/en/mcp), [hooks](https://code.claude.com/docs/en/hooks) | Time limits, automatic answers |
| S10 | Claude connectors: [building](https://claude.com/docs/connectors/building), [elicitation](https://claude.com/docs/connectors/building/elicitation) | 240 seconds, elicitation support |
| S11 | [Codex, MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) | `tool_timeout_sec`, default 60 |
| S12 | MCP specification 2026-07-28: [elicitation](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation), [tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools), [cancellation](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation) | Option C, cancellation, limits on requests |
| S13 | User reports, not official: [claude-code #63379](https://github.com/anthropics/claude-code/issues/63379), [#22542](https://github.com/anthropics/claude-code/issues/22542) | About 60 seconds in Claude Desktop |
| S14 | MCP Python SDK: package `mcp` 1.30.0 ([`Context.elicit`](https://github.com/modelcontextprotocol/python-sdk/blob/v1.30.0/src/mcp/server/fastmcp/server.py)) and 2.4.1 ([migration guide](https://github.com/modelcontextprotocol/python-sdk/blob/v2.4.1/docs/migration.md)) | Threads, cancellation, elicitation |
| S15 | [Python `time` module](https://docs.python.org/3/library/time.html#time.monotonic) | `time.monotonic()` on macOS |
| S16 | [ChatGPT, custom MCP servers](https://developers.openai.com/api/docs/guides/custom-mcp-server) | Option C |
| S17 | Unicode 18.0 data: [look-alike characters](https://www.unicode.org/Public/18.0.0/security/confusables.txt), [derived properties](https://www.unicode.org/Public/18.0.0/ucd/DerivedCoreProperties.txt) | Name rules |
| S18 | `CGEvent.h` in the macOS SDK | Check for simulated keys and clicks, available from macOS 10.15 |
| S19 | Code of this repository, upstream version 0.25.1: `capabilities.py`, `macperms.py`, `paths.py` | Levels, permission checks, folders |
