"""Codex binding over stdio with one parent and matching worktree basenames."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from hardline_mcp import codex_queue, jobs, mailbox, sessions
from test_thread_names import OTHER, THREAD, bind, desktop


@pytest.fixture
def anyio_backend():
    return "asyncio"


# Keep the real tap, tool handlers, owner probes, executor and notice writes.
# No third-party CLI or wake may reach the operator.
_SERVER = """
from hardline_mcp import adapters, codex_queue, server
adapters.ask_codex = lambda *a, **kw: {"ok": True, "reply": "stub"}
codex_queue.CodexWake.send = lambda *a: None
server.serve()
"""


@asynccontextmanager
async def host(root, name, *, label="", agent="codex", extra=""):
    cwd = root / name / "shared-project"
    cwd.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HARDLINE_", "CLAUDE_"))}
    env.update(
        HARDLINE_DB=str(root / "test.db"), HARDLINE_AGENT=agent, HARDLINE_AGENT_LABEL=label,
        HARDLINE_CODEX_STEER="0", PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-c", extra + _SERVER], env=env, cwd=cwd
    )
    info = types.Implementation(name="codex-mcp-client", version="test")
    async with stdio_client(params) as streams, ClientSession(*streams, client_info=info) as client:
        await client.initialize()

        async def call(tool, meta=None, **arguments):
            result = await client.call_tool(tool, arguments, meta=meta)
            assert not result.isError, result.content
            if tool != "session_start":
                return result.structuredContent or json.loads(result.content[0].text)

        yield call


def created(thread=THREAD, **fields):
    return desktop(thread, thread_source="agent_created_thread", **fields)


@pytest.mark.anyio
@pytest.mark.parametrize("a,b", [
    pytest.param(desktop(THREAD), desktop(OTHER), id="desktop"),
    pytest.param(desktop(OTHER), desktop(THREAD), id="reversed"),
    pytest.param(desktop(THREAD, thread_source="user"), created(OTHER), id="user-created"),
    pytest.param(created(THREAD), created(OTHER), id="both-created"),
])
async def test_parallel_first_calls_inbox_and_results(tmp_path, a, b):
    """Independent roots isolate inboxes and retain their own result addresses."""
    db = tmp_path / "test.db"
    first, second = a["threadId"], b["threadId"]
    async with host(tmp_path, "a") as one, host(tmp_path, "b") as two:
        x, y, again = await asyncio.gather(
            one("list_agents", a), two("list_agents", b), one("list_agents", a)
        )
        for listing, thread in [(x, first), (y, second), (again, first)]:
            assert listing["you"]["held_lanes"] == [thread]
            assert listing["you"]["addressable"]
            assert listing["you"]["restoration"]["state"] != "no thread"
            assert not listing.get("registration_warning")
        lanes = {f"codex:{first}", f"codex:{second}"}
        assert {s["lane"] for s in sessions.live(db_path=db)} == lanes
        left, right = await asyncio.gather(
            one("send", a, from_agent="codex", to_agent=f"codex:{second}", message="for b"),
            two("send", b, from_agent="codex", to_agent=f"codex:{first}", message="for a"),
        )
        assert left["from_agent"] == f"codex:{first}"
        assert right["from_agent"] == f"codex:{second}"
        assert not (await one("ack", a, message_id=left["message_id"]))["ok"]
        assert not (await two("ack", b, message_id=right["message_id"]))["ok"]
        for call, meta, body in [(one, a, "for a"), (two, b, "for b")]:
            got = await call("inbox", meta, agent="codex")
            (message,) = got["messages"]
            assert message["body"] == body and message["acked_at"]
        assert (await one("register_session", a, label="review"))["ok"]
        for call, meta, thread in [(one, a, first), (two, b, second)]:
            job = await call("ask_codex_async", meta, from_agent="codex", prompt="stub")
            assert job["accepted"] and job["lane"] == f"codex:{thread}"
            for _ in range(100):
                notice = await call("inbox", meta, agent="codex")
                if notice["messages"]:
                    break
                await asyncio.sleep(0.05)
            (message,) = notice["messages"]
            assert message["recipient"] == job["lane"] and job["job_id"] in message["body"]
            bad = await call("ask_codex_async", meta, from_agent="claude", prompt="stub")
            assert not bad["accepted"] and not bad["dispatched"]


@pytest.mark.anyio
async def test_reconnect_fork_and_live_exclusion(tmp_path):
    db = tmp_path / "test.db"
    lane = f"codex:{THREAD}"
    async with host(tmp_path, "b") as other, host(tmp_path, "resume") as resume:
        async with host(tmp_path, "a") as original:
            await original("session_start", {"threadId": THREAD}, thread=THREAD, source="startup")
            assert len(sessions.holders(lane, db_path=db)) == 1
            mailbox.send("claude", lane, "pending", db_path=db)
            fork = desktop(OTHER, forked_from_thread_id=THREAD)
            assert not (await other("inbox", fork, agent="codex"))["messages"]
            assert not (await other("register_session", fork, label=THREAD, wait=True))["ok"]
            denied = await resume("list_agents", desktop())
            assert not denied["you"]["addressable"] and "contested" in denied["registration_warning"]
            assert not (await resume("inbox", desktop(), agent="codex"))["ok"]
            assert len(sessions.holders(lane, db_path=db)) == 1
        got = await resume("inbox", desktop(), agent="codex")
        assert [m["body"] for m in got["messages"]] == ["pending"]
        mailbox.send("claude", f"codex:{OTHER}", "still here", db_path=db)
        assert (await other("inbox", fork, agent="codex"))["messages"][0]["body"] == "still here"


@pytest.mark.anyio
async def test_only_this_requests_top_level_identity_may_use_the_lane(tmp_path):
    db = tmp_path / "test.db"
    child = desktop(OTHER, session=THREAD, parent_thread_id=THREAD)
    async with host(tmp_path, "client", agent="") as call:
        await call("session_start", {"threadId": OTHER}, thread=THREAD, source="resume")
        contradictory = desktop(OTHER, session=THREAD, thread_source="user")
        for meta in (
            child, contradictory, None, desktop(OTHER, thread_source="subagent"),
            desktop(OTHER, thread_source="unknown"), created(OTHER, parent_thread_id=THREAD),
            created(OTHER, session=THREAD), created(OTHER, session_id=None),
            {**created(OTHER), "sessionId": THREAD},
        ):
            listing = await call("list_agents", meta)
            assert not listing["you"]["addressable"] and listing["registration_warning"]
            assert not (await call("register_session", meta, label="fake", agent="codex"))["ok"]
            bad = await call("ask_codex_async", meta, prompt=THREAD, from_agent="codex")
            assert not bad["accepted"] and not bad["dispatched"]
        assert not sessions.live(db_path=db)
        mailbox.send("claude", "codex", "shared", db_path=db)
        assert not (await call("inbox", child, agent="codex"))["ok"]
        assert (await call("inbox", desktop(), agent="codex"))["count"] == 1
        for meta in (None, child, desktop(OTHER), desktop()):
            denied = await call("send", meta, from_agent="codex", to_agent="claude", message="no")
            assert not denied["ok"] and denied["error"]
        assert not (await call("list_agents", desktop()))["you"]["addressable"]


@pytest.mark.anyio
async def test_fixed_label_and_legacy_names(tmp_path):
    db = tmp_path / "test.db"
    old = "codex:shared-project.aabbccdd"
    mailbox.send("claude", old, "old", db_path=db)
    inflight = jobs.create(agent="claude", requester=old, request={}, label=None, db_path=db)
    bind(db, f"codex:{OTHER}", 1)
    async with host(tmp_path, "fixed", label="fixed") as call:
        await call("session_start", {"threadId": THREAD}, thread=THREAD, source="resume")
        assert (await call("list_agents", desktop()))["you"]["held_lanes"] == ["fixed"]
        assert not (await call("inbox", desktop(), agent="codex"))["messages"]
        assert (await call("register_session", desktop(), label="review"))["ok"]
        sent = await call("send", desktop(), from_agent="codex", to_agent="claude", message="ok")
        assert sent["from_agent"] == "codex:fixed"
        assert not (await call("register_session", desktop(), label=OTHER))["ok"]
        assert not (await call("register_session", desktop(), label="shared-project.aabbccdd"))["ok"]
        assert jobs.mark_running(inflight, db_path=db)
        assert jobs.finish(inflight, result={"ok": True, "reply": "stub"}, db_path=db)
        assert not (await call("inbox", desktop(), agent="codex"))["messages"]
        assert (await call("register_session", desktop(), label="shared-project.aabbccdd"))["ok"]
        messages = (await call("inbox", desktop(), agent="codex"))["messages"]
        assert [m["recipient"] for m in messages] == [old, old]
        assert messages[0]["body"] == "old" and inflight in messages[1]["body"]
    async with host(tmp_path, "invalid", label=OTHER) as call:
        assert not (await call("list_agents", desktop()))["you"]["addressable"]
        assert not sessions.holders(f"codex:{OTHER}", db_path=db)


@pytest.mark.anyio
async def test_simultaneous_same_thread_has_one_consumer(tmp_path):
    db = tmp_path / "test.db"
    lane = f"codex:{THREAD}"
    mailbox.send("claude", lane, "one copy", db_path=db)
    async with host(tmp_path, "left") as left, host(tmp_path, "right") as right:
        replies = await asyncio.gather(*(
            call("inbox", desktop(), agent="codex") for call in (left, right)
        ))
        assert sum(r.get("count", 0) for r in replies) == 1
        assert sum("contested" in r.get("error", "") for r in replies) == 1
        assert len(sessions.holders(lane, db_path=db)) == 1


@pytest.mark.anyio
async def test_unknown_holder_blocks_even_a_repeated_hook(tmp_path):
    db = tmp_path / "test.db"
    lane = f"codex:{THREAD}"
    sessions.register(agent="codex", lane=lane, pid=os.getpid(), db_path=db)
    probe = f"""
from hardline_mcp import sessions, procid
real = sessions.instance_state
sessions.instance_state = lambda pid, key: procid.UNKNOWN if pid == {os.getpid()} else real(pid, key)
"""
    async with host(tmp_path, "wait", extra=probe) as call:
        for _ in range(2):
            await call("session_start", {"threadId": THREAD}, thread=THREAD, source="resume")
        denied = await call("ask_codex_async", desktop(), from_agent="codex", prompt="stub")
        assert not denied["accepted"] and not denied["dispatched"]
        assert "contested" in denied["error"]
        assert [r["pid"] for r in sessions.holders(lane, db_path=db)] == [os.getpid()]


def test_thread_ids_are_not_reusable_codex_roles(tmp_path):
    db = tmp_path / "test.db"
    for agent in ("claude", "hermes", "codex"):
        result = sessions.claim(agent=agent, label=OTHER, db_path=db)
        assert result["ok"] == (agent != "codex")
    assert not sessions.holders(f"codex:{OTHER}", db_path=db)


@pytest.mark.anyio
async def test_first_diagnostic_binds_and_repeated_hooks_keep_one_grant(tmp_path):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a") as call:
        info = await call("server_info", desktop())
        before = sessions.live(db_path=db)
        for _ in range(2):
            await call("session_start", {"threadId": THREAD}, thread=THREAD, source="resume")
        after = sessions.live(db_path=db)
    for listing in (before, after):
        assert [(s["pid"], s["lanes"]) for s in listing] == [(info["pid"], [f"codex:{THREAD}"])]


@pytest.mark.anyio
async def test_contested_default_never_falls_back_to_a_role_or_shared_mail(tmp_path):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a") as call:
        assert (await call("register_session", desktop(), label="review"))["ok"]
        # A foreign live owner with unfinished work defeats even an existing grant.
        job = jobs.create(agent="claude", requester=f"codex:{THREAD}", request={}, label=None, db_path=db)
        refused = await call("ask_codex_async", desktop(), from_agent="codex", prompt="stub")
        assert not refused["accepted"] and not refused["dispatched"]
        assert not (await call("send", desktop(), from_agent="codex", to_agent="claude", message="x"))["ok"]
        assert [j["job_id"] for j in jobs.listing(db_path=db)] == [job]
        assert not mailbox.recipients(db_path=db)


@pytest.mark.anyio
async def test_created_thread_reconnects_without_a_hook(tmp_path):
    """The next process recovers unread mail on its first tool call."""
    db = tmp_path / "test.db"
    lane = f"codex:{THREAD}"
    async with host(tmp_path, "original") as original:
        claim = await original("register_session", created(), label="review")
        assert claim["ok"] and claim["bound_to_thread"]
        mailbox.send("claude", lane, "waiting", db_path=db)
    async with host(tmp_path, "resume") as resume:
        got = await resume("inbox", created(), agent="codex")
        (message,) = got["messages"]
        assert message["recipient"] == lane and message["acked_at"]
        assert message["body"] == "waiting"


@pytest.mark.parametrize("field", ["threadId", "sessionId", "thread_id", "session_id"])
@pytest.mark.parametrize("value", [None, OTHER, "missing"])
def test_created_thread_requires_consistent_inner_and_outer_ids(field, value):
    data = created()
    container = data if field in data else data["x-codex-turn-metadata"]
    if value == "missing":
        del container[field]
    else:
        container[field] = value
    assert codex_queue.thread_of(data) is None
    wake = codex_queue.CodexWake()
    wake.observe({"_meta": data})
    assert wake.pinned() is None


@pytest.mark.parametrize("data", [
    {**created(), "parentThreadId": OTHER},
    created(parent_thread_id=OTHER),
    desktop(thread_source="subagent"),
    desktop(thread_source="unknown"),
    {**desktop(thread_source="user"), "sessionId": OTHER},
    {**desktop(), "sessionId": OTHER},
])
def test_untrusted_evidence_cannot_replace_a_pinned_turn(data):
    wake = codex_queue.CodexWake()
    wake.observe({"_meta": desktop(turn_id=OTHER)})
    data["x-codex-turn-metadata"]["turn_id"] = THREAD
    assert codex_queue.thread_of(data) is None
    wake.observe({"_meta": data})
    assert wake.turn == OTHER and not wake.stopped


def test_created_thread_identity_is_shared_by_wake_and_claims():
    wake = codex_queue.CodexWake()
    assert codex_queue.thread_of(created()) == THREAD
    wake.observe({"_meta": created()})
    assert wake.attribution(THREAD) == THREAD
    wake.observe({"_meta": created(OTHER, session=THREAD)})
    assert wake.attribution(THREAD) == THREAD
    wake.observe({"_meta": created(OTHER)})
    assert wake.stopped and wake.attribution(THREAD) is None
