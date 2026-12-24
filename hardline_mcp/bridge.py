"""A loopback HTTP front for Codex, which never relaunches a stdio server.

Codex does recover an HTTP one, so this process owns the pipes instead: each
MCP session gets an ordinary stdio hardline as its worker, and this only moves
messages between the two. A worker that dies takes its session with it, and the
404 that then answers the next call makes Codex start another. A call the dead
worker had already been given is answered with an error, never a 404: it may
have run, and must not be repeated. See docs/codex-bridge.md.

Usage: hardline-mcp bridge [--port N]                       serve
       hardline-mcp bridge --install [--port N]             serve as a Windows task
       hardline-mcp bridge --headers [--port N] [--env ...] Codex's http_headers_helper
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import adapters, procid

HOST = "127.0.0.1"
DEFAULT_PORT = 8766
TASK = "hardline-bridge"
SESSION_HEADER = "x-hardline-session"
HOST_POLL_S = 5.0
START_WAIT_S = 7.0  # Codex gives the helper 10
ANSWER_S = 5.0
# Where a worker starts. `python -m` imports from its starting folder first, so
# starting in the session's would let a repository supply the worker's modules.
_ROOT = Path(__file__).resolve().parent.parent
_ANCHOR = {"lane": str, "agent": str, "host_pid": int, "host_key": (str, type(None))}


def _home() -> Path:
    """Fixed, not beside HARDLINE_DB: the helper and the task must agree on it,
    and no spawned reviewer may read it (``adapters._codex_unreadable``)."""
    return Path.home() / ".cache" / "hardline-mcp"


def token() -> str:
    """The secret kept in this user's profile, created on first use."""
    path = _home() / "bridge-token"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, draft = tempfile.mkstemp(dir=path.parent, prefix="bridge-token-")
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(secrets.token_urlsafe(32))
        try:
            os.link(draft, path)  # whole or not at all, and never over another's
        except FileExistsError:
            pass
        finally:
            os.unlink(draft)
    return path.read_text(encoding="ascii")


def _is_setting(name: str) -> bool:
    return name.startswith("HARDLINE_") or name == "CODEX_HOME"


def encode(session: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(session).encode()).decode()


def decode(value: str | bytes) -> dict:
    """The session a request names; ValueError if it is not one."""
    session = json.loads(base64.urlsafe_b64decode(value))
    try:
        anchor, cwd, env = session["anchor"], session["cwd"], session["env"]
        # More in the anchor is fine: the helper may run newer code than the bridge.
        if (
            all(isinstance(anchor[key], kind) for key, kind in _ANCHOR.items())
            and isinstance(cwd, str)
            and isinstance(env, dict)
            and all(_is_setting(name) and isinstance(env[name], str) for name in env)
        ):
            return session
    except (KeyError, TypeError):
        pass
    raise ValueError("not a hardline session")


# -- the helper Codex runs -----------------------------------------------------


def _listening(port: int) -> bool:
    try:
        socket.create_connection((HOST, port), 0.5).close()
        return True
    except OSError:
        return False


def _schtasks() -> str:
    """By its full path: Windows looks for a bare name in the current folder
    first, which for the helper is whatever repository the session is in."""
    return str(Path(os.environ["SYSTEMROOT"], "System32", "schtasks.exe"))


def _run_task() -> None:
    """Have Windows start the task. A process started here would not do: Codex
    ends everything its helper started once the helper returns."""
    if sys.platform == "win32":
        subprocess.run(
            [_schtasks(), "/run", "/tn", TASK],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=START_WAIT_S,
        )


def print_headers(port: int, env: dict[str, str]) -> int:
    anchor = adapters._compute_anchor()
    if anchor["agent"] != "codex":
        # Without its host a server cannot be ended with it, nor addressed.
        print("hardline-mcp bridge: --headers must be run by Codex", file=sys.stderr)
        return 1
    if not _listening(port):
        _run_task()
        deadline = time.monotonic() + START_WAIT_S
        while not _listening(port) and time.monotonic() < deadline:
            time.sleep(0.1)
    session = {"anchor": anchor, "cwd": os.getcwd(), "env": env}
    print(json.dumps({"Authorization": f"Bearer {token()}", SESSION_HEADER: encode(session)}))
    return 0


# -- the task ------------------------------------------------------------------


def task_xml(port: int, user: str) -> str:
    """Started at logon and offered again every minute, which does nothing while
    it runs: that repetition is the whole supervisor."""
    from xml.sax.saxutils import escape  # brings in urllib and ssl: not for the helper

    python = Path(sys.executable).with_name("pythonw.exe")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger><UserId>{escape(user)}</UserId></LogonTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT1M</Interval></Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="user">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="user">
    <Exec>
      <Command>{escape(str(python))}</Command>
      <Arguments>-m hardline_mcp.cli bridge --port {port}</Arguments>
      <WorkingDirectory>{escape(str(_ROOT))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def install(port: int) -> int:
    if sys.platform != "win32":
        print(
            "--install is for Windows; elsewhere run `hardline-mcp bridge` under your service manager",
            file=sys.stderr,
        )
        return 2
    user = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
    with tempfile.TemporaryDirectory() as folder:
        xml = Path(folder) / "task.xml"
        xml.write_text(task_xml(port, user), encoding="utf-16")
        made = subprocess.run([_schtasks(), "/create", "/tn", TASK, "/xml", str(xml), "/f"])
    if made.returncode:
        return made.returncode
    _run_task()
    helper = shutil.which("hardline-mcp") or "C:/absolute/path/to/hardline-mcp.exe"
    command = f'"{helper}" bridge --headers --port {port}'
    print(
        f"Installed the task {TASK}. In ~/.codex/config.toml, [mcp_servers.hardline] becomes:\n\n"
        f'url = "http://{HOST}:{port}/mcp"\n'
        f"http_headers_helper = {json.dumps(command, ensure_ascii=False)}\n\n"
        "Replace its command, and move each of its env settings to --env NAME=VALUE there.\n"
        f"To remove the task: schtasks /end /tn {TASK}, then schtasks /delete /tn {TASK}"
    )
    return 0


# -- the server ----------------------------------------------------------------


def _worker_env(session: dict) -> dict[str, str]:
    """This process's environment, but none of what tells hardline who it is or
    what it may do: that is the session's to say, as it is over stdio."""
    ambient = {
        name: value
        for name, value in os.environ.items()
        if not (_is_setting(name.upper()) or name.upper().startswith("CLAUDE_"))
    }
    return {**ambient, **session["env"]}


def _worker_argv(session: dict) -> list[str]:
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    return [str(python), "-m", "hardline_mcp.cli", "bridge", "--worker", encode(session)]


async def _relay(transport, read, write, session: dict, live: dict) -> None:
    """Move messages between a client and a worker of its own until either ends
    or the agent they serve does. In ``live`` for just that long."""
    import anyio
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.shared.message import SessionMessage
    from mcp.types import (
        INTERNAL_ERROR, ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCRequest, JSONRPCResponse,
    )

    closed = (anyio.BrokenResourceError, anyio.ClosedResourceError)
    command, *args = _worker_argv(session)
    server = StdioServerParameters(command=command, args=args, cwd=_ROOT, env=_worker_env(session))
    owed: set = set()  # requests the worker was given and has not answered

    async with stdio_client(server, errlog=subprocess.DEVNULL) as (replies, worker):

        async def forward() -> None:
            async for message in read:
                if isinstance(message, SessionMessage):
                    if isinstance(message.message.root, JSONRPCRequest):
                        owed.add(message.message.root.id)
                    await worker.send(message)

        async def back() -> None:
            async for reply in replies:
                if isinstance(reply, SessionMessage):
                    await write.send(reply)
                    if isinstance(reply.message.root, (JSONRPCResponse, JSONRPCError)):
                        owed.discard(reply.message.root.id)

        async def host_gone() -> None:
            pid, key = session["anchor"]["host_pid"], session["anchor"]["host_key"]
            while procid.instance_state(pid, key) != procid.DEAD:
                await anyio.sleep(HOST_POLL_S)

        lost = ErrorData(
            code=INTERNAL_ERROR,
            message="hardline's server ended during this call, which may have taken "
            "effect: check before repeating it. The next call starts a new server.",
        )
        live[transport.mcp_session_id] = transport
        try:
            async with anyio.create_task_group() as tasks:

                async def until_done(step) -> None:
                    with contextlib.suppress(*closed):  # either side closing is an ordinary end
                        await step()
                    tasks.cancel_scope.cancel()

                for step in (forward, back, host_gone):
                    tasks.start_soon(until_done, step)
        finally:
            del live[transport.mcp_session_id]  # before anything slow: a new request must be told 404
            # Shielded: a write to a dead worker has stdio_client cancel all of this.
            # Inside it still, so that its cleanup gives the answers time to go out.
            with anyio.move_on_after(ANSWER_S, shield=True), contextlib.suppress(*closed):
                for request_id in owed:
                    error = JSONRPCError(jsonrpc="2.0", id=request_id, error=lost)
                    await write.send(SessionMessage(JSONRPCMessage(error)))


class Sessions:
    """The MCP sessions, each an HTTP transport with a worker behind it."""

    def __init__(self, tasks) -> None:
        self.tasks = tasks
        self.live: dict = {}  # id -> transport, while its worker takes requests

    async def handle(self, scope, receive, send, session: dict) -> None:
        from starlette.responses import Response

        name = dict(scope["headers"]).get(b"mcp-session-id")
        if name is None:
            transport = await self.tasks.start(self._run, session)
        else:
            transport = self.live.get(name.decode("latin-1"))
        answer = transport.handle_request if transport else Response(status_code=404)
        await answer(scope, receive, send)

    async def _run(self, session: dict, *, task_status) -> None:
        from mcp.server.streamable_http import StreamableHTTPServerTransport

        transport = StreamableHTTPServerTransport(mcp_session_id=secrets.token_hex(16))
        try:
            async with transport.connect() as (read, write):
                task_status.started(transport)
                await _relay(transport, read, write, session, self.live)
        except Exception:  # noqa: BLE001 - one session's failure must not end the others
            import logging

            logging.getLogger(__name__).exception("a session failed")


def guard(handle, secret: str):
    """Only a holder of the token, naming a session, reaches ``handle``.

    The token also keeps browsers out: a page cannot read it or send the header.
    """
    from starlette.responses import Response

    expected = f"Bearer {secret}".encode()

    async def app(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        headers = dict(scope["headers"])
        if not hmac.compare_digest(headers.get(b"authorization", b""), expected):
            status = 401
        elif scope["path"] != "/mcp":
            status = 404
        else:
            try:
                session = decode(headers.get(SESSION_HEADER.encode(), b""))
            except ValueError:
                status = 400
            else:
                await handle(scope, receive, send, session)
                return
        await Response(status_code=status)(scope, receive, send)

    return app


async def _serve(port: int) -> None:
    import anyio
    # Unused here: loaded before listening, or the first session would load them
    # on the event loop, holding up all the others a restart brings back at once.
    import mcp.client.stdio  # noqa: F401
    import mcp.server.streamable_http  # noqa: F401
    import uvicorn

    async with anyio.create_task_group() as tasks:
        config = uvicorn.Config(
            guard(Sessions(tasks).handle, token()),
            host=HOST,
            port=port,
            lifespan="off",
            log_config=None,
            access_log=False,
        )
        await uvicorn.Server(config).serve()
        tasks.cancel_scope.cancel()


def serve(port: int) -> int:
    import logging

    import anyio

    _home().mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=_home() / "bridge.log", level=logging.WARNING, encoding="utf-8")
    anyio.run(_serve, port)
    return 0


def _worker(value: str) -> int:
    """An ordinary stdio server, told who it serves rather than looking."""
    from . import server

    session = decode(value)
    os.chdir(session["cwd"])  # only now: see _ROOT
    adapters._session_anchor[:] = [session["anchor"]]
    server.serve()
    return 0


def _setting(text: str) -> tuple[str, str]:
    name, separator, value = text.partition("=")
    if not separator or not _is_setting(name):
        raise argparse.ArgumentTypeError("expected HARDLINE_NAME=VALUE or CODEX_HOME=VALUE")
    return name, value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hardline-mcp bridge", description="Serve Codex over loopback HTTP, which it reconnects to."
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="run it as a Windows scheduled task")
    mode.add_argument("--headers", action="store_true", help="print this session's headers, for Codex")
    mode.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument(
        "--env", action="append", type=_setting, default=[], metavar="NAME=VALUE",
        help="with --headers: a HARDLINE_* setting, or CODEX_HOME, for this session's server",
    )
    args = parser.parse_args(argv)
    if args.worker:
        return _worker(args.worker)
    if args.headers:
        return print_headers(args.port, dict(args.env))
    return install(args.port) if args.install else serve(args.port)
