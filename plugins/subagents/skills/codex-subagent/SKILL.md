---
name: codex-subagent
description: Delegate a task to OpenAI Codex running as a background subagent, with a chosen Codex home (account), model, memory and auto-compact limit. Use when the user asks for Codex, a Codex subagent or a named Codex account such as "codex-ABC", or wants a second implementation, review or investigation done by Codex. If you are Codex yourself, use your own spawn_agent unless the subagent needs another home, its own auto-compact limit, sandbox or approval policy, or a memory profile you have no mem-* agent type for.
---

# Codex as a subagent

The `codex_*` tools (MCP server `codex-subagent`) run Codex in the background. `codex_start`
returns at once; the subagent starts with no knowledge of this conversation, so the prompt you
give it is its whole brief.

## When to use it

If you are Codex yourself, your own `spawn_agent` is the default for a subtask: it starts at
once, can take your conversation along (`fork_turns`) and, if you were started by mcodex, offers
a `mem-*` agent type per memory profile. Use `codex_start` only when the subagent needs what
`spawn_agent` cannot give it: another Codex home (account or config), its own auto-compact
limit, sandbox or approval policy, or a memory profile you have no `mem-*` agent type for.

Any other agent: use it when the user asks for Codex, or when a second implementation, review
or investigation by another model helps.

## Start

Call `codex_start` with `prompt`, a short `name` (it works wherever a job is asked for) and
`memory`, which you must choose:

- `inherit`: your own memory profile (only if you were started by mclaude, mcodex or magy);
- `none`: no workspace memory;
- a profile of the workspace's memory store: `codex_memory_profiles` lists them with their
  titles. Pick the one whose memory fits the subagent's task, not necessarily yours.

Set these only when the user asked for them or the task needs them:

- `home`: which Codex account and config to use. `ABC` or `codex-ABC` means `~/.codex-ABC`;
  omit it for the default. `codex_homes` lists what exists.
- `model`, `effort`: omit them to use that home's configured model. `codex_models` lists valid values.
- `compact_limit`: auto-compact threshold in tokens, such as `400k`.
- `service_tier`: subagents run at the standard tier even if the home's config sets `fast`; give
  a tier only when the user asks for one (`home` keeps the home's setting).
- `sandbox`, `approval_policy`: omit them to keep the home's settings.
- `approvals`: `decline` (the default) or `ask`, which sends you Codex's approval requests to
  answer with `codex_answer`.
- `cwd`, `instructions`, `meta` (your own labels, shown by `codex_status` as given).

## Hear back

There is nothing to wait for and nothing to poll. The subagent reports to you by itself: a
question that blocks it, a finding, and the final answer of each turn arrive in your context
marked "Updates from Codex subagents you started", with the latest progress of subagents still
working. Each update arrives once, and updates that come close together arrive together.
Routine progress does not wake you.

So do not check its status or sleep to wait for it. If you have other work of your own for the
request, make its calls in the same reply as the start; when you have nothing else to do, end
your turn: you are continued with its update.

If you are agy, `codex_start`, `codex_send` and `codex_answer` run in the background and stay
open until a subagent has news, which is how its update wakes you: do not wait for them, and
refer to the subagent by its name.

`codex_status` shows what a subagent is doing (tool calls, its latest action, its latest
progress note) when you need to look; it answers at once.

## Continue

- `codex_send` answers a question or gives the subagent more work. If its turn is running the
  message steers that turn; otherwise it starts the next turn in the same thread, with its
  context intact. Prefer this to a new subagent for follow-up work.
- `codex_stop` ends a subagent; `codex_cancel` only interrupts its current turn;
  `codex_result` gives a full final answer when an update was truncated; `codex_events` shows
  what the subagent did.

Report to the user what the subagent found, not that it ran. Check its claims before you rely
on them: it worked from your brief alone.
