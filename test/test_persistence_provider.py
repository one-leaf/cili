"""persistence 提供者：快照组装、两种存储形态、进度节流。

原实现是 SessionRunner._snapshot / _save_progress / _finalize 的内部逻辑，
P1 第 5 步把「组装」与「落盘」搬进提供者，SessionRunner 方法保留为薄委托。
"""

import json
from types import SimpleNamespace

from core.runtime.providers import persistence


def _runner(tmp_path, *, with_session=False):
    """最小 runner 替身：只提供 snapshot 读取的字段。"""
    runner = SimpleNamespace(
        master_session_id="master-1",
        _session_id="sess-1",
        _exec_id="exec-1",
        _started_at=None,
        epoch=1,
        max_epochs=1,
        max_iterations=20,
        task="任务",
        messages=[],
        _tool_call_count=0,
        session_dir=tmp_path,
        session=None,
        model=SimpleNamespace(name="mock-model"),
        role="worker",
        _elapsed_seconds=lambda: 1.5,
        stats=lambda n: SimpleNamespace(to_dict=lambda: {"iterations": n}),
        context=SimpleNamespace(get_usage=lambda: {"input_tokens": 10}),
        get_usage=lambda: {"input_tokens": 10},
        _persist_exec_messages=lambda: None,
    )
    if with_session:
        runner.session = SimpleNamespace(
            metadata={},
            mark_dirty=lambda: None,
            save=lambda: None,
        )
    return runner


# ─── snapshot ───────────────────────────────────────────────────────


def test_snapshot_carries_status_and_phase(tmp_path):
    runner = _runner(tmp_path)
    data = persistence.snapshot(runner, 3, "running", phase="check", current_tool="bash")
    meta = data["metadata"]
    assert meta["status"] == "running"
    assert meta["phase"] == "check"
    assert meta["current_tool"] == "bash"


def test_snapshot_final_sets_ended_at(tmp_path):
    runner = _runner(tmp_path)
    assert persistence.snapshot(runner, 1, "running")["metadata"]["ended_at"] is None
    assert persistence.snapshot(runner, 1, "completed", final=True)["metadata"]["ended_at"]


def test_snapshot_exit_reason_is_separate_from_status(tmp_path):
    """handoff 场景：status=running，exit_reason=handoff。"""
    runner = _runner(tmp_path)
    meta = persistence.snapshot(
        runner, 5, "running", phase="handoff", exit_reason="handoff", final=True,
    )["metadata"]
    assert meta["status"] == "running"
    assert meta["exit_reason"] == "handoff"


def test_snapshot_gets_stats_and_usage(tmp_path):
    meta = persistence.snapshot(_runner(tmp_path), 7, "running")["metadata"]
    assert meta["stats"] == {"iterations": 7}
    assert meta["usage"] == {"input_tokens": 10}


# ─── write_snapshot：旧格式 ─────────────────────────────────────────


def test_write_snapshot_legacy_writes_index_json(tmp_path):
    runner = _runner(tmp_path)
    data = persistence.snapshot(runner, 1, "running", phase="check")
    persistence.write_snapshot(runner, data)

    written = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert written["metadata"]["phase"] == "check"
    assert "messages" not in written   # messages 拆到 epochs


# ─── write_snapshot：新格式 ─────────────────────────────────────────


def test_write_snapshot_updates_session_metadata(tmp_path):
    runner = _runner(tmp_path, with_session=True)
    saved = []
    runner.session.save = lambda: saved.append(True)
    data = persistence.snapshot(runner, 2, "completed", phase="done", summary="收尾", final=True)
    persistence.write_snapshot(runner, data, summary="收尾")

    assert runner.session.metadata["status"] == "completed"
    assert runner.session.metadata["task"] == "任务"
    assert runner.session.metadata["summary"] == "收尾"
    assert saved == [True]


def test_write_snapshot_new_format_does_not_write_index(tmp_path):
    runner = _runner(tmp_path, with_session=True)
    data = persistence.snapshot(runner, 1, "running", phase="running")
    persistence.write_snapshot(runner, data)
    assert not (tmp_path / "index.json").exists()


# ─── 节流 ───────────────────────────────────────────────────────────


def test_progress_emit_throttled():
    assert persistence.should_emit_progress(0.0, 0.1, force=False) is False
    assert persistence.should_emit_progress(0.0, 0.6, force=False) is True


def test_progress_emit_force_bypasses_throttle():
    assert persistence.should_emit_progress(0.0, 0.1, force=True) is True


# ─── 与 SessionRunner 的委托关系 ───────────────────────────────────


def test_session_runner_methods_delegate(tmp_path):
    """三个方法仍可在 SessionRunner 上调用（薄委托，测试 patch 点不变）。"""
    from core.session.session_runner import SessionRunner

    runner = _runner(tmp_path)
    # 直接借用 SessionRunner 的方法实现
    data = SessionRunner._snapshot(
        runner, 3, "running", phase="check",
    )
    assert data["metadata"]["phase"] == "check"
