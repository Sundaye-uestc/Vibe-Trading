"""A Web session can only list, consume or stop its own shell work."""

import json
import threading
import time
from unittest.mock import MagicMock

from src.agent.tool_loading import DeferredToolRegistry
from src.agent.tools import ToolRegistry
from src.tools import _filter_registry, background_tools
from src.tools.background_tools import (
    BackgroundManager,
    BackgroundRunTool,
    CancelBackgroundTool,
    CheckBackgroundTool,
    bind_session_background,
)


def registry(manager):
    source = ToolRegistry()
    for tool in (BackgroundRunTool, CancelBackgroundTool, CheckBackgroundTool):
        source.register(tool())
    bind_session_background(source, manager)
    return DeferredToolRegistry(source)


def test_foreign_tasks_and_notifications_are_invisible():
    owner, other = BackgroundManager(), BackgroundManager()
    a, b = registry(owner), registry(other)
    task_id = json.loads(a.execute("background_run", {"command": "echo private-result"}))["task_id"]
    deadline = time.monotonic() + 5
    while owner.active_tools() and time.monotonic() < deadline:
        time.sleep(.01)
    assert not owner.active_tools()
    assert "private-result" in a.execute("check_background", {"task_id": task_id})
    assert task_id not in b.execute("check_background", {})
    for tool in ("cancel_background", "check_background"):
        assert json.loads(b.execute(tool, {"task_id": task_id, "background": owner})) == {
            "status": "error", "error": f"Unknown task {task_id}"
        }
    assert b.background is other and b.background.drain_notifications() == []
    later = registry(owner)
    assert later.background.drain_notifications()[0]["result"] == "private-result"
    assert a.background.drain_notifications() == []


def test_unprivileged_binding_hides_shell_handles_without_changing_cli():
    host = BackgroundManager()
    source = registry(host)
    filtered = _filter_registry(source.source, ["check_background"], include_shell_tools=True)
    assert filtered.background is host
    assert filtered.get("check_background").background is host
    denied = registry(host)
    bind_session_background(denied, None)
    assert denied.background is None and denied.source.background is None
    for tool in ("background_run", "check_background", "cancel_background"):
        payload = json.loads(denied.execute(tool, {"background": host}))
        assert payload["status"] == "error" and "disabled" in payload["error"]
    assert source.background is host and source.get("check_background").background is host
    assert CheckBackgroundTool().background is background_tools.get_background_manager()


def test_stop_during_launch_only_reaps_owner_and_closes_for_shutdown(monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    process = MagicMock()
    process.communicate.return_value = ("", "")
    process.returncode = -9

    def delayed_start(command):
        entered.set()
        assert resume.wait(3)
        return process

    stopped = []
    monkeypatch.setattr(background_tools, "_start_process", delayed_start)
    monkeypatch.setattr(background_tools, "_force_stop_process_tree", stopped.append)
    manager = BackgroundManager()
    before = time.time()
    task_id = json.loads(manager.run("test-private-command"))["task_id"]
    try:
        assert entered.wait(2)
        task, = manager.active_tools()
        assert set(task) == {"task_id", "tool", "started_at", "status"}
        assert before <= task["started_at"] <= time.time()
        assert task["tool"] == "background_run" and task["status"] == "running"
        assert BackgroundManager().cancel_all() == 0
        assert manager.cancel_all() == 1
        assert manager.cancel_all() == 0
        assert manager.active_tools()[0]["status"] == "cancelling"
    finally:
        resume.set()
    assert manager.shutdown(timeout=2)
    assert stopped == [process]
    assert manager.active_tools() == []
    assert json.loads(manager.check(task_id))["status"] == "cancelled"
    assert json.loads(manager.run("test-private-command"))["status"] == "error"


def test_failed_worker_launch_does_not_leave_a_running_task(monkeypatch):
    import pytest

    manager = BackgroundManager()
    monkeypatch.setattr(threading.Thread, "start", MagicMock(side_effect=RuntimeError("no threads")))
    with pytest.raises(RuntimeError):
        manager.run("echo test")
    assert not manager.active_tools()


def test_shell_commands_and_notifications_are_scrubbed_before_display(monkeypatch):
    process = MagicMock()
    process.communicate.return_value = ('{"api_key":"private-result"}', "")
    process.returncode = 0
    monkeypatch.setattr(background_tools, "_start_process", lambda _: process)
    manager = BackgroundManager()
    started = manager.run("echo token=private-command")
    key = json.loads(started)["task_id"]
    deadline = time.monotonic() + 2
    while manager.active_tools() and time.monotonic() < deadline:
        time.sleep(.01)
    assert not manager.active_tools()
    notification, = manager.drain_notifications()
    exposed = started + manager.check() + manager.check(key) + json.dumps(notification)
    assert "private-command" not in exposed
    assert "private-result" not in exposed
    assert "[redacted]" in notification["result"]
