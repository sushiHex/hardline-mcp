"""The loopback HTTP front Codex can reconnect to (hardline_mcp/bridge.py)."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import anyio
import httpx
import pytest

from hardline_mcp import adapters, bridge, procid

ANCHOR = {"lane": "repo.a1b2c3d4", "agent": "codex", "host_pid": os.getpid(), "host_key": None}
REAL_HOME = bridge._home


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "_home", lambda: tmp_path / "home")
    return tmp_path / "home"


def session(tmp_path, **changes) -> dict:
    env = {"HARDLINE_DB": str(tmp_path / "mb.db")}
    return {"anchor": ANCHOR, "cwd": str(tmp_path), "env": env, **changes}


def talk(named: dict, script) -> None:
    """Run ``script(post)`` against a bridge; ``post`` sends one JSON-RPC message."""

    headers = {
        "Authorization": "Bearer secret",
        bridge.SESSION_HEADER: bridge.encode(named),
        "Accept": "application/json, text/event-stream",
    }

    async def run() -> None:
        async with anyio.create_task_group() as tasks:
            sessions = bridge.Sessions(tasks)
            transport = httpx.ASGITransport(bridge.guard(sessions.handle, "secret"))
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1", headers=headers
            ) as client:
                await use(client, sessions.live)
            tasks.cancel_scope.cancel()

    async def use(client, live) -> None:
        async def post(method: str, params: dict | None = None, mcp: str | None = None, id=1):
            body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if id is not None:
                body["id"] = id
            return await client.post("/mcp", json=body, headers={"mcp-session-id": mcp} if mcp else {})

        post.live = live
        with anyio.fail_after(60):
            await script(post)

    anyio.run(run)


def answer(response) -> dict:
    replies = [x[6:] for x in response.text.splitlines() if x.startswith("data: {")]
    assert replies, f"no reply: {response.status_code} {response.text}"
    return json.loads(replies[0])


async def opened(post) -> str:
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
    response = await post("initialize", hello)
    assert response.status_code == 200, response.text
    mcp = response.headers["mcp-session-id"]
    await post("notifications/initialized", mcp=mcp, id=None)
    return mcp


async def called(post, mcp: str, tool: str) -> dict:
    response = await post("tools/call", {"name": tool, "arguments": {}}, mcp)
    return json.loads(answer(response)["result"]["content"][0]["text"])


async def ended(post, mcp: str) -> bool:
    """Whether the session goes away, and its next request is then answered 404."""
    for _ in range(200):
        if mcp not in post.live:
            return (await post("ping", mcp=mcp)).status_code == 404
        await anyio.sleep(0.1)
    return False


def test_a_dead_worker_ends_its_session_and_the_next_one_answers_to_the_same_lane(tmp_path):
    (tmp_path / "json.py").write_text("raise SystemExit('imported from the repository')")

    async def script(post):
        first = await opened(post)
        info = await called(post, first, "server_info")
        you = (await called(post, first, "list_agents"))["you"]
        assert "repo.a1b2c3d4" in json.dumps(you)
        assert Path(info["db_path"]) == tmp_path / "mb.db"
        with closing(sqlite3.connect(tmp_path / "mb.db")) as store:
            assert store.execute("SELECT cwd FROM agent_sessions").fetchall() == [(str(tmp_path),)]
        os.kill(info["pid"], signal.SIGTERM)
        assert await ended(post, first)  # what makes Codex initialize again
        second = await opened(post)
        assert (await called(post, second, "server_info"))["pid"] != info["pid"]
        assert (await called(post, second, "list_agents"))["you"] == you

    talk(session(tmp_path), script)


FAKE = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "tools/call":
        sys.exit()
    if "id" in message:
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {}}), flush=True)
"""


@pytest.fixture
def fake_worker(tmp_path, monkeypatch):
    path = tmp_path / "fake.py"
    path.write_text(FAKE)
    monkeypatch.setattr(bridge, "_worker_argv", lambda named: [sys.executable, str(path)])


def test_a_call_lost_with_its_worker_is_an_error_not_an_invitation_to_repeat_it(tmp_path, fake_worker):
    async def script(post):
        mcp = await opened(post)
        response = await post("tools/call", {"name": "send"}, mcp, id=7)
        assert response.status_code == 200  # a 404 would have Codex send it again
        reply = answer(response)
        assert reply["id"] == 7
        assert "may have taken effect" in reply["error"]["message"]
        assert (await post("ping", mcp=mcp)).status_code == 404  # already, not once it is cleaned up

    talk(session(tmp_path), script)


DEAF = """
import json, os, pathlib, sys, time
hello = json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc": "2.0", "id": hello["id"], "result": {}}), flush=True)
sys.stdin.readline()
os.close(0)
pathlib.Path(__file__).with_name("deaf").touch()
time.sleep(30)
"""


def test_a_call_a_dying_worker_can_no_longer_read_is_answered(tmp_path, monkeypatch):
    """Its input closes before its output: the write to it is what fails."""
    path = tmp_path / "worker.py"
    path.write_text(DEAF)
    monkeypatch.setattr(bridge, "_worker_argv", lambda named: [sys.executable, str(path)])

    async def script(post):
        mcp = await opened(post)
        while not (tmp_path / "deaf").exists():
            await anyio.sleep(0.01)
        reply = answer(await post("tools/call", {"name": "send"}, mcp, id=7))
        assert "may have taken effect" in reply["error"]["message"]

    talk(session(tmp_path), script)


MEETING = """
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
hello = json.loads(sys.stdin.readline())
(here / f"{os.getpid()}.here").touch()
while len(list(here.glob("*.here"))) < 2:
    time.sleep(0.05)
print(json.dumps({"jsonrpc": "2.0", "id": hello["id"], "result": {}}), flush=True)
sys.stdin.read()
"""


def test_sessions_start_side_by_side(tmp_path, monkeypatch):
    """Each worker answers only once the other has started too."""
    path = tmp_path / "meeting.py"
    path.write_text(MEETING)
    monkeypatch.setattr(bridge, "_worker_argv", lambda named: [sys.executable, str(path)])

    async def script(post):
        started = []

        async def start():
            started.append(await opened(post))

        with anyio.move_on_after(20):
            async with anyio.create_task_group() as tg:
                tg.start_soon(start)
                tg.start_soon(start)
        assert len(started) == 2

    talk(session(tmp_path), script)


def test_a_session_ends_with_the_agent_that_opened_it(tmp_path, monkeypatch, fake_worker):
    monkeypatch.setattr(bridge, "HOST_POLL_S", 0.05)
    states, asked = {"now": procid.ALIVE}, []
    monkeypatch.setattr(
        procid, "instance_state", lambda pid, key: asked.append((pid, key)) or states["now"]
    )

    async def script(post):
        mcp = await opened(post)
        for state in (procid.ALIVE, procid.UNKNOWN):  # neither is death
            states["now"], before = state, len(asked)
            while len(asked) < before + 2 and mcp in post.live:
                await anyio.sleep(0.01)
            assert (await post("ping", mcp=mcp)).status_code == 200
        states["now"] = procid.DEAD
        assert await ended(post, mcp)
        assert set(asked) == {(4, "1")}

    talk(session(tmp_path, anchor={**ANCHOR, "host_pid": 4, "host_key": "1"}), script)


@pytest.mark.parametrize(
    "path, sent, status",
    [
        ("/mcp", {}, 401),
        ("/mcp", {"Authorization": "Bearer wrong"}, 401),
        ("/other", {"Authorization": "Bearer secret"}, 404),
        ("/mcp", {"Authorization": "Bearer secret"}, 400),
        ("/mcp", {"Authorization": "Bearer secret", bridge.SESSION_HEADER: "e30="}, 400),
    ],
)
def test_only_a_token_holder_naming_a_session_gets_through(path, sent, status):
    async def handle(scope, receive, send, session):
        raise AssertionError("reached the server")

    async def run():
        transport = httpx.ASGITransport(bridge.guard(handle, "secret"))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return (await client.post(path, headers=sent)).status_code

    assert anyio.run(run) == status


@pytest.mark.parametrize(
    "change",
    [{"env": {"PATH": "x"}}, {"env": []}, {"env": {"HARDLINE_DB": 1}}, {"cwd": None}, {"anchor": {"lane": "x"}}],
)
def test_a_malformed_session_is_refused(tmp_path, change):
    with pytest.raises(ValueError):
        bridge.decode(bridge.encode(session(tmp_path, **change)))


def test_a_session_named_by_newer_code_is_accepted(tmp_path):
    """The helper runs the current tree, the bridge the one it started on."""
    newer = session(tmp_path, anchor={**ANCHOR, "added": "later"})
    try:
        read = bridge.decode(bridge.encode(newer))
    except ValueError:
        read = None
    assert read == newer


def test_no_request_says_which_process_its_server_is(tmp_path, monkeypatch):
    """Not through a bridge on older code either, which passes on all it was sent."""
    told = []
    monkeypatch.setattr(bridge.front, "main", told.extend)
    bridge.main(["--worker", bridge.encode(session(tmp_path, pid=4242, key="k"))])
    assert told == ["--session", bridge.encode(session(tmp_path))]


def test_the_token_is_made_once(home):
    first = bridge.token()
    assert len(first) >= 32 and bridge.token() == first
    assert [p.name for p in home.iterdir()] == ["bridge-token"]


def test_the_token_is_kept_from_a_spawned_reviewer():
    assert REAL_HOME() in adapters._codex_unreadable({"CODEX_HOME": "x"})


def test_the_helper_names_its_session_and_starts_a_bridge_that_is_down(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(adapters, "_compute_anchor", lambda: ANCHOR)
    up = []
    monkeypatch.setattr(bridge, "_listening", lambda port: bool(up))
    monkeypatch.setattr(bridge, "_run_task", lambda: up.append("started"))
    monkeypatch.setattr(bridge, "START_WAIT_S", 0.1)  # waited out only if none is started
    argv = ["--headers", "--env", "HARDLINE_DB=C:/a=b"]
    assert bridge.main(argv) == bridge.main(argv) == 0
    assert up == ["started"]  # and one that is up is left alone
    sent = json.loads(capsys.readouterr().out.splitlines()[0])
    assert sent["Authorization"] == f"Bearer {bridge.token()}"
    assert bridge.decode(sent[bridge.SESSION_HEADER]) == {
        "anchor": ANCHOR, "cwd": str(tmp_path), "env": {"HARDLINE_DB": "C:/a=b"},
    }


@pytest.mark.parametrize("agent", ["", "claude"])
def test_the_helper_refuses_a_caller_that_is_not_codex(monkeypatch, capsys, agent):
    monkeypatch.setattr(adapters, "_compute_anchor", lambda: {**ANCHOR, "agent": agent})
    monkeypatch.setattr(bridge, "START_WAIT_S", 0.1)  # waited out only if it is not refused
    assert bridge.main(["--headers"]) == 1
    assert not capsys.readouterr().out


def test_a_worker_takes_its_settings_from_its_session_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("HARDLINE_ALLOW_WRITE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setenv("CODEX_HOME", "C:/another")
    monkeypatch.setenv("KEPT", "yes")
    env = bridge._worker_env(session(tmp_path, env={"HARDLINE_AGENT_LABEL": "mine"}))
    named = {k: v for k, v in env.items() if k.startswith(("HARDLINE_", "CLAUDE_", "CODEX_HOME", "KEPT"))}
    assert named == {"HARDLINE_AGENT_LABEL": "mine", "KEPT": "yes"}


@pytest.mark.skipif(sys.platform != "win32", reason="the task is a Windows one")
def test_the_task_is_run_by_windows_own_schtasks(monkeypatch):
    """A bare name would run one planted in the session's repository."""
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **_: ran.append(argv))
    bridge._run_task()
    assert os.path.isabs(ran[0][0]) and os.path.exists(ran[0][0])


def test_the_helper_passes_only_hardline_settings():
    with pytest.raises(argparse.ArgumentTypeError):
        bridge._setting("PATH=C:/evil")


def test_the_task_is_offered_again_every_minute_and_never_twice():
    root = ElementTree.fromstring(bridge.task_xml(9, "PC\\a&b").encode("utf-16"))
    found = {e.tag.split("}")[1]: e.text for e in root.iter()}
    assert found["Interval"] == "PT1M"
    assert found["MultipleInstancesPolicy"] == "IgnoreNew"
    assert found["ExecutionTimeLimit"] == "PT0S"  # the default ends it after three days
    assert found["UserId"] == "PC\\a&b"
    assert found["Arguments"] == "-m hardline_mcp.cli bridge --port 9"


def test_install_quotes_apostrophes_in_the_helper_path(monkeypatch, capsys):
    """Run as Windows everywhere: CI checks the mutations on Linux."""
    helper = r"C:\Users\O'Neil\My Tools\hardline-mcp.exe"
    monkeypatch.setattr(bridge, "sys", SimpleNamespace(platform="win32", executable=sys.executable))
    monkeypatch.setattr(bridge, "_schtasks", lambda: "schtasks.exe")
    monkeypatch.setattr(bridge, "_run_task", lambda: None)
    monkeypatch.setattr(bridge.shutil, "which", lambda name: helper)
    monkeypatch.setattr(subprocess, "run", lambda argv: subprocess.CompletedProcess(argv, 0))
    monkeypatch.setenv("USERDOMAIN", "PC")
    monkeypatch.setenv("USERNAME", "tester")

    assert bridge.install(8766) == 0
    settings = capsys.readouterr().out.split("\n\n")[1]
    assert settings.splitlines()[1] == (
        r'''http_headers_helper = "\"C:\\Users\\O'Neil\\My Tools\\hardline-mcp.exe\" bridge --headers --port 8766"'''
    )
    try:
        import tomllib
    except ImportError:  # Python 3.10
        return
    assert tomllib.loads(settings)["http_headers_helper"] == f'"{helper}" bridge --headers --port 8766'


@pytest.mark.skipif(sys.platform == "win32", reason="the refusal is for other systems")
def test_install_is_refused_where_there_is_no_task_scheduler(monkeypatch):
    monkeypatch.setattr(subprocess, "run", None)
    assert bridge.main(["--install"]) == 2
