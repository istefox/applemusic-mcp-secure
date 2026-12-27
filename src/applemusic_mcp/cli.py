"""Command-line interface for the Apple Music MCP server.

Five verbs, no ceremony:

    applemusic-mcp serve            run the MCP server (your client calls this)
    applemusic-mcp login --dev      set up an Apple Developer token (.p8)
    applemusic-mcp logout           forget the saved user token
    applemusic-mcp status           show what the server may reach
    applemusic-mcp reset --force    wipe all credentials

Signing in through a browser is disabled in this version (ADR 0003), so `login`
without `--dev` only says so.
"""

import argparse
import json
import sys
from typing import Optional, TextIO

from . import access_report, capabilities, paths, redaction
from .auth import (
    get_config_dir,
    generate_developer_token,
    run_auth_server,
)


def cmd_login(args):
    """Sign in. On macOS the default is the Safari token harvest (no Chrome / no
    Playwright); pass `--chrome` for the Chrome web player instead, or `--dev` for
    the Apple Developer token flow. Off macOS, the Chrome web flow is the default
    (it's the only path there)."""
    if args.dev:
        return _login_dev(args)

    try:
        # Before a browser module is imported, on every system and for every flag.
        capabilities.require("web", "Signing in through a browser")
    except (capabilities.CapabilityDenied, ValueError) as e:
        print(f"Error: {e}")
        print("For the Apple Music catalog, set up a developer token: applemusic-mcp login --dev")
        return 1

    import platform

    is_mac = platform.system() == "Darwin"
    # Explicit --safari always routes to the Safari harvest (which rejects non-macOS
    # with a clear message rather than silently using Chrome).
    if getattr(args, "safari", False):
        return _login_safari()
    want_chrome = getattr(args, "chrome", False)
    # macOS default = Safari (zero-install, no Chrome). --chrome opts into Chrome.
    # Off macOS = Chrome (Playwright ships there; it's the only path).
    if is_mac and not want_chrome:
        return _login_safari()
    return _login_chrome(is_mac=is_mac)


def _login_chrome(is_mac: bool = False):
    """Chrome web-player sign-in (Playwright). The off-mac default; on macOS it's
    opt-in via --chrome and needs the `browser` extra installed."""
    from .browser import _cli_signin, _profile_in_use, is_available

    # On macOS Playwright is an optional extra — guide instead of a cryptic failure.
    if is_mac and not is_available():
        print(
            "Chrome sign-in needs Playwright, which macOS doesn't install by default.\n"
            "  • Zero-install instead:  applemusic-mcp login --safari\n"
            "  • Or with Chrome support:  uvx --with 'applemusic-mcp[browser]' applemusic-mcp login --chrome\n"
            "    (pip users: pip install 'applemusic-mcp[browser]', then re-run)"
        )
        return 1

    # Fail fast rather than fighting a running MCP server for the Chrome profile
    # (which orphans windows and kills the server's browser context).
    if _profile_in_use():
        print(
            "The MCP server appears to be running and using the browser profile.\n"
            "Sign in through the server instead — ask your assistant to run the Apple\n"
            "Music sign-in (it'll open the player window) — or stop the server first,\n"
            "then re-run `applemusic-mcp login --chrome`.",
            flush=True,
        )
        return 1
    return _cli_signin()


def _login_safari():
    """macOS default: harvest the media-user-token from a signed-in Safari (no
    Chrome / no Playwright). The developer token is fetched tokenlessly on demand,
    so this alone is a complete sign-in. On failure, spell out the (security-
    sensitive) one-time Safari setting and the alternatives."""
    import platform

    if platform.system() != "Darwin":
        print("--safari is macOS-only. Use `applemusic-mcp login --chrome` instead.")
        return 1
    from . import safari
    from .auth import save_user_token

    print("Reading your Apple Music session from Safari…")
    ok, res = safari.media_user_token()
    if not ok and res == safari.NOT_SIGNED_IN:
        shown, why = safari.show_sign_in()
        if not shown:
            print(f"{res}\nCouldn't bring Safari forward to sign in: {why}")
            return 1
        print("Sign in to Apple Music in Safari (the music.apple.com tab is in front).")
        print("Waiting up to 5 minutes; this finishes on its own once you're in. Ctrl-C stops.")
        try:
            ok, res = safari.wait_for_sign_in()
        except KeyboardInterrupt:
            print("\nStopped waiting. Run `applemusic-mcp login` again once you've signed in.")
            return 1
    if ok:
        save_user_token(res)
        print("Signed in via Safari — no Chrome needed (the developer token is fetched")
        print("automatically). Playback uses Music.app on macOS. For the cross-platform")
        print("web player, start the server in your MCP client with")
        print("`uvx --with 'applemusic-mcp[browser]' applemusic-mcp serve`")
        print("(or `pip install 'applemusic-mcp[browser]'`) and set mode=web.")
        return 0

    print(res)  # the specific reason (setting off / not signed in)
    print()
    print("To finish signing in, pick whichever you prefer:")
    print('  1) Easiest, no Chrome — in Safari turn on Settings → Advanced → "Show')
    print('     features for web developers", then the Develop menu → "Allow JavaScript')
    print("     from Apple Events\", make sure you're signed into Apple Music at")
    print("     music.apple.com, and re-run `applemusic-mcp login`.")
    print("     (That setting only lets this tool read ONE cookie — your Apple Music")
    print("     token — from your own signed-in Safari. It reads nothing else, and you")
    print("     can turn it back off afterward.)")
    print("  2) No browser at all — Apple Developer token:  applemusic-mcp login --dev")
    print("  3) Use Chrome —  uvx --with 'applemusic-mcp[browser]' applemusic-mcp login --chrome")
    print("     (pip users: pip install 'applemusic-mcp[browser]',")
    print("     then applemusic-mcp login --chrome)")
    return 1


def _browser_routes() -> bool:
    """Whether the browser routes are on. Unusable settings count as off."""
    try:
        return capabilities.current().web
    except ValueError:
        return False


def _login_dev(args):
    """Guided Apple Developer token setup: ensure config.json, generate the
    developer token, then authorize for a user token where the browser routes are
    enabled. Prompts for anything missing."""
    config_dir = get_config_dir()
    config_file = config_dir / "config.json"

    if not config_file.exists():
        print("Apple Developer setup (one time). From your MusicKit key:")
        team_id = args.team_id or input("  Team ID: ").strip()
        key_id = args.key_id or input("  Key ID: ").strip()
        key_path = args.key_path or input("  Path to .p8 key: ").strip()
        if not (team_id and key_id and key_path):
            print("Error: team ID, key ID, and .p8 path are all required.")
            return 1
        # Created here if it is missing, so that a full reset recognizes it as ours.
        folder = paths.Folder(paths.ensure_root(config_dir, "config"))
        settings = {"team_id": team_id, "key_id": key_id, "private_key_path": key_path}
        folder.write(config_file.name, json.dumps(settings, indent=2))
        print(f"Wrote {config_file}")

    try:
        generate_developer_token(expiry_days=args.days)
        print("Developer token generated.")
    except FileNotFoundError as e:
        print(f"Error: {e}")
        return 1
    except Exception as e:
        print(f"Error generating token: {e}")
        return 1

    if not _browser_routes():
        print("The Apple Music catalog can now be read at level api.")
        print("Your account data can't: signing in through a browser is disabled in this version.")
        return 0
    token = run_auth_server(port=args.port)
    return 0 if token else 1


def _forget(*keys: str) -> list[str]:
    """Delete saved credentials and return the ones that are still there."""
    from .auth import secret_delete

    return [key for key in keys if secret_delete(key) is False]


# Printed by logout and plain reset, which used to delete the profile.
_PROFILE_NOTE = "A browser profile left by an older version is not touched."


def cmd_logout(args):
    """Sign out: clear the saved user token. Leaves any developer token in place."""
    if kept := _forget("music_user_token", "harvested_token"):
        print(f"Error: couldn't clear {', '.join(kept)}. Unlock the keychain and try again.")
        return 1
    print(f"Signed out: the saved user token is cleared. {_PROFILE_NOTE}")
    return 0


# Typed in full: a "y" out of habit must not delete a signing key.
_FULL_RESET_PHRASE = "delete all applemusic-mcp data"


def _full_reset() -> int:
    """Delete every state directory, after checking them and asking on the terminal.

    Returns:
        0 when everything is gone, 1 when nothing was deleted, 2 when the reset
        started and could not finish.
    """
    from . import browser, destructive, full_reset
    from .auth import keychain_delete

    def refuse(reason: str) -> int:
        destructive.log_refusal()
        print(f"Nothing was deleted: {reason}.")
        return 1

    if not full_reset.is_supported():
        return refuse(
            "reset --all is not available on this platform; delete the directories by hand"
        )
    if not (_is_terminal(sys.stdin) and _is_terminal(sys.stdout)):
        return refuse("reset --all needs a person at a terminal")

    started = False
    try:
        wanted = full_reset.snapshot()  # read once: the environment cannot change it later
        with full_reset.checked_targets(wanted) as targets:
            print("This deletes these directories and everything in them:")
            for target in targets:
                print(f"  {target.path}")
            print("Your sign-ins, the browser session, the cache, exports, snapshots and activity")
            print("log are lost, and so is every .p8 key in there. Apple lets you download a key")
            print("only once. This cannot be undone.")
            answer = input(f"Type '{_FULL_RESET_PHRASE}' to go on: ")
            if answer != _FULL_RESET_PHRASE:
                return refuse("not confirmed")
            full_reset.recheck(wanted, targets)

            started = True
            # Only the engine: clear_session would look the profile up again by its path.
            browser._engine.shutdown()
            # The keychain belongs to the sign-ins, so it goes only with their directory.
            if any(target.role == "config" for target in targets):
                for key in full_reset.SECRET_KEYS:
                    if not keychain_delete(key):
                        raise full_reset.IncompleteReset(f"the keychain still holds {key}")
            for target in targets:
                full_reset.remove(target)
    except full_reset.UnsafeTarget as exc:
        return refuse(str(exc))
    except (EOFError, KeyboardInterrupt):
        print()
        if not started:
            return refuse("not confirmed")
        print("The reset was interrupted and is incomplete. Check the directories by hand.")
        return 2
    except Exception as exc:
        if not started:
            return refuse(f"the check failed ({type(exc).__name__})")
        reason = str(exc) if isinstance(exc, full_reset.IncompleteReset) else type(exc).__name__
        print(f"The reset is incomplete: {reason}. Some data was already deleted.")
        print("Nothing is retried. Check the directories listed above by hand.")
        return 2

    print("Full reset complete — all applemusic-mcp state removed (including your .p8).")
    print("Run `applemusic-mcp login` to start fresh.")
    return 0


def _is_terminal(stream: Optional[TextIO]) -> bool:
    try:
        return stream is not None and stream.isatty()
    except ValueError:  # closed
        return False


def cmd_reset(args):
    """Wipe ALL credentials (developer token, config.json, user/web tokens). The
    .p8 key file is left in place — unless --all, a full uninstall that deletes
    the whole state directories, the key included (see ``full_reset``)."""
    full = getattr(args, "all", False)
    if full and args.force:
        return _full_reset()
    if not args.force:
        if full:
            print("--all is a FULL UNINSTALL: it deletes every applemusic-mcp state directory —")
            print("credentials AND your .p8 key, the browser profile, and the cache/exports:")
            for d in paths.all_state_dirs():
                print(f"  {d}")
            print("It asks you to type a sentence first. If one of them was not created by this")
            print("version, or holds anything else, nothing is deleted.")
        else:
            print("This removes the developer token, config.json and the user/web tokens (your")
            print(".p8 key file is kept). " + _PROFILE_NOTE)
        print("Re-run with --force to proceed.")
        return 1

    if kept := _forget("developer_token", "music_user_token", "harvested_token"):
        print(f"Error: couldn't clear {', '.join(kept)}. Unlock the keychain and try again.")
        return 1

    paths.Folder(get_config_dir()).unlink("config.json")
    print("Reset complete. Set up a developer token again with `applemusic-mcp login --dev`.")
    print(_PROFILE_NOTE)
    return 0


def cmd_status(args):
    """Show what a server started with these settings may reach, and why not more.

    Reads the settings and the stored files only: no request, no app, no prompt."""
    print("Apple Music MCP status")
    print("=" * 40)
    print(f"Config: {redaction.display_path(paths.config_dir())}")
    try:
        print(access_report.report(capabilities.current(), "your terminal"))
    except ValueError as e:
        # The settings of this shell; the report is still useful to find the mistake.
        print(f"Permission level: invalid ({e})")
        print("A server with these settings does not start, so every route is disabled.")
        return 0
    print()
    print("Each MCP client sets its own level with `serve --level` and has its own macOS")
    print("permissions: ask it for config(action='status').")
    return 0


def cmd_serve(args):
    """Start the MCP server at the permission level the client config asked for."""
    try:
        # Before the server module is imported, which registers the tools.
        capabilities.freeze(
            getattr(args, "level", None), allow_ui=bool(getattr(args, "allow_ui", False))
        )
    except ValueError as e:
        print(f"applemusic-mcp: {e}", file=sys.stderr)
        sys.exit(2)
    from .server import main

    main()


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="MCP server for Apple Music")
    sub = parser.add_subparsers(dest="command", help="Commands")

    serve = sub.add_parser("serve", help="Run the MCP server (your client calls this)")
    serve.add_argument(
        "--level",
        help="What the server may reach: music (Music.app only, no network) or api "
        "(+ Apple's official music services). Unset: music. The old names web and "
        "full mean api.",
    )
    # Still parsed, so that an old client config gets the reason and not a usage error.
    serve.add_argument("--allow-ui", action="store_true", help=argparse.SUPPRESS)

    login = sub.add_parser("login", help="Set up an Apple Developer token (--dev)")
    login.add_argument("--dev", action="store_true", help="Apple Developer token flow (.p8)")
    login.add_argument(
        "--safari",
        action="store_true",
        help=argparse.SUPPRESS,  # disabled: answered with the reason
    )
    login.add_argument(
        "--chrome",
        action="store_true",
        help=argparse.SUPPRESS,  # disabled: answered with the reason
    )
    login.add_argument("--team-id", dest="team_id", help="Apple Developer Team ID (with --dev)")
    login.add_argument("--key-id", dest="key_id", help="MusicKit Key ID (with --dev)")
    login.add_argument(
        "--key-path", dest="key_path", help="The .p8 key, in the config folder (with --dev)"
    )
    login.add_argument("--days", type=int, default=180, help="Token validity in days (max 180)")
    login.add_argument("--port", type=int, default=8765, help=argparse.SUPPRESS)

    # `signin` stays as a hidden alias for the heavily-documented old name.
    signin = sub.add_parser("signin")
    signin.add_argument("--dev", action="store_true")
    signin.add_argument("--team-id", dest="team_id")
    signin.add_argument("--key-id", dest="key_id")
    signin.add_argument("--key-path", dest="key_path")
    signin.add_argument("--days", type=int, default=180)
    signin.add_argument("--port", type=int, default=8765)

    sub.add_parser("logout", help="Forget the saved user token")
    sub.add_parser("status", help="Show what the server may reach")
    reset = sub.add_parser("reset", help="Wipe all credentials (keeps your .p8 key file)")
    reset.add_argument("--force", action="store_true", help="Confirm the wipe")
    reset.add_argument(
        "--all",
        action="store_true",
        dest="all",
        help="Full uninstall: delete the state directories (incl. .p8, browser profile, cache)",
    )

    args = parser.parse_args()

    if args.command == "reset" and args.all and args.force:
        # Before ``pin``, which makes a folder private: the full reset must see the
        # folders as they are. It reads their paths once and checks them itself.
        sys.exit(cmd_reset(args))

    try:
        paths.pin()  # one answer to "which folders" for the whole run
    except paths.PathRefused as e:
        if args.command == "status":  # it exists to explain a problem like this one
            print(f"Storage folders: invalid ({e})\nA server with these settings does not start.")
            sys.exit(0)
        print(f"applemusic-mcp: {e}", file=sys.stderr)
        sys.exit(2)

    if args.command in ("login", "signin"):
        sys.exit(cmd_login(args))
    elif args.command == "logout":
        sys.exit(cmd_logout(args))
    elif args.command == "status":
        sys.exit(cmd_status(args))
    elif args.command == "reset":
        sys.exit(cmd_reset(args))
    elif args.command == "serve":
        cmd_serve(args)
    else:
        parser.print_help()
        sys.exit(0)


if __name__ == "__main__":
    main()
