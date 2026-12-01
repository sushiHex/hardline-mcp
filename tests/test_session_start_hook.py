"""Codex's SessionStart hook pins the wake at a session's first turn.

``session_start`` is called by a hook, not by a model: its ``_meta`` carries
the thread and no turn metadata (measured, codex-cli 0.172.0). It pins the
wake and claims the thread's names back before returning, so the first turn
begins with them held - without waiting for the model to call hardline.
See docs/codex-queue-wake.md, "Pinned at the first turn".
"""

from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest

from hardline_mcp import adapters, codex_queue, mailbox, server
from test_codex_queue import OTHER, THREAD, Queue, codex, lane, meta  # noqa: F401 (fixture)
from test_thread_names import bind, store  # noqa: F401 (fixture)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def hook_meta(thread=THREAD):
    """What Codex's hook MCP executor sends: the thread, and no turn."""
    return {"threadId": thread, "progressToken": 1}


def hook_ctx(data):
    return SimpleNamespace(
        request_context=SimpleNamespace(meta=SimpleNamespace(model_dump=lambda **_: data))
    )


@pytest.fixture
def unpinned(store):  # noqa: F811
    """This server's Codex connection, which nothing has called yet."""
    w = codex_queue.CodexWake(queue=lambda thread, text: {"ok": True})
    server._codex_wake[:] = [w]
    yield w
    server._codex_wake[:] = []


# ── the evidence ────────────────────────────────────────────────────────────


def test_the_hook_s_call_names_its_own_thread():
    assert codex_queue.hook_thread(hook_meta(), THREAD, "resume") == (THREAD, "")


@pytest.mark.parametrize("source", sorted(codex_queue.HOOK_SOURCES))
def test_every_session_start_source_is_accepted(source):
    assert codex_queue.hook_thread(hook_meta(), THREAD, source)[0] == THREAD


@pytest.mark.parametrize(
    "data, thread, source, why",
    [
        # A model's call always carries its turn: it cannot pass for the hook.
        (meta(), THREAD, "startup", "a call from a turn"),
        ({**hook_meta(), "callId": "call_1"}, THREAD, "startup", "a model's call"),
        (hook_meta(), OTHER, "startup", "not the one calling"),
        (hook_meta(), THREAD, "subagent", "not a SessionStart source"),
        (hook_meta(), THREAD, "", "not a SessionStart source"),
        ({"threadId": "not-a-uuid"}, THREAD, "startup", "no threadId"),
        ({}, THREAD, "startup", "no threadId"),
        (None, THREAD, "startup", "no request metadata"),
    ],
)
def test_anything_else_is_not_the_hook(data, thread, source, why):
    own, reason = codex_queue.hook_thread(data, thread, source)
    assert own is None
    assert why in reason


# ── the pin ─────────────────────────────────────────────────────────────────


def test_the_hook_pins_as_a_first_top_level_call_does():
    w = codex_queue.CodexWake(queue=Queue())
    assert w.pin_from_hook(THREAD) == "pinned"
    assert w.pinned() == THREAD
    assert w._last_fulfil is None, "the next poll restores the thread's names"
    assert w.pin_from_hook(THREAD) == "already"


def test_a_second_thread_from_the_hook_stops_the_wake():
    """A fork or a clear in the same connection: never migrate."""
    w = codex_queue.CodexWake(queue=Queue())
    w.observe({"_meta": meta()})
    assert w.pin_from_hook(OTHER) == "conflict"
    assert w.stopped and w.pinned() == THREAD
    assert w.pin_from_hook(THREAD) == "stopped"


def test_the_tap_leaves_the_hook_s_call_to_the_tool():
    """observe() must not mark the server unpinned for the hook's call: the
    tool decides, and a route row reading 'unpinned' would be wrong."""
    w = codex_queue.CodexWake(queue=Queue())
    w.observe({"name": "session_start", "_meta": hook_meta(), "arguments": {}})
    assert w.pinned() is None
    assert w.routes.get("last_route_reason") is None


# ── the tool ────────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_the_first_turn_begins_with_the_thread_s_names_held(unpinned, store):  # noqa: F811
    bind(store, "codex:a", 1)
    bind(store, "codex:b", 2)
    got = await server.session_start(thread=THREAD, source="resume", ctx=hook_ctx(hook_meta()))
    assert got == "", "nothing is added to the conversation"
    assert unpinned.pinned() == THREAD
    # Before returning, not at a later poll: the turn starts after the hook.
    assert adapters.claimed_lanes() == ("a", "b")


@pytest.mark.anyio
async def test_a_hook_after_the_pin_still_claims_the_names_back(unpinned, store):  # noqa: F811
    """The model's first call pinned the thread before the hook ran, or the
    hook ran twice: its names may still be unclaimed."""
    unpinned.observe({"_meta": meta()})
    bind(store, "codex:a", 1)
    await server.session_start(thread=THREAD, source="resume", ctx=hook_ctx(hook_meta()))
    assert adapters.claimed_lanes() == ("a",)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "data, thread, source",
    [(meta(), THREAD, "startup"), (hook_meta(), OTHER, "startup"), (hook_meta(), THREAD, "nope")],
)
async def test_a_call_that_is_not_the_hook_s_pins_nothing(unpinned, store, data, thread, source):  # noqa: F811
    bind(store, "codex:a", 1)
    assert await server.session_start(thread=thread, source=source, ctx=hook_ctx(data)) == ""
    assert unpinned.pinned() is None
    assert adapters.claimed_lanes() == ()


# ── end to end ──────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_mail_is_announced_to_a_session_whose_model_never_called(lane):  # noqa: F811
    """Only the hook's call reaches hardline; the wake announces anyway."""
    queue = Queue()
    async with anyio.create_task_group() as tg:
        wire, wake = await codex(tg, queue)
        rid = 7_000_001
        await wire.send({
            "jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": "session_start", "_meta": hook_meta(),
                       "arguments": {"thread": THREAD, "source": "startup"}},
        })
        await wire.next(lambda m: m.get("id") == rid)
        assert wake.pinned() == THREAD
        mailbox.send("claude", lane, "for the idle session")
        thread, _text = await queue.wait(1)
        assert thread == THREAD
        tg.cancel_scope.cancel()
