"""fs 原语的 fence：放行 / 越界 / ``..`` 逃逸三例（T5.1）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.fs_utils import PathDenied, atomic_write_text, read_text_fenced


def _fence(root: Path):
    def check(resolved: str) -> None:
        target = Path(resolved)
        if not target.is_relative_to(root.resolve()):
            raise PathDenied(resolved, f"拒绝写入工作区外路径: {resolved}")

    return check


def test_write_inside_root_allowed(tmp_path):
    atomic_write_text(tmp_path / "a.txt", "内容", fence=_fence(tmp_path))
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "内容"


def test_write_outside_root_denied(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    with pytest.raises(PathDenied) as exc:
        atomic_write_text(outside, "x", fence=_fence(tmp_path / "ws"))
    assert exc.value.resolved.endswith("outside.txt")
    assert not outside.exists()


def test_write_dotdot_escape_denied(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(PathDenied):
        atomic_write_text(ws / ".." / "escaped.txt", "x", fence=_fence(ws))
    assert not (tmp_path / "escaped.txt").exists()


def test_no_fence_behaves_as_before(tmp_path):
    atomic_write_text(tmp_path / "b.txt", "内容")
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "内容"


def test_denied_write_leaves_no_directory(tmp_path):
    """fence 在 mkdir 之前：被拒绝的写入不应留下空目录。"""
    target = tmp_path / "new" / "deep" / "x.txt"
    with pytest.raises(PathDenied):
        atomic_write_text(target, "x", fence=lambda resolved: (_ for _ in ()).throw(
            PathDenied(resolved, "no")))
    assert not (tmp_path / "new").exists()


def test_read_inside_root_allowed(tmp_path):
    (tmp_path / "a.txt").write_text("内容", encoding="utf-8")
    assert read_text_fenced(tmp_path / "a.txt", fence=_fence(tmp_path)) == "内容"


def test_read_outside_root_denied(tmp_path):
    outside = tmp_path.parent / "secret.txt"
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(PathDenied):
        read_text_fenced(outside, fence=_fence(tmp_path / "ws"))
