# ADR 0001: Credential storage and access routes

- **Status:** Accepted on 2026-12-27
- **Date:** 2026-12-26
- **Revised:** 2026-12-27, during the Security review, then to record the owner's decisions and to relate the tiers to the server's permission levels
- **Ticket:** AM-003A
- **Decision owner:** project owner, who approved D1 to D4 on 2026-12-27 (section 12)
- **Review:** Security
- **Scope:** macOS only. Credential storage on Windows and Linux is out of scope.

Three labels are used below. **Decided**: the project owner decided it, on 2026-12-26 or, where D1, D2, D3 or D4 is named, on 2026-12-27 (section 12). **Required**: the AM-003A ticket sets it as a requirement. **Follows from**: it is a consequence of the decisions it names, not a choice of its own. Source numbers such as [S1] refer to section 13. All sources were checked on 2026-12-26 or 2026-12-27.

The approval covers the decisions, not the proof that they work: none of the checks in section 10 had been run at that time. A "release" is a version of this fork that its owner starts to use. Nothing is published: see [About this fork](../fork.md).

## 1. The decision in short

1. Credentials live in the macOS Keychain or in memory. There is no other storage and no fallback. (Required) Point 5 has the one exception.
2. Storage uses the `keyring` library with its macOS backend fixed in code. It runs on a Python interpreter that belongs to this project only and has its own code signature. This is option A2 in section 4. (Decided, D1)
3. The project uses three routes: Music.app, the public iTunes Search API and the official Apple Music API. (Decided) The web player's token is excluded. (Decided, D4) Safari and Chrome automation stay out, because they were not approved. (Decided)
4. Access has three tiers. Each tier works without the tiers above it. (Follows from D2 and D3) The two upper tiers use a MusicKit private key. It is imported into the Keychain, and the user then deletes the original file by hand. (Decided, D2)
5. Tiers 0 and 1 meet every requirement. **Tier 2 does not.** During a sign-in, values that belong in the Keychain or in memory pass through web addresses, and the browser may keep those in its history (section 7.1). In a normal sign-in these are a developer token, valid for 20 minutes, and a value of Apple's sign-in session. If the sign-in is interrupted, the user token itself can end up there. A Python program has no documented way around this. The owner accepted this exception. (Decided, D3) Tier 2 still ships only if sign-in passes the gate in section 7.3, which also searches the history. Otherwise work on that tier stops and the first release has the two lower tiers.
6. This design protects credentials at rest and from unrelated programs. It does not stop malicious code that runs as the same user and targets this tool. Section 9 gives the limits.

## 2. Context

An MCP client starts the server as a local process. A separate command line tool (CLI) handles sign-in. Both need the same credentials.

Required by the ticket:

- no alternative storage on disk;
- no secret in environment variables, process arguments, MCP configuration or temporary files;
- a namespace of its own, different from the upstream `applemusic-mcp`.

Decided by the owner:

- the first release includes Music.app, public iTunes Search and Apple's APIs;
- the Safari and Chrome routes are not approved, and stay out unless a new, motivated request is approved.

Facts that shape the choice:

- macOS has two kinds of keychain. The newer one, the data protection keychain, needs entitlements authorised by a provisioning profile inside an app-like bundle [S2]. A plain Python process cannot use it, so access groups and biometrics are not available to it. What remains is the file-based login keychain.
- In the file-based keychain each item has an access control list. A program that is not on the list causes a system prompt or a refusal [S3]. An item created without a custom list trusts only the program that created it [S4].
- macOS identifies that program by its code signature, not by its path [S4]. Python interpreters installed by `uv` or Homebrew have an ad hoc signature, so their identity is the hash of that exact build [S5, S6].
- On macOS a `uv` environment links to a shared interpreter; it does not get its own copy [S7]. Two projects on the same Python build are therefore the same program for the Keychain. The `keyring` documentation says the same: any script run by the same Python executable can read the secrets without a prompt [S1].
- A second copy of the same build has the same hash, so copying the interpreter is not enough. It needs a different signature.

**What access control can a Python process without a developer signature use?** Only the access control list of the file-based keychain. By default the list holds the program that created the item. That is already the strictest list a background process can work with, because the next stricter one asks the user at every read. Setting a different list needs functions deprecated since macOS 10.10 [S8]. Access groups, Touch ID and other checks of user presence are not available [S2].

## 3. Access tiers and routes

### 3.1 Tiers

| Tier | Credentials held | What it gives on macOS | First release |
|---|---|---|---|
| 0 | None | Music.app through Automation: library, playlists, playback. Public iTunes Search | Yes, always available |
| 1 | MusicKit private key | Tier 0 plus the official catalogue: search, songs, albums, artists, charts | Yes |
| 2 | Private key and Music User Token | Tier 1 plus personal data from Apple's API: recommendations, recent plays, ratings, latest Replay. Also adding a catalogue song that is not in the library yet | Only if the gate in 7.3 passes. The exception it needs is accepted (D3) |

Tiers 1 and 2 need a MusicKit private key. Only the Account Holder or an Admin of an Apple Developer account can create one [S17]. The variant of tier 1 without the key was not chosen (D2).

**Tiers are not the permission levels of the server** (`--level`), which come from the upstream project. A tier says which credentials exist. A level says what the server may use, and it does not bind the CLI. In the server a function needs both. At level `music` the server sends no network requests of its own, so tier 0 is Music.app only. iTunes Search, tier 1 and tier 2 need at least level `api`. AM-007 decides what the levels above `api`, and a start without a level, mean once Safari and Chrome are out.

### 3.2 Routes

| Route | Host | Credentials sent | Decision |
|---|---|---|---|
| Music.app through Apple Events | none | none | In (Decided) |
| iTunes Search | `itunes.apple.com` | none | In (Decided) |
| Apple Music API, catalogue | `api.music.apple.com` | developer token | In (Decided) |
| Apple Music API, personal requests (`/v1/me`) | `api.music.apple.com` | developer token and user token | In if the gate in 7.3 passes, because it needs the sign-in page (Decided, D3) |
| Web player API and its public token | none | none | Out (Decided, D4) |
| Safari automation | none | none | Out, not approved (Decided) |
| Chrome automation, dedicated browser profile | none | none | Out, not approved (Decided) |

Rules for every request that this tool makes with a credential:

- it goes to `api.music.apple.com` and to no other host;
- it does not follow redirects. HTTP libraries drop the standard authorisation header when the host changes, but keep custom headers [S21];
- it carries the user token only when the path starts with `/v1/me`;
- it uses an HTTP session of its own that ignores the environment (`trust_env = False`). By default the library takes proxies and certificate bundles from the environment, proxies also from the macOS settings, and logins from `.netrc` [S21]. A setting made for another program could then change who sees a token. One variable, `SSLKEYLOGFILE`, works below that switch, so the checks at start refuse it (5.1). The price: on a network that requires a proxy or its own certificates, tiers 1 and 2 do not work in the first release. Support for them can come later, as an explicit setting of this tool.

**During a sign-in the browser makes its own requests.** The policy of the sign-in page (7.2) starts by allowing nothing and then adds three hosts. For the requests that our page makes, this list is an upper limit that the browser enforces, not a forecast of what Apple's library does. It does not cover the windows that the page opens, or the addresses that those windows visit. The library also contains calls to other Apple hosts, for example to sign out after an error, and the policy blocks them [S20]. A failed sign-in is therefore not undone at Apple by itself, so the CLI explains how to revoke the access (7.2).

| Host | Why | What it receives |
|---|---|---|
| `127.0.0.1` | The page and its listener | The user token, once |
| `js-cdn.music.apple.com` | Apple's library | No credential |
| `api.music.apple.com` | The library's own check after the sign-in [S20] | The page token and the user token |

Apple's sign-in window is a separate page on `authorize.music.apple.com`. It receives the page token in its address [S20] and passes it on, again in an address, to at least one more Apple host [S24]. The policy of our page does not apply to that window, and what it loads is up to Apple. C9 records the requests that are really made. If our page needs another host, this list is changed and reviewed first.

The complete list of allowed hosts and executables belongs to AM-007.

### 3.3 What changes without the web player route

On macOS, writes already go through Music.app, except adding a catalogue song that is not in the library, which uses the official API. These functions depend on the web player route today:

| Function | After this decision |
|---|---|
| Explicit or clean label of many songs at once | Moves to the official catalogue, tier 1: same information, up to 300 songs per request [S15] |
| Replay, latest eligible year | Moves to the official API, tier 2 [S15] |
| Replay, past years | Switched off. The official API documents only the latest eligible year [S15] |
| Artist favourites, reading and removing | Switched off. The official API documents only adding [S15] |
| Artist favourites, adding | Switched off in the first release. The official page names songs, albums and playlists, not artists [S15] |

AM-007 switches the route off and confirms this list. The two moves are new work (section 11.3).

## 4. Storage options compared

- **A1:** `keyring`, macOS backend fixed in code, on the shared Python interpreter.
- **A2:** as A1, on an interpreter used only by this project and signed with its own identifier.
- **B:** Apple's Security framework called through PyObjC.
- **C:** a small native program, signed, that keeps the secrets and calls Apple's API itself.

| Criterion | A1 | A2 | B | C | Sources |
|---|---|---|---|---|---|
| Identity seen by the Keychain | Shared Python build | This project's interpreter | The interpreter, shared or dedicated as in A | The program's own signature, stable with a developer team | S1, S4, S5, S6 |
| Stops unrelated programs on the same Python build | No | Yes, once check C1 passes | Only on a dedicated interpreter | Yes | S1, S4 |
| Stops code of the same user aimed at this tool | No | No | No | Partly: the secrets stay inside, but the code can still ask the program to act | S1, S4 |
| Access controls available | Default list: the creating program | Same as A1 | Also custom lists, through functions deprecated since macOS 10.10 | Also access groups and user presence, as an app bundle with a provisioning profile | S2, S3, S8 |
| Reading without a system dialog | Two direct calls to functions deprecated since macOS 10.10 (5.1) | Same as A1 | Same as A1 | Supported option of the newer keychain | S1, S8 |
| Status without reading the secret | No | No | Yes | Yes | S1, S8 |
| Replacing a value | Delete, then add | Delete, then add | Update in place | Update in place | S1, S8 |
| New dependencies | None | None | `pyobjc-framework-Security`: 12.2.2 for Python 3.10, 13.x needs 3.11 | A second language and build chain | S9 |
| Signature needed | None | Ad hoc, made locally, no certificate | As A1 or A2 | A developer team certificate for a stable identity | S4, S5 |
| New macOS permission | None | None | None | None for storage only. With MusicKit for Swift, a separate consent for Apple Music data | S10 |
| Needs the MusicKit private key | Yes | Yes | Yes | Not with MusicKit for Swift, which needs an App ID with MusicKit enabled | S11 |
| Upkeep | Low | Medium: after each Python update sign again, then hand over the items or import them again (5.3) | Medium | High | S5, S7 |
| Fits the current tickets | Yes | Not fully: AM-013 excludes signing and A2 needs a local ad hoc signature (D1) | Yes | No: AM-007 allows only the Automation permission and AM-013 excludes signing | AM-007, AM-013 |

All of A1, A2 and B depend on the file-based keychain. Apple says it "is on the road to deprecation" but "not officially deprecated" [S2].

### 4.1 Choice (Decided, D1)

**A2 for the first release.** It is the only option that separates this project from other Python programs without a certificate, a second language or a new permission.

**A1** is the fallback if A2 cannot be proven, and only if the owner accepts its limit in writing.

**A2 with a developer team signature** is a possible variant. A Developer ID signature ties the identity to the identifier and the team, not to the exact build [S5], so it should survive a Python update without a hand-over. It stays out of the first release for three reasons:

- it needs a certificate, which other users of the fork may not have;
- it puts the developer's identity on a program that can run any script, and one of the two checks the Keychain makes treats all programs of the same team as one group [S4];
- it goes further beyond AM-013, which excludes signing.

It is worth a new look if the hand-over fails check C3.

**B is rejected.** The Keychain sees the same interpreter, so B does not separate programs better than A. Its extra control, a custom access list, adds nothing here, because the default list is already the strictest one a background process can use (section 2). What remains is updating in place and reading the status without the secret, which does not justify one more dependency. B becomes interesting again only if delete-then-add proves unsafe in check C7.

A2 also calls two functions of the deprecated family, to read the lock state and to keep system dialogs away (5.1). They do not protect the items. If Apple removes them, the items stay as protected as before, but the tool may have to stop reading them (section 8).

**C is a later, separate decision.** It is the only option that keeps secrets out of Python. With MusicKit for Swift it would also remove the private key and the sign-in page. It costs an app bundle, a new system consent and an App ID [S10, S11], so whoever builds it needs their own developer team. It is not the fallback for the gate in 7.3.

**Not considered further:** the `security` command line tool, because values would pass through process arguments; and an encrypted file with its key in the Keychain, because the ticket excludes any alternative storage on disk.

## 5. Storage design

### 5.1 Adapter

One module owns all Keychain access. Nothing else in the project imports `keyring`.

| Function | Behaviour |
|---|---|
| `save(kind, value, ...)` | Reads the old item first, so that it can be put back. If macOS refuses that read, the save stops, nothing changes and the user has to run `reset` first (5.3). Otherwise it deletes the old item, writes the new one, reads it back and compares. See "deletion refused" and "failed replacement" in section 8 |
| `read(kind)` | Returns the credential or raises one of the errors in section 8 |
| `delete(kind)` | Removes one item and checks that it is gone. A missing item is not an error |
| `status(kind)` | Says present, missing, expired or not readable. Never returns the value |

The adapter creates the macOS backend class directly and never uses the library's automatic selection.

**Checks at start.** The adapter makes three checks each time it starts, in the CLI and in the server, before any read, write or deletion. If one fails, it does nothing else and reports the reason (section 8).

1. **Interpreter.** The running program must carry the project's own signature. The adapter asks macOS for the signature of its own process and compares it with the project's identifier, through `ctypes` [S8]. It checks the signature, not the path, and it does not run `codesign`. It compares the identifier, not the exact build, so the old interpreter also passes during a hand-over (5.3). Without this check, a CLI started by mistake on the shared interpreter could save items under that identity, or lead the user to approve it with "Always Allow". Either way A2 would silently become A1. The check prevents mistakes. Protection against other programs stays with the Keychain, which compares the exact build.
2. **Isolated mode.** Python must run in isolated mode (`-I`), which ignores `PYTHONPATH`, the user's own packages and the current directory [S23]. Otherwise a module meant for another project could run inside the one program that can read the credentials.
3. **Environment.** Libraries read some variables and files by themselves, also in isolated mode. The adapter refuses to work if any of these is present:
   - `PYTHON_KEYRING_BACKEND` or a `keyringrc.cfg` that names another backend;
   - a `keyringrc.cfg` that adds a module search path;
   - any `KEYRING_PROPERTY_*` variable, because the library copies these onto every backend it creates [S1];
   - `SSLKEYLOGFILE`, because the HTTP library would write the keys of its encrypted connections to a file [S21];
   - `KEYCHAIN_PATH`. The library ignores it and would write to the login keychain anyway [S1].

**System dialogs.** This tool is designed never to open a Keychain dialog, neither in the server nor in the CLI. The user gets one simple rule: a dialog about this project's items is never expected, and the answer is Deny. The two programs also stay in agreement: what the CLI can read, the server can read. The library has no way to switch dialogs off [S1], so the adapter makes two direct calls to the Security framework with `ctypes`, the same mechanism the library uses. There is no new dependency.

1. `SecKeychainSetUserInteractionAllowed(false)`, when the adapter starts. In Apple's published source this setting belongs to the calling process, and covers both the unlock dialog and the approval dialog [S4].
2. `SecKeychainGetStatus`, before each operation and again after a refusal. It tells a locked keychain from a denied item. The error code cannot do that: with dialogs off, Apple's source gives the same code for both [S4]. The call reads the default keychain, which is normally the login one.

Both functions are deprecated since macOS 10.10 and still present in SDK 27.3 [S8]. Checks C5a and C5b have to prove, one at a time, that they work on current macOS.

**Deletion.** macOS can refuse to delete an item when the calling program is not on the item's list, for example after a change of Python version [S4]. The library deletes the old item before it writes a new one, so a save can be refused for the same reason. macOS gives this refusal only for an item that exists [S4]. The adapter therefore reports the item as still there without another read, which would add nothing and could open a dialog. When macOS reports a deletion as done, the adapter looks for the item once more, and any answer other than "missing" counts as still there. The tool never says "removed" about an item that still exists.

An update of `keyring` repeats checks C4 to C7.

### 5.2 Items

- Service name: `applemusic-mcp-secure`. Nothing under the upstream name is read, changed or deleted.
- One item per credential: `musickit-private-key` and `music-user-token`.
- Each value is a JSON document: `schema`, `kind`, `value`, `created_at`, `expires_at` (or null). The private key item also holds the team ID and key ID, so the three always change together.
- Configuration, data and cache directories also use the fork's own name. AM-013 already covers this change.

### 5.3 Dedicated interpreter

1. Python is installed by `uv` into a private directory of this project (`UV_PYTHON_INSTALL_DIR`), at an exact patch version. `uv` does not upgrade environments created with an exact patch version by itself [S7].
2. The installed interpreter is signed again in place, with an ad hoc signature and the project's own identifier. This needs no certificate and no Apple account.
3. The project environment is created from that interpreter. The CLI and the server run on it, so both have the same identity.
4. The MCP client starts this interpreter directly and in isolated mode (`python -I -m applemusic_mcp`), not through `uv run`. The CLI starts the same way. The command that the package installs today does not set isolated mode, so AM-013 provides one that does.
5. On any other interpreter, or without isolated mode, the adapter refuses to work (5.1).

**Cost of a Python update.** The signature changes, so the Keychain sees a different program. The new one cannot read the items saved before, **the private key included**. There are two ways to go on:

- **Hand-over (preferred, not proven).** `uv` keeps the old version in place when it installs a new one [S7]. The old interpreter, which the items still trust, reads them, passes them to the new one through a pipe and deletes them. The new one saves them and reads them back. If that fails, the old one is still running and puts them back. Nothing goes through a file, an argument or an environment variable. This exists only as a step of the update procedure, with the user present, and under three conditions:
  - the pipe is anonymous and joins two processes that the CLI itself has started;
  - there is no permanent export command, and the step stops if its output is a terminal;
  - the old interpreter is removed at the end.

  It gives an attacker nothing new: code of the same user can already run the interpreter (section 9). Check C3 proves it or drops it.
- **New import (fallback).** The user removes the old items with `reset`, or in Keychain Access if macOS refuses the deletion. Then the user imports a key and signs in again. Apple lets the user download a key only once [S17]. If the original file was deleted, as decided in D2, this means creating a new key and revoking the old one.

Approving the new interpreter in a macOS dialog is not a third way. It would teach the user to accept the one dialog that has to be refused.

Python is updated only on purpose, and the update procedure (AM-013) explains this before it starts.

## 6. Credentials

### 6.1 Decision for each credential

| # | Credential | Decision | Label |
|---|---|---|---|
| 1 | Developer token generated from the key | **Admitted, memory only.** Made on demand, valid for one hour, never saved | Follows from D2 |
| 2 | Public developer token of the web player | **Excluded.** Not fetched, not stored, not used | Decided (D4) |
| 3 | Music User Token | **Admitted at tier 2, Keychain only.** The environment variable is removed; if set, it has no effect and produces a warning without the value. If a sign-in is interrupted, Apple can send this token back in a web address, so the browser may keep it too (7.1) | Decided (D3), if the gate in 7.3 passes |
| 4 | Developer token in the authorisation page | **File excluded.** The page is served from memory with a separate token valid for 20 minutes. Apple's sign-in then puts this token in more than one web address, so the browser may keep it on disk (7.1) | File exclusion Required. Page and exception Decided (D3) |
| 5 | MusicKit private key (`.p8`) | **Admitted, Keychain only.** Imported once. No path is kept in the configuration. The user then deletes the original file by hand | Decided (D2) |
| 6 | Apple session cookies | **Excluded.** No browser profile, no reading of browser data | Decided (Chrome not approved) |

### 6.2 Life cycle of the admitted credentials

| Credential | Where | Duration | Renewal | Revocation | Deletion | Read by |
|---|---|---|---|---|---|---|
| MusicKit private key | Keychain item `musickit-private-key` | No expiry of its own. A Python update needs a hand-over or a new import (5.3) | Create a new key, import it, revoke the old one. Apple allows two keys for each media identifier [S17] | Apple Developer account, Keys, Revoke [S17] | `reset` | CLI and server |
| Developer token for API calls | Server memory | 1 hour. Apple's limit is 15,777,000 seconds [S12] | Made again shortly before expiry | Revoke the key | Ends with the process | Server |
| Developer token for the sign-in page | CLI memory and the user's browser: our page and more than one Apple address, so possibly the history (7.1) | 20 minutes | None. Each sign-in makes a new one | Expires. Otherwise revoke the key | CLI: ends with the sign-in. Browser: up to the user, unless the window was private | CLI, sign-in page, Apple |
| Music User Token | Keychain item `music-user-token`. The browser holds it during the sign-in; if that is interrupted, possibly also in its history (7.1) | Not documented. An Apple Staff reply of 2020 says six months [S16]; the project does not rely on it | New sign-in only | Apple's guide: Music app, profile button, Privacy & Access, Apps with Access [S18]. Not confirmed for a web sign-in | `logout` or `reset`. A copy in the browser history: up to the user | CLI and server. During the sign-in also our page and Apple |

Insufficient data on five points:

- Apple does not say whether developer tokens already issued stop working as soon as their key is revoked [S17]. The one-hour life limits the effect either way.
- It is not confirmed that a web sign-in made by this tool appears under Apps with Access. C9 records it. If it does not appear, the documented step left is revoking the key.
- Apple's page on user tokens does not say whether a user token works with a second key of the same developer [S13]. If it does not, a new key also means a new sign-in.
- Apple does not document how long the value of its sign-in session stays valid, or whether it works outside the browser that received it. C9 records whether it still works at the end of a sign-in.
- It is not known whether browsers keep the addresses of a sign-in outside the history, for example to reopen windows after a crash. C9 searches for them.

Rules that apply to all of them:

- values never appear in output, logs, errors or MCP answers;
- the server reads the private key only to make a token, then drops it. It reads the user token when a request needs it. Only the developer token stays in memory between requests, and never in a global variable;
- `expires_at` is filled only when the expiry is known. The Music User Token has only `created_at`, and Apple's refusal is what marks it as expired;
- a rate limit answer (429) never causes a new token to be made;
- `logout` removes the user token, `reset` removes every item of this project. Before it starts, `reset` says that the private key goes too and that this may be the only copy (D2), and asks for confirmation. Both commands then list what the user still has to revoke with Apple, and any item that macOS did not let them delete (section 8). A server that is already running can use its current developer token until it expires, at most one hour.

### 6.3 How secrets enter

- **Private key.** The CLI reads the file chosen by the user, or standard input. The file path may be an argument, the content never. The CLI checks that the key is valid, saves it and reads it back. It then says that the original file is still on disk and asks the user to delete it by hand, to empty the Trash and to think of copies in backups and synced folders. The CLI never deletes that file.
- **Key requirements.** A key created only for this tool, with only the media service enabled. If it leaks, it cannot be used for other Apple services, and revoking it breaks nothing else.
- **Any other secret typed by the user** goes through a hidden prompt or standard input.

## 7. Getting the Music User Token

### 7.1 A new request to the owner, accepted

Safari and Chrome automation were not approved, and the owner left room for a new, motivated request. This is that request, for one narrower thing: **a sign-in page that the user opens in a browser of their choice, about as often as the token expires.** The owner accepted it on 2026-12-27 (D3).

Why it is needed: Apple documents two ways to obtain a user token on a Mac, MusicKit for Swift and MusicKit on the Web [S13]. The first needs an app (option C). For a Python program only the second is left.

How it differs from the routes that were not approved:

| | Safari and Chrome routes | Sign-in page |
|---|---|---|
| Controls the browser | Yes | No |
| Reads browser data, cookies or open pages | Yes | No |
| Needs Apple Events or JavaScript permission in the browser | Yes, for Safari | No |
| Creates a browser profile | Yes, for Chrome | No |
| Used during normal operation | Yes | No, only at sign-in |

**It needs an exception to the first rule of this ADR.** Apple's sign-in carries values in web addresses [S20, S24]. The browser may keep those addresses in its history, which is a file on disk. If the browser synchronises its history, they also leave this Mac. The tool can neither prevent this nor check it, and no documented setting of the library avoids it.

| What an address can contain | When | What someone who finds it could do |
|---|---|---|
| The page's developer token | Every sign-in, in more than one Apple address | Use Apple's public catalogue in the developer's name, for 20 minutes at most. Without a user token it opens no personal data [S13] |
| A value of Apple's sign-in session, and the name of the user's Apple Account | Every sign-in, in the address to which Apple returns | In theory, exchange that value and the page token for a user token, as long as Apple accepts both. How long that is, and whether it works outside the same browser, is not known |
| **The user token** | Only if the link between our page and Apple's window is lost before the end, for example because our page was closed too early | With a developer token that Apple accepts, read and change the user's Apple Music data until the user token expires or is revoked |

The table comes from reading Apple's code, which was not run. Only the first of the pages that Apple opens was read, so it is not known whether a later one cuts the link by itself. C9 records how the user token really comes back.

Four things limit the effect:

- **A private window.** There the addresses normally do not enter the history. This is the normal instruction to the user (7.2), but the tool cannot check that it is followed.
- **A short life** for the page token, which is made only for this page.
- **Rules for a sign-in that does not finish** (7.2). They are designed to keep the user token out of the history. C8 and C9 have to prove that they do.
- **A gate that searches the browser history** (7.3).

The ticket says to stop and propose an alternative if a compliant sign-in is not possible. This is that case, so the owner had to choose (D3):

- **accept the exception**, on condition that the gate in 7.3 passes, history included (chosen);
- **release without tier 2.** Tiers 0 and 1 stay as they are and meet every requirement. For the first release this is the only choice with none of these exposures;
- **build option C as a later project** (4.1), which reaches personal data without this exception.

### 7.2 Flow

1. Only the CLI can start it. No MCP tool can.
2. The CLI makes the checks in 5.1 and reads the private key from the Keychain.
3. It makes the page token (20 minutes). The whole sign-in has a limit of 10 minutes, so the token always outlives it.
4. It listens on `127.0.0.1` only, on a random free port, for this one sign-in. The page is built in memory and never written to disk.
5. It prints a one-time link and tells the user to **open it in a private window**, which normally keeps every address of the sign-in out of the history. It also names the browsers that the gate in 7.3 has tested. The CLI does not open the browser by itself: that would use a normal window and pass the link to another program. It cannot check which window was used, so the gate in 7.3 is proven in a normal one.
6. The one-time value is accepted once. Before it loads any Apple code, the page removes that value from the address bar, with anything else that was added to the address.
7. The user signs in on Apple's own page, which opens in a second window. The tool never sees the Apple Account or its password. **Our page must stay open until the end.** It says so, and it asks for confirmation if the user tries to close it.
8. The page sends the user token to the listener together with a second random value found only in the page. The listener checks host, origin, content type and size, and accepts one submission.
9. By default Apple's library keeps the user token in the browser for the next visit [S20]. The page prevents this in two ways: it configures the library not to store it, and it replaces the browser storage with memory before the library loads. At the end the page clears its storage and counts what is left.
10. **If anything is left, the CLI discards the token** and saves nothing. It gives the advice in step 12, and it asks the user to delete what the browser holds for `127.0.0.1`. The second request matters because it is not confirmed that revocation works for a web sign-in (6.2).
11. Otherwise the CLI makes one personal request to confirm the token, saves it, reads it back and stops listening. If the window was not a private one, the user should now delete the browser history of this sign-in, and the CLI says so.
12. **Every other end saves nothing:** the time limit, an error, a closed page, a lost link, a CLI stopped by the user, a token that Apple refuses or that cannot be saved. The user may already have approved the access, so the CLI always gives this advice:
    - close Apple's window without approving;
    - if the access was already approved, revoke it (6.2) and delete the browser history of this sign-in.

    It gives the advice also when Apple's library reports that the window is closed. After a lost link the library can say so while the window is still open [S20].

**When the link between the two windows is lost.** Normally Apple's window hands the user token to our page as a message. Without that link, it can open the address of our page again with the token inside [S24]. Four rules are designed to keep that address from being opened and recorded:

- **No separation.** Our page sends no header that separates the two windows, and none that hides its origin from Apple's page. Either one would break a normal sign-in.
- **Early notice.** The page keeps one connection to the listener open, so the CLI notices at once when the page is closed. When that happens, or when the time runs out, the page also tries to close Apple's window.
- **Empty answers.** Once the one-time link has been used, the listener answers every other request for a page with HTTP status 204, "no content". By the HTML standard the browser then stays on the page it was on [S25], so the new address should be neither opened nor recorded. The listener takes no token from such a request. If the request comes from another site, the CLI treats the link as lost and gives the advice in step 12.
- **A late stop.** After a sign-in that did not finish, the listener accepts no token, but it keeps giving empty answers until the user confirms in the terminal that Apple's window is closed, or until the page token has expired. Then it stops. This assumes that Apple gives no user token for an expired page token, which C9 checks. If Apple does give one, the expiry is not enough to stop the listener, and this rule is revised before tier 2 ships. What a browser records if Apple returns even later is not known, and C8 records it.

This is a design, not a proven result. C8 tests it with stand-ins for Apple's library and window, C9 with a real sign-in.

The page has a strict content security policy, which allows only the hosts listed in 3.2, and it is never cached. The project does not pin the hash of Apple's library: Apple replaces the file in place and it loads further parts by itself [S20], so a fixed hash would break sign-in without covering everything. Step 10 replaces it with a check at every sign-in.

Implementation details that do not belong in a public document are in the project's private planning notes.

### 7.3 Gate for tier 2

Tier 2 ships only if a supervised sign-in with a real key shows all of the following. The proof is made in a **normal** window, in Safari and in one Chromium browser. Check C9 in section 10 says where.

- **G1.** The browser keeps no copy of the user token. After a completed sign-in, the token has come back as a message between the two windows, and it is in no web address, not in the history and not in other data that the browser keeps on disk, Apple's pages included. If it is found in any of these, G1 fails. After every sign-in, interrupted ones included, the site storage of our own page (cookies, local storage and the like) is empty.
- **G2.** Apple accepts the short-lived page token for the whole flow. Restricting it to the page's address with the `origin` claim [S12] is preferred. If Apple refuses that, the token stays short-lived without it.
- **G3.** The user token works with developer tokens made later from the same key.
- **G4.** The tool writes nothing to disk, and no secret appears in output or logs. The only exception is the one-time link that the CLI prints, which works once and only within the time limit.

The same search is made after two **interrupted sign-ins**: one in which our page is closed halfway, and one in which the link between the windows is lost. If the user token is then found in the history, or in any browser data other than our page's own site storage, G1 does not fail by itself: the result goes to the owner, who decides before tier 2 ships.

The page token and the value of Apple's sign-in session are not part of the gate. If they are in the history, that is the exception that the owner has accepted (D3).

Three more results of C9 change what that exception costs. If one of them occurs, it goes to the owner, who decides before tier 2 ships:

- **The value of Apple's sign-in session still works at the end of a sign-in.** Someone who finds it in the history together with the page token could then obtain a user token.
- **Apple still gives a user token once the page token has expired.** The short life of the page token then protects less than this ADR assumes, and the rule "A late stop" in 7.2 is revised.
- **A completed sign-in does not work in a private window.** The main protection is then missing.

If one fails, work on tier 2 stops, the result goes to the owner, and the first release ships with tiers 0 and 1. No other route replaces it without a new decision.

### 7.4 Alternatives rejected

| Alternative | Reason |
|---|---|
| Sign-in window inside the tool | The hosting program could read the password. RFC 8252, section 8.12, forbids it for this reason [S19] |
| Apple's older StoreKit call for the user token | Deprecated since macOS 15.0 [S22] |
| Token copied by hand from a signed-in browser | Not documented by Apple, and it puts a secret on the clipboard |
| Reading it from Safari or Chrome | These routes are not approved |

## 8. Behaviour on failure

General rule: stop, say why, change nothing else. There is no fallback to another storage and no automatic retry. Tier 0 keeps working in every case below.

| Condition | How it is detected | Server | CLI | Message to the user |
|---|---|---|---|---|
| **Keychain locked** | `SecKeychainGetStatus` says locked, before the operation or after a refusal | Error `StoreLocked`. The item is not read | Same | Unlock the login keychain, for example in Keychain Access, and try again |
| **Lock state unknown** | `SecKeychainGetStatus` returns an error | Error `StoreStateUnknown`. Nothing is read, written or deleted | Same | The state of the keychain cannot be read, so credentials are not used. The items can still be deleted in Keychain Access |
| **Access denied** | The keychain is unlocked and macOS refuses the item, because the program has a different identity | Error `StoreAccessDenied` | Same. A save over such an item stops before anything changes | This version of the tool cannot read the item. After a Python update, follow the update procedure (5.3) |
| **Item missing** | No item for that credential | Error `CredentialMissing` | Same | Which credential is missing and which command adds it |
| **Item expired** | `expires_at` is past, or Apple refuses the token | Developer token: made again once. User token: error `CredentialExpired` | Same | Sign in again |
| **Wrong interpreter** | The running program does not carry the project's signature, or Python is not in isolated mode (5.1) | Error `StoreInterpreterRejected`. Nothing is read, written or deleted | Same | Start the tool with the project's own command. If that does not help, repeat the installation |
| **Unexpected backend or environment** | The environment check in 5.1 fails, or the platform is not macOS | Error `StoreBackendRejected`. Nothing is read, written or deleted | Same | Name of the variable or file to remove, never its content |
| **Deletion refused** | macOS does not let the program delete the item, or the item is still found after a deletion reported as done | Not applicable, the server does not delete | Error `StoreDeleteRefused` for `logout`, `reset` and a save over an old item. That item is still there, and a save writes nothing. `reset` still tries the other items and reports each one | Which items are still there. Delete them in Keychain Access, then repeat the command |
| **Failed replacement** | Writing fails after the old value was deleted, or the read-back differs | Not applicable, the server does not save | Puts the old value back once. If that also fails, reports it as lost | Whether the old credential is still there |
| **Unreadable item** | The JSON document is damaged or has an unknown schema | Error `CredentialInvalid` | Same | Sign in again, or import the key again |
| **Sign-in not completed** | Any of the ends in step 10 or 12 of 7.2 | Not applicable, the server does not sign in | Error `SignInIncomplete`, or the storage error that caused it. The new token is not saved | Close Apple's window without approving. If the access was already approved, revoke it and delete the browser history of this sign-in |

Further rules:

- After a refusal the adapter asks for the lock state again (5.1). Locked is reported as locked, unlocked as denied, and an error as unknown. C4 records the real codes.
- Apple's answers are read as documented [S14]: 401 points to the developer token, 403 to the user token or to privacy terms not accepted. On personal requests 401 can also mean no signed-in user or no subscription, so the message says so.
- The tool is designed to open no Keychain dialog and to wait for none. A user who gets used to approving such dialogs will also approve one that an unrelated program has started.
- The two calls in 5.1 have separate fallbacks:
  - **The lock state cannot be read (C5a).** Nothing is read, only tier 0 is left, and the owner decides how to go on (11.2).
  - **The lock state works, but dialogs cannot be switched off (C5b).** The owner has to accept that a dialog can appear. A read is then allowed only with an unlocked keychain and a checked interpreter, one at a time and outside the event loop. After 5 seconds the tool answers `StoreAccessDenied` and says that a system dialog may be open. A time limit does not close that dialog, so the program makes no other read until it is restarted.

## 9. Threat model

| Who | Protected? | Why |
|---|---|---|
| Someone who reads files, backups or synced folders | **Yes, with two exceptions** | No secret is in project files, and the login keychain is encrypted. The exceptions are the original key file until the user deletes it (6.3), and what a sign-in can leave in the browser history (7.1): the page token, a value of Apple's sign-in session and, if the sign-in was interrupted, the user token |
| Another program on the same Python build, not aimed at this tool | **Yes with A2**, no with A1 | A different signature leads to a refusal, or to a prompt that the user should deny |
| Code that runs as the same user and is aimed at this tool | **No** | It can run this project's interpreter. Only option C reduces this |
| A compromised dependency inside this project | **No** | It runs in the same process. Locked dependencies and short-lived tokens reduce the effect |
| Hostile text read by the assistant | **Yes through this server's tools. No if the client also lets the assistant run commands** | No MCP tool returns, sets or deletes credentials. With command execution, limit 1 applies. What enabled tools may do is covered by AM-004 and AM-005 |
| A web page or an unrelated local process that interferes with sign-in | **Yes, while the listener runs** | One-time link, local address, origin checks, one submission, time limit. After an interrupted sign-in the listener keeps its port for a while, so that no other program can take it and receive what Apple returns. Once it has stopped, only the advice in 7.2 is left |
| Someone on the network | **Yes** | TLS, one host for this tool's credentials, no redirects, no proxy or certificate settings taken from the environment (3.2) |
| An administrator, or someone at an unlocked Mac | Out of scope | |

### Residual limits

1. Code of the same user that targets this tool can read, replace or delete the credentials. This includes commands run by an assistant that has a shell: it can start this project's interpreter. It also includes environment variables that make macOS load other code into the interpreter: isolated mode does not cover them, and a check in the adapter would come too late. AM-013 evaluates a stricter signature setting against them [S26].
2. The user can approve a system prompt by mistake, and "Always Allow" is permanent. This tool is designed never to open such a prompt, so the user should refuse any that names its items.
3. If the hand-over in 5.3 does not work, every Python update means a new import and a new sign-in. With D2 as decided, it also means a new key.
4. The login keychain normally stays unlocked for the whole session.
5. Python cannot reliably wipe secrets from memory.
6. The tool does not control what the browser keeps. After a sign-in this can be Apple's own web session, the address of our page, and the addresses of Apple's sign-in, with the page token, a value of the sign-in session and the name of the Apple Account. If the sign-in was interrupted, it can also be the user token: the rules in 7.2 against this are not proven yet. The browser may synchronise its history to other devices. The tool can only advise. It cannot check that the user chose a private window, revoked the access or deleted the history. The gate tests Safari and one Chromium browser. No other browser is tested, although the link opens in any of them.
7. Apple can change its sign-in library at any time, and the setting that stops it from storing the token is not documented. The check at every sign-in reports a change; it does not prevent one.
8. How long a user token lasts is not known.
9. Only the user can delete the original private key file. The tool cannot check that it is gone, and copies may remain in backups or synced folders.
10. After `reset`, a running server can use its developer token for one more hour at most.
11. The tool reads the lock state and avoids dialogs through two functions deprecated since macOS 10.10. If the first one stops working, tiers 1 and 2 stop too (section 8).
12. Apple may retire the file-based keychain. Option C is the way forward in that case.
13. The access list protects reading. It protects replacement and deletion less strictly, so an unrelated program may be able to remove an item. A credential can then disappear, but it is not revealed. C3 records what is possible.

## 10. Checks for AM-003B

No practical test was made for this ADR. Each open behaviour has a pass criterion and a fallback. "Isolated" means the environment of AM-002, a virtual machine or a separate macOS account, with fake data. The tests use the login keychain of that environment. A separate keychain file isolates nothing, because the library ignores a custom keychain path [S1].

C1 to C5b run inside a logged-in graphical session of that environment, not over SSH. Without a graphical session macOS refuses at once and shows nothing [S4], so C5b would pass without proving anything.

| # | To prove | Passes if | Otherwise | Where |
|---|---|---|---|---|
| C1 | The interpreter has its own identity | An interpreter of the same build, not signed by this project, gets a prompt or a refusal for an item saved by the signed one. This test calls the Keychain directly, because the adapter would stop first | The owner chooses between A1 with its limit and tier 0 only | Isolated |
| C2 | The identity is stable | CLI and server read the item without a prompt, also after a restart and after the usual `uv` commands | Signing becomes the last step of every installation and update. If still unstable, as C1 | Isolated |
| C3 | Python update and deletion | The hand-over in 5.3 moves both items and leaves no file. A refused deletion is reported as such, and the item is still there. Also recorded: what the new interpreter and an unrelated program can do with old items (read, replace, delete), after a patch update and after a minor version change | No hand-over: a new import (5.3). If macOS refuses the deletion, the tool names the items and the user deletes them in Keychain Access first | Isolated |
| C4 | Error codes | Every condition in section 8 gives its own error, with dialogs on and off. The real codes are recorded | An ambiguous case is reported as denied, and the message names the possible causes | Isolated |
| C5a | The lock state can be read | `SecKeychainGetStatus` tells locked from unlocked for the keychain where the library saves. Also recorded: whether the default keychain is the login one | Nothing is read, tier 0 only, and the owner decides | Isolated |
| C5b | No dialogs | With the switch in 5.1, a locked keychain and a denied item both return an error at once, and nothing appears on screen, in the server and in the CLI | The fallback in section 8, if the owner accepts it | Isolated |
| C6 | Checks at start | With each variable or file listed in 5.1, without isolated mode, and on an interpreter without the project's signature, nothing is read, written or deleted | Blocks the release | Isolated |
| C7 | Replacement | An old item that cannot be read or deleted stops the save, and nothing changes. A failure between delete and add is reported and the old value is put back or declared lost | Blocks the release | Isolated |
| C8 | Sign-in page logic | With a fake token and stand-ins for Apple's library and for Apple's window: no file, nothing left in the page's storage, repeated or foreign submissions refused, time limit works. In Safari and in one Chromium browser, also with our page closed halfway and with the link between the windows lost: nothing is saved, the address with the fake token is not opened and is not in the history, and the advice in 7.2 appears. Also recorded: what each browser keeps if Apple's window returns only after the listener has stopped | Tier 2 does not ship. If only the history part of an interrupted sign-in fails, the owner decides (7.3) | Isolated |
| C9 | Real sign-in | G1 to G4 pass in both browsers. After a completed sign-in, one closed halfway and one with the link lost, the addresses, the history and the other browser data on disk are searched for both tokens. Also recorded: whether the sign-in works in a private window, how the user token came back in each case, whether the value of Apple's sign-in session still works at the end (tried by the tester, never by this tool), whether Apple still gives a user token once the page token has expired, the hosts the browser contacts, whether the user token works with a second key, whether the sign-in appears under Apps with Access and what removing it does | Tier 2 does not ship. Four results go to the owner instead, who decides before tier 2 ships (7.3): a user token found outside our page's own storage after an interrupted sign-in, a session value that still works at the end, a user token given for an expired page token, and a private window that does not work | **Second environment, owner present** |
| C10 | Life of the user token | The observed duration is recorded | The tool keeps reacting to Apple's refusals only | After release |

C1 to C8 use fake data. **C9 cannot:** it needs a real key and a real Apple Account. AM-002 forbids Apple accounts in its environment, so C9 runs in a second environment, made the same way for this run only and deleted afterwards. The owner is present and uses a key created for this test. At the end the key and the access given during the test are revoked.

## 11. Consequences

### 11.1 What breaks compared with upstream

- JSON credential files, `APPLEMUSIC_USER_TOKEN` and `APPLEMUSIC_NO_KEYRING` no longer work.
- Credentials work only with the project's own start command, in isolated mode (5.3).
- Requests with credentials ignore the proxy settings of the environment and of macOS (3.2).
- Sign-in through Safari or Chrome, and sign-in started by an MCP tool, are removed.
- Without a MusicKit key only tier 0 is available.
- The functions listed as switched off in 3.3 are not available.
- Existing upstream credentials are not picked up. The user signs in again.
- Tests that relied on file storage need an in-memory store. Tests never use the real Keychain.

### 11.2 Delivery order

1. AM-002 provides the isolated environment.
2. AM-003B prepares the signed interpreter by hand there and runs C1 to C5b. **If C1, C2 or C5a fails, work stops and the owner decides.** If C5b fails, the owner decides on the fallback in section 8.
3. AM-003B builds the adapter, removes the other storage and adds the key import (C6, C7). Tier 1 is complete here.
4. AM-003B builds the sign-in page (C8), then the supervised sign-in takes place (C9). Tier 2 is decided here.
5. AM-013 makes the private interpreter and its signature part of the installation. Until then A2 exists only where it was prepared by hand, so the first release depends on this step.

### 11.3 Effects on other tickets

| Ticket | Effect |
|---|---|
| AM-002 | No change to its rules. Its environment needs its own login keychain, which a virtual machine or a separate account already has. For C8 it also needs Safari, one Chromium browser and a way to read what both keep on disk. For Safari this may mean Full Disk Access for the test terminal, given only there. C9 needs a second, disposable copy of it |
| AM-003B | New items: the three checks at start (interpreter, isolated mode, environment), lock state and dialog switch, check after each deletion, key import, hand-over test, HTTP session that ignores the environment, one-hour developer token, user token only on `/v1/me`, no redirects, an end to fetching and saving the web player's token (D4), sign-in page as in 7.2 with its rules for an interrupted sign-in, confirmation before `reset`, checks C1 to C8. At level `music` the session with credentials sends nothing (3.1): every call goes through `requests.Session.request`, which the server blocks at that level, and a test shows it. Its "test keychain" is the login keychain of the isolated environment. The supervised sign-in C9 does not fit its "fake data" rule and needs the owner |
| AM-003C | No automatic reading of upstream items or files. Migration is an explicit action |
| AM-004 | Sign-in, `logout` and `reset` exist only in the CLI, not as MCP tools |
| AM-005C | Creating a playlist and adding library songs need no credentials. Adding a catalogue song that is not in the library needs tier 2. Without it the tool refuses clearly and tries nothing else. Since 2027-01-02 such a song is refused at every tier, see [ADR 0002](0002-write-confirmation.md) |
| AM-007 | Music.app Automation stays the only macOS permission. This tool sends credentials only to `api.music.apple.com`, with an HTTP session that ignores the environment. During a sign-in our page makes its own requests to the hosts in 3.2, and Apple's sign-in window to hosts that Apple chooses. The local listener exists only during a CLI sign-in and, if that does not finish, until the page token expires at the latest (7.2). `codesign` runs only at installation, and the interpreter check in 5.1 starts no program. New work: the two moves in 3.3, here or in a ticket of their own. To decide: what the levels above `api`, and a start without a level, mean (3.1) |
| AM-013 | Private Python directory, exact patch version, local ad hoc signature, start command in isolated mode, update procedure with the hand-over or the new import and the removal of the old interpreter (5.3). To evaluate: Hardened Runtime in the local signature, which would make macOS ignore the variables in limit 1 of section 9 [S26]. It is not proven that Python can still load its own extension modules with it. **D1 changes its exclusions:** the ad hoc signature enters its scope, Developer ID signing and notarisation stay out |

## 12. Decisions of the owner

The owner took all four decisions on 2026-12-27, each time as this document recommended. These results bring a decision back to the owner: a failure of C1, C2, C5a or C5b (11.2), and the results of C8 and C9 described in 7.3.

| # | Question | Decision | Alternatives not chosen, and what they imply |
|---|---|---|---|
| D1 | Storage technology | **A2**, dedicated and signed interpreter. Three things come with it. AM-013, which excludes signing today, gains a local ad hoc signature. Each Python update needs a hand-over of the items; if that fails check C3, it needs a new import and a new sign-in, and with D2 as decided a new key each time. If current macOS does not report the lock state (C5a), this option leaves only tier 0, and the owner decides again | **A1:** less work, but any program on the same Python build can read the credentials. **A2 with a team signature:** survives Python updates, but needs a certificate and a wider change to AM-013 (4.1). **C first:** stronger, but delays the release and needs a developer team, a new consent and a second language |
| D2 | MusicKit private key | **Import it** into the Keychain, with a key made only for this tool, **then delete the original file by hand.** No copy stays outside the Keychain. The price: if the item is lost, or cannot be handed over after a Python update, the Account Holder or an Admin creates a new key on Apple's developer site and revokes the old one. A new sign-in may be needed too (6.2) | **Import it and keep the file** in a password manager or another safe place: the same key can be imported again, but a second copy of the longest-lived secret stays outside the Keychain. **Import a ready-made developer token instead:** the key never enters the tool, but the token lasts up to six months and must not reach the sign-in page, so only tier 1 works. **No key:** tier 0 only, which gives up the Apple Music API |
| D3 | Sign-in page in the user's own browser, with its exception | **Yes, as an exception and subject to the gate, which also searches the browser history.** At every sign-in the browser may keep these in its history, on disk and in its synchronised copy if there is one: the page's developer token, valid for 20 minutes; a value of Apple's sign-in session, whose life is not known; the name of the Apple Account. As long as Apple accepts that value and the page token, someone who finds both could in theory obtain a user token. C9 tries this, and if it works the owner decides again before tier 2 ships. If a sign-in is interrupted, it may also keep the user token, which opens the user's Apple Music data until it expires or is revoked. A private window normally avoids all of this, but the tool cannot check that one was used. This breaks the rule "Keychain or memory only", so only the owner could accept it (7.1). It also needs a supervised run (C9) with the owner's Apple Account and a temporary key, in a disposable environment | **No:** tiers 0 and 1 only, which meet every requirement and have none of these exposures. What tier 2 adds is missing: recommendations, recent plays, ratings, Replay, and adding a catalogue song that is not in the library. **Option C later:** personal data without this exception, at the cost described in 4.1 |
| D4 | Public token of the web player | **Exclude it**, official API only | **Allow it:** the upstream code uses it to work without a developer account and for the features in 3.3. Each of those requests also carries the user token, and it is not proven that they accept one from the sign-in page in 7.2, which needs the key anyway. It is not an official route, Apple can change it without notice and AM-007 grows |

D2 and D3 are linked. Tier 2 needs the exception in D3 and the key in the Keychain, and the decisions give both.

## 13. Sources

All checked on 2026-12-26. On 2026-12-27 [S4], [S8], [S13], [S20] and [S21] were read again, and [S23] to [S26] were added. These are local dates.

- **[S1]** `keyring` 25.7.0, README "Security Considerations", macOS backend and backend selection code: https://github.com/jaraco/keyring/tree/v25.7.0
- **[S2]** Apple TN3137, On Mac keychain APIs and implementations, revision 2026-09-24: https://developer.apple.com/documentation/technotes/tn3137-on-mac-keychains
- **[S3]** Apple, Access Control Lists: https://developer.apple.com/documentation/security/access-control-lists
- **[S4]** Apple open source, Security project (keychain library and `securityd`), branch `main`, latest tag Security-61901.120.67, read and not run: https://github.com/apple-oss-distributions/Security
- **[S5]** Apple TN3126 and TN3127, Inside Code Signing, Hashes and Requirements: https://developer.apple.com/documentation/technotes/tn3126-inside-code-signing-hashes and https://developer.apple.com/documentation/technotes/tn3127-inside-code-signing-requirements
- **[S6]** Read-only local check with `codesign` of one Python installed by `uv` and one installed by Homebrew, on macOS 27, Apple silicon
- **[S7]** `uv` 0.11.23, environment creation code: https://github.com/astral-sh/uv/blob/0.11.23/crates/uv-virtualenv/src/virtualenv.rs and Python versions guide: https://docs.astral.sh/uv/concepts/python-versions/
- **[S8]** macOS SDK 27.3, Security framework headers `SecItem.h`, `SecKeychain.h`, `SecAccess.h`, `SecACL.h`, `SecTrustedApplication.h`, `SecCode.h`, `SecRequirement.h`
- **[S9]** PyPI: https://pypi.org/project/keyring/ and https://pypi.org/project/pyobjc-framework-Security/
- **[S10]** Apple, MusicKit and `MusicAuthorization.request()`: https://developer.apple.com/documentation/musickit and https://developer.apple.com/documentation/musickit/musicauthorization/request()
- **[S11]** Apple, Using Automatic Developer Token Generation for Apple Music API: https://developer.apple.com/documentation/musickit/using-automatic-token-generation-for-apple-music-api
- **[S12]** Apple, Generating Developer Tokens: https://developer.apple.com/documentation/applemusicapi/generating-developer-tokens
- **[S13]** Apple, User Authentication for MusicKit: https://developer.apple.com/documentation/applemusicapi/user-authentication-for-musickit
- **[S14]** Apple, Apple Music API HTTP Status Codes: https://developer.apple.com/documentation/applemusicapi/http-status-codes
- **[S15]** Apple Music API pages: Get the User's Replay Data, https://developer.apple.com/documentation/applemusicapi/get-the-user's-replay-data ; Add Resource to Favorites, https://developer.apple.com/documentation/applemusicapi/add-resource-to-favorites ; Get Multiple Catalog Songs by ID, https://developer.apple.com/documentation/applemusicapi/get-multiple-catalog-songs-by-id
- **[S16]** Apple Developer Forums, "When does a Music User token expire?", Apple Staff reply of August 2020. A later reply reports one to two days and has no answer: https://developer.apple.com/forums/thread/654814
- **[S17]** Apple Developer Account Help: https://developer.apple.com/help/account/keys/create-a-private-key , https://developer.apple.com/help/account/capabilities/create-a-media-identifier-and-private-key/ and https://developer.apple.com/help/account/keys/revoke-edit-and-download-keys
- **[S18]** Apple Music guide for Mac, Allow third-party apps to access Apple Music: https://support.apple.com/guide/music/mus03fb2d36/mac
- **[S19]** RFC 8252, OAuth 2.0 for Native Apps, section 8.12: https://www.rfc-editor.org/rfc/rfc8252
- **[S20]** MusicKit on the Web, version 3 as served by Apple (last modified 2026-11-30), read and not executed: https://js-cdn.music.apple.com/musickit/v3/musickit.js
- **[S21]** Requests 2.34.2, redirect handling and use of the environment: https://github.com/psf/requests/blob/v2.34.2/src/requests/sessions.py . urllib3 2.8.0, `SSLKEYLOGFILE`: https://github.com/urllib3/urllib3/blob/2.8.0/src/urllib3/util/ssl_.py . Proxies from the macOS settings: Python documentation, `urllib.request.getproxies`, https://docs.python.org/3/library/urllib.request.html
- **[S22]** Apple, `SKCloudServiceController`: https://developer.apple.com/documentation/storekit/skcloudservicecontroller
- **[S23]** Python documentation, option `-I` and `sys.flags`: https://docs.python.org/3/using/cmdline.html and https://docs.python.org/3/library/sys.html
- **[S24]** Apple's sign-in page and its script, as served on 2026-12-26 at 23:23 UTC (last modified 2026-10-27), read and not executed: https://authorize.music.apple.com/
- **[S25]** HTML Standard, navigation and responses without content: https://html.spec.whatwg.org/multipage/browsing-the-web.html . The public sources of Chromium and WebKit, branch `main`, agree; read and not run
- **[S26]** Apple, Hardened Runtime: https://developer.apple.com/documentation/security/hardened-runtime , and the entitlement for dynamic linker variables: https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.security.cs.allow-dyld-environment-variables
