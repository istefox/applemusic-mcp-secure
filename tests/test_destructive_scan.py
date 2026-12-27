"""Static check: code that deletes in Apple Music begins with the guard.

It reads the source and finds AppleScript ``delete`` commands and HTTP DELETE
requests, also through an alias. It does not follow a command that is put
together at run time from separate words, and it does not look at local files:
``test_destructive.py`` covers those by hand.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).parents[1] / "src" / "applemusic_mcp"

# A line of a script that starts with the command, or has it after "then" or "try".
_COMMAND = re.compile(r"^[ \t]*(?:(?:if\b.*\bthen|else|try)[ \t]+)?delete[ \t]+\S", re.M | re.I)
_SCRIPT = re.compile(r"\btell\b|\bend (?:tell|try|repeat|if)\b|\bset \w+ to\b|\n", re.I)

# Reviewed lines that match and delete nothing in Apple Music.
HARMLESS = {("musickit_js.py", "delete q.__shuffle")}  # JavaScript: a property of an object

# The one deletion of a credential. The store refuses it to a client (test_destructive.py
# proves that), and the command line, which may delete, has no guard to begin with.
CREDENTIALS = {("cli.py", "get_store().delete")}

_TRY = (ast.Try, *([ast.TryStar] if sys.version_info >= (3, 11) else []))
_BROAD = {"Exception", "BaseException", "RuntimeError", "DestructiveOperationDenied"}


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(part) or "X" for part in node.values)
    return None


def _is_deny(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and ast.unparse(node) == "destructive.deny()"


def _begins_with_guard(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = function.body
    if ast.get_docstring(function, clean=False) is not None:
        body = body[1:]
    return bool(body) and _is_deny(body[0])


def _deletes(node: ast.AST, file: str) -> bool:
    """Whether this one node is a delete command or the means to send one."""
    if isinstance(node, ast.Attribute):
        # requests.delete, session.delete, called or not
        return node.attr == "delete" and (file, ast.unparse(node)) not in CREDENTIALS
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func).rpartition(".")[2]
        words = [_text(a) for a in (*node.args, *(k.value for k in node.keywords))]
        if name in ("getattr", "attrgetter", "methodcaller") and "delete" in words:
            return True
        # requests sends "delete" as DELETE. As a plain word it can mean anything.
        return any(k.arg == "method" and _is_method(k.value) for k in node.keywords) or (
            name in ("request", "Request") and any(_is_method(a) for a in node.args)
        )
    text = _text(node)
    if text == "DELETE":  # an argument, a constant, a value of a dictionary
        return True
    if text is None or not _SCRIPT.search(text):
        return False
    lines = [m.group().strip() for m in _COMMAND.finditer(text)]
    full = [line.strip() for line in text.splitlines() if _COMMAND.match(line)]
    return bool(lines) and not all(
        any(file == name and line.startswith(start) for name, start in HARMLESS) for line in full
    )


def _is_method(node: ast.AST) -> bool:
    return (_text(node) or "").upper() == "DELETE"


def _swallows(handler: ast.ExceptHandler) -> bool:
    caught = (
        {"BaseException"}
        if handler.type is None
        else {
            ast.unparse(t).rpartition(".")[2]
            for t in (handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type])
        }
    )
    return bool(caught & _BROAD)


def _reraises(handler: ast.ExceptHandler) -> bool:
    return len(handler.body) == 1 and ast.unparse(handler.body[0]) == "raise"


def scan(source: str, file: str = "specimen.py") -> list[str]:
    """Return one line for every unguarded delete and every guard that can be swallowed."""
    problems: list[str] = []

    def visit(node: ast.AST, guarded: bool, docstring: ast.AST | None) -> None:
        """``guarded``: the function that runs this node, and no other, begins with the guard."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            first = node.body[0] if node.body else None
            docstring = first.value if isinstance(first, ast.Expr) and _text(first.value) else None
        if node is docstring:
            return
        if isinstance(node, _TRY) and any(_is_deny(n) for b in node.body for n in ast.walk(b)):
            for handler in node.handlers:
                if _swallows(handler):
                    if not _reraises(handler):
                        problems.append(f"{file}:{handler.lineno} can swallow a refusal")
                    break  # the first handler that matches is the one that runs
        if _deletes(node, file):
            if not guarded:
                problems.append(f"{file}:{node.lineno} deletes without a guard")
            if isinstance(node, ast.JoinedStr):
                return  # its parts were read as one text
        # The body of a function runs later, on its own: a guard around the definition
        # says nothing about it. Decorators and defaults run where the definition stands.
        body: list[ast.AST] = []
        inside = guarded
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body, inside = list(node.body), _begins_with_guard(node)
        elif isinstance(node, ast.Lambda):
            body, inside = [node.body], False
        for child in ast.iter_child_nodes(node):
            visit(child, inside if child in body else guarded, docstring)

    visit(ast.parse(source), False, None)
    return problems


def _sites(source: str, file: str) -> int:
    return sum(_deletes(node, file) for node in ast.walk(ast.parse(source)))


def test_the_package_has_no_unguarded_delete() -> None:
    problems: list[str] = []
    sites = 0
    for path in sorted(PACKAGE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        problems += scan(source, path.name)
        sites += _sites(source, path.name)
    assert problems == []
    assert sites >= 12  # the scan did see the known ones


GUARDED = '''
def remove(name):
    """delete x"""
    destructive.deny()
    try:
        return run("tell application \\"Music\\"\\n    delete x\\nend tell")
    except Exception:
        return None
'''


@pytest.mark.parametrize(
    "source",
    [
        GUARDED,
        "def f(on):\n    destructive.deny()\n"
        "    send = requests.post if on else requests.delete\n",
        'def f():\n    """Say how to\n    delete a list."""\n'
        '    return "You can delete it by hand."\n',
        "def f():\n    try:\n        destructive.deny()\n    except destructive."
        "DestructiveOperationDenied:\n        raise\n    except Exception:\n        pass\n",
        "def f():\n    keyring.delete_password('a', 'b')\n",
        "def f():\n    destructive.deny()\n    requests.request(method='DELETE', url='u')\n",
        "def f():\n    def g():\n        destructive.deny()\n        requests.delete('u')\n"
        "    return g\n",
        "def f():\n    destructive.deny()\n    def g(send=requests.delete):\n        return send\n",
        "def f():\n    requests.request(method='POST', url='u')\n    log(action='delete')\n",
    ],
    ids=[
        "guarded",
        "guarded alias",
        "prose",
        "raised again",
        "keychain",
        "guarded named arguments",
        "guarded inner function",
        "default of an inner function",
        "other method",
    ],
)
def test_the_scan_accepts(source: str) -> None:
    assert scan(source) == []


@pytest.mark.parametrize(
    "file,call,accepted",
    [
        ("cli.py", "get_store().delete(kind)", True),
        ("server.py", "get_store().delete(kind)", False),
        ("cli.py", "requests.delete(kind)", False),
        ("cli.py", "store.delete(kind)", False),
    ],
)
def test_the_scan_excepts_one_deletion_in_one_file(file: str, call: str, accepted: bool) -> None:
    assert (scan(f"def f(kind):\n    {call}\n", file) == []) is accepted


@pytest.mark.parametrize(
    "source",
    [
        GUARDED.replace("    destructive.deny()\n", ""),
        GUARDED.replace("    destructive.deny()\n", "    check(name)\n    destructive.deny()\n"),
        GUARDED.replace("    destructive.deny()\n", "    if name:\n        destructive.deny()\n"),
        "def f():\n    try:\n        destructive.deny()\n        requests.delete('u')\n"
        "    except Exception:\n        pass\n",
        "def f():\n    try:\n        destructive.deny()\n    except:\n        pass\n",
        "def f():\n    try:\n        destructive.deny()\n"
        "    except (KeyError, RuntimeError) as e:\n        return str(e)\n",
        "def f(on):\n    send = requests.post if on else requests.delete\n    send('u')\n",
        "def f():\n    requests.request('DELETE', 'u')\n",
        "def f():\n    session.request(url='u', method='DELETE', *[1])\n",
        "def f():\n    getattr(requests, 'delete')('u')\n",
        "def f(n):\n    run(f'tell app\\n if x then delete {n}\\nend tell')\n",
        "SCRIPT = 'tell app\\n  delete every track\\nend tell'\n",
        "async def f():\n    client.delete('u')\n",
        "def f():\n    requests.request(method='DELETE', url='u')\n",
        "def f():\n    requests.request(method='delete', url='u')\n",
        "def f():\n    requests.request('delete', url='u')\n",
        "def f():\n    requests.request(**{'method': 'DELETE', 'url': 'u'})\n",
        "def f():\n    verb = 'DELETE'\n    requests.request(method=verb, url='u')\n",
        "def f():\n    run(script='tell app\\n  delete x\\nend tell')\n",
        "def f():\n    destructive.deny()\n    def g():\n        requests.delete('u')\n"
        "    return g\n",
        "def f():\n    destructive.deny()\n    return lambda: requests.delete('u')\n",
        "def f():\n    destructive.deny()\n    class A:\n        def g(self):\n"
        "            requests.request(method='DELETE', url='u')\n    return A\n",
        "def f():\n    def g():\n        destructive.deny()\n    requests.delete('u')\n",
        "def f(send=requests.delete):\n    destructive.deny()\n    send('u')\n",
    ],
    ids=[
        "missing",
        "late",
        "conditional",
        "inside a broad try",
        "swallowed by a bare except",
        "swallowed by its base class",
        "alias",
        "method name",
        "method keyword",
        "getattr",
        "inline command",
        "module constant",
        "async client",
        "named arguments",
        "small letters",
        "small letters by position",
        "dictionary",
        "variable",
        "named script",
        "inner function",
        "lambda",
        "method of an inner class",
        "guard only in an inner function",
        "default of a guarded function",
    ],
)
def test_the_scan_rejects(source: str) -> None:
    assert scan(source) != []
