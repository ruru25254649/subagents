# codex-subagent design

## Goal

A coding agent (the parent: Claude Code or Antigravity `agy`) delegates work to Codex and stays
in control of it. Per subagent the parent chooses the Codex home, the model, a memory-framework
profile and the auto-compact threshold. The subagent can speak to the parent without being asked.

## Prior art

Projects studied before writing any code, and what was taken from or avoided in each.

| Project | Mechanism | Taken | Avoided |
|---|---|---|---|
| `openai/codex-plugin-cc` | `codex app-server` behind a detached per-workspace broker; slash commands, a rescue subagent, job records with status/result/cancel | job records as files; a single CLI behind thin host glue | the shared broker: orphaned brokers, a `SessionEnd` hook killing a broker other sessions use, jobs stuck "running"; hard-coded sandbox and model lists; answering every server request with `-32601`; blocking a host tool call for the whole turn |
| `agentclientprotocol/codex-acp` | app-server client with pinned generated types and a crash supervisor; passes `developerInstructions` | instructions go through `developerInstructions`; an app-server death is a reported job failure | |
| `umum-ai/claude-codex-bridge` | async MCP tools (`start/message/stop/resume/answer/status/events`); a bounded event journal with sequence numbers; pushes through `notifications/claude/channel` | the async tool set; the numbered journal | a push channel only one host implements, and only with a preview flag |
| `poliucode/antigravity-codex-mcp` | persistent app-server; `run_task/start_task/task_status/cancel_task` for agy | start/status/cancel as separate calls | polling as the only way to hear back |
| `SeemSeam/claude_codex_bridge` | a `CODEX_HOME` per agent, made by copying auth files | | copying credentials: the copies' tokens diverge on refresh |
| `codex exec` wrappers (tuannvm, PAL clink, skill-codex) | one process per request | | stderr scraping, `resume --last`, no steering, no usage data |
| `codex mcp-server` (removed upstream; absent in 0.170.0) | tools `codex{prompt, model, profile, cwd, approval-policy, sandbox, config, base-instructions, developer-instructions}` and `codex-reply{threadId, prompt}` | the parameter set of `start` and the start/reply split | |

None of them selects a Codex home per call, injects a rendered memory profile, exposes the
compaction threshold, reports context usage, or lets the subagent initiate.

## Decisions

**One job, one worker, one app-server.** `start` spawns a detached worker that owns a
`codex app-server --listen stdio://` process for one thread. The worker exits after the job
has been idle for its linger time; the thread stays in the Codex home and the next `send`
starts a worker that calls `thread/resume`. There is no broker to orphan, share or clean up,
and a host session ending needs no hook. The cost is one Codex process per active job.

**Everything is a file.** A job is a directory: `job.json` (spec, status, thread, usage),
`events.jsonl` (numbered journal), `commands/` (requests for the worker), `turns/<n>.md`
(final answers), `worker.lock` (held with `flock` while the worker lives). Callers never hold
a connection, so a caller, a hook and a worker can each be restarted independently. A status
that names a worker which no longer holds its lock is reported as `lost`.

**The home is selected, never copied.** `ABC` or `codex-ABC` resolves to `~/.codex-ABC`; the
worker sets `CODEX_HOME` and checks the `codexHome` the server reports in `initialize`. Login,
config, and thread history are the home's own.

**Nothing is forced.** `sandbox`, `approvalPolicy` and `model` are sent only when the caller
gave them; otherwise the home's configuration applies. A model is checked against `model/list`
of that home rather than against a built-in list. The auto-compact threshold and reasoning
effort travel in `thread/start`'s `config` map (`model_auto_compact_token_limit`,
`model_reasoning_effort`).

**Memory is delivered by memory-framework itself, as `mcodex` delivers it.** The parent always
chooses (`inherit`, `none` or a profile); nothing is inherited by default. The worker runs
`mem prepare --client codex` (memory-framework v4's versioned `--json` API) and starts Codex with
that environment plus `MEM_CODEX_HOOKS=1`, `MEM_OWNER_PID`, a launch nonce and, for a new
thread, `MEM_EXPLICIT_PROFILE`; memory-framework's own Codex hooks inject the profile, deltas
after `mem publish`, and the profile again after a compaction. Nothing goes into developer
instructions. Those hooks must be trusted in the selected home; the worker checks with
`hooks/list` and fails with the install command rather than trusting them itself. Memory roles
for `spawn_agent` (`agents.mem-*.description`, which `mcodex` passes as `-c`) go into the
thread's `config`. `developerInstructions` replaces the home's `developer_instructions`, so the
worker reads that value with `config/read` and composes: home instructions, caller's
instructions, subagent note.

**Server requests get real answers.** Approval requests are declined with the protocol's
`decline` (the turn continues), or pushed to the parent and answered through `answer` when the
job was started with `approvals=ask`; an unanswered request is declined after a timeout.

## Pushes

The Codex end is a dynamic tool. `thread/start` carries `dynamicTools: [notify_parent]`
(experimental API); when the model calls it the server sends an `item/tool/call` request, the
worker journals a `notify` event and answers the call, and the turn goes on. Turn completion,
failures and approval requests are journaled as pushes too.

The parent end follows the hosts' own subagent design. In Claude Code (`Agent`,
`SendMessage`), in Codex (`multi_agent_v2`: `spawn_agent`, `send_message`, `followup_task`)
and in agy (`invoke_subagent`, `send_message`), spawning returns at once, the child's
messages and final answer are put into the parent's context by the runtime, and the name is
the address. Codex's first generation (`spawn_agent`, `send_input`, `wait`) made the parent
collect results with a wait call and was replaced; its second generation keeps `wait_agent`
only as an optional way to block and tells the model to use it sparingly.

So the parent agent is given nothing to remember. The first version of this project told it,
through the skill, to leave a `wait` running in the background; whether a push arrived then
depended on the model following that instruction. Now delivery belongs to the plugin's hooks.
A pushed event is claimed under a lock, exactly once, by the first of:

1. a hook at the parent's next lifecycle point while it works: after a tool call or on prompt
   submission (Claude Code), before a model call (agy);
2. the `Stop` hook when the parent ends its turn while a job is working. It becomes the
   listener for that parent:
   - Claude Code runs it with `asyncRewake`: the hook process stays in the background after the
     turn has ended and exits with status 2 and the push on stderr, which wakes the agent. One
     listener per parent (a lock); it leaves without claiming anything when the host that would
     read its output is gone. In `claude -p`, where there is no later turn to wake, Claude Code
     runs the same hook synchronously, so the run does not end before the subagent reports.
   - Codex has no background hook: its `Stop` hook holds the turn while a job works and
     continues it with the push.
   - Neither has agy, and its hooks run within the agent loop, so a `Stop` hook that holds the
     turn (0.7) also keeps the user from typing. From 0.8 its listeners are the calls
     themselves again: start, send, answer and wait run as background calls (`mcp --bells`)
     that the server leaves open and answers only to wake the parent, with next to nothing;
     the `PreInvocation` hook brings the news. One answer per wake while subagents still work,
     all of them together when none does, none while the parent works or before it took the
     last news. (Until 0.6, under `mcp --listen`, each such call completed with its own
     subagent's report, and every one woke the parent for its own turn.) The `Stop` hold
     remains for when no call is open. See [Doorbells](agy-subagent.md#doorbells-agy).
   - The receipts of start, send and answer calls go back to the model, as with the hosts' own
     subagents; no hook ends a turn for them any more. See [Receipts](#receipts).
3. the command's `wait`, for scripts.

A parent is identified by what its host exposes: `CLAUDE_CODE_SESSION_ID` and
`ANTIGRAVITY_CONVERSATION_ID` in commands, `session_id` and `conversationId` in hooks. An MCP
server serves a whole agy process and cannot tell which conversation called, so it starts jobs
under a placeholder parent and the agy `PostToolUse` hook rebinds the job: by the job ID in
the call's result, or, when the result is only "moved to the background", by the `name` in the
call's arguments.

### Why agy uses MCP and Claude Code the CLI

Measured on agy 1.5.23, each of these rules out a CLI-only agy plugin:

- A process left behind by a `run_command` call is killed when the command returns, even after
  `setsid`. A worker has to be a child of something that lives as long as the session: the MCP
  server.
- `run_command` goes to the background only if the model passes `WaitMsBeforeAsync`; in one run
  it did (500 ms), in the next it blocked for 95 s. Background execution of an MCP tool is set
  by the plugin's config.
- agy gives shell commands an `agentapi send-message <conversation> <text>` helper, and a message
  sent to the command's own conversation did arrive as a system message. But the address and
  token it needs exist only in a shell command's environment, not in a hook's or an MCP
  server's, so the worker cannot use it.
- `agy acp` can resume a conversation by ID from another process and run a turn in it (it
  answered from the conversation's context). That is a second driver beside the TUI the user is
  looking at, so it is not used for delivery.

In Claude Code a worker started from a Bash command survives it, the session ID is in the
command's environment, and the `Stop` hook can wake the agent, so the CLI with a skill was the
whole binding there until 0.7. Since then the plugin runs the MCP servers in Claude Code too,
with start, send and answer loaded up front (see [Receipts](#receipts)).

Hooks are written to be harmless: the shell shims do one directory test when the machine has
no jobs, print the host's neutral answer when the CLI is missing or fails, and the agy plugin
registers no `PreToolUse` hook, because agy treats a failed one as a denial.

## Receipts

A start, send or answer call returns at once (on agy it stays open as a doorbell, and the model
gets agy's placeholder), and the host gives its receipt to the model like any tool result. That
is how the hosts treat their own subagents, and since 0.9 the plugin does not interfere. 0.8
ended a reply made only of such calls instead (Claude Code: `PostToolUse` `continue: false`,
with a background `PostToolUse` hook as the listener; agy: `PostInvocation` `terminate`), to
save the model call over the parent's whole context that such a receipt costs. Measured
against the hosts' own subagents, that saved next to nothing and cost the user something:

- A receipt costs a model call of its own only when the reply made nothing but such calls. A
  reply that also does the parent's own work needs the next model call for that work's results
  anyway, and the receipt goes along with them. The hosts' own subagents are used that way:
  given a subagent's task and a part of their own, Opus with `Agent` and gemini-4-neon with
  `invoke_subagent` started the subagent in their first reply, beside their own first calls,
  unless the task needed their part done first (6 runs of 8 each).
- Where a reply was left with nothing but such calls, the parent had mostly done its own part
  first (counted the lines, listed the TODOs, fixed the bug) and started the subagent last. The
  receipt's model call is where it tells the user; ending the turn there held that back until
  the subagent reported, which may be hours. Of the 36 turns 0.8 ended in all our runs (at low
  and medium effort), 21 held back the parent's own results, and 2 of 3 runs of Haiku that
  started the subagent first and meant to fix the bug next left the fix until the subagent
  reported. Telling the model to put
  what it has for the user into that reply worked for Haiku (7 runs of 8) and not for Opus (0
  of 4). Ending the turn only when the turn did nothing else would have been safe, and would
  have kept 5 of the 36.

What does reduce model calls:

- Claude Code: the plugin's tools sat behind tool search, so the model's first reply loaded the
  start tool alongside its own work, and the start was left alone in its next reply. Loaded up
  front (`_meta` `anthropic/alwaysLoad` on start, send and answer, Claude Code 2.1.285+), Opus
  made the start in the same reply as its own calls in all 8 runs, in its first reply in 6, as
  with `Agent`. Before, its first reply loaded the tool beside its own work in all 8 runs, and
  the start came in the next. (Measured with the whole server loaded up front, `alwaysLoad` in
  `.mcp.json`; the plugin marks only the three tools, and Claude Code 2.1.340 loads those up
  front while the others stay behind tool search.)
- Codex: its models wait. With its own `spawn_agent`, gpt-6.2-sol started the subagent alone,
  did its part, and then waited in the turn (14 waits in 10 runs). With a start tool like the
  plugin's and no word against it, it checked status or slept 7 to 17 times in a run. Told not
  to check status or sleep, and to end its turn when done, it never did (12 runs at low effort,
  10 at medium), and it started the subagent in the same reply as its own calls (10 of 10).
  The plugin's `Stop` hold then waits without a model call.

So the server's instructions, the start tool and the skill tell every parent to make its own
calls in the same reply as the start, and not to check status or sleep to wait for a subagent.

The measurements, December 2026: Claude Code 2.1.340 with Opus 5.5, agy 1.5.27 with
gemini-4-neon and codex-cli 0.175.0 with gpt-6.2-sol, all at medium effort (and Claude Code with
Haiku and agy at low effort for 0.8's ended turns). Five tasks: a summary by the subagent while
the parent counts lines; start a subagent on a test, then fix a bug; two reviewers while the
parent lists the TODOs; fix a bug and have the subagent document it; pure delegation. Two runs
each, against the hosts' own subagents. For the four tasks with a part of the parent's own:

| Parent | | Model calls per task, with the wake | Own part told before the subagent's report |
|---|---|---|---|
| Claude Code, Opus 5.5 | `Agent` | 5.0 | 8 of 8 |
| | plugin 0.8 | 5.5 | 4 of 8 |
| | tools up front (0.8's ended turns still on) | 5.25 | 6 of 8 |
| agy, gemini-4-neon | `invoke_subagent` | 5.5 | 8 of 8 |
| | plugin 0.8 (2 ended turns) | 5.25 | 8 of 8 |
| Codex, gpt-6.2-sol | `spawn_agent` | 8.1 | 7 of 8 |
| | a start tool as the plugin's, no receipt text, told not to poll | 5.75 | 8 of 8 |

For Codex the start tool was a stand-in (a dynamic tool of `codex app-server`), and the wake
that would bring the subagent's report later is counted as one model call. The calls the
plugin saves there are waits, not receipts: on stock Codex a receipt always costs its model
call, and with the start made alongside other work it costs nothing extra.

## Waking an idle Codex parent

Codex has no hook that runs after a turn and can start another. The plugin's `Stop` hook holds
the turn while a subagent works (no model call while held) and continues it with the news. The
cost: while the turn is held, a message the user types waits for the hold to end; to be heard
at once, the user interrupts first (Esc).

codex-cli 0.175's app-server could do better for some sessions. A client of its app-server
daemon (`$CODEX_HOME/app-server-control/app-server-control.sock`) can call `turn/start` on a
thread with `input: []` and a `toolOutput` (experimental API): on an idle thread that starts a
turn that is not a user message, and into a busy one it is steered. A TUI attached to the daemon
shows such a turn as its own (the tool output itself stays hidden), and Enter steers, Tab queues
and Esc interrupts as usual. (Verified against an app-server on a socket and in Codex's source,
not yet in a TUI.)

It does not reach a TUI that runs its own app-server, and `mcodex` starts one. A TUI joins the
daemon only without `-c` overrides (bar boolean `features.*` and a few display keys),
`--profile`, `--no-daemon` and a few others; `mcodex` passes `-c agents.mem-<profile>.description=…`
for its memory roles. Nor could it be let in: `mcodex`'s Codex hooks act only with its launch's
environment (`MEM_CODEX_HOOKS=1`, the owner's PID, the profile), and the hooks of a thread that a
shared daemon hosts run with the daemon's. Several accounts are no problem in themselves: each
`CODEX_HOME` has its own daemon, and the plugin would use the parent's.

So on stock Codex the plugin keeps the `Stop` hold, which works under every launch.

The rewake fork changes Codex where the hook runs instead of where the turns are served.
Upstream already runs `async: true` command hooks in the background, keeping only their
`additionalContext` for the next turn. In the fork, an async `Stop` hook of a TUI's session
that exits with status 2 wakes the agent with its stderr: core starts a turn with it as a hook
prompt when the thread is idle, and steers it into the running turn when not, the prompt shown
as a synchronous `Stop` hook's continuation is. That is Claude Code's `asyncRewake`, so the
plugin's listener is the same one; it runs in the TUI's process, with `mcodex`'s environment,
for the session's `CODEX_HOME`. Only `SessionSource::Cli` sessions get it, and their hooks see
`CODEX_HOOK_REWAKE=1`: `codex exec` keeps the hold (nothing would be woken after it exits), and
so do app-server clients such as the plugin's own subagent workers, which follow only the turns
they start. The fork's TUI never attaches to the shared daemon (an official build) and never
looks for official releases. The patch is under 200 lines in Codex's `hooks` and `core` crates,
about 25 in its TUI and CLI, and an integration test (a TUI session is woken; an exec session is
not). [codex-rewake](https://github.com/ruru25254649/codex-rewake) keeps it as a patch series on
the latest stable Codex release: a daily workflow rebases it onto each new release, runs the
fork's tests, builds Linux (x86-64, arm64) and macOS (Apple silicon) packages in upstream's
package layout, and publishes them with an installer; a conflict opens an issue instead.

Verified live with plugin 0.10.0 and `gpt-6.2-sol` at medium effort, in the fork's TUI in a
scratch `CODEX_HOME`:

| case | what happened |
|---|---|
| start, nothing else to do | the turn ended 11 s in; 51 s later the news started a turn by itself, shown as a blocked `Stop` hook with the update, and the parent relayed the answer |
| the user types while the subagent works | answered at once, no Esc |
| the news arrives during the user's own turn (a 45 s shell command) | the listener woke on it and steered it into that turn; the parent reported it there, and no wake followed |
| the news arrives during the parent's own turn, which started it | delivered after the tool call by `PostToolUse`, once |
| `mcodex --profile op-dev` (memory-framework) launching the fork | memory injected by mem's hooks; the news woke the parent as above |
| stock codex-cli 0.175.0, the same plugin | the synchronous `Stop` hook held the turn and continued it with the news; the async one returned at once |

## Protocol facts relied on (codex-cli 0.170.0)

- Newline-delimited JSON-RPC on stdio; `initialize` needs `capabilities.experimentalApi` for
  `dynamicTools`; `optOutNotificationMethods` silences delta streams.
- `turn/start` starts a turn; `turn/steer {expectedTurnId}` adds input to the running one;
  `turn/interrupt` ends it with status `interrupted`.
- `item/completed` carries `agentMessage` items with `phase` `commentary` or `final_answer`;
  `thread/tokenUsage/updated` carries totals, the last request's size and `modelContextWindow`.
- Dynamic tools registered at `thread/start` are still callable after `thread/resume`, which
  has no `dynamicTools` parameter.
- 0.174: `hooks/list {cwds}` lists each hook's `eventName`, `command`, `enabled` and
  `trustStatus`; `thread/start` returns the rollout `path`; `config` keys such as
  `agents.<role>.description` register `spawn_agent` roles for that thread.

## Verified against real clients

Codex 0.170.0, default home, model `gpt-6.2-astra` at low effort:

- start; a `notify_parent` push received by `wait` while the turn was still running; the
  turn-completion push with context usage; a follow-up answered in the same thread;
- a memory task (memory-framework v3, since replaced by v4 profiles): the subagent answered
  from eager records of a scratch bank without running a command;
- `stop`, then `send`: the thread resumed and `notify_parent` worked after the resume;
- `--compact-limit 17000`: a `compacted` event after the first large tool output, and the task
  completed afterwards.

agy 1.5.23 as parent, with the plugin's hooks and MCP entry loaded from a workspace `.agents/`
directory, the agent told to start a subagent and end its turn without waiting:

- the turn ended at once (the `Stop` hook answered in under a second); the subagent's
  `notify_parent` question completed the background `codex_start` call and agy woke the agent;
  the agent answered with `codex_send`, which steered the running turn, and that call's
  completion woke it again with the final answer, which contained the steered instruction;
- the `PostToolUse` hook bound the job to the calling conversation;
- in an earlier build without background start: the `Stop` hook held the turn and continued it
  with the final answer (still the path for a job nothing is waiting on).

Claude Code 2.1.335 as parent, plugin loaded with `--plugin-dir`, the agent told to start a
subagent and end its turn without waiting:

- interactive session: the turn ended; when the subagent finished, the background `Stop` hook
  woke the agent ("Stop hook feedback") and it reported the answer;
- `claude -p`: the run stayed open until the subagent finished and returned its answer;
- earlier, with the agent working: the `PostToolUse` hook put a `notify_parent` push and the
  final answer into its context after an unrelated tool call; and `send` from a parent steered
  a running turn after a `notify_parent` question.

`--approvals ask` with real Codex (`--approval-policy untrusted`): the command approval was
pushed to the parent, `answer ... accept` let the command run, and the turn finished.

Installed through Claude Code's plugin manager (local marketplace, user scope) and run without
`--plugin-dir`: a headless session started a subagent, ended its turn, and returned the
subagent's answer.

Installed with `agy plugin install` and run in a new directory with no workspace configuration:
the agent called `mcp_codex-subagent_codex_codex_start`, ended its turn, was woken by the
background call's completion and reported the subagent's answer; the job was bound to that
conversation.

A second Codex home with real Codex: with an empty `~/.codex-ABC` (in a scratch `HOME`),
`--home ABC` started Codex there. Codex created its state in that directory, used that home's
default model, and the turn failed with 401 because the home is not logged in; the failure was
pushed to the parent. A logged-in second home was not available.

Claude Code `UserPromptSubmit`: a job was started for a session ID and left to finish; the first
prompt of a session with that ID got the final answer as the hook's additional context, and the
model quoted it and named the hook.

agy `PreInvocation`: a job was started for an existing conversation and finished while no agy
process was running; `agy --conversation` on it answered with the subagent's final answer and
named the `PreInvocation` system message as its source.

agy interactive TUI (installed plugin, driven through a pseudo-terminal, one prompt typed): the
agent started a subagent and replied; the prompt returned with "1 task(s)" in the status line;
when the subagent finished, the agent replied again with its answer without any input.

memory-framework v4 with Codex 0.174 (`gpt-6.2-astra`, low effort), in a scratch home where
`mem install-hooks codex` had installed and trusted the hooks, on a scratch store:

- `--memory code-review`: the subagent answered with the token only that profile preloads,
  without running a command, and listed `mem-all-eager`, `mem-all-lazy`, `mem-code-review`,
  `mem-inherit`, `mem-none`, `mem-op-dev` as `spawn_agent` roles; `memory_injected` was recorded;
- after the worker left, `send` resumed the thread with freshly prepared memory and the
  subagent still knew the token;
- a home without the hooks failed the job before any turn, naming `mem install-hooks codex`;
  an unknown profile was refused with the store's choices.

Not verified: a logged-in second Codex home, and the interactive Claude Code TUI with the
*installed* plugin (that check used `--plugin-dir`; the installed plugin was checked headless).
