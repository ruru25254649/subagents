"""Command-line binding of the common interface for agy subagents (`agy-subagent`).

The shared commands, plus agy's own `start` options and the `models` command.
"""
from __future__ import annotations

import argparse

from subagent_core.cli import Cli

from . import __version__, api, fmt, hostpush
from .worker import DEFAULT_MODE, EFFORTS


class AgyCli(Cli):
    PROG = "agy-subagent"
    DESCRIPTION = "Run Antigravity (agy) as a subagent: start a job, hear what it pushes, send follow-ups."
    TITLE = "agy"
    CONVERSATION = "conversation"
    JOINS = "joins"
    LINGER = 300.0
    LINGER_HELP = "seconds an idle job keeps its agy process (about 250 MB); `send` resumes it later"

    def add_start_options(self, start: argparse.ArgumentParser) -> None:
        start.add_argument("--model", help="agy model, e.g. gemini-4-neon or gemini-4-neon-high (see models)")
        start.add_argument("--effort", choices=EFFORTS, help="thinking level; which ones a model takes: models")
        start.add_argument("--mode", choices=api.MODES,
                           help=f"agy execution mode (default: {DEFAULT_MODE}, edits and safe commands without asking, "
                                "where agy offers it; else agy's own)")
        start.add_argument("--compact-limit", help="auto-compact threshold in tokens, e.g. 400k: the context is "
                                                     "compacted before the next turn once it passes this")

    def start_options(self, arguments: argparse.Namespace) -> dict:
        return {"model": arguments.model, "effort": arguments.effort, "mode": arguments.mode,
                "instructions": arguments.instructions, "compact_limit": arguments.compact_limit}

    def add_send_options(self, send: argparse.ArgumentParser) -> None:
        send.add_argument("--model", help="switch the job to this agy model from this message on")
        send.add_argument("--effort", choices=EFFORTS, help="switch the thinking level from this message on")

    def add_commands(self, command) -> None:
        command("models", "list the models agy offers")

    def run_command(self, name: str, arguments: argparse.Namespace) -> bool:
        if name != "models":
            return False
        self.emit(arguments, api.models(), lambda v: print(fmt.models_text(v)))
        return True

    def serve_mcp(self, arguments: argparse.Namespace) -> int:
        from . import mcp
        return mcp.serve(arguments.listen, arguments.host, getattr(arguments, "bells", False))


CLI = AgyCli(api, hostpush, __version__)
main = CLI.main

if __name__ == "__main__":
    raise SystemExit(main())
