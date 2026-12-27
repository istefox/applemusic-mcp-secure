#!/usr/bin/env python3
"""Preflight check for the live API integration gate.

Exits 0 when the machine can actually run the live API tests (a MusicKit private
key that makes a developer token, a Music User Token, and a reachable catalog), and
non-zero with guidance otherwise. The point is to FAIL LOUDLY rather than let the
live suite silently skip and produce a false-green release gate.

Both credentials come from the login keychain, so this needs macOS with that
keychain unlocked, and network. It does not need Music.app.
"""

import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import requests  # noqa: E402

from applemusic_mcp import apple_api, auth, redaction  # noqa: E402
from applemusic_mcp.credential_store import StoreError  # noqa: E402


def _catalog_problem() -> Optional[str]:
    """Look up a song that every storefront has. None if it was found."""
    storefront = auth.get_user_preferences()["storefront"]
    try:
        response = apple_api.get(
            f"{apple_api.ORIGIN}v1/catalog/{storefront}/search",
            headers={"Authorization": f"Bearer {auth.get_developer_token()}"},
            params={"term": "Bohemian Rhapsody Queen", "types": "songs", "limit": 1},
            timeout=30,
        )
        if response.status_code != 200:
            return f"Catalog search failed: HTTP {response.status_code}."
        found = response.json().get("results", {}).get("songs", {}).get("data")
    except (StoreError, ValueError, requests.exceptions.RequestException) as error:
        return f"Catalog search failed: {redaction.safe_text(error)}"
    if found:
        return None
    return (
        "Catalog search found no known track (storefront?): resolution is the basis of every add."
    )


def _check() -> int:
    """Check in order, and print what is missing. Returns the exit code."""
    problems = []

    # The errors say which credential it is and what to do about it.
    for needed in (auth.get_developer_token, auth.get_user_token):
        try:
            needed()
        except (StoreError, ValueError) as error:
            problems.append(redaction.safe_text(error))

    # Every add or rating depends on resolving a song first.
    if not problems and (problem := _catalog_problem()):
        problems.append(problem)

    # Catalog reads don't use the user token. Probe the library too, so a refused
    # sign-in fails here, not as 403s in the middle of the gate.
    if not problems:
        code, text = apple_api.connection_status()
        if code != 200:
            problems.append(f"Library access: {text}")

    if problems:
        print("LIVE API ENVIRONMENT NOT READY:")
        for p in problems:
            print(f"  - {p}")
        print(
            "\nFix the above, then re-run. (The live gate also needs an ACTIVE "
            "Apple Music subscription — the add/playlist tests prove that by actually "
            "mutating the account.)"
        )
        return 1

    print(
        "Live API environment ready: developer token + Music User Token accepted + "
        "catalog reachable."
    )
    return 0


def main() -> int:
    """Run the check with one developer token. Returns the exit code."""
    with auth.developer_token_lifetime(), redaction.operation():
        try:
            return _check()
        except Exception as error:  # noqa: BLE001 - its text may hold a token
            text = f"{type(error).__name__}: {redaction.safe_text(error)}"
    print(f"LIVE API ENVIRONMENT NOT CHECKED: unexpected {text}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
