"""A Codex thread is told of mail no server will announce (sessions.reserve_notice).

docs/codex-queue-wake.md, "A name whose server has gone". Only the process probes
and ``codex queue`` are played: a pid is DEAD unless a test says otherwise.
"""

import itertools
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone

import anyio
import pytest

from hardline_mcp import adapters, channel, codex_queue, jobs, mailbox, server, sessions
from hardline_mcp.procid import ALIVE, DEAD, UNKNOWN
from test_channel import LANE, is_push, serving
from test_claude_inbox import nonce_of
from test_codex_queue import OTHER, THREAD, Queue, meta
from test_mailbox import Clock
from test_thread_names import GONE, bind

FIRST, SECOND, THIRD, ELSE = GONE, GONE - 1, GONE - 2, GONE - 3  # servers, by pid
HOUR = 3600


@pytest.fixture
def state(monkeypatch):
    """What a probe answers, by pid."""
    known = {os.getpid(): ALIVE}
    monkeypatch.setattr(sessions, "instance_state", lambda pid, key: known.get(pid, DEAD))
    return known


@pytest.fixture
def store(db, state):
    """``codex:a`` belongs to THREAD, its server FIRST is dead, and it has mail."""
    mail(db, "codex:a")
    bind(db, "codex:a", 1, pid=FIRST)
    return db


@pytest.fixture
def clock():
    return Clock(datetime(2027, 1, 1, 12, tzinfo=timezone.utc))


def mail(db, lane) -> int:
    return mailbox.send("claude", lane, "hi", db_path=db)["message_id"]


def sql(db, statement, *params):
    with closing(sqlite3.connect(db)) as raw, raw:
        return raw.execute(statement, params).fetchall()


def tell(db, clock, ok=True):
    """One server's round: the thread it told, or None."""
    reserved = sessions.reserve_notice(now_fn=clock, db_path=db)
    if reserved is None:
        return None
    if ok:
        sessions.notice_told(reserved, db_path=db)
    return reserved["thread"]


# ── which names ──────────────────────────────────────────────────────────────


def test_unread_mail_at_a_dead_servers_name_is_told(store, clock):
    assert tell(store, clock) == THREAD


def test_read_mail_is_not_told(store, clock):
    sql(store, "UPDATE messages SET acked_at = 't'")
    assert tell(store, clock) is None


def test_mail_at_another_name_makes_none_due(store, clock):
    sql(store, "UPDATE messages SET acked_at = 't'")
    mail(store, "codex:unbound")
    assert tell(store, clock) is None


@pytest.mark.parametrize("answer", [ALIVE, UNKNOWN])
def test_a_name_whose_server_may_live_is_left_to_it(store, clock, state, answer):
    state[FIRST] = answer
    assert tell(store, clock) is None
    state[FIRST] = DEAD
    assert tell(store, clock) == THREAD


@pytest.mark.parametrize("answer", [ALIVE, UNKNOWN])
def test_a_name_another_process_may_hold_is_left_to_it(store, clock, state, answer):
    state[ELSE] = answer
    assert sessions.register(agent="codex", lane="codex:a", pid=ELSE, db_path=store)["lanes"]
    assert tell(store, clock) is None
    state[ELSE] = DEAD
    assert tell(store, clock) == THREAD


def test_a_name_this_process_holds_is_its_own_to_announce(store, clock, state):
    assert sessions.register(agent="codex", lane="codex:a", db_path=store)["lanes"]
    assert tell(store, clock) is None
    state[os.getpid()] = DEAD
    assert tell(store, clock) == THREAD


def test_a_name_live_work_is_owed_to_is_left_alone(store, clock, state):
    state[ELSE] = ALIVE
    jobs.create(agent="codex", requester="codex:a", label=None, request={}, db_path=store)
    sql(store, "UPDATE jobs SET owner_pid = ?", ELSE)
    assert tell(store, clock) is None
    state[ELSE] = DEAD
    assert tell(store, clock) == THREAD


def test_a_sibling_neither_silences_a_due_name_nor_is_told_for_a_live_server(store, clock, state):
    state[SECOND] = ALIVE
    bind(store, "codex:b", 2, pid=SECOND)
    mail(store, "codex:b")
    assert tell(store, clock) == THREAD, "b's live server silenced a"
    state[SECOND] = DEAD
    clock.tick(HOUR - 1)
    assert tell(store, clock) is None, "one attempt an hour, whichever name is due"
    clock.tick(1)
    assert tell(store, clock) == THREAD, "a, told already, silenced b"


def test_a_threads_own_address_is_told_of_as_a_name_is(db, clock, state):
    lane = f"codex:{THREAD}"
    mail(db, lane)
    sessions.register(agent="codex", lane=lane, pinned=THREAD, db_path=db)
    assert tell(db, clock) is None, "its server is there to announce it"
    state[os.getpid()] = DEAD
    assert tell(db, clock) == THREAD
    mail(db, lane)
    clock.tick(2 * HOUR)
    assert tell(db, clock) is None, "one notice per dead server"


def test_an_address_is_recorded_by_the_server_it_was_granted_to(db, state):
    def granted_to_this():
        sessions.register(agent="codex", lane=f"codex:{THREAD}", pinned=THREAD, db_path=db)
        return sql(db, "SELECT thread, pid FROM thread_addresses") == [(THREAD, os.getpid())]

    state[ELSE] = ALIVE
    sessions.register(agent="codex", lane=f"codex:{THREAD}", pid=ELSE, db_path=db)
    assert not granted_to_this() and sql(db, "SELECT * FROM thread_addresses") == []
    state[ELSE] = DEAD
    assert granted_to_this()
    sql(db, "UPDATE thread_addresses SET pid = ?", ELSE)  # an earlier server's
    assert granted_to_this()


def test_a_heartbeat_does_not_write_a_right_record_again(db):
    written = []
    for _ in range(2):
        sessions.register(agent="codex", lane=f"codex:{THREAD}", pinned=THREAD, db_path=db)
        written += sql(db, "SELECT rowid FROM thread_addresses")  # a row written again has a new one
    assert written[0] == written[1]


def test_its_own_id_claimed_as_a_name_is_told_of_with_no_address_recorded(db, clock):
    """An older revision's server records none; one that died in the claim did not yet."""
    mail(db, f"codex:{THREAD}")
    bind(db, f"codex:{THREAD}", 1, pid=FIRST)
    assert tell(db, clock) == THREAD


def test_a_thread_that_claimed_its_own_id_has_one_row_for_it(db, clock):
    """Two rows could name two servers, and each would be told of."""
    lane = f"codex:{THREAD}"
    mail(db, lane)
    sql(db, "INSERT INTO thread_addresses (thread, pid, process_key) VALUES (?, ?, 'gone')", THREAD, FIRST)
    bind(db, lane, 1, pid=SECOND)
    assert sessions.reserve_notice(now_fn=clock, db_path=db)["names"] == [(lane, FIRST, "gone")]


def test_a_process_without_an_identity_still_registers(own_store, monkeypatch):
    monkeypatch.setenv("HARDLINE_AGENT", "codex")
    monkeypatch.setattr(sessions, "current_identity", lambda: (os.getpid(), None))
    wake = codex_queue.CodexWake(queue=Queue())
    wake.observe({"_meta": meta()})
    server._codex_wake[:] = [wake]
    assert server._announce_self() == f"codex:{THREAD}", server._registration_failure
    assert sql(own_store, "SELECT * FROM thread_addresses") == []


def test_only_a_top_level_threads_server_is_recorded(own_store, monkeypatch):
    """Known first and pinned later, it is recorded by the next registration."""
    monkeypatch.setenv("HARDLINE_AGENT", "codex")
    wake = codex_queue.CodexWake(queue=Queue())
    server._codex_wake[:] = [wake]
    for source, recorded in (("subagent", []), ("user", [(THREAD,)])):
        assert wake.observe({"_meta": meta(source=source)}) is None
        assert server._announce_self() == f"codex:{THREAD}"
        assert sql(own_store, "SELECT thread FROM thread_addresses") == recorded, source


def test_another_threads_address_claimed_as_a_name_is_not_told_of(db, clock, state):
    """This thread's next server would not get it back (``sessions.survey``)."""
    mail(db, f"codex:{OTHER}")
    bind(db, f"codex:{OTHER}", 1, pid=FIRST)
    assert tell(db, clock) is None
    sql(db, "INSERT INTO thread_addresses (thread, pid, process_key) VALUES (?, ?, 'gone')", OTHER, FIRST)
    assert tell(db, clock) == OTHER


# ── how often ────────────────────────────────────────────────────────────────


def test_a_dead_server_costs_one_notice_however_much_mail_arrives(store, clock):
    bind(store, "codex:quiet", 2, pid=SECOND)  # unserved too, with nothing unread yet
    assert tell(store, clock) == THREAD
    for lane in ("codex:a", "codex:quiet"):
        mail(store, lane)
        clock.tick(2 * HOUR)
        assert tell(store, clock) is None, lane


def test_a_name_taken_back_is_told_again_for_newer_mail_only(store, clock, state):
    assert tell(store, clock) == THREAD
    clock.tick(2 * HOUR)
    bind(store, "codex:a", 1, pid=SECOND)
    assert tell(store, clock) is None, "the mail it was told of already"
    state[SECOND] = ALIVE
    mail(store, "codex:a")
    assert tell(store, clock) is None
    state[SECOND] = DEAD
    assert tell(store, clock) == THREAD
    clock.tick(2 * HOUR)
    bind(store, "codex:a", 1, pid=THIRD)
    assert tell(store, clock) is None, "left unread on purpose, and told at every relaunch"


def test_a_told_servers_pid_reused_is_another_server(store, clock):
    assert tell(store, clock) == THREAD
    bind(store, "codex:a", 1, pid=FIRST, key="reused")
    mail(store, "codex:a")
    clock.tick(HOUR)
    assert tell(store, clock) == THREAD


def test_mail_that_comes_while_codex_answers_is_not_covered(store, clock):
    reserved = sessions.reserve_notice(now_fn=clock, db_path=store)
    mail(store, "codex:a")
    sessions.notice_told(reserved, db_path=store)
    bind(store, "codex:a", 1, pid=SECOND)
    clock.tick(HOUR)
    assert tell(store, clock) == THREAD


@pytest.mark.parametrize("reclaimed", [False, True])
def test_a_failed_attempt_is_due_again_after_an_hour(store, clock, reclaimed):
    assert tell(store, clock, ok=False) == THREAD
    if reclaimed:  # which replaces the thread_names row
        bind(store, "codex:a", 1, pid=SECOND)
    clock.tick(HOUR - 1)
    assert tell(store, clock) is None
    clock.tick(1)
    assert tell(store, clock) == THREAD


def test_a_failed_attempt_forgets_nothing_told_before(store, clock):
    assert tell(store, clock) == THREAD
    bind(store, "codex:a", 1, pid=SECOND)
    newer = mail(store, "codex:a")
    clock.tick(HOUR)
    assert tell(store, clock, ok=False) == THREAD
    sql(store, "UPDATE messages SET acked_at = 't' WHERE id = ?", newer)
    clock.tick(HOUR)
    assert tell(store, clock) is None, "the mail left is what it was told of first"


def test_a_late_answer_does_not_settle_a_later_attempt(store, clock):
    late = sessions.reserve_notice(now_fn=clock, db_path=store)
    clock.tick(HOUR)
    assert tell(store, clock, ok=False) == THREAD
    sessions.notice_told(late, db_path=store)
    clock.tick(HOUR)
    assert tell(store, clock) == THREAD


def test_an_attempt_dated_in_the_future_does_not_block(store, clock):
    clock.tick(24 * HOUR)
    assert tell(store, clock, ok=False) == THREAD
    clock.tick(-24 * HOUR)  # the clock was wrong, and was set right
    assert tell(store, clock) == THREAD


def test_a_thread_never_tried_goes_before_one_that_keeps_failing(store, clock):
    assert tell(store, clock, ok=False) == THREAD
    bind(store, "codex:b", 1, pid=FIRST, thread=OTHER)
    mail(store, "codex:b")
    clock.tick(HOUR)
    assert tell(store, clock, ok=False) == OTHER
    clock.tick(1)
    assert tell(store, clock, ok=False) == THREAD
    clock.tick(HOUR)
    assert tell(store, clock, ok=False) == OTHER, "tried longest ago"


def test_a_threads_turn_counts_from_its_latest_attempt(store, clock, state):
    """A name served again since keeps the date of an older one."""
    assert tell(store, clock, ok=False) == THREAD
    state[SECOND] = ALIVE
    bind(store, "codex:a", 1, pid=SECOND)
    for lane, thread in (("codex:b", OTHER), ("codex:c", THREAD)):
        bind(store, lane, 2, pid=FIRST, thread=thread)
        mail(store, lane)
    clock.tick(HOUR)
    assert tell(store, clock, ok=False) == OTHER
    clock.tick(1)
    assert tell(store, clock, ok=False) == THREAD
    clock.tick(HOUR)
    assert tell(store, clock, ok=False) == OTHER


# ── one at a time ────────────────────────────────────────────────────────────


def test_a_look_that_finds_nothing_due_takes_no_writer(store, clock, monkeypatch):
    begun, connect = [], sessions._connect

    def watched(path):
        conn = connect(path)
        conn.set_trace_callback(lambda said: begun.append(said) if said.startswith("BEGIN") else None)
        return conn

    monkeypatch.setattr(sessions, "_connect", watched)
    assert tell(store, clock, ok=False) == THREAD and begun == ["BEGIN IMMEDIATE"]
    assert tell(store, clock) is None and begun == ["BEGIN IMMEDIATE"]


def test_an_attempt_rests_on_one_answer_per_server(store, clock, monkeypatch):
    """Probed anew, the server could be DEAD when its thread is chosen and
    UNKNOWN when its names are listed: an attempt that reserves nothing."""
    answers = iter([DEAD, DEAD])
    monkeypatch.setattr(sessions, "instance_state", lambda pid, key: next(answers, UNKNOWN))
    assert tell(store, clock, ok=False) == THREAD
    assert sql(store, "SELECT lane FROM thread_notices") == [("codex:a",)]


def test_two_servers_at_once_make_one_attempt(store, clock, monkeypatch):
    look, looked, both = sessions._due_thread, threading.local(), threading.Barrier(2)

    def together(*args):
        found = look(*args)
        if not hasattr(looked, "once"):  # before the writer: both find it due
            looked.once = True
            both.wait(30)
        return found

    monkeypatch.setattr(sessions, "_due_thread", together)
    with ThreadPoolExecutor(2) as servers:
        # Neither is told: that alone would keep the second from trying.
        got = list(servers.map(lambda _: tell(store, clock, ok=False), range(2)))
    assert sorted(got, key=bool) == [None, THREAD], got


def test_the_clock_is_read_under_the_writer(store, clock, monkeypatch):
    """Another server's attempt, made while this one waited, is not a future one."""
    look, ticks = sessions._due_thread, itertools.count()

    def now():
        return clock() + timedelta(seconds=next(ticks))

    def beaten(*args):
        found = look(*args)
        monkeypatch.setattr(sessions, "_due_thread", look)
        assert tell(store, now, ok=False) == THREAD
        return found

    monkeypatch.setattr(sessions, "_due_thread", beaten)
    assert tell(store, now) is None


# ── the server's part ────────────────────────────────────────────────────────


@pytest.fixture
def queue(store, own_store, monkeypatch):
    """This process finds a Codex, whose ``codex queue`` is played."""
    queue = Queue()
    monkeypatch.setattr(adapters, "agent_command", lambda agent: adapters.AgentCommand(agent, "path"))
    monkeypatch.setattr(adapters, "queue_codex", lambda *args: queue(*args))
    return queue


def an_hour_later(db):
    sql(db, "UPDATE thread_notices SET tried_at = '2026-01-01T00:00:00Z'")


def test_the_notice_is_the_constant_one_and_queued_once(store, queue):
    server._tell_unserved_thread()
    an_hour_later(store)
    server._tell_unserved_thread()
    assert len(queue.calls) == 1
    thread, text = queue.calls[0]
    assert thread == THREAD and text == codex_queue.notice(nonce_of(text))


def test_a_notice_codex_refused_is_queued_again_later(store, queue):
    queue.ok = False
    server._tell_unserved_thread()
    an_hour_later(store)
    server._tell_unserved_thread()
    assert len(queue.calls) == 2
    assert len({nonce_of(text) for _, text in queue.calls}) == 2, "a nonce of its own each"


def test_a_server_without_codex_leaves_the_attempt_to_another(store, queue, monkeypatch):
    found = adapters.agent_command
    monkeypatch.setattr(adapters, "agent_command", lambda agent: adapters.AgentCommand(agent, "bare"))
    server._tell_unserved_thread()
    assert queue.calls == [] and sql(store, "SELECT * FROM thread_notices") == []
    monkeypatch.setattr(adapters, "agent_command", found)
    server._tell_unserved_thread()
    assert len(queue.calls) == 1


@pytest.fixture
def often(monkeypatch):
    monkeypatch.setattr(server, "_UNSERVED_CHECK_S", 0.01)


@pytest.mark.anyio
async def test_a_server_tells_threads_whatever_its_client(queue, often):
    async with anyio.create_task_group() as tg:
        wire = await serving(tg, channel.Pusher(poll_s=0.02))
        await wire.handshake(client="anything")
        await queue.wait(1, timeout=30)
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_slow_codex_queue_delays_no_mail_of_this_servers_own(
    store, queue, often, in_session, monkeypatch
):
    begun, release, over = threading.Event(), threading.Event(), []

    def slow(thread, text):
        begun.set()
        release.wait(20)
        over.append(thread)
        return {"ok": True}

    monkeypatch.setattr(adapters, "queue_codex", slow)
    assert server._announce_self() == LANE
    async with anyio.create_task_group() as tg:
        wire = await serving(tg, channel.Pusher(poll_s=0.02, fulfil=server._regain_lanes))
        await wire.handshake()
        try:
            with anyio.fail_after(30):
                while not begun.is_set():
                    await anyio.sleep(0.01)
            mail(store, LANE)
            await wire.next(is_push, timeout=30)
            assert not over, "the push waited for codex queue"
            assert not server._working, "an idle server looked busy, and is not replaced"
        finally:
            release.set()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_fault_while_telling_ends_neither_the_server_nor_the_telling(often, monkeypatch):
    serve, ended, rounds = server.serve_streams, [], []

    async def watched(*args):
        try:
            await serve(*args)
        except Exception as exc:  # noqa: BLE001 - judged below
            ended.append(exc)

    def broken():
        rounds.append(None)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(server, "serve_streams", watched)
    monkeypatch.setattr(server, "_tell_unserved_thread", broken)
    async with anyio.create_task_group() as tg:
        await serving(tg, channel.Pusher(poll_s=0.02))
        with anyio.move_on_after(30):
            while len(rounds) < 2 and not ended:
                await anyio.sleep(0.01)
        assert not ended and len(rounds) >= 2
        tg.cancel_scope.cancel()


def test_an_offline_test_cannot_reach_the_real_codex_queue(monkeypatch, _no_real_codex_queue):
    monkeypatch.setenv("HARDLINE_CODEX_CMD", os.devnull)  # nothing to run, were it let through
    with pytest.raises(AssertionError, match="real codex queue"):
        adapters.queue_codex(THREAD, "text")
    assert _no_real_codex_queue.pop()[1] == "queue"
