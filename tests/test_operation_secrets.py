"""A credential is redacted while an operation uses it, and is not kept afterwards.

ADR 0001, section 6.2: the private key is dropped once a token is made, the user token
is read when a request needs it, and neither stays in global memory. The developer token
stays between requests, but only in the running server or command. An unexpected error
leaves a tool or a command as redacted text. Every value here is made up.
"""

import ast
import asyncio
import contextvars
import io
import logging
import sys
import textwrap
import traceback
import types
import uuid
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path
from types import FunctionType, ModuleType

import pytest
import requests
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import applemusic_mcp
from applemusic_mcp import amp_api, auth, cli, redaction, safe_output, server, sign_in

from .fake_keychain import FakeKeychain, signing_pem
from .served import answer as served_answer
from .served import is_constant, refusal, rows


@pytest.fixture
def token() -> str:
    """A user token without a shape that a pattern could recognise."""
    return f"MadeUp{uuid.uuid4().hex}"


@pytest.fixture
def stored(with_key, token):
    """A keychain with the private key and that token, saved outside any operation."""
    auth.save_user_token(token)
    return with_key


def _reachable() -> Iterator[str]:
    """Every string that the package's modules keep, except in the simulated keychain."""
    queue: list[object] = [
        vars(module)
        for name, module in list(sys.modules.items())
        if name.split(".")[0] == "applemusic_mcp"
    ]
    seen: set[int] = set()
    while queue:
        item = queue.pop()
        if id(item) in seen or isinstance(item, (FakeKeychain, ModuleType, type)):
            continue
        seen.add(id(item))
        if isinstance(item, bytes):
            yield item.decode("latin-1")
        elif isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            queue += [*item.keys(), *item.values()]
        elif isinstance(item, (list, tuple, set, frozenset)):
            queue += item
        elif isinstance(item, contextvars.ContextVar):
            queue.append(item.get(None))
        elif isinstance(item, FunctionType):
            queue += [item.__defaults__, *(c.cell_contents for c in item.__closure__ or ())]
        elif type(item).__module__.startswith("applemusic_mcp"):
            queue.append(getattr(item, "__dict__", None))


def _kept(value: str) -> bool:
    return any(value in text for text in _reachable())


def test_the_search_for_kept_values_finds_one(token, monkeypatch):
    # Control: without this, "not kept" below could mean "not looked for".
    assert not _kept(token)
    monkeypatch.setattr(redaction, "_left_behind", {"x": [token]}, raising=False)
    assert _kept(token)
    monkeypatch.undo()
    with redaction.operation():
        redaction.register_secret(token)
        assert _kept(token)
    assert not _kept(token)


# --- the operation ----------------------------------------------------------


def test_a_value_is_known_only_inside_the_operation(token):
    redaction.register_secret(token)
    assert redaction.redact_text(token) == token  # nowhere to keep it
    with redaction.operation():
        redaction.register_secret(token)
        assert redaction.redact_text(token) == redaction.REDACTED
    assert redaction.redact_text(token) == token


def test_an_inner_operation_leaves_its_values_to_the_outer_one(token):
    with redaction.operation():
        with pytest.raises(KeyError), redaction.operation():
            redaction.register_secret(token)
            raise KeyError("x")
        assert redaction.redact_text(token) == redaction.REDACTED
    assert not _kept(token)


def test_a_copied_context_does_not_keep_the_value(token):
    with redaction.operation():
        redaction.register_secret(token)
        copy = contextvars.copy_context()  # what a new task or a worker thread gets
        assert copy.run(redaction.redact_text, token) == redaction.REDACTED
    assert not copy[redaction._operation_secrets]


def test_operations_do_not_share_values(token):
    with redaction.operation():
        redaction.register_secret(token)
        other = contextvars.Context()
        assert other.run(redaction.redact_text, token) == token


# --- reads, saves and signatures --------------------------------------------


def test_the_private_key_and_its_tokens_are_never_registered(keychain):
    """Their shape is enough, so the key is dropped as soon as it was used."""
    with redaction.operation():
        auth.import_private_key(signing_pem(), "TEAM123456", "KEY1234567")
        made = [auth.get_developer_token(), auth.make_sign_in_token("http://127.0.0.1:1")]
        assert not redaction._operation_secrets.get()
        for value in [signing_pem(), repr(signing_pem()), *made]:
            assert redaction.REDACTED in redaction.redact_text(f"x {value} y")
            assert value not in redaction.redact_text(f"x {value} y")
    assert not _kept(signing_pem()) and not _kept(made[1])


@pytest.mark.parametrize("fails", [False, True], ids=["success", "error"])
@pytest.mark.parametrize("step", ["read", "save"])
def test_the_store_keeps_nothing(step, fails, stored, token):
    if fails:
        stored.fail["get" if step == "read" else "set"] = [-25293]
    try:
        with redaction.operation():
            auth.get_user_token() if step == "read" else auth.save_user_token(token)
    except auth.StoreError as error:
        assert fails and token not in str(error)
    else:
        assert not fails
    assert not _kept(token)


# --- a whole tool call and a whole command ----------------------------------


@pytest.fixture
def network(monkeypatch):
    """The last step before the network. Everything above it is the real code.

    It answers, or fails and quotes the token it was given, without any label."""

    def install(fails: bool) -> list[str]:
        sent: list[str] = []

        def send(self, request, **kwargs):
            value = request.headers.get("Music-User-Token", "")
            sent.append(value)
            if fails:
                raise requests.exceptions.ConnectionError(f"refused, sent {value}")
            response = requests.Response()
            response.status_code = 200
            response._content = b'{"data": []}'
            return response

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
        return sent

    return install


@pytest.fixture
def log():
    """What the loggers used here write."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    for logger in (auth.logger, server.log):
        logger.addHandler(handler)
    yield stream
    for logger in (auth.logger, server.log):
        logger.removeHandler(handler)


@pytest.mark.parametrize("fails", [False, True], ids=["success", "error"])
def test_a_tool_call_redacts_its_token_and_forgets_it(
    fails, stored, token, network, log, monkeypatch
):
    sent = network(fails)
    real = server._library_recently_played

    def and_logs(*args, **kwargs):
        answer = real(*args, **kwargs)
        auth.logger.warning("later in the same call: %s", token)
        return answer

    monkeypatch.setattr(server, "_library_recently_played", and_logs)
    client, answer = served_answer("library", action="recently_played")
    assert token in sent  # the token was read and used
    assert ("refused, sent [REDACTED]" in answer) is fails
    assert "refused, sent" not in client
    assert "later in the same call: [REDACTED]" in log.getvalue()
    assert token not in client + answer + log.getvalue()
    monkeypatch.undo()  # ``and_logs`` holds the token itself
    assert not _kept(token)


def test_a_tool_call_that_raises_forgets_its_token(stored, token, log, monkeypatch):
    def broken(*args, **kwargs):
        assert redaction.redact_text(auth.get_user_token()) == redaction.REDACTED
        raise KeyError("x")

    monkeypatch.setattr(server, "_library_recently_played", broken)
    with pytest.raises(server.ToolFailed) as caught:
        server._registered_tools["library"][0](action="recently_played")
    assert str(caught.value) == _CLIENT_READS
    assert "library failed: 'x'" in log.getvalue()
    assert not _kept(token)


# --- unexpected errors ------------------------------------------------------

# What the client reads when ``_breaks`` or its copy over stdio stops ``library``, with
# either SDK. The reason is only in the server's log.
_CLIENT_READS = safe_output.failure("upstream_error")


def _breaks(*args, **kwargs):
    """Fail as a library might: the error and its cause quote the token, unlabelled."""
    value = auth.get_user_token()
    try:
        raise LookupError(f"inner {value}")
    except LookupError as error:
        raise RuntimeError(f"outer {value} end") from error


def _all_text(error: BaseException) -> str:
    """The error, everything attached to it, and the traceback Python would print."""
    parts, seen = [], set()
    queue: list[BaseException | None] = [error]
    while queue:
        item = queue.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        parts += [str(item), repr(item), *traceback.format_exception(item)]
        queue += [item.__cause__, item.__context__]
    return "\n".join(parts)


def test_the_text_of_an_error_includes_its_causes(stored, token):
    """Control for the tests below."""
    with pytest.raises(RuntimeError) as caught:
        _breaks()
    text = _all_text(caught.value)
    assert f"inner {token}" in text and f"outer {token} end" in text


def test_an_unexpected_tool_error_reaches_the_client_redacted(stored, token, log, monkeypatch):
    monkeypatch.setattr(server, "_library_recently_played", _breaks)
    with pytest.raises(Exception) as caught:
        asyncio.run(server.mcp.call_tool("library", {"action": "recently_played"}))
    text = _all_text(caught.value)
    assert str(caught.value) == _CLIENT_READS
    assert token not in text + log.getvalue() and "inner" not in text
    assert "outer [REDACTED] end" in log.getvalue()
    failed = caught.value  # the package's own error, with nothing of the SDK's attached
    assert isinstance(failed, server.ToolFailed)
    assert failed.__cause__ is None and failed.__context__ is None
    assert not _kept(token)


def test_an_expected_tool_error_is_redacted_too(stored, token, monkeypatch):
    def refused(*args, **kwargs):
        raise amp_api.WebRouteUnavailable(f"refused {auth.get_user_token()} end")

    monkeypatch.setattr(server, "_library_recently_played", refused)
    assert refusal("library", action="recently_played") == "Error: refused [REDACTED] end"


# Runs first in the server process: no other program and no question to macOS about
# permissions. Either could open a dialog and leave the test waiting for a person.
_NO_REAL_MAC = """
import ctypes, os, subprocess

def real(what):
    os.write(2, f"REAL MAC: {what}".encode())
    os._exit(8)

class Library(ctypes.CDLL):
    def __init__(self, name, *args, **kwargs):
        if "CoreServices" in str(name) or "ApplicationServices" in str(name):
            real(name)
        super().__init__(name, *args, **kwargs)

class Program(subprocess.Popen):
    def __init__(self, args, *others, **kwargs):
        real(args)

ctypes.CDLL, subprocess.Popen = Library, Program
"""
_PERMISSIONS_GIVEN = """
from applemusic_mcp import macperms
macperms.automation = lambda bundle_id: macperms.ALLOWED
macperms.accessibility = lambda: True
macperms._start_hidden = lambda bundle_id: None
"""


def _over_stdio(
    replacement: str,
    calls: list[tuple[str, dict]],
    home: Path,
    permissions: str = _PERMISSIONS_GIVEN,
) -> tuple[list, str]:
    """Call the real server in its own process; return the answers and its stderr.

    ``replacement`` defines ``replaced``, which stands for the code of the listening
    history, a read that every level has. The fixtures don't reach that process, so there the
    real keychain ends the server at the first use, and the test fails. So does another
    program or a question about permissions, which ``permissions`` answers instead.

    The history needs macOS. The server is told that it has it, so the same path runs on
    every platform; ``replacement`` can say otherwise.
    """
    script = f"""{_NO_REAL_MAC}
from applemusic_mcp import auth, credential_store, redaction, safe_output, server

credential_store._macos_backend = lambda: os._exit(9)
{permissions}
server.APPLESCRIPT_AVAILABLE = True
{textwrap.dedent(replacement)}
server._library_history = replaced
server.main()
"""
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", script],
        env={
            "APPLEMUSIC_MCP_HOME": str(home),
            "PYTHONPATH": str(Path(cli.__file__).parents[1]),
        },
    )

    async def talk(errlog):
        async with (
            stdio_client(parameters, errlog=errlog) as streams,
            ClientSession(*streams) as session,
        ):
            await session.initialize()
            return [await session.call_tool(tool, sent) for tool, sent in calls]

    with open(home / "stderr.txt", "w+", encoding="utf-8") as errlog:
        try:
            answers = asyncio.run(asyncio.wait_for(talk(errlog), 60))
        except Exception as error:
            errlog.seek(0)
            raise AssertionError(f"the server stopped: {errlog.read()}") from error
        errlog.seek(0)
        return answers, errlog.read()


HISTORY = ("library", {"action": "snapshot", "query": "history"})


@pytest.mark.skipif(sys.platform != "darwin", reason="there is no permission to ask about")
def test_a_server_that_asks_macos_is_stopped(tmp_path):
    """Control: without the stand-ins the guard ends the server, at once."""
    with pytest.raises(AssertionError, match="REAL MAC: "):
        _over_stdio("replaced = None", [("playlist", {"action": "list"})], tmp_path, "")


def test_without_macos_the_history_is_refused_over_stdio(tmp_path):
    """The platform check answers, and the code behind it does not run."""
    elsewhere = """
        server.APPLESCRIPT_AVAILABLE = False

        def replaced(*args, **kwargs):
            real("the history")  # ends the server
        """
    answers, _ = _over_stdio(elsewhere, [HISTORY], tmp_path)
    # The stand-in would have ended the server, so the platform check is what answered.
    assert is_constant(answers[0].content[0].text, "unavailable")


def test_an_unexpected_tool_error_over_stdio(tmp_path):
    """What the client receives, and stderr."""
    broken = """
        TOKEN = "MadeUp" + "0123456789abcdef" * 2

        def replaced(*args, **kwargs):
            redaction.register_secret(TOKEN)  # what a read from the keychain does
            try:
                raise LookupError("inner " + TOKEN)
            except LookupError as error:
                raise RuntimeError("outer " + TOKEN + " end") from error
        """
    answers, written = _over_stdio(broken, [HISTORY], tmp_path)
    answer = answers[0].model_dump_json()
    assert answers[0].content[0].text == _CLIENT_READS
    assert "outer [REDACTED] end" in written
    assert '"isError":true' in answer or '"is_error":true' in answer
    assert "MadeUp" not in answer + written and "inner" not in answer + written


def test_tool_calls_over_stdio_share_the_developer_token_of_the_server(tmp_path):
    """The SDK runs each call in a task of its own: all must find the server's holder."""
    which = """
        def replaced(*args, **kwargs):
            holder = auth._developer_token.get()  # None outside a lifetime: an error
            holder.calls = getattr(holder, "calls", 0) + 1
            return safe_output.Typed("", [{"name": f"call {holder.calls}"}], more="no")
        """
    status = ("config", {"action": "status"})  # must not open the keychain either
    answers, _ = _over_stdio(which, [HISTORY, status, HISTORY], tmp_path)
    first, report, second = (rows(answer.content[0].text) for answer in answers)
    assert (first, second) == ([{"name": "call 1"}], [{"name": "call 2"}])
    assert report[0]["type"] == "access"


@pytest.mark.parametrize("command", ["status", "login", "logout", "reset"])
def test_an_unexpected_command_error_is_redacted(command, stored, token, monkeypatch, capsys):
    monkeypatch.setattr(cli, f"cmd_{command}", _breaks)
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", command])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    shown = capsys.readouterr()
    assert stopped.value.code == 1 and shown.out == ""
    assert shown.err == "Error: unexpected RuntimeError: outer [REDACTED] end\n"
    assert token not in _all_text(stopped.value) and not _kept(token)


def test_an_interrupted_command_shows_no_earlier_error(stored, token, monkeypatch, capsys):
    def interrupted(args):
        try:
            _breaks()
        except RuntimeError:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_status", interrupted)
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "status"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 130 and capsys.readouterr().err == "Stopped.\n"
    assert token not in _all_text(stopped.value)


@pytest.mark.parametrize("kind", [ValueError, OSError, RuntimeError])
def test_an_error_of_the_sign_in_is_redacted(kind, stored, token, monkeypatch, capsys):
    def broken():
        raise kind(f"refused {auth.get_user_token()} end")

    monkeypatch.setattr(sign_in, "AVAILABLE", True)
    monkeypatch.setattr(sign_in, "run", broken)
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "login"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    shown = capsys.readouterr()
    assert stopped.value.code == 1
    assert "refused [REDACTED] end" in shown.out + shown.err
    assert token not in shown.out + shown.err


# --- the developer token between requests -----------------------------------


@pytest.fixture
def unbound():
    """No running server or command, unlike in the other tests (see conftest)."""
    previous = auth._developer_token.set(None)
    yield
    auth._developer_token.reset(previous)


def test_a_developer_token_belongs_to_the_running_server(with_key, unbound):
    with auth.developer_token_lifetime():
        made = auth.get_developer_token()
        assert auth.get_developer_token() == made
        assert _kept(made)  # control: the search does find the holder
        assert contextvars.Context().run(_kept, made) is False  # not a module's
        copy = contextvars.copy_context()  # what a task or a worker thread gets
        assert copy.run(auth.get_developer_token) == made
    assert not _kept(made) and not copy.run(_kept, made)


def test_outside_a_server_or_a_command_no_developer_token_is_kept(with_key, unbound):
    first, second = auth.get_developer_token(), auth.get_developer_token()
    assert first != second and not _kept(first) and not _kept(second)
    assert auth.replace_refused_developer_token(first) is None


def test_two_lifetimes_share_no_developer_token(with_key, unbound):
    made = []
    for _ in range(2):
        with auth.developer_token_lifetime():
            made.append(auth.get_developer_token())
    assert made[0] != made[1]


def test_an_error_ends_the_lifetime(with_key, unbound):
    with pytest.raises(KeyError), auth.developer_token_lifetime():
        made = auth.get_developer_token()
        raise KeyError("x")
    assert not _kept(made) and auth._developer_token.get() is None


def test_the_running_server_reuses_renews_and_drops_it(stored, unbound, network, monkeypatch):
    """The real ``server.main`` and tool calls; only the transport is a stand-in."""
    network(False)
    sent: list[str] = []
    real = server.get_headers

    def headers():
        made = real()
        sent.append(made["Authorization"])
        return made

    monkeypatch.setattr(server, "get_headers", headers)
    now = auth.time.time()
    signed: list[str] = []
    sign = auth._sign_developer_token
    monkeypatch.setattr(
        auth, "_sign_developer_token", lambda *a: signed.append(sign(*a)) or signed[-1]
    )

    def call():
        asyncio.run(server.mcp.call_tool("library", {"action": "recently_played"}))

    def serve():
        call()
        call()
        assert len(signed) == 1
        assert redaction._operation_secrets.get() is None  # serving is not an operation
        monkeypatch.setattr(auth.time, "time", lambda: now + 3600 - 4 * 60)
        call()

    app = types.SimpleNamespace(run=serve, call_tool=server.mcp.call_tool)
    monkeypatch.setattr(server, "mcp", app)
    # These change the process or the shared app for the tests that follow.
    monkeypatch.setattr("atexit.register", lambda *a: None)
    monkeypatch.setattr("signal.signal", lambda *a: None)
    monkeypatch.setattr(server.capabilities, "install_network_guard", lambda: None)
    monkeypatch.setattr(server, "apply_level", lambda app: None)
    monkeypatch.setattr(server, "describe_tools", lambda app: None)
    server.main()

    assert len(signed) == 2 and signed[0] != signed[1]
    assert sent == [f"Bearer {signed[i]}" for i in (0, 0, 1)]
    assert auth._developer_token.get() is None
    monkeypatch.undo()  # the stand-ins hold the tokens themselves
    assert not any(_kept(value) for value in signed)


def test_each_command_has_its_own_developer_token(stored, unbound, monkeypatch):
    made = []
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "status"])
    monkeypatch.setattr(
        cli, "cmd_status", lambda args: made.extend(auth.get_developer_token() for _ in "ab") or 0
    )
    for _ in range(2):
        with pytest.raises(SystemExit):
            cli.main()
    assert made[0] == made[1] != made[2] == made[3]
    assert auth._developer_token.get() is None


@pytest.mark.parametrize("level", ["music", "api"])
def test_the_status_command_reads_no_user_token(
    level, production_level, stored, token, network, capsys
):
    sent = network(False)
    production_level(level)
    cli.cmd_status(Namespace())
    assert sent == []
    assert token not in capsys.readouterr().out and not _kept(token)


@pytest.mark.parametrize("fails", [False, True], ids=["success", "error"])
def test_the_sign_in_redacts_and_forgets(fails, with_key, token, network):
    """The new token is not in the keychain while Apple checks it."""
    sent = network(fails)
    listener = sign_in._Listener()
    try:
        assert listener.submit(token, 0)
        if fails:
            with pytest.raises(sign_in.SignInIncomplete, match=r"sent \[REDACTED\]") as stopped:
                sign_in._get_and_save_token(listener)
            assert token not in str(stopped.value)
        else:
            sign_in._get_and_save_token(listener)
            assert auth.get_user_token() == token
    finally:
        listener.server_close()
    assert sent == [token] and not _kept(token)


# --- the source -------------------------------------------------------------


def test_serving_is_not_one_operation():
    """It lasts as long as the process, so a value known to it would be a global one."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    marked = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any("redaction.operation" in ast.unparse(d) for d in node.decorator_list)
    }
    assert marked == {"cmd_login"}  # ``_run`` covers every command


def test_serve_is_started_outside_an_operation(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_serve", lambda a: seen.append(redaction._operation_secrets.get()))
    monkeypatch.setattr(sys, "argv", ["applemusic-mcp-secure", "serve"])
    cli.main()
    assert seen == [None]


def test_only_the_expected_modules_register_a_value():
    callers = set()
    for path in Path(applemusic_mcp.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and "register_secret" in ast.unparse(node.func):
                callers.add(path.stem)
    assert callers == {"credential_store", "sign_in", "redaction"}
