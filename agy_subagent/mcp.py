"""MCP binding for agy subagents (`agy-subagent mcp`, used by the subagents plugin): the shared
tools, plus agy's own start parameters and the `agy_models` tool.

Codex runs MCP servers outside its command sandbox, so a subagent started here can reach the
network and agy's own files even when the parent's shell commands cannot. Codex also passes an
MCP server only a few environment variables; the plugin's `env_vars` adds the memory and
agy-subagent ones, so `inherit` sees the parent's memory profile. Jobs are bound to the calling
conversation by the host's `PostToolUse` hook (Codex names its thread in `_meta` too, but only the
hook's `session_id` is sure to be the one its other hooks deliver to).

An agy parent also has subagents of its own, so it is told when to use which.
"""
from __future__ import annotations

from subagent_core.mcp import McpServer

from . import __version__, api, fmt
from .worker import DEFAULT_MODE, EFFORTS


class AgyMcp(McpServer):
    NAME = "agy-subagent"
    PREFIX = "agy"
    TITLE = "Antigravity (agy)"
    PROCESS = "agy"
    CONVERSATION = "agy conversation"
    JOINS = "joins"
    PARENT_ENV = "AGY_SUBAGENT_PARENT"
    EXAMPLE_ID = "ag-1a2b3c4d"
    VERSION = __version__
    api = api
    fmt = fmt
    HOST_NOTES = {"agy": (
        "You also have your own invoke_subagent; it is the default for a subtask: it starts at once in this "
        "session, takes a model tier (Model) and an isolated workspace (Workspace) and, if you were started by "
        "magy, a memory profile (a first prompt line `Memory-Profile: <profile>`). Use agy_start only when the "
        "subagent needs what invoke_subagent cannot give: a particular agy model or thinking level, its own "
        "execution mode, approval handling or auto-compact threshold, or a memory profile while you were not "
        "started by magy."
    )}

    @classmethod
    def start_properties(cls) -> dict:
        return {
            "model": {"type": "string", "description": "agy model from agy_models, e.g. gemini-4-neon. Default: agy's own."},
            "effort": {"type": "string", "enum": list(EFFORTS),
                       "description": "Thinking level. Which ones a model takes: agy_models. Default: the model's own."},
            "mode": {"type": "string", "enum": list(api.MODES), "description": (
                f"agy execution mode. Default: {DEFAULT_MODE} (edits and safe commands without asking, irreversible "
                "actions need approval) where agy offers it (it needs agy's terminal sandbox), else agy's own; plan "
                "to have it plan first; default to ask per agy's permission settings.")},
            "compact_limit": {"type": ["integer", "string"], "description": (
                "Auto-compact threshold in tokens, e.g. 400000 or \"400k\": once the context passes it, the job is "
                "compacted before its next turn. Default: agy's own.")},
        }

    @classmethod
    def send_properties(cls) -> dict:
        return {
            "model": {"type": "string", "description": "Switch the job to this agy model from this message on."},
            "effort": {"type": "string", "enum": list(EFFORTS), "description": "Switch the thinking level from this message on."},
        }

    @classmethod
    def own_tools(cls) -> list[dict]:
        return [{"name": "agy_models", "description": "Models agy offers and the thinking levels each takes.",
                 "inputSchema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}]

    def start_job(self, a: dict, launch: dict) -> dict:
        return api.start(
            a["prompt"], memory_choice=a.get("memory"), cwd=a.get("cwd"), model=a.get("model"),
            effort=a.get("effort"), mode=a.get("mode"), memory_workspace=a.get("memory_workspace"),
            memory_mode=a.get("memory_mode"), approvals=a.get("approvals") or "decline",
            instructions=a.get("instructions"), name=a.get("name"), compact_limit=a.get("compact_limit"),
            turn_timeout=float(a.get("turn_timeout") or 0), **launch,
        )

    def call_own(self, name: str, a: dict) -> str | None:
        if name == "agy_models":
            return fmt.models_text(api.models())
        return None


TOOLS = AgyMcp.tools()
INSTRUCTIONS = AgyMcp.instructions()


def serve(listen: bool = False, host: str | None = None, bells: bool = False) -> int:
    return AgyMcp(listen, host, bells).serve()
