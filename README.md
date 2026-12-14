# subagents

Run another coding agent as a subagent of yours, give it the workspace memory its task needs,
and let it push messages to you while it works.

| Subagent | Command | Parents | Underneath |
|---|---|---|---|
| OpenAI Codex | [`codex-subagent`](docs/codex-subagent.md) | Claude Code, Codex, Antigravity (agy) | `codex app-server`, one process per job |
| Antigravity (agy) | [`agy-subagent`](docs/agy-subagent.md) | Claude Code, Codex, Antigravity (agy) | `agy acp`, one process per job |

Per subagent the parent chooses its model and effort, and always its memory: `inherit` (the
parent's own [memory-framework](https://github.com/platelett/memory-framework) v4 profile),
`none`, or a profile of the workspace's store, and can give it an auto-compact threshold. Codex
subagents also take a Codex home (account and configuration) and a service tier (standard unless
asked otherwise); agy subagents an execution mode.

A subagent's questions, important findings and final answers reach the parent by themselves:
the host's hooks deliver them into the parent's context, and wake a parent that has gone idle.
Routine progress is only recorded, for `status` to show, and comes along with the next update
that wakes the parent; it never interrupts the parent itself. Updates that come close together,
from any of the parent's subagents of either kind, wake it once. Starting or messaging a
subagent returns at once, and the parent goes on with its own work in the same reply. The parent
never has to wait or poll; `send` answers or redirects a subagent while it works. Stock Codex has
no way to wake a parent later, so there its turn is held open while its subagents work; the
rewake fork of Codex, [codex-rewake](https://github.com/ruru25254649/codex-rewake), wakes it as
Claude Code does (see [Why Codex holds the turn](docs/codex-subagent.md#why-codex-holds-the-turn)).

Python 3.11+, standard library only.

## Install

Put the commands on PATH:

```bash
git clone https://github.com/ruru25254649/subagents ~/src/subagents
ln -s ~/src/subagents/bin/codex-subagent ~/.local/bin/codex-subagent
ln -s ~/src/subagents/bin/agy-subagent ~/.local/bin/agy-subagent
```

Then the plugin, `plugins/subagents`, in each host. It is one plugin for every host and both
kinds, and it holds no code: the skills that teach the agent the interface, the MCP servers
(`codex-subagent` and `agy-subagent`), and the hooks that deliver pushes. It calls the commands
on PATH. Each host reads only its own files in it (Claude Code `.claude-plugin/`, `.mcp.json`,
`hooks/hooks.json`; Codex `.codex-plugin/` and what it names; agy `plugin.json`, `hooks.json`,
`mcp_config.json`); all share `skills/` and `hooks/hook.sh`.

```bash
# Claude Code
claude plugin marketplace add ~/src/subagents
claude plugin install subagents@subagents

# Codex; then trust the plugin's three hooks in Codex (/hooks)
codex plugin marketplace add ~/src/subagents
codex plugin add subagents@subagents

# agy
agy plugin install ~/src/subagents/plugins/subagents
```

Coming from 0.6 or earlier, remove the old per-kind plugins first: `claude plugin uninstall
codex-subagent@subagents` and `agy-subagent@subagents`; the same two in Codex; in agy, `agy plugin
uninstall codex-subagent` and `agy-subagent`. Claude Code now uses the MCP tools as the other
hosts do; the commands remain for scripts and people.

For memory, memory-framework v4's `mem` must be on PATH, and its hooks installed for the
subagent's client:

```bash
mem install-hooks codex                                   # in each Codex home a subagent uses
agy plugin install /path/to/memory-framework/plugins/agy-mem
```

To update: `git pull` updates the commands. `claude plugin marketplace update subagents` and
`claude plugin update subagents@subagents`; `codex plugin add subagents@subagents`, then trust
its hooks again (Codex trusts hooks by content); `agy plugin install` again.

## Using it

```console
$ codex-subagent start --name reviewer --memory code-review --effort high \
    "Review the diff of the current branch for correctness bugs."
cx-1a2b3c4d "reviewer": running - home default, model gpt-6.2-sol (high), service tier standard, memory code-review, turns 0
```

Later, in the parent's context, without the parent having asked:

```text
Updates from Codex subagents you started (delivered once, by codex-subagent):
- Codex subagent cx-1a2b3c4d "reviewer" asks: the diff also touches generated code; review it too?
```

```console
$ codex-subagent send reviewer "No, skip generated files."
```

`agy-subagent` works the same way. Both have the same commands (`start`, `send`, `wait`,
`inbox`, `status`, `list`, `result`, `events`, `cancel`, `stop`, `compact`, `answer`,
`memory-profiles`, `models`) and the same tools under `codex-subagent mcp` and `agy-subagent
mcp` (`codex_start`, `agy_start`, ...), except `wait`: an agent never waits, so only the command
has it, for scripts. (On agy, whose hooks cannot wake an idle agent, the start, send and answer
calls run in the background and stay open until there is news, and `agy_wait`/`codex_wait` is
such a call with no work: see [Doorbells](docs/agy-subagent.md#doorbells-agy).) A subagent can
start subagents of either kind.

Codex and agy also start subagents of their own (`spawn_agent`, `invoke_subagent`). A Codex
parent asking for a Codex subagent, or an agy parent for an agy one, is told to use its own by
default and these only for what its own cannot do; each command's reference lists what that is.

Every job records its parent, so the jobs form a tree, and two fields for monitors: `meta`, the
caller's own labels (`--meta KEY=VALUE`), and `live`, a one-line summary of the latest event
with counts of compactions and tool calls. See [the job record](docs/codex-subagent.md#the-job-record).

## Layout

| Path | What |
|---|---|
| `subagent_core/` | What every kind shares: the job store, the operations, memory, push delivery through Claude Code, Codex and agy hooks, the CLI and the MCP server |
| `codex_subagent/` | Codex: the worker that drives `codex app-server`, its options, homes and memory hooks |
| `agy_subagent/` | agy: the worker that drives `agy acp`, its options, models and memory plugin |
| `plugins/subagents/` | The plugin, for Claude Code, Codex and agy |
| `docs/` | Each command's reference, and the design notes |

## Development

```bash
python -m pytest tests          # fake Codex, agy and mem in tests/; needs pytest only
```

`tests/test_codex_protocol.py` checks every method and field used against the installed Codex's
own protocol schema.
