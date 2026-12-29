"""The guides, compared with the program they describe.

A guide that offers an option which is gone, or leaves out one that exists, is as wrong as
a bug, and nobody notices it by running the program. So the reference tables, the commands,
the links and the examples are read from the guides here and compared with the source.

Each check is a plain function from the texts to a list of problems. That way the last test
can give it an altered copy of the texts, in memory, and show that the check still notices.
Nothing here starts the server, opens the keychain or uses the network.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import inspect
import json
import re
import shlex
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from applemusic_mcp import auth, capabilities, cli, credential_store, policy, server

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "applemusic_mcp"

README = "README.md"
CONFIGURATION = "docs/configuration.md"
LOCAL_INSTALL = "docs/local-install.md"
SIGN_IN = "docs/sign-in.md"
USAGE = "docs/usage.md"
SKILL = "SKILL.md"
SKILL_COPY = "plugin/skills/apple-music/SKILL.md"
EXAMPLE = "config.example.json"

# What a user of this fork follows. The history in CHANGELOG.md, the decisions in docs/adr
# and the plugin's own page describe other versions too, so only their links are checked.
GUIDES = (
    README,
    "SECURITY.md",
    "RELEASING.md",
    SKILL,
    SKILL_COPY,
    "docs/fork.md",
    LOCAL_INSTALL,
    CONFIGURATION,
    SIGN_IN,
    USAGE,
    "docs/logging-policy.md",
)

FORK = "https://github.com/istefox/applemusic-mcp-secure"
UPSTREAM = "https://github.com/epheterson/applemusic-mcp"
LAUNCHER = "/Users/YOU/Library/Application Support/applemusic-mcp-secure/applemusic-mcp-secure"

Docs = dict[str, str]
Check = Callable[[Docs], list[str]]


def _load_docs() -> Docs:
    """Read every Markdown page of the repository, the license and the example."""
    pages = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md"), *(ROOT / "plugin").rglob("*.md")]
    names = {p.relative_to(ROOT).as_posix() for p in pages} | {"LICENSE", EXAMPLE}
    # docs/plans is private working material: Git ignores it, so CI never has it.
    return {
        name: (ROOT / name).read_text(encoding="utf-8")
        for name in sorted(names)
        if not name.startswith("docs/plans/")
    }


# -- reading Markdown ---------------------------------------------------------

_FENCE = re.compile(r"^( *)```(\w*)\n(.*?)^\1```$", re.M | re.S)


def _blocks(text: str, *languages: str) -> list[str]:
    return [body for _, language, body in _FENCE.findall(text) if language in languages]


def _spans(text: str) -> list[str]:
    """Return the inline code of a page."""
    return re.findall(r"(?<!`)`([^`\n]+)`(?!`)", _FENCE.sub("", text))


def _section(text: str, heading: str) -> str:
    """Return what stands under a heading, up to the next one of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    found = re.search(
        rf"^{re.escape(heading)}$\n(.*?)(?=^#{{1,{level}}} |\Z)", _FENCE.sub("", text), re.M | re.S
    )
    return found.group(1) if found else ""


def _table(text: str, *header: str) -> list[list[str]]:
    """Return the rows of the first table with exactly this header."""
    lines = text.splitlines()
    wanted = "| " + " | ".join(header) + " |"
    if wanted not in lines:
        return []
    rows = []
    for line in lines[lines.index(wanted) + 2 :]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
    return rows


def _codes(cell: str) -> list[str]:
    """Return the names in backticks in a cell, or one empty name when it has none."""
    return re.findall(r"`([^`]+)`", cell) or [""]


def _difference(what: str, documented: Iterable[Any], real: Iterable[Any]) -> list[str]:
    listed = list(documented)
    written, actual = set(listed), set(real)
    return [
        *(f"{what}: {item} is documented twice" for item in written if listed.count(item) > 1),
        *(f"{what}: {item} is documented and does not exist" for item in written - actual),
        *(f"{what}: {item} exists and is not documented" for item in actual - written),
    ]


# -- reading the program ------------------------------------------------------


class _Captured(Exception):
    """Carries a finished parser out of the function that built it."""

    def __init__(self, parser: argparse.ArgumentParser) -> None:
        super().__init__()
        self.parser = parser


def _parser(main: Callable[[], object]) -> argparse.ArgumentParser:
    """Return the parser that ``main`` builds, without letting it run a command."""

    def stop(self: argparse.ArgumentParser, *_: object, **__: object) -> None:
        raise _Captured(self)

    with patch.object(argparse.ArgumentParser, "parse_known_args", stop):
        with pytest.raises(_Captured) as caught:
            main()
    return caught.value.parser


def _installer() -> ModuleType:
    """Load scripts/install_local.py, which is not part of the package."""
    if "install_local" in sys.modules:
        return sys.modules["install_local"]
    spec = importlib.util.spec_from_file_location(
        "install_local", ROOT / "scripts" / "install_local.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["install_local"] = module  # its dataclasses look themselves up here
    spec.loader.exec_module(module)
    return module


def _launcher_parser() -> argparse.ArgumentParser:
    return _parser(cli.main)


def _installer_parser() -> argparse.ArgumentParser:
    return _parser(lambda: _installer().main([]))


def _commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError("the parser has no commands")


def _arguments(parser: argparse.ArgumentParser) -> list[str]:
    """Return the arguments of a command, hidden ones included, or one empty name."""
    names = [
        name
        for action in parser._actions
        if not isinstance(action, argparse._HelpAction)
        for name in (action.option_strings or [action.dest])
    ]
    return names or [""]


def _environment() -> tuple[set[str], set[str]]:
    """Return the variables that the package reads, and the lookups by a name that varies.

    The second set makes a new kind of lookup visible: its names would be missing here.
    """
    names: set[str] = set()
    varying: set[str] = set()
    for path in SOURCE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(r"APPLEMUSIC_[A-Z_]+", node.value):
                    names.add(node.value)
            key: ast.expr | None = None
            if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
                key = node.slice
            elif isinstance(node, ast.Call) and node.args:
                if ast.unparse(node.func) in ("os.environ.get", "os.getenv", "os.environ.pop"):
                    key = node.args[0]
            if isinstance(key, ast.Constant):
                names.add(str(key.value))
            elif key is not None:
                varying.add(ast.unparse(key))
            # The keychain code refuses a few variables that belong to other programs.
            if isinstance(node, ast.FunctionDef) and node.name == "_check_environment":
                for part in ast.walk(node):
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        if re.fullmatch(r"[A-Z]+(_[A-Z]+)+_", part.value):
                            names.add(part.value + "*")
                        elif re.fullmatch(r"[A-Z]+(_[A-Z]+)*", part.value):
                            names.add(part.value)
    return names, varying


def _preferences() -> dict[str, object]:
    """Return the preferences that are read, with the value each has when it is not set."""
    tree = ast.parse(inspect.getsource(auth.get_user_preferences))
    names = [
        ast.literal_eval(node.args[0])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "prefs.get"
    ]
    with patch.object(auth, "load_config", dict):
        defaults = auth.get_user_preferences()
    # The older name of auto_add has no row of its own in the result.
    return {name: defaults.get(name, defaults["auto_add"]) for name in names}


def _offered(tool: str, level: str) -> list[str]:
    """Return the actions a client can use on a Mac."""
    return policy.available_actions(tool, capabilities.resolve(level), True)


# -- checks -------------------------------------------------------------------


def check_command_lines(docs: Docs) -> list[str]:
    """Both command-line tables list exactly the arguments that exist."""
    problems = []
    for heading, parser in (
        ("## Command line", _launcher_parser()),
        ("## Installer script", _installer_parser()),
    ):
        rows = _table(
            _section(docs[CONFIGURATION], heading), "Command", "Argument or option", "Use"
        )
        documented = [
            (command, argument)
            for row in rows
            for command in _codes(row[0])
            for argument in _codes(row[1])
        ]
        real = [(n, a) for n, command in _commands(parser).items() for a in _arguments(command)]
        problems += _difference(heading, documented, real)
    return problems


def check_environment(docs: Docs) -> list[str]:
    """The table of variables lists exactly those that the package looks at."""
    rows = _table(
        _section(docs[CONFIGURATION], "## Environment variables"), "Variable", "Status", "Effect"
    )
    names, varying = _environment()
    known = {"name", "variable", "ENV_LEVEL", "ENV_UI", "ENV_USER_TOKEN"}
    known |= {"LOCK_FD_VARIABLE", "NAMES_ENV"}
    return [
        *_difference("environment", (n for row in rows for n in _codes(row[0])), names),
        *(f"environment: a new lookup by {name!r} needs a look" for name in varying - known),
    ]


def check_preferences(docs: Docs) -> list[str]:
    """The table of preferences and the example file match what is read."""
    rows = _table(
        _section(docs[CONFIGURATION], "## Preferences"), "Preference", "Default", "Status"
    )
    real = _preferences()
    documented = [(_codes(row[0])[0], _codes(row[1])[0]) for row in rows]
    problems = _difference("preferences", documented, [(n, json.dumps(v)) for n, v in real.items()])

    example = json.loads(docs[EXAMPLE])
    if set(example) != {"preferences"}:
        problems.append(f"{EXAMPLE} holds more than preferences: {sorted(example)}")
    for name, value in example.get("preferences", {}).items():
        if name not in real:
            problems.append(f"{EXAMPLE} sets {name}, which is not read")
        elif value != real[name]:
            problems.append(f"{EXAMPLE} changes the default of {name}")
    return problems


def check_tools(docs: Docs) -> list[str]:
    """The reference has every tool that is offered, with its reads and its parameters."""
    problems = []
    reference = _section(docs[USAGE], "## Tool reference")
    offered = [tool for tool in policy.TOOLS if _offered(tool, "api")]
    problems += _difference("tools", re.findall(r"^### `(\w+)`$", reference, re.M), offered)
    for tool in offered:
        section = _section(reference, f"### `{tool}`")

        actions = _table(section, "Action", "Also written", "At `music`", "What it reads")
        aliases = {
            name: rule.alias_of for name, rule in policy.TOOLS[tool].items() if rule.alias_of
        }
        problems += _difference(
            f"{tool} actions",
            [(_codes(r[0])[0], tuple(sorted(_codes(r[1]))), r[2]) for r in actions],
            [
                (
                    name,
                    tuple(sorted(a for a, of in aliases.items() if of == name)) or ("",),
                    "yes" if name in _offered(tool, "music") else "no",
                )
                for name in _offered(tool, "api")
            ],
        )

        parameters = _table(section, "Parameter", "Default", "Use")
        # The SDK builds what the client sees from this signature.
        signature = inspect.signature(server._registered_tools[tool][0])
        problems += _difference(
            f"{tool} parameters",
            [(_codes(row[0])[0], _codes(row[1])[0]) for row in parameters],
            [(name, json.dumps(p.default)) for name, p in signature.parameters.items()],
        )
        for row in parameters:
            if _codes(row[0])[0] in policy.EFFECT_PARAMETERS and "refused" not in row[2].lower():
                problems.append(f"{tool}: {row[0]} has an effect and is not described as refused")
    return problems


# How each command in a runnable block is proven: by a test, or only by following the
# guide on a clean Mac, which QA does.
WALKTHROUGH = "followed by hand on a clean Mac"
PROOFS = {
    "git clone": WALKTHROUGH,
    "git switch": WALKTHROUGH,
    "git remote": WALKTHROUGH,
    "git fetch": WALKTHROUGH,
    "git log": WALKTHROUGH,
    "git diff": WALKTHROUGH,
    "cd": WALKTHROUGH,
    "installer stage": (
        "test_local_install.py::test_stage_downloads_only_what_is_missing_and_keeps_nothing_wrong"
    ),
    "installer install": "test_local_install.py::test_a_first_installation_is_complete_and_private",
    "installer verify": "test_local_install.py::test_verify_finds_every_change",
    "installer update": "test_local_install.py::test_another_python_takes_over_only_through_update",
    "installer build": "test_local_install.py::test_build_runs_from_the_command_line",
    "security find-generic-password": WALKTHROUGH,
    "launcher serve": "test_level_exposure.py::test_config_info_reports_level",
    "launcher status": "test_cli_cov.py::test_status_without_credentials",
    "launcher import-key": "test_cli_cov.py::test_import_key_from_a_file",
    "launcher logout": "test_cli_cov.py::test_logout_keeps_the_key",
    "launcher reset": (
        "test_reset_ownership.py::test_reset_deletes_its_directories_and_nothing_else"
    ),
    "launcher migrate-legacy": "test_legacy.py::test_ac1_the_command_shows_what_was_found",
}


def _lines(text: str) -> Iterator[tuple[str, bool]]:
    """Yield each command of a page, and whether it stands in a block to be run."""
    for block in _blocks(text, "bash", "sh", "shell", "zsh", "console"):
        for line in block.replace("\\\n", " ").splitlines():
            if line.strip() and not line.strip().startswith("#"):
                yield line.strip(), True
    for span in _spans(text):
        if re.match(r"applemusic-mcp-secure \S|python3 -I scripts/|git \w", span):
            yield span, False


def _split(line: str) -> tuple[str, list[str]]:
    """Return the program a line runs and its arguments."""
    words = shlex.split(line, comments=True)
    while words and re.fullmatch(r"[A-Z_]+=\S*", words[0]):
        words = words[1:]  # a setting for this one command
    if words[:3] == ["python3", "-I", "scripts/install_local.py"]:
        return "installer", words[3:]
    if words and words[0].rsplit("/", 1)[-1] == "applemusic-mcp-secure":
        return "launcher", words[1:]
    return (words[0], words[1:]) if words else ("", [])


def check_commands(docs: Docs) -> list[str]:
    """Every command is one that exists, takes these arguments, and has a proof."""
    parsers = {"launcher": _launcher_parser(), "installer": _installer_parser()}
    problems = []
    used: set[str] = set()
    looked_up: set[tuple[str, ...]] = set()
    for page in GUIDES:
        for line, runnable in _lines(docs[page]):
            program, words = _split(line)
            if program in parsers:
                exact = {
                    option
                    for command in _commands(parsers[program]).values()
                    for option in command._option_string_actions
                }
                # argparse also takes the start of an option, which a guide should not use.
                wrong = [w for w in words if w.startswith("--") and w not in exact]
                try:
                    _, rest = parsers[program].parse_known_args(words)
                except SystemExit:
                    # A command named without the arguments it needs is a name, not a recipe.
                    if runnable or len(words) > 1 or words[0] not in _commands(parsers[program]):
                        problems.append(f"{page}: the program does not accept: {line}")
                    continue
                if wrong or rest:
                    problems.append(f"{page}: unknown arguments in: {line}")
            elif program == "git" and words[0] == "clone" and words[1] != f"{FORK}.git":
                problems.append(f"{page}: clones something else than the fork: {line}")
            if not runnable:
                continue
            if program == "security":
                # Looking for a misspelled item finds nothing, which reads like "deleted".
                looked_up.add(tuple(words))
            name = program if program == "cd" else f"{program} {words[0] if words else ''}"
            used.add(name)
            if name not in PROOFS:
                problems.append(f"{page}: nothing proves: {line}")
    items = {
        ("find-generic-password", "-s", credential_store.SERVICE, "-a", account)
        for account in (credential_store.PRIVATE_KEY, credential_store.USER_TOKEN)
    }
    if looked_up != items:
        problems.append(f"the guides look for other keychain items: {sorted(looked_up ^ items)}")
    problems += [f"no guide has the proven command {name}" for name in PROOFS.keys() - used]
    for proof in set(PROOFS.values()) - {WALKTHROUGH}:
        module, test = proof.split("::")
        if f"def {test}(" not in (ROOT / "tests" / module).read_text(encoding="utf-8"):
            problems.append(f"the test {proof} does not exist")
    return problems


def check_tool_calls(docs: Docs) -> list[str]:
    """Every example call is a read that the recommended level lets through."""
    names = "|".join(policy.TOOLS)
    level = capabilities.resolve("api")
    problems = []
    for page in GUIDES:
        for call in re.findall(rf"\b(?:{names})\([^()\n]*\)", docs[page]):
            try:
                node = ast.parse(call, mode="eval").body
                assert isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                tool = node.func.id
                given = {str(k.arg): ast.literal_eval(k.value) for k in node.keywords}
                bound = inspect.signature(server._registered_tools[tool][0]).bind(**given)
                bound.apply_defaults()
                checked = policy.authorize(tool, bound.arguments)
                # Tier 1 is a stored developer key, the most that this version can use.
                policy.check_routes(tool, checked, level, music_app=True, tier=lambda: 1)
            except (SyntaxError, ValueError, TypeError, RuntimeError) as error:
                problems.append(f"{page}: {call}: {error}")
    return problems


def _anchors(text: str) -> set[str]:
    """Return the fragments that GitHub makes from the headings of a page."""
    found: set[str] = set()
    for heading in re.findall(r"^#{1,6} (.+)$", _FENCE.sub("", text), re.M):
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        number, unique = 0, slug
        while unique in found:
            number += 1
            unique = f"{slug}-{number}"
        found.add(unique)
    return found


def check_links(docs: Docs) -> list[str]:
    """Every link inside the repository leads somewhere, also those in the program."""
    links = []
    for page, text in docs.items():
        for target in re.findall(r"\]\(([^)\s]+)\)", _FENCE.sub("", text)):
            if target.startswith(f"{FORK}/blob/main/"):
                links.append((page, target.removeprefix(f"{FORK}/blob/main/")))
            elif not re.match(r"[a-z]+:", target):
                path, _, fragment = target.partition("#")
                full = (ROOT / page).parent.joinpath(path).resolve() if path else ROOT / page
                if not full.is_relative_to(ROOT):
                    links.append((page, target))
                    continue
                links.append((page, f"{full.relative_to(ROOT).as_posix()}#{fragment}"))
    for file in (*SOURCE.rglob("*.py"), *(ROOT / "scripts").iterdir()):
        if file.suffix in (".py", ".sh"):
            text = file.read_text(encoding="utf-8")
            links += [(file.name, t) for t in re.findall(r"docs/[\w/-]+\.md(?:#[\w-]+)?", text)]
    problems = []
    for origin, target in links:
        path, _, fragment = target.partition("#")
        if path not in docs and not (ROOT / path).exists():
            problems.append(f"{origin}: {target} does not exist")
        elif fragment and fragment not in _anchors(docs.get(path, "")):
            problems.append(f"{origin}: {target} has no such heading")
    return problems


_OTHER_WAYS_TO_INSTALL = re.compile(
    r"\buvx\b|\bpipx?3? install\b|\buv (?:tool|pip) install\b|\bpipx\b|\bnpx\b|\bbrew install\b"
    r"|\bclaude mcp add\b|/plugin (?:install|marketplace)|-m applemusic_mcp\b"
)


def check_only_this_fork_is_installed(docs: Docs) -> list[str]:
    """No guide shows another way to install or register a server."""
    problems = [
        f"{page}: {found}"
        for page in GUIDES
        for found in _OTHER_WAYS_TO_INSTALL.findall(docs[page])
    ]
    for page in (README, "docs/fork.md"):
        if "local-install.md" not in docs[page]:
            problems.append(f"{page} does not lead to the installation guide")
    return problems


_SECRET = re.compile(
    r"eyJ[\w-]{8,}|BEGIN [A-Z ]*PRIVATE KEY|\b\w*(?:TOKEN|SECRET|PASSWORD)\w*=[^\s`]"
)


def check_examples_are_safe(docs: Docs) -> list[str]:
    """The client settings are the recommended ones, and no example shows a credential."""
    problems = []
    wanted = {"command": LAUNCHER, "args": ["serve", "--level", "api"]}
    clients = 0
    for page in GUIDES:
        problems += [f"{page}: looks like a credential" for _ in _SECRET.findall(docs[page])]
        for block in _blocks(docs[page], "json"):
            value = json.loads(block)
            if "mcpServers" not in value:
                continue
            clients += 1
            if value != {"mcpServers": {"Apple Music": wanted}}:
                problems.append(f"{page}: other client settings than the recommended ones")
    if _SECRET.search(docs[EXAMPLE]):
        problems.append(f"{EXAMPLE}: looks like a credential")
    if not clients:
        problems.append("no guide shows the client settings")
    return problems


def check_skill_and_credit(docs: Docs) -> list[str]:
    """Both copies of the skill are equal, and the authors and the license are named."""
    problems = []
    if docs[SKILL] != docs[SKILL_COPY]:
        problems.append("the two copies of SKILL.md differ")
    if not re.match(r"---\nname: apple-music\n", docs[SKILL]):
        problems.append("SKILL.md has lost its name")
    for page, words in (
        ("LICENSE", "MIT License"),
        ("LICENSE", "Copyright (c) 2024 Eric Pheterson"),
        (README, "MIT"),
        (README, "Eric Pheterson"),
        (README, f"({UPSTREAM})"),
    ):
        if words not in docs[page]:
            problems.append(f"{page} no longer says {words!r}")
    return problems


def check_keychain_refusals(docs: Docs) -> list[str]:
    """The credentials guide says that no dialog comes, and how to get past a refusal."""
    section = _section(docs[SIGN_IN], "## Keychain dialogs and refusals")
    key = credential_store.PRIVATE_KEY
    shown = [message for message, _ in _table(section, "Message in the terminal", "What to do")]
    # Compared with the real messages, because the reader looks for what the terminal shows.
    real = [
        # The error puts its own name first. The guide quotes only the sentence.
        str(error).removeprefix(f"{type(error).__name__}: ").split(".")[0]
        for error in (
            credential_store._locked(),
            credential_store._denied(key),
            credential_store._delete_refused(key),
        )
    ]
    problems = _difference("keychain messages", [cell.strip('"') for cell in shown], real)
    for words in (
        "Don't expect a Keychain dialog",
        "choose Deny",
        "local-install.md#go-to-another-version",
        "local-install.md#if-an-update-stops-halfway",
        "local-install.md#remove-it",
        "applemusic-mcp-secure reset",
        "applemusic-mcp-secure import-key",
        *(f"`{account}`" for account in credential_store.KINDS),
    ):
        if words not in section:
            problems.append(f"{SIGN_IN}: the section on refusals does not say {words!r}")
    return problems


def check_what_is_sent(docs: Docs) -> list[str]:
    """The README keeps apart what Apple gets and what the assistant's provider gets."""
    section = _section(docs[README], "## Choose how much it can reach")
    rows = _table(section, "`--level`", "It can reach", "What the server itself sends to Apple")
    sent = {_codes(row[0])[0]: row[2] for row in rows}
    problems = _difference("levels in the README", sent, ("api", "music"))
    if "developer token" not in sent.get("api", ""):
        problems.append(f"{README}: the authorization of the official catalog is not named")
    if sent.get("music") != "Nothing":
        problems.append(f"{README}: level music sends nothing to Apple")
    if "provider is a separate destination, at both levels" not in section:
        problems.append(f"{README}: the assistant's provider is not named for both levels")
    return problems


def check_archive_option(docs: Docs) -> list[str]:
    """Both places that explain ``verify --archive`` say that it needs an installation."""
    rows = _table(
        _section(docs[CONFIGURATION], "## Installer script"), "Command", "Argument or option", "Use"
    )
    uses = [row[2] for row in rows if _codes(row[1]) == ["--archive"]]
    guide = _section(docs[LOCAL_INSTALL], "## Check an archive")
    return [
        f"{page}: --archive is not described with {words!r}"
        for page, text, wanted in (
            (
                CONFIGURATION,
                " ".join(uses),
                ("in addition to the installation", "fails if nothing is installed"),
            ),
            (LOCAL_INSTALL, guide, ("then the installation", "fails if nothing is installed")),
        )
        for words in wanted
        if words not in text
    ]


def check_key_file_path(docs: Docs) -> list[str]:
    """Every ``import-key`` recipe gives a full path in quotes, or reads standard input.

    scripts/launch-local.sh changes to a folder of its own, so a file name alone, which
    works when the module is started by hand, is not found by the installed command.
    """
    problems = []
    for page in GUIDES:
        shown = 0
        for line, _ in _lines(docs[page]):
            program, words = _split(line)
            if program != "launcher" or words[0] != "import-key" or len(words) == 1:
                continue
            shown += 1
            path = words[1]
            # The quotes count too: a folder name may hold a space.
            if path != "-" and not (path.startswith("/") and f'"{path}"' in line):
                problems.append(f"{page}: not a full path in quotes: {line}")
        if page in (README, SIGN_IN, LOCAL_INSTALL) and not shown:
            problems.append(f"{page} does not show how to import the key")
    rows = _table(
        _section(docs[CONFIGURATION], "## Command line"), "Command", "Argument or option", "Use"
    )
    uses = [row[2] for row in rows if row[:2] == ["`import-key`", "`path`"]]
    if not any("full path" in use for use in uses):
        problems.append(f"{CONFIGURATION}: import-key is not said to need a full path")
    return problems


def check_removal(docs: Docs) -> list[str]:
    """The removal steps tell the ends of ``reset --all`` apart and always check the keychain.

    Without the config folder the keychain is left alone, with exit code 0 if another
    folder was deleted and 1 if there was none. Neither shows that the credentials are gone.
    """
    # Not _section, which leaves out the blocks: two of the commands are in one.
    guide = docs[LOCAL_INSTALL].partition("\n## Remove it\n")[2].partition("\n## ")[0]
    source = "".join(
        (ROOT / "src" / "applemusic_mcp" / name).read_text(encoding="utf-8")
        for name in ("cli.py", "full_reset.py")
    )
    problems = []
    # The words of the program, so that a reader finds on the page what the screen says.
    for message, code in (
        ("Full reset complete", ""),
        ("The reset did not include the keychain", ", exit code 0"),
        ("none of the directories exists", ", exit code 1"),
    ):
        if message not in source:
            problems.append(f"the program no longer says {message!r}")
        if f'"{message}"{code}' not in guide:
            problems.append(f"{LOCAL_INSTALL}: the end {message!r}{code} is not explained")
    # In this order: look at both items, delete what is left, delete the folder made by that.
    position = 0
    for words in (
        "In every case, also after exit code 1, check both keychain items",
        "-a musickit-private-key",
        "-a music-user-token",
        "If one is still there, run `applemusic-mcp-secure reset`",
        "then repeat step 2",
    ):
        found = guide.find(words, position)
        if found < 0:
            problems.append(f"{LOCAL_INSTALL}: missing or out of order: {words!r}")
        else:
            position = found
    return problems


CHECKS: tuple[Check, ...] = (
    check_command_lines,
    check_environment,
    check_preferences,
    check_tools,
    check_commands,
    check_tool_calls,
    check_links,
    check_only_this_fork_is_installed,
    check_examples_are_safe,
    check_skill_and_credit,
    check_keychain_refusals,
    check_what_is_sent,
    check_archive_option,
    check_key_file_path,
    check_removal,
)


@pytest.mark.parametrize("check", CHECKS, ids=lambda check: check.__name__)
def test_the_guides_match_the_program(check: Check) -> None:
    assert check(_load_docs()) == []


@pytest.mark.parametrize(
    "check,page,old,new",
    [
        (check_command_lines, CONFIGURATION, "| `serve` | `--level` |", "| `serve` | `--lvl` |"),
        (check_command_lines, CONFIGURATION, "| `verify` | `--archive` |", "| `verify` | `--x` |"),
        (check_environment, CONFIGURATION, "| `APPLEMUSIC_LEVEL` |", "| `APPLEMUSIC_LVL` |"),
        (check_preferences, CONFIGURATION, "| `clean_only` | `false` |", "| `clean_only` | `1` |"),
        (check_preferences, EXAMPLE, '"clean_only"', '"team_id"'),
        (check_tools, USAGE, "| `max_tracks` | `0` |", "| `max_tracks` | `5` |"),
        (check_tools, USAGE, "| `genres` |", "| `styles` |"),
        (check_tools, USAGE, "Refused", "Accepted"),
        (check_commands, LOCAL_INSTALL, " verify --commit", " verify --hash"),
        (check_commands, LOCAL_INSTALL, "istefox/applemusic-mcp-secure.git", "other/project.git"),
        (check_commands, LOCAL_INSTALL, "-a music-user-token", "-a user-token"),
        (check_tool_calls, USAGE, 'action="genres"', 'action="styles"'),
        (check_tool_calls, USAGE, 'action="now_playing"', 'action="play"'),
        (check_links, LOCAL_INSTALL, "## Remove it", "## Delete it"),
        (check_links, README, "docs/usage.md", "docs/use.md"),
        (check_only_this_fork_is_installed, README, "## License", "`uvx applemusic-mcp`"),
        (check_examples_are_safe, README, '"args": [', '"env": {}, "args": ['),
        (check_examples_are_safe, LOCAL_INSTALL, '"api"', '"music"'),
        (check_examples_are_safe, README, "## License", "MUSIC_TOKEN=abc"),
        (check_skill_and_credit, SKILL_COPY, "version:", "Version:"),
        (check_skill_and_credit, README, "Eric Pheterson", "the author"),
        (check_keychain_refusals, SIGN_IN, "macOS refused access to", "macOS blocked"),
        (check_keychain_refusals, SIGN_IN, "choose Deny", "choose Allow"),
        (check_keychain_refusals, SIGN_IN, "#go-to-another-version", ""),
        (check_what_is_sent, README, "a developer token as authorization", "a header"),
        (check_what_is_sent, README, "sends to Apple |", "sends |"),
        (check_what_is_sent, README, "destination, at both levels", "destination"),
        (check_archive_option, CONFIGURATION, "in addition to the", "instead of the"),
        (check_archive_option, LOCAL_INSTALL, "fails if nothing is installed", "still works"),
        (check_key_file_path, README, '"/Users/YOU/Downloads/AuthKey', '"AuthKey'),
        (check_key_file_path, SIGN_IN, '"/Users/YOU/Downloads/AuthKey', '"~/Downloads/AuthKey'),
        (
            check_key_file_path,
            LOCAL_INSTALL,
            '"/Users/YOU/Downloads/AuthKey_ABC123.p8"',
            "/Users/YOU/Downloads/AuthKey_ABC123.p8",
        ),
        (check_key_file_path, CONFIGURATION, "The full path of the", "The"),
        (check_removal, LOCAL_INSTALL, 'exists", exit code 1', 'exists", exit code 0'),
        (check_removal, LOCAL_INSTALL, "In every case, also after exit code 1, check", "Check"),
        (check_removal, LOCAL_INSTALL, "-a music-user-token", "-a musickit-private-key"),
        (check_removal, LOCAL_INSTALL, "then repeat step 2", "then stop"),
    ],
)
def test_each_check_notices_a_mistake(check: Check, page: str, old: str, new: str) -> None:
    """Alter one page in memory: a check that finds nothing then would prove nothing."""
    docs = _load_docs()
    assert old in docs[page]
    before = check(docs)
    docs[page] = docs[page].replace(old, new)
    assert set(check(docs)) - set(before)


@pytest.mark.skipif(sys.platform == "win32", reason="the installer is for macOS")
@pytest.mark.parametrize(
    "content,message",
    [(b"right", "Nothing is installed here"), (b"wrong", "is not the archive of this commit")],
)
def test_an_archive_is_never_verified_alone(tmp_path: Path, content: bytes, message: str) -> None:
    """What check_archive_option expects the guides to say is what the installer does.

    That a right archive passes next to an installation is shown in test_local_install.py.
    """
    installer = _installer()
    archive = tmp_path / "a.zip"
    archive.write_bytes(content)
    installation = installer.Installation(tmp_path / "nothing-here")
    # Only the archive is looked at before the installation is found to be missing.
    release = SimpleNamespace(archive=b"right")
    with pytest.raises(installer.InstallError) as caught:
        installer.verify(installation, release, archive)
    assert message in str(caught.value)
