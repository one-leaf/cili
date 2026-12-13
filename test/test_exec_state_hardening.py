# -*- coding: utf-8 -*-
"""P3.5 执行状态加固：词表同源、is_terminal、_finalize 入参校验。

这一部分零行为变化——只把「后端词表与前端不一致」「任意字符串都能进
_finalize」两处的加固接上，为后续回合结论显式化铺路。
"""

from __future__ import annotations

import pytest

from core.turn.exec_state import TERMINAL, ExecStatus, is_terminal
from core.session.session_runner import TERMINAL_STATUSES

# ─── 词表同源 ───────────────────────────────────────────────────────


def test_session_runner_terminal_statuses_match_exec_state():
    """session_runner 的字符串词表必须与 exec_state 的枚举完全一致。

    回归：此前这里漏了 wrapup，后端与前端 TERMINAL_STATUSES 不同步。
    """
    assert TERMINAL_STATUSES == frozenset(e.value for e in TERMINAL)


def test_wrapup_is_terminal():
    assert ExecStatus.WRAPUP in TERMINAL
    assert is_terminal("wrapup") is True
    assert "wrapup" in TERMINAL_STATUSES


def test_running_and_handoff_are_not_terminal():
    assert is_terminal("running") is False
    assert is_terminal("handoff") is False   # 未终结、等续任，不是生命周期状态
    assert "running" not in TERMINAL_STATUSES


def test_unknown_status_is_not_terminal():
    """未知值按非终态处理：执行中未知更安全的解读是「还在跑」。"""
    assert is_terminal("nonsense") is False


# ─── SessionRunner.is_terminal ─────────────────────────────────────

def _runner_stub(finalized, status=""):
    from types import SimpleNamespace

    from core.session.session_runner import SessionRunner

    stub = SimpleNamespace(_finalized=finalized, _final_status=status)
    return stub, SessionRunner.is_terminal


def test_is_terminal_false_before_finalize():
    stub, method = _runner_stub(False, "")
    assert method(stub) is False


def test_is_terminal_true_for_terminal_status():
    stub, method = _runner_stub(True, "completed")
    assert method(stub) is True
    stub2, _ = _runner_stub(True, "wrapup")
    assert method(stub2) is True


def test_is_terminal_false_for_handoff():
    """handoff 落盘后 _finalized=True，但它不是终态。"""
    stub, method = _runner_stub(True, "handoff")
    assert method(stub) is False


# ─── _finalize 入参校验 ─────────────────────────────────────────────

def test_finalize_rejects_unknown_status(tmp_path):
    from core.session.session_runner import SessionRunner

    stub = _stub_for_finalize(tmp_path, "_finalized", "_final_status")
    with pytest.raises(ValueError, match="未知 status"):
        SessionRunner._finalize(stub, "boom", "x", 1)


def test_finalize_rejects_handoff(tmp_path):
    """handoff 曾是非终态例外；续任机制移除后它不再是合法 status。"""
    from core.session.session_runner import SessionRunner

    stub = _stub_for_finalize(tmp_path, "_finalized", "_final_status")
    with pytest.raises(ValueError, match="未知 status"):
        SessionRunner._finalize(stub, "handoff", "x", 1)
    assert stub._finalized is False


def _stub_for_finalize(tmp_path, *attrs):
    """_finalize 需要的最小字段；true runner 由 test_agent_status_phase 覆盖。"""
    from types import SimpleNamespace

    stub = SimpleNamespace(
        _finalized=False, _final_status=None,
        session_dir=tmp_path, role="worker", session=None,
        _session_id="s1", _exec_id="e1", _started_at=None, epoch=1,
        max_epochs=1, max_iterations=10, task="t", messages=[],
        model=SimpleNamespace(name="m"), _tool_call_count=0,
        _elapsed_seconds=lambda: 0.0,
        stats=lambda n: SimpleNamespace(to_dict=lambda: {}),
        context=SimpleNamespace(get_usage=lambda: {}),
        _persist_exec_messages=lambda: None,
    )
    return stub
