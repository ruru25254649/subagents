# agy-subagent

Run Antigravity (`agy`) as a subagent of another coding agent (Claude Code, Codex, or agy
itself), give each subagent the workspace memory its task needs, and let it push messages to its
parent while it works.

Per subagent the parent chooses:

- its **memory**: `inherit` (the parent's own profile), `none`, or any profile of the
  workspace's [memory-framework](https://github.com/platelett/memory-framework) v4 store. There
  is no default: the parent decides;
- the agy **model** and its **effort** (each model has its own set of thinking levels, some
  none), agy's execution **mode** (`auto` unless chosen, where agy offers it) and an
  **auto-compact threshold**.

Underneath, every subagent is one session of its own `agy acp` process (Agent Client Protocol).
Python 3.11+, standard library only.

agy starts subagents of its own (`invoke_subagent`). They start at once inside the session, take
a model tier (`flash_lite`, `flash`, `pro`) and an isolated workspace (`branch`, `share`) and,
under magy, a memory profile (a first prompt line `Memory-Profile: <profile>`). But they have no
thinking level, execution mode, approval setting or auto-compact threshold, and permissions
granted in the session apply to them too. An agy parent uses agy-subagent only for what those
cannot do: a particular agy model or thinking level, its own execution mode, approval handling
or auto-compact threshold, or a memory profile when it was not started by magy. The plugin's skill and, under `mcp --host agy`, the server's
instructions and the `agy_start` description tell the agent so.

## Install

See the [README](../README.md): put `bin/agy-subagent` on PATH, then install the `subagents`
plugin in your host (in Codex, then trust its hooks in `/hooks`). It serves both kinds.

The plugin contains no code of its own: skills that teach the agent the interface, the MCP
server entries, and hooks that deliver pushes. It calls the `agy-subagent` on PATH.

On Codex, mind what the plugin's MCP entry settles:

- `default_tools_approval_mode = "approve"`: Codex runs the `agy_*` tools without asking. Without
  it, a Codex with `approval_policy = "never"` refuses every call ("MCP tool call requires
  approval"). What the subagent itself may do is decided by agy's own permission settings.
- `env_vars`: Codex gives an MCP server only a few variables (`HOME`, `PATH`, ...). The entry
  passes the memory variables (`MEM_PROFILE`, `MEM_WORKSPACE`, `MEM_MODE`, `MEM_STATE_DIR`, a
  frozen policy), the `AGY_SUBAGENT_*` ones, `XDG_STATE_HOME` and proxy settings, so `inherit`
  sees the parent's memory and the server uses the hooks' state directory.
- `mcp --host codex`: the server takes the calling thread from each request (`_meta.threadId`).
- Codex trusts plugin hooks by content: after updating the plugin, trust its hooks again.

On agy, the plugin runs `agy-subagent mcp --host agy --bells`, with `agy_start`, `agy_send`,
`agy_answer` and `agy_wait` in the background (`"background": "always"`): agy has no hook that
wakes an idle agent, so these calls stay open as doorbells and wake it when there is news (see
[Doorbells](#doorbells-agy)). An agy subagent loads your agy plugins too, so it can start agy
subagents of its own; each of its sessions starts one more `agy-subagent mcp` process.

To update an installed plugin: `claude plugin marketplace update subagents` then
`claude plugin update subagents@subagents`; `codex plugin add subagents@subagents` then trust
the hooks again; `agy plugin install` the folder again. The CLI and MCP server are the
checkout on PATH and need nothing.

For memory, also:

```bash
# memory-framework v4: `mem` on PATH, and its agy plugin, which injects the memory
agy plugin install /path/to/memory-framework/plugins/agy-mem
```

## The interface

One set of operations, exposed twice: as CLI commands, for scripts and people, and as MCP tools
(`agy-subagent mcp`, what agents use, in every host).

| Operation | CLI | MCP tool | What it does |
|---|---|---|---|
| start | `start --name N --memory M PROMPT [options]` | `agy_start` | Start a subagent; returns at once. Its reports reach the parent by themselves |
| send | `send JOB PROMPT [--queue] [--model M] [--effort E]` | `agy_send` | Join the running turn, or start the next turn of the same agy conversation, switching model or effort from then on; returns at once |
| wait | `wait [JOB] [--timeout S]` | | For scripts: block until the parent's subagents have news, or until no job is working |
| inbox | `inbox [JOB] [--peek]` | | Unread pushes, without waiting |
| status / list | `status JOB`, `list [--all]` | `agy_status` | State, model, memory, context usage, what it is doing (tool calls, latest action), latest progress, unread pushes |
| result | `result JOB [--turn N]` | `agy_result` | Full final answer of a turn |
| events | `events JOB [--after N]` | `agy_events` | The job's journal: messages, tool calls, plans, memory |
| cancel / stop | `cancel JOB`, `stop JOB` | `agy_cancel`, `agy_stop` | Interrupt the turn / end the agy process (the conversation stays resumable) |
| answer | `answer JOB REQUEST DECISION` | `agy_answer` | Answer a permission request (`--approvals ask`) |
| compact | `compact JOB` | | Compact an idle job's context now (`/compact`) |
| discovery | `models`, `memory-profiles` | `agy_models`, `agy_memory_profiles` | What can be selected |

`start` options (the MCP tool has the same names with underscores):

| Option | Meaning | When omitted |
|---|---|---|
| `--memory M` | `inherit`, `none` or a profile id | required |
| `--memory-workspace DIR`, `--memory-mode mainline\|readonly` | which store; memory mode | yours (`inherit`), else found from `--cwd`; yours, else `mainline` |
| `--model M`, `--effort E` | an agy model (`gemini-4-neon`, or `gemini-4-neon-high` with the effort) and one of *that model's* efforts (`low`, `medium`, `high`, `xhigh`, `max`; `models` lists each model's set), checked against what agy offers the session | agy's default model and that model's default effort |
| `--mode auto\|plan\|accept-edits\|default` | agy's execution mode: `auto` approves edits and safe commands and asks before irreversible actions. agy offers `auto` only where its terminal sandbox works; asked for elsewhere, the start fails | `auto` where agy offers it; else the mode agy gives the session (`default`: asks per your agy permission settings), with a warning in the journal |
| `--compact-limit N` | auto-compact threshold in tokens (`400000`, `400k`, `1.2m`): once the context passes it, the job compacts before its next turn (see [Compaction](#compaction)) | agy's own threshold |
| `--approvals decline\|ask` | what to do when agy asks for permission | `decline`; `ask` pushes the request to the parent |
| `--cwd`, `--name`, `--instructions` | working directory, label, extra instructions (appended to agy's system prompt) | |
| `--meta KEY=VALUE` (repeatable; MCP: a `meta` object) | your own labels for the job, kept and shown as given (see [The job record](#the-job-record)) | none |
| `--linger S`, `--turn-timeout S` | how long an idle job keeps its agy process (about 250 MB); interrupt a long turn | 300 s (resuming takes about 2 s); no limit |

```console
$ agy-subagent start --name reviewer --memory code-review --model gemini-4-neon-high \
    "Review the diff of the current branch for correctness bugs."
ag-1a2b3c4d "reviewer": running - model gemini-4-neon (high), mode auto, memory code-review, turns 0
```

Later, in the parent's context, without the parent having asked:

```text
Updates from agy subagents you started (delivered once, by agy-subagent):
- agy subagent ag-1a2b3c4d "reviewer" asks: the diff also touches generated code; review it too?
Still working: ag-1a2b3c4d.
```

```console
$ agy-subagent send reviewer "No, skip generated files."
```

## Memory

The parent picks each subagent's memory; nothing is inherited unless it asks for `inherit`.
`memory-profiles` lists the choices with their titles, so the parent can match a profile to the
task (a reviewer gets the review profile, a deployer the ops profile) rather than hand down its
own.

The memory reaches agy the way `magy` delivers it, with no text added to the system prompt:

1. `mem prepare --client agy --profile P` creates a memory session for the job (in the job's
   memory mode; a frozen policy in the environment still applies);
2. agy is started with that session's environment (`MEM_*`, `MEM_AGY_HOOKS=1`);
3. memory-framework's `mem-v4` agy plugin, a `PreInvocation` hook, injects the profile on the
   first model call, a compact delta after another session publishes, and the profile again
   after a compaction.

The parent's own memory session (`MEM_SESSION_ID`, `MEM_PROFILE`, ... exported by `mclaude`,
`mcodex` or `magy`) never leaks into the subagent. `inherit` reads it only to choose the same
profile, workspace and mode, then prepares a session of the subagent's own. A resumed
conversation keeps the profile it was bound to, as `magy --resume` does.

A job whose memory cannot be prepared fails before agy starts (unknown profile, no `mem`, the
`mem-v4` agy plugin missing or disabled). After the first turn the worker checks agy's
transcript for the injected profile and pushes a warning if it is missing.

## The subagent reports; the parent does not listen

A subagent *pushes* these events to its parent:

- the final answer of each turn, with context usage;
- a call of its `notify_parent` tool: a question that blocks it, or a finding the parent must act
  on now (progress notes are only recorded; see below);
- a permission request (jobs started with `--approvals ask`);
- a failure of the job, and a memory warning.

`notify_parent` is the one tool of a small MCP server agy-subagent gives each agy session
(`session/new` `mcpServers`); the server writes the push straight into the job's journal. The
subagent is told, in an addition to agy's system prompt, that it works for another agent and
when to use the tool. A question does not end its turn: the parent answers with `send`, which
agy folds into the running turn.

Delivery is the plugin's job, not the parent agent's. The parent starts a subagent and goes on
working or ends its turn; it is never asked to wait, poll, or leave a listener running. This is
the model of the hosts' own subagents (Claude Code's `Agent` tool, Codex's `multi_agent_v2`): the
runtime puts the child's messages and final answer into the parent's context and wakes it.

| Parent is... | Claude Code | Codex | Antigravity |
|---|---|---|---|
| working | `PostToolUse` hook adds the push to its context after the next tool call | the same | `PreInvocation` hook adds it before the next model call |
| idle, turn ended | the `Stop` hook stayed behind as a background listener (`asyncRewake`); the push makes it exit with status 2, which wakes the agent with the push as a system message | Codex has no background hook: the `Stop` hook keeps the turn open while a subagent works, and continues the agent with the push (`decision: block`) | a doorbell (a start, send, answer or wait call still open in the background) is answered, which wakes the agent; the `PreInvocation` hook adds the push. With no doorbell open, as Codex: the `Stop` hook keeps the turn open (`decision: continue`) |
| typing a new prompt | `UserPromptSubmit` hook | the same | `PreInvocation` hook |

Each push is delivered exactly once, by whichever path gets there first. There is one listener
per parent at a time, for both kinds: the hook that holds the parent's lock. The command's `wait`
exists for scripts; the MCP server has no wait tool, except for agy (`agy_wait`, a doorbell).

### Doorbells (agy)

agy runs its hooks within the agent loop: a `Stop` hook that keeps the turn open also keeps the
user from typing, and no hook can start a model call later. What can is an MCP call that agy runs
in the background: the model gets a placeholder at once, and when the server answers, agy tells
the agent, which starts a model call if it is idle (or comes with its next one if it works).

So under `mcp --bells` the server does the work of `agy_start`, `agy_send` and `agy_answer` at
once but leaves the request open, as a doorbell, and answers it only to wake the parent, with a
line that says next to nothing: the news itself comes from the `PreInvocation` hook, as always,
for every subagent of the parent, Codex and agy alike. agy takes answers that come close together
in one model call. The doorbells of a parent are answered:

- when its subagents' updates have settled (as above), the parent is idle and has not had them
  yet: one doorbell while a subagent still works, keeping the others for later news; all of them
  when none does, so their answers make one wake. Not again until the parent took the news (or
  five minutes passed);
- all of them a few seconds after no subagent works and nothing is left to tell (the news came
  with something the user said): none is kept open for nothing, and `agy -p` waits for every
  background call before it exits;
- one, saying so, before agy's time limit for a call (`timeoutSeconds`, a day).

`Stop` lets the turn end while a doorbell is open, and the user can type while subagents work.
If no doorbell is open while a subagent works (the user typed after the last one was answered),
the parent is told to make one `agy_wait` call: in the news the `PreInvocation` hook adds, or by
the `Stop` hook continuing the turn once. If it does not, the `Stop` hook keeps the turn open as
before.

### Receipts, and what the parent is told

`agy_start`, `agy_send` and `agy_answer` return at once (on agy they stay open as doorbells
instead, and the model gets agy's placeholder), and their receipt goes back to the model as any
tool result does, as with the hosts' own subagents. A receipt costs a model call of its own only
when the reply made nothing else; otherwise it goes along with the results of the parent's own
calls. So the server's instructions, the `agy_start` description and the skill tell the parent
to make the calls of its own work in the same reply as the start, not to call `agy_status` or
sleep to wait for a subagent, and to end its turn when it has nothing else to do. In Claude Code
the three tools are loaded up front (`_meta` `anthropic/alwaysLoad`), so that the start does not
come alone in the reply after the one that loaded it.

Until 0.8 the hooks ended a reply made only of such calls instead (Claude Code `PostToolUse`
`continue: false`, agy `PostInvocation` `terminate`). Measured against the hosts' own subagents
it saved next to nothing, and where it did, it held back what the parent had done until its
subagent reported. See [Receipts](codex-subagent-design.md#receipts).

### What wakes the parent, and when

Waking a parent costs it a whole step over its full context, so only what it must act on does:

- `notify_parent` takes a `kind`. `question` (the subagent is blocked until the parent decides)
  and `finding` (the parent must act on it now) are pushed. `progress` is not: it is recorded in
  the journal and shown by `status` as the job's latest progress (`live.last_progress`), and it
  comes along with the next update that wakes the parent anyway, once. A subagent that sends
  progress notes less than ten minutes apart is reminded to send fewer; none is refused.
- Updates that come close together wake the parent once. While a subagent of the parent is still
  working, an update is held until none has come for `AGY_SUBAGENT_SETTLE` seconds (default 5), and
  at most 30 seconds after the first. A question or an approval request goes at once, and so does
  everything when no subagent is working any more.
- Whatever wakes the parent brings everything there is from all the parent's subagents, Codex
  and agy alike, and lists those still working, each with its latest progress if the parent has
  not seen it yet. One hook answers each `Stop` for both kinds: the first to take the parent's
  lock, once per `Stop` even on a host that runs its hooks one after another.
- `agy_status` shows what a subagent is doing without waking anything: its tool calls so far, its
  latest action and when, and its latest progress note. It always answers at once. Asked again
  within two minutes with nothing new (no push, no progress note, no change of status; tool
  activity does not count), while a subagent works and the user has not spoken since, the answer
  starts with a note that nothing has changed and that updates come by themselves. `agy_events`
  with `after` and no newer events does the same. (Before 0.10 such a call waited for a change,
  for up to ten minutes; but a waiting call holds the host's turn, and the user's next message
  waited behind it.)

Jobs know their parent. The CLI takes `--parent`, else the host's session variable
(`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`, `ANTIGRAVITY_CONVERSATION_ID`). The MCP server
takes, in this order: `AGY_SUBAGENT_PARENT`; the conversation the request names in its `_meta` (agy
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

- `start` checks the request (memory included), creates a job directory, queues the prompt and
  spawns a detached worker.
- The worker prepares the memory, starts `agy acp`, opens a session (`session/new` with the
  `notify_parent` server and the subagent note), sets model, effort and mode as session config
  options, and sends the prompt. A model or effort agy does not offer fails the start; on `send`
  it is refused before it is queued, or (another model's efforts) pushed back as a refused
  message while the job stays usable.
- A message sent while a turn runs is another `session/prompt`; agy merges it into the turn, so
  the turn ends when no prompt is in flight. The turn's final answer is the subagent's last
  message after its last tool call.
- Every event goes to `events.jsonl` with a sequence number. Callers read files; no request
  depends on a long-lived connection.
- After `--linger` seconds without a turn the worker exits. The conversation remains in agy;
  the next `send` starts a worker that resumes it (`session/resume`).

### Compaction

agy compacts a conversation by itself at a threshold of its own. ACP has no setting for it, and
`agy acp` ignores `AGY_CLI_AUTO_COMPACT_OVERRIDE`, which the agy CLI honours (checked with agy
1.5.30: past a 40K override, `agy -p` compacts in the middle of the turn; `agy acp` did not
within two turns at 62K). So the worker keeps `--compact-limit` itself, from the context size
agy reports after each model call:

- when a turn is asked for (`send`, or a queued message) and the context has passed the limit,
  the worker first sends `/compact` (journal: `compacting` and `compacted` with `auto: true`),
  then the message. The job stays `running` in between; the message waits, as one sent during
  `compact` does;
- at most once between two turns, so a limit below what a compacted conversation takes does
  not compact over and over;
- never in the middle of a turn: a long turn can take the context past the limit, and agy's
  own threshold still applies there. A drop of the context to under half within a turn is
  agy compacting by itself, journaled as `compacted` with `by: "agy"`.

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
| `compacts` | context compactions so far: asked for (`compact`), automatic (`--compact-limit`) and agy's own |
| `tool_calls` | `command` and `tool` events so far |

A `live` change does not move `updated`, which tracks the job's own state. A job from an older
version gets `live` from its whole journal at its next event.

State lives in `$AGY_SUBAGENT_STATE` (default `~/.local/state/agy-subagent`).
`AGY_SUBAGENT_AGY_BIN` selects the agy executable and `AGY_SUBAGENT_MEM_BIN` the `mem` CLI
(default: on PATH; shell aliases do not apply).

## Limits

- agy runs with your agy settings (permissions, trusted workspaces, plugins). agy-subagent
  answers a permission request only by declining it or by asking the parent; it never turns
  checks off.
- On Codex, a parent that ends its turn while a subagent works keeps its turn open until the
  subagent reports ("Waiting for agy subagents to report"). Interrupting the turn in Codex ends
  that wait; updates then arrive with the next prompt or tool call.
- A push started by a Claude Code *subagent* is delivered to that session's main agent: the
  session ID is all a hook or command can see.
- Built against agy 1.5.25 (ACP protocol 1; 1.5.26 as a parent), Claude Code 2.1.337 and
  codex-cli 0.174.

## Verified

Against real agy 1.5.25 (`gemini-4-neon`, thinking `low`):

- a job pushed its `notify_parent` message before its turn ended, then its final answer;
- a message sent during a running turn (a 25-second shell command) joined that turn, and the
  turn's answer followed it;
- after the linger time the worker left; `send` resumed the conversation (`session/resume`) and
  the subagent still knew its first answer;
- three jobs started at once in a memory-framework v4 store with `code-review`, `op-dev` and
  `none` each answered with exactly the facts its profile preloads (and `none` with none);
  `memory_injected` was recorded for the two with memory.

Codex 0.174 as parent (plugin installed from the local marketplace, hooks trusted, `codex exec`,
`approval_policy = "never"`), told to start subagents and end its turn without waiting:

- the `Stop` hook held the turn, then continued it with the subagent's answer, which Codex
  repeated; with two subagents it was continued once per answer;
- `memory: "inherit"` from a Codex started with `MEM_PROFILE=op-dev` gave the subagent `op-dev`;
  the sibling with `code-review` got that profile;
- without `default_tools_approval_mode` the call was refused, and without `env_vars` the server
  saw no `MEM_*` variable: both settings are in the plugin.

Claude Code 2.1.337 as parent (`claude -p`, Haiku, `--plugin-dir`): asked to give the subagent
the profile that fits a code-review question, it chose `code-review`, ended its turn, and the
`Stop` hook brought back the subagent's answer.

The next three runs checked 0.8's ended turns, which 0.9 removed (see
[Receipts](codex-subagent-design.md#receipts)); what they show of the wakes still holds.

Claude Code 2.1.340 as parent through the MCP tools (a stream-json session, so it outlives a
turn; Haiku; `--plugin-dir plugins/subagents`; `SUBAGENTS_NEUTRAL=1` since such a session is not
interactive), told to make `agy_start` the only call of its reply: the `PostToolUse` hook ended
the turn right after the call, with no model call for the receipt; the background `PostToolUse`
hook woke Claude with the subagent's answer, which it repeated. The job was bound to the session.

agy 1.5.27 as parent (`agy -p`, `gemini-4-neon` at `low`, the plugin's hooks and servers as a
workspace's `.agents` configuration), told to start a subagent with `agy_start` alone in a step:
`PostInvocation` ended the step (`terminate`), so the model was not called for the receipt; the
`Stop` hook (`TERMINAL_CUSTOM_HOOK`) held the turn for the 16 seconds the subagent took and
continued the parent with its answer, which the parent quoted. Two model calls in all: the start
and the answer. The job's parent was the calling conversation from the start.

codex-cli 0.175 as parent (`codex exec`, the installed `subagents` plugin with its hooks trusted,
`CODEX_SUBAGENT_BIN` pointing at a wrapper that ran the real hook and then answered
`continue: false` after `agy_start`): the model called `agy_start` from its `exec` script, the
wrapper's answer was ignored and the model was called once more (it wrote nothing); then the
`Stop` hook held the turn and continued it with the subagent's answer, which the model
repeated. The job was bound to the thread.

Installed for real (`mem` and the `mem-v4` agy plugin, the CLI on PATH, both host plugins, Codex
hooks trusted by the user):

- `start --memory code-review` with no test switches: the global `mem-v4` plugin injected the
  profile;
- `codex exec` with the user's own Codex config started a subagent, ended its turn, and was
  continued with the answer;
- nested, codex-subagent -> Codex -> agy-subagent -> agy: the Codex subagent started an agy
  subagent with `code-review` and ended its turn; its `Stop` hook held that turn inside
  `codex app-server` until agy answered, so codex-subagent reported one turn whose final
  answer carried agy's; the agy job was bound to the Codex subagent's thread.

Not verified: the interactive Claude Code and Codex TUIs (and so Claude Code's ending of a turn
made only of start calls, which needs an interactive session), what the user typing while
agy's or Codex's `Stop` hook holds the turn does, `--approvals ask` with a real permission
prompt (agy was configured to always proceed).

## Development

See the [README](../README.md#development).
