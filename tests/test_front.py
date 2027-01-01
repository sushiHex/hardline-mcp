"""The front a Claude session keeps while its server is replaced (hardline_mcp/front.py)."""

import io
import json
import os
import queue
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import Implementation

import hardline_mcp
from hardline_mcp import adapters, announce, claude_inbox, front, hints, mailbox, procid, server, sessions

# A worker whose behaviour is the text of a file, read when it starts.
_WORKER = """
import json, sys, time
kind = open(sys.argv[1], encoding="utf-8").read()
def say(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)
def answer(id):
    result = {"protocolVersion": "1", "capabilities": {"n": int(kind == "differs")}}
    say(id=0 if kind == "misaddressed" else id, result="yes" if kind == "malformed" else result)
for line in sys.stdin:
    asked = json.loads(line)
    method, id = asked["method"], asked.get("id")
    if method == "initialize":
        if kind == "dies":
            sys.exit(3)
        if kind == "hangs":
            time.sleep(15)
        answer(id)
    elif method == "offer-unanswered":
        say(method="notifications/hardline/replaceable")
        say(id=id, result=kind)
    elif method == "exit":
        sys.exit(7)
    elif id is not None:
        say(id=id, result=kind)
        if method == "offer":
            say(method="notifications/hardline/replaceable")
if open(sys.argv[1], encoding="utf-8").read() == "offers-last":  # said after it started
    say(method="notifications/hardline/replaceable")
"""


class Client:
    """The agent's end of a front in this process, its worker a real child."""

    def __init__(self, tmp_path):
        self.kind = tmp_path / "kind"
        self.kind.write_text("old", encoding="utf-8")
        script = tmp_path / "worker.py"
        script.write_text(_WORKER, encoding="utf-8")
        theirs, self.mine = (os.fdopen(fd, mode) for fd, mode in zip(os.pipe(), ("rb", "wb")))
        self.heard, out = (os.fdopen(fd, mode) for fd, mode in zip(os.pipe(), ("rb", "wb")))
        self.front = front.Front([sys.executable, str(script), str(self.kind)], out)
        self.tried = queue.Queue()  # what each offer came to
        swap = self.front.swap

        def tried():
            # An offer can outrun the feeder's hold on the request it answers, and
            # is then refused for that alone.
            with self.front.feeding:
                pass
            taken = None  # what is heard of a swap that raised
            try:
                taken = swap()
            finally:
                self.tried.put(taken)
            return taken

        self.front.swap = tried
        self.code = []
        threading.Thread(target=self.front.feed, args=(theirs,), daemon=True).start()
        self.runner = threading.Thread(target=self._run, args=(out,), daemon=True)
        self.runner.start()
        self.ids = 0

    def _run(self, out):
        self.code.append(self.front.run())
        out.close()

    def say(self, method, id=None):
        message = {"jsonrpc": "2.0", "method": method, **({} if id is None else {"id": id})}
        self.mine.write(json.dumps(message).encode() + b"\n")
        self.mine.flush()

    def hear(self):
        return json.loads(self.heard.readline())

    def took(self):
        """Whether the swap this waits for was made."""
        try:
            taken = self.tried.get(timeout=60)
        except queue.Empty:
            taken = None
        assert taken is not None, "the offer came to nothing"
        return taken

    def ask(self, method="ping"):
        self.ids += 1
        self.say(method, self.ids)
        answer = self.hear()
        assert answer.get("id") == self.ids, answer
        return answer["result"]

    def open(self):
        self.ask("initialize")
        self.say("notifications/initialized")
        assert self.ask() == "old"
        return self


@pytest.fixture
def client(tmp_path):
    client = Client(tmp_path)
    yield client
    client.front.worker.kill()


def test_a_new_server_takes_over_an_open_connection(client):
    client.open()
    client.kind.write_text("new", encoding="utf-8")
    old = client.front.worker
    assert client.ask("offer") == "old"
    assert client.took()
    # Neither the offer nor the second answer to `initialize` is the client's.
    client.say("ping", 99)
    assert client.hear() == {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    assert client.hear() == {"jsonrpc": "2.0", "id": 99, "result": "new"}
    assert old.wait(30) == 0


def test_a_request_the_old_server_has_keeps_it(client):
    client.open()
    client.kind.write_text("new", encoding="utf-8")
    assert client.ask("offer-unanswered") == "old"
    assert not client.took()
    assert client.ask() == "old"


@pytest.mark.parametrize("kind", ["dies", "hangs", "differs", "malformed", "misaddressed", "is-missing"])
def test_a_new_server_that_cannot_take_over_leaves_the_old_one(client, monkeypatch, kind):
    monkeypatch.setattr(front, "START_S", 2.0 if kind == "hangs" else 60.0)
    client.open()
    client.kind.write_text(kind, encoding="utf-8")
    if kind == "is-missing":
        client.front.argv = [str(client.kind) + "-no-such-python"]
    assert client.ask("offer") == "old"
    assert not client.took()
    assert client.ask() == "old"


def test_a_new_server_that_answers_as_its_time_runs_out_is_not_taken(client, monkeypatch):
    """The deadline has struck and is about to end it."""
    class Striking:
        def __init__(self, _seconds, strike):
            self.cancel = lambda: None
            self.start = lambda: None
            self.strike = strike

        def join(self):
            with monkeypatch.context() as patch:  # about to: once dead, it could take no more
                patch.setattr(front.subprocess.Popen, "kill", lambda _new: None)
                self.strike()

    client.open()
    client.kind.write_text("new", encoding="utf-8")
    monkeypatch.setattr(front.threading, "Timer", Striking)
    assert client.ask("offer") == "old"
    assert not client.took()
    assert client.ask() == "old"


def test_a_server_that_ends_by_itself_ends_the_front(client):
    client.open()
    client.say("exit", 99)
    client.runner.join(30)
    assert client.code == [7]


def test_a_server_starts_where_a_session_cannot_supply_its_modules(monkeypatch, tmp_path):
    """`python -m` imports from its starting folder first."""
    monkeypatch.chdir(tmp_path)
    heard = io.BytesIO()
    code = "import os; print(os.getcwd())"
    assert front.Front([sys.executable, "-c", code], heard).run() == 0
    assert Path(heard.getvalue().decode().strip()) == front._ROOT


def test_a_client_that_leaves_ends_the_server(client):
    client.open()
    client.mine.close()
    client.runner.join(30)
    assert client.code == [0]


def test_no_server_is_started_for_a_client_that_left(client):
    """Nobody would ever end it. The offer was already on its way."""
    client.kind.write_text("offers-last", encoding="utf-8")
    client.ask("initialize")
    client.say("notifications/initialized")
    client.mine.close()
    assert not client.took()
    client.runner.join(30)
    assert client.code == [0]


# -- where there is a front ----------------------------------------------------


@pytest.mark.parametrize(
    "agent, checkout, fronted", [("claude", True, True), ("claude", False, False), ("codex", True, False)]
)
def test_only_a_claude_session_on_a_checkout_gets_one(monkeypatch, tmp_path, agent, checkout, fronted):
    made = []

    class Made:
        def __init__(self, argv, out):
            made.append(argv)

        def feed(self, client_in):
            pass

        def run(self):
            raise OSError("the client is gone")

    if checkout:
        (tmp_path / ".git").mkdir()
    monkeypatch.setattr(front, "_ROOT", tmp_path)
    monkeypatch.setattr(front, "Front", Made)
    monkeypatch.setattr(front.adapters, "self_agent", lambda: agent)
    monkeypatch.setattr(front.os, "_exit", lambda code: made.append(code))
    monkeypatch.setattr(server, "serve", lambda fronted=False: made.append(("served", fronted)))
    front.start()
    if fronted:
        argv, code = made
        assert argv[1:5] == ["-m", "hardline_mcp.cli", "serve", "--session"] and code == 1
    else:
        assert made == [("served", False)]


def test_a_worker_is_its_front_in_every_record(monkeypatch, tmp_path):
    monkeypatch.setattr(procid, "_served_as", None)
    procid.serve_as(4242, "key")
    assert procid.current_identity() == sessions._identity(None) == (4242, "key")
    monkeypatch.setattr(procid, "process_key", lambda pid: f"key of {pid}")
    monkeypatch.setattr(procid, "image_name", lambda pid: "claude.exe")
    monkeypatch.setattr(procid, "parent_pid_of", {4242: 4000}.get)
    assert [a.pid for a in procid.ancestry_snapshot()] == [4000]


# -- when a server offers ------------------------------------------------------


@pytest.fixture
def idle(monkeypatch, tmp_path, db, own_store):
    """A Claude server that holds nothing only it knows."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "c0nversation")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "shop"))
    return db


@pytest.mark.parametrize(
    "hold",
    [
        lambda m: m.setattr(server, "_working", [None]),
        lambda m: m.setattr(server, "_pending_jobs", {"job": None}),
        lambda m: m.setattr(server, "_debts", {"job": None}),
        lambda m: m.setattr(server, "_registration_failure", ["contested"]),
        lambda m: m.setattr(adapters, "_declared_agent", ["claude"]),
        lambda m: m.setattr(adapters, "claimed_lanes", lambda: ("review",)),
        lambda m: m.setattr(adapters, "pending_records", lambda: {"review": None}),
    ],
    ids=["working", "job", "debt", "contested", "declared", "claimed", "waiting-for-a-name"],
)
def test_a_server_that_holds_something_is_not_replaceable(idle, monkeypatch, hold):
    assert server._holds_nothing()
    hold(monkeypatch)
    assert not server._holds_nothing()


@pytest.mark.parametrize("lane", ["claude:shop.c0nversa", "claude:before"])
def test_unread_mail_keeps_the_server(idle, lane):
    """A new server would announce it again, at a name held before as well."""
    hints.record("claude:before", "c0nversation")
    assert server._nothing_waits()
    mailbox.send("codex", lane, "hi")
    assert not server._nothing_waits()


def test_a_tool_body_counts_until_its_thread_ends(monkeypatch):
    """One whose caller cancelled is answered at once and still running."""
    began, release, seen = threading.Event(), threading.Event(), []

    def body(prompt, on_spawn):
        began.set()
        release.wait(30)

    async def run():
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(lambda: server._sync_agent(None, body, "x"))
            await anyio.to_thread.run_sync(began.wait, 30)
            tasks.cancel_scope.cancel()
        seen.append(len(server._working))
        release.set()

    anyio.run(run)
    assert seen == [1]
    deadline = time.monotonic() + 30
    while server._working and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not server._working


@pytest.mark.anyio
async def test_a_tool_body_counts_before_its_thread_begins(monkeypatch):
    """Cancelled in between, it is answered at once and runs all the same."""
    seen = []

    async def queued(fn, **kwargs):
        seen.append(len(server._working))
        return fn()

    monkeypatch.setattr(server.anyio.to_thread, "run_sync", queued)
    assert await server._in_thread(lambda: "done") == "done"
    assert seen == [1] and not server._working


@pytest.mark.anyio
async def test_an_offer_is_made_once_per_revision_while_the_wake_rests(monkeypatch):
    head, announced = ["main", "b"], []
    monkeypatch.setattr(server, "_OFFER_CHECK_S", 0.01)
    monkeypatch.setattr(front, "START_S", 0.2)
    monkeypatch.setattr(server, "_read_head", lambda: tuple(head))
    monkeypatch.setattr(server, "_revision_note", lambda head: "moved")
    monkeypatch.setattr(server, "_nothing_waits", lambda: True)
    monkeypatch.setattr(server, "_holds_nothing", lambda: True)
    monkeypatch.setattr(server, "_announce_self", lambda: announced.append(wake.resting))
    wake = claude_inbox.ClaudeInboxWake(address=claude_inbox.Inbox("s", "t"))
    out, heard = anyio.create_memory_object_stream(10)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server._offer_replacement, out, wake)
        with anyio.fail_after(30):
            offer = await heard.receive()
            assert offer.message.root.method == front.OFFER and wake.resting
            while wake.resting:
                await anyio.sleep(0.01)
        # Refused: the new server, or its failure, is not what is on record.
        assert announced == [True]
        await anyio.sleep(0.3)
        assert not heard.statistics().current_buffer_used, "offered twice for one revision"
        head[1] = "c"
        with anyio.fail_after(30):
            await heard.receive()
        tasks.cancel_scope.cancel()


def test_a_resting_wake_starts_no_notice(idle, monkeypatch):
    wake = claude_inbox.ClaudeInboxWake(address=claude_inbox.Inbox("s", "t"))
    lane = "claude:shop.c0nversa"
    monkeypatch.setattr(announce.sessions, "granted", lambda lanes: (lane,))
    mailbox.send("codex", lane, "hi")
    assert wake.rest(True)
    assert wake.poll() is None and wake.outstanding is None
    wake.rest(False)
    assert wake.poll() is not None
    assert not wake.rest(True), "its receipt would be unknown to the next server"
    assert not wake.resting


@pytest.mark.parametrize("fronted", [True, False])
def test_a_server_behind_a_front_never_gives_up_its_row(monkeypatch, fronted):
    """Two servers share it during a swap, and a new one that fails as it starts
    would take it from the one that goes on."""
    at_exit = []
    monkeypatch.setattr(server, "_announce_self", lambda: None)
    monkeypatch.setattr(server.atexit, "register", at_exit.append)
    monkeypatch.setattr(server.anyio, "run", lambda *a: None)
    monkeypatch.setattr(server, "_drain_async_executor_at_exit", lambda: None)
    server.serve(fronted=fronted)
    assert (server._unregister_self in at_exit) is not fronted


# -- the whole of it -----------------------------------------------------------


def _commit(checkout: Path, revision: str) -> None:
    (checkout / ".git" / "refs" / "heads" / "main").write_text(revision * 40, encoding="utf-8")


@pytest.mark.anyio
async def test_a_live_session_gets_a_commit_without_reconnecting(tmp_path):
    """Real processes over real MCP: the code changes under a session, and its
    connection, its lane and its process in the registry stay."""
    checkout, config, db = tmp_path / "checkout", tmp_path / "claude", tmp_path / "mb.db"
    shutil.copytree(
        Path(hardline_mcp.__file__).parent, checkout / "hardline_mcp",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    code = checkout / "hardline_mcp" / "server.py"
    text = code.read_text(encoding="utf-8")
    assert text.count("_OFFER_CHECK_S = 60.0") == 1
    code.write_text(text.replace("_OFFER_CHECK_S = 60.0", "_OFFER_CHECK_S = 0.3"), encoding="utf-8")
    (checkout / ".git" / "refs" / "heads").mkdir(parents=True)
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    _commit(checkout, "a")
    # This test is the session: Claude Code's own record says whose inbox it is.
    (config / "sessions").mkdir(parents=True)
    (config / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"messagingSocketPath": str(tmp_path / "no-inbox")}), encoding="utf-8"
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "hardline_mcp.cli"], cwd=tmp_path,
        env={
            **os.environ, "PYTHONPATH": str(checkout), "HARDLINE_DB": str(db),
            "CLAUDE_CONFIG_DIR": str(config), "CLAUDE_CODE_SESSION_ID": "c0nversation",
            "CLAUDE_PROJECT_DIR": str(tmp_path / "shop"),
            "CLAUDE_CODE_MESSAGING_SOCKET": str(tmp_path / "no-inbox"), "CLAUDE_CODE_MESSAGING_TOKEN": "t",
        },
    )
    told, holders = [], set()

    async def on_message(message):
        told.append(type(getattr(message, "root", message)).__name__)

    async def info(session):
        return json.loads((await session.call_tool("server_info", {})).content[0].text)

    def holder():
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            return tuple(conn.execute("SELECT pid, lane, cwd FROM agent_sessions").fetchall())

    with anyio.fail_after(120):
        async with stdio_client(params) as (read, write):
            async with ClientSession(
                read, write, message_handler=on_message,
                client_info=Implementation(name="claude-code", version="0"),
            ) as session:
                settled = await session.initialize()
                assert settled.capabilities.tools.listChanged
                before = await info(session)
                assert before["code_revision"] == "a" * 12
                holders.add(holder())
                _commit(checkout, "b")
                # No request meanwhile: a session that is not doing anything.
                while "ToolListChangedNotification" not in told:
                    holders.add(holder())
                    await anyio.sleep(0.02)
                after = await info(session)
                holders.add(holder())
                # A commit that registers and then fails is not taken, and
                # its end does not cost the session its lane.
                code.write_text(code.read_text(encoding="utf-8").replace(
                    "        anyio.run(_serve_stdio, fronted)\n",
                    f"        Path({str(tmp_path / 'tried')!r}).touch()\n        raise SystemExit(4)\n",
                ), encoding="utf-8")
                _commit(checkout, "c")
                while not (tmp_path / "tried").exists():
                    await anyio.sleep(0.02)
                assert (await info(session))["code_revision"] == "b" * 12
                holders.add(holder())
    assert after["code_revision"] == "b" * 12
    assert after["watch"] == before["watch"], "a Monitor armed before still names a live server"
    assert holders == {((before["pid"], "claude:shop.c0nversa", str(tmp_path)),)}
