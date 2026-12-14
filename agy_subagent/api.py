"""The common interface for agy subagents: the shared operations, agy's `start` and discovery.

The CLI (Claude Code) and the MCP server (Codex) are thin bindings of these functions. Each takes
plain values and returns a JSON-serialisable dict; failures raise `ApiError` with a message meant
for the calling agent.
"""
from __future__ import annotations

import subprocess

from subagent_core.api import Api, ApiError, check_meta, parse_tokens

from . import memory
from .acp import AcpError, agy_executable
from .store import Job
from .worker import EFFORTS, LEVEL_ORDER, split_model

MODES = ("default", "accept-edits", "auto", "plan")


class AgyApi(Api):
    Job = Job
    TITLE = "agy"
    COMMAND = "agy-subagent"
    ENV_PREFIX = "AGY_SUBAGENT"
    TOOL_PREFIX = "agy"
    WORKER = "agy_subagent.worker"
    PARENT_ENV = "AGY_SUBAGENT_PARENT"
    HOST_ENV = "AGY_SUBAGENT_HOST"
    HOST_SESSIONS = (
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
    )
    CONVERSATION = "session"
    CONVERSATION_NAME = "agy session"
    JOINS = "added to"
    READY_TIMEOUT = 60.0
    memory = memory

    def describe(self, event: dict) -> str | None:
        if event.get("type") == "tool":
            return f"runs {event.get('kind') or 'tool'}: {event.get('title')}"
        return None

    def start(
        self, prompt: str, *, memory_choice: str | None, cwd: str | None = None, model: str | None = None,
        effort: str | None = None, mode: str | None = None, memory_workspace: str | None = None,
        memory_mode: str | None = None, approvals: str = "decline", instructions: str | None = None,
        compact_limit: object = None,
        name: str | None = None, parent: str | None = None, host: str | None = None, linger: float = 300,
        turn_timeout: float = 0, push_commentary: bool = False, ready_timeout: float = 60,
        meta: dict | None = None, parent_provisional: str | None = None,
    ) -> dict[str, object]:
        """Start an agy subagent on a task. Returns at once; the work continues in the background."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ApiError("prompt is empty")
        meta = check_meta(meta)
        directory = self._cwd(cwd)
        try:
            agy_bin = agy_executable()
        except AcpError as exc:
            raise ApiError(str(exc)) from exc
        if effort and effort not in EFFORTS:
            raise ApiError(f"effort must be one of {', '.join(EFFORTS)}")
        # No mode: auto where agy offers it, else the mode agy gives the session (the worker decides).
        mode = mode or None
        if mode is not None and mode not in MODES:
            raise ApiError(f"mode must be one of {', '.join(MODES)}")
        if approvals not in ("decline", "ask"):
            raise ApiError("approvals must be `decline` or `ask`")
        selection = self._memory(memory_choice, memory_workspace, memory_mode, directory)
        spec = {
            "cwd": str(directory), "agy_bin": agy_bin, "model": model, "effort": effort, "mode": mode,
            "memory_choice": str(memory_choice).strip(), "memory": selection, "approvals": approvals,
            "instructions": instructions, "linger": float(linger), "turn_timeout": float(turn_timeout),
            "push_commentary": bool(push_commentary), "compact_limit": parse_tokens(compact_limit),
        }
        return self._launch(prompt, spec, name=name, parent=parent, host=host, ready_timeout=ready_timeout,
                            starting="memory preparation or agy startup", parent_provisional=parent_provisional, meta=meta)

    def check_send(self, record: dict, model: str | None, effort: str | None) -> None:
        """Refuse a model or thinking level the job's agy session does not offer, before it is queued."""
        if effort and effort not in EFFORTS:
            raise ApiError(f"effort must be one of {', '.join(EFFORTS)}")
        offered = record.get("offered") if isinstance(record.get("offered"), dict) else {}
        models = offered.get("model") or []
        if model:
            base, implied = split_model(model, models)
            if models and base not in models:
                raise ApiError(f"model {model!r} is not offered by agy. Available: {', '.join(models)}")
            effort = effort or implied
            if base != (record.get("effective") or {}).get("model"):
                return  # Another model's levels are checked when the worker switches to it.
        levels = offered.get("effort") or []
        if effort and levels and effort not in levels:
            current = (record.get("effective") or {}).get("model")
            raise ApiError(f"thinking level {effort!r} is not offered for model {current}. Available: {', '.join(levels)}")
        if effort and not levels and offered:
            raise ApiError(f"model {(record.get('effective') or {}).get('model')} takes no thinking level")

    def models(self) -> dict[str, object]:
        """Models agy offers, grouped with the thinking levels each one takes (`agy models`)."""
        try:
            agy_bin = agy_executable()
            done = subprocess.run([agy_bin, "models"], capture_output=True, text=True, timeout=120)
        except (AcpError, OSError, subprocess.TimeoutExpired) as exc:
            raise ApiError(f"cannot list agy models: {exc}") from exc
        grouped: dict[str, dict] = {}
        for line in done.stdout.splitlines():
            model_id, _, display = line.partition("\t")
            model_id = model_id.strip()
            if not model_id or " " in model_id:
                continue
            base, effort = model_id, None
            for level in LEVEL_ORDER:
                if model_id.endswith("-" + level):
                    base, effort = model_id[: -len(level) - 1], level
                    break
            entry = grouped.setdefault(base, {"model": base, "name": display.split(" (")[0].strip(), "efforts": []})
            if effort:
                entry["efforts"].append(effort)
            else:
                entry["name"] = display.strip() or base  # `Orchestrator (Neon)`: no level, the whole name.
        if not grouped:
            raise ApiError(f"`agy models` listed nothing: {(done.stderr or done.stdout).strip()[-400:]}")
        rank = {level: index for index, level in enumerate(LEVEL_ORDER)}
        for entry in grouped.values():
            entry["efforts"].sort(key=lambda level: rank.get(level, len(rank)))
        return {"models": list(grouped.values())}


API = AgyApi()
# The module-level functions the CLI, the MCP server and the host hooks call.
detect_parent = API.detect_parent
resolve = API.resolve
describe_event = API.describe_event
render_pushes = API.render_pushes
start = API.start
send = API.send
cancel = API.cancel
stop = API.stop
compact = API.compact
answer = API.answer
adopt = API.adopt
inbox = API.inbox
wait = API.wait
status = API.status
list_jobs = API.list_jobs
events = API.events
result = API.result
models = API.models
memory_profiles = API.memory_profiles
