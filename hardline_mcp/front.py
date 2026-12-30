"""What a Claude session starts from a checkout: a pipe that outlives its server.

An agent keeps the stdio server it started until its user reconnects it, so a
fix used to reach a session only then. This process keeps the agent's pipes and
runs the real server behind them, its worker. A worker that finds its branch
moved, and holds nothing only it knows, offers to be replaced
(``server._offer_replacement``). This starts another, which runs the code of
that moment, and lets the old one go once the new one has answered the client's
own ``initialize``. If it does not, the old one goes on.

The session is this process, in every record: a worker is told this process's
identity and answers with it (``procid.serve_as``). So a swap frees no lane,
orphans no Monitor, and two workers side by side are one holder, not two.

It passes lines on as they are and reads little of them, because it is the one
part that a swap does not renew. What it says to a worker (``serve --session``)
and hears from one (``OFFER``) is spoken between revisions: add to it, never
change it. See docs/session-continuity.md.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from . import adapters, procid

# From a worker to this process, and never passed on.
OFFER = "notifications/hardline/replaceable"
START_S = 60.0  # what a new worker gets to answer in; a loaded machine needs several
_TOOLS_CHANGED = b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n'
# Where a worker starts. `python -m` imports from its starting folder first, so
# starting in the session's would let a repository supply the worker's modules.
_ROOT = Path(__file__).resolve().parent.parent


def encode(session: dict) -> str:
    """A session, as ``serve --session`` takes it."""
    return base64.urlsafe_b64encode(json.dumps(session).encode()).decode()


def _say(pipe, line: bytes) -> None:
    pipe.write(line)
    pipe.flush()


def _read(line: bytes) -> dict:
    """One message; ``{}`` for what is not one, which passes on as it is."""
    try:
        message = json.loads(line)
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


def _terms(answer: dict) -> tuple:
    """What an ``initialize`` answer settles for the life of the connection;
    nothing, for what is no such answer."""
    result = answer.get("result")
    if not isinstance(result, dict):
        return ()
    return answer.get("id"), result.get("protocolVersion"), result.get("capabilities")


class Front:
    def __init__(self, argv: list[str], client_out) -> None:
        self.argv = argv
        self.client_out = client_out
        self.owed: set = set()  # client requests not yet answered
        self.feeding = threading.Lock()  # held to write to the worker, and to swap it
        self.hello = b""  # the client's initialize, and its initialized
        self.ready = b""
        self.terms: tuple = ()
        self.worker = self._start()

    def _start(self) -> subprocess.Popen:
        return subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=_ROOT)

    def feed(self, client_in) -> None:
        """Pass on what the client says, to whichever worker there is."""
        for line in client_in:
            message = _read(line)
            method, id = message.get("method"), message.get("id")
            with self.feeding:
                if method == "initialize":
                    self.hello = line
                elif method == "notifications/initialized":
                    self.ready = line
                if method is not None and id is not None:
                    self.owed.add(id)
                try:
                    _say(self.worker.stdin, line)
                except OSError:
                    return  # it ended first, and ``run`` ends with it
        with self.feeding, contextlib.suppress(OSError):
            self.worker.stdin.close()

    def run(self) -> int:
        """Pass on what the worker says, until one ends that was not swapped."""
        while True:
            worker, lines = self.worker, self.worker.stdout
            for line in lines:
                message = _read(line)
                method, id = message.get("method"), message.get("id")
                if method == OFFER:
                    if self.swap():
                        break
                    continue
                if method is None and id in self.owed:
                    if not self.terms and id == _read(self.hello).get("id"):
                        self.terms = _terms(message)
                    self.owed.discard(id)
                _say(self.client_out, line)
            else:
                return worker.wait()

    def swap(self) -> bool:
        """Put a new worker in the old one's place, if one will take it.

        An unanswered request belongs to the old worker. One the client sent
        and saw answered before the offer was over when the worker looked. With
        the client gone (``feed`` closed the pipe), nobody would end a new one.
        """
        if not self.feeding.acquire(blocking=False):
            return False
        try:
            if self.worker.stdin.closed or self.owed or not self.ready:
                return False
            try:
                new = self._start()
            except OSError:  # say, the Python it runs on has moved
                return False
            late: list = []
            deadline = threading.Timer(START_S, lambda: late.append(new.kill()))
            deadline.start()
            try:
                _say(new.stdin, self.hello)
                answer = _read(new.stdout.readline())
                deadline.cancel()
                deadline.join()  # it may be striking as the answer comes
                if late or not self.terms or _terms(answer) != self.terms:
                    raise OSError("the new server did not answer as the old one did")
                _say(new.stdin, self.ready)
            except OSError:
                new.kill()
                new.wait()
                return False
            finally:
                deadline.cancel()
            old, self.worker = self.worker, new
        finally:
            self.feeding.release()
        # It holds nothing, so what it still says is for nobody.
        threading.Thread(target=old.communicate, daemon=True).start()
        _say(self.client_out, _TOOLS_CHANGED)
        return True


def start() -> None:
    """``hardline-mcp``: a server, behind a front where that can help.

    Only where the code can change under it, which is a checkout, and only for
    a Claude session: the offer rests on its inbox wake, and what a Codex wake
    knows (its thread, its turn, that it was stopped) is in its process alone.
    """
    pid, key = procid.current_identity()
    if key is None or not (_ROOT / ".git").exists() or adapters.self_agent() != "claude":
        return main([])
    session = {"anchor": adapters._anchor(), "cwd": os.getcwd(), "pid": pid, "key": key}
    argv = [sys.executable, "-m", "hardline_mcp.cli", "serve", "--session", encode(session)]
    front = Front(argv, sys.stdout.buffer)
    threading.Thread(target=front.feed, args=(sys.stdin.buffer,), daemon=True).start()
    try:
        code = front.run()
    except (OSError, KeyboardInterrupt):  # the client is gone; the worker sees its input end
        code = 1
    os._exit(code)  # the reader may still wait on stdin, which an ordinary exit trips over


def main(argv: list[str]) -> None:
    """``hardline-mcp serve``: the server itself, on this process's own pipes.
    A worker, a front's or the bridge's, is told its session rather than looking."""
    parser = argparse.ArgumentParser(
        prog="hardline-mcp serve",
        description="Serve MCP over stdio from this process, which never updates itself.",
    )
    parser.add_argument("--session", help=argparse.SUPPRESS)
    told = parser.parse_args(argv).session
    session = json.loads(base64.urlsafe_b64decode(told)) if told else {}
    if session:
        os.chdir(session["cwd"])  # only now: see _ROOT
        adapters._session_anchor[:] = [session["anchor"]]
    fronted = "pid" in session  # the bridge names none: its worker is itself in every record
    if fronted:
        procid.serve_as(session["pid"], session["key"])
    from . import server

    server.serve(fronted=fronted)
