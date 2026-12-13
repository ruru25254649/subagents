# codex-subagent

Run OpenAI Codex as a subagent of another coding agent (Claude Code, Antigravity `agy`, or
Codex itself), and let the subagent push messages to its parent while it works.

Per subagent you choose:

- the **Codex home**: `codex-ABC` means `~/.codex-ABC`, so each subagent can run under a
  different account and configuration;
- the **model** and reasoning effort;
- its **memory**: a [memory-framework](https://github.com/platelett/memory-framework) v4
  profile, delivered as `mcodex` delivers it. The parent always chooses: `inherit` (its own
  profile), `none`, or a profile of the workspace's store;
- the **auto-compact threshold** of its context;
- its **service tier**: standard unless asked otherwise, whatever the home's `service_tier` says.

Underneath, every subagent is a thread in its own `codex app-server` process. Python 3.11+,
standard library only.

Codex starts subagents of its own (`spawn_agent`). They start at once, can take the parent's
conversation along and, under mcodex, choose a memory profile through `mem-*` agent types. But
they run under the parent's account, with its compact limit, sandbox and approval policy. A
Codex parent uses codex-subagent only for what those cannot do: another home (account), its own
compact limit, sandbox or approval policy, or a memory profile the parent has no `mem-*` type
for. The plugin's skill and, under `mcp --host codex`, the server's instructions and the
`codex_start` description tell the agent so.

## Install

See the [README](../README.md): put `bin/codex-subagent` on PATH, then install the `subagents`
plugin in your host (in Codex, then trust its hooks in `/hooks`). It serves both kinds.

The plugin contains no code of its own: skills that teach the agent the interface, the MCP
server entries, and hooks that deliver pushes. It calls the `codex-subagent` on PATH.

On Codex, the plugin's MCP entry settles three things:

- `default_tools_approval_mode = "approve"`: Codex runs the `codex_*` tools without asking.
  Without it, a Codex with `approval_policy = "never"` refuses every call. What the subagent
  itself may do is decided by its own home's settings, or `sandbox` and `approval_policy`.
- `env_vars`: Codex gives an MCP server only a few variables (`HOME`, `PATH`, ...). The entry
  passes the memory variables, `CODEX_HOME` (so a subagent runs in the parent's home unless
  given another), the `CODEX_SUBAGENT_*` ones, `XDG_STATE_HOME` and proxy settings.
- `mcp --host codex`: the server takes the calling thread from each request (`_meta.threadId`).

Codex trusts plugin hooks by content: after updating the plugin, trust its hooks again.

## The interface

One set of operations, exposed twice: as CLI commands, for scripts and people, and as MCP tools
(`codex-subagent mcp`, what agents use, in every host).

| Operation | CLI | MCP tool | What it does |
|---|---|---|---|
| start | `start --name N PROMPT [options]` | `codex_start` | Start a subagent; returns at once |
| send | `send JOB PROMPT [--queue] [--model M] [--effort E]` | `codex_send` | Steer the running turn, or start the next turn of the same thread, switching model or effort from then on; returns at once |
| wait | `wait [JOB] [--timeout S]` | | For scripts: block until the parent's subagents have news, or until no job is working |
| inbox | `inbox [JOB] [--peek]` | | Unread pushes, without waiting |
| status / list | `status JOB`, `list [--all]` | `codex_status` | State, model, context usage, what it is doing (tool calls, latest action), latest progress, unread pushes |
| result | `result JOB [--turn N]` | `codex_result` | Full final answer of a turn |
| events | `events JOB [--after N]` | `codex_events` | The job's journal: messages, commands, file changes, compactions |
| cancel / stop | `cancel JOB`, `stop JOB` | `codex_cancel`, `codex_stop` | Interrupt the turn / end the Codex process (the thread stays resumable) |
| answer | `answer JOB REQUEST DECISION [--text T]` | `codex_answer` | Answer an approval request or question |
| compact | `compact JOB` | | Compact an idle job's context now |
| discovery | `homes`, `models [--home H]`, `memory-profiles` | `codex_homes`, `codex_models`, `codex_memory_profiles` | What can be selected |

`start` options (the MCP tool has the same names with underscores):

| Option | Meaning | When omitted |
|---|---|---|
| `--home H` | `ABC`, `codex-ABC` or a path | `$CODEX_HOME`, else `~/.codex` |
| `--model M`, `--effort E` | checked against that home's `model/list` | the home's configured model |
| `--memory inherit\|none\|PROFILE` | the subagent's memory: the caller's own profile (when it was started by `mclaude`, `mcodex` or `magy`), none, or a profile of the store (`memory-profiles`) | required |
| `--memory-workspace DIR`, `--memory-mode mainline\|readonly` | which store, and whether the subagent may write to it | the caller's, else found from `--cwd`; the caller's, else `mainline` |
| `--compact-limit N` | auto-compact threshold in tokens (`400k`) | the home's setting |
| `--service-tier T` | `standard`, `home` (the home's own `service_tier`), or a tier the model offers (`fast`, `ultrafast`; `models` lists them). `--config service_tier=...` counts as explicit too | `standard`, overriding the home's setting (sent to Codex as `default`) |
| `--sandbox`, `--approval-policy` | passed to Codex | the home's settings; nothing is forced |
| `--approvals decline\|ask` | what to do when Codex asks for approval | `decline`; `ask` pushes the request to the parent |
| `--cwd`, `--name`, `--instructions`, `--config KEY=JSON` | working directory, label, extra developer instructions, other Codex config | |
| `--meta KEY=VALUE` (repeatable; MCP: a `meta` object) | your own labels for the job, kept and shown as given (see [The job record](#the-job-record)) | none |
| `--linger S`, `--turn-timeout S` | how long an idle job keeps its process; interrupt a long turn | 900 s; no limit |

```console
$ codex-subagent start --name perf --home ABC --model gpt-6.2-astra --effort high \
    --memory build --compact-limit 400k "Find why the nightly build is slow."
cx-1a2b3c4d "perf": running - home codex-ABC, model gpt-6.2-astra (high), service tier standard, memory build, auto-compact at 400000 tokens, turns 0
```

Later, in the parent's context, without the parent having asked:

```text
Updates from Codex subagents you started (delivered once, by codex-subagent):
- Codex subagent cx-1a2b3c4d "perf" asks: may I delete the stale cache directory?
Still working: cx-1a2b3c4d.
```

```console
$ codex-subagent send perf "Yes, delete it."
```

## The subagent reports; the parent does not listen

A subagent *pushes* these events to its parent:

- the final answer of each turn, with context usage;
- a call of its `notify_parent` tool: a question that blocks it, or a finding the parent must act
  on now (progress notes are only recorded; see below);
- an approval request or question (jobs started with `--approvals ask`);
- a failure of the job.

`notify_parent` is a tool codex-subagent registers on the Codex thread; the subagent is told
it works for another agent and when to use the tool. A question does not end its turn: the
parent answers with `send`, which steers the running turn.

Delivery is the plugin's job, not the parent agent's. The parent starts a subagent and goes on
working or ends its turn; it is never asked to wait, poll, or leave a listener running. This is
the model of the hosts' own subagents (Claude Code's `Agent` tool, Codex's `multi_agent_v2`): the
runtime puts the child's messages and final answer into the parent's context and wakes it.

| Parent is... | Claude Code | Codex | Antigravity |
|---|---|---|---|
| working | `PostToolUse` hook adds the push to its context after the next tool call | the same | `PreInvocation` hook adds it before the next model call |
| idle, turn ended | the `Stop` hook stayed behind as a background listener (`asyncRewake`); the push makes it exit with status 2, which wakes the agent with the push as a system message | stock Codex has no background hook: the `Stop` hook keeps the turn open while a subagent works, and continues the agent with the push (`decision: block`). On the rewake fork, as Claude Code: a background (`async`) `Stop` hook listens and exits with status 2. See [Why Codex holds the turn](#why-codex-holds-the-turn) | a doorbell (a start, send, answer or wait call still open in the background) is answered, which wakes the agent; the `PreInvocation` hook adds the push. With no doorbell open, as Codex: the `Stop` hook keeps the turn open (`decision: continue`) |
| typing a new prompt | `UserPromptSubmit` hook | the same | `PreInvocation` hook |

Each push is delivered exactly once, by whichever path gets there first. There is one listener
per parent at a time, for both kinds: the hook that holds the parent's lock. The command's `wait`
exists for scripts; the MCP server has no wait tool, except for agy (`codex_wait`, a doorbell: see
[Doorbells](agy-subagent.md#doorbells-agy)).

### Receipts, and what the parent is told

`codex_start`, `codex_send` and `codex_answer` return at once (on agy they stay open as doorbells
instead), and their receipt goes back to the model as any tool result does, as with the hosts'
own subagents. A receipt costs a model call of its own only when the reply made nothing else;
otherwise it goes along with the results of the parent's own calls. So the server's
instructions, the `codex_start` description and the skill tell the parent:

- to make the calls of its own work for the request in the same reply as the start;
- not to call `codex_status` or sleep to wait for a subagent: its news comes by itself;
- to end its turn when it has nothing else to do.

In Claude Code, `codex_start`, `codex_send` and `codex_answer` are loaded up front (`_meta`
`anthropic/alwaysLoad`, Claude Code 2.1.285+): behind its tool search the model loaded the
start tool beside its own work, and then made the start alone in its next reply.

Until 0.8 the hooks ended a reply made only of such calls instead (Claude Code `PostToolUse`
`continue: false`, agy `PostInvocation` `terminate`). Measured against the hosts' own subagents,
that saved next to nothing, and where it did, it held back what the parent had done until its
subagent reported. See [Receipts](codex-subagent-design.md#receipts) for the measurements.
Codex never could: `continue: false` from its `PostToolUse` only replaces the call's output for
the model. Installed hooks of an older plugin are harmless: the background `PostToolUse` hook of
0.8 returns at once, and agy's `PostInvocation` answers nothing.

### Why Codex holds the turn

No Codex hook can start a turn later, so while a subagent works the `Stop` hook keeps the
parent's turn open, without a model call, and continues it with the news. A message the user
types meanwhile waits until the hold ends; to be heard at once, the user interrupts first (Esc).

codex-cli's app-server daemon offers a way out for some sessions, and the plugin does not take
it. A client of the daemon can start a turn on an idle thread with `turn/start`, `input: []` and
a `toolOutput` item, and a TUI attached to the daemon shows that turn as its own. But a TUI runs
its own app-server, which the daemon cannot reach, whenever it is started with a `-c` override
(other than a boolean `features.*` and a few display keys), `--profile` or `--no-daemon`, and
memory-framework's `mcodex` passes `-c` for its memory roles. Its Codex hooks also act only in
the environment of their own launch, which a shared daemon does not have. The `Stop` hold works
however Codex was started, under every account (`CODEX_HOME`) and with `mcodex`.

The rewake fork of Codex, [codex-rewake](https://github.com/ruru25254649/codex-rewake), removes
the hold. It follows every stable Codex release, with builds for Linux (x86-64, arm64) and
Apple silicon Macs; install it beside the official Codex, as the command `codex-rewake`, with

```sh
curl -fsSL https://raw.githubusercontent.com/ruru25254649/codex-rewake/main/install.sh | sh
```

and run that in place of `codex`; with memory-framework,
`MEM_CODEX_BIN=~/.local/bin/codex-rewake mcodex`. There an `async: true` `Stop` hook that exits with status 2 wakes the agent with its
stderr, as Claude Code's `asyncRewake` hooks do: the news starts a turn when the parent is idle
and joins its turn when it is not, so the user can type at any time. The fork does this for a
TUI's sessions only, and tells their hooks so with `CODEX_HOOK_REWAKE=1`; the hook runs in the
TUI's own process, with `mcodex`'s environment and the session's `CODEX_HOME`. The plugin
registers two `Stop` hooks, and each does nothing where the other applies:

| | stock Codex, or the fork's `codex exec` | the fork's TUI (`CODEX_HOOK_REWAKE=1`) |
|---|---|---|
| `Stop` (synchronous) | holds the turn and continues it with the news | lets the turn end |
| `StopAsync` (`async: true`) | returns at once | listens, as Claude Code's `Stop` hook does, and exits with status 2 with the news |

See [Waking an idle Codex parent](codex-subagent-design.md#waking-an-idle-codex-parent).

### What wakes the parent, and when

Waking a parent costs it a whole step over its full context, so only what it must act on does:

- `notify_parent` takes a `kind`. `question` (the subagent is blocked until the parent decides)
  and `finding` (the parent must act on it now) are pushed. `progress` is not: it is recorded in
  the journal and shown by `status` as the job's latest progress (`live.last_progress`), and it
  comes along with the next update that wakes the parent anyway, once. A subagent that sends
  progress notes less than ten minutes apart is reminded to send fewer; none is refused.
- Updates that come close together wake the parent once. While a subagent of the parent is still
  working, an update is held until none has come for `CODEX_SUBAGENT_SETTLE` seconds (default 5), and
  at most 30 seconds after the first. A question or an approval request goes at once, and so does
  everything when no subagent is working any more.
- Whatever wakes the parent brings everything there is from all the parent's subagents, Codex
  and agy alike, and lists those still working, each with its latest progress if the parent has
  not seen it yet. One hook answers each `Stop` for both kinds: the first to take the parent's
  lock, once per `Stop` even on a host that runs its hooks one after another.
- `codex_status` shows what a subagent is doing without waking anything: its tool calls so far, its
  latest action and when, and its latest progress note. It always answers at once. Asked again
  within two minutes with nothing new (no push, no progress note, no change of status; tool
  activity does not count), while a subagent works and the user has not spoken since, the answer
  starts with a note that nothing has changed and that updates come by themselves. `codex_events`
  with `after` and no newer events does the same. (Before 0.10 such a call waited for a change,
  for up to ten minutes; but a waiting call holds the host's turn, and the user's next message
  waited behind it.)

Jobs know their parent. The CLI takes `--parent`, else the host's session variable
(`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`, `ANTIGRAVITY_CONVERSATION_ID`). The MCP server
takes, in this order: `CODEX_SUBAGENT_PARENT`; the conversation the request names in its `_meta` (agy
sends `antigravity.google/conversation_id`, Codex `threadId`); the session variable of the host
given with `mcp --host`, from its own environment (another host's variable, inherited from further
up, is ignored); else a placeholder `mcp-<pid>-<hex>`. agy's names the calling conversation
itself, so a job agy starts has its real parent from the moment it exists. All the others but
the variable are provisional, marked `parent_provisional` (`call`,
`environment` or `placeholder`) in the job record, until the host's `PostToolUse` hook sees the
start call and binds the job to the calling conversation. The hook replaces a provisional parent
and never one that is not. Updates reach a provisional parent before that only when the request
named it.

The hook binds a start call that failed after creating its job, too. A start call whose job does
not exist yet when the hook runs (agy's hook does not see the result; the server may still be
preparing memory) is remembered for ten minutes and bound at that conversation's next hook event.
A job is addressed by its ID or by the `--name` it was given.

## How a job runs

- `start` creates a job directory, queues the prompt and spawns a detached worker. The worker
  starts `codex app-server` with `CODEX_HOME` set to the selected home and checks that Codex
  reports that home.
- With a memory profile, the worker runs `mem prepare --client codex` and starts Codex with
  that session environment and `MEM_CODEX_HOOKS=1`, as `mcodex` does. memory-framework's Codex
  hooks then inject the profile at the first prompt, a compact delta after an external
  `mem publish`, and the profile again after a compaction. Each memory choice is also a
  `spawn_agent` role of the thread (`mem-<profile>`, `mem-inherit`, `mem-none`), so the
  subagent's own subagents choose theirs too. The caller's own `MEM_*` session is not passed on.
- The worker checks with `hooks/list` that those hooks are installed and trusted in the selected
  home, and fails the job otherwise, naming the command that installs them. After the first
  turn it looks for the injected profile in the thread's rollout and pushes `memory_missing`
  if it is not there.
- The worker writes every event to `events.jsonl` with a sequence number. Callers read files;
  no request depends on a long-lived connection.
- After `--linger` seconds without a turn the worker exits. The thread remains in the Codex
  home; the next `send` starts a worker that resumes it. There is no shared broker and nothing
  to clean up when the host session ends.

## The job record

`<state>/jobs/<job>/job.json` holds what `status --json` and `list --json` show. Two of its
fields are for tools outside the parent, such as a monitor that draws the tree of agents:

- `meta`: the caller's own labels, from `--meta KEY=VALUE` (repeatable) or the MCP `meta`
  object. A flat object of strings (at most 64 keys, 4096 characters each), kept and returned
  as given; nothing here interprets a key.
- `live`: a summary updated with every event, so a monitor need not read `events.jsonl`.

| `live` field | What |
|---|---|
| `last_event_at` | time of the latest event (UTC, ISO 8601) |
| `last_event` | its type and what it is about, one line of at most 100 characters |
| `last_edge` | the same for the latest event between parent and subagent: `created`, `send`, `notify` or `turn_completed` |
| `compacts` | context compactions so far |
| `tool_calls` | `command` and `tool` events so far |

A `live` change does not move `updated`, which tracks the job's own state. A job from an older
version gets `live` from its whole journal at its next event.

State lives in `$CODEX_SUBAGENT_STATE` (default `~/.local/state/codex-subagent`).
`CODEX_SUBAGENT_CODEX_BIN` selects the Codex executable and `CODEX_SUBAGENT_MEM_BIN` the `mem`
CLI (default: on PATH; shell aliases do not apply).

## Limits

- A job runs with the permissions of the process that started it. Started from a sandboxed
  host command, Codex's own sandbox may fail to start, as it does for a `read-only` job
  started from inside Claude Code's Bash sandbox. On Codex and agy the MCP server starts jobs,
  outside the command sandbox.
- A push started by a Claude Code *subagent* is delivered to that session's main agent: the
  session ID is all a hook or command can see.
- Token usage and the auto-compact limit are per Codex thread. Compaction itself is Codex's.
- Memory needs memory-framework v4 (`mem` on PATH) and its Codex hooks trusted in each home a
  subagent with memory uses: `CODEX_HOME=~/.codex-ABC mem install-hooks codex` once per home
  (`mcodex` does it for the home it starts in). codex-subagent never trusts hooks itself.
- Tested with codex-cli 0.170.0 and 0.174. The `notify_parent` tool needs the app-server's
  experimental `dynamicTools`.
- `DESIGN.md` lists what was run against real Codex and real hosts, and what was not.

## Development

See the [README](../README.md#development).
