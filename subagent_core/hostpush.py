"""Host hooks that put a subagent's pushes in front of its parent, for every kind of subagent.

The parent agent is never asked to listen. Delivery is the runtime's job, as it is for the hosts'
own subagents:

- while the parent works, a hook adds what was pushed at its next step (Claude Code and Codex
  `PostToolUse`/`UserPromptSubmit` as `additionalContext`, agy `PreInvocation` as a system step);
- when the parent ends its turn with a subagent still working, something must wake it later.
  Claude Code: one hook stays behind in the background (`asyncRewake`) and wakes the agent when
  it exits with status 2. agy: the start, send and answer calls themselves, which agy runs in the
  background and the server leaves open as doorbells until there is news (see
  `subagent_core.bells`); its `PreInvocation` hook then hands the news over, and `Stop` lets the
  turn end. Stock Codex has no background hook that can wake an idle agent: there `Stop` holds the
  turn open until the subagent pushes, then continues the parent with the update. So does agy's
  when nothing else is listening and the agent, told so, did not open a doorbell (`<prefix>_wait`).
  A Codex built with rewake (the subagents fork, which sets `CODEX_HOOK_REWAKE=1` for the hooks of
  a TUI's session) wakes an idle agent when an async `Stop` hook exits with status 2: there the
  plugin's async `Stop` hook (`StopAsync`) listens as Claude Code's does, and `Stop` lets the turn
  end. The plugin registers both; each does nothing where the other applies.

The receipts of start, send and answer calls go back to the model as the host gives them, as for
the hosts' own subagents. Until 0.8 the hooks ended a reply made only of such calls instead; measured
against the hosts' own subagents, that saved next to no model call (a receipt shares the model call
that the reply's other calls need anyway) and held back what the parent had done until its
subagent reported (see docs/codex-subagent-design.md, "Receipts").

One hook listens for a parent at a time: the one that takes the parent's listener lock (see
`subagent_core.family`), for every kind; hosts that run a Stop's hooks one after another give the
next hook the same payload, and that one finds the Stop answered. What wakes the parent brings
every update there is, after updates that come close together have settled, and the latest
progress of the subagents still working, when the parent has not seen it yet.

Every pushed event is claimed once from the job store, so two channels never both deliver it. A
hook must never break the host: any failure gives the host's neutral answer.

The hooks also bind a job started through the MCP server to the conversation that made the call,
which the server itself may not know (see `subagent_core.mcp`), and note when the user spoke to
the parent (see `subagent_core.marks`).
"""
from __future__ import annotations

import json
import os
import re
import select
import sys
import time
from pathlib import Path

from . import bells as doorbells
from . import family as families
from . import marks
from .api import Api, ApiError
from .store import CALLER_REPORTED, CLAIM_TTL, StoreError, unbound

HOSTS = ("claude", "codex", "agy")
DOORBELL_WAIT = 2.0     # how long agy's Stop allows a server to hang the doorbell of a call just made
REWAKE = "CODEX_HOOK_REWAKE"  # set by a Codex whose async Stop hooks can wake the agent (exit status 2)


def _host_present(started_under: int) -> bool:
    """False once the host that started this hook is gone; its output would reach nobody."""
    if os.getppid() != started_under:
        return False
    try:
        poller = select.poll()
        poller.register(2, 0)
        return not any(flags & (select.POLLERR | select.POLLNVAL) for _, flags in poller.poll(0))
    except (OSError, ValueError):
        return True


class HostPush:
    """The hooks of every host, for every kind; `api` is the kind whose command runs them."""

    def __init__(self, api: Api, **_ignored: object):
        self.api = api
        self.kinds = families.apis(api)
        self.prefix = api.ENV_PREFIX
        tools = "|".join(re.escape(kind.TOOL_PREFIX) for kind in self.kinds)
        self.start_tool = re.compile(rf"(?:^|_)({tools})_start$")
        self.job_in_text = re.compile(r"\b(?:" + "|".join(re.escape(kind.Job.PREFIX) for kind in self.kinds) + r")[0-9a-f]{8}\b")

    # -- where things are ----------------------------------------------------------------------

    def roots(self) -> list[Path]:
        """The state roots of the kinds in use here."""
        return [kind.Job.state_root() for kind in self.kinds if kind.Job.state_root().is_dir()]

    def kind_of(self, tool_prefix_or_job: str):
        for kind in self.kinds:
            if tool_prefix_or_job in (kind.TOOL_PREFIX,) or tool_prefix_or_job.startswith(kind.Job.PREFIX):
                return kind
        return None

    def has_jobs(self, parent: str) -> bool:
        return any(kind.Job.has_jobs(parent) for kind in self.kinds)

    def family(self, parent: str) -> "families.Family":
        return families.Family({parent}, self.kinds)

    # -- what there is to deliver ----------------------------------------------------------------

    def _message(self, parent: str) -> str:
        """Every unread push of the parent's subagents, now (no settling: the parent is working)."""
        if not self.has_jobs(parent):
            return ""
        family = self.family(parent)
        text = families.render(family.claim())
        if text:
            still = families.still_working(family)
            text += ("\n" + still) if still else ""
        return text

    def _listen(self, parent: str, seconds: float, *, yield_to_others: bool = False, stay=None) -> str:
        """Stay until a subagent of this parent, of any kind, has something for it, and return it all.

        Returns "" when no job is working any more (or `stay` says so), when the host is gone, when
        time is up, or (`yield_to_others`) when another channel delivered a push meanwhile.
        """
        family = self.family(parent)
        host = os.getppid()
        batches = family.listen(
            seconds, quiet=families.settle_seconds(self.prefix), present=lambda: _host_present(host),
            stay=stay or (lambda members, working: bool(working)), yield_to_others=yield_to_others,
        )
        text = families.render(batches)
        if text:
            still = families.still_working(family)
            text += ("\n" + still) if still else ""
        return text

    def _stop(self, parent: str, payload: dict, *, sequential: bool, **listening) -> str:
        """Answer one Stop for every subagent of the parent: deliver, or stay until there is something.

        One hook answers a Stop: hooks of other kinds that run alongside find the lock taken. On a
        host that runs a Stop's hooks one after another (`sequential`; its payload must then differ
        from one Stop to the next), those that come after find the Stop answered.
        """
        family = self.family(parent)
        if not family.members():
            return ""
        event = families.stop_event(payload) if sequential else None
        if event and family.stop_answered(event):
            return ""
        with family.stop_lock() as mine:
            if not mine:
                return ""  # Another hook (an earlier turn's listener, or another kind's) has it.
            try:
                return self._listen(parent, self._listen_seconds(), **listening)
            finally:
                if event:
                    family.mark_stop(event)

    def _listen_seconds(self) -> float:
        return float(os.environ.get(f"{self.prefix}_LISTEN", "86000"))

    # -- whose job it is -------------------------------------------------------------------------

    def _unbound_named(self, kind, parent: str, name: str, since: float) -> str | None:
        """The newest job of `kind` called `name`, created since `since` (epoch seconds), that no
        host hook has bound yet and that may be `parent`'s. A job whose start request named another
        conversation is that one's, not a candidate.
        """
        since_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))  # job records keep seconds
        found = []
        for job in kind.Job.all_jobs():
            try:
                record = job.read()
            except StoreError:
                continue
            if record.get("name") != name or not unbound(record) or str(record.get("created") or "") < since_text:
                continue
            if record.get("parent_provisional") == CALLER_REPORTED and record.get("parent") != parent:
                continue
            found.append((str(record.get("created") or ""), job.id))
        return max(found)[1] if found else None

    def _bind(self, job_ids: list[str], parent: str, host: str) -> None:
        for job_id in job_ids:
            kind = self.kind_of(job_id)
            if kind is None:
                continue
            try:
                kind.adopt(job_id, parent, host)
            except ApiError:
                pass  # It belongs to a parent that was sure already.

    def _adopt(self, kind, parent: str, result: str, name: object, host: str, *, wait: float = 0.0,
               remember: bool = False) -> None:
        """Bind the job a start call created to the conversation that made the call.

        The result names the job when the call has returned, even when it failed after creating
        it. Without it (a host whose hook does not see the result), the job is the newest unbound
        one with the name given in the call, once it exists. If it does not exist within `wait`
        seconds and the call is `remember`ed, it is settled at a later hook event.
        """
        job_ids = list(dict.fromkeys(self.job_in_text.findall(result)))
        if job_ids or kind is None or not isinstance(name, str) or not name:
            self._bind(job_ids, parent, host)
            return
        deadline = time.monotonic() + wait
        while True:
            # A job of this call was created moments ago; an older one of the same name is not it.
            job_id = self._unbound_named(kind, parent, name, time.time() - CLAIM_TTL)
            if job_id:
                self._bind([job_id], parent, host)
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if remember:
            try:
                kind.Job.add_claim(parent, name, host)
            except (OSError, StoreError):
                pass

    def _settle_claims(self, parent: str) -> None:
        """Bind the jobs of earlier start calls of this parent that have appeared since."""
        for kind in self.kinds:
            claims = kind.Job.claims(parent)
            if not claims:
                continue
            settled = []
            for claim in claims:
                at = float(claim.get("at") or 0)
                if time.time() - at > CLAIM_TTL:
                    settled.append(claim)
                    continue
                # Only a job created after the call was made.
                job_id = self._unbound_named(kind, parent, str(claim.get("name")), at - 1)
                if job_id:
                    self._bind([job_id], parent, str(claim.get("host") or ""))
                    settled.append(claim)
            if settled:
                kind.Job.drop_claims(parent, settled)

    def _adopt_from_response(self, parent: str, tool: str, response: object, host: str) -> None:
        """A host whose hook sees the call's result (Claude Code, Codex): it names the job, if one
        was created, even when starting it failed."""
        match = self.start_tool.search(tool)
        if not match:
            return
        text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
        self._adopt(self.kind_of(match.group(1)), parent, text or "", None, host)

    # -- Claude Code -------------------------------------------------------------------------

    def claude(self, event: str, payload: dict) -> dict | None:
        """Pushes for a parent that is working: added to its context at this step."""
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent:
            return None
        if payload.get("agent_id"):
            return None  # A Claude Code subagent's own events; the job belongs to the session's main agent.
        if event == "UserPromptSubmit":
            marks.note_prompt(self.roots(), parent)
        if event == "PostToolUse":
            tool = str(payload.get("tool_name") or "")
            self._adopt_from_response(parent, tool, payload.get("tool_response"), "claude")
        text = self._message(parent)
        if not text:
            return None
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}

    def codex_stop_async(self, payload: dict) -> str:
        """Codex built with rewake (`CODEX_HOOK_REWAKE=1`, see docs/codex-subagent.md): the background
        Stop hook listens in the parent's place, as Claude Code's does. A returned text wakes it."""
        parent = payload.get("session_id")
        if os.environ.get(REWAKE) != "1" or not isinstance(parent, str) or not parent:
            return ""  # Stock Codex: the synchronous Stop hook holds the turn instead.
        self._settle_claims(parent)
        return self._stop(parent, payload, sequential=False)

    def claude_stop(self, payload: dict) -> str:
        """The parent ended its turn: listen in its place. A returned text wakes it (exit status 2)."""
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent or payload.get("agent_id"):
            return ""
        return self._stop(parent, payload, sequential=False)  # Claude Code runs a Stop's hooks in parallel.

    # -- Codex ---------------------------------------------------------------------------------

    def codex(self, event: str, payload: dict) -> dict | None:
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent:
            return None
        self._settle_claims(parent)
        if event == "UserPromptSubmit":
            marks.note_prompt(self.roots(), parent)
        if event == "PostToolUse":
            # Codex returns from the call only when the server has answered.
            self._adopt_from_response(parent, str(payload.get("tool_name") or ""), payload.get("tool_response"), "codex")
        if event in ("PostToolUse", "UserPromptSubmit"):
            text = self._message(parent)
            if not text:
                return None
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        if event == "Stop":
            if os.environ.get(REWAKE) == "1":
                return None  # A Codex that async Stop hooks can wake: the StopAsync hook listens.
            # No hook of stock Codex can wake an idle agent later: hold the turn open while a subagent works.
            # (A `turn/start` through Codex's app-server daemon could, but not for a TUI that runs its
            # own app-server, as one started by `mcodex` does: see docs/codex-subagent.md.)
            # Whether Codex runs a Stop's hooks in parallel is not documented; its payload names the turn.
            text = self._stop(parent, payload, sequential="turn_id" in payload)
            if text:
                return {"decision": "block", "reason": text}
        return None

    # -- Antigravity ---------------------------------------------------------------------------

    def agy(self, event: str, payload: dict) -> dict:
        parent = payload.get("conversationId")
        if not isinstance(parent, str) or not parent:
            return {}
        self._settle_claims(parent)
        if event == "PostToolUse":
            self._agy_tool_used(parent, payload)
            return {}
        if event == "PreInvocation":
            if payload.get("invocationNum") == 0:
                marks.note_prompt(self.roots(), parent)  # A turn starts with what the user said.
            marks.note_invocation(self.roots(), parent)
            text = self._message(parent)
            if text:
                note = self._nobody_listening(parent)
                text += ("\n" + note) if note else ""
            # No `metadata` on the step: agy 1.5.22 drops a step that has one.
            return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}
        if event == "Stop":
            roots = self.roots()
            marks.note_stopped(roots, parent)  # Idle from here, unless this hook continues it.
            if payload.get("terminationReason") in ("USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"):
                return {"decision": "stop"}
            if doorbells.capable(roots, parent):
                if self._doorbell_open(parent, payload):
                    return {"decision": "stop"}  # A doorbell wakes the parent when there is news.
                family = self.family(parent)
                members = family.members()
                if family.working(members) and not family.pending(members) and not payload.get("continuationActive"):
                    note = self._nobody_listening(parent)
                    if note:
                        return {"decision": "continue", "reason": note}
            # Nothing else will wake the agent: hold the turn open while a subagent works.
            text = self._stop(parent, payload, sequential=True)
            if text:
                return {"decision": "continue", "reason": text}
            return {"decision": "stop"}
        return {}

    def _doorbell_open(self, parent: str, payload: dict) -> bool:
        """Whether a doorbell of the parent is open. A call the model just made may not have reached
        its server yet when agy still runs background calls (`fullyIdle` false): allow it a moment."""
        deadline = time.monotonic() + (DOORBELL_WAIT if payload.get("fullyIdle") is False else 0.0)
        while True:
            if doorbells.hanging(self.roots(), parent):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _nobody_listening(self, parent: str) -> str:
        """For an agy parent whose servers hang doorbells: what to do when subagents still work and
        no doorbell is open for them, or ""."""
        roots = self.roots()
        if not doorbells.capable(roots, parent) or doorbells.hanging(roots, parent):
            return ""
        working = self.family(parent).working()
        if not working:
            return ""
        kind = self.kind_of(working[0]) or self.api
        return (f"Nothing is listening for the subagents still working ({', '.join(working)}): make one "
                f"{kind.TOOL_PREFIX}_wait call, alone or with your other start and send calls, so that their "
                "news wakes you; then end your turn if you have nothing else to do.")

    def _agy_tool_used(self, parent: str, payload: dict) -> None:
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
        # Eager MCP tools are called as mcp_<server>_<tool>; lazy ones through call_mcp_tool.
        tool = str(arguments.get("ToolName") or call.get("name") or "")
        failed = bool(payload.get("error"))
        match = self.start_tool.search(tool)
        if match:
            # Also a call that failed: it may have created its job before failing.
            inner = arguments.get("Arguments", arguments)
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except ValueError:
                    inner = {}
            name = inner.get("name") if isinstance(inner, dict) else None
            result = f"{payload.get('result') or ''}\n{payload.get('error') or ''}"
            # A call that failed without naming a job created none: nothing to wait for.
            self._adopt(self.kind_of(match.group(1)), parent, result, name, "agy", remember=not failed,
                        wait=float(os.environ.get(f"{self.prefix}_ADOPT_WAIT", "4")))

    # -- entry point ---------------------------------------------------------------------------

    def main(self, host: str, event: str) -> int:
        neutral: dict | None = ({"decision": "stop"} if event == "Stop" else {}) if host == "agy" else None
        try:
            payload = json.loads(sys.stdin.read() or "null")
            if host == "claude" and event == "PostToolUseListener":
                return 0  # The listener of a turn the hooks ended (plugins before 0.9): none is ended now.
            if (host, event) in (("claude", "Stop"), ("codex", "StopAsync")):
                stop = self.claude_stop if host == "claude" else self.codex_stop_async
                text = stop(payload) if isinstance(payload, dict) else ""
                if text:
                    # Status 2 with the message on stderr: wakes the agent (the hook runs in the
                    # background), or blocks the stop.
                    sys.stderr.write(text + "\n")
                    sys.stderr.flush()
                    return 2
                return 0
            handler = {"claude": self.claude, "codex": self.codex, "agy": self.agy}[host]
            output = handler(event, payload) if isinstance(payload, dict) else neutral
        except Exception:
            output = neutral
        if output is not None:
            sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
        return 0
