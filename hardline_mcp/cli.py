"""Select the command before importing the MCP server or optional transports."""

from __future__ import annotations

import importlib
import sys

# command -> module whose main(argv) runs it, imported only when chosen
_COMMANDS = {"serve": "front", "bridge": "bridge", "watch": "watch", "watch-codex": "wake_codex",
             "report": "report", "dash": "dash"}


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        from .front import start

        start()
    elif args[0] in _COMMANDS:
        module = importlib.import_module(f".{_COMMANDS[args[0]]}", __package__)
        raise SystemExit(module.main(args[1:]))
    elif args in (["-h"], ["--help"]):
        print(
            f"Usage: hardline-mcp [{' | '.join(_COMMANDS)}] [OPTIONS]\n\n"
            "Omit COMMAND to serve MCP over stdio. Use COMMAND --help for options."
        )
    else:
        print("hardline-mcp: unknown command; use --help", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
