from __future__ import annotations

import json
import os
import signal
import time

import pytest

from agy_subagent import api, fmt, store, worker


def start(prompt: str, **options):
    options.setdefault("memory_choice", "none")
    options.setdefault("linger", 60)
    return api.start(prompt, **options)


def test_start_returns_at_once_and_the_final_answer_is_pushed(agy):
    view = start("hello there", name="greeter")
    assert view["job"].startswith("ag-") and view["status"] in ("running", "idle")
    [event] = agy.pushes(view["job"])
    assert event["type"] == "turn_completed" and event["status"] == "completed"
    assert event["final"] == "echo: hello there"
    assert event["usage"]["total_tokens"] == 125 and event["usage"]["context_window"] == 1000000
    assert api.result("greeter")["final"] == "echo: hello there"
    record = store.Job(view["job"]).read()
    assert record["session"] and record["turns"] == 1


def test_session_carries_the_subagent_note_and_the_notify_server(agy):
    view = start("hi", instructions="Answer in French.")
    agy.settle(view["job"])
    [new] = agy.requests("session/new")
    appended = new["params"]["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert "You are a subagent" in appended and appended.rstrip().endswith("Answer in French.")
    assert "memory" not in appended.lower().split("notify_parent")[0].split("subagent")[-1]
    [server] = new["params"]["mcpServers"]
    assert server["name"] == "agy-subagent" and server["args"][-1] == view["job"]
    assert agy.requests("initialize")[0]["params"]["clientCapabilities"]["terminal"] is False


def test_notify_parent_pushes_before_the_turn_ends(agy):
    view = start("NOTIFY: found the bug in parser.py?")
    events = []
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not any(e["type"] == "turn_completed" for e in events):
        events += agy.pushes(view["job"])
    kinds = [e["type"] for e in events]
    assert kinds == ["notify", "turn_completed"]
    assert events[0]["message"] == "found the bug in parser.py?" and events[0]["kind"] == "question"
    assert agy.logged("mcp_tools") == [["notify_parent"]]
    assert "Delivered" in agy.logged("mcp_reply")[0]["content"][0]["text"]


def test_final_answer_is_the_last_message_after_the_tools(agy):
    view = start("TOOLS please")
    [event] = agy.pushes(view["job"])
    assert event["final"] == "echo: TOOLS please"
    kinds = [(e["type"], e.get("text") or e.get("title")) for e in api.events(view["job"])["events"]]
    assert ("message", "Let me look.") in kinds and ("tool", "list_dir /work") in kinds


def test_a_message_during_a_turn_joins_it(agy):
    view = start("SLOW work")
    agy.settle(view["job"], "running")
    time.sleep(0.3)
    sent = api.send(view["job"], "also check the tests")
    assert sent["delivery"] == "added to the running turn"
    [event] = agy.pushes(view["job"])
    assert event["final"] == "steered: also check the tests" and event["turn"] == 1
    agy.settle(view["job"])
    assert store.Job(view["job"]).read()["turns"] == 1
    assert len(agy.requests("session/prompt")) == 2


def test_queued_message_waits_for_the_running_turn(agy):
    view = start("SLOW work")
    agy.settle(view["job"], "running")
    time.sleep(0.3)
    assert api.send(view["job"], "next thing", queue=True)["delivery"] == "queued after the running turn"
    api.send(view["job"], "wrap up")
    finals = []
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and len(finals) < 2:
        finals += [e for e in agy.pushes(view["job"]) if e["type"] == "turn_completed"]
    assert [(e["turn"], e["final"]) for e in finals] == [(1, "steered: wrap up"), (2, "echo: next thing")]


def test_cancel_interrupts_the_turn_and_keeps_the_job(agy):
    view = start("SLOW work")
    agy.settle(view["job"], "running")
    time.sleep(0.3)
    api.cancel(view["job"])
    [event] = agy.pushes(view["job"])
    assert event["status"] == "interrupted"
    agy.settle(view["job"])
    api.send(view["job"], "again")
    assert agy.pushes(view["job"])[0]["final"] == "echo: again"


def test_approval_requests_are_declined_unless_the_parent_is_asked(agy):
    declined = start("APPROVAL")
    assert agy.pushes(declined["job"])[0]["final"] == 'approval outcome: {"optionId": "no", "outcome": "selected"}'
    asked = start("APPROVAL", approvals="ask")
    [request] = agy.pushes(asked["job"])
    assert request["type"] == "approval_request" and "rm -rf build" in request["summary"]
    api.answer(asked["job"], request["request"], "accept")
    assert agy.pushes(asked["job"])[0]["final"] == 'approval outcome: {"optionId": "yes", "outcome": "selected"}'


def test_model_and_effort_become_session_config(agy):
    view = start("hi", model="gemini-4-carbon", effort="low", mode="plan")
    agy.settle(view["job"])
    settings = [(r["params"]["configId"], r["params"]["value"]) for r in agy.requests("session/set_config_option")]
    assert settings == [("model", "gemini-4-carbon"), ("thought_level", "low"), ("mode", "plan")]
    assert api.status(view["job"])["effective"] == {"model": "gemini-4-carbon", "effort": "low", "mode": "plan"}
    combined = start("hi", model="claude-sonnet-5-5-max")
    agy.settle(combined["job"])
    assert api.status(combined["job"])["effective"]["effort"] == "max"


def test_the_mode_is_auto_unless_chosen(agy):
    view = start("hi")
    agy.settle(view["job"])
    assert ("mode", "auto") in [(r["params"]["configId"], r["params"]["value"]) for r in agy.requests("session/set_config_option")]
    assert api.status(view["job"])["effective"] == {"model": "gemini-4-neon", "effort": "high", "mode": "auto"}


def test_unknown_model_or_level_fails_the_start_with_the_choices(agy):
    with pytest.raises(api.ApiError, match="gemini-4-neon, gemini-4-carbon"):
        start("hi", model="gpt-9")
    with pytest.raises(api.ApiError, match="'xhigh' is not offered by agy for model gemini-4-carbon. Available: low, medium, high"):
        start("hi", model="gemini-4-carbon", effort="xhigh")
    view = start("hi", model="gemini-pro-orchestrator")  # A model without thinking levels.
    agy.settle(view["job"])
    assert api.status(view["job"])["effective"]["effort"] is None
    with pytest.raises(api.ApiError, match="offers no `thought_level` setting"):
        start("hi", model="gemini-pro-orchestrator", effort="high")


def test_transient_missing_model_config_option_recovers(agy, monkeypatch):
    # 1. `session/new` returns only `mode`; setting `mode` refreshes full configOptions.
    monkeypatch.setenv("FAKE_AGY_OMIT_MODEL_CONFIG", "mode_only")
    view = start("hi", model="gemini-4-carbon", effort="low", mode="plan")
    agy.settle(view["job"])
    assert api.status(view["job"])["effective"] == {"model": "gemini-4-carbon", "effort": "low", "mode": "plan"}

    # 2. `session/new` and `set_config_option(mode)` omit `model`, then async `config_option_update` arrives.
    monkeypatch.setenv("FAKE_AGY_OMIT_MODEL_CONFIG", "delayed")
    delayed = start("hi", model="gemini-4-neon", effort="xhigh")
    agy.settle(delayed["job"])
    assert api.status(delayed["job"])["effective"] == {"model": "gemini-4-neon", "effort": "xhigh", "mode": "auto"}

    # 3. `session/new` omits `configOptions` completely (no update arrives); falls back to set_config_option directly.
    monkeypatch.setenv("FAKE_AGY_OMIT_MODEL_CONFIG", "empty")
    direct = start("hi", model="claude-sonnet-5-5-max")
    agy.settle(direct["job"])
    assert api.status(direct["job"])["effective"] == {"model": "claude-sonnet-5-5", "effort": "max", "mode": "auto"}
    with pytest.raises(api.ApiError, match="Unknown model ID: gpt-9"):
        start("hi", model="gpt-9")


def test_a_loaded_session_takes_the_options_that_came_with_its_replay(agy, monkeypatch):
    view = start("first", model="gemini-4-carbon", effort="low", linger=0.5)
    agy.pushes(view["job"])
    agy.settle(view["job"], "detached")
    # agy cannot resume it, so the worker loads it: the replay brings the options, the answer only `mode`.
    monkeypatch.setenv("FAKE_AGY_OMIT_MODEL_CONFIG", "load_replay")
    api.send(view["job"], "second")
    [event] = agy.pushes(view["job"])
    assert event["final"] == "echo: second"
    assert len(agy.requests("session/load")) == 1
    configured = [r["params"]["configId"] for r in agy.requests("session/set_config_option")]
    assert configured[-3:] == ["model", "thought_level", "mode"]  # Not mode first, as when `model` is missing.
    assert api.status(view["job"])["effective"] == {"model": "gemini-4-carbon", "effort": "low", "mode": "auto"}


def test_discard_replay_keeps_config_option_updates_for_later():
    import queue
    w = worker.Worker.__new__(worker.Worker)
    w.options = {}

    class _FakeAcp:
        def __init__(self):
            self.incoming: queue.Queue = queue.Queue()

    w.acp = _FakeAcp()  # type: ignore[assignment]
    w.acp.incoming.put({"method": "session/update", "params": {"update": {"sessionUpdate": "user_message_chunk"}}})
    w.acp.incoming.put({"method": "session/update", "params": {"update": {
        "sessionUpdate": "config_option_update",
        "configOptions": [{"id": "model", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]}],
    }}})
    w.acp.incoming.put({"method": "session/request_permission", "id": 7, "params": {}})
    w.discard_replay()
    # The replay is gone; the config update waits, in order, for the session's own options to be set.
    assert w.options == {}
    w.drain_config_updates()
    assert w.options["model"]["currentValue"] == "gemini-4-neon"
    assert w.acp.incoming.get_nowait()["id"] == 7
    assert w.acp.incoming.empty()


def test_send_checks_settings_against_the_jobs_model(agy):
    view = start("first", model="gemini-4-carbon")
    agy.pushes(view["job"])
    agy.settle(view["job"])
    with pytest.raises(api.ApiError, match="'xhigh' is not offered for model gemini-4-carbon. Available: low, medium, high"):
        api.send(view["job"], "next", effort="xhigh")
    with pytest.raises(api.ApiError, match="model 'gpt-9' is not offered"):
        api.send(view["job"], "next", model="gpt-9")
    # Another model's levels are known once the worker has switched: a refusal there spares the job.
    api.send(view["job"], "next", model="gemini-4-neon", effort="max")
    [event] = agy.pushes(view["job"])
    assert event["type"] == "rejected" and "'max' is not offered by agy for model gemini-4-neon" in event["error"]
    api.send(view["job"], "switch", model="gemini-4-neon-xhigh")
    assert agy.pushes(view["job"])[0]["final"] == "echo: switch"
    assert api.status(view["job"])["effective"]["effort"] == "xhigh"


def test_idle_job_detaches_and_a_message_resumes_its_session(agy):
    view = start("first", linger=0.5)
    agy.pushes(view["job"])
    agy.settle(view["job"], "detached")
    session = store.Job(view["job"]).read()["session"]
    sent = api.send(view["job"], "second")
    assert "resumed" in sent["delivery"]
    [event] = agy.pushes(view["job"])
    assert event["final"] == "echo: second" and event["turn"] == 2
    [resume] = agy.requests("session/resume")
    assert resume["params"]["sessionId"] == session
    assert len(agy.requests("session/new")) == 1


def test_stop_ends_the_worker_and_leaves_the_session(agy):
    view = start("first")
    agy.pushes(view["job"])
    agy.settle(view["job"])
    assert api.stop(view["job"])["status"] == "stopped"
    api.send(view["job"], "later")
    assert agy.pushes(view["job"])[0]["final"] == "echo: later"


def test_compact_sends_the_compact_command(agy):
    view = start("first")
    agy.pushes(view["job"])
    agy.settle(view["job"])
    api.compact(view["job"])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not any(e["type"] == "compacted" for e in api.events(view["job"])["events"]):
        time.sleep(0.05)
    prompts = [r["params"]["prompt"][0]["text"] for r in agy.requests("session/prompt")]
    assert prompts == ["first", "/compact"]
    assert store.Job(view["job"]).read()["turns"] == 1


def prompts_sent(agy) -> list[str]:
    return [r["params"]["prompt"][0]["text"] for r in agy.requests("session/prompt")]


def next_turn(agy, job_id: str, prompt: str) -> dict:
    api.send(job_id, prompt)
    [event] = agy.pushes(job_id)
    agy.settle(job_id)
    return event


def test_compact_limit_compacts_before_the_next_turn_once_the_context_passes_it(agy):
    view = start("BIG first", compact_limit="10k")
    agy.pushes(view["job"])
    agy.settle(view["job"])
    # Past the limit (61200), but nothing is compacted until another turn is asked for.
    assert prompts_sent(agy) == ["BIG first"]
    assert "auto-compact at 10000 tokens" in fmt.job_text(api.status(view["job"]))
    assert next_turn(agy, view["job"], "second")["final"] == "echo: second"
    next_turn(agy, view["job"], "third")  # 3000 + 1200 after the compaction: under the limit.
    assert prompts_sent(agy) == ["BIG first", "/compact", "second", "third"]
    events = api.events(view["job"])["events"]
    [compacting] = [e for e in events if e["type"] == "compacting"]
    assert compacting["auto"] is True and compacting["context_tokens"] == 61200 and compacting["limit"] == 10000
    [compacted] = [e for e in events if e["type"] == "compacted"]  # Our own, not counted again as agy's.
    assert compacted["auto"] is True and compacted["status"] == "completed"
    record = store.Job(view["job"]).read()
    assert record["turns"] == 3 and record["live"]["compacts"] == 1


def test_compact_limit_compacts_at_most_once_between_two_turns(agy):
    view = start("first", compact_limit=1000)  # Even a compacted context (3000) stays past it.
    agy.pushes(view["job"])
    agy.settle(view["job"])
    next_turn(agy, view["job"], "second")
    assert prompts_sent(agy) == ["first", "/compact", "second"]


def test_compact_limit_below_a_thousand_tokens_is_refused(agy):
    with pytest.raises(api.ApiError, match="below 1000 tokens"):
        start("hi", compact_limit="0.5k")


def test_agy_compacting_by_itself_is_counted(agy):
    view = start("BIG first")
    agy.pushes(view["job"])
    agy.settle(view["job"])
    next_turn(agy, view["job"], "SHRINK now")
    [event] = [e for e in api.events(view["job"])["events"] if e["type"] == "compacted"]
    assert event["by"] == "agy" and event["before"] == 62400 and event["context_tokens"] == 15600
    assert store.Job(view["job"]).read()["live"]["compacts"] == 1


def test_without_auto_a_job_given_no_mode_runs_in_the_mode_agy_gives_it(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_NO_AUTO", "1")
    view = start("hello")
    [event] = agy.pushes(view["job"])
    assert event["type"] == "turn_completed" and event["status"] == "completed"
    assert [r for r in agy.requests("session/set_config_option") if r["params"]["configId"] == "mode"] == []
    assert api.status(view["job"])["effective"]["mode"] == "default"
    [warning] = [e for e in api.events(view["job"])["events"] if e["type"] == "warning"]
    assert "terminal sandbox" in warning["message"] and "default mode" in warning["message"]


def test_auto_asked_for_fails_where_agy_does_not_offer_it(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_NO_AUTO", "1")
    with pytest.raises(api.ApiError, match="'auto' is not offered by agy here: it needs agy's terminal sandbox"):
        start("hello", mode="auto")


def test_stop_ends_a_worker_whose_turn_ignores_the_cancel(agy):
    view = start("HANG")
    agy.settle(view["job"], "running")
    began = time.monotonic()
    assert api.stop(view["job"])["status"] == "stopped"
    assert time.monotonic() - began < 12
    assert not store.Job(view["job"]).worker_alive()


def test_agy_crash_is_pushed_as_a_failure(agy):
    view = start("CRASH")
    [event] = agy.pushes(view["job"])
    assert event["type"] == "failed" and "agy acp exited" in event["error"]
    assert api.status(view["job"])["status"] == "failed"


def test_killed_worker_is_reported_as_lost(agy):
    view = start("SLOW")
    agy.settle(view["job"], "running")
    pid = store.Job(view["job"]).read()["pid"]
    os.kill(pid, signal.SIGKILL)
    agy.settle(view["job"], "lost")


def test_bad_requests_are_refused_before_anything_starts(agy):
    for options, message in (
        ({"memory_choice": None}, "choose the subagent's memory"),
        ({"effort": "huge"}, "effort must be"),
        ({"mode": "yolo"}, "mode must be"),
        ({"approvals": "always"}, "approvals must be"),
        ({"cwd": "/nonexistent/dir"}, "not a directory"),
    ):
        with pytest.raises(api.ApiError, match=message):
            start("x", **options)
    with pytest.raises(api.ApiError, match="prompt is empty"):
        start("  ")
    assert store.all_jobs() == []


def test_models_are_listed_with_their_own_levels(agy):
    models = {m["model"]: m for m in api.models()["models"]}
    assert models["gemini-4-neon"]["efforts"] == ["low", "medium", "high", "xhigh"]
    assert models["claude-sonnet-5-5"]["efforts"] == ["low", "medium", "high", "max"]
    assert models["gemini-pro-orchestrator"] == {"model": "gemini-pro-orchestrator", "name": "Orchestrator (Carbon)",
                                                 "efforts": []}


@pytest.mark.parametrize("model, expected", [
    ("gemini-4-neon", ("gemini-4-neon", None)),
    ("gemini-4-neon-xhigh", ("gemini-4-neon", "xhigh")),
    ("gemini-4-neon-max", ("gemini-4-neon", "max")),
    ("unknown-low", ("unknown-low", None)),
])
def test_model_names_with_an_effort_are_split(model, expected):
    assert worker.split_model(model, ["gemini-4-neon"]) == expected


def test_jobs_are_listed_per_parent_and_adoption_replaces_a_placeholder(agy, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent-a")
    mine = start("a")
    placeholder = start("b", parent="mcp-123-abc")
    assert [v["job"] for v in api.list_jobs()["jobs"]] == [mine["job"]]
    api.adopt(placeholder["job"], "parent-a", "codex")
    assert sorted(v["job"] for v in api.list_jobs()["jobs"]) == sorted([mine["job"], placeholder["job"]])
    with pytest.raises(api.ApiError, match="already belongs"):
        api.adopt(mine["job"], "parent-b")


def test_the_parents_identity_is_not_passed_to_agy(agy, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent-a")
    view = start("hi")
    agy.settle(view["job"])
    assert agy.logged("env") == [{}]
    assert json.loads(json.dumps(api.status(view["job"])))["parent"] == "parent-a"


def test_a_name_unique_across_parents_still_resolves(agy, monkeypatch):
    solo = start("a", parent="p1", name="solo")
    start("b", parent="p1", name="dup")
    start("c", parent="p2", name="dup")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "p3")
    assert api.status("solo")["job"] == solo["job"]
    with pytest.raises(api.ApiError, match="several jobs are named dup"):
        api.status("dup")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "p2")
    assert api.status("dup")["parent"] == "p2"  # One's own job wins.
