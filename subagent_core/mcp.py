"""MCP binding of the common interface (stdio, newline-delimited JSON-RPC 2.0), for every kind.

Tools mirror the CLI commands, named `<prefix>_<operation>`, except `wait`: nothing here waits for
a subagent's report, since the host's hooks bring it (see `subagent_core.hostpush`). Start, send
and answer return at once, except under `--bells` (agy, which runs them in the background): then
each leaves its request open as a doorbell that is answered only to wake the parent when its
subagents have news, and `<prefix>_wait` is a doorbell that does no work (see
`subagent_core.bells`). Each call runs on its own thread, so the server keeps answering while
a status that came again too soon is held until something changes.

Who called is not always known here. A job's parent is, in this order: the kind's explicit
variable (`CODEX_SUBAGENT_PARENT`, ...); the calling conversation the request names in its `_meta`
(agy sends `antigravity.google/conversation_id`, which is sure; Codex sends `threadId`); the host's
own session variable in this server's environment (only the host given with `--host`); else a
placeholder unique to this server. All but the explicit one and agy's are provisional
(`parent_provisional` in the job record): the host's `PostToolUse` hook, which sees the call,
confirms or replaces them. Only a sure or a request-named parent has its updates delivered by the
hooks before that.

Under `--host claude`, start, send and answer carry `_meta` `anthropic/alwaysLoad`, so that Claude
Code loads them up front instead of behind its tool search: the model can then make them in its
first reply, alongside its own work, as it does with Claude Code's own `Agent` tool (see
docs/codex-subagent-design.md, "Receipts").
`--listen`, the old mode in which agy ran start and send in the background until a report, is
accepted and ignored.

A kind subclasses `McpServer` with its names, the parameters only it has and its own tools.
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import sys
import threading
import time
from types import ModuleType

from . import bells as doorbells
from . import family as families
from . import fmt, marks
from .api import DECISIONS, ApiError
from .store import CALLER_GUESSED, CALLER_REPORTED, CALLER_UNKNOWN, PLACEHOLDER_PARENT, StoreError

LOOK_AGAIN = 120.0  # a status asked again this soon, with nothing new, says so
DISPATCH = ("start", "send", "answer")   # calls that hand work to subagents and return at once
DOORBELLS = (*DISPATCH, "wait")         # under --bells, calls that stay open until news
BELL_MAX = 86000.0  # a doorbell is answered before agy's time limit for the call (86400 s) ends it
AGY_CALLER = "antigravity.google/conversation_id"
ALWAYS_LOAD = "anthropic/alwaysLoad"   # Claude Code 2.1.285+: load the tool up front, not behind tool search


def schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def caller_in(request_meta: object) -> tuple[str | None, bool]:
    """The conversation an MCP request says it comes from (`params._meta`), and whether that is sure.

    agy 1.5.26 sends `antigravity.google/conversation_id`, the calling conversation itself, which is
    the one its hooks name (and `root_conversation_id`, the top one, which is not used). Codex 0.174
    sends `threadId` and `sessionId`, and `x-codex-turn-metadata.thread_id`; its hooks confirm them.
    """
    if not isinstance(request_meta, dict):
        return None, False
    sure = request_meta.get(AGY_CALLER)
    if isinstance(sure, str) and sure.strip():
        return sure.strip(), True
    turn = request_meta.get("x-codex-turn-metadata")
    candidates = [request_meta.get(key) for key in ("threadId", "sessionId", "conversationId")]
    if isinstance(turn, dict):
        candidates += [turn.get("thread_id"), turn.get("session_id")]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip(), False
    return None, False


class McpServer:
    NAME = ""             # server and plugin name, e.g. codex-subagent
    PREFIX = ""           # tool name prefix, e.g. codex
    TITLE = ""            # the subagent in prose, e.g. Codex, Antigravity (agy)
    PROCESS = ""          # what `stop` ends, e.g. Codex
    CONVERSATION = ""     # what a job continues, e.g. Codex thread
    JOINS = ""            # what a message does to a running turn: steers, joins
    PARENT_ENV = ""       # explicit parent ID for jobs this server starts
    EXAMPLE_ID = ""       # e.g. cx-1a2b3c4d
    VERSION = ""
    api: ModuleType       # the kind's api module
    fmt: ModuleType       # the kind's fmt module
    # What the agent of a host that has subagents of its own should know about choosing between
    # them and these, by host (`mcp --host`): added to the instructions and the start tool.
    HOST_NOTES: dict[str, str] = {}

    # -- what only a kind has ----------------------------------------------------------------

    @classmethod
    def start_properties(cls) -> dict:
        """Parameters of the start tool that only this kind has."""
        return {}

    @classmethod
    def send_properties(cls) -> dict:
        return {
            "model": {"type": "string", "description": "Switch the job to this model from this message on."},
            "effort": {"type": "string", "description": "Switch the effort from this message on."},
        }

    @classmethod
    def own_tools(cls) -> list[dict]:
        """Tools only this kind has (models, ...)."""
        return []

    def start_job(self, a: dict, launch: dict) -> dict:
        """Call the kind's `api.start` with the shared and its own parameters, and `launch`
        (parent, parent_provisional, host, meta) as keyword arguments."""
        raise NotImplementedError

    def call_own(self, name: str, a: dict) -> str | None:
        """Answer one of the kind's own tools; None when `name` is not one of them."""
        return None

    # -- descriptions --------------------------------------------------------------------------

    @classmethod
    def a_title(cls) -> str:
        return ("an " if cls.TITLE[:1].lower() in "aeiou" else "a ") + cls.TITLE

    @classmethod
    def instructions(cls) -> str:
        p = cls.PREFIX
        return (
            f"Run {cls.TITLE} as a subagent. {p}_start returns a job ID at once and the work continues in the "
            f"background; so do {p}_send (it answers or redirects a job: it {cls.JOINS} a running turn, or starts "
            f"the next turn of the same {cls.CONVERSATION}) and {p}_answer. The subagent's questions, important "
            "findings and the final answer of each turn reach you by themselves (with the subagents plugin), "
            "with the latest progress of those still working; routine progress does not wake you. There is "
            f"nothing to wait for and nothing to poll: do not call {p}_status or sleep to wait for a subagent. "
            "If you have other work of your own for the request, make its calls in the same reply as the start; "
            "when you have nothing else to do, end your turn: you are continued with the news. "
            f"{p}_status shows a job's progress and what it is doing."
        )

    @classmethod
    def tools(cls) -> list[dict]:
        p = cls.PREFIX
        job = {"type": "string", "description": f"The job's name, or its ID from {p}_start, e.g. {cls.EXAMPLE_ID}."}
        listed = [
            {
                "name": f"{p}_start",
                "description": (
                    f"Start {cls.a_title()} subagent on a task and return immediately with its job ID. Write the "
                    "prompt as a complete brief: the subagent starts with no knowledge of this conversation. "
                    "Choose its memory. Give it a name; the name works wherever a job is asked for. If you have "
                    "other work of your own for the request, make its calls in this same reply."
                ),
                "inputSchema": schema({
                    "prompt": {"type": "string", "description": "The task, self-contained."},
                    "memory": {"type": "string", "description": (
                        "The subagent's workspace memory: `inherit` (yours), `none`, or a memory profile from "
                        f"{p}_memory_profiles. Pick what fits its task.")},
                    "name": {"type": "string", "description": "A short name for the subagent, e.g. reviewer. Usable in place of the job ID."},
                    **cls.start_properties(),
                    "memory_workspace": {"type": "string", "description": "Directory whose memory store to use. Default: yours, else found from cwd."},
                    "memory_mode": {"type": "string", "enum": ["mainline", "readonly"]},
                    "cwd": {"type": "string", "description": "Working directory of the subagent. Default: this server's directory."},
                    "approvals": {"type": "string", "enum": ["decline", "ask"], "description": (
                        f"When {cls.PROCESS} asks for approval: decline (default) or push the request to you "
                        f"(answer with {p}_answer).")},
                    "instructions": {"type": "string", "description": "Extra instructions for the subagent."},
                    "turn_timeout": {"type": "number", "description": "Interrupt a turn after this many seconds. Default: no limit."},
                    "meta": {"type": "object", "description": (
                        "Your own labels for the job, an object of string values (e.g. {\"ticket\": \"T-12\"}). "
                        "Kept with the job and shown by status as given; the subagent never sees them.")},
                }, ("prompt", "memory", "name")),
            },
            {
                "name": f"{p}_send",
                "description": (
                    f"Send a job another message. If its turn is running the message {cls.JOINS} it (use this to "
                    f"answer a question it pushed); otherwise it starts the next turn in the same "
                    f"{cls.CONVERSATION}, with its context intact."
                ),
                "inputSchema": schema({
                    "job": job, "prompt": {"type": "string"},
                    "queue": {"type": "boolean", "description": "Run after the current turn instead."},
                    **cls.send_properties(),
                }, ("job", "prompt")),
            },
            {
                "name": f"{p}_status",
                "description": ("Status, model, memory, context usage, what it is doing (tool calls, latest action), "
                                "latest progress note and unread updates of one job, or of every job this session "
                                "started. It answers at once; updates reach you by themselves, so do not ask again "
                                "to wait for them."),
                "inputSchema": schema({"job": job}),
            },
            {
                "name": f"{p}_result",
                "description": "The full final answer of a job's finished turn (the latest by default).",
                "inputSchema": schema({"job": job, "turn": {"type": "integer"}}, ("job",)),
            },
            {
                "name": f"{p}_events",
                "description": ("A job's journal: its messages, commands and tool calls, file changes. For checking on a "
                                "long job."),
                "inputSchema": schema({"job": job, "after": {"type": "integer", "description": "Only events after this number."}}, ("job",)),
            },
            {
                "name": f"{p}_cancel",
                "description": f"Interrupt a job's running turn. The job stays usable; {p}_send continues it.",
                "inputSchema": schema({"job": job}, ("job",)),
            },
            {
                "name": f"{p}_stop",
                "description": f"End a job's {cls.PROCESS} process. Its {cls.CONVERSATION} stays; {p}_send resumes it.",
                "inputSchema": schema({"job": job}, ("job",)),
            },
            {
                "name": f"{p}_answer",
                "description": "Answer an approval request or question a job pushed (jobs started with approvals=ask).",
                "inputSchema": schema({
                    "job": job, "request": {"type": "string", "description": "Request ID from the pushed update, e.g. r1."},
                    "decision": {"type": "string", "enum": list(DECISIONS)},
                    "text": {"type": "string", "description": "The answer, when the request is a question."},
                }, ("job", "request")),
            },
            {
                "name": f"{p}_memory_profiles",
                "description": "The memory a subagent can be given here: inherit, none, or a profile of the workspace's store.",
                "inputSchema": schema({"cwd": {"type": "string"}, "memory_workspace": {"type": "string"}}),
            },
            *cls.own_tools(),
        ]
        read_only = {f"{p}_{name}" for name in ("status", "result", "events", "memory_profiles", "models", "homes")}
        for tool in listed:
            # Hosts use these to decide which calls need the user's approval.
            tool["annotations"] = (
                {"readOnlyHint": True, "openWorldHint": False} if tool["name"] in read_only
                else {"readOnlyHint": False, "destructiveHint": tool["name"] in (f"{p}_cancel", f"{p}_stop"),
                      "openWorldHint": True}
            )
        return copy.deepcopy(listed)

    # -- doorbells (`--bells`) ------------------------------------------------------------------

    @classmethod
    def bells_note(cls) -> str:
        return (
            f"Here {cls.PREFIX}_start, {cls.PREFIX}_send and {cls.PREFIX}_answer run in the background and stay "
            "open: such a call completes only when one of your subagents has news for you, which comes with it, "
            "and it wakes you if you have ended your turn. Do not wait for it. Refer to a job by its name. If you "
            f"are told that nothing is listening for subagents still working, make one {cls.PREFIX}_wait call."
        )

    @classmethod
    def wait_tool(cls) -> dict:
        return {
            "name": f"{cls.PREFIX}_wait",
            "description": (
                "Listen for your subagents, of every kind, in the background: the call stays open and completes "
                "when one of them has news for you, which comes with it. Make this call, and only when you are "
                "told that nothing is listening for subagents still working; then carry on or end your turn."
            ),
            "inputSchema": schema({}),
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        }

    def _hang(self, parent: str) -> "doorbells.Bell | None":
        bell = doorbells.Bell.hang(self.api.API.Job.state_root(), parent)
        if bell is None:
            return None
        with self._bells_lock:
            self._own[parent] = self._own.get(parent, 0) + 1
            if parent not in self._ringers:
                self._ringers.add(parent)
                threading.Thread(target=self._ring_for, args=(parent,), daemon=True).start()
        return bell

    def _take_down(self, parent: str, bell: "doorbells.Bell") -> None:
        bell.take_down()
        with self._bells_lock:
            self._own[parent] = max(0, self._own.get(parent, 0) - 1)

    def _ring_for(self, parent: str) -> None:
        """Decide for the parent's doorbells while this server holds one of them."""
        ringer = doorbells.Ringer(parent, families.apis(self.api.API), self.api.API.ENV_PREFIX)
        while True:
            with self._bells_lock:
                if not self._own.get(parent):
                    self._ringers.discard(parent)
                    return
            try:
                ringer.tick()
            except Exception:
                pass  # Next time; a doorbell that never rings is answered at bell_max.
            time.sleep(doorbells.TICK)

    def _worth_waiting(self, parent: str) -> bool:
        family = families.Family({parent}, families.apis(self.api.API))
        members = family.members()
        return bool(family.working(members) or family.pending(members))

    def _rung(self, parent: str, bell: "doorbells.Bell", request_id: object) -> str | None:
        """Leave the request open until its doorbell rings: what to answer, or None if the host gave up."""
        bell.arm()
        began = time.monotonic()
        try:
            while True:
                text = bell.rung()
                if text is not None:
                    return text
                if request_id in self._cancelled:
                    return None
                if time.monotonic() - began >= self.bell_max:
                    return (f"Nothing new yet from your subagents, which are still working; this call could not stay "
                            f"open longer. Make one {self.PREFIX}_wait call to keep listening.")
                time.sleep(doorbells.POLL)
        finally:
            self._take_down(parent, bell)

    # -- one connection -------------------------------------------------------------------------

    def __init__(self, listen: bool = False, host: str | None = None, bells: bool = False) -> None:
        del listen  # `--listen` (background calls that stay open until a report) is gone; accepted and ignored.
        self.host = host
        self.bells = bells
        self._bells_lock = threading.Lock()
        self._own: dict[str, int] = {}
        self._ringers: set[str] = set()
        self.bell_max = float(os.environ.get("SUBAGENTS_BELL_MAX") or BELL_MAX)
        explicit = (os.environ.get(self.PARENT_ENV) or "").strip()
        detected, _ = (None, None) if explicit else self.api.detect_parent(host)
        if explicit:
            self.parent, self.parent_provisional = explicit, None
        elif detected:
            self.parent, self.parent_provisional = detected, CALLER_GUESSED
        else:
            self.parent = f"{PLACEHOLDER_PARENT}{os.getpid()}-{secrets.token_hex(3)}"
            self.parent_provisional = CALLER_UNKNOWN
        self.started: list[str] = []
        self._looked: dict[tuple, tuple[float, tuple]] = {}
        self._cancelled: set = set()
        self._out = threading.Lock()

    def host_note(self) -> str:
        return self.HOST_NOTES.get(self.host or "", "")

    def listed_tools(self) -> list[dict]:
        tools = self.tools()
        note = self.host_note()
        p = self.PREFIX
        for tool in tools:
            if self.bells and tool["name"] in (f"{p}_start", f"{p}_send", f"{p}_answer"):
                tool["description"] = (tool["description"].replace(" and return immediately with its job ID", "")
                                       + " The call runs in the background and stays open until one of your "
                                       "subagents has news for you, which comes with it: do not wait for it.")
            if note and tool["name"] == f"{p}_start":
                tool["description"] += " " + note
            if self.host == "claude" and tool["name"] in {f"{p}_{operation}" for operation in DISPATCH}:
                tool["_meta"] = {ALWAYS_LOAD: True}
        if self.bells:
            tools.append(self.wait_tool())
        return tools

    def server_instructions(self) -> str:
        return "\n\n".join(filter(None, [self.instructions(), self.bells_note() if self.bells else "", self.host_note()]))

    def write(self, message: dict) -> None:
        with self._out:
            sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def roots(self) -> list:
        return [kind.Job.state_root() for kind in families.apis(self.api.API) if kind.Job.state_root().is_dir()]

    def caller(self, request_meta: object) -> str:
        named, _ = caller_in(request_meta)
        return named if named and self.parent_provisional else self.parent

    def launch(self, a: dict, request_meta: object = None) -> dict:
        """Who a start call comes from, as `api.start` keywords, with the caller's `meta`."""
        parent, provisional = self.parent, self.parent_provisional
        named, sure = caller_in(request_meta)
        if provisional and named:
            parent, provisional = named, None if sure else CALLER_REPORTED
        return {"parent": parent, "parent_provisional": provisional, "host": self.host or "mcp", "meta": a.get("meta")}

    def call(self, name: str, a: dict, request_meta: object = None, request_id: object = None) -> str:
        api, p = self.api, self.PREFIX
        if a.get("job"):
            a = dict(a, job=api.resolve(a["job"], self.started))
        operation = name[len(p) + 1:] if name.startswith(p + "_") else ""
        if operation == "start":
            view = self.start_job(a, self.launch(a, request_meta))
            self.started.append(str(view["job"]))
            return fmt.job_text(view) + ("\nIts questions, findings and final answer reach you by themselves, so do "
                                         "not wait or poll for them: carry on with your own work, or end your turn "
                                         "when you have nothing else to do.")
        if operation == "send":
            view = api.send(a["job"], a["prompt"], queue=bool(a.get("queue")), model=a.get("model"),
                            effort=a.get("effort"))
            return fmt.job_text(view)
        if operation == "status":
            jobs = [a["job"]] if a.get("job") else list(dict.fromkeys(self.started))
            if not jobs:
                return "This session has started no job."
            note = self.repeated(self.caller(request_meta), ("status", *jobs), jobs)
            return note + "\n".join(fmt.job_text(api.status(job)) for job in jobs)
        if operation == "result":
            value = api.result(a["job"], a.get("turn"))
            return value["final"] if value.get("final") is not None else str(value.get("note"))
        if operation == "events":
            after = int(a.get("after") or 0)
            note = ""
            if after and not api.events(a["job"], after)["events"]:
                note = self.repeated(self.caller(request_meta), ("events", a["job"], after), [a["job"]])
            value = api.events(a["job"], after)
            return note + ("\n".join(
                f"{event['seq']}{'*' if event.get('push') else ''} {api.describe_event(event)}" for event in value["events"]
            ) or "No events.")
        if operation in ("cancel", "stop"):
            return fmt.job_text(getattr(api, operation)(a["job"]))
        if operation == "answer":
            return fmt.job_text(api.answer(a["job"], a["request"], a.get("decision") or "decline", a.get("text")))
        if operation == "memory_profiles":
            return fmt.profiles_text(api.memory_profiles(cwd=a.get("cwd"), memory_workspace=a.get("memory_workspace")))
        if operation == "wait" and self.bells:
            return ""  # A doorbell that does no work.
        own = self.call_own(name, a)
        if own is not None:
            return own
        raise ApiError(f"unknown tool: {name}")

    # -- a look that comes again too soon ---------------------------------------------------------

    def _state(self, jobs: list[str]) -> tuple:
        """What counts as a change: a push, a progress note, a status. Tool activity does not."""
        state = []
        for job_id in jobs:
            job = self.api.API.Job(job_id)
            try:
                live = job.read().get("live") or {}
                state.append((job_id, job.effective_status(), job.last_pushed(), live.get("last_progress_at")))
            except StoreError:
                state.append((job_id, "gone", None, None))
        return tuple(state)

    def repeated(self, caller: str, key: tuple, jobs: list[str]) -> str:
        """A note for a look that repeats the last one (same caller, same jobs) within LOOK_AGAIN
        seconds while a job works, with nothing changed and no word from the user since, or "".

        The look is answered at once all the same. It used to be held until something changed,
        so that polling cost time rather than calls; but a held call holds the host's turn too,
        and the user's next message waits behind it (it reaches the host's hooks only when the
        call ends). Updates reach the parent by themselves: the note says so."""
        now = time.time()
        state = self._state(jobs)
        before = self._looked.get((caller, key))
        self._looked[(caller, key)] = (now, state)
        if not before or now - before[0] > LOOK_AGAIN or before[1] != state:
            return ""
        if not any(entry[1] in ("starting", "running") for entry in state):
            return ""
        if marks.prompted_at(self.roots(), caller) > before[0]:
            return ""
        return (f"(Nothing has changed since you looked {now - before[0]:.0f} seconds ago. Updates reach you by "
                "themselves: do not poll; end your turn when you have nothing else to do.)\n")

    # -- the wire --------------------------------------------------------------------------------

    def handle_call(self, request_id: object, params: dict) -> None:
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        name = str(params.get("name"))
        request_meta = params.get("_meta")
        operation = name[len(self.PREFIX) + 1:] if name.startswith(self.PREFIX + "_") else ""
        bell = None
        if self.bells and operation in DOORBELLS:
            parent = self.caller(request_meta)
            if operation == "wait" and not self._worth_waiting(parent):
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": (
                    "Nothing to wait for: no subagent of yours is working, and there is no news.")}], "isError": False}})
                return
            # Hung before the work, so that the host's Stop hook, which may run before the work is
            # done, knows something will wake the parent.
            bell = self._hang(parent)
        try:
            text, failed = self.call(name, arguments, request_meta, request_id), False
        except ApiError as exc:
            text, failed = f"error: {exc}", True
        except KeyError as exc:
            text, failed = f"error: missing argument {exc}", True
        except Exception as exc:
            text, failed = f"error: {type(exc).__name__}: {exc}", True
        if bell is not None:
            if failed:
                self._take_down(self.caller(request_meta), bell)  # Its error is the news: answer at once.
            else:
                rung = self._rung(self.caller(request_meta), bell, request_id)
                if rung is None:
                    self._cancelled.discard(request_id)
                    return  # The host gave up on it; it expects no answer.
                text = rung
        if request_id in self._cancelled:
            self._cancelled.discard(request_id)
            return  # The host gave up on it; it expects no answer.
        self.write({"jsonrpc": "2.0", "id": request_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": failed}})

    def serve(self) -> int:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            method, request_id = message.get("method"), message.get("id")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if method == "notifications/cancelled" and params.get("requestId") is not None:
                self._cancelled.add(params["requestId"])
                continue
            if request_id is None:
                continue  # Other notifications need no answer.
            if method == "initialize":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {
                    "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.NAME, "version": self.VERSION},
                    "instructions": self.server_instructions(),
                }})
            elif method == "ping":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {}})
            elif method == "tools/list":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.listed_tools()}})
            elif method == "tools/call":
                threading.Thread(target=self.handle_call, args=(request_id, params), daemon=True).start()
            else:
                self.write({"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32601, "message": f"method not found: {method}"}})
        return 0
