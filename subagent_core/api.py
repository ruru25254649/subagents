"""The common interface: every operation a host can ask for, for every kind of subagent.

A kind (Codex, agy) subclasses `Api` with its settings, its `start` and its discovery
operations, and exposes one instance's methods as its module-level functions. The CLI and the
MCP server are thin bindings of those functions. Each takes plain values and returns a
JSON-serialisable dict; failures raise `ApiError` with a message meant for the calling agent.
"""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import family as families
from .store import ACTIVE_STATUSES, Job, StoreError

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
DECISIONS = ("accept", "acceptForSession", "decline", "cancel")


class ApiError(Exception):
    pass


META_ENTRIES = 64
META_TEXT = 4096


def check_meta(meta: object) -> dict[str, str]:
    """The caller's labels for a job: a flat object of strings, kept as given and never interpreted.

    They are written with the job record on every event, so their size is bounded.
    """
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ApiError("meta must be an object of string values")
    if len(meta) > META_ENTRIES:
        raise ApiError(f"meta has {len(meta)} keys; at most {META_ENTRIES}")
    for key, value in meta.items():
        if not isinstance(key, str) or not key.strip():
            raise ApiError(f"meta keys must be non-empty strings, got {key!r}")
        if not isinstance(value, str):
            raise ApiError(f"meta values must be strings; {key!r} is {type(value).__name__}")
        if len(key) > META_TEXT or len(value) > META_TEXT:
            raise ApiError(f"meta {key[:40]!r} is longer than {META_TEXT} characters")
    return dict(meta)


def parse_tokens(value: object) -> int | None:
    """`400000`, `400k` or `1.2m` as a token count: a subagent's auto-compact threshold."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ApiError(f"not a token count: {value!r}")
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*", str(value))
        if not match:
            raise ApiError(f"not a token count: {value!r} (use e.g. 400000 or 400k)")
        number = float(match.group(1)) * {"": 1, "k": 1e3, "m": 1e6}[match.group(2).lower()]
    if number < 1000:
        raise ApiError(f"auto-compact limit {value!r} is below 1000 tokens")
    return int(number)


def meta_pairs(pairs: list[str] | None) -> dict[str, str]:
    """`KEY=VALUE` arguments as meta; the value is taken as text, the last of a repeated key wins."""
    meta: dict[str, str] = {}
    for pair in pairs or []:
        key, separator, value = pair.partition("=")
        if not separator or not key.strip():
            raise ApiError(f"--meta needs KEY=VALUE, got {pair!r}")
        meta[key.strip()] = value
    return check_meta(meta)


class Api:
    Job: type[Job] = Job
    TITLE = "subagent"            # how the parent is told about it: "Codex", "agy"
    COMMAND = "subagent"          # the CLI, e.g. codex-subagent
    ENV_PREFIX = "SUBAGENT"       # of the kind's environment variables, e.g. CODEX_SUBAGENT
    TOOL_PREFIX = "subagent"      # of its MCP tools, e.g. codex (codex_start)
    WORKER = ""                   # module that runs one job, e.g. "codex_subagent.worker"
    PARENT_ENV = ""               # explicit parent ID, e.g. CODEX_SUBAGENT_PARENT; its host in HOST_ENV
    HOST_ENV = ""
    CONVERSATION = "thread"       # job record key of the subagent's own conversation
    CONVERSATION_NAME = "thread"  # in messages: "Codex thread", "agy session"
    JOINS = "steered"             # what a message does to a running turn
    READY_TIMEOUT = 45.0
    # How the calling agent is recognised, after the kind's own explicit variable, in this order.
    HOST_SESSIONS = (
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
    )
    memory = None                 # the kind's memory module (profiles)

    # -- who is asking ---------------------------------------------------------------

    def detect_parent(self, host: str | None = None) -> tuple[str | None, str | None]:
        """The calling agent's identity, from what its host exports to commands it runs.

        With `host`, only that host's own variable counts after the explicit one: a process the host
        started may have inherited another host's variable from further up (agy run from Claude
        Code's shell has Claude's session ID), and that would name the wrong agent.
        """
        sessions = [entry for entry in self.HOST_SESSIONS if host is None or entry[1] == host]
        for name, found in ((self.PARENT_ENV, os.environ.get(self.HOST_ENV)), *sessions):
            value = os.environ.get(name) if name else None
            if value and value.strip():
                return value.strip(), found
        return None, None

    def resolve(self, reference: object, among: list[str] | None = None) -> str:
        """A job ID from a job ID or a job name.

        A name is looked up among the caller's own jobs (`among`, else the jobs of the detected
        parent, else every job); when several share it the newest wins. A name only one job
        anywhere has is found too.
        """
        text = str(reference or "").strip()
        if self.Job.is_id(text):
            return text
        if not text or "/" in text or text.startswith("."):
            raise ApiError(f"unknown job: {text or '(empty)'}")
        if among is not None:
            candidates = [self.Job(job_id) for job_id in among]
        else:
            parent, _ = self.detect_parent()
            candidates = self.Job.jobs_of(parent) if parent else self.Job.all_jobs()
        matches = self._named(candidates, text)
        if not matches and among is None:
            matches = self._named(self.Job.all_jobs(), text)
            if len(matches) > 1:
                raise ApiError(f"several jobs are named {text}: " + ", ".join(job for _, job in sorted(matches))
                               + ". Use a job ID.")
        if not matches:
            raise ApiError(f"unknown job: {text} (not a job ID, and none of your jobs has that name)")
        return max(matches)[1]

    @staticmethod
    def _named(jobs: list[Job], name: str) -> list[tuple[str, str]]:
        found = []
        for job in jobs:
            try:
                record = job.read()
            except StoreError:
                continue
            if record.get("name") == name:
                found.append((str(record.get("created") or ""), job.id))
        return found

    def _job(self, reference: object) -> Job:
        job_id = self.resolve(reference)
        try:
            job = self.Job(job_id)
        except StoreError as exc:
            raise ApiError(str(exc)) from exc
        if not job.exists():
            raise ApiError(f"unknown job: {job_id}")
        return job

    # -- views -------------------------------------------------------------------------

    def view_fields(self, record: dict, spec: dict) -> dict[str, object]:
        """Fields of a job's view that only this kind has."""
        return {}

    def _view(self, job: Job, record: dict | None = None) -> dict[str, object]:
        record = record or job.read()
        spec = record.get("spec") or {}
        view: dict[str, object] = {
            "job": job.id,
            "name": record.get("name"),
            "status": job.effective_status(record),
            "parent": record.get("parent"),
            **self.view_fields(record, spec),
            "cwd": spec.get("cwd"),
            self.CONVERSATION: record.get(self.CONVERSATION),
            "turns": record.get("turns") or 0,
            "memory": (record.get("memory_view") or {}).get("profile") or spec.get("memory_choice"),
            "created": record.get("created"),
            "updated": record.get("updated"),
        }
        for key in ("title", "effective", "usage", "last", "error"):
            if record.get(key):
                view[key] = record[key]
        if record.get("parent_provisional"):
            view["parent_provisional"] = record["parent_provisional"]
        view["meta"] = record.get("meta") or {}
        if isinstance(record.get("live"), dict):
            view["live"] = record["live"]
        view["undelivered_pushes"] = len(job.pending_pushes())
        return view

    def describe(self, event: dict) -> str | None:
        """An event only this kind has, as the parent reads it; None for the common ones."""
        return None

    def describe_event(self, event: dict) -> str:
        """One event as the parent agent reads it."""
        own = self.describe(event)
        if own is not None:
            return own
        kind = event.get("type")
        if kind == "notify":
            label = {"question": "asks", "finding": "reports a finding", "progress": "reports progress"}.get(
                str(event.get("kind")), "says")
            return f"{label}: {event.get('message')}"
        if kind == "turn_completed":
            usage = event.get("usage") or {}
            size = ""
            if usage.get("context_tokens") and usage.get("context_window"):
                size = f", context {usage['context_tokens']}/{usage['context_window']} tokens"
            head = f"finished turn {event.get('turn')} ({event.get('status')}{size})"
            if event.get("error"):
                head += f" with error: {event['error']}"
            text = str(event.get("final") or "").strip() or "(no final message)"
            if event.get("truncated"):
                text += f"\n[truncated; full text in {event.get('final_path')}]"
            return f"{head}. Final answer:\n{text}"
        if kind == "approval_request":
            return (
                f"needs a decision (request {event.get('request')}): {event.get('summary')}. "
                "Answer with the `answer` operation: accept, acceptForSession or decline."
            )
        if kind == "failed":
            return f"failed: {event.get('error')}"
        if kind == "rejected":
            return f"did not take your message ({event.get('error')}); it is still available for another one"
        if kind == "memory_missing":
            return f"ran without its workspace memory (profile {event.get('profile')}): {event.get('message')}"
        if kind == "message":
            return f"says: {event.get('text')}"
        if kind == "send":
            return f"was sent ({event.get('delivery')}): {event.get('prompt')}"
        return f"{kind}: " + ", ".join(f"{k}={v}" for k, v in event.items() if k not in ("seq", "at", "type", "push"))

    def header(self) -> str:
        return f"Updates from {self.TITLE} subagents you started (delivered once, by {self.COMMAND}):\n"

    def render_pushes(self, pushes: list[dict]) -> str:
        """Pushed events of one or more jobs as one message for the parent."""
        lines = []
        for push in pushes:
            name = f" \"{push['name']}\"" if push.get("name") else ""
            lines.append(f"- {self.TITLE} subagent {push['job']}{name} {self.describe_event(push['event'])}")
        return "\n".join(lines)

    # -- starting and talking ------------------------------------------------------------

    def _spawn(self, job: Job) -> None:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(PACKAGE_ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
        job.update(status="starting", spawned=time.time(), error=None)
        log = open(job.dir / "worker.log", "ab", opener=lambda p, f: os.open(p, f, 0o600))
        try:
            subprocess.Popen(
                [sys.executable, "-m", self.WORKER, job.id],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=environment,
                cwd=str(job.read()["spec"]["cwd"]), start_new_session=True, close_fds=True,
            )
        finally:
            log.close()

    @staticmethod
    def _await_ready(job: Job, seconds: float) -> dict:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            record = job.read()
            status = job.effective_status(record)
            if status != "starting" or time.monotonic() >= deadline:
                return record
            time.sleep(0.15)

    @staticmethod
    def _cwd(cwd: str | None) -> Path:
        directory = Path(cwd or os.getcwd()).expanduser()
        if not directory.is_dir():
            raise ApiError(f"cwd is not a directory: {directory}")
        return directory.resolve()

    def _memory(self, choice: str | None, workspace: str | None, mode: str | None, cwd: Path) -> dict | None:
        """The memory the caller chose for a new subagent, checked before anything starts."""
        if mode and mode not in ("mainline", "readonly"):
            raise ApiError("memory_mode must be `mainline` or `readonly`")
        try:
            return self.memory.resolve(choice, workspace=workspace, mode=mode, cwd=str(cwd))
        except self.memory.MemorySetupError as exc:
            raise ApiError(str(exc)) from exc

    def _launch(self, prompt: str, spec: dict, *, name: str | None, parent: str | None, host: str | None,
                ready_timeout: float, starting: str, parent_provisional: str | None = None,
                meta: dict | None = None) -> dict[str, object]:
        """Create the job for a checked `spec`, queue its first prompt and start its worker.

        `parent_provisional` says how a parent no host hook has confirmed yet was found (see the
        store); `meta` is the caller's own labels, kept and shown as they are.
        """
        if parent is None:
            parent, detected = self.detect_parent()
            host = host or detected
        record: dict[str, object] = {"name": name, "parent": parent, "host": host, "status": "starting",
                                     "spec": spec, "turns": 0, "meta": meta or {}}
        if parent_provisional:
            record["parent_provisional"] = parent_provisional
        self.Job.prune()
        job = self.Job.create(record)
        job.append_event("created", prompt=prompt[:2000])
        job.enqueue("turn", prompt=prompt)
        self._spawn(job)
        record = self._await_ready(job, ready_timeout)
        view = self._view(job, record)
        if view["status"] == "failed":
            raise ApiError(f"job {job.id} could not start: {record.get('error')}")
        if view["status"] == "starting":
            view["note"] = f"still starting ({starting}); its updates will follow"
        return view

    def check_send(self, record: dict, model: str | None, effort: str | None) -> None:
        """Refuse settings this kind cannot switch to, before the message is queued."""

    def send(self, job_id: str, prompt: str, *, queue: bool = False, model: str | None = None,
             effort: str | None = None, ready_timeout: float | None = None) -> dict[str, object]:
        """Send the subagent another message: it joins a running turn, or starts the next one."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ApiError("prompt is empty")
        job = self._job(job_id)
        record = job.read()
        status = job.effective_status(record)
        if status not in ACTIVE_STATUSES and not record.get(self.CONVERSATION):
            raise ApiError(f"job {job.id} has no {self.CONVERSATION_NAME} to continue ({status}: {record.get('error')})")
        self.check_send(record, model, effort)
        if status == "running":
            delivery = "queued after the running turn" if queue else f"{self.JOINS} the running turn"
        else:
            delivery = "started a new turn"
        # Journalled before the worker can act on it, so the journal shows the message first.
        job.append_event("send", prompt=prompt[:2000], delivery=delivery, queue=bool(queue))
        job.enqueue("turn", prompt=prompt, queue=bool(queue), model=model, effort=effort)
        # A worker may be leaving (idle too long) just as the message arrives: make sure one takes it.
        deadline = time.monotonic() + 25  # A leaving worker holds its lock until its process has shut down.
        while job.has_commands() and time.monotonic() < deadline:
            if not job.worker_alive():
                job.append_event("respawned", previous=status)
                self._spawn(job)
                record = self._await_ready(job, self.READY_TIMEOUT if ready_timeout is None else ready_timeout)
                if job.effective_status(record) == "failed":
                    raise ApiError(f"job {job.id} could not resume: {record.get('error')}")
                delivery = f"resumed the {self.CONVERSATION_NAME}; the message starts a new turn"
                break
            time.sleep(0.1)
        view = self._view(job)
        view["delivery"] = delivery
        return view

    def _control(self, job_id: str, action: str, **data: object) -> dict[str, object]:
        job = self._job(job_id)
        if job.effective_status() not in ACTIVE_STATUSES:
            raise ApiError(f"job {job.id} is {job.effective_status()}; nothing to {action}")
        job.enqueue(action, **data)
        # Report the state after the worker has acted, not the moment the request was queued.
        deadline = time.monotonic() + (12 if action == "stop" else 3)
        while time.monotonic() < deadline and job.worker_alive():
            if not job.has_commands() and action != "stop":
                break
            time.sleep(0.1)
        return self._view(job)

    def cancel(self, job_id: str) -> dict[str, object]:
        """Interrupt the running turn. The job stays usable for another message."""
        return self._control(job_id, "interrupt")

    def stop(self, job_id: str) -> dict[str, object]:
        """End the job's worker now. The conversation remains and `send` can resume it."""
        return self._control(job_id, "stop")

    def compact(self, job_id: str) -> dict[str, object]:
        """Ask the subagent to compact its idle context now."""
        return self._control(job_id, "compact")

    def answer(self, job_id: str, request: str, decision: str = "decline", text: str | None = None) -> dict[str, object]:
        """Answer an approval request or a question the subagent pushed."""
        if decision not in DECISIONS:
            raise ApiError("decision must be " + ", ".join(DECISIONS[:-1]) + " or " + DECISIONS[-1])
        data: dict[str, object] = {"request": request, "decision": decision}
        if text is not None:
            data["text"] = text
        return self._control(job_id, "answer", **data)

    def adopt(self, job_id: str, parent: str, host: str | None = None) -> dict[str, object]:
        job = self._job(job_id)
        try:
            job.adopt(parent, host)
        except StoreError as exc:
            raise ApiError(str(exc)) from exc
        return self._view(job)

    # -- hearing back --------------------------------------------------------------------

    def _selected(self, job_id: str | None, parent: str | None) -> list[Job]:
        if job_id:
            return [self._job(job_id)]
        if parent is None:
            parent, _ = self.detect_parent()
        if not parent:
            raise ApiError("name a job, or a parent whose jobs to follow")
        return self.Job.jobs_of(parent)

    @staticmethod
    def _claim(jobs: list[Job], *, peek: bool) -> list[dict]:
        pushes = []
        for job in jobs:
            events = job.pending_pushes() if peek else job.claim_pushes()
            if not events:
                continue
            name = job.read().get("name")
            pushes.extend({"job": job.id, "name": name, "event": event} for event in events)
        pushes.sort(key=lambda push: str(push["event"].get("at")))
        return pushes

    def inbox(self, parent: str | None = None, *, job_id: str | None = None, peek: bool = False) -> dict[str, object]:
        """Everything the subagents pushed that the parent has not been given yet."""
        jobs = self._selected(job_id, parent)
        pushes = self._claim(jobs, peek=peek)
        return {
            "pushes": pushes,
            "text": self.render_pushes(pushes),
            "active": [job.id for job in jobs if job.effective_status() in ACTIVE_STATUSES[:2]],
        }

    def family(self, jobs: list[Job], parent: str | None = None) -> "families.Family":
        """`jobs` and every other subagent, of any kind, of the parents they belong to."""
        parents = {parent} if parent else set()
        for job in jobs:
            try:
                parents.add(str(job.read().get("parent") or ""))
            except StoreError:
                continue
        return families.Family(parents, families.apis(self), pinned=[(self, job) for job in jobs])

    def wait(self, job_id: str | None = None, *, parent: str | None = None, timeout: float = 0,
             poll: float = 0.1, jobs: list[str] | None = None) -> dict[str, object]:
        """Block until the parent's subagents have something for it, or until the jobs waited on
        stop working.

        What comes back is everything the parent's subagents of every kind have pushed and not
        delivered yet (each event once, here or through a host hook): `pushes` of this kind,
        `other_kinds` by command (`agy-subagent`: [...]), all in `text`, after updates have settled
        (see `subagent_core.family`). With `job_id` the wait ends when that job is no longer
        working, else when none is. `timeout` 0 waits without limit.
        """
        selected = [self._job(job) for job in jobs] if jobs is not None else self._selected(job_id, parent)
        family = self.family(selected, None if job_id or jobs is not None else parent)
        mine = {job.id for job in selected}
        ended: list[str] = []

        def stay(members: list, working: list[str]) -> bool:
            if not (mine & set(working) if job_id else working):
                ended.append("no job is working")
                return False
            return True

        with contextlib.ExitStack() as marks:
            for job in selected:
                marks.enter_context(job.listening())
            batches = family.listen(
                timeout if timeout and timeout > 0 else float("inf"), quiet=families.settle_seconds(self.ENV_PREFIX),
                stay=stay, poll=poll,
            )
        working = family.working()
        reason = "push" if batches else (ended[0] if ended else "timeout")
        own = [push for api, pushes in batches if api is self for push in pushes]
        others = {api.COMMAND: pushes for api, pushes in batches if api is not self}
        return {
            "reason": reason, "pushes": own, "other_kinds": others, "text": families.render(batches, headers=False),
            "working": working, "jobs": [self._view(job) for job in selected],
        }

    def status(self, job_id: str) -> dict[str, object]:
        return self._view(self._job(job_id))

    def list_jobs(self, parent: str | None = None, *, everything: bool = False) -> dict[str, object]:
        if everything:
            jobs = self.Job.all_jobs()
        else:
            if parent is None:
                parent, _ = self.detect_parent()
            jobs = self.Job.jobs_of(parent) if parent else self.Job.all_jobs()
        return {"jobs": [self._view(job) for job in jobs], "state": str(self.Job.state_root())}

    def events(self, job_id: str, after: int = 0, limit: int = 200) -> dict[str, object]:
        """The job's journal after event number `after`: messages, tool calls, status changes."""
        job = self._job(job_id)
        found = job.events(int(after))
        more = len(found) > limit
        return {"job": job.id, "events": found[:limit], "more": more, "status": job.effective_status()}

    def result(self, job_id: str, turn: int | None = None) -> dict[str, object]:
        """The full final answer of a finished turn (the latest by default)."""
        job = self._job(job_id)
        record = job.read()
        number = int(turn or record.get("turns") or 0)
        path = job.dir / "turns" / f"{number}.md"
        view = self._view(job, record)
        if not path.is_file():
            view["final"] = None
            view["note"] = "no finished turn yet" if number <= 1 else f"turn {number} has not finished"
            return view
        view.update(turn=number, final=path.read_text(encoding="utf-8"), final_path=str(path))
        return view

    # -- discovery -------------------------------------------------------------------------

    def memory_profiles(self, *, cwd: str | None = None, memory_workspace: str | None = None) -> dict[str, object]:
        """The memory a subagent can be given here: `inherit` (yours), `none`, or a profile of the store."""
        try:
            listing = self.memory.profiles(workspace=memory_workspace, cwd=str(Path(cwd or os.getcwd())))
        except self.memory.MemorySetupError as exc:
            raise ApiError(str(exc)) from exc
        own = (os.environ.get("MEM_PROFILE") or "").strip()
        listing["inherit"] = own or None
        return listing
