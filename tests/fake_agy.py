#!/usr/bin/env python3
"""A scriptable stand-in for the `agy` CLI: `agy acp`, `agy models` and `agy plugin list`.

`agy acp` speaks the subset of the Agent Client Protocol agy-subagent uses and records every
message it receives in $FAKE_AGY_LOG. Sessions are kept in $FAKE_AGY_SESSIONS so a new process
can resume them. The prompt text selects behaviour:

    NOTIFY:<text>   start the session's MCP servers and call notify_parent before answering (kind
                    question when the text has a "?", progress when it starts with "progress", else finding)
    APPROVAL        ask for permission and report the outcome
    SLOW            keep the turn open until it is steered or cancelled
    HANG            keep the turn open and ignore a cancel
    CRASH           exit in the middle of the turn
    MEMORY          answer with the memory environment agy was started with
    TOOLS           say something, run a tool, then give the final answer
    BIG             add 60000 tokens to the context
    SHRINK          compact by itself in the middle of the turn (the context drops to a quarter)

The context grows by 1200 tokens a prompt; `/compact` brings it down to 3000. With FAKE_AGY_NO_AUTO
set, `auto` is not among the modes (agy without its terminal sandbox).

With MEM_AGY_HOOKS=1 and MEM_PROFILE set, the first prompt writes the transcript header that
memory-framework's PreInvocation hook would have injected (unless FAKE_AGY_NO_INJECT is set).
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

LOG = os.environ.get("FAKE_AGY_LOG")
SESSIONS = Path(os.environ.get("FAKE_AGY_SESSIONS", "/nonexistent"))
MODELS = ["gemini-4-neon", "gemini-4-carbon", "claude-sonnet-5-5", "gemini-pro-orchestrator"]
# Each model has its own thinking levels and default, as in agy; the orchestrator has none.
LEVELS = {"gemini-4-neon": (["low", "medium", "high", "xhigh"], "high"), "gemini-4-carbon": (["low", "medium", "high"], "high"),
          "claude-sonnet-5-5": (["low", "medium", "high", "max"], "medium"), "gemini-pro-orchestrator": ([], None)}
out_lock = threading.Lock()
state = {"session": None, "turn": None, "next": 1000, "replies": {}, "servers": [], "config": {}, "context": 0}


def log(entry):
    if LOG:
        with open(LOG, "a") as handle:
            handle.write(json.dumps(entry) + "\n")


def send(message):
    with out_lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        sys.stdout.flush()


def ask(method, params):
    state["next"] += 1
    request_id = state["next"]
    event = threading.Event()
    state["replies"][request_id] = [event, None]
    send({"id": request_id, "method": method, "params": params})
    event.wait(20)
    return state["replies"].pop(request_id)[1]


def update(session_update, **data):
    send({"method": "session/update", "params": {"sessionId": state["session"], "update": {"sessionUpdate": session_update, **data}}})


def say(text):
    for start in range(0, len(text), 7):
        update("agent_message_chunk", content={"type": "text", "text": text[start:start + 7]})


def config_options():
    current = state["config"]
    model = current.get("model", "gemini-4-neon")
    levels, default = LEVELS[model]
    options = [{"id": "model", "type": "select", "currentValue": model,
                "options": [{"value": m, "name": m} for m in MODELS]}]
    if levels:
        options.append({"id": "thought_level", "type": "select", "currentValue": current.get("thought_level") or default,
                        "options": [{"value": v, "name": v} for v in levels]})
    options.append({"id": "mode", "type": "select", "currentValue": current.get("mode", "default"),
                    "options": [{"value": v, "name": v} for v in ("default", "accept-edits", "auto", "plan")
                                if v != "auto" or not os.environ.get("FAKE_AGY_NO_AUTO")]})
    return options


def session_file(session):
    return SESSIONS / f"{session}.json"


def save():
    SESSIONS.mkdir(parents=True, exist_ok=True)
    session_file(state["session"]).write_text(json.dumps({"history": state["history"], "config": state["config"],
                                                       "context": state["context"]}))


def call_notify(text):
    """Run the session's MCP server the way agy does and call notify_parent on it."""
    server = state["servers"][0]
    environment = dict(os.environ)
    environment.update({item["name"]: item["value"] for item in server.get("env") or []})
    process = subprocess.Popen([server["command"], *server.get("args", [])], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True, env=environment)
    answers = []
    for message in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "notify_parent", "arguments": {
            "message": text, "kind": "question" if "?" in text else "progress" if text.startswith("progress") else "finding"}}},
    ):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        if "id" in message:
            answers.append(json.loads(process.stdout.readline()))
    process.stdin.close()
    process.wait(10)
    log({"mcp_tools": [tool["name"] for tool in answers[1]["result"]["tools"]], "mcp_reply": answers[2]["result"]})


def write_transcript():
    path = Path.home() / ".gemini/antigravity-cli/brain" / state["session"] / ".system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "content": state["history"][0]}]
    if os.environ.get("MEM_AGY_HOOKS") == "1" and os.environ.get("MEM_PROFILE") and not os.environ.get("FAKE_AGY_NO_INJECT"):
        lines.insert(0, {"type": "system", "content": f"# Workspace memory - profile `{os.environ['MEM_PROFILE']}`"})
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def run_turn(turn):
    prompt = turn["prompt"]
    state["history"].append(prompt)
    save()
    if len(state["history"]) == 1:
        write_transcript()
    state["context"] = 3000 if prompt == "/compact" else state["context"] + 1200 + (60000 if "BIG" in prompt else 0)
    save()
    update("usage_update", used=state["context"], size=1000000)
    if "SHRINK" in prompt:
        state["context"] //= 4
        save()
        update("usage_update", used=state["context"], size=1000000)
    final = f"echo: {prompt}"
    stop = "end_turn"
    if prompt == "/compact":
        final = "compacted"
    if "NOTIFY:" in prompt:
        call_notify(prompt.split("NOTIFY:", 1)[1].splitlines()[0].strip())
    if "TOOLS" in prompt:
        say("Let me look.")
        update("tool_call", toolCallId="t1", title="list_dir /work", kind="read", status="pending")
        update("tool_call_update", toolCallId="t1", status="completed")
    if "APPROVAL" in prompt:
        reply = ask("session/request_permission", {"sessionId": state["session"], "toolCall": {
            "toolCallId": "t2", "title": "run_command rm -rf build", "rawInput": {"CommandLine": "rm -rf build"}},
            "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "always", "name": "Always", "kind": "allow_always"},
                        {"optionId": "no", "name": "Reject", "kind": "reject_once"}]})
        final = f"approval outcome: {json.dumps(reply['result']['outcome'], sort_keys=True)}"
    if "MEMORY" in prompt:
        final = "memory: " + json.dumps({k: os.environ.get(k) for k in (
            "MEM_PROFILE", "MEM_WORKSPACE", "MEM_MODE", "MEM_AGY_HOOKS", "MEM_EXPLICIT_PROFILE", "MEM_SESSION_ID",
            "MEMORY_FRAMEWORK_ROOT", "CLAUDE_CODE_SESSION_ID")}, sort_keys=True)
    if "CRASH" in prompt:
        os._exit(3)
    if "HANG" in prompt:
        time.sleep(60)
    if "SLOW" in prompt:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not turn["steered"] and not turn["cancelled"]:
            time.sleep(0.05)
        if turn["steered"]:
            final = "steered: " + " | ".join(turn["steered"])
    if turn["cancelled"]:
        stop = "cancelled"
        final = "partial"
    say(final)
    state["turn"] = None
    send({"id": turn["request"], "result": {"stopReason": stop, "usage": {
        "inputTokens": 100, "outputTokens": 20, "thoughtTokens": 5, "cachedReadTokens": 50, "totalTokens": 125}}})


def handle(message):
    method, params, request_id = message.get("method"), message.get("params") or {}, message.get("id")
    if method is None:
        entry = state["replies"].get(request_id)
        if entry:
            entry[1] = message
            entry[0].set()
        return
    log(message)
    omission = os.environ.get("FAKE_AGY_OMIT_MODEL_CONFIG", "")
    if method == "initialize":
        sessions = {"resume": {}, "load": {}, "close": {}}
        if omission == "load_replay":
            del sessions["resume"]  # The worker loads the session instead, and agy replays it.
        send({"id": request_id, "result": {"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "sessionCapabilities": sessions}}})
    elif method in ("session/new", "session/resume", "session/load"):
        if method == "session/new":
            state["session"] = f"s{os.getpid()}{int(time.time() * 1000) % 100000}"
            state["history"], state["context"] = [], 0
        else:
            path = session_file(params["sessionId"])
            if not path.exists():
                send({"id": request_id, "error": {"code": -32002, "message": "session not found"}})
                return
            saved = json.loads(path.read_text())
            state["session"], state["history"], state["config"] = params["sessionId"], saved["history"], saved["config"]
            state["context"] = saved.get("context", 1200 * len(saved["history"]))
            if method == "session/load":
                for old in state["history"]:
                    update("user_message_chunk", content={"type": "text", "text": old})
                    update("agent_message_chunk", content={"type": "text", "text": "old answer"})
                if omission == "load_replay":  # The options come with the replay, not with the answer.
                    update("config_option_update", configOptions=config_options())
        state["servers"] = params.get("mcpServers") or []
        log({"env": {k: v for k, v in os.environ.items() if k.startswith(("MEM_", "MEMORY_", "CLAUDE_CODE", "AGY_SUBAGENT_P"))}})
        opts = config_options()
        if method == "session/new" and omission == "delayed":
            opts = [o for o in opts if o["id"] == "mode"]
        elif method == "session/new" and omission == "mode_only":
            opts = [o for o in opts if o["id"] == "mode"]
        elif method == "session/new" and omission == "empty":
            opts = []
        elif method == "session/load" and omission == "load_replay":
            opts = [o for o in opts if o["id"] == "mode"]
        result = {"configOptions": opts}
        if method == "session/new" and omission == "empty":
            result["models"] = {"availableModels": [{"modelId": f"{m}-{l}"} for m in MODELS for l in LEVELS[m][0]]}
        if method == "session/new":
            result["sessionId"] = state["session"]
            save()
        send({"id": request_id, "result": result})
        if method == "session/new" and omission == "delayed":
            def _push_late():
                time.sleep(0.15)
                update("config_option_update", configOptions=config_options())
            threading.Thread(target=_push_late, daemon=True).start()
    elif method == "session/set_config_option":
        config_id, value = params["configId"], params["value"]
        if config_id == "model" and value not in MODELS:
            send({"id": request_id, "error": {"code": -32602, "message": f"Unknown model ID: {value}"}})
            return
        if config_id == "thought_level" and value not in LEVELS[state["config"].get("model", "gemini-4-neon")][0]:
            send({"id": request_id, "error": {"code": -32602, "message": f'Thinking level "{value}" is not offered'}})
            return
        state["config"][config_id] = value
        if config_id == "model":
            state["config"].pop("thought_level", None)  # A new model starts at its own default level.
        save()
        if config_id == "mode" and omission == "delayed":
            send({"id": request_id, "result": {"configOptions": [o for o in config_options() if o["id"] == "mode"]}})
        else:
            send({"id": request_id, "result": {"configOptions": config_options()}})
    elif method == "session/prompt":
        text = "".join(block.get("text", "") for block in params.get("prompt") or [])
        turn = state["turn"]
        if turn is not None:
            # agy folds a prompt sent during a turn into it: the earlier request ends at once.
            send({"id": turn["request"], "result": {"stopReason": "end_turn"}})
            turn["request"] = request_id
            turn["steered"].append(text)
            return
        turn = {"request": request_id, "prompt": text, "steered": [], "cancelled": False}
        state["turn"] = turn
        threading.Thread(target=run_turn, args=(turn,), daemon=True).start()
    elif method == "session/cancel":
        if state["turn"] is not None:
            state["turn"]["cancelled"] = True
    elif request_id is not None:
        send({"id": request_id, "error": {"code": -32601, "message": f"unknown method {method}"}})


def acp():
    for raw in sys.stdin:
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        handle(message)
    return 0


def main():
    command = sys.argv[1:2]
    if command == ["acp"]:
        return acp()
    if command == ["models"]:
        print("Fetching available models...")
        for model in MODELS:
            levels = LEVELS[model][0]
            for level in reversed(levels):
                print(f"{model}-{level}\t{model.title()} ({level.title()})")
            if not levels:
                print(f"{model}\tOrchestrator (Carbon)")
        return 0
    if sys.argv[1:3] == ["plugin", "list"]:
        print("Installed plugins:")
        state_word = os.environ.get("FAKE_AGY_MEM_PLUGIN")
        if state_word:
            print(f"- mem-v4 ({state_word}, 4.0.0)\n    Source:     local")
        print("- other (enabled, 1.0.0)")
        return 0
    print(f"fake agy: unsupported {sys.argv[1:]}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
