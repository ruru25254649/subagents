"""The common interface for Codex subagents: the shared operations, Codex's `start` and discovery.

The CLI and the MCP server are thin bindings of these functions. Each takes plain values and
returns a JSON-serialisable dict; failures raise `ApiError` with a message meant for the calling
agent.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from subagent_core.api import Api, ApiError, check_meta, parse_tokens

from . import homes, memory
from .appserver import AppServer, AppServerError, codex_executable
from .store import Job

SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_POLICIES = ("untrusted", "on-request", "never")


# What `--service-tier` takes besides a tier the model offers (`fast` or `priority`, `ultrafast`, ...).
STANDARD_TIER = "standard"   # the default: overrides the home's `service_tier`
HOME_TIER = "home"           # keep the home's own `service_tier`


def service_tier_param(choice: str | None, config: dict | None) -> str | None:
    """The `serviceTier` a thread is started with, or None to leave Codex's own setting.

    A subagent runs at standard speed unless the caller asks otherwise: the home's `service_tier`
    (say, `fast`) is overridden. Codex names standard speed `default`; `standard` itself is not
    a tier Codex knows and would only be dropped with a warning.
    """
    choice = (choice or "").strip() or None
    if config and "service_tier" in config:
        if choice is not None:
            raise ApiError("give the service tier once: --service-tier or --config service_tier, not both")
        return None
    if choice is None or choice == STANDARD_TIER:
        return "default"
    if choice == HOME_TIER:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", choice):
        raise ApiError(f"not a service tier: {choice!r}")
    return choice


# -- views -----------------------------------------------------------------------


class CodexApi(Api):
    Job = Job
    TITLE = "Codex"
    COMMAND = "codex-subagent"
    ENV_PREFIX = "CODEX_SUBAGENT"
    TOOL_PREFIX = "codex"
    WORKER = "codex_subagent.worker"
    PARENT_ENV = "CODEX_SUBAGENT_PARENT"
    HOST_ENV = "CODEX_SUBAGENT_HOST"
    HOST_SESSIONS = (
        ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
    )
    CONVERSATION = "thread"
    CONVERSATION_NAME = "Codex thread"
    JOINS = "steered"
    READY_TIMEOUT = 45.0
    memory = memory

    def view_fields(self, record: dict, spec: dict) -> dict[str, object]:
        return {"home": spec.get("home_label")}

    def describe(self, event: dict) -> str | None:
        if event.get("type") == "message":
            return f"says ({event.get('phase') or 'commentary'}): {event.get('text')}"
        return None

    def start(
        self, prompt: str, *, memory_choice: str | None, cwd: str | None = None, home: str | None = None,
        model: str | None = None, effort: str | None = None, memory_workspace: str | None = None,
        memory_mode: str | None = None, compact_limit: object = None, sandbox: str | None = None,
        approval_policy: str | None = None, approvals: str = "decline", developer_instructions: str | None = None,
        config: dict | None = None, service_tier: str | None = None, name: str | None = None, parent: str | None = None, host: str | None = None,
        linger: float = 900, turn_timeout: float = 0, push_commentary: bool = False, validate_model: bool = True,
        ready_timeout: float = 45, meta: dict | None = None, parent_provisional: str | None = None,
    ) -> dict[str, object]:
        """Start a Codex subagent on a task. Returns at once; the work continues in the background.

        `memory_choice` is the subagent's workspace memory, chosen by the caller: `inherit` (the caller's
        own memory-framework profile), `none`, or a profile of the workspace's store. `service_tier` is
        `standard` unless given (see `service_tier_param`).
        """
        if not isinstance(prompt, str) or not prompt.strip():
            raise ApiError("prompt is empty")
        meta = check_meta(meta)
        directory = self._cwd(cwd)
        try:
            home_path = homes.resolve(home)
            codex_bin = codex_executable()
        except (homes.HomeError, AppServerError) as exc:
            raise ApiError(str(exc)) from exc
        if sandbox and sandbox not in SANDBOXES:
            raise ApiError(f"sandbox must be one of {', '.join(SANDBOXES)}")
        if approval_policy and approval_policy not in APPROVAL_POLICIES:
            raise ApiError(f"approval_policy must be one of {', '.join(APPROVAL_POLICIES)}")
        if approvals not in ("decline", "ask"):
            raise ApiError("approvals must be `decline` or `ask`")
        selection = self._memory(memory_choice, memory_workspace, memory_mode, directory)
        if config is not None and not isinstance(config, dict):
            raise ApiError("config must be an object of Codex config overrides")
        tier = service_tier_param(service_tier, config)
        spec = {
            "cwd": str(directory), "home": str(home_path), "home_label": homes.label_of(home_path),
            "codex_bin": codex_bin, "model": model, "effort": effort,
            "memory_choice": str(memory_choice).strip(), "memory": selection,
            "compact_limit": parse_tokens(compact_limit), "sandbox": sandbox, "approval_policy": approval_policy,
            "approvals": approvals, "developer_instructions": developer_instructions, "config": config or {},
            "linger": float(linger), "turn_timeout": float(turn_timeout), "push_commentary": bool(push_commentary),
            "validate_model": bool(validate_model), "service_tier": tier,
        }
        return self._launch(prompt, spec, name=name, parent=parent, host=host, ready_timeout=ready_timeout,
                            starting="memory preparation or Codex startup", parent_provisional=parent_provisional, meta=meta)

    @staticmethod
    def list_homes() -> dict[str, object]:
        return {"homes": homes.available()}

    def models(self, home: str | None = None) -> dict[str, object]:
        """Models the selected Codex home offers, asked from Codex itself."""
        try:
            home_path = homes.resolve(home)
            environment = os.environ.copy()
            environment["CODEX_HOME"] = str(home_path)
            server = AppServer(env=environment, cwd=str(Path.home()))
        except (homes.HomeError, AppServerError) as exc:
            raise ApiError(str(exc)) from exc
        try:
            server.initialize()
            found = server.models()
        except AppServerError as exc:
            raise ApiError(f"{exc}\n{server.stderr_text()[-800:]}".strip()) from exc
        finally:
            server.close()
        return {
            "home": homes.label_of(home_path),
            "models": [
                {
                    "model": item.get("model") or item.get("id"),
                    "name": item.get("displayName"),
                    "default": bool(item.get("isDefault")),
                    "hidden": bool(item.get("hidden")),
                    "default_effort": item.get("defaultReasoningEffort"),
                    "efforts": [
                        option.get("reasoningEffort") for option in item.get("supportedReasoningEfforts") or []
                        if isinstance(option, dict)
                    ],
                    "service_tiers": [
                        str(tier.get("id")) for tier in item.get("serviceTiers") or [] if isinstance(tier, dict) and tier.get("id")
                    ],
                    "speed_tiers": [str(name) for name in item.get("additionalSpeedTiers") or []],
                }
                for item in found
            ],
        }


API = CodexApi()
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
list_homes = API.list_homes
