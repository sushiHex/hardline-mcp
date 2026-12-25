import os
import re
import sqlite3
from pathlib import Path

import pytest

from hardline_mcp import adapters, jobs, mailbox, procid, server, sessions, watch


def create(db):
    return jobs.create(
        agent="codex", requester="claude:role", label=None, request={}, db_path=db
    )


@pytest.mark.parametrize("listing", [False, True])
def test_reused_owner_pid_is_lost_without_affecting_new_instance(tmp_path, listing):
    db = tmp_path / "mb.db"
    old, new = create(db), create(db)
    assert jobs.get(new, db_path=db)["owner_key"] == procid.process_key(os.getpid())
    with mailbox._connect(db) as conn:
        conn.execute(
            "UPDATE jobs SET owner_key = 'previous-instance' WHERE job_id = ?", (old,)
        )
        conn.commit()
    rows = (
        jobs.listing_with_counts(db_path=db)[0]
        if listing
        else [jobs.get(old, db_path=db), jobs.get(new, db_path=db)]
    )
    states = {row["job_id"]: row["state"] for row in rows}
    assert states == {old: jobs.LOST, new: jobs.QUEUED}


def test_previous_owner_cannot_start_attach_or_finish(tmp_path):
    db = tmp_path / "mb.db"
    job_id = create(db)
    with mailbox._connect(db) as conn:
        conn.execute(
            "UPDATE jobs SET owner_key = 'previous-instance' WHERE job_id = ?",
            (job_id,),
        )
        conn.commit()
    assert jobs.mark_running(job_id, db_path=db) is False
    with mailbox._connect(db) as conn:
        conn.execute("UPDATE jobs SET state = 'running' WHERE job_id = ?", (job_id,))
        conn.commit()
    assert jobs.set_child_pid(job_id, 123, started_key="child", db_path=db) is False
    assert jobs.finish(job_id, result={"ok": True}, db_path=db) is False
    assert mailbox.inbox("claude:role", auto_ack=False, db_path=db)[0] == []


def test_work_owned_by_reused_pid_does_not_block_role(tmp_path):
    db = tmp_path / "mb.db"
    job_id = create(db)
    with mailbox._connect(db) as conn:
        conn.execute(
            "UPDATE jobs SET owner_key = 'previous-instance' WHERE job_id = ?",
            (job_id,),
        )
        conn.commit()
    claimed = sessions.claim(
        agent="claude", label="role", pid=os.getpid() + 10000, db_path=db
    )
    assert claimed["ok"] is True


@pytest.mark.parametrize("host_state", [procid.DEAD, procid.UNKNOWN])
def test_orphan_server_lifetime_follows_host(tmp_path, monkeypatch, host_state):
    db = tmp_path / "mb.db"
    host_pid = os.getpid() + 10000
    state = [procid.ALIVE]
    monkeypatch.setattr(
        sessions,
        "instance_state",
        lambda pid, key: state[0] if pid == host_pid else procid.ALIVE,
    )
    sessions.register(
        agent="codex", lane="codex:role", host_pid=host_pid, host_key="host", db_path=db
    )
    mailbox.send("claude", "codex:role", "waiting", db_path=db)
    state[0] = host_state
    target = watch.Target(
        db, "codex", owner_pid=os.getpid(), owner_key=procid.process_key(os.getpid())
    )
    error = watch.TargetLost if host_state == procid.DEAD else watch.Unavailable
    with pytest.raises(error):
        watch.read_pending(target)
    holders = sessions.holders("codex:role", db_path=db)
    if host_state == procid.DEAD:
        assert holders == []
        assert sessions.granted(["codex:role"], db_path=db) == ()
        assert (
            sessions.register(
                agent="codex",
                lane="codex:role",
                host_pid=host_pid,
                host_key="host",
                db_path=db,
            )["ok"]
            is False
        )
        assert sessions.live(db_path=db) == []
    else:
        assert holders[0]["liveness"] == procid.UNKNOWN
        assert (
            sessions.claim(agent="codex", label="role", pid=host_pid + 1, db_path=db)[
                "ok"
            ]
            is False
        )


def test_prune_preserves_replaced_host_identity(tmp_path, monkeypatch):
    db = tmp_path / "mb.db"
    sessions.register(agent="codex", lane="codex:role", db_path=db)

    def probe_and_replace(row, probe=None):
        with mailbox._connect(db) as conn:
            conn.execute("UPDATE agent_sessions SET host_pid = 456, host_key = 'new'")
            conn.commit()
        return procid.DEAD

    monkeypatch.setattr(sessions, "_state", probe_and_replace)
    sessions.live(db_path=db)
    with mailbox._connect(db) as conn:
        rows = conn.execute("SELECT host_key FROM agent_sessions").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "new"


@pytest.mark.parametrize("listing", [False, True])
def test_lost_resolution_only_updates_probed_identity(tmp_path, monkeypatch, listing):
    db = tmp_path / "mb.db"
    job_id = create(db)

    def probe_and_replace(pid, key):
        with mailbox._connect(db) as conn:
            conn.execute(
                "UPDATE jobs SET owner_key = 'replacement' WHERE job_id = ?", (job_id,)
            )
            conn.commit()
        return procid.DEAD

    monkeypatch.setattr(jobs, "instance_state", probe_and_replace)
    row = jobs.listing_with_counts(db_path=db)[0][0] if listing else jobs.get(job_id, db_path=db)
    assert row["state"] == jobs.QUEUED
    assert row["owner_key"] == "replacement"


def test_legacy_refresh_keeps_host_binding(tmp_path):
    db = tmp_path / "mb.db"
    pid, key = os.getpid(), procid.process_key(os.getpid())
    sessions.register(
        agent="codex", lane="codex:role", host_pid=pid, host_key=key, db_path=db
    )
    sessions.register(agent="codex", lane="codex:role", db_path=db)
    row = sessions.live(db_path=db)[0]
    assert row["host_pid"] == pid and row["host_key"] == key


@pytest.mark.parametrize("known_at_creation", [True, False])
def test_verified_owner_token_survives_later_probe_failure(
    tmp_path, monkeypatch, known_at_creation
):
    db = tmp_path / "mb.db"
    key = procid.process_key(os.getpid())
    monkeypatch.setattr(
        procid, "process_key", lambda pid: key if known_at_creation else None
    )
    job_id = create(db)
    if not known_at_creation:
        monkeypatch.setattr(procid, "process_key", lambda pid: key)
        assert jobs.mark_running(job_id, db_path=db)
    monkeypatch.setattr(procid, "process_key", lambda pid: None)
    monkeypatch.setattr(jobs, "process_key", lambda pid: None)
    if known_at_creation:
        assert jobs.mark_running(job_id, db_path=db)
    assert jobs.set_child_pid(job_id, 123, started_key="child", db_path=db)
    assert jobs.finish(job_id, result={"ok": True, "reply": "preserved"}, db_path=db)
    with mailbox._connect(db) as conn:
        row = conn.execute(
            "SELECT state, owner_key FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["state"] == jobs.COMPLETED and row["owner_key"] == key
    assert len(mailbox.inbox("claude:role", auto_ack=False, db_path=db)[0]) == 1


def test_cached_identity_changes_with_process_pid(monkeypatch):
    monkeypatch.setattr(procid.os, "getpid", lambda: 10001)
    monkeypatch.setattr(procid, "process_key", lambda pid: str(pid))
    assert procid.current_identity() == (10001, "10001")
    monkeypatch.setattr(procid.os, "getpid", lambda: 10002)
    assert procid.current_identity() == (10002, "10002")


def test_session_refresh_retains_verified_identity_during_probe_failure(
    tmp_path, monkeypatch
):
    db = tmp_path / "mb.db"
    key = procid.process_key(os.getpid())
    sessions.register(agent="codex", lane="codex:role", db_path=db)
    monkeypatch.setattr(procid, "process_key", lambda pid: None)
    monkeypatch.setattr(sessions, "process_key", lambda pid: None)
    sessions.register(agent="codex", lane="codex:role", db_path=db)
    assert sessions.granted(["codex:role"], db_path=db) == ("codex:role",)
    with mailbox._connect(db) as conn:
        assert (
            conn.execute("SELECT process_key FROM agent_sessions").fetchone()[0] == key
        )


def test_registration_retains_captured_host_after_reparenting(monkeypatch, tmp_path):
    monkeypatch.setenv("HARDLINE_DB", str(tmp_path / "mb.db"))
    monkeypatch.setenv("HARDLINE_AGENT", "codex")
    monkeypatch.setenv("HARDLINE_AGENT_LABEL", "role")
    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10001)
    monkeypatch.setattr(
        procid,
        "image_name",
        lambda pid: {10001: "wrapper", 10002: "codex.exe"}.get(pid),
    )
    monkeypatch.setattr(
        procid,
        "parent_pid_of",
        lambda pid: 10001 if pid == os.getpid() else (10002 if pid == 10001 else None),
    )
    monkeypatch.setattr(procid, "identity_token", lambda pid, key: "token")
    monkeypatch.setattr(procid, "process_key", lambda pid: f"key-{pid}")
    monkeypatch.setattr(sessions, "instance_state", lambda *args: procid.ALIVE)
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    assert adapters.host_identity() == {"host_pid": 10002, "host_key": "key-10002"}
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10003)
    server._announce_self()
    row = sessions.live()[0]
    assert row["host_pid"] == 10002 and row["host_key"] == "key-10002"


def test_anchor_retains_verified_host_token_after_probe_failure(tmp_path, monkeypatch):
    db = tmp_path / "mb.db"
    real_probe = procid.process_key
    host_pid = 10001
    probes = []

    def probe(pid):
        if pid != host_pid:
            return real_probe(pid)
        probes.append(pid)
        return "host" if len(probes) == 1 else None

    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: host_pid)
    monkeypatch.setattr(procid, "image_name", lambda pid: "codex.exe")
    monkeypatch.setattr(
        procid, "parent_pid_of", lambda pid: 10001 if pid == os.getpid() else None
    )
    monkeypatch.setattr(procid, "process_key", probe)
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    host = adapters.host_identity()
    assert host == {"host_pid": host_pid, "host_key": "host"}
    assert adapters.parent_lane_suffix().endswith(
        procid.identity_token(host_pid, "host")
    )
    assert sessions.register(agent="codex", lane="codex:role", db_path=db, **host)["ok"]
    # A later occupant of the same PID must not keep the original host's lanes.
    monkeypatch.setattr(
        procid,
        "process_key",
        lambda pid: "replacement" if pid == host_pid else real_probe(pid),
    )
    assert sessions.granted(["codex:role"], db_path=db) == ()
    assert sessions.live(db_path=db) == []


@pytest.mark.parametrize("later_parent", [None, 99999])
def test_host_selection_never_rewalks_wrappers(tmp_path, monkeypatch, later_parent):
    db = tmp_path / "mb.db"
    walks = []

    def parent_of(pid):
        walks.append(pid)
        if pid == 10001:
            return 10002
        return None

    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10001)
    monkeypatch.setattr(procid, "parent_pid_of", parent_of)
    monkeypatch.setattr(
        procid,
        "image_name",
        lambda pid: {10001: "wrapper", 10002: "codex.exe"}.get(pid),
    )
    monkeypatch.setattr(procid, "process_key", lambda pid: f"key-{pid}")
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    captured = procid.ancestry_snapshot(10001, depth=3)
    monkeypatch.setattr(procid, "ancestry_snapshot", lambda *args, **kwargs: captured)
    monkeypatch.setattr(procid, "parent_pid_of", lambda pid: later_parent)
    host = adapters.host_identity()
    assert host == {"host_pid": 10002, "host_key": "key-10002"}
    assert sessions.register(agent="codex", lane="codex:role", db_path=db, **host)["ok"]
    # The wrapper can exit while the actual agent host remains alive.
    monkeypatch.setattr(
        procid, "_pid_state", lambda pid: procid.DEAD if pid == 10001 else procid.ALIVE
    )
    assert sessions.granted(["codex:role"], db_path=db) == ("codex:role",)


def test_ancestry_stops_when_a_process_changes_during_capture(monkeypatch):
    key = ["original"]

    def image(pid):
        key[0] = "replacement"
        return "codex.exe"

    monkeypatch.setattr(procid, "process_key", lambda pid: key[0])
    monkeypatch.setattr(procid, "image_name", image)
    monkeypatch.setattr(procid, "parent_pid_of", lambda pid: 10002)
    assert procid.ancestry_snapshot(10001) == [procid.Ancestor(10001, "", "original")]


def test_missing_host_name_retains_captured_identity(monkeypatch):
    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10001)
    monkeypatch.setattr(procid, "process_key", lambda pid: "host")
    monkeypatch.setattr(procid, "image_name", lambda pid: None)
    monkeypatch.setattr(
        procid, "parent_pid_of", lambda pid: 10001 if pid == os.getpid() else None
    )
    assert adapters.host_identity() == {"host_pid": 10001, "host_key": "host"}


def test_known_host_survives_an_unverifiable_wrapper(monkeypatch):
    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10001)
    monkeypatch.setattr(
        procid,
        "ancestry_snapshot",
        lambda *args, **kwargs: [
            procid.Ancestor(10001, "wrapper", None),
            procid.Ancestor(10002, "codex.exe", "host"),
        ],
    )
    assert adapters.host_identity() == {"host_pid": 10002, "host_key": "host"}
    assert adapters.parent_agent() == "codex"
    assert adapters.parent_lane_suffix() == ""


@pytest.mark.parametrize("later_parent", [None, 99999])
def test_ancestry_rejects_a_changed_parent_edge(monkeypatch, later_parent):
    reads = []

    def parent_of(pid):
        reads.append(pid)
        if pid == 10001:
            return 10002 if reads.count(pid) == 1 else later_parent
        return None

    monkeypatch.setattr(procid, "parent_pid_of", parent_of)
    monkeypatch.setattr(
        procid, "image_name", lambda pid: "wrapper" if pid == 10001 else "codex.exe"
    )
    monkeypatch.setattr(procid, "process_key", lambda pid: f"key-{pid}")
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    assert procid.ancestry_snapshot(10001) == [
        procid.Ancestor(10001, "wrapper", "key-10001")
    ]


@pytest.mark.parametrize(
    "child_key,parent_key", [("100", "200"), ("1:100", "1:200"), ("1:999", "2:0")]
)
def test_ancestry_rejects_a_parent_born_after_its_child(
    monkeypatch, child_key, parent_key
):
    # Windows can keep reporting an exited parent's old PID even after reuse.
    monkeypatch.setattr(
        procid,
        "parent_pid_of",
        lambda pid: 10001 if pid == os.getpid() else (10002 if pid == 10001 else None),
    )
    monkeypatch.setattr(
        procid, "image_name", lambda pid: "wrapper" if pid == 10001 else "codex.exe"
    )
    monkeypatch.setattr(
        procid, "process_key", lambda pid: child_key if pid == 10001 else parent_key
    )
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    assert procid.ancestry_snapshot(10001) == [
        procid.Ancestor(10001, "wrapper", child_key)
    ]


def test_anchor_rejects_a_reused_initial_parent_pid(monkeypatch):
    child = os.getpid()
    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10002)
    monkeypatch.setattr(procid, "current_identity", lambda: (child, "100"))
    monkeypatch.setattr(
        procid, "parent_pid_of", lambda pid: 10002 if pid == child else None
    )
    monkeypatch.setattr(procid, "image_name", lambda pid: "codex.exe")
    monkeypatch.setattr(
        procid, "process_key", lambda pid: "100" if pid == child else "200"
    )
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    assert adapters.host_identity() == {"host_pid": None, "host_key": None}
    assert adapters.parent_agent() is None
    assert adapters.parent_lane_suffix() == ""


@pytest.mark.parametrize("host_key,expected_agent", [("50", "codex"), ("200", None)])
def test_unknown_wrapper_retains_verified_descendant_creation_bound(
    monkeypatch, host_key, expected_agent
):
    child = os.getpid()
    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: 10001)
    monkeypatch.setattr(procid, "current_identity", lambda: (child, "100"))
    monkeypatch.setattr(
        procid, "parent_pid_of", lambda pid: {child: 10001, 10001: 10002}.get(pid)
    )
    monkeypatch.setattr(
        procid, "image_name", lambda pid: "wrapper" if pid == 10001 else "codex.exe"
    )
    monkeypatch.setattr(
        procid, "process_key", lambda pid: {child: "100", 10002: host_key}.get(pid)
    )
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    assert adapters.parent_agent() == expected_agent
    expected_pid = 10002 if expected_agent else 10001
    assert adapters.host_identity()["host_pid"] == expected_pid


def test_unverified_host_remains_unknown_until_confirmed_dead(tmp_path, monkeypatch):
    db = tmp_path / "mb.db"
    host_pid = os.getpid() + 10000
    state = [procid.ALIVE]
    monkeypatch.setattr(
        sessions,
        "instance_state",
        lambda pid, key: state[0] if pid == host_pid else procid.ALIVE,
    )
    assert sessions.register(
        agent="codex", lane="codex:role", host_pid=host_pid, host_key=None, db_path=db
    )["ok"]
    mailbox.send("claude", "codex:role", "pending", db_path=db)
    assert sessions.live(db_path=db)[0]["liveness"] == procid.UNKNOWN
    assert not sessions.claim(
        agent="codex", label="role", pid=host_pid + 1, db_path=db
    )["ok"]
    target = watch.Target(
        db, "codex", owner_pid=os.getpid(), owner_key=procid.process_key(os.getpid())
    )
    with pytest.raises(watch.Unavailable):
        watch.read_pending(target)
    state[0] = procid.DEAD
    with pytest.raises(watch.TargetLost):
        watch.read_pending(target)
    assert sessions.live(db_path=db) == []


def test_additive_identity_migration_keeps_old_writers_compatible(tmp_path):
    db = tmp_path / "old.db"
    old_schema = mailbox._SCHEMA.replace("    owner_key    TEXT,\n", "").replace(
        "    host_pid    INTEGER,\n    host_key    TEXT,\n", ""
    )
    with sqlite3.connect(db) as conn:
        conn.executescript(old_schema)
        conn.execute(
            "INSERT INTO jobs(job_id,agent,requester,state,request,owner_pid,created_at) "
            "VALUES('old','codex','claude','queued','{}',?,'t')",
            (os.getpid(),),
        )
        conn.commit()
    assert jobs.get("old", db_path=db)["state"] == jobs.QUEUED
    assert jobs.get("old", db_path=db)["owner_key"] is None
    assert jobs.mark_running("old", db_path=db)
    assert jobs.get("old", db_path=db)["owner_key"] == procid.process_key(os.getpid())
    with sqlite3.connect(db) as conn:
        # An already running older revision can still insert using its old column list.
        conn.execute(
            "INSERT INTO agent_sessions(pid,lane,agent,process_key,started_at,last_seen,claimed_at) "
            "VALUES(?,'codex:legacy','codex',?,'t','t','t')",
            (os.getpid(), procid.process_key(os.getpid())),
        )
        conn.commit()
    target = watch.Target(
        db, "codex", owner_pid=os.getpid(), owner_key=procid.process_key(os.getpid())
    )
    assert watch.read_pending(target) is False
    assert sessions.holders("codex:legacy", db_path=db)[0]["host_pid"] is None


_PRE_IDENTITY_SCHEMA = mailbox._SCHEMA.replace("    owner_key    TEXT,\n", "").replace(
    "    host_pid    INTEGER,\n    host_key    TEXT,\n", ""
)


def _rebuilt_by_an_older_revision(db, schema=_PRE_IDENTITY_SCHEMA):
    """The store is deleted under the fleet and an older revision rebuilds it
    first: populated, so a process that initialized the old file skips it."""
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(f"{db}{suffix}")
        except FileNotFoundError:
            pass
    with sqlite3.connect(db) as conn:
        conn.executescript(schema)
        conn.execute("INSERT INTO messages(sender,recipient,body,created_at) VALUES('a','b','c','t')")
    conn.close()


def _without(column):
    schema, removed = re.subn(rf"\n\s+{column}\s+\w+,", "", mailbox._SCHEMA)
    assert removed == 1, column
    return schema


def _tables():
    raw = sqlite3.connect(":memory:")
    raw.executescript(mailbox._SCHEMA)
    names = raw.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    raw.close()
    return [name for (name,) in names]


@pytest.mark.parametrize(
    "table, schema",
    [
        *((t, _without(c)) for t, columns in mailbox._ADDED_COLUMNS.items() for c in columns),
        *((t, mailbox._SCHEMA + f"DROP TABLE {t};") for t in _tables() if t != "messages"),
    ],
    ids=[
        *(c for columns in mailbox._ADDED_COLUMNS.values() for c in columns),
        *(f"no-{t}" for t in _tables() if t != "messages"),
    ],
)
def test_one_connection_restores_whatever_a_rebuild_left_out(tmp_path, table, schema):
    db = tmp_path / "mb.db"
    mailbox.send("a", "b", "c", db_path=db)
    _rebuilt_by_an_older_revision(db, schema)

    mailbox.send("a", "b", "c", db_path=db)
    raw = sqlite3.connect(db)
    present = {row[1] for row in raw.execute(f"PRAGMA table_info({table})")}
    raw.close()
    assert present and set(mailbox._ADDED_COLUMNS.get(table, ())) <= present


def test_a_cached_process_survives_an_older_revisions_rebuild(tmp_path):
    db = tmp_path / "mb.db"
    assert sessions.register(agent="codex", lane="codex:one", db_path=db)["ok"]
    _rebuilt_by_an_older_revision(db)

    try:
        registered = sessions.register(agent="codex", lane="codex:one", db_path=db)["ok"]
    except sqlite3.OperationalError as exc:  # the defect: "no such column: host_pid"
        registered = exc
    assert registered is True
    assert jobs.get(create(db), db_path=db)["owner_key"] == procid.process_key(os.getpid())


def test_a_store_initialization_cannot_repair_fails_where_it_is_opened(tmp_path, monkeypatch):
    db = tmp_path / "mb.db"
    mailbox.send("a", "b", "c", db_path=db)
    _rebuilt_by_an_older_revision(db)
    monkeypatch.setattr(mailbox, "_add_missing_columns", lambda conn: None)

    with pytest.raises(sqlite3.OperationalError, match="still lacks what it needs"):
        mailbox.send("a", "b", "c", db_path=db)


def _process_table(monkeypatch, chain):
    """This process under ``chain``, (image, pid) pairs from its parent upward,
    walked by the real ``ancestry_snapshot``. Each ancestor is older than the
    one below it, as a real chain is."""
    me = os.getpid()
    pids = [me] + [pid for _, pid in chain]
    parents = dict(zip(pids, pids[1:]))
    images = dict((pid, image) for image, pid in chain)
    keys = {pid: f"1:{100000 - pid}" for pid in pids[1:]} | {me: "2:0"}
    monkeypatch.setattr(adapters, "_session_anchor", [])
    monkeypatch.setattr(adapters.os, "getppid", lambda: pids[1])
    monkeypatch.setattr(procid, "current_identity", lambda: (me, keys[me]))
    monkeypatch.setattr(procid, "parent_pid_of", parents.get)
    monkeypatch.setattr(procid, "image_name", images.get)
    monkeypatch.setattr(procid, "process_key", keys.get)
    monkeypatch.setattr(procid, "_pid_state", lambda pid: procid.ALIVE)
    return keys


def test_the_console_script_launcher_is_not_the_session(monkeypatch):
    """pip's ``hardline-mcp.exe`` is every Windows server's parent (#87). Read
    as a hardline above this one, it made every session nested: no agent, and
    the launcher, which dies with the server, recorded as the host, so a host
    exit could never end a lingering server's ownership."""
    keys = _process_table(
        monkeypatch,
        [("hardline-mcp.exe", 10001), ("claude.exe", 10002), ("pwsh.exe", 10003)],
    )
    assert adapters.parent_agent() == "claude"
    assert adapters.host_identity() == {"host_pid": 10002, "host_key": keys[10002]}
    # The address still names this server's own launcher, as it did.
    token = procid.identity_token(10001, keys[10001])
    assert adapters.parent_lane_suffix() == f"{Path.cwd().name}.{token}"


def test_codex_threads_under_one_daemon_share_a_host_not_a_lane(monkeypatch):
    """Every Codex thread the app-server daemon runs is a child of the one
    daemon, so only the launcher tells two of them apart."""
    seen = []
    for launcher in (10001, 10011):
        _process_table(monkeypatch, [("hardline-mcp.exe", launcher), ("codex.exe", 19844)])
        seen.append((adapters.parent_agent(), adapters.host_identity()["host_pid"]))
        seen.append(adapters.parent_lane_suffix())
    assert seen[0] == seen[2] == ("codex", 19844)
    assert seen[1] and seen[3] and seen[1] != seen[3]


def test_a_hardline_an_agent_child_starts_is_still_nested(monkeypatch):
    """Two launchers, the outer server and its front sit between a nested
    hardline and the agent child that started it from its shell: the walk must
    reach the outer launcher."""
    _process_table(
        monkeypatch,
        [
            ("hardline-mcp.exe", 10001),
            ("pwsh.exe", 10002),
            ("codex.exe", 10003),
            ("python.exe", 10004),
            ("python.exe", 10005),
            ("hardline-mcp.exe", 10006),
            ("claude.exe", 10007),
        ],
    )
    assert adapters.parent_agent() is None
    assert adapters.parent_lane_suffix() == ""
    assert adapters.host_identity()["host_pid"] == 10001


def test_a_posix_hardline_under_a_fronted_server_is_nested(monkeypatch):
    """No launcher there: the agent child, its wrapper, the outer server, and
    the front whose name says what it is."""
    _process_table(
        monkeypatch,
        [("codex", 10001), ("node", 10002), ("python3", 10003), ("hardline-mcp", 10004)],
    )
    assert adapters.parent_agent() is None
    assert adapters.parent_lane_suffix() == ""


def test_an_unrecognised_host_leaves_the_launcher_as_host(monkeypatch):
    """Claude Code's updater renames its running exe. Whatever sits above the
    launcher is not adopted as host on a guess: a short-lived spawner there
    would read DEAD and strip a live server's lanes."""
    _process_table(
        monkeypatch,
        [
            ("hardline-mcp.exe", 10001),
            ("claude.exe.old.1792003940764.5768", 10002),
            ("pwsh.exe", 10003),
        ],
    )
    assert adapters.parent_agent() is None
    assert adapters.host_identity()["host_pid"] == 10001


def test_a_posix_hardline_parent_is_an_outer_server(monkeypatch):
    """A shebang script's /proc comm is its own name, so on POSIX a
    ``hardline-mcp`` parent is a real outer server, not a launcher to see past."""
    _process_table(monkeypatch, [("hardline-mcp", 10001), ("claude", 10002)])
    assert adapters.parent_agent() is None
    assert adapters.parent_lane_suffix() == ""


def test_a_farther_agent_is_not_adopted_as_host(monkeypatch):
    """Past the launcher the host search reaches no farther than it does
    without one: a Claude run as node from a Codex shell must not die with
    that Codex."""
    _process_table(
        monkeypatch,
        [
            ("hardline-mcp.exe", 10001),
            ("node.exe", 10002),
            ("pwsh.exe", 10003),
            ("codex.exe", 10004),
        ],
    )
    assert adapters.parent_agent() is None
    assert adapters.host_identity()["host_pid"] == 10001


def test_a_process_known_by_its_parent_cannot_declare_another_agent(monkeypatch):
    """Once a Windows Codex is recognised and registers on its own, declaring
    itself Claude would leave its Codex row advertised but unconsumable."""
    monkeypatch.delenv("HARDLINE_AGENT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    adapters.reset_claimed_lanes()
    _process_table(monkeypatch, [("hardline-mcp.exe", 10001), ("codex.exe", 10002)])
    assert adapters.declaration_conflict("claude")
    assert adapters.declaration_conflict("codex") is None
