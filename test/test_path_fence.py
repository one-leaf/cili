"""PathFence 适配器与 ToolGate 入口同结论（T5.2）。

对照测试：同一输入下，``PathFence``（fs 原语用）与 ``ToolGate.write_intent``
（工具入口）必须都放行或都拒绝，拒绝文案逐字相同。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.fs_utils import PathDenied, atomic_write_text
from core.security.permission_state import PermissionStore
from core.security.tool_gate import PathFence, ToolGate


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return ws, outside


def _gate(ws: Path) -> ToolGate:
    return ToolGate(tool="write", cwd=str(ws))


def _both(ws: Path, target: Path):
    """返回 (工具内门禁结果, fence 入口结果)。"""
    gate = _gate(ws)
    _, direct = gate.write_intent(str(target), "write", resolved=str(target.resolve()))
    _, fence_result = PathFence(gate, action="write").write_intent(
        str(target), "write", resolved=str(target.resolve()))
    return direct, fence_result


class TestWriteFenceParity:
    def test_inside_allowed(self, workspace):
        ws, _ = workspace
        direct, fence = _both(ws, ws / "a.txt")
        assert direct is None and fence is None

    def test_outside_without_channel_denied(self, workspace):
        ws, outside = workspace
        direct, fence = _both(ws, outside / "b.txt")
        assert direct is not None and direct.is_error
        assert fence is not None and fence.is_error
        assert fence.output == direct.output   # 文案逐字一致

    def test_fence_blocks_actual_write(self, workspace):
        ws, outside = workspace
        target = outside / "c.txt"
        with pytest.raises(PathDenied):
            atomic_write_text(target, "x", fence=PathFence(_gate(ws)))
        assert not target.exists()


class TestReadFenceParity:
    def test_inside_allowed(self, workspace):
        ws, _ = workspace
        (ws / "a.txt").write_text("x", encoding="utf-8")
        gate = _gate(ws)
        _, direct = gate.read_intent(str(ws / "a.txt"))
        _, fence = PathFence(gate, read=True).read_intent(str(ws / "a.txt"))
        assert direct is None and fence is None

    def test_outside_reads_follow_outside_read_policy(self, workspace):
        """工作区外读取默认放行（outside.read 默认 allow）——fence 与之同结论。"""
        ws, outside = workspace
        (outside / "s.txt").write_text("x", encoding="utf-8")
        gate = _gate(ws)
        target = str((outside / "s.txt").resolve())
        _, direct = gate.read_intent(target)
        _, fence = PathFence(gate, read=True).read_intent(target)
        assert direct is None and fence is None


class TestApprovalPlaceholderParity:
    def test_with_channel_fence_still_denies_until_approved(self, workspace):
        """有审批通道时工具返回占位（ask），fence 同样拒绝——写动作要等批准后重试。"""
        ws, outside = workspace
        store = PermissionStore()
        gate = ToolGate(tool="write", cwd=str(ws), store=store)
        _, direct = gate.write_intent(str(outside / "d.txt"), "write")
        _, fence = PathFence(gate, action="write").write_intent(str(outside / "d.txt"), "write")
        assert direct is not None and fence is not None     # 都是占位，同结论
        assert fence.conclusion == direct.conclusion
