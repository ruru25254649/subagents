"""The one plugin for every host (Claude Code, Codex, agy) and both kinds of subagent."""
from __future__ import annotations

import json
from pathlib import Path

import agy_subagent
import codex_subagent

REPOSITORY = Path(__file__).resolve().parents[1]
PLUGIN = REPOSITORY / "plugins" / "subagents"


def load(path: str) -> dict:
    return json.loads((PLUGIN / path).read_text())


def test_one_plugin_with_one_version():
    market = json.loads((REPOSITORY / ".claude-plugin/marketplace.json").read_text())
    (entry,) = market["plugins"]
    assert entry["name"] == "subagents" and (REPOSITORY / entry["source"]).resolve() == PLUGIN
    manifests = [load(".claude-plugin/plugin.json"), load(".codex-plugin/plugin.json"), load("plugin.json")]
    assert {manifest["name"] for manifest in manifests} == {"subagents"}
    assert {manifest["version"] for manifest in manifests} == {codex_subagent.__version__} == {agy_subagent.__version__}
    assert sorted(path.name for path in (PLUGIN / "skills").iterdir()) == ["agy-subagent", "codex-subagent"]
    for name in ("agy-subagent", "codex-subagent"):
        text = (PLUGIN / "skills" / name / "SKILL.md").read_text()
        assert text.startswith(f"---\nname: {name}\n") and "_wait" not in text
    assert not list(REPOSITORY.glob("plugins/*-subagent*"))  # The per-kind, per-host plugins are gone.


def test_claude_code_runs_both_servers_and_the_hooks():
    servers = load(".mcp.json")["mcpServers"]
    assert {name: (server["command"], server["args"]) for name, server in servers.items()} == {
        "codex-subagent": ("codex-subagent", ["mcp", "--host", "claude"]),
        "agy-subagent": ("agy-subagent", ["mcp", "--host", "claude"]),
    }
    hooks = load("hooks/hooks.json")["hooks"]
    assert set(hooks) == {"PostToolUse", "UserPromptSubmit", "Stop"}
    (stop,) = hooks["Stop"][0]["hooks"]
    assert stop["asyncRewake"] is True and stop["timeout"] >= 86400
    # Receipts go back to the model (0.9): no hook ends a turn, so none has to listen in Stop's place.
    (every_tool,) = hooks["PostToolUse"]
    assert "matcher" not in every_tool and "asyncRewake" not in every_tool["hooks"][0]
    assert "PostToolUseListener" not in json.dumps(hooks)


def test_codex_gets_both_servers_and_plain_hooks():
    manifest = load(".codex-plugin/plugin.json")
    for key in ("hooks", "mcpServers", "skills"):
        assert (PLUGIN / manifest[key]).exists(), key
    servers = load(manifest["mcpServers"])["mcpServers"]
    assert set(servers) == {"codex-subagent", "agy-subagent"}
    for name, server in servers.items():
        assert server["command"] == name and server["args"] == ["mcp", "--host", "codex"]
        # Codex refuses unapproved MCP calls under approval_policy=never, and passes few variables.
        assert server["default_tools_approval_mode"] == "approve" and server["tool_timeout_sec"] > 600
        assert {"MEM_PROFILE", "MEM_WORKSPACE", "MEM_MODE", "MEM_STATE_DIR", "MEM_FROZEN_MANIFEST",
                "CODEX_SUBAGENT_STATE", "AGY_SUBAGENT_STATE", "XDG_STATE_HOME"} <= set(server["env_vars"])
    assert "CODEX_HOME" in servers["codex-subagent"]["env_vars"]
    hooks = load(manifest["hooks"])["hooks"]
    assert set(hooks) == {"PostToolUse", "UserPromptSubmit", "Stop"}
    assert all("asyncRewake" not in entry["hooks"][0] for entries in hooks.values() for entry in entries)
    # Stock Codex: the synchronous Stop hook holds the turn. A Codex built with rewake: the
    # background one listens and wakes the agent (see docs/codex-subagent.md).
    (synchronous, background) = hooks["Stop"][0]["hooks"]
    assert synchronous["timeout"] >= 86400 and not synchronous.get("async") and "hook codex Stop;" in synchronous["command"]
    assert background["async"] is True and background["timeout"] >= 86400
    assert "hook codex StopAsync;" in background["command"]


def test_agy_gets_both_servers_with_doorbells_and_its_own_hooks():
    servers = load("mcp_config.json")["mcpServers"]
    assert {name: (server["command"], server["args"]) for name, server in servers.items()} == {
        "codex": ("codex-subagent", ["mcp", "--host", "agy", "--bells"]),
        "agy": ("agy-subagent", ["mcp", "--host", "agy", "--bells"]),
    }
    assert "--listen" not in json.dumps(servers)
    for prefix, server in servers.items():
        # A doorbell is answered before agy's time limit ends it with an error (see subagent_core.mcp).
        assert server["timeoutSeconds"] == 86400
        tools = server["tools"]
        assert set(tools) == {f"{prefix}_{op}" for op in ("start", "send", "answer", "wait", "status")}
        for operation in ("start", "send", "answer", "wait"):
            assert tools[f"{prefix}_{operation}"] == {"eager": True, "background": "always"}
        assert tools[f"{prefix}_status"] == {"eager": True}
    hooks = load("hooks.json")["subagents"]
    # No PreToolUse: it could deny tools on failure. No PostToolUse: a background call's comes only at
    # its end. No PostInvocation: receipts go back to the model (0.9), so no step is ended for them.
    assert set(hooks) == {"PreInvocation", "Stop"}
    assert hooks["Stop"][0]["timeout"] >= 86400
    for event, entries in hooks.items():
        assert all(handler["command"] == f"sh ./hooks/hook.sh agy {event}" for handler in entries)
