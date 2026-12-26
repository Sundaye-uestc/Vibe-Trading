"""Checkpoints are bound to their run, scrub secrets, and restore valid tool messages."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from src.swarm import checkpoint


INITIAL = [{"role": "system", "content": "research"}, {"role": "user", "content": "study"}]


def tool_call(call_id="id", name="read_file", args=None):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}


def assistant(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def result(call_id="id", name="read_file", content="data"):
    return {"role": "tool", "name": name, "tool_call_id": call_id, "content": content}


def save(root, tail=(), *, last=""):
    checkpoint.save(root, "task", key="key", messages=[*INITIAL, *tail],
                    last_content=last, data_tool_calls=1, loaded_tools=["read_file"])


@pytest.mark.parametrize("malformed", [
    [{"role": ["system"], "content": "x"}],
    [assistant({"id": [], "function": {"name": "post"}})],
    [assistant({"id": "x", "function": None})],
    [assistant(tool_call(name=None))],
    [assistant({"id": "x", "function": {"name": "read_file", "arguments": "[invalid"}})],
    [assistant(tool_call(), tool_call())],
    [result("orphan")],
    [assistant(tool_call()), result("id", name="different_tool")],
    [assistant(tool_call()), result(), result()],
    [assistant(tool_call()), {"role": "user", "content": "missing response"}],
    [assistant(tool_call()), {"role": "tool", "tool_call_id": "id", "content": {}}],
    [dict(assistant(tool_call()), additional_kwargs={"tool_calls": [tool_call(name="different")]})],
])
def test_malformed_history_is_rejected_without_dispatch(tmp_path, malformed):
    save(tmp_path)
    p = checkpoint.path_for(tmp_path, "task")
    data = json.loads(p.read_text())
    data["messages"].extend(malformed)
    p.write_text(json.dumps(data))
    assert checkpoint.restore(tmp_path, "task", "key", INITIAL[0]) is None


def test_unknown_batch_tail_preserves_known_receipts(tmp_path):
    save(tmp_path, [assistant(tool_call("one"), tool_call("two")), result("one")])
    messages, _, count, _ = checkpoint.restore(tmp_path, "task", "key", INITIAL[0])
    receipts = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in receipts] == ["one", "two"]
    assert receipts[0]["content"] == "data"
    assert json.loads(receipts[1]["content"])["error_code"] == "interrupted_tool_result"
    assert count == 1


def test_transfer_rehomes_structured_paths_and_binds_destination(tmp_path):
    old, new = tmp_path / "run-a", tmp_path / "run-b"
    old.mkdir()
    new.mkdir()
    path = str(old / "artifacts" / "analyst" / "report.md")
    outside = str(old.parent / "other-run" / "artifacts" / "other.txt")
    receipt = json.dumps({"_result_file": {"path": path}, "compare": outside})
    save(old, [assistant(tool_call(args={"path": path})), result(content=receipt)])
    assert checkpoint.transfer(old, new, "task")
    saved = json.loads(checkpoint.path_for(new, "task").read_text())
    assert saved["run_dir"] == str(new.resolve())
    messages, *_ = checkpoint.restore(new, "task", "key", INITIAL[0])
    expected = str(new / "artifacts" / "analyst" / "report.md")
    assert json.loads(messages[2]["tool_calls"][0]["function"]["arguments"])["path"] == expected
    assert json.loads(messages[3]["content"]) == {"_result_file": {"path": expected}, "compare": outside}
    # An out-of-band copy never establishes which run owned the source.
    checkpoint.path_for(new, "task").write_bytes(checkpoint.path_for(old, "task").read_bytes())
    assert checkpoint.restore(new, "task", "key", INITIAL[0]) is None


def test_rehome_handles_escaped_windows_receipts_and_compaction_markers():
    old, new = r"C:\runs\before", r"C:\runs\after"
    raw = old + r"\artifacts\researcher\result.json"
    receipt = json.dumps({"_result_file": {"path": raw, "parts_dir": old + r"\artifacts\parts"}})
    content = json.loads(checkpoint._rehome(receipt, old, new))
    assert content["_result_file"] == {"path": new + r"\artifacts\researcher\result.json", "parts_dir": new + r"\artifacts\parts"}
    prefix = "[Worker context result saved: "
    marker = prefix + json.dumps([raw]) + "] read the parts"
    assert checkpoint._rehome(marker, old, new) == prefix + json.dumps([new + r"\artifacts\researcher\result.json"]) + "] read the parts"
    for untouched in [old + r"2\artifacts\wrong", old + r"\artifacts\..\run.json", old + r"\run.json", "compared with " + raw]:
        assert checkpoint._rehome(untouched, old, new) == untouched


def test_checkpoint_scrubs_structured_credentials_and_keeps_original_history(tmp_path):
    marker = "fixture-private-account-detail"
    c = tool_call(args={"client_secret": marker, "path": "market.csv"})
    a = assistant(c)
    a["additional_kwargs"] = {"tool_calls": copy.deepcopy([c])}
    receipt = result(content=json.dumps({"access_token": marker, "close": 43.5}))
    save(tmp_path, [a, receipt], last=json.dumps({"password": marker, "text": "draft"}))
    stored = checkpoint.path_for(tmp_path, "task").read_text()
    assert marker not in stored and marker in c["function"]["arguments"]
    messages, *_ = checkpoint.restore(tmp_path, "task", "key", INITIAL[0])
    assert json.loads(messages[2]["tool_calls"][0]["function"]["arguments"])["path"] == "market.csv"
    assert json.loads(messages[3]["content"])["close"] == 43.5


def test_cleanup_failure_cannot_crash_worker(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise PermissionError("simulated write failure")
    with monkeypatch.context() as m:
        m.setattr(checkpoint.os, "replace", fail)
        m.setattr(Path, "unlink", fail)
        save(tmp_path)
    assert not checkpoint.exists(tmp_path, "task")


@pytest.mark.parametrize("link_kind", ["run", "checkpoint-dir", "checkpoint-file"])
def test_symlink_does_not_authorize_checkpoint_read_or_write(tmp_path, link_kind):
    other = tmp_path / "other"
    other.mkdir()
    save(other, last="original")
    target = checkpoint.path_for(other, "task")
    data = target.read_bytes()
    run = tmp_path / "run"
    if link_kind == "run":
        run.symlink_to(other, target_is_directory=True)
    else:
        run.mkdir()
        if link_kind == "checkpoint-dir":
            (run / "checkpoints").symlink_to(target.parent, target_is_directory=True)
        else:
            (run / "checkpoints").mkdir()
            checkpoint.path_for(run, "task").symlink_to(target)
    assert not checkpoint.exists(run, "task")
    assert not checkpoint.transfer(other, run, "task")
    save(run, last="changed")
    assert target.read_bytes() == data
