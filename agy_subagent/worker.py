"""The process behind one job: it owns one `agy acp` process and one agy session.

A worker is started detached by `api.start` (or by `api.send` for a job whose worker already
left). It takes requests from the job's command directory, drives prompt turns, answers the
agent's own requests (permissions), and writes everything that happens to the job's journal.
Events marked `push` are the ones the parent agent is told about without asking.

There is no shared broker: a worker serves exactly one job, exits after the job has been idle
for its linger time, and leaves a resumable agy conversation behind.

agy specifics relied on (agy 1.5.25 to 1.5.30, ACP v1):
- a `session/prompt` sent while a turn runs joins that turn: agy ends the earlier request with
  `end_turn` and carries on with the new message, so a turn lasts until no prompt is in flight;
- `session/new` takes `mcpServers` (the job's `notify_parent` server) and
  `_meta.antigravity.systemPrompt.append` (the subagent note; memory never goes there);
- model, thinking level and mode are session config options (`session/set_config_option`); `auto` is
  offered only where agy's terminal sandbox works, and a new session starts in `default`;
- no ACP setting (and not `AGY_CLI_AUTO_COMPACT_OVERRIDE`, which the CLI honours) sets agy's
  auto-compact threshold, so a job's `compact_limit` is kept here: past it, the worker sends
  `/compact` before the next turn.
"""
from __future__ import annotations

import json
import os
import queue
import secrets
import signal
import sys
import time
import traceback
from pathlib import Path

from subagent_core import notify
from subagent_core.worker import Stop, child_environment, clip

from . import __version__, memory
from .acp import Acp, AcpError, error_text
from .store import Job, StoreError

FINAL_PUSH_LIMIT = 12000
STOP_GRACE = 8.0  # seconds a stopping worker waits for agy to end a cancelled turn
CONFIG_OPTION_WAIT = 5.0  # seconds to wait for a delayed config_option_update if session/new omitted it
MESSAGE_LIMIT = 4000
PACKAGE_ROOT = Path(__file__).resolve().parent.parent
# Thinking levels, as `agy --effort` names them. Which ones a model takes is agy's to say: the
# session's `thought_level` option lists them, and they differ by model and account.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
LEVEL_ORDER = ("minimal", *EFFORTS)
DEFAULT_MODE = "auto"
# A drop in context this large within a turn that sent no `/compact` is agy compacting by itself.
OWN_COMPACTION_FROM = 20000

SUBAGENT_NOTE = """# You are a subagent

Another AI agent (the parent) delegated this task to you and reads what you report. No human is
watching this session; every user message comes from the parent.

- The final message of each turn is delivered to the parent automatically. Make it complete and
  self-contained: the parent sees nothing else from the turn, not your commands or their output.
""" + notify.NOTE_BULLET.replace("`notify_parent`", "`notify_parent` (MCP server `agy-subagent`)", 1) + "\n"

STATUS_OF_STOP_REASON = {
    "end_turn": "completed",
    "cancelled": "interrupted",
    "max_tokens": "max_tokens",
    "max_turn_requests": "max_turn_requests",
    "refusal": "refused",
}




def split_model(model: str, offered: list[str]) -> tuple[str, str | None]:
    """`gemini-4-neon-low` as the session's model `gemini-4-neon` plus thinking level `low`."""
    if model in offered:
        return model, None
    for effort in LEVEL_ORDER:
        base = model[: -len(effort) - 1]
        if model.endswith("-" + effort) and base in offered:
            return base, effort
    return model, None


def _options(config_options: object) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for option in config_options if isinstance(config_options, list) else []:
        if isinstance(option, dict) and option.get("id"):
            found[str(option["id"])] = option
    return found


def _values(option: dict | None) -> list[str]:
    if not option:
        return []
    return [str(o.get("value")) for o in option.get("options") or [] if isinstance(o, dict)]


def _config_update(message: dict) -> dict | None:
    """The update of a `config_option_update` notification, or None for any other message."""
    if message.get("method") != "session/update":
        return None
    params = message.get("params")
    update = params.get("update") if isinstance(params, dict) else None
    if isinstance(update, dict) and update.get("sessionUpdate") == "config_option_update":
        return update
    return None


def _models_from_legacy(models: object) -> list[str]:
    """Base model IDs from ACP's `models.availableModels` when `configOptions` omits `model`."""
    if not isinstance(models, dict):
        return []
    found: list[str] = []
    for item in models.get("availableModels") or []:
        if not isinstance(item, dict) or not item.get("modelId"):
            continue
        model_id = str(item["modelId"])
        base = model_id
        for level in LEVEL_ORDER:
            if model_id.endswith("-" + level):
                base = model_id[: -len(level) - 1]
                break
        if base and base not in found:
            found.append(base)
    return found


def transcript_path(session: str) -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "brain" / session / ".system_generated" / "logs" / "transcript.jsonl"


class Worker:
    def __init__(self, job: Job):
        self.job = job
        self.record = job.read()
        self.spec: dict = dict(self.record.get("spec") or {})
        self.acp: Acp | None = None
        self.session: str | None = self.record.get("session") if isinstance(self.record.get("session"), str) else None
        self.options: dict[str, dict] = {}
        self.fallback_models: list[str] = []
        self.effective: dict[str, object] = dict(self.record.get("effective") or {})
        self.turn_number = int(self.record.get("turns") or 0)
        self.turn_kind: str | None = None  # "turn" or "compact" while one runs
        self.compact_auto = False  # the running compaction was started by compact_limit
        self.auto_compacted_after = self.record.get("auto_compacted_after")  # the turn the last such one followed
        self.after_own_compaction = False  # the next context size may still be our /compact's
        self.turn_started = 0.0
        self.in_flight: set[int] = set()
        self.stop_reason: str | None = None
        self.turn_error: str | None = None
        self.segments: list[str] = []
        self.chunks: list[str] = []
        self.usage: dict[str, object] = dict(self.record.get("usage") or {})
        self.queue: list[dict] = []
        self.pending: dict[str, dict] = {}
        self.pending_counter = 0
        self.idle_since = time.monotonic()
        self.stop_requested: str | None = None
        self.interrupting = False
        self.interrupt_sent = 0.0
        self.memory_checked = bool(self.record.get("memory_checked"))

    # -- startup -----------------------------------------------------------------

    def environment(self) -> dict[str, str]:
        environment = child_environment(dict(os.environ))
        selection = self.spec.get("memory")
        if not isinstance(selection, dict):
            return environment
        self.job.append_event("memory_preparing", profile=selection.get("profile"))
        problem = memory.plugin_problem(self.spec["agy_bin"])
        if problem:
            raise Stop("failed", problem)
        prepared = memory.prepare(selection, cwd=self.spec["cwd"], owner_pid=os.getpid())
        environment.update(prepared["env"])
        environment["PATH"] = prepared["path_dir"] + os.pathsep + environment.get("PATH", "")
        environment["MEM_AGY_HOOKS"] = "1"
        environment["MEM_OWNER_PID"] = str(os.getpid())
        environment["MEM_LAUNCH_NONCE"] = secrets.token_hex(16)
        if not self.session:
            # A resumed conversation keeps the profile it was bound to, as `magy --resume` does.
            environment["MEM_EXPLICIT_PROFILE"] = "1"
        self.job.update(memory_view={k: prepared[k] for k in ("profile", "workspace", "mode", "store")})
        self.job.append_event(
            "memory_ready", profile=prepared["profile"], workspace=prepared["workspace"], mode=prepared["mode"],
            store=prepared["store"], counts=prepared["counts"],
        )
        return environment

    def instructions(self) -> str:
        parts = [SUBAGENT_NOTE.strip()]
        if self.spec.get("instructions"):
            parts.append(str(self.spec["instructions"]).strip())
        return "\n\n".join(parts) + "\n"

    def start_agent(self) -> None:
        spec = self.spec
        self.acp = Acp(env=self.environment(), cwd=spec["cwd"], executable=spec["agy_bin"])
        initialized = self.acp.initialize(version=__version__)
        capabilities = initialized.get("agentCapabilities") if isinstance(initialized.get("agentCapabilities"), dict) else {}
        servers = [{
            "name": "agy-subagent",
            "command": sys.executable,
            "args": ["-m", "agy_subagent.notify_server", self.job.id],
            "env": [
                {"name": "PYTHONPATH", "value": str(PACKAGE_ROOT)},
                {"name": "AGY_SUBAGENT_STATE", "value": str(self.job.root)},
            ],
        }]
        params: dict[str, object] = {
            "cwd": spec["cwd"],
            "mcpServers": servers,
            "_meta": {"antigravity": {"systemPrompt": {"append": self.instructions()}}},
        }
        if self.session:
            sessions = capabilities.get("sessionCapabilities") if isinstance(capabilities.get("sessionCapabilities"), dict) else {}
            result = None
            if "resume" in sessions:
                try:
                    result = self.acp.request("session/resume", {"sessionId": self.session, **params}, timeout=120)
                except AcpError as exc:
                    self.job.append_event("warning", message=f"session/resume failed, loading instead: {exc}")
            if result is None:
                result = self.acp.request("session/load", {"sessionId": self.session, **params}, timeout=180)
                self.discard_replay()
            kind = "resumed"
        else:
            result = self.acp.request("session/new", params, timeout=120)
            self.session = str(result.get("sessionId") or "")
            if not self.session:
                raise Stop("failed", "agy did not return a session ID")
            kind = "started"
        self.options = _options(result.get("configOptions"))
        self.fallback_models = _models_from_legacy(result.get("models"))
        self.drain_config_updates()
        self.configure(spec.get("model"), spec.get("effort"), self.start_mode())
        # The first message is already queued; do not report a moment of idleness before it starts.
        status = "running" if self.job.has_commands() else "idle"
        self.job.update(status=status, session=self.session, effective=self.effective, pid=os.getpid(), error=None)
        self.job.append_event(kind, session=self.session, **{k: v for k, v in self.effective.items() if v})

    def start_mode(self) -> str | None:
        """The mode to set: the one asked for, else auto where agy offers it, else none (agy's own)."""
        if self.spec.get("mode"):
            return str(self.spec["mode"])
        offered = _values(self.options.get("mode"))
        if not offered or DEFAULT_MODE in offered:
            return DEFAULT_MODE
        current = self.options["mode"].get("currentValue")
        self.job.append_event("warning", message=(
            f"agy does not offer {DEFAULT_MODE} mode here (it needs agy's terminal sandbox); the job runs in agy's "
            f"{current} mode, under your agy permission settings"))
        return None

    def take_options(self, config_options: object) -> None:
        """agy's current settings, from an update or a reply; an empty list changes nothing."""
        self.options = _options(config_options) or self.options

    def _apply_config_update(self, message: dict) -> bool:
        update = _config_update(message)
        if update is None:
            return False
        self.take_options(update.get("configOptions"))
        return True

    def drain_config_updates(self, *, wait_for: str | None = None, timeout: float = 0.0) -> None:
        """Apply queued `config_option_update` notifications without losing other messages.

        If `wait_for` is still missing and `timeout > 0`, wait up to `timeout` seconds for
        `agy acp` to push a `config_option_update` carrying it (e.g. after a slow model-catalog fetch).
        """
        if self.acp is None:
            return
        kept: list[dict] = []
        deadline = time.monotonic() + timeout if (wait_for and wait_for not in self.options and timeout > 0) else 0.0
        while True:
            drained_any = False
            while True:
                try:
                    message = self.acp.incoming.get_nowait()
                except queue.Empty:
                    break
                drained_any = True
                if not self._apply_config_update(message):
                    kept.append(message)
            if not wait_for or wait_for in self.options or not deadline or self.acp.closed.is_set():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not drained_any:
                try:
                    message = self.acp.incoming.get(timeout=min(0.1, remaining))
                except queue.Empty:
                    continue
                if not self._apply_config_update(message):
                    kept.append(message)
        for message in kept:
            self.acp.incoming.put(message)

    def discard_replay(self) -> None:
        """`session/load` replays the conversation as updates before it answers; they are not news."""
        kept = []
        while True:
            try:
                message = self.acp.incoming.get_nowait() if self.acp else None
            except queue.Empty:
                break
            if message is None:
                break
            # A config update is agy's current settings, not the replay: it is kept, and applied
            # (drain_config_updates) once the options of the answer to `session/load` are in.
            if message.get("method") != "session/update" or _config_update(message) is not None:
                kept.append(message)
        for message in kept:
            assert self.acp is not None
            self.acp.incoming.put(message)

    def set_option(self, config_id: str, value: str) -> None:
        assert self.acp is not None
        option = self.options.get(config_id)
        if option is None:
            # `agy acp` can transiently omit `model` (or all configOptions) from `session/new` when its
            # initial model-catalog fetch lags. Only fail client-side when the session already reported
            # a model catalog that genuinely omits this option (e.g. `thought_level` on an orchestrator).
            if config_id != "model" and "model" in self.options:
                raise Stop("failed", f"agy offers no `{config_id}` setting for this session")
        else:
            values = _values(option)
            if values and value not in values:
                what = {"thought_level": "thinking level", "model": "model", "mode": "mode"}.get(config_id, config_id)
                scope = ""
                if config_id == "thought_level" and self.options.get("model"):
                    scope = f" for model {self.options['model'].get('currentValue')}"
                if config_id == "mode" and value == "auto":
                    scope = " here: it needs agy's terminal sandbox"
                raise Stop("failed", f"{what} {value!r} is not offered by agy{scope}. Available: {', '.join(values)}")
        try:
            result = self.acp.request("session/set_config_option",
                                      {"sessionId": self.session, "configId": config_id, "value": value}, timeout=60)
        except AcpError as exc:
            if option is None:
                raise Stop("failed", f"agy rejected `{config_id}`={value!r}: {exc}") from None
            raise
        self.take_options(result.get("configOptions"))

    def configure(self, model: object, effort: object, mode: object) -> None:
        mode_applied = False
        if (model or effort) and "model" not in self.options:
            # Applying `mode` first when available lets `agy` return a fresh `configOptions` snapshot
            # immediately; otherwise wait briefly for an async `config_option_update`.
            if mode and "mode" in self.options:
                self.set_option("mode", str(mode))
                mode_applied = True
            if "model" not in self.options:
                self.drain_config_updates(wait_for="model", timeout=CONFIG_OPTION_WAIT)
        if model:
            offered_models = _values(self.options.get("model")) or self.fallback_models
            base, implied = split_model(str(model), offered_models)
            self.set_option("model", base)
            effort = effort or implied
        if effort:
            self.set_option("thought_level", str(effort))
        if mode and not mode_applied:
            self.set_option("mode", str(mode))
        offered: dict[str, list[str]] = {}
        for key, config_id in (("model", "model"), ("effort", "thought_level"), ("mode", "mode")):
            option = self.options.get(config_id)
            self.effective[key] = option.get("currentValue") if option is not None else None
            offered[key] = _values(option)
        if self.spec.get("compact_limit"):
            self.effective["compact_limit"] = self.spec["compact_limit"]
        # What `send` may ask for next: the job's model list and its current model's levels.
        self.job.update(effective=self.effective, offered=offered)

    # -- turns -------------------------------------------------------------------

    def prompt(self, text: str) -> int:
        assert self.acp is not None and self.session
        return self.acp.start("session/prompt", {"sessionId": self.session, "prompt": [{"type": "text", "text": text}]})

    def compact_due(self) -> bool:
        """Past the job's compact_limit, with no automatic compaction since the last turn."""
        limit, used = self.spec.get("compact_limit"), self.usage.get("context_tokens")
        return (bool(limit) and isinstance(used, int) and used >= int(limit)
                and self.auto_compacted_after != self.turn_number)

    def compact_first(self) -> None:
        """Compact before the waiting turn, as agy itself would past its threshold."""
        self.auto_compacted_after = self.turn_number
        self.job.update(auto_compacted_after=self.turn_number)
        self.begin_turn({}, kind="compact", auto=True)

    def begin_turn(self, command: dict, kind: str = "turn", auto: bool = False) -> None:
        if command.get("model") or command.get("effort"):
            try:
                self.configure(command.get("model"), command.get("effort"), None)
            except Stop as refused:
                # A bad setting refuses this message, not the job.
                self.job.append_event("rejected", push=True, error=refused.error,
                                      prompt=str(command.get("prompt") or "")[:300])
                self.job.update(status="running" if self.queue else "idle")  # After the push, as in finish_turn.
                self.idle_since = time.monotonic()
                return
            # A later resume sets the session up as it is now, not as it was started.
            self.spec.update(model=self.effective.get("model"), effort=self.effective.get("effort"))
            self.job.update(spec=self.spec)
        self.segments, self.chunks = [], []
        self.stop_reason = self.turn_error = None
        self.interrupting = False
        self.turn_kind = kind
        self.compact_auto = auto
        self.in_flight = {self.prompt("/compact" if kind == "compact" else str(command.get("prompt") or ""))}
        self.turn_started = time.monotonic()
        if kind == "compact":
            self.job.update(status="running")
            if auto:
                self.job.append_event("compacting", auto=True, context_tokens=self.usage.get("context_tokens"),
                                      limit=self.spec.get("compact_limit"))
            else:
                self.job.append_event("compacting")
            return
        self.turn_number += 1
        self.job.update(status="running", turns=self.turn_number)
        self.job.append_event("turn_started", turn=self.turn_number)

    def steer(self, command: dict) -> None:
        # agy folds a prompt sent during a turn into that turn.
        self.in_flight.add(self.prompt(str(command.get("prompt") or "")))
        self.job.append_event("steered", turn=self.turn_number)

    def interrupt(self) -> None:
        if self.acp is None or self.turn_kind is None or self.interrupting:
            return
        self.interrupting = True
        self.interrupt_sent = time.monotonic()
        try:
            self.acp.notify("session/cancel", {"sessionId": self.session})
        except AcpError as exc:
            self.job.append_event("warning", message=f"cancel failed: {exc}")

    def close_segment(self) -> None:
        text = "".join(self.chunks).strip()
        self.chunks = []
        if not text:
            return
        self.segments.append(text)
        shown, clipped = clip(text, MESSAGE_LIMIT)
        self.job.append_event("message", turn=self.turn_number, text=shown, truncated=clipped,
                              push=bool(self.spec.get("push_commentary")) and self.turn_kind == "turn")

    def prompt_done(self, request_id: int, result: object, error: object) -> None:
        if request_id not in self.in_flight:
            return
        self.in_flight.discard(request_id)
        if error is not None:
            self.turn_error = error_text(error)
        if isinstance(result, dict):
            self.stop_reason = str(result.get("stopReason") or self.stop_reason or "")
            self.add_usage(result.get("usage"))
        if not self.in_flight:
            self.finish_turn()

    def add_usage(self, usage: object) -> None:
        if not isinstance(usage, dict):
            return
        for key, name in (("totalTokens", "total_tokens"), ("inputTokens", "input_tokens"),
                          ("cachedReadTokens", "cached_input_tokens"), ("outputTokens", "output_tokens"),
                          ("thoughtTokens", "reasoning_tokens")):
            if isinstance(usage.get(key), int):
                self.usage[name] = int(self.usage.get(name) or 0) + usage[key]

    def finish_turn(self) -> None:
        self.close_segment()
        kind, self.turn_kind = self.turn_kind, None
        duration = round(time.monotonic() - self.turn_started, 1)
        status = "failed" if self.turn_error else STATUS_OF_STOP_REASON.get(self.stop_reason or "", self.stop_reason or "completed")
        for key in list(self.pending):
            self.pending.pop(key)
        self.idle_since = time.monotonic()
        next_status = "running" if self.queue else "idle"
        if kind == "compact":
            self.after_own_compaction = True
            self.job.update(status=next_status, usage=self.usage)
            # No context size: agy reports the compacted one only with the next model call.
            self.job.append_event("compacted", status=status, error=self.turn_error,
                                  **({"auto": True} if self.compact_auto else {}))
            return
        text = self.segments[-1] if self.segments else ""
        path = self.job.dir / "turns" / f"{self.turn_number}.md"
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)
        shown, clipped = clip(text, FINAL_PUSH_LIMIT)
        last = {"turn": self.turn_number, "status": status, "final_path": str(path), "error": self.turn_error,
                "duration_s": duration}
        # The push first: a listener that sees the job stop working must find its report already there.
        self.job.append_event(
            "turn_completed", push=True, turn=self.turn_number, status=status, final=shown, truncated=clipped,
            final_path=str(path), error=self.turn_error, usage=self.usage, duration_s=duration,
        )
        # A queued message starts on the next tick; the job is not idle in between.
        self.job.update(status=next_status, last=last, usage=self.usage)
        self.check_memory()

    def check_memory(self) -> None:
        """Once, after the first turn: did agy's memory hook inject the profile? A silent failure is pushed."""
        selection = self.spec.get("memory")
        if self.memory_checked or not isinstance(selection, dict) or not self.session:
            return
        self.memory_checked = True
        self.job.update(memory_checked=True)
        path = transcript_path(self.session)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return  # No transcript where agy 1.5 keeps it: nothing to check against.
        view = self.job.read().get("memory_view") or {}
        header = f"# Workspace memory - profile `{view.get('profile') or selection.get('profile')}`"
        if header in text:
            self.job.append_event("memory_injected", profile=view.get("profile"))
        else:
            self.job.append_event("memory_missing", push=True, profile=view.get("profile"), message=(
                "agy ran the turn without the workspace memory; check that memory-framework's mem-v4 agy plugin "
                "is installed and enabled and that `mem` works"))

    # -- messages from agy ---------------------------------------------------------

    def exited(self) -> Stop:
        assert self.acp is not None
        try:
            self.acp.process.wait(timeout=3)  # Let its last words reach stderr.
        except Exception:
            pass
        return Stop("failed", "agy acp exited: " + (self.acp.stderr_text()[-1500:] or "no output"))

    def handle(self, message: dict) -> None:
        if message.get("closed"):
            raise self.exited()
        if "response" in message:
            self.prompt_done(message["response"], message.get("result"), message.get("error"))
            return
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" in message:
            self.agent_request(message["id"], method, params)
        elif method == "session/update":
            update = params.get("update")
            if isinstance(update, dict):
                self.update(update)

    def update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") if isinstance(update.get("content"), dict) else {}
            if content.get("type") == "text" and self.turn_kind is not None:
                self.chunks.append(str(content.get("text") or ""))
        elif kind == "tool_call":
            self.close_segment()
            title, _ = clip(str(update.get("title") or update.get("name") or ""), 400)
            self.job.append_event("tool", turn=self.turn_number, title=title, kind=update.get("kind"))
        elif kind == "tool_call_update":
            if update.get("status") == "failed":
                title, _ = clip(str(update.get("title") or update.get("name") or ""), 400)
                self.job.append_event("tool_failed", turn=self.turn_number, title=title)
        elif kind == "usage_update":
            if isinstance(update.get("used"), int):
                before, used = self.usage.get("context_tokens"), update["used"]
                ours = self.turn_kind == "compact" or self.after_own_compaction
                if self.turn_kind != "compact":
                    self.after_own_compaction = False
                if (not ours and self.turn_kind == "turn" and isinstance(before, int)
                        and before >= OWN_COMPACTION_FROM and used < before // 2):
                    self.job.append_event("compacted", by="agy", turn=self.turn_number, context_tokens=used,
                                          before=before)
                self.usage["context_tokens"] = used
            if isinstance(update.get("size"), int):
                self.usage["context_window"] = update["size"]
        elif kind == "plan":
            entries = update.get("entries") if isinstance(update.get("entries"), list) else []
            self.job.append_event("plan", turn=self.turn_number, entries=[
                {"content": str(e.get("content"))[:300], "status": e.get("status")} for e in entries if isinstance(e, dict)
            ][:30])
        elif kind == "session_info_update" and update.get("title"):
            self.job.update(title=str(update["title"])[:200])
        elif kind == "config_option_update":
            self.take_options(update.get("configOptions"))

    def agent_request(self, request_id: object, method: str, params: dict) -> None:
        assert self.acp is not None
        if method == "session/request_permission":
            self.permission(request_id, params)
        else:
            self.acp.respond_error(request_id, f"{method} is not supported by agy-subagent")

    def permission(self, request_id: object, params: dict) -> None:
        assert self.acp is not None
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        what = call.get("title") or call.get("name") or "a tool call"
        raw = call.get("rawInput") if call.get("rawInput") is not None else call.get("args")
        summary, _ = clip(f"{what}" + (f" {json.dumps(raw, ensure_ascii=False)}" if raw else ""), 1500)
        refusal = self.choice(options, ("reject_once", "reject_always"))
        if self.spec.get("approvals") != "ask":
            self.job.append_event("approval_declined", turn=self.turn_number, request=summary)
            self.acp.respond(request_id, refusal)
            return
        self.pending_counter += 1
        key = f"r{self.pending_counter}"
        self.pending[key] = {
            "rpc": request_id, "options": options, "refusal": refusal,
            "deadline": time.monotonic() + float(self.spec.get("approval_timeout") or 600),
        }
        self.job.append_event("approval_request", push=True, turn=self.turn_number, request=key, summary=summary)

    @staticmethod
    def choice(options: list[dict], kinds: tuple[str, ...]) -> dict:
        for kind in kinds:
            for option in options:
                if option.get("kind") == kind and option.get("optionId"):
                    return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    def answer(self, command: dict) -> None:
        assert self.acp is not None
        key = str(command.get("request") or "")
        pending = self.pending.pop(key, None)
        if pending is None:
            self.job.append_event("warning", message=f"no open request {key!r} to answer")
            return
        decision = command.get("decision")
        kinds = {"accept": ("allow_once", "allow_always"), "acceptForSession": ("allow_always", "allow_once"),
                 "decline": ("reject_once", "reject_always")}.get(str(decision))
        outcome = self.choice(pending["options"], kinds) if kinds else {"outcome": {"outcome": "cancelled"}}
        self.acp.respond(pending["rpc"], outcome)
        self.job.append_event("approval_answered", turn=self.turn_number, request=key, decision=decision)

    # -- requests from callers -----------------------------------------------------

    def command(self, command: dict) -> None:
        kind = command.get("type")
        if kind == "turn":
            if self.turn_kind is None and self.compact_due():
                self.queue.append(command)
                self.compact_first()
            elif self.turn_kind is None:
                self.begin_turn(command)
            elif command.get("queue") or self.turn_kind == "compact":
                self.queue.append(command)
                self.job.append_event("queued", turn=self.turn_number)
            else:
                self.steer(command)
        elif kind == "interrupt":
            self.queue.clear()
            self.interrupt()
        elif kind == "answer":
            self.answer(command)
        elif kind == "compact":
            if self.turn_kind is None:
                self.begin_turn({}, kind="compact")
            else:
                self.job.append_event("warning", message="compaction needs an idle job")
        elif kind == "stop":
            self.stop_requested = "stopped"
            self.queue.clear()
            self.interrupt()

    def take_commands(self) -> None:
        if not self.job.has_commands():
            return
        provisional = self.turn_kind is None
        if provisional:
            # Say "running" before the request files disappear, so no reader sees an idle job
            # between a message being taken and its turn being started.
            self.job.update(status="running")
        for command in self.job.take_commands():
            self.command(command)
        if provisional and self.turn_kind is None and not self.queue:
            self.job.update(status="idle")

    def tick(self) -> None:
        now = time.monotonic()
        for key, pending in list(self.pending.items()):
            if now >= pending["deadline"]:
                self.pending.pop(key)
                assert self.acp is not None
                self.acp.respond(pending["rpc"], pending["refusal"])
                self.job.append_event("approval_declined", turn=self.turn_number, request=key, reason="no answer in time")
        if self.turn_kind is not None:
            if self.stop_requested and self.interrupting and now - self.interrupt_sent > STOP_GRACE:
                # agy did not end the turn after the cancel: closing it ends the turn too.
                raise Stop(self.stop_requested)
            limit = float(self.spec.get("turn_timeout") or 0)
            if limit > 0 and now - self.turn_started > limit and not self.interrupting:
                self.job.append_event("warning", message=f"turn exceeded its {limit:.0f}s limit; interrupting")
                self.interrupt()
            return
        if self.stop_requested:
            raise Stop(self.stop_requested)
        if self.queue:
            if self.compact_due():
                self.compact_first()
            else:
                self.begin_turn(self.queue.pop(0))
            return
        if now - self.idle_since > float(self.spec.get("linger") or 300) and not self.job.has_commands():
            raise Stop("detached")

    # -- main loop -----------------------------------------------------------------

    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop_requested", "stopped") or self.interrupt())
        status, error = "failed", None
        try:
            self.start_agent()
            assert self.acp is not None
            self.idle_since = time.monotonic()
            while True:
                try:
                    self.handle(self.acp.incoming.get(timeout=0.2))
                    continue  # Drain agy first; commands and timers run when it is quiet.
                except queue.Empty:
                    pass
                if not self.acp.alive:
                    raise self.exited()
                self.take_commands()
                self.tick()
        except Stop as stop:
            status, error = stop.status, stop.error
        except (AcpError, memory.MemorySetupError, StoreError) as exc:
            error = str(exc)
        except Exception as exc:  # The job record must say what happened, whatever it was.
            error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        finally:
            if self.acp is not None:
                self.acp.close()
            was_running = self.turn_kind is not None
            if status == "failed":  # The push first, as in finish_turn.
                self.job.append_event("failed", push=True, error=error, during_turn=was_running)
            self.job.update(status=status, error=error, usage=self.usage, pid=None)
            if status == "stopped":
                self.job.append_event("stopped")
            elif status != "failed":
                self.job.append_event("detached")


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    job = Job(arguments[0])
    os.umask(0o077)
    with job.worker_lock() as held:
        if not held:
            return 0  # Another worker already serves this job.
        Worker(job).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
