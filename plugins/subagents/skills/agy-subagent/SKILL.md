---
name: agy-subagent
description: Delegate a task to Antigravity (agy) running as a background subagent, with the workspace memory you choose for it and an agy model. Use when the user asks for agy, Antigravity, a Gemini subagent or an agy subagent, or wants a second implementation, review or investigation done by agy. If you are agy yourself, use your own invoke_subagent unless the subagent needs a particular agy model or thinking level, its own execution mode, approval handling or auto-compact threshold, or a memory profile you cannot give it.
---

# agy as a subagent

The `agy_*` tools (MCP server `agy-subagent`) run Antigravity (`agy`) in the background: a
separate agy process with a conversation of its own. `agy_start` returns at once; the subagent
starts with no knowledge of this conversation, so the prompt you give it is its whole brief.

## When to use it

If you are agy yourself, your own `invoke_subagent` is the default for a subtask: it starts at
once inside this session, takes a model tier (`Model`) and an isolated workspace (`Workspace`)
and, if you were started by magy, a memory profile (a first prompt line
`Memory-Profile: <profile>`). Use `agy_start` only when the subagent needs what
`invoke_subagent` cannot give: a particular agy model or thinking level, its own execution mode
(`plan`, `accept-edits`, `default`), approval handling or auto-compact threshold, or a workspace
memory profile when you were not started by magy.

Any other agent: use it when the user asks for agy, or when a second implementation, review or
investigation by another model helps.

## Start

Call `agy_start` with `prompt`, a short `name` (it works wherever a job is asked for) and
`memory`, which you must choose:

- `inherit`: your own memory profile (only if you were started by mclaude, mcodex or magy);
- `none`: no workspace memory;
- a profile of the workspace's memory store: `agy_memory_profiles` lists them with their
  titles. Pick the one whose memory fits the subagent's task, not necessarily yours.

Set these only when the user asked for them or the task needs them:

- `model`, `effort`: omit them for agy's default model and that model's default effort. Each
  model takes its own set of efforts (some none): `agy_models` lists them.
- `mode`: `auto` unless you choose `plan`, `accept-edits` or `default`. Where agy offers no
  `auto` (it needs agy's terminal sandbox), a job given no mode runs in agy's own instead.
- `compact_limit`: an auto-compact threshold in tokens, e.g. `400k`: past it, the job is
  compacted before its next turn. Omit it for agy's own threshold.
- `approvals`: `decline` (the default) declines what agy would ask permission for; `ask` sends
  you the request, which you answer with `agy_answer`.
- `cwd`, `instructions`, `meta` (your own labels, shown by `agy_status` as given).

## Hear back

There is nothing to wait for and nothing to poll. The subagent reports to you by itself: a
question that blocks it, a finding, and the final answer of each turn arrive in your context
marked "Updates from agy subagents you started", with the latest progress of
subagents still working. Each update arrives once, and updates that come close together arrive
together. Routine progress does not wake you.

So do not check its status or sleep to wait for it. If you have other work of your own for the
request, make its calls in the same reply as the start; when you have nothing else to do, end
your turn: you are continued with its update.

If you are agy, `agy_start`, `agy_send` and `agy_answer` run in the background and stay
open until a subagent has news, which is how its update wakes you: do not wait for them, and
refer to the subagent by its name.

`agy_status` shows what a subagent is doing (tool calls, its latest action, its latest progress
note) when you need to look; it answers at once.

## Continue

- `agy_send` answers a question or gives the subagent more work. If its turn is running the
  message joins that turn; otherwise it starts the next turn in the same agy conversation, with
  its context intact. Prefer this to a new subagent for follow-up work.
- `agy_stop` ends the subagent's process (its conversation stays resumable); `agy_cancel` only
  interrupts its current turn; `agy_result` gives a full final answer when an update was
  truncated; `agy_events` shows what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
