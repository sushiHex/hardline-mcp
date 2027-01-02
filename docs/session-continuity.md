# Session continuity — names that outlive a process (#39)

## Problem

A lane is held by a hardline **process**, but Claude Code can move a conversation to a new one. Moving a conversation to the background (the left arrow, `/bg`) forks it into a new host: `claude.exe --session-id <new> --fork-session --resume <old transcript>`. The new hardline process derives a **different** lane from the new session id. On 2.1.287 the original host stayed alive as a viewer, and its hardline stayed connected, so the old lane stayed held, unread, until that window closed. On 2.1.296, in the one run measured ([below](#the-move-live-2026-10-13-claude-code-21296-windows)), `/bg` freed the terminal and the old host exited at once, so the old lane was free immediately. Either way, mail sent to the old lane waits there until the conversation asks for it.

## Evidence (verified 2026-10-01, Claude Code 2.1.287, Windows)

| Signal | Available? |
|---|---|
| The old holder exiting, so its process (and host) is DEAD | yes, and it's positive evidence |
| A parent id for a fork, via env, transcript metadata or hook input | **no**; only the host's undocumented command line has it |
| SessionEnd when a conversation moves to the background | **no**; it fired only at window close (move 03:14:44, `SessionEnd:other` 03:23:28) |
| Telling a move from a copy (`/fork` and `/branch` also fork) | **no** |

## Design: wait for the name, don't take it

Nothing can tell a conversation that moved away from a copy that is still being read. So a live holder's name is never transferred, and the rule *absence is not evidence* stands unchanged. What changes is that a refused claim can **wait**:

- **Asking.** `register_session(label, wait=True)`: when the claim is refused because of a live or unknown holder, or work still owed to the name, the claim is kept pending in this process. The result stays `ok: false` (`status: "pending"`), so no caller can mistake it for ownership.
- **Fulfilment.** Pending claims are retried through the same `register_session` path, under the same atomic ownership rule. This happens on the heartbeat (tool calls), on `list_agents`, and every 15 s in the wake loop, so an idle session is not left waiting. When the holder is DEAD, the claim is granted with its unread backlog.
- **The session's own lane.** A reconnect can start the new server before the old one exits, and the derived lane is refused then. The wake loop retries the session's own registration the same way while it is failing, so the session takes its lane, and wakes for its mail, once the old server is gone.
- **Cancelling and lifetime.** `release_session` cancels a pending claim. It lives in memory only, ends with its process, and counts toward `MAX_CLAIMED_LANES`.
- **The trigger.** The server's MCP `instructions`, which reach every connected model, say: *if an earlier hardline result shows a lane you no longer hold, call `register_session(label=<that lane>, wait=true)` once.* The name is public, so no secret is involved, and the conversation's own transcript carries it across the fork.

A moved conversation therefore gets its old address back, with nothing lost and no overlap, the moment the old window closes.

## The move, live (2026-10-13, Claude Code 2.1.296, Windows)

An interactive session in a fresh directory, driven through a ConPTY:
- `/bg` printed `backgrounded · <id>` and freed the terminal. The old host and its hardline exited at once. The background host ran the fork command line above, under a new supervisor process.
- The background session took a turn from the `SessionStart` `fork` hook below. It called `list_agents`, then `register_session(label=<old lane>, wait=true)`, which was granted at once, since the holder was gone, with `inherited_unread: 1`.
- Mail sent to the old lane a second earlier reached it through its inbox notice. It read with the receipt and acked, 7 s after the send.

Nothing in hardline gives it that turn. No process holds the old lane, so no server wakes for its mail, and the MCP instructions reach a model only when it takes a turn.

## A turn for a moved conversation: the fork hook

A conversation sent to the background is idle. A `SessionStart` hook with matcher `fork` and `asyncRewake` gives it a turn: exit code 2 hands the hook's stderr to the model. In `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [{
      "matcher": "fork",
      "hooks": [{
        "type": "command",
        "command": "python",
        "args": ["-I", "-c", "import sys; sys.stderr.write('[hardline] This conversation was just forked or moved to a new session, which starts with a new hardline address. If it uses hardline: call list_agents; if an earlier hardline result here shows a lane you no longer hold and you still answer to it (not one you released), call register_session(label=<that lane without the agent prefix>, wait=true) once.'); sys.exit(2)"],
        "asyncRewake": true
      }]
    }]
  }
}
```

It carries the MCP instructions' own condition, "and you still answer to it", so a name the conversation released is not asked for again. `/fork` and `/branch` fire it too. A copy then waits for the original's lane, and once the original exits the lane goes to whichever waiting copy is granted it first, with its backlog; nothing designates a successor. A conversation that doesn't use hardline spends one short turn on it.

## Names held before: tell, don't restore

A relaunch or an `/mcp` reconnect keeps the conversation id but starts a new hardline. The derived lane comes back by itself; a name the conversation claimed does not, since claims live in their process. Before this, only the model's own reading of its transcript recovered one.

`hints` records, at each successful grant, which conversation (full `CLAUDE_CODE_SESSION_ID`) now holds the name, and which process granted it, in a table of its own (`lane_hints`). On current code, the next grant of that name replaces the row. A claimant with no conversation id (Codex, Hermes), or an automatic grant, only clears it. The granting process's release removes it, and the table is bounded. Older revisions write and clear nothing, so their hints can go stale, which costs only advice. A restarted conversation is then told:
- `list_agents().you.previously_held`, with unread counts, and `inbox` for those with mail. Only names of the agent this process serves are listed.
- A wake when newer mail arrives at such a name, through the same notice or push as its own mail. It's tracked apart from that mail, so a later reclaim is still announced, and it shares the one-outstanding-notice gate.

The conversation decides. `register_session(..., wait=true)` asks under the ordinary rule; `release_session` forgets a hint it does not want. Nothing is claimed, routed or read on a hint's behalf, so a stale hint costs a suggestion and never a name.

## Review record (gpt-6-astra, two rounds)

**Adopted:**
- **The secret was rejected as evidence.** A first draft proved continuity with a secret shown to the conversation. The review showed it proves possession, not identity: `/fork` copies, subagents and pasted output all pass, and spent secrets can be re-armed by ordinary reacquisition.
- **Durable intents were cut.** Keyed by host and session, they would have caused surprise renames, durable capacity accounting, cancellation across code revisions, and a waiting loser inheriting a role long after its task ended. Waiting is opt-in and process-local instead.
- **Pending stays `ok: false`.** `_register_session_impl` adopts the name locally whenever `ok` is true, and the tool contract says to check `ok`.
- **Fulfilment is serialized.** `_claim_mutex` serializes it against explicit claims and against the **whole** of `release_session`, not only pending-claim cancellation. Round 3 reproduced the gap: a fulfilment snapshots every held lane and re-claims them together with the awaited one, so a release landing between the snapshot and the write saw its lane written back.

**Deferred:**
- **Automatic restoration of runtime names after a same-host reconnect**, keyed by verified host plus session id. Superseded by [names held before](#names-held-before-tell-dont-restore), which tell rather than restore.

## Review record: names held before (Fable, gpt-6-astra, 2026-10-09)

A first design restored claimed names automatically at startup from a `lane_holders` table. Fable rejected it as the cut durable intents under a new name:
- its wait rule was always true, so a second window on one transcript would inherit the name and its mail when the first closed;
- replayed claims rename the process, because `lane_suffix` returns the last claim;
- old names refill the claim cap;
- a release on older code leaves a row that new code would restore;
- claiming before `anyio.run` delays the MCP handshake;
- a relaunch is a new host, so it lacks the verified-host evidence the deferral required.

Both reviewers chose hints instead. Astra's corrections are adopted:
- the field says what was held, not what may be reclaimed;
- the wake for such mail is tracked apart from announced mail;
- a hint is never turned into an automatic `register_session` by the instructions;
- release forgets a hint;
- recovery never initializes before serving, never fetches unclaimed bodies, and never fails a tool.

**Rejected:** restoring on a verified-host reconnect only. It's syntax-guarded rather than provenance-guarded, an immediate grant can lose to an exiting predecessor, and a release by older code can be replayed. A relaunch, the case actually hit, would need the hint anyway.

**Implementation review (Astra), all adopted:**
- **A grant generation is needed after all.** My claim that a release and a later grant of the same name can't interleave was false. The next claim needs only the registry row gone, and a second window on the same transcript can claim in the gap between the release committing and its hint delete. A hint therefore records its `writer` (the granting process's identity), and a release forgets only its own. Dismissal forgets whatever hint the conversation has for the name.
- **Hint reads are isolated from the wake.** A failed hint read had aborted the whole poll, and with it the mail the session holds.
- **The scan for mail at old names is one grouped read** of the newest id and count per name. A paged scan had stopped short and lost names past it. A name is told again only when newer mail arrives.
- **Automatic grants clear the hint for their name**, looking before taking the writer.
- **Hints are limited to the agent this process serves**, since `register_session` could ask only for that agent's name.

**Longer term:** both reviews point at the root cause, one name serving as process, conversation and role. That's a routing migration rather than a continuity fix, deferred against stated criteria in [stable instance addresses](architecture.md#decisions-and-what-was-rejected).

Also corrected in passing: the docs claimed acquisition needs positive evidence that nobody holds a lane. `sessions._refusal` grants when no registered holder and no live owed work exist, so an unregistered consumer with no jobs is invisible to it.

**Rejected:**
- **Parsing `--fork-session --resume` from the host command line.** It's undocumented and per-host, and it proves ancestry, not move-versus-copy.
- **A SessionEnd hook releasing the old lanes.** It does not fire on a move.

## A Codex session's address is its thread

A Codex server's own lane used to come from the process that launched it. Every reconnect or relaunch gave the session a new one, and mail sent to the old lane was read by nobody (#90). Its address is now `codex:<thread id>`, the whole id (#145). A resume keeps it, and a fork gets its own.

- **From when.** Codex names the thread in each call, not at startup. Every Codex tool call is attributed before its tool runs, except `session_start`, which does it itself. So a server starts on its launcher's lane, as before, and answers to the thread from its first call, or from its first turn where the `SessionStart` hook is configured. The launcher's lane stays held beside it, so mail already on its way there is still read, unless another session of the same launcher holds that lane.
- **A subagent** has a server and a thread id of its own, so it has its own address and every tool. Only the wake needs a top-level thread.
- **One server, one thread:** the first a call names, top-level or not, for as long as the server runs. A call naming any other is refused, whatever its tool, and so is a hook's. The first keeps its address, its mail and its wake.
- **A call that names no thread is not refused.** It uses the lanes the server already has: the launcher's, if no call ever named a thread. So a field that Codex renames can cost the stable address or the wake, not the mail.
- **Another live server on the same thread** keeps the address, by the ordinary ownership rule. The second one stays on its launcher's lane, its `registration_warning` names what it waits for, and it takes the address once the first has exited.
- **What goes there.** Async results and replies to a bare `from_agent`, also in a session that claimed a name. A `HARDLINE_AGENT_LABEL` keeps its precedence.
- **Another thread's id is not a name to claim.** A fork and a subagent read their parent's address in their own history, so `register_session` refuses a Codex session any thread's id but its own, also before its own is known. One that an older revision bound to a thread is not restored to it.
- **When its server has gone,** mail at a top-level thread's address is told to that thread, like mail at a name it claimed ([a name whose server has gone](codex-queue-wake.md#a-name-whose-server-has-gone)).

Older revisions share the store. A server running one answers to its launcher's lane and never reads mail sent to its thread's address; that mail waits for the thread's next server. It can still claim a name that looks like a thread's id. While it holds one, that thread's own server stays on its launcher's lane, as above. Mail left at a launcher's lane whose session is gone is not moved: claim that lane to read it.

## A Codex thread's names (2026-10-16)

A Codex session's names come back by themselves. Claude conversations still get advice only, as above.

**Why Codex, and why now.** A Codex session's hardline server changes with every restart or reconnect (one server per loaded thread), and its derived lane was parent-derived then, so it changed too. Its claimed names were lost every time, and Claude sessions addressing `codex:constructicon-wave` reached nobody until a human told the session to claim the name again. Its thread does not change: Codex puts the thread id in every `tools/call` `_meta`, a resume keeps it, and a fork makes a new one. So the name is bound to the thread, not to anything about the process.

**The record.** `thread_names` (`bindings.py`): one row per name, holding the thread it belongs to, its place in that thread's list (`seq`), and the server that last held it there `(pid, process_key)`. Only attributed actions write it:
- an explicit claim from a request on the wake's pinned top-level thread, for a Codex name, by a process with an identity token, binds the name to the thread (`bound_to_thread: true`);
- any other explicit claim unbinds it (`binding_note` says why);
- a release or a dismissal (`release_session` of a name not held) withdraws it, whoever wrote it for this thread;
- a restoration transfers it to the restoring server.

Automatic grants (startup, heartbeat, repair) never touch it, so a name another process merely re-acquired keeps its thread's claim; after that process exits, the thread's next server gets it back with its backlog, as a claim would. An explicit claim that cannot be attributed, including a repeated `register_session` from a subagent, does remove the binding: claim from the top-level thread to keep it.

**Restoration.** The wake's poll runs it, through `_regain_lanes`, never a tool. The first poll after the session's first hardline call surveys up to eight of the thread's bindings without the writer. A binding is restorable when its writer is verifiably DEAD, nothing else holds the name or owes work to it, it is not another thread's id, and this server has room. Restorable bindings are then claimed in one transaction under `_identity_lock`. Each candidate is validated again inside its own savepoint before anything is written for it. A refused candidate costs nothing. Capacity is spent only on names that add a list entry. Then every row is reranked and the bindings renumbered to this server's order. The local claim list is adopted after the commit.

Restored names form a run below the explicit claims, in durable order. The address is the last held lane, so a restart answers to the same name. More than eight names take one further fulfil per eight. `list_agents().you.restoration` reports what the last sweep found.

**Async admission.** This is for a server that could not get its thread's address. A dispatch whose result would go to the parent-derived lane is refused, retryably, while this thread has bindings this server does not hold. A later server of the thread is not guaranteed to hold that lane, so it might never read the result. The refusal names the lanes and two ways out: claim a name, or dismiss one with `release_session`. A server with a claimed name or a reproducible lane dispatches as before. The rule reads the table at that moment, under the same lock as recipient selection and `jobs.create`; another process binding after the read is accepted as the boundary.

**What it does not do.** Nothing happens before the session's first hardline call, or its first turn where the `SessionStart` hook is configured ("Pinned at the first turn" in [codex-queue-wake.md](codex-queue-wake.md)), so an idle resumed thread gets its names back only once mail to one of them, or to its own address, has started a turn there: any running server queues the notice for a lane whose server has gone ("A name whose server has gone" in the same document). That is what claiming a name in Codex allows, until `release_session`. Restored names reach `inbox` after the next eligible poll, not in the pinning call. Two live servers on one thread (a TUI and the desktop app) share the list, and the first eligible one wins a name. A grant by an older revision is invisible to the table. Existing names have no binding until they are claimed once on this revision. Consumption stays process-wide.

**When a Codex server is replaced (researched 2026-10-20 against `rust-v0.163.0`; not all observed).** A Codex server lives as long as its loaded thread, not its client:
- Resuming a loaded thread rejoins it, with the same MCP servers (`thread_processor.rs`, `resume_running_thread`). The exception: a resume with different settings while no other client is attached and the thread is idle cold-resumes it.
- A thread is unloaded once no client is attached and it is idle for `thread_unload_delay_secs` (default 1800 s, `thread_lifecycle.rs`). Its servers' job object is then closed, killing the hardline tree.
- The managed daemon's updater restarts the daemon at each Codex release, ending every server. Observed on 2026-10-15, after which the top-level threads got new servers within 15 s. `codex app-server daemon restart` does the same by hand.

So quitting and resuming a Codex session keeps its old hardline server, and its old code. Seen 2026-10-20: two top-level servers had run 2026-10-15's code for five days through daily use. A restored name returns when the server is replaced this way.

**A server that dies mid-session is not replaced over stdio** (seen 2026-12-22). Behind [the Codex bridge](codex-bridge.md) the next call starts another, which restores the thread's names as above.

**Embedded sessions (`--no-daemon`) are replaced at every relaunch.** Reloaded has launched every Codex tab with `--no-daemon` since 2026-10-24, so the TUI hosts its own servers and none of the above applies: each relaunch ends every top-level server and starts a new one, on the working tree's current code. On 2026-10-27 all 34 live servers had started on or after 2026-10-25. An idle resumed thread's names then wait for its first hardline call, which mail to one of them brings about ("What it does not do", above), or, with the `SessionStart` hook configured, for its first turn: the hook pins the new server and restores the names before the model is asked anything. One thing often makes that call: a notice the old server queued is durable in Codex's queue, so it starts on the resumed, idle thread, and its `inbox` call pins the new server, which then restores the names. Seen 2026-10-25T23:02Z: retro's resumed thread received the old server's notice 1 s after the new server started, and that call pinned it. Mail that came after the old server had gone had no such notice until 2027-01-01, when a resumed thread was found to have missed some. Evidence of it costing anything would be `unread_mail` listing a name bound in `thread_names` with no holder past the grace; on 2026-10-27 both bound names were held, with nothing unread.

**Design record.** The design took nine review rounds. Two first designs were rejected: restoring from `lane_hints`, which are lossy advice; and a writer-scoped table, where a stale binding survived a takeover. Seven Fable/Astra rounds followed, recorded in `research/codex-names/`. What changed shape along the way:
- per-request attribution, not the wake's pin;
- no stored intent to cancel;
- restored names as ordinary claims replayed in durable order;
- restoration only on the poll thread, which deleted every time-budget rule;
- admission reading one fact from the table instead of a restoration state machine.

Astra approved round 7 with seven must-fix changes, applied in the build:
- claim publication under `_identity_lock`;
- one identity for admission and dismissal;
- a release withdraws the pinned thread's binding;
- durable-first release;
- repair after a partial publication;
- honest scheduling and contention wording;
- regressions for each.

The implementation was then reviewed by both, and Astra reviewed the fixes once more. What the reviews found, and where it stands:
- **Adoption without the ownership rule, fixed.** A name already held here skipped the rule and its registry grant, though held here is memory, not a grant. Every candidate is now checked and granted.
- **Publication, fixed.** It is prepared before the commit and published origins first, each origins set rebound whole, so a fault part way leaves names unlisted rather than listed without their origin. The next attempt then adopts them again. An explicit claim of such a name before the repair clears its leftover origin, so it stays explicit.
- **Missing table, superseded.** A store with no binding table once reported `no binding table`. Opening a store now creates any table it lacks (`mailbox._connect`), so one an older revision rebuilt reads as having no bindings, which is true of it: those recorded before went with the old file.

Regressions, each with a `names-*` mutation case, cover:
- contested and grant-less adoption;
- a candidate refused after its writes;
- a publication fault and its repair;
- multi-name order across a restart;
- a dispatch and a claim interleaved by events, for explicit and fulfilled claims;
- both two-restart variants, the second with S1 admitting the job before it dies;
- paging, dismissal, a dead host, and discovery without a declared agent.

Deferred, as reporting nits:
- a held release that fails raises, where a pending one returns `ok: false`;
- `restored` lists lanes without their unread counts;
- dismissing a name another live server holds does not say that server keeps it.

## A server that is replaced while you work

An agent keeps the stdio server it started until its user reconnects it, so a merged fix used to reach a session only then, and of 20 live servers 16 ran a two-day-old revision (2026-12-24). A Claude Code session on a checkout now starts a small process, the **front** (`front.py`), which keeps the agent's pipes and runs the real server behind them.

- **The session is the front, in every record.** The server is told the front's pid and creation key and answers with them (`procid.serve_as`). Registry rows, job ownership, delivery facts and a Monitor's `--owner-pid` name the process that lives through a swap, so no lane is ever free, and two servers side by side are one holder.
- **The offer.** Each minute (the first after a random wait) the server looks whether its branch moved. If it holds nothing that only it knows, it offers to be replaced, once per revision: no tool body running, no background job, no owed write, no claimed, awaited or declared name, no notice whose receipt is out, and no unread mail that a new server would announce again. Its wake rests meanwhile.
- **The swap.** With every client request answered, the front starts a new server, replays the client's own `initialize` to it, and lets the old one go only when the new one has answered with the same protocol version and capabilities. Otherwise it ends the new one and the old one goes on. Requests that arrive meanwhile wait. The client then gets `notifications/tools/list_changed`.

**What it is not.** It carries no state across: a session that holds something keeps its server and gets the `revision_note` as before. Codex, Hermes, the bridge's workers and an install from PyPI are served directly. A Claude session woken by channel push, or not at all, has a front whose server never offers. The front itself is the one part a swap does not renew, so what it and a server say to each other (`serve --session`, the offer) may be added to, never changed.

**Which code runs.** Whatever the checkout holds at that moment, as for any new session, so keep unfinished work in a worktree. `hardline-mcp serve` turns it off.

**Verified live (2026-12-24, Claude Code 2.1.358, Windows).** In one `claude -p` session kept open over `stream-json`, with an isolated checkout and store, the code changed between two turns while the session said nothing. The second turn ran the new revision under the same pid, and called a tool that only the new revision has: Claude Code follows `list_changed`. The front costs about 17 MB and, on a machine at full load, a second at startup. Under a launcher installed before `cli:main` was its target it costs 57 MB, since that one loads the whole server: with every session closed, `python -m pip install -e .` makes a new one.

**Review record (gpt-6.3-astra, 2026-12-24, two rounds on the design, two on the code).** The first design registered the server itself. It was rejected: the lane was free between two servers, an armed Monitor died with the old pid, and the old server was gone before the new one had proven itself. Registering the front answers all three. The second round found that a new server which registers and then fails would have unregistered the session at exit, so a server behind a front never does; a reader prunes the row once the front is gone. Rejected from the second round:
- *a request admitted after the offer can be cancelled, answered, and missed.* The offer and every answer leave on one ordered stream, so the front reads the offer first and still counts that request as unanswered;
- *explicit resume and retire messages for the wake.* It rests longer than a swap can take. The price is that an offer the front refuses, because a request came in within those milliseconds or the new code does not start, delays the session's next notice by up to 90 s, and is not repeated until the branch moves again;
- *checking the branch again at the swap.* A checkout switched in those milliseconds would load as it does on any reconnect.

The review of the code found that a cancelled call could leave a body still to run uncounted, that a client leaving during an offer left a server nobody would end, that a malformed answer ended the front, that a server which failed left its revision on record, and that a deadline striking as the answer came ended the server just accepted: all fixed. Rejected: *a readiness acknowledgement after `initialize`.* A server that answers and then hangs would win the swap, as it would a reconnect.

**When the client kills the front** instead of closing its input, the server sees its input end and leaves as on a clean exit: it finishes the calls already running, whose results it alone may record.

## Operator note

The left arrow moves a conversation easily by accident. `leftArrowOpensAgents: false` in `/config` disables it for foreground sessions; `/bg` remains a deliberate act.
