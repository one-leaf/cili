"""执行状态词表（core/exec_state.py）的契约测试。

词表是对外协议：前端、agent 工具、执行日志都按它判断「是否结束」。
取值集合一旦变化就属于协议变更，必须显式改这里的断言。
"""

import json

import pytest

from core.turn.exec_state import TERMINAL, ExecPhase, ExecStatus, is_terminal


def test_status_values_match_contract():
    """status 词表 == 设计文档 §12.1 声明的取值。"""
    assert {s.value for s in ExecStatus} == {
        "running", "completed", "failed", "error", "stopped", "timeout", "wrapup",
    }


def test_phase_values_match_contract():
    """phase 词表 == 设计文档 §12.1；handoff 不是 phase，initializing 从未写入。"""
    assert {p.value for p in ExecPhase} == {"running", "check", "finalizing", "done"}
    assert "handoff" not in {p.value for p in ExecPhase}
    assert "initializing" not in {p.value for p in ExecPhase}


def test_terminal_contains_wrapup_and_excludes_running():
    """wrapup 是终态（前端已如此认定）；running 不是。"""
    assert ExecStatus.WRAPUP in TERMINAL
    assert ExecStatus.RUNNING not in TERMINAL
    assert TERMINAL == set(ExecStatus) - {ExecStatus.RUNNING}


def test_status_is_str_subclass_for_json():
    """成员是 str 子类：落盘/下发后前端拿到的仍是普通字符串。"""
    assert isinstance(ExecStatus.COMPLETED, str)
    assert json.loads(json.dumps({"status": ExecStatus.COMPLETED}))["status"] == "completed"


@pytest.mark.parametrize("status", ["completed", "failed", "error", "stopped", "timeout", "wrapup"])
def test_is_terminal_accepts_plain_strings(status):
    """过渡期调用方仍传字符串，判定必须一致。"""
    assert is_terminal(status) is True


def test_is_terminal_rejects_unknown_and_running():
    """未知值按非终态处理：误判「已结束」比误判「还在跑」更危险。"""
    assert is_terminal("running") is False
    assert is_terminal("weird") is False
