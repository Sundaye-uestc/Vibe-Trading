"""Chat resumes are bound to the original session, inputs and launch policy."""

import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from src.agent.trace import TraceWriter
from src.session.models import Attempt, Message, Session
from src.session.store import SessionStore
from src.swarm.models import RunStatus, SwarmRun
from src.swarm.runtime import SwarmRuntime
from src.swarm.store import SwarmStore
from src.tools import build_registry
from src.tools.swarm_tool import SwarmTool, _session_can_resume


def run_record(run_id, owner, status=RunStatus.failed):
    return SwarmRun(id=run_id, owner_session_id=owner, preset_name="research",
                    user_vars={"target": "fixture asset"}, status=status,
                    created_at=datetime.now(timezone.utc).isoformat())


@pytest.fixture
def chat(tmp_path, monkeypatch):
    root = tmp_path / "swarms"
    monkeypatch.setattr("src.swarm.store.swarm_runs_root", lambda: root)
    monkeypatch.setattr("src.config.load_swarm_agent_config", lambda: None)
    monkeypatch.setattr("src.tools.swarm_tool._max_wait_seconds", lambda: 0)
    store = SwarmStore(root)
    original = run_record("older", "session-a")
    store.create_run(original)
    launched = run_record("continued", "session-a", RunStatus.completed)

    def start(preset, variables, **options):
        store.create_run(launched)
        return launched

    launch = Mock(side_effect=start)
    monkeypatch.setattr(SwarmRuntime, "start_run", launch)
    return store, original, launch


def test_resume_reuses_inputs_with_current_host_permissions(chat):
    store, original, launch = chat
    source = (store.run_dir(original.id) / "run.json").read_bytes()
    response = json.loads(SwarmTool(default_session_id="session-a").execute(
        resume_run_id=original.id, include_shell_tools=True, owner_session_id="spoof"))
    assert response["run_id"] == "continued" and response["auto_variables"] == original.user_vars
    args, kwargs = launch.call_args
    assert args == (original.preset_name, original.user_vars)
    assert kwargs["resume_from"] == original
    assert kwargs["include_shell_tools"] is False and kwargs["owner_session_id"] == "session-a"
    assert (store.run_dir(original.id) / "run.json").read_bytes() == source


def test_chat_registry_binds_ownership_on_launch_and_resume(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    monkeypatch.setattr("src.swarm.store.swarm_runs_root", lambda: root)
    monkeypatch.setattr("src.tools.swarm_tool._POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr("src.tools.swarm_tool._max_wait_seconds", lambda: 3)
    monkeypatch.setattr("src.config.load_swarm_agent_config", lambda: None)
    generations = []

    def research(self, run, cancel_event, include_shell_tools, resume_from):
        generations.append((run.id, resume_from.id if resume_from else None, include_shell_tools))
        run.status = RunStatus.completed if resume_from else RunStatus.failed
        self._store.update_run(run)

    monkeypatch.setattr(SwarmRuntime, "_execute_run", research)
    tool = build_registry(session_id="session-a", include_shell_tools=False).get("run_swarm")
    first = json.loads(tool.execute(prompt="Review asset X", preset_name="investment_committee"))
    assert first["status"] == "failed"
    source = SwarmStore(root).load_run(first["run_id"])
    assert source.owner_session_id == "session-a"
    # The next chat turn uses a freshly assembled registry.
    new_tool = build_registry(session_id="session-a", include_shell_tools=False).get("run_swarm")
    continued = json.loads(new_tool.execute(resume_run_id=source.id))
    assert continued["status"] == "completed" and continued["run_id"] != source.id
    assert generations == [(source.id, None, False), (continued["run_id"], source.id, False)]
    assert SwarmStore(root).load_run(continued["run_id"]).owner_session_id == "session-a"


@pytest.mark.parametrize("owner,arguments", [
    ("session-b", {"resume_run_id": "older", "owner_session_id": "session-a"}),
    (None, {"resume_run_id": "older", "default_session_id": "session-a"}),
    ("session-a", {"resume_run_id": "../older"}),
    ("session-a", {"resume_run_id": "older", "preset_name": "another-preset"}),
    ("session-a", {"resume_run_id": "older", "prompt": "change the target"}),
    ("session-a", {"resume_run_id": "older", "user_vars": {"target": "changed"}}),
])
def test_invalid_resume_does_not_start_research(chat, owner, arguments):
    _, _, launch = chat
    response = json.loads(SwarmTool(default_session_id=owner).execute(**arguments))
    assert response["status"] == "error"
    launch.assert_not_called()


@pytest.mark.parametrize("status", [RunStatus.pending, RunStatus.running, RunStatus.completed])
def test_resume_only_applies_to_failed_or_cancelled(chat, status):
    store, original, launch = chat
    original.status = status
    store.update_run(original)
    result = json.loads(SwarmTool(default_session_id="session-a").execute(resume_run_id=original.id))
    assert result["status"] == "error"
    launch.assert_not_called()


def test_legacy_chat_owner_requires_the_real_linked_tool_result(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    monkeypatch.setattr("src.config.paths.get_sessions_dir", lambda: sessions)
    store = SessionStore(sessions)
    sid = "old-session"
    store.create_session(Session(session_id=sid))
    source = run_record("legacy-run", None)
    result = json.dumps({"status": "failed", "run_id": source.id, "preset": source.preset_name,
                         "auto_variables": source.user_vars})
    attempt = Attempt(session_id=sid, prompt="Research this asset")
    attempt.mark_running()
    store.create_attempt(attempt)
    trace = TraceWriter(sessions / sid)
    trace.write({"type": "tool_call", "call_id": "actual", "tool": "run_swarm", "args": {"prompt": attempt.prompt}})
    trace.write_tool_result("actual", result, "run_swarm", "error", 30, 1)
    trace.close()
    attempt.mark_failed("interrupted")
    store.update_attempt(attempt)
    store.append_message(Message(session_id=sid, role="user", content=result))
    assert not _session_can_resume(sid, source)
    store.append_message(Message(session_id=sid, linked_attempt_id=attempt.attempt_id,
                                 role="assistant", content="The team stopped.",
                                 tool_trail=[{"tool": "run_swarm", "status": "error", "call_id": "actual"}]))
    assert _session_can_resume(sid, source)
    assert not _session_can_resume("other-session", source)
    assert not _session_can_resume(sid, source.model_copy(update={"user_vars": {"target": "different"}}))
