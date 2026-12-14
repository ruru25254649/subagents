from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY))

from agy_subagent import api as agy_api, store as agy_store  # noqa: E402
from codex_subagent import api, store  # noqa: E402


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """An isolated machine: its own home with two Codex homes, a fake Codex, an empty job store."""
    home = tmp_path / "home"
    for name in (".codex", ".codex-ABC"):
        (home / name).mkdir(parents=True)
        (home / name / "auth.json").write_text("{}")
    workdir = tmp_path / "work"
    workdir.mkdir()
    log = tmp_path / "codex-requests.jsonl"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_SUBAGENT_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_SUBAGENT_SETTLE", "0.2")  # tests that settle set their own
    monkeypatch.setenv("CODEX_SUBAGENT_CODEX_BIN", str(REPOSITORY / "tests" / "fake_codex.py"))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_THREADS", str(tmp_path / "threads"))
    monkeypatch.setenv("CODEX_SUBAGENT_MEM_BIN", str(REPOSITORY / "tests" / "fake_mem.py"))
    monkeypatch.setenv("FAKE_MEM_PROFILES", "code-review,ops")
    monkeypatch.setenv("FAKE_MEM_LOG", str(tmp_path / "mem-calls.jsonl"))
    for name in ("CODEX_HOME", "CODEX_SUBAGENT_PARENT", "CODEX_SUBAGENT_HOST", "CLAUDE_CODE_SESSION_ID",
                 "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "XDG_STATE_HOME", "FAKE_CODEX_REPORT_HOME",
                 "FAKE_CODEX_USER_INSTRUCTIONS", "FAKE_CODEX_MEM_HOOKS", "FAKE_CODEX_MEM_INJECT"):
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith(("MEM_", "MEMORY_")):
            monkeypatch.delenv(name)
    monkeypatch.chdir(workdir)

    class Machine:
        home_dir = home
        cwd = workdir

        @staticmethod
        def requests(method: str | None = None) -> list[dict]:
            if not log.exists():
                return []
            entries = [json.loads(line) for line in log.read_text().splitlines()]
            return [entry for entry in entries if "method" in entry and (method is None or entry["method"] == method)]

        @staticmethod
        def settle(job_id: str, status: str = "idle", seconds: float = 15) -> dict:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                view = api.status(job_id)
                if view["status"] == status:
                    return view
                time.sleep(0.05)
            raise AssertionError(f"{job_id} is {api.status(job_id)['status']}, expected {status}")

    yield Machine
    for job in store.all_jobs():
        if job.worker_alive():
            job.enqueue("stop")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and any(job.worker_alive() for job in store.all_jobs()):
        time.sleep(0.05)


# -- agy-subagent ------------------------------------------------------------------------------

AGY_CLEARED = (
    "AGY_SUBAGENT_PARENT", "AGY_SUBAGENT_HOST", "AGY_SUBAGENT_MEM_PLUGIN_CHECK", "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "XDG_STATE_HOME", "FAKE_AGY_NO_INJECT", "FAKE_AGY_NO_AUTO",
    "MEM_API_VERSION", "MEM_CLIENT", "MEM_GENERATION_ID", "MEM_MODE", "MEM_PROFILE", "MEM_SESSION_ID",
    "MEM_SNAPSHOT", "MEM_STATE_DIR", "MEM_WORKSPACE", "MEM_AGY_HOOKS", "MEM_OWNER_PID", "MEM_LAUNCH_NONCE",
    "MEM_EXPLICIT_PROFILE", "MEMORY_FRAMEWORK_ROOT", "MEMORY_AGY_HOOKS",
)


@pytest.fixture
def agy(tmp_path, monkeypatch):
    """An isolated machine: its own home, a fake agy and a fake `mem`, an empty job store."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)  # Also used next to the `codex` fixture, for parents with both kinds.
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    log = tmp_path / "agy-requests.jsonl"
    mem_log = tmp_path / "mem-calls.jsonl"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_SUBAGENT_STATE", str(tmp_path / "agy-state"))
    monkeypatch.setenv("AGY_SUBAGENT_SETTLE", "0.2")  # tests that settle set their own
    monkeypatch.setenv("AGY_SUBAGENT_AGY_BIN", str(REPOSITORY / "tests" / "fake_agy.py"))
    monkeypatch.setenv("AGY_SUBAGENT_MEM_BIN", str(REPOSITORY / "tests" / "fake_mem.py"))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.setenv("FAKE_AGY_SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.setenv("FAKE_AGY_MEM_PLUGIN", "enabled")
    monkeypatch.setenv("FAKE_MEM_LOG", str(mem_log))
    monkeypatch.setenv("FAKE_MEM_PROFILES", "default,review")
    for name in AGY_CLEARED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(workdir)

    class Machine:
        home_dir = home
        cwd = workdir

        @staticmethod
        def entries() -> list[dict]:
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text().splitlines()]

        @classmethod
        def requests(cls, method: str | None = None) -> list[dict]:
            return [e for e in cls.entries() if "method" in e and (method is None or e["method"] == method)]

        @classmethod
        def logged(cls, key: str) -> list:
            return [e[key] for e in cls.entries() if key in e]

        @staticmethod
        def mem_calls() -> list[list[str]]:
            if not mem_log.exists():
                return []
            return [json.loads(line)["argv"] for line in mem_log.read_text().splitlines()]

        @staticmethod
        def settle(job_id: str, status: str = "idle", seconds: float = 15) -> dict:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                view = agy_api.status(job_id)
                if view["status"] == status:
                    return view
                time.sleep(0.05)
            raise AssertionError(f"{job_id} is {agy_api.status(job_id)['status']}, expected {status}")

        @staticmethod
        def pushes(job_id: str, seconds: float = 15) -> list[dict]:
            value = agy_api.wait(job_id, timeout=seconds)
            return [push["event"] for push in value["pushes"]]

    yield Machine
    for job in agy_store.all_jobs():
        if job.worker_alive():
            job.enqueue("stop")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and any(job.worker_alive() for job in agy_store.all_jobs()):
        time.sleep(0.05)
