from __future__ import annotations

import io
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from codex_subagent import api, fmt, hostpush, mcp, store

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "codex-subagent"
PLUGIN = REPOSITORY / "plugins" / "subagents"


STOPS = itertools.count()


def hook(monkeypatch, capsys, host: str, event: str, payload: dict):
    if event == "Stop":
        # Each call is another Stop of the host, whose payload differs from the last one's (agy's
        # executionNum, Codex's turn and last message); hooks of one Stop share theirs.
        payload = {"stop": next(STOPS), **payload}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hostpush.main(host, event) == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


# -- Claude Code hooks -------------------------------------------------------------


def test_claude_hooks_deliver_each_push_once(codex, monkeypatch, capsys):
    view = api.start("NOTIFY:tests are green", memory_choice="none", parent="session-1", name="checker")
    codex.settle(view["job"])
    assert hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "another-session"}) is None
    assert hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "session-1", "agent_id": "sub"}) is None
    output = hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "session-1"})
    context = output["hookSpecificOutput"]
    assert context["hookEventName"] == "PostToolUse"
    text = context["additionalContext"]
    assert text.startswith("Updates from Codex subagents you started")
    assert f'Codex subagent {view["job"]} "checker" reports a finding: tests are green' in text
    assert "finished turn 1 (completed" in text and "echo: NOTIFY:tests are green" in text
    assert hook(monkeypatch, capsys, "claude", "UserPromptSubmit", {"session_id": "session-1"}) is None
    assert hook(monkeypatch, capsys, "claude", "Stop", {"session_id": "session-1"}) is None


def stop_hook(session: str, **environment: str) -> subprocess.Popen:
    """The Claude Code Stop hook as the host runs it: a process, JSON on stdin, verdict in its exit status."""
    process = subprocess.Popen([str(CLI), "hook", "claude", "Stop"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, env=dict(os.environ, **environment))
    process.stdin.write(json.dumps({"session_id": session, "hook_event_name": "Stop"}))
    process.stdin.close()
    return process


def test_claude_stop_hook_delivers_an_unread_push_at_once(codex):
    view = api.start("done", memory_choice="none", parent="session-2")
    codex.settle(view["job"])
    hook_process = stop_hook("session-2")
    assert hook_process.wait(timeout=10) == 2
    assert "echo: done" in hook_process.stderr.read() and hook_process.stdout.read() == ""
    again = stop_hook("session-2")  # Nothing unread and nothing working: the agent may stop.
    assert again.wait(timeout=10) == 0 and again.stderr.read() == ""


def test_claude_stop_hook_stays_as_the_listener_and_wakes_the_agent(codex):
    view = api.start("SLOW NOTIFY:need a decision", memory_choice="none", parent="session-3", name="builder")
    assert api.wait(view["job"], timeout=10)["reason"] == "push"  # The agent has heard the first message.
    listener = stop_hook("session-3")
    time.sleep(1.2)
    assert listener.poll() is None  # The subagent is working and silent; the listener stays.
    second = stop_hook("session-3")  # The agent stopped again meanwhile: one listener is enough.
    assert second.wait(timeout=10) == 0 and second.stderr.read() == ""
    api.send(view["job"], "go ahead")  # The subagent finishes: its answer wakes the agent.
    assert listener.wait(timeout=15) == 2
    text = listener.stderr.read()
    assert text.startswith("Updates from Codex subagents you started") and "steered: go ahead" in text
    assert api.inbox("session-3")["pushes"] == []


def codex_stop_hook(session: str, event: str, **environment: str) -> subprocess.Popen:
    """A Codex Stop hook as the host runs it; `StopAsync` is the plugin's background one."""
    process = subprocess.Popen([str(CLI), "hook", "codex", event], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, env=dict(os.environ, **environment))
    process.stdin.write(json.dumps({"session_id": session, "turn_id": "t1", "hook_event_name": "Stop"}))
    process.stdin.close()
    return process


def test_a_codex_that_async_stop_hooks_can_wake_is_not_held_but_woken(codex):
    """A Codex built with rewake sets CODEX_HOOK_REWAKE=1: the background Stop hook listens, as
    Claude Code's does, and wakes the agent with status 2; the synchronous one lets the turn end."""
    view = api.start("SLOW", memory_choice="none", parent="codex-rewake", name="builder")
    codex.settle(view["job"], "running")
    synchronous = codex_stop_hook("codex-rewake", "Stop", CODEX_HOOK_REWAKE="1")
    assert synchronous.wait(timeout=10) == 0 and synchronous.stdout.read() == ""
    listener = codex_stop_hook("codex-rewake", "StopAsync", CODEX_HOOK_REWAKE="1")
    time.sleep(1.2)
    assert listener.poll() is None  # The subagent works and is silent; the listener stays.
    second = codex_stop_hook("codex-rewake", "StopAsync", CODEX_HOOK_REWAKE="1")
    assert second.wait(timeout=10) == 0 and second.stderr.read() == ""  # One listener is enough.
    api.send(view["job"], "finish now")
    assert listener.wait(timeout=20) == 2 and listener.stdout.read() == ""
    text = listener.stderr.read()
    assert text.startswith("Updates from Codex subagents you started") and "steered: finish now" in text


def test_stock_codex_holds_the_turn_and_leaves_the_background_stop_hook_idle(codex, monkeypatch, capsys):
    monkeypatch.delenv("CODEX_HOOK_REWAKE", raising=False)
    view = api.start("SLOW", memory_choice="none", parent="codex-stock")
    codex.settle(view["job"], "running")
    began = time.monotonic()
    assert hook(monkeypatch, capsys, "codex", "StopAsync", {"session_id": "codex-stock", "turn_id": "t1"}) is None
    assert time.monotonic() - began < 5  # It returns at once: the synchronous Stop hook holds the turn.
    api.send(view["job"], "finish now")
    output = hook(monkeypatch, capsys, "codex", "Stop", {"session_id": "codex-stop", "turn_id": "t2"})
    assert output is None  # Not this parent's job: nothing to hold for.
    output = hook(monkeypatch, capsys, "codex", "Stop", {"session_id": "codex-stock", "turn_id": "t3"})
    assert output["decision"] == "block" and "steered: finish now" in output["reason"]


def test_listener_leaves_without_taking_a_push_when_the_host_is_gone(codex):
    view = api.start("SLOW", memory_choice="none", parent="session-4")
    codex.settle(view["job"], "running")
    listener = stop_hook("session-4")
    time.sleep(0.8)
    listener.stderr.close()  # The host that would have been woken no longer reads.
    assert listener.wait(timeout=10) == 0
    api.send(view["job"], "finish")
    codex.settle(view["job"])
    assert [push["event"]["type"] for push in api.inbox("session-4")["pushes"]] == ["turn_completed"]


def test_hooks_never_break_the_host(codex, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert hostpush.main("claude", "Stop") == 0 and capsys.readouterr().out == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert hostpush.main("agy", "Stop") == 0 and json.loads(capsys.readouterr().out) == {"decision": "stop"}
    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    assert hostpush.main("agy", "PreInvocation") == 0 and json.loads(capsys.readouterr().out) == {}


# -- Antigravity hooks ---------------------------------------------------------------


def test_agy_hook_adopts_mcp_started_jobs_and_injects_their_pushes(codex, monkeypatch, capsys):
    view = api.start("NOTIFY:found the bug", memory_choice="none", parent="mcp-77-abc", host="mcp")
    codex.settle(view["job"])
    conversation = "2797a912-0fb9-4dd7-8cdf-833a89e8e7a4"
    assert hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation}) == {}
    for call in (
        {"name": "call_mcp_tool", "args": {"ServerName": "codex-subagent_codex", "ToolName": "codex_start"}},
        {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x"}},
    ):
        payload = {"conversationId": conversation, "toolCall": call, "result": f"{view['job']}: running - home default"}
        assert hook(monkeypatch, capsys, "agy", "PostToolUse", payload) == {}
    unrelated = {"conversationId": conversation, "toolCall": {"name": "run_command"}, "result": "cx-00000000"}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", unrelated) == {}
    assert api.status(view["job"])["parent"] == conversation
    output = hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation})
    (step,) = output["injectSteps"]
    assert set(step["systemMessage"]) == {"systemMessage"}  # agy drops a step that carries metadata.
    assert "reports a finding: found the bug" in step["systemMessage"]["systemMessage"]
    assert hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation}) == {}


def test_agy_stop_listens_while_a_job_is_working(codex, monkeypatch, capsys):
    conversation = "11111111-2222-3333-4444-555555555555"
    view = api.start("SLOW", memory_choice="none", parent=conversation)
    codex.settle(view["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "0.6")
    quiet = hook(monkeypatch, capsys, "agy", "Stop", {"conversationId": conversation, "terminationReason": "NO_TOOL_CALL"})
    assert quiet == {"decision": "stop"}  # Nothing was pushed in time; the agent may stop.
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "20")
    api.send(view["job"], "finish now")
    output = hook(monkeypatch, capsys, "agy", "Stop", {"conversationId": conversation, "terminationReason": "NO_TOOL_CALL"})
    assert output["decision"] == "continue" and "steered: finish now" in output["reason"]
    cancelled = {"conversationId": conversation, "terminationReason": "USER_CANCELED"}
    assert hook(monkeypatch, capsys, "agy", "Stop", cancelled) == {"decision": "stop"}


def test_agy_stop_hook_yields_when_another_channel_delivers(codex):
    conversation = "99999999-2222-3333-4444-555555555555"
    view = api.start("SLOW", memory_choice="none", parent=conversation)
    codex.settle(view["job"], "running")
    heard: list[str] = []
    listener = threading.Thread(target=lambda: heard.append(hostpush._listen(conversation, 30, yield_to_others=True)))
    listener.start()
    time.sleep(0.8)
    # A background codex_wait took a push: it wakes the agent, so the hook must let the turn end.
    store._write_json(store.Job(view["job"]).dir / "delivered.json", {"seq": 99, "at": store.now()})
    listener.join(timeout=5)
    assert heard == [""] and api.status(view["job"])["status"] == "running"


@pytest.mark.parametrize("host,event,expected", [
    ("agy", "PreInvocation", "{}\n"),
    ("agy", "Stop", '{"decision":"stop"}\n'),
    ("claude", "Stop", ""),
])
def test_plugin_shim_is_silent_without_jobs_or_without_the_cli(codex, tmp_path, host, event, expected):
    shim = ["sh", str(PLUGIN / "hooks/hook.sh"), host, event]
    environment = dict(os.environ, CODEX_SUBAGENT_STATE=str(tmp_path / "empty-state"),
                       AGY_SUBAGENT_STATE=str(tmp_path / "empty-agy"), CODEX_SUBAGENT_BIN=str(CLI))
    done = subprocess.run(shim, input='{"conversationId":"x","session_id":"x"}', env=environment, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (0, expected)
    api.start("x", memory_choice="none", parent="x")  # Jobs exist now, but no command can be found.
    environment = dict(os.environ, CODEX_SUBAGENT_BIN="/no/such/codex-subagent", AGY_SUBAGENT_BIN="/no/such/agy-subagent")
    done = subprocess.run(shim, input="{}", env=environment, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (0, expected)


def test_plugin_shim_reaches_the_hook_through_the_cli(codex):
    view = api.start("ready", memory_choice="none", parent="session-9")
    codex.settle(view["job"])
    environment = dict(os.environ, CODEX_SUBAGENT_BIN=str(CLI))
    done = subprocess.run(["sh", str(PLUGIN / "hooks/hook.sh"), "claude", "PostToolUse"],
                          input=json.dumps({"session_id": "session-9"}), env=environment, capture_output=True, text=True)
    assert "echo: ready" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


# -- MCP ----------------------------------------------------------------------------


class McpClient:
    def __init__(self, *options: str):
        self.process = subprocess.Popen([str(CLI), "mcp", *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.next = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method, "params": params or {}}) + "\n")
        self.process.stdin.flush()
        while True:
            message = json.loads(self.process.stdout.readline())
            if message.get("id") == self.next:
                return message

    def tool(self, tool_name: str, /, _meta: dict | None = None, **arguments) -> tuple[str, bool]:
        params = {"name": tool_name, "arguments": arguments, **({"_meta": _meta} if _meta else {})}
        result = self.request("tools/call", params)["result"]
        return result["content"][0]["text"], result["isError"]

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)


def test_mcp_server_starts_waits_and_continues_a_job(codex):
    client = McpClient()
    try:
        hello = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
        assert hello["serverInfo"]["name"] == "codex-subagent" and hello["protocolVersion"] == "2025-06-18"
        assert hello["instructions"] == mcp.INSTRUCTIONS
        listed = client.request("tools/list")["result"]["tools"]
        assert listed == json.loads(json.dumps(mcp.TOOLS))
        tools = {tool["name"]: tool for tool in listed}
        assert {"codex_start", "codex_send", "codex_status", "codex_result", "codex_cancel"} <= set(tools)
        assert "codex_wait" not in tools
        assert tools["codex_start"]["inputSchema"]["required"] == ["prompt", "memory", "name"]
        assert {"home", "model", "memory", "memory_workspace", "compact_limit"} <= set(tools["codex_start"]["inputSchema"]["properties"])

        text, failed = client.tool("codex_start", prompt="NOTIFY:step one", memory="none", home="ABC", compact_limit="300k", name="mcp-job")
        assert not failed and "home codex-ABC" in text and "auto-compact at 300000 tokens" in text
        job_id = text.split()[0]
        assert store.Job(job_id).read()["parent"].startswith("mcp-")
        codex.settle(job_id)
        heard = api.inbox(job_id=job_id)["text"]
        assert "reports a finding: step one" in heard and "echo: NOTIFY:step one" in heard
        assert "started a new turn" in client.tool("codex_send", job="mcp-job", prompt="again")[0]
        codex.settle(job_id)
        assert client.tool("codex_result", job=job_id) == ("echo: again", False)
        assert job_id in client.tool("codex_status")[0]
        assert client.tool("codex_start", prompt="x", memory="none", home="missing")[1] is True
        assert "missing argument" in client.tool("codex_send", job=job_id)[0]
        assert client.request("nope")["error"]["code"] == -32601
    finally:
        client.close()


def strip_descriptions(value):
    if isinstance(value, dict):
        return {key: strip_descriptions(item) for key, item in value.items() if key != "description"}
    if isinstance(value, list):
        return [strip_descriptions(item) for item in value]
    return value


def test_agy_hook_binds_a_backgrounded_start_by_its_name(codex, monkeypatch, capsys):
    conversation = "77777777-2222-3333-4444-555555555555"
    older = api.start("SLOW", memory_choice="none", parent="mcp-1-aaa", host="mcp", name="builder")
    time.sleep(1.1)
    newer = api.start("SLOW", memory_choice="none", parent="mcp-1-aaa", host="mcp", name="builder")
    other = api.start("SLOW", memory_choice="none", parent="mcp-1-aaa", host="mcp", name="tester")
    backgrounded = "Tool call was moved to the background as task-4."
    for call in (
        {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x", "name": "builder"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "codex-subagent_codex", "ToolName": "codex_start",
                                           "Arguments": json.dumps({"prompt": "x", "name": "tester"})}},
    ):
        payload = {"conversationId": conversation, "toolCall": call, "result": backgrounded}
        assert hook(monkeypatch, capsys, "agy", "PostToolUse", payload) == {}
    assert api.status(newer["job"])["parent"] == conversation and api.status(other["job"])["parent"] == conversation
    assert api.status(older["job"])["parent"] == "mcp-1-aaa"
    monkeypatch.setenv("CODEX_SUBAGENT_ADOPT_WAIT", "0.3")
    unknown = {"conversationId": conversation, "result": backgrounded,
               "toolCall": {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x", "name": "nobody"}}}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", unknown) == {}


# -- CLI ----------------------------------------------------------------------------


def run_cli(*arguments: str, **environment: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(CLI), *arguments], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, **environment), stdin=subprocess.DEVNULL)


def test_cli_detects_the_parent_and_waits_for_pushes(codex):
    started = run_cli("start", "--json", "--memory", "none", "--home", "ABC", "--name", "cli", "NOTIFY:from cli",
                      CLAUDE_CODE_SESSION_ID="claude-session-7")
    view = json.loads(started.stdout)
    assert started.returncode == 0 and view["parent"] == "claude-session-7" and view["home"] == "codex-ABC"
    heard = ""
    for _ in range(4):
        waited = run_cli("wait", view["job"], "--timeout", "10")
        assert waited.returncode == 0
        heard += waited.stdout
        if "finished turn 1" in heard:
            break
    assert "reports a finding: from cli" in heard and "echo: NOTIFY:from cli" in heard
    assert run_cli("inbox", view["job"]).stdout.strip() == "No unread updates."
    assert run_cli("result", view["job"]).stdout.strip() == "echo: NOTIFY:from cli"
    assert view["job"] in run_cli("list", CLAUDE_CODE_SESSION_ID="claude-session-7").stdout
    assert run_cli("list", CLAUDE_CODE_SESSION_ID="someone-else").stdout.strip() == "No jobs."
    assert "codex-ABC" in run_cli("homes").stdout


def test_cli_wait_times_out_with_status_3_and_errors_with_1(codex):
    view = api.start("SLOW", memory_choice="none", parent="p")
    timed_out = run_cli("wait", view["job"], "--timeout", "0.5")
    assert timed_out.returncode == 3 and "No news yet; still working" in timed_out.stdout
    missing = run_cli("status", "cx-00000000")
    assert missing.returncode == 1 and "error: unknown job" in missing.stderr
    assert json.loads(run_cli("status", "--json", "cx-00000000").stdout) == {"error": "unknown job: cx-00000000"}
    piped = subprocess.run([str(CLI), "start", "--json", "--memory", "none", "--parent", "p", "-"], input="from stdin",
                           capture_output=True, text=True, timeout=60)
    job = json.loads(piped.stdout)["job"]
    assert "echo: from stdin" in run_cli("wait", job, "--timeout", "15").stdout


# -- memory-framework ----------------------------------------------------------------


def mem_calls(codex) -> list[list[str]]:
    log = Path(os.environ["FAKE_MEM_LOG"])
    return [json.loads(line)["argv"] for line in log.read_text().splitlines()] if log.exists() else []


def test_a_profile_reaches_codex_through_mem_and_its_hooks(codex, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-parent")
    monkeypatch.setenv("MEM_PROFILE", "ops")  # The caller's own memory session, not the subagent's.
    monkeypatch.setenv("MEM_STATE_DIR", "/kept")
    view = api.start("x", memory_choice="code-review", parent="p")
    codex.settle(view["job"])
    prepare = [argv for argv in mem_calls(codex) if argv[0] == "prepare"]
    assert prepare and prepare[0][:5] == ["prepare", "--client", "codex", "--profile", "code-review"]
    started = codex.requests("thread/start")[0]
    mem = started["mem"]
    assert mem["MEM_PROFILE"] == "code-review" and mem["MEM_CODEX_HOOKS"] == "1" and mem["MEM_EXPLICIT_PROFILE"] == "1"
    assert mem["MEM_STATE_DIR"] == "/kept" and mem["MEM_OWNER_PID"] and mem["MEM_LAUNCH_NONCE"]
    assert started["leaked"] == [] and started["path"].split(os.pathsep)[0] == str(REPOSITORY / "tests")
    config = started["params"]["config"]
    assert {"agents.mem-inherit.description", "agents.mem-none.description", "agents.mem-code-review.description",
            "agents.mem-ops.description"} <= set(config)
    assert "Workspace memory" not in started["params"]["developerInstructions"]
    status = api.status(view["job"])
    assert status["memory"] == "code-review" and "memory code-review" in fmt.job_text(status)
    kinds = [event["type"] for event in api.events(view["job"])["events"]]
    assert {"memory_preparing", "memory_ready", "memory_injected"} <= set(kinds) and "memory_missing" not in kinds


def test_inherit_takes_the_callers_profile_and_none_skips_mem(codex, monkeypatch):
    monkeypatch.setenv("MEM_PROFILE", "ops")
    monkeypatch.setenv("MEM_MODE", "readonly")
    inherited = api.start("x", memory_choice="inherit", parent="p")
    codex.settle(inherited["job"])
    assert codex.requests("thread/start")[0]["mem"]["MEM_PROFILE"] == "ops"
    prepare = [argv for argv in mem_calls(codex) if argv[0] == "prepare"][0]
    assert prepare[prepare.index("--mode") + 1] == "readonly"
    calls = len(mem_calls(codex))
    plain = api.start("x", memory_choice="none", parent="p")
    codex.settle(plain["job"])
    assert len(mem_calls(codex)) == calls
    started = codex.requests("thread/start")[1]
    assert started["mem"] == {} and "config" not in started["params"]
    assert api.status(plain["job"])["memory"] == "none"


def test_memory_needs_trusted_hooks_and_a_silent_miss_is_pushed(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_MEM_HOOKS", "untrusted")
    with pytest.raises(api.ApiError, match=r"Codex hooks are not trusted or disabled \(userPromptSubmit\).*mem install-hooks codex"):
        api.start("x", memory_choice="ops", parent="p")
    monkeypatch.setenv("FAKE_CODEX_MEM_HOOKS", "missing")
    with pytest.raises(api.ApiError, match="Codex hooks are missing"):
        api.start("x", memory_choice="ops", parent="p")
    assert not codex.requests("thread/start")
    monkeypatch.setenv("FAKE_CODEX_MEM_HOOKS", "trusted")
    monkeypatch.setenv("FAKE_CODEX_MEM_INJECT", "0")
    view = api.start("x", memory_choice="ops", parent="p")
    codex.settle(view["job"])
    missing = [event for event in api.events(view["job"])["events"] if event["type"] == "memory_missing"]
    assert len(missing) == 1 and missing[0]["push"]
    assert "ran without its workspace memory (profile ops)" in api.describe_event(missing[0])


def test_resume_prepares_memory_again_without_rebinding(codex):
    view = api.start("first", memory_choice="ops", parent="p", linger=0.3)
    codex.settle(view["job"])
    codex.settle(view["job"], "detached")
    api.send(view["job"], "second")
    codex.settle(view["job"])
    resumed = codex.requests("thread/resume")[0]
    assert resumed["mem"]["MEM_PROFILE"] == "ops" and "MEM_EXPLICIT_PROFILE" not in resumed["mem"]
    assert len([argv for argv in mem_calls(codex) if argv[0] == "prepare"]) == 2


def test_memory_profiles_lists_the_choices(codex, monkeypatch):
    monkeypatch.setenv("MEM_PROFILE", "ops")
    value = api.memory_profiles()
    assert value["inherit"] == "ops" and [p["id"] for p in value["profiles"]] == ["code-review", "ops", "none"]
    text = run_cli("memory-profiles").stdout
    assert "- inherit: your own memory (profile ops)" in text and "- code-review: code-review title" in text
    monkeypatch.setenv("CODEX_SUBAGENT_MEM_BIN", "/no/such/mem")
    with pytest.raises(api.ApiError, match="mem profiles"):
        api.memory_profiles()


# -- who the parent is ------------------------------------------------------------------------

CODEX_META = {"threadId": "thread-A", "sessionId": "thread-A", "x-codex-turn-metadata": {"thread_id": "thread-A"}}


def test_mcp_takes_the_parent_the_request_names_and_the_hook_confirms_it(codex, monkeypatch, capsys):
    client = McpClient("--host", "codex")
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        text, failed = client.tool("codex_start", _meta=CODEX_META, prompt="NOTIFY:found it", memory="none", name="named")
        assert not failed
        job_id = text.split()[0]
    finally:
        client.close()
    record = store.Job(job_id).read()
    assert (record["parent"], record["parent_provisional"], record["host"]) == ("thread-A", "call", "codex")
    codex.settle(job_id)
    # Delivered to that thread before any hook has bound the job: the request named it.
    output = hook(monkeypatch, capsys, "codex", "UserPromptSubmit", {"session_id": "thread-A"})
    assert "reports a finding: found it" in output["hookSpecificOutput"]["additionalContext"]
    payload = {"session_id": "thread-A", "tool_name": "mcp__codex-subagent__codex_start", "tool_response": text}
    hook(monkeypatch, capsys, "codex", "PostToolUse", payload)
    record = store.Job(job_id).read()
    assert record["parent"] == "thread-A" and "parent_provisional" not in record
    assert "parent_provisional" not in api.status(job_id)


@pytest.mark.parametrize("host,variable,expected", [
    ("agy", "CLAUDE_CODE_SESSION_ID", None),           # another host's variable, inherited: ignored
    ("agy", "ANTIGRAVITY_CONVERSATION_ID", "conv-7"),  # the host's own: a provisional parent
    (None, "CLAUDE_CODE_SESSION_ID", "conv-7"),        # host not given: any host's variable
])
def test_mcp_guesses_the_parent_only_from_its_hosts_variable(codex, monkeypatch, host, variable, expected):
    monkeypatch.setenv(variable, "conv-7")
    client = McpClient(*(["--host", host] if host else []))
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        job_id = client.tool("codex_start", prompt="x", memory="none", name="guess")[0].split()[0]
    finally:
        client.close()
    record = store.Job(job_id).read()
    if expected is None:
        assert record["parent"].startswith("mcp-") and record["parent_provisional"] == "placeholder"
    else:
        assert record["parent"] == expected and record["parent_provisional"] == "environment"
    # A guess is kept for the record, but its updates wait for a hook to confirm it.
    assert not store.has_jobs("conv-7")


def test_an_explicit_parent_is_sure_and_never_replaced(codex):
    sure = api.start("x", memory_choice="none", parent="session-1")
    with pytest.raises(api.ApiError):
        api.adopt(sure["job"], "session-2")
    guessed = api.start("x", memory_choice="none", parent="conv-x", host="mcp", parent_provisional="environment")
    assert not store.has_jobs("conv-x")
    view = api.adopt(guessed["job"], "conv-y", "agy")
    assert view["parent"] == "conv-y" and "parent_provisional" not in view
    assert [job.id for job in store.jobs_of("conv-y")] == [guessed["job"]]


def test_agy_hook_binds_a_start_that_failed_after_creating_its_job(codex, monkeypatch, capsys):
    view = api.start("x", memory_choice="none", parent="mcp-5-eee", host="mcp", name="broken")
    conversation = "11111111-2222-3333-4444-000000000001"
    payload = {"conversationId": conversation, "error": f"error: job {view['job']} could not start: boom",
               "toolCall": {"name": "mcp_codex-subagent_codex_codex_start", "args": {"name": "broken"}}}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", payload) == {}
    assert api.status(view["job"])["parent"] == conversation


def test_agy_hook_remembers_a_start_whose_job_comes_later(codex, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_SUBAGENT_ADOPT_WAIT", "0")
    conversation = "11111111-2222-3333-4444-000000000002"
    call = {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x", "name": "late"}}
    backgrounded = {"conversationId": conversation, "toolCall": call, "result": "Tool call was moved to the background."}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", backgrounded) == {}
    assert [claim["name"] for claim in store.Job.claims(conversation)] == ["late"]
    # A call that failed without creating a job leaves nothing to settle.
    failed = {"conversationId": conversation, "toolCall": dict(call, args={"name": "never"}), "error": "error: bad home"}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", failed) == {}
    assert [claim["name"] for claim in store.Job.claims(conversation)] == ["late"]
    view = api.start("x", memory_choice="none", parent="mcp-6-fff", host="mcp", name="late")
    hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation})
    assert api.status(view["job"])["parent"] == conversation
    assert store.Job.claims(conversation) == []


def test_name_matching_leaves_a_job_the_request_gave_to_another_conversation(codex, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_SUBAGENT_ADOPT_WAIT", "0")
    theirs = api.start("x", memory_choice="none", parent="thread-B", host="codex", name="twin", parent_provisional="call")
    call = {"name": "mcp_codex-subagent_codex_codex_start", "args": {"name": "twin"}}
    hook(monkeypatch, capsys, "agy", "PostToolUse", {"conversationId": "conv-z", "toolCall": call, "result": "moved"})
    assert api.status(theirs["job"])["parent"] == "thread-B"


def test_name_matching_leaves_an_old_unbound_job_of_the_same_name(codex, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_SUBAGENT_ADOPT_WAIT", "0")
    old = api.start("x", memory_choice="none", parent="mcp-2-bbb", host="mcp", name="reviewer")
    job = store.Job(old["job"])
    record = job.read()
    record["created"] = "2026-01-01T00:00:00Z"
    store._write_json(job.dir / "job.json", record)
    call = {"name": "mcp_codex-subagent_codex_codex_start", "args": {"name": "reviewer"}}
    payload = {"conversationId": "conv-new", "toolCall": call, "error": "error: home missing does not exist"}
    hook(monkeypatch, capsys, "agy", "PostToolUse", payload)
    assert api.status(old["job"])["parent"] == "mcp-2-bbb"


# -- meta and live ------------------------------------------------------------------------------


def test_meta_is_kept_and_shown_as_given(codex):
    view = api.start("x", memory_choice="none", parent="p-meta", meta={"ticket": "T-12", "empty": ""})
    assert view["meta"] == {"ticket": "T-12", "empty": ""}
    assert store.Job(view["job"]).read()["meta"] == {"ticket": "T-12", "empty": ""}
    assert api.list_jobs("p-meta")["jobs"][0]["meta"] == {"ticket": "T-12", "empty": ""}
    assert "meta: ticket=T-12, empty=" in fmt.job_text(api.status(view["job"]))
    assert api.start("x", memory_choice="none", parent="p-meta")["meta"] == {}
    for bad in ({"nested": {"a": "b"}}, {"n": 1}, ["a"], {"": "x"}):
        with pytest.raises(api.ApiError):
            api.start("x", memory_choice="none", parent="p-meta", meta=bad)


def test_cli_and_mcp_take_meta(codex):
    done = subprocess.run([str(CLI), "start", "x", "--memory", "none", "--parent", "p-cli", "--json",
                           "--meta", "ticket=T-1", "--meta", "query=a=b", "--meta", "ticket=T-2"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["meta"] == {"ticket": "T-2", "query": "a=b"}
    done = subprocess.run([str(CLI), "start", "x", "--memory", "none", "--meta", "novalue"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "KEY=VALUE" in done.stderr
    client = McpClient()
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        text, failed = client.tool("codex_start", prompt="x", memory="none", name="labelled", meta={"run": "7"})
        assert not failed and "meta: run=7" in text
        assert client.tool("codex_start", prompt="x", memory="none", name="bad", meta={"run": 7})[1] is True
    finally:
        client.close()


def test_live_follows_the_journal(codex):
    view = api.start("COMPACT then answer", memory_choice="none", parent="p-live")
    codex.settle(view["job"])
    api.send(view["job"], "again " + "word " * 60)
    codex.settle(view["job"])
    job = store.Job(view["job"])
    events = job.events(0)
    live = job.read()["live"]
    assert live["last_event_at"] == events[-1]["at"]
    assert live["last_event"].startswith(events[-1]["type"])
    assert live["compacts"] == sum(e["type"] == "compacted" for e in events) == 1
    assert live["tool_calls"] == sum(e["type"] in ("command", "tool") for e in events) == 2
    assert live["last_edge"].startswith("turn_completed: turn 2 completed: echo: again word")
    assert all(len(live[key]) <= 100 and "\n" not in live[key] for key in ("last_event", "last_edge"))
    assert [e["type"] for e in events].count("send") == 1
    assert api.status(view["job"])["live"] == live
    assert "was sent (started a new turn): again" in api.describe_event(next(e for e in events if e["type"] == "send"))


def test_live_counts_an_older_jobs_journal_once(codex):
    job = store.Job.create({"name": None, "parent": "p-old", "status": "idle", "spec": {}, "turns": 0})
    for kind in ("created", "command", "command", "compacted"):
        job.append_event(kind, prompt="x")
    record = job.read()
    record.pop("live")
    store._write_json(job.dir / "job.json", record)
    job.append_event("tool", title="read file")
    live = job.read()["live"]
    assert (live["tool_calls"], live["compacts"], live["last_edge"]) == (3, 1, "created: x")
    assert live["last_event"] == "tool: read file"


# -- the Codex plugin ---------------------------------------------------------------------------


def codex_hook_command(event: str) -> str:
    manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
    return json.loads((PLUGIN / manifest["hooks"]).read_text())["hooks"][event][0]["hooks"][0]["command"]


def test_a_codex_host_is_told_when_to_use_its_own_spawn_agent_instead(codex):
    client = McpClient("--host", "codex")
    try:
        hello = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
        listed = client.request("tools/list")["result"]["tools"]
    finally:
        client.close()
    note = mcp.CodexMcp.HOST_NOTES["codex"]
    assert hello["instructions"] == mcp.INSTRUCTIONS + "\n\n" + note and "spawn_agent" in note
    start = {tool["name"]: tool for tool in listed}["codex_start"]
    assert start["description"].endswith(note)
    # Only that description differs; other hosts get none of it.
    assert strip_descriptions(listed) == strip_descriptions(mcp.TOOLS)
    assert [t for t in listed if t["name"] != "codex_start"] == [t for t in mcp.TOOLS if t["name"] != "codex_start"]


def test_codex_plugin_hooks_are_silent_without_jobs_and_deliver_with_them(codex, tmp_path):
    def run(event: str, environment: dict, payload: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", codex_hook_command(event)], input=payload, env=environment,
                              capture_output=True, text=True, timeout=30)

    empty = dict(os.environ, CODEX_SUBAGENT_STATE=str(tmp_path / "empty-state"), AGY_SUBAGENT_STATE=str(tmp_path / "empty-agy"),
                 CODEX_SUBAGENT_BIN=str(CLI))
    done = run("Stop", empty, '{"session_id":"x"}')
    assert (done.returncode, done.stdout) == (0, "")
    view = api.start("ready", memory_choice="none", parent="session-c")
    codex.settle(view["job"])
    missing = dict(os.environ, CODEX_SUBAGENT_BIN="/no/such/codex-subagent", AGY_SUBAGENT_BIN="/no/such/agy-subagent")
    assert run("UserPromptSubmit", missing, '{"session_id":"session-c"}').stdout == ""
    done = run("UserPromptSubmit", dict(os.environ, CODEX_SUBAGENT_BIN=str(CLI)), '{"session_id":"session-c"}')
    assert "echo: ready" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
