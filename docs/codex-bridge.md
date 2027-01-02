# The Codex bridge

[Start here](../README.md) · [Configuration](configuration.md) · [Session continuity](session-continuity.md)

Codex never relaunches a stdio MCP server whose connection closed: every later
call fails "Transport closed" until the session is restarted. It does recover a
Streamable HTTP server. `hardline-mcp bridge` is that server, on loopback, with
an ordinary stdio hardline behind each Codex connection.

## Set it up (Windows)

```
hardline-mcp bridge --install
```

This creates the scheduled task `hardline-bridge` for your account and starts
it. Then change hardline's entry in `~/.codex/config.toml`: replace `command`
and `args`, and turn each line of its `env` table into an `--env`. Keep the
helper's path absolute: Codex runs it in the session's folder, where Windows
would find a bare name first.

```toml
[mcp_servers.hardline]
url = "http://127.0.0.1:8766/mcp"
http_headers_helper = '"C:/absolute/path/to/hardline-mcp.exe" bridge --headers --env HARDLINE_ALLOW_WRITE=1'
tool_timeout_sec = 1000
```

Sessions started from then on use it. To go back, restore the old entry, restart
those sessions, and run `schtasks /end /tn hardline-bridge`, then
`schtasks /delete /tn hardline-bridge`. Elsewhere, run `hardline-mcp bridge`
under your service manager.

Each session's server runs the code current when it started, but the bridge
keeps its own until `schtasks /end /tn hardline-bridge`; it is back within a
minute.

## What recovers

Measured with Codex 0.180.0 on Windows, 2026-12-23:

| What broke | What the session sees |
| --- | --- |
| Its server died | The next call works, about 2 s slower. |
| The connection was cut | Nothing. |
| The bridge died | Calls fail until it is back, at most a minute; then the next one works. |
| The bridge was down when the session started | The session starts it (about 5 s). |

The replacement server answers to the same lane, and claimed names come back
with their mail.

## What does not

- **A call cut off midway fails** and says it may have taken effect. It is not
  repeated for you: that could send a message twice.
- **The first call after a recovery may miss mail to a claimed name.** The names
  come back just after that call, and the mail is then announced as usual.
- **An idle session is woken only for its address and the names it claimed**
  after its server or the bridge died, by [any other server running](codex-queue-wake.md#a-name-whose-server-has-gone),
  usually within a minute. Other mail waits for its next hardline call, which is
  what starts the new server.
- **An async job dies with the server that ran it**, as it does over stdio, and
  is reported lost.
- **The bridge is shared.** While it is down, no Codex session has hardline. The
  task restarts one that exits, not one that hangs.
- **It trusts this machine.** The token keeps browsers and other users' processes
  out, but the traffic is plain HTTP on loopback, and a program that took the port
  while the bridge was down would be sent the token.

## How it works

Codex runs the `--headers` helper once per connection, in the session's process
tree and folder, and sends what it prints with every request: a token, and the
identity a stdio server would have derived there (lane, agent, host process),
the folder, and the `--env` settings. The bridge starts a worker with exactly
that. Since Codex repeats the same headers for the life of the connection, a
replacement worker, or one behind a new bridge, gets the same lane.

A dead worker ends its MCP session. The next request names a session the bridge
no longer knows and is answered 404, on which Codex initializes again and
repeats that request, which no server was given. A worker also ends when the
Codex process it serves is gone.

The task is offered every minute and ignored while it runs, which is the whole
supervisor. The helper cannot start the bridge itself: Codex ends everything a
helper started, so it asks Windows to run the task.

The token is in `~/.cache/hardline-mcp/bridge-token`, which a spawned Codex
reviewer is denied. Failures are logged beside it, in `bridge.log`.
