"""A Codex server answers to the thread that calls it, over the wire.

Real servers over stdio, with one parent and matching worktree basenames, so
every one of them derives the same launcher's lane: only the thread tells them
apart, as under Codex Desktop's one app-server.
"""

import asyncio
import json
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from hardline_mcp import adapters, codex_queue, jobs, mailbox, server, sessions
from test_codex_queue import Queue, codex, lane  # noqa: F401 (fixture)
from test_thread_names import OTHER, THREAD, desktop

# Keep the real tap, tool handlers, owner probes, executor and notice writes.
# No third-party CLI or wake may reach the operator.
_SERVER = """
from hardline_mcp import adapters, codex_queue, server
adapters.ask_codex = lambda *a, **kw: {"ok": True, "reply": "stub"}
codex_queue.CodexWake.send = lambda *a: None
adapters.queue_codex = lambda *a: {"ok": False, "error": "stub"}
server.serve()
"""


@asynccontextmanager
async def host(root, name, *, label="", agent="codex", extra="", client=codex_queue.CLIENT):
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
    info = types.Implementation(name=client, version="test")
    async with stdio_client(params) as streams, ClientSession(*streams, client_info=info) as session:
        await session.initialize()

        async def call(tool, meta=None, **arguments):
            result = await session.call_tool(tool, arguments, meta=meta)
            assert not result.isError, result.content
            if tool == "session_start":  # adds nothing to the conversation, whatever it did
                assert [c.text for c in result.content] == [""]
                return None
            # One shape for every answer, a refusal's included: text, no structure.
            assert result.structuredContent is None
            return json.loads(result.content[0].text)

        yield call


def created(thread=THREAD, **fields):
    return desktop(thread, thread_source="agent_created_thread", **fields)


def subagent(thread=OTHER, root=THREAD):
    """Codex 0.180.0's call from a subagent, which has a server of its own."""
    return desktop(thread, session=root, parent_thread_id=root, thread_source="subagent")


async def you(call, meta):
    """What this call's server says it is; a refusal fails here, and is shown."""
    listing = await call("list_agents", meta)
    assert "you" in listing, listing
    return listing["you"]


async def held(call, meta):
    return (await you(call, meta))["held_lanes"]


async def result_of(call, meta):
    """Dispatch a job from ``call``'s session and read its notice there."""
    job = await call("ask_codex_async", meta, from_agent="codex", prompt="stub")
    assert job["accepted"], job
    for _ in range(200):
        notice = await call("inbox", meta, agent="codex")
        if notice["messages"]:
            break
        await asyncio.sleep(0.05)
    (message,) = notice["messages"]
    assert message["recipient"] == job["lane"] and job["job_id"] in message["body"]
    return job["lane"]


@pytest.mark.anyio
@pytest.mark.parametrize("a,b", [
    pytest.param(desktop(THREAD), desktop(OTHER), id="desktop"),
    pytest.param(desktop(OTHER), desktop(THREAD), id="reversed"),
    pytest.param(desktop(THREAD, thread_source="user"), created(OTHER), id="user-created"),
    pytest.param(desktop(THREAD), subagent(OTHER), id="parent-subagent"),
])
async def test_parallel_first_calls_inbox_and_results(tmp_path, a, b):
    """Two threads isolate inboxes and retain their own result addresses."""
    db = tmp_path / "test.db"
    first, second = a["threadId"], b["threadId"]
    async with host(tmp_path, "a") as one, host(tmp_path, "b") as two:
        x, y, again = await asyncio.gather(
            one("list_agents", a), two("list_agents", b), one("list_agents", a)
        )
        # The launcher's lane, which is the same for both, stays the first one's.
        launcher, *_ = x["you"]["held_lanes"]
        assert launcher.startswith("shared-project.")
        for listing, thread, held in [
            (x, first, [launcher, first]), (y, second, [second]), (again, first, [launcher, first]),
        ]:
            assert listing["you"]["held_lanes"] == held
            assert listing["you"]["lane_suffix"] == thread and listing["you"]["addressable"]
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
            assert await result_of(call, meta) == f"codex:{thread}"
            bad = await call("ask_codex_async", meta, from_agent="claude", prompt="stub")
            assert not bad["accepted"] and not bad["dispatched"]


@pytest.mark.anyio
@pytest.mark.parametrize("meta", [desktop(), created(), subagent(THREAD, OTHER)],
                         ids=["desktop", "created", "subagent"])
async def test_a_first_call_that_dispatches_is_answered_at_the_threads_address(tmp_path, meta):
    """Also from a host nothing identifies: the call itself says it is Codex."""
    async with host(tmp_path, "a", agent="") as call:
        assert await result_of(call, meta) == f"codex:{THREAD}"


@pytest.mark.anyio
async def test_a_subagents_address_is_used_and_marked_as_never_woken(tmp_path):
    async with host(tmp_path, "parent") as parent, host(tmp_path, "child") as child:
        await parent("list_agents", desktop())
        assert (await child("register_session", subagent(), label="helper"))["ok"]
        for _ in range(200):  # the child's poll records it
            sent = await parent(
                "send", desktop(), from_agent="codex", to_agent=f"codex:{OTHER}", message="to the child"
            )
            if sent["recipient_delivery"] != "unknown":
                break
            await asyncio.sleep(0.05)
        assert sent["recipient_delivery"] == "not_top_level"
        got = await child("inbox", subagent(), agent="codex")
        assert got["messages"] and {m["sender"] for m in got["messages"]} == {f"codex:{THREAD}"}
        refused = await child("register_session", subagent(), label=THREAD)
        assert not refused["ok"] and f"codex:{OTHER}" in refused["error"]
        assert not (await parent("inbox", desktop(), agent="codex"))["messages"]


@pytest.mark.anyio
@pytest.mark.parametrize("first, second", [
    pytest.param(desktop(), desktop(OTHER), id="two-sessions"),
    pytest.param(desktop(), subagent(), id="parent-first"),
    pytest.param(subagent(THREAD, OTHER), desktop(OTHER), id="child-first"),
])
async def test_a_second_thread_is_refused_and_the_first_keeps_its_mail(tmp_path, first, second):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a") as call:
        before = await held(call, first)
        mailbox.send("claude", f"codex:{THREAD}", "for the first", db_path=db)
        for tool, arguments in [
            ("inbox", {"agent": "codex"}),
            ("send", {"from_agent": "codex", "to_agent": "claude", "message": "no"}),
            ("register_session", {"label": "theirs"}),
            ("list_agents", {}),
            ("server_info", {}),
            ("ask_codex_async", {"from_agent": "codex", "prompt": "no"}),
        ]:
            refused = await call(tool, second, **arguments)
            assert refused.get("ok") is False, f"{tool} was let in"
            assert THREAD in refused["error"] and OTHER in refused["error"]
            if tool == "ask_codex_async":
                assert refused.get("accepted") is False and refused.get("dispatched") is False
        for meta in (second, {"threadId": OTHER}):  # a model's call, and the hook's
            await call("session_start", meta, thread=OTHER, source="resume")
        assert not jobs.listing_with_counts(db_path=db)[0]
        assert [r["recipient"] for r in mailbox.recipients(db_path=db)] == [f"codex:{THREAD}"]
        assert await held(call, first) == before and before[-1] == THREAD
        assert not sessions.holders(f"codex:{OTHER}", db_path=db)
        got = await call("inbox", first, agent="codex")
        assert [m["body"] for m in got["messages"]] == ["for the first"]
        assert await result_of(call, first) == f"codex:{THREAD}"


@pytest.mark.anyio
async def test_a_call_naming_two_threads_is_refused_and_teaches_nothing(tmp_path):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a") as call:
        both = desktop(THREAD, thread_id=OTHER, thread_source="subagent")
        refused = await call("inbox", both, agent="codex")
        assert refused.get("ok") is False and THREAD in refused["error"] and OTHER in refused["error"]
        assert not sessions.holders(f"codex:{THREAD}", db_path=db)
        assert not sessions.holders(f"codex:{OTHER}", db_path=db)
        after = await you(call, {"threadId": OTHER})
        assert after["lane_suffix"] == OTHER
        assert after["delivery"] == "none", "marked as never woken, by a call that was refused"


def _without(meta, *fields):
    return {k: v for k, v in meta.items() if k not in fields}


@pytest.mark.anyio
@pytest.mark.parametrize("meta", [
    None, {}, _without(desktop(), "threadId"), {**desktop(), "threadId": "renamed"},
], ids=["none", "empty", "field-gone", "not-a-uuid"])
async def test_a_call_that_names_no_thread_uses_the_launchers_lane(tmp_path, meta):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a") as call:
        launcher, *more = await held(call, meta)
        assert launcher.startswith("shared-project.") and not more
        mailbox.send("claude", f"codex:{launcher}", "by the launcher", db_path=db)
        got = await call("inbox", meta, agent="codex")
        assert [m["body"] for m in got["messages"]] == ["by the launcher"]
        assert await result_of(call, meta) == f"codex:{launcher}"
        # A thread named later is answered to from then on, and the lane that
        # mail and results were sent to before stays this session's.
        mailbox.send("claude", f"codex:{launcher}", "sent before", db_path=db)
        got = await call("inbox", desktop(), agent="codex")
        assert [m["body"] for m in got["messages"]] == ["sent before"]
        assert await held(call, meta) == [launcher, THREAD]
        refused = await call("release_session", desktop(), label=launcher)
        assert not refused["ok"] and "derived lane" in refused["error"]


@pytest.mark.anyio
async def test_a_thread_named_without_turn_metadata_still_has_its_address(tmp_path):
    """Everything about the turn renamed or gone: no wake, but no lost mail."""
    async with host(tmp_path, "a") as call:
        me = await you(call, {"threadId": THREAD})
        assert me["lane_suffix"] == THREAD and me["delivery"] == "none"


@pytest.mark.anyio
async def test_reconnect_fork_and_live_exclusion(tmp_path):
    db = tmp_path / "test.db"
    address = f"codex:{THREAD}"
    async with host(tmp_path, "b") as other, host(tmp_path, "resume") as resume:
        async with host(tmp_path, "a") as original:
            await original("session_start", {"threadId": THREAD}, thread=THREAD, source="startup")
            assert len(sessions.holders(address, db_path=db)) == 1
            mailbox.send("claude", address, "pending", db_path=db)
            fork = desktop(OTHER, forked_from_thread_id=THREAD)
            assert not (await other("inbox", fork, agent="codex"))["messages"]
            refused = await other("register_session", fork, label=THREAD, wait=True)
            assert not refused["ok"] and "status" not in refused
            waiting = await resume("list_agents", desktop())
            assert address in waiting["registration_warning"]
            assert not (await resume("inbox", desktop(), agent="codex"))["messages"]
            assert len(sessions.holders(address, db_path=db)) == 1
        got = await resume("inbox", desktop(), agent="codex")
        assert [m["body"] for m in got["messages"]] == ["pending"]
        mailbox.send("claude", f"codex:{OTHER}", "still here", db_path=db)
        assert (await other("inbox", fork, agent="codex"))["messages"][0]["body"] == "still here"


@pytest.mark.anyio
async def test_simultaneous_same_thread_has_one_consumer(tmp_path):
    db = tmp_path / "test.db"
    address = f"codex:{THREAD}"
    mailbox.send("claude", address, "one copy", db_path=db)
    async with host(tmp_path, "left") as left, host(tmp_path, "right") as right:
        replies = await asyncio.gather(*(
            call("inbox", desktop(), agent="codex") for call in (left, right)
        ))
        assert sorted(len(r["messages"]) for r in replies) == [0, 1]
        assert len(sessions.holders(address, db_path=db)) == 1


@pytest.mark.anyio
async def test_a_holder_that_cannot_be_probed_keeps_the_address(tmp_path):
    """And the server it is kept from answers to its launcher's lane, as before."""
    db = tmp_path / "test.db"
    address = f"codex:{THREAD}"
    sessions.register(agent="codex", lane=address, pid=os.getpid(), db_path=db)
    probe = f"""
from hardline_mcp import sessions, procid
real = sessions.instance_state
sessions.instance_state = lambda pid, key: procid.UNKNOWN if pid == {os.getpid()} else real(pid, key)
"""
    async with host(tmp_path, "wait", extra=probe) as call:
        for _ in range(2):
            await call("session_start", {"threadId": THREAD}, thread=THREAD, source="resume")
        listing = await call("list_agents", desktop())
        assert address in listing["registration_warning"]
        assert (await result_of(call, desktop())).startswith("codex:shared-project.")
        assert [r["pid"] for r in sessions.holders(address, db_path=db)] == [os.getpid()]


@pytest.mark.anyio
@pytest.mark.parametrize("agent", ["codex", ""], ids=["declared", "unidentified"])
async def test_a_fixed_label_keeps_its_precedence(tmp_path, agent):
    """From a first call that dispatches, also where only it says this is Codex."""
    db = tmp_path / "test.db"
    async with host(tmp_path, "fixed", label="fixed", agent=agent) as call:
        assert await result_of(call, desktop()) == "codex:fixed"
        await call("session_start", {"threadId": THREAD}, thread=THREAD, source="resume")
        assert await held(call, desktop()) == ["fixed"]
        assert not sessions.holders(f"codex:{THREAD}", db_path=db)


@pytest.mark.anyio
async def test_a_name_an_earlier_server_answered_to_can_be_claimed_with_its_mail(tmp_path):
    """A launcher's lane from before this change, and a result still owed to it."""
    db = tmp_path / "test.db"
    old = "codex:shared-project.aabbccdd"
    mailbox.send("claude", old, "old", db_path=db)
    inflight = jobs.create(agent="claude", requester=old, request={}, label=None, db_path=db)
    async with host(tmp_path, "a") as call:
        assert not (await call("register_session", desktop(), label=old[6:]))["ok"]
        assert jobs.mark_running(inflight, db_path=db)
        assert jobs.finish(inflight, result={"ok": True, "reply": "stub"}, db_path=db)
        assert not (await call("inbox", desktop(), agent="codex"))["messages"]
        assert (await call("register_session", desktop(), label=old[6:]))["ok"]
        messages = (await call("inbox", desktop(), agent="codex"))["messages"]
        assert [m["recipient"] for m in messages] == [old, old]
        assert messages[0]["body"] == "old" and inflight in messages[1]["body"]


@pytest.mark.anyio
async def test_repeated_hooks_keep_one_grant(tmp_path):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a") as call:
        info = await call("server_info", desktop())
        before = sessions.live(db_path=db)
        for _ in range(2):
            await call("session_start", {"threadId": THREAD}, thread=THREAD, source="resume")
        after = sessions.live(db_path=db)
    for (session,) in (before, after):
        assert session["pid"] == info["pid"] and session["lane"] == f"codex:{THREAD}"
        assert len(session["lanes"]) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("label, address", [("", THREAD), ("fixed", "fixed")])
async def test_the_hook_alone_gives_a_session_its_address(tmp_path, label, address):
    """Before its turn begins, so mail sent to it is announced to it."""
    db = tmp_path / "test.db"
    async with host(tmp_path, "a", agent="", label=label) as call:
        assert not sessions.live(db_path=db)
        await call("session_start", {"threadId": THREAD}, thread=THREAD, source="startup")
        assert sessions.holders(f"codex:{address}", db_path=db)


@pytest.mark.anyio
@pytest.mark.parametrize("agent", ["claude", ""], ids=["declared", "unidentified"])
async def test_another_clients_session_start_and_metadata_change_nothing(tmp_path, agent):
    db = tmp_path / "test.db"
    async with host(tmp_path, "a", agent=agent, client="claude-code") as call:
        async def me(meta=None):
            said = await you(call, meta)
            return said["agent"], said["lane_suffix"], said["held_lanes"]

        before = await me()
        for thread in (THREAD, OTHER):
            await call("session_start", {"threadId": thread}, thread=thread, source="startup")
            assert await me(desktop(thread)) == before
        assert {s["agent"] for s in sessions.live(db_path=db)} == {agent} - {""}


@pytest.mark.anyio
async def test_created_thread_reconnects_without_a_hook(tmp_path):
    """The next process recovers unread mail on its first tool call."""
    db = tmp_path / "test.db"
    address = f"codex:{THREAD}"
    async with host(tmp_path, "original") as original:
        claim = await original("register_session", created(), label="review")
        assert claim["ok"] and claim["bound_to_thread"]
        mailbox.send("claude", address, "waiting", db_path=db)
    async with host(tmp_path, "resume") as resume:
        got = await resume("inbox", created(), agent="codex")
        (message,) = got["messages"]
        assert message["recipient"] == address and message["acked_at"]
        assert message["body"] == "waiting"
        with anyio.move_on_after(30):  # the wake's first poll after the call
            while "review" not in await held(resume, created()):
                await anyio.sleep(0.05)
        assert "review" in await held(resume, created())


@pytest.mark.anyio
async def test_a_result_is_read_by_the_threads_next_server(tmp_path):
    async with host(tmp_path, "original") as call:
        job = await call("ask_codex_async", desktop(), from_agent="codex", prompt="stub")
        assert job["accepted"] and job["lane"] == f"codex:{THREAD}"
        with anyio.fail_after(30):
            while (await call("job_status", desktop(), job_id=job["job_id"]))["job"]["state"] != "completed":
                await anyio.sleep(0.05)
    async with host(tmp_path, "resume") as call:
        got = await call("inbox", desktop(), agent="codex")
        assert [m["recipient"] for m in got["messages"]] == [job["lane"]]
        assert job["job_id"] in got["messages"][0]["body"]
        assert (await call("job_result", desktop(), job_id=job["job_id"]))["result"]["reply"] == "stub"


@pytest.mark.anyio
async def test_mail_at_an_ended_sessions_address_is_told_to_its_thread(tmp_path):
    """And to no subagent's, which nothing wakes."""
    db = tmp_path / "test.db"
    async with host(tmp_path, "parent") as parent, host(tmp_path, "child") as child:
        # One ordinary call each, and no name claimed.
        assert THREAD in await held(parent, desktop()) and OTHER in await held(child, subagent())
        mailbox.send("claude", f"codex:{THREAD}", "waiting", db_path=db)
        mailbox.send("claude", f"codex:{OTHER}", "waiting", db_path=db)
        assert sessions.reserve_notice(db_path=db) is None, "its server is there to announce it"
    told = sessions.reserve_notice(db_path=db)
    assert told and (told["thread"], [name[0] for name in told["names"]]) == (THREAD, [f"codex:{THREAD}"])
    assert sessions.reserve_notice(db_path=db) is None


@pytest.mark.anyio
async def test_a_conflict_while_a_job_is_admitted_leaves_its_result_readable(lane, monkeypatch):  # noqa: F811
    """A second thread calls between the first one's dispatch and its admission."""
    checking, go = threading.Event(), threading.Event()
    validate = adapters.validate_request

    def paused(*a, **k):
        checking.set()
        assert go.wait(30)
        return validate(*a, **k)

    monkeypatch.setattr(adapters, "validate_request", paused)
    monkeypatch.setattr(adapters, "ask_codex", lambda *a, **k: {"ok": True, "reply": "stub"})
    async with anyio.create_task_group() as tg:
        wire, _ = await codex(tg, Queue())
        ids = iter(range(1, 1000))

        async def ask(tool, meta, **arguments):
            rid = next(ids)
            await wire.send({
                "jsonrpc": "2.0", "id": rid, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments, "_meta": meta},
            })
            return rid

        async def answer(rid):
            result = (await wire.next(lambda m: m.get("id") == rid, timeout=30))["result"]
            return json.loads(result["content"][0]["text"])

        try:
            job = await ask("ask_codex_async", desktop(), from_agent="codex", prompt="stub")
            assert await anyio.to_thread.run_sync(checking.wait, 30)
            refused = await answer(await ask("inbox", desktop(OTHER), agent="codex"))
            assert refused.get("ok") is False
        finally:
            go.set()
        job = await answer(job)
        assert job["accepted"] and job["lane"] == f"codex:{THREAD}"
        with anyio.fail_after(30):
            while not (got := await answer(await ask("inbox", desktop(), agent="codex"))).get("messages"):
                assert "messages" in got, got
                await anyio.sleep(0.02)
        assert job["job_id"] in got["messages"][0]["body"]
        tg.cancel_scope.cancel()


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
    refused = wake.observe({"_meta": data})
    assert bool(refused) == (value == OTHER and field in ("threadId", "thread_id"))
    named = None if refused or field == "threadId" else THREAD
    assert (wake.thread, wake.pinned()) == (named, None)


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
    assert wake.observe({"_meta": data}) is None
    assert wake.turn == OTHER and wake.pinned() == THREAD


def test_created_thread_identity_is_shared_by_wake_and_claims():
    wake = codex_queue.CodexWake()
    assert codex_queue.thread_of(created()) == THREAD
    assert wake.observe({"_meta": created()}) is None
    assert wake.pinned() == THREAD


def test_a_threads_id_is_a_name_to_that_thread_alone(own_store, monkeypatch):
    """Also before this one is known: whose it is, nothing says yet."""
    monkeypatch.setenv("HARDLINE_AGENT", "codex")
    assert not server._register_session_impl(THREAD, None)["ok"]
    wake = codex_queue.CodexWake()
    assert wake.observe({"_meta": desktop()}) is None
    server._codex_wake[:] = [wake]
    assert server._register_session_impl(THREAD, None)["ok"]
    assert not server._register_session_impl(OTHER, None)["ok"]
    assert not sessions.holders(f"codex:{OTHER}")
    assert server._register_session_impl(OTHER.replace("-", ""), None)["ok"], "a name like any"


def test_another_agents_name_may_look_like_a_threads_id(own_store, monkeypatch):
    monkeypatch.setenv("HARDLINE_AGENT", "claude")
    assert server._register_session_impl(THREAD, None)["ok"]


@pytest.mark.anyio
async def test_a_refused_hook_and_a_call_that_names_no_thread_announce_nothing(own_store, live, monkeypatch):
    announce, announced = server._announce_self, []
    monkeypatch.setattr(server, "_announce_self", lambda *a: announced.append(a) or announce(*a))
    # Its address is another server's: every call of its own thread asks for it again.
    sessions.register(agent="codex", lane=f"codex:{THREAD}", pid=live[0])
    async with anyio.create_task_group() as tg:
        wire, _ = await codex(tg, Queue())

        async def ask(rid, tool, meta, **arguments):
            announced.clear()
            await wire.send({
                "jsonrpc": "2.0", "id": rid, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments, "_meta": meta},
            })
            await wire.next(lambda m: m.get("id") == rid)
            return len(announced)

        assert await ask(1, "server_info", {}) == 0, "it names no thread"
        assert await ask(2, "server_info", desktop()) == 1
        for rid, meta in enumerate((desktop(OTHER), {"threadId": OTHER}), 3):  # a model's, a hook's
            assert await ask(rid, "session_start", meta, thread=OTHER, source="resume") == 0, meta
        tg.cancel_scope.cancel()
