"""Command-line interface for the Apple Music MCP server.

    applemusic-mcp-secure serve              run the MCP server (your client calls this)
    applemusic-mcp-secure import-key FILE    store your MusicKit private key in the keychain
    applemusic-mcp-secure login              sign in, for your own library (not available yet)
    applemusic-mcp-secure logout             remove the sign-in (switch accounts)
    applemusic-mcp-secure status             show what the server may reach
    applemusic-mcp-secure reset              remove every stored credential and config.json
    applemusic-mcp-secure migrate-legacy     find credentials left in files by an earlier version

Only this command line saves or deletes credentials. The server just reads them.
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn, Optional, TextIO

from . import access_report, auth, capabilities, legacy, paths, provenance, redaction, sign_in
from .auth import get_config_dir
from .credential_store import KINDS, PRIVATE_KEY, USER_TOKEN, StoreError, get_store

_LABELS = {PRIVATE_KEY: "MusicKit private key", USER_TOKEN: "Music User Token"}

# Deleting an item here does not make it invalid: only Apple can do that.
_REVOKE = {
    PRIVATE_KEY: "The private key: Apple Developer account, Keys, select the key, Revoke.",
    USER_TOKEN: f"The sign-in: {sign_in.REVOKE}",
}
_RUNNING_SERVER = (
    "A server that is already running can use its current developer token for up to one hour. "
    "Restart it to stop that now."
)

_MAX_KEY_BYTES = 65_536  # a .p8 file is a few hundred bytes


def cmd_import_key(args: argparse.Namespace) -> int:
    """Check a MusicKit private key and store it in the login keychain."""
    from_stdin = args.path == "-"
    if from_stdin and sys.stdin.isatty():
        # Typed here, the key would stay visible in the terminal.
        print("Error: with `-`, pipe the key in. Otherwise pass the path of the .p8 file.")
        return 1
    if from_stdin and not (args.team_id and args.key_id):
        print("Error: with `-`, --team-id and --key-id are both required.")
        return 1

    try:
        if from_stdin:
            data = sys.stdin.buffer.read(_MAX_KEY_BYTES + 1)
        else:
            with open(Path(args.path).expanduser(), "rb") as f:
                data = f.read(_MAX_KEY_BYTES + 1)
    except OSError as e:
        print(f"Error: the key file cannot be read ({redaction.safe_text(e.strerror)}).")
        return 1
    if len(data) > _MAX_KEY_BYTES:
        print("Error: this file is too large to be a MusicKit private key.")
        return 1

    team_id = args.team_id or input("  Team ID: ")
    key_id = args.key_id or input("  Key ID: ")
    try:
        # Bytes that are not text cannot be a key: the check on the key says so.
        auth.import_private_key(data.decode("ascii", "replace"), team_id, key_id)
        # A new key means a new developer token too: prove that one can be made.
        auth.get_developer_token()
    except (StoreError, ValueError) as e:
        print(f"Error: {redaction.safe_text(e)}")
        return 1

    print("Private key stored in the login keychain.")
    if from_stdin:
        print("If a copy of the key is still on disk, delete it by hand.")
    else:
        print(f"The original file is still on disk: {args.path}")
        print("Delete it by hand and empty the Trash.")
    print("Think of copies in backups and synced folders too.")
    print("Use a key made only for this tool, with only the media service enabled.")
    print("If it replaces another key, revoke the old one in your Apple Developer account.")
    if sign_in.AVAILABLE:
        print("Next, for your own library: applemusic-mcp-secure login")
    return 0


@redaction.operation()
def cmd_login(args: argparse.Namespace) -> int:
    """Sign in through a page served by this process, and store the user token."""
    for name, instead in (
        ("safari", "`applemusic-mcp-secure login`"),
        ("chrome", "`applemusic-mcp-secure login`"),
        ("dev", "`applemusic-mcp-secure import-key`, then `applemusic-mcp-secure login`"),
    ):
        if getattr(args, name, False):
            print(f"Error: --{name} is not available in this version. It is replaced by {instead}.")
            return 1
    if args.port is not None:
        print("Error: --port is not available in this version. The page uses a random free port.")
        return 1
    if not sign_in.AVAILABLE:  # before anything else: no keychain, no token, no port
        print("Error: signing in is not available in this version yet.")
        print("Everything that does not need your own Apple Music library keeps working.")
        return 1
    try:
        sign_in.run()
    except (StoreError, ValueError, OSError) as e:
        print(f"Error: {redaction.safe_text(e)}")
        return 1
    return 0


def _delete_items(kinds: tuple[str, ...]) -> tuple[list[str], bool]:
    """Try every item, whatever happens to the others.

    Returns:
        The kinds that were deleted, and whether nothing is left.
    """
    deleted, clean = [], True
    for kind in kinds:
        try:
            if get_store().delete(kind):
                deleted.append(kind)
                print(f"{_LABELS[kind]}: deleted")
            else:
                print(f"{_LABELS[kind]}: none stored")
        except StoreError as e:
            clean = False
            print(f"{_LABELS[kind]}: NOT deleted. {redaction.safe_text(e)}")
    auth.forget_developer_token()
    return deleted, clean


def _print_revocation(kinds: list[str]) -> None:
    if not kinds:
        return
    print("\nDeleted here is not revoked with Apple. To revoke:")
    for kind in kinds:
        print(f"  - {_REVOKE[kind]}")
    print(_RUNNING_SERVER)


# Printed by logout and plain reset, which used to delete the profile.
_PROFILE_NOTE = "A browser profile left by an older version is not touched."


def cmd_logout(args: argparse.Namespace) -> int:
    """Remove the Music User Token. The private key stays."""
    deleted, clean = _delete_items((USER_TOKEN,))
    _print_revocation(deleted)
    if clean:
        print(f"\nSigned out. {_PROFILE_NOTE}")
    return 0 if clean else 1


def _confirmed(args: argparse.Namespace) -> bool:
    if args.force:
        return True
    if not sys.stdin.isatty():
        print("Nothing was changed. Re-run with --force to proceed.")
        return False
    if input("Type yes to proceed: ").strip().lower() == "yes":
        return True
    print("Nothing was changed.")
    return False


# Typed in full: a "y" out of habit must not delete a signing key.
_FULL_RESET_PHRASE = "delete all applemusic-mcp-secure data"


_KEYCHAIN_KEPT = (
    "The configuration directory does not exist, so the keychain is not read or changed. A\n"
    "private key or a sign-in stored there stays. To delete them: `applemusic-mcp-secure reset`,\n"
    "which asks first."
)


def _delete_all_items() -> None:
    """Delete both keychain items for ``reset --all``, before any directory.

    Raises:
        IncompleteReset: An item is still there. The directories must stay, so that
            the same command can be repeated.
    """
    from . import full_reset

    deleted: list[str] = []
    for kind in KINDS:
        done, clean = _delete_items((kind,))
        deleted += done
        if not clean:
            _print_revocation(deleted)
            raise full_reset.IncompleteReset(f"the {_LABELS[kind]} is still in the keychain")
    # Now, not at the end: what follows can still fail, and these are already gone.
    _print_revocation(deleted)


def _full_reset() -> int:
    """Delete every state directory, after checking them and asking on the terminal.

    Returns:
        0 when everything is gone, 1 when nothing was deleted, 2 when the reset
        started and could not finish.
    """
    from . import browser, destructive, full_reset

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
            print("The settings, the browser session, the cache, exports, snapshots and activity")
            print("log are lost, and so is every .p8 key in there. Apple lets you download a key")
            print("only once. This cannot be undone.")
            # The keychain items go only with the directory that shows, with its marker,
            # that this reset is about the installation they belong to.
            with_keychain = any(target.role == "config" for target in targets)
            if with_keychain:
                print("It also deletes the MusicKit private key and the Music User Token from the")
                print("keychain. That may be the ONLY copy of the private key.")
            else:
                print(_KEYCHAIN_KEPT)
            answer = input(f"Type '{_FULL_RESET_PHRASE}' to go on: ")
            if answer != _FULL_RESET_PHRASE:
                return refuse("not confirmed")
            full_reset.recheck(wanted, targets)

            started = True
            # Only the engine: clear_session would look the profile up again by its path.
            browser._engine.shutdown()
            if with_keychain:
                _delete_all_items()
            for target in targets:
                full_reset.remove(target)
    except full_reset.NoTargets as exc:
        code = refuse(str(exc))
        print(_KEYCHAIN_KEPT)
        return code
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

    if with_keychain:
        print("\nFull reset complete: all applemusic-mcp-secure state is removed.")
    else:
        print("The directories are deleted. The reset did not include the keychain.")
        print(_KEYCHAIN_KEPT)
    return 0


def _is_terminal(stream: Optional[TextIO]) -> bool:
    try:
        return stream is not None and stream.isatty()
    except ValueError:  # closed
        return False


def cmd_reset(args: argparse.Namespace) -> int:
    """Remove every stored credential and config.json, after confirmation.

    With ``--all`` it is a full uninstall that also removes every state directory.
    That one needs ``--force`` and, besides, a phrase typed at a terminal."""
    full = getattr(args, "all", False)
    if full and args.force:
        return _full_reset()
    if full:
        print("--all is a FULL UNINSTALL: it deletes every applemusic-mcp-secure directory, with")
        print("any .p8 key in there, and the credentials in the keychain:")
        for d in paths.all_state_dirs():
            print(f"  {d}")
        print("If one of them was not created by this version, or holds anything else, nothing is")
        print("deleted. Without the configuration directory, the keychain is left alone.")
        print(
            "Nothing was changed. Re-run with --force to proceed. It asks you to type a sentence."
        )
        return 1

    print("This deletes the MusicKit private key and the Music User Token from the keychain.")
    print("If you deleted the .p8 file, this may be the ONLY copy of the private key.")
    print(f"It also deletes config.json, with your preferences. {_PROFILE_NOTE}")
    if not _confirmed(args):
        return 1

    deleted, clean = _delete_items(KINDS)
    _print_revocation(deleted)
    if not clean:
        print("\nReset INCOMPLETE: see the items above that were not deleted. config.json stays.")
        return 1
    paths.Folder(get_config_dir()).unlink("config.json")
    print("\nReset complete.")
    return 0


# What is true for each kind after its file is gone. None of it can be done from here.
_LEGACY_REVOKE = {
    legacy.DEVELOPER: (
        "It works until it expires. To stop it sooner, revoke the key that signed it in your\n"
        "    Apple Developer account. First replace that key wherever else it is used."
    ),
    legacy.USER: (
        "Music app, profile button, Privacy & Access, Apps with Access: remove the app there.\n"
        "    If it is not listed, there is no known way to end this one alone."
    ),
    legacy.HARVESTED: "It works until it expires. There is no known way to end it sooner.",
    legacy.SESSION: "The session may stay valid with Apple. There is no known way to end it alone.",
}
_LEGACY_WORD = "remove"


def _legacy_store_check() -> None:
    get_store().check_ready()


def cmd_migrate_legacy(args: argparse.Namespace) -> int:
    """Show credentials that were left in files and, with ``--apply``, offer to remove them.

    Every text here is fixed: what is in the files, how the folders are called and what
    an error says are never printed.

    Returns:
        0 when it did all that was asked, 1 when something could not be judged or
        removed, 2 when there is no person at a terminal.
    """
    if not (_is_terminal(sys.stdin) and _is_terminal(sys.stdout)):
        print("migrate-legacy needs a person at a terminal. Nothing was read.", file=sys.stderr)
        return 2
    if not legacy.is_supported():
        print("migrate-legacy is not available on this system. Check the files by hand.")
        return 1
    try:
        found = legacy.inspect(legacy.roots())
        _print_legacy(found)
        if not args.apply:
            print("\nNothing was changed.")
            if found.residues:
                print(f"To choose what to remove: {legacy.COMMAND} --apply")
            return 1 if found.problems else 0
        complete = _remove_legacy(found)
    except (EOFError, KeyboardInterrupt):
        print("\nStopped. What was not reported as removed may still be there.")
        print(f"To see what is left: {legacy.COMMAND}")
        return 1
    except Exception:  # noqa: BLE001 - its text may hold a path or a token
        print("\nStopped by an unexpected error. What was not reported as removed may still")
        print(f"be there. To see what is left: {legacy.COMMAND}")
        return 1
    return 0 if complete and not found.problems else 1


def _print_legacy(found: legacy.Inventory) -> None:
    if not found.residues:
        print("No credentials that can be recognised were found in the old files.")
    else:
        print("Credentials left in files:")
        for item in found.residues:
            print(f"  - {item.kind}: {item.place}")
            if item.blocked:
                print(f"    It can't be removed here: {item.blocked}.")
        print("They can't be moved to the keychain. This program does not use them any more.")
    if found.problems:
        print("\nNot judged, so check these by hand:")
        for problem in found.problems:
            print(f"  - {problem.kind}: {problem.place}")
            print(f"    Reason: {problem.why}.")
    print("\nPrivate key files (.p8) are never listed or removed.")


def _remove_legacy(found: legacy.Inventory) -> bool:
    """Ask about every credential, and remove file by file what was confirmed.

    Returns:
        Whether everything that a person wanted removed is gone.
    """
    complete = not any(item.blocked for item in found.residues)
    removed: list[str] = []
    for group in legacy.by_file([item for item in found.residues if not item.blocked]):
        # All the answers about one file first: it is changed once, or not at all.
        chosen = [item for item in group if _wants_removal(item)]
        if not chosen:
            continue
        try:
            legacy.remove(chosen, _legacy_store_check)
        except legacy.Refused as why:
            complete = False
            print(f"  NOT removed: {why}.")
            if isinstance(why, legacy.NotReady):
                print("  Unlock the login keychain, check it with")
                print("  `applemusic-mcp-secure status`, then try again.")
                break
            continue
        for item in chosen:
            print(f"  Removed: {item.kind}, {item.place}")
            removed.append(item.kind)
    _print_legacy_revocation(removed)
    return complete


def _wants_removal(item: legacy.Residue) -> bool:
    print(f"\n{item.kind}: {item.place}")
    if item.is_session:
        print("  This removes every cookie of the browser profile made for this program, for")
        print("  all sites. Your own browser is not touched. First close that browser window")
        print("  and turn the network off, and keep both so until the end.")
    elif item.in_settings:
        print("  Only this field is removed. Your other settings stay.")
    answer = input(f"  Type {_LEGACY_WORD} to remove it, or press Enter to leave it: ")
    if answer == _LEGACY_WORD:
        return True
    print("  Left as it is.")
    return False


def _print_legacy_revocation(kinds: list[str]) -> None:
    if not kinds:
        print("\nNothing was removed.")
        return
    print("\nRemoved here is not revoked with Apple:")
    for kind in dict.fromkeys(kinds):
        if kind in _LEGACY_REVOKE:
            print(f"  - {kind}: {_LEGACY_REVOKE[kind]}")
    print("Copies can remain in Time Machine, other backups and synced folders, and on the disk.")
    print("To set up this version: applemusic-mcp-secure import-key")


def _legacy_usage(message: str) -> NoReturn:
    # The usual text quotes the argument, which can be a token pasted by mistake.
    print(f"usage: {legacy.COMMAND} [--apply]", file=sys.stderr)
    sys.exit(2)


def cmd_status(args):
    """Show what a server started with these settings may reach, and why not more.

    Reads the settings and, if the level can use a credential, the login keychain:
    no request, no app, no prompt."""
    print("Apple Music MCP status")
    print("=" * 40)
    running = provenance.current()
    print(f"Version: {running.version}")
    print(f"Commit: {running.commit or 'unknown (not an installed copy)'}")
    print(f"Config: {redaction.display_path(paths.config_dir())}")
    try:
        print(access_report.report(capabilities.current(), "your terminal"))
    except ValueError as e:
        # The settings of this shell; the report is still useful to find the mistake.
        print(f"Permission level: invalid ({redaction.safe_text(e)})")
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
        print(f"applemusic-mcp-secure: {e}", file=sys.stderr)
        sys.exit(2)
    from .server import main

    if not getattr(args, "allow_writes", False):
        main()
        return
    # Imported only here: a read-only server never loads the code of the approvals.
    from . import confirm_dialog

    main(write_mode=confirm_dialog.production_parts)


def _run(command: Callable[[argparse.Namespace], int], args: argparse.Namespace) -> int:
    """Run one command, and report an unexpected error without its traceback.

    Not for ``serve``: a credential is known for as long as this runs, and a server
    must forget it after each tool call.

    Args:
        command: The function of the command.
        args: Its arguments.

    Returns:
        The exit code.
    """
    with auth.developer_token_lifetime(), redaction.operation():
        try:
            return command(args)
        except KeyboardInterrupt:
            code, text = 130, "Stopped."
        except Exception as e:  # noqa: BLE001 - its text, or that of its cause, may hold a token
            code, text = 1, f"Error: unexpected {type(e).__name__}: {redaction.safe_text(e)}"
    print(text, file=sys.stderr)
    return code


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="applemusic-mcp-secure", description="MCP server for Apple Music"
    )
    sub = parser.add_subparsers(dest="command", help="Commands")

    serve = sub.add_parser(
        "serve",
        help="Run the MCP server (your client calls this)",
        allow_abbrev=False,  # the option below has to be written in full
    )
    serve.add_argument(
        "--level",
        help="What the server may reach: music (Music.app only, no network) or api "
        "(+ Apple's official music services). Unset: music. The old names web and "
        "full mean api.",
    )
    serve.add_argument(
        "--allow-writes",
        action="store_true",
        help="Start in write mode, where a window on this Mac asks you to approve each change "
        "(macOS, level music only). Unset: read-only. This version has no change to offer yet.",
    )
    # Still parsed, so that an old client config gets the reason and not a usage error.
    serve.add_argument("--allow-ui", action="store_true", help=argparse.SUPPRESS)

    import_key = sub.add_parser(
        "import-key", help="Store your MusicKit private key (.p8) in the login keychain"
    )
    import_key.add_argument("path", help="Path of the .p8 file, or - to read standard input")
    import_key.add_argument("--team-id", dest="team_id", help="Apple Developer Team ID")
    import_key.add_argument("--key-id", dest="key_id", help="MusicKit Key ID")

    login = sub.add_parser("login", help="Sign in, for your own library (not available yet)")
    # `signin` stays as a hidden alias for the heavily-documented old name.
    for command in (login, sub.add_parser("signin")):
        # Still parsed, so that old instructions get an answer that says what to do.
        for old in ("--dev", "--safari", "--chrome"):
            command.add_argument(old, action="store_true", help=argparse.SUPPRESS)
        command.add_argument("--port", help=argparse.SUPPRESS)

    sub.add_parser("logout", help="Remove the sign-in (switch accounts)")
    sub.add_parser("status", help="Show what the server may reach")
    reset = sub.add_parser("reset", help="Remove every stored credential, private key included")
    reset.add_argument(
        "--force",
        action="store_true",
        help="Do not ask for confirmation. With --all: required, and it still asks",
    )
    reset.add_argument(
        "--all",
        action="store_true",
        dest="all",
        help="Full uninstall: delete the state directories too (config, browser profile, cache)",
    )

    migrate = sub.add_parser(
        "migrate-legacy",
        help="Find credentials left in files by an earlier version, and remove them if you say so",
        description="Find credentials that an earlier version or the original project left in "
        "files. Nothing is changed and nothing is moved to the keychain. It needs a terminal.",
        epilog="Exit code: 0 done, 1 something could not be judged or removed, 2 wrong use or no "
        "terminal.",
        allow_abbrev=False,
    )
    migrate.add_argument(
        "--apply",
        action="store_true",
        help="Ask about each one, and remove it only if you type the word. The default is to "
        "leave it",
    )
    migrate.error = _legacy_usage  # type: ignore[method-assign]

    args, unknown = parser.parse_known_args()
    if unknown:
        if args.command == "migrate-legacy":
            _legacy_usage("")
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")

    try:
        # Before anything that could touch a credential: an update may be moving them.
        provenance.hold()
    except provenance.InstallationError as e:
        print(f"applemusic-mcp-secure: {e}", file=sys.stderr)
        sys.exit(2)

    if args.command == "migrate-legacy":
        # Before ``pin``, which creates the folders of this version and makes them private.
        # Not through ``_run``, which prints the text of an unexpected error.
        sys.exit(cmd_migrate_legacy(args))

    if args.command == "reset" and args.all and args.force:
        # Before ``pin``, which makes a folder private: the full reset must see the
        # folders as they are. It reads their paths once and checks them itself.
        sys.exit(_run(cmd_reset, args))

    try:
        if args.command == "reset" and not args.all:
            paths.refuse_upstream_config()  # before ``pin``, which can change its mode
        paths.pin()  # one answer to "which folders" for the whole run
    except paths.PathRefused as e:
        if args.command == "status":  # it exists to explain a problem like this one
            print(f"Storage folders: invalid ({e})\nA server with these settings does not start.")
            sys.exit(0)
        print(f"applemusic-mcp-secure: {e}", file=sys.stderr)
        sys.exit(2)

    if args.command == "import-key":
        sys.exit(_run(cmd_import_key, args))
    elif args.command in ("login", "signin"):
        sys.exit(_run(cmd_login, args))
    elif args.command == "logout":
        sys.exit(_run(cmd_logout, args))
    elif args.command == "status":
        sys.exit(_run(cmd_status, args))
    elif args.command == "reset":
        sys.exit(_run(cmd_reset, args))
    elif args.command == "serve":
        cmd_serve(args)
    else:
        parser.print_help()
        sys.exit(0)


if __name__ == "__main__":
    main()
