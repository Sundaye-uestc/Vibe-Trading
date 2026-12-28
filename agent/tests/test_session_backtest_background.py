"""Detached backtests use immutable tool inputs and isolated output paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.core.runner import Runner, RunResult
from src.session.background import SessionBackground, TurnBackground
from src.session.store import SessionStore
from src.tools.backtest_tool import BacktestTool


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("VIBE_TRADING_HOME", raising=False)
    monkeypatch.setenv("VIBE_TRADING_DATA_CACHE", "0")
    root = tmp_path / ".vibe-trading" / "runs" / "main"
    (root / "code").mkdir(parents=True)
    (root / "config.json").write_text(json.dumps({
        "codes": ["local:600000.SH"], "source": "local", "benchmark": None,
        "start_date": "2026-01-05", "end_date": "2026-01-08", "interval": "1D",
    }))
    (root / "code" / "signal_engine.py").write_text(
        "class SignalEngine:\n"
        "    def generate(self, data_map):\n"
        "        return {code: frame.close * 0 for code, frame in data_map.items()}\n"
    )
    return root


def _host():
    return SimpleNamespace(delay=1, backtest=lambda source, execute: execute(threading.Event()))


def _tool(host):
    tool = BacktestTool()
    tool.turn_background = host
    return tool


def test_only_trusted_host_can_schedule_work(workspace, monkeypatch):
    direct = Mock(return_value="synchronous")
    monkeypatch.setattr("src.tools.backtest_tool.run_backtest", direct)
    fake = Mock()
    for host in (None, SimpleNamespace(delay=0)):
        tool = _tool(host)
        assert tool.execute(run_dir=str(workspace), turn_background=fake, cancel_event=None) == "synchronous"
    fake.backtest.assert_not_called()
    assert direct.call_count == 2
    direct.assert_called_with(str(workspace))


def test_snapshot_preserves_inputs_and_consumes_only_its_own_artifacts(workspace, monkeypatch):
    old_config = (workspace / "config.json").read_bytes()
    old_code = (workspace / "code" / "signal_engine.py").read_bytes()
    (workspace / "private.txt").write_text("unrelated")
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "metrics.csv").write_text("stale")
    digest = []

    def defer(source, execute):
        assert Path(source) == workspace
        digest.append(execute.input_digest)
        (workspace / "config.json").write_text('{"source":"local", "changed":true}')
        (workspace / "code" / "signal_engine.py").write_text("new code")
        return execute(threading.Event())

    def simulate(self, entry, path, **kw):
        assert path != workspace and path.parent == workspace.parent
        assert (path / "config.json").read_bytes() == old_config
        assert (path / "code" / "signal_engine.py").read_bytes() == old_code
        assert not (path / "private.txt").exists()
        metrics = path / "artifacts" / "metrics.csv"
        assert not metrics.exists()
        metrics.write_text("fresh")
        assert isinstance(kw["cancel_event"], threading.Event)
        return RunResult(True, 0, "", "", {"metrics": metrics})

    monkeypatch.setattr(Runner, "execute", simulate)
    tool = _tool(SimpleNamespace(delay=1, backtest=defer))
    result = json.loads(tool.execute(run_dir=str(workspace)))
    assert result["status"] == "ok"
    output = Path(result["run_dir"])
    assert Path(result["artifacts"]["metrics"]).read_text() == "fresh"
    assert (workspace / "artifacts" / "metrics.csv").read_text() == "stale"
    assert json.loads((output / "state.json").read_text())["status"] == "success"

    def skip(source, execute):
        assert digest[0] != execute.input_digest
        return "already-running"

    tool.turn_background.backtest = skip
    assert tool.execute(run_dir=str(workspace)) == "already-running"
    assert set(workspace.parent.iterdir()) == {workspace, output}


@pytest.mark.parametrize("relative", ["config.json", "code/signal_engine.py", "code"])
def test_linked_inputs_are_refused_before_detaching(workspace, tmp_path, relative):
    source = workspace / relative
    moved = tmp_path / "other"
    source.rename(moved)
    source.symlink_to(moved, target_is_directory=moved.is_dir())
    host = SimpleNamespace(delay=1, backtest=Mock())
    result = json.loads(_tool(host).execute(run_dir=str(workspace)))
    assert result["status"] == "error"
    host.backtest.assert_not_called()


def test_background_deduplicates_only_matching_source_and_snapshot(workspace, tmp_path, monkeypatch):
    box = SessionBackground(SessionStore(tmp_path / "sessions"), "session", lambda: None)
    steering = threading.Event()
    steering.set()
    host = TurnBackground(box, "turn", threading.Event(), steering)
    host.delay, host.limit = 30, 4
    release = threading.Event()
    entered = threading.Event()
    cancelled = threading.Event()

    def simulate(self, entry, path, *, cancel_event, **kwargs):
        entered.set()
        while not release.wait(.01):
            if cancel_event.is_set():
                cancelled.set()
                return RunResult(False, -1, "", "", {})
        return RunResult(True, 0, "", "", {})

    monkeypatch.setattr(Runner, "execute", simulate)
    tool = _tool(host)
    try:
        a = json.loads(tool.execute(run_dir=str(workspace)))
        assert entered.wait(2)
        b = json.loads(tool.execute(run_dir=str(workspace)))
        assert a == b and a["status"] == "background"
        (workspace / "code" / "signal_engine.py").write_text("edited")
        c = json.loads(tool.execute(run_dir=str(workspace)))
        assert c["task_id"] != a["task_id"]
        assert box.forget([a["task_id"]]) == 1
        assert cancelled.wait(2)
    finally:
        release.set()
    deadline = time.monotonic() + 3
    while not box.completed() and time.monotonic() < deadline:
        time.sleep(.01)
    item, = box.completed()
    assert item["task_id"] == c["task_id"] and item["status"] == "ready"
    assert Path(json.loads(item["result"])["run_dir"]).parent == workspace.parent


def test_real_offline_backtest_writes_report_in_its_own_run(workspace, tmp_path):
    path = tmp_path / "prices.csv"
    path.write_text("date,open,high,low,close,volume\n" + "".join(
        f"2026-01-{day:02d},10,11,9,10.1,100000\n" for day in range(5, 9)
    ))
    bridge = tmp_path / ".vibe-trading" / "data-bridge"
    bridge.mkdir()
    (bridge / "config.yaml").write_text(json.dumps({"sources": [
        {"symbol": "600000.SH", "type": "csv", "path": str(path)}
    ]}))
    result = json.loads(_tool(_host()).execute(run_dir=str(workspace)))
    assert result["status"] == "ok", result
    assert result["exit_code"] == 0
    output = Path(result["run_dir"])
    assert output != workspace
    assert (output / "run_card.json").is_file()
    assert (output / "artifacts" / "metrics.csv").is_file()
    assert not (workspace / "artifacts").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX child process group")
@pytest.mark.parametrize("abort", ["cancel", "timeout"])
def test_cancellable_runner_reaps_the_subprocess_tree(tmp_path, monkeypatch, abort):
    entry = tmp_path / "test.py"
    child = tmp_path / "child.py"
    marker = tmp_path / "started"
    escaped = tmp_path / "escaped"
    child.write_text(
        "from pathlib import Path\nimport time\n"
        f"Path({str(marker)!r}).touch()\n"
        "time.sleep(2)\n"
        f"Path({str(escaped)!r}).touch()\n"
    )
    entry.write_text("import subprocess, sys, time\n"
                     f"subprocess.Popen([sys.executable, {str(child)!r}])\n"
                     "time.sleep(30)\n")
    monkeypatch.setattr(Runner, "_pick_python_interpreter", lambda self: sys.executable)
    stop = threading.Event()
    runner = Runner(timeout=10 if abort == "cancel" else 1)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(runner.execute, entry, tmp_path, cancel_event=stop)
        try:
            deadline = time.monotonic() + 4
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert marker.exists()
            if abort == "cancel":
                stop.set()
                assert not future.result(timeout=4).success
            else:
                with pytest.raises(subprocess.TimeoutExpired):
                    future.result(timeout=4)
        finally:
            stop.set()
    time.sleep(2.05)
    assert not escaped.exists()
