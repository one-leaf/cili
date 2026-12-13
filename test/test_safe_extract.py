"""共享解压校验（core.archive.safe_extract）的边界用例。

升级包与技能包共用这一份实现，阈值差异只在参数上；这里直接测原语，
避免只靠两个调用方的间接覆盖。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from core.archive.safe_extract import ArchiveRejected, safe_extract_zip


def _zip(tmp_path: Path, entries: dict[str, str], *, name: str = "t.zip") -> Path:
    path = tmp_path / name
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for entry, data in entries.items():
            zf.writestr(entry, data)
    path.write_bytes(buf.getvalue())
    return path


def _symlink_zip(tmp_path: Path) -> Path:
    path = tmp_path / "link.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo("pkg/link")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "target")
        zf.writestr("pkg/a.txt", "a")
    path.write_bytes(buf.getvalue())
    return path


def test_extracts_normal_tree(tmp_path):
    src = _zip(tmp_path, {"pkg/a.txt": "a", "pkg/sub/b.txt": "b"})
    dest = tmp_path / "out"
    safe_extract_zip(src, dest)
    assert (dest / "pkg" / "a.txt").read_text(encoding="utf-8") == "a"
    assert (dest / "pkg" / "sub" / "b.txt").read_text(encoding="utf-8") == "b"


@pytest.mark.parametrize("entry", ["../evil.txt", "pkg/../../evil.txt", "/abs/evil.txt"])
def test_rejects_traversal_and_absolute(tmp_path, entry):
    src = _zip(tmp_path, {entry: "x"})
    with pytest.raises(ArchiveRejected) as exc:
        safe_extract_zip(src, tmp_path / "out")
    assert exc.value.reason == "invalid_archive"
    assert not (tmp_path / "evil.txt").exists()


def test_rejects_symlink_entry(tmp_path):
    with pytest.raises(ArchiveRejected):
        safe_extract_zip(_symlink_zip(tmp_path), tmp_path / "out")


def test_rejects_case_conflict(tmp_path):
    src = _zip(tmp_path, {"pkg/a.txt": "1", "pkg/A.txt": "2"})
    with pytest.raises(ArchiveRejected) as exc:
        safe_extract_zip(src, tmp_path / "out")
    assert "大小写" in exc.value.message


def test_rejects_git_dir(tmp_path):
    src = _zip(tmp_path, {"pkg/.git/config": "x"})
    with pytest.raises(ArchiveRejected):
        safe_extract_zip(src, tmp_path / "out")


def test_entry_count_limit(tmp_path):
    src = _zip(tmp_path, {f"pkg/f{i}.txt": "x" for i in range(5)})
    with pytest.raises(ArchiveRejected) as exc:
        safe_extract_zip(src, tmp_path / "out", max_entries=3)
    assert exc.value.reason == "too_large"


def test_total_bytes_limit(tmp_path):
    src = _zip(tmp_path, {"pkg/a.txt": "x" * 100, "pkg/b.txt": "x" * 100})
    with pytest.raises(ArchiveRejected) as exc:
        safe_extract_zip(src, tmp_path / "out", max_total_bytes=150)
    assert exc.value.reason == "too_large"


def test_depth_limit(tmp_path):
    src = _zip(tmp_path, {"pkg/a/b/c/d.txt": "x"})
    with pytest.raises(ArchiveRejected) as exc:
        safe_extract_zip(src, tmp_path / "out", max_depth=3)
    assert exc.value.reason == "too_large"


def test_windows_safe_off_allows_reserved_names(tmp_path):
    """升级包要在非 Windows 目标上解压，保留名不应误伤（windows_safe=False）。"""
    src = _zip(tmp_path, {"pkg/CON/x.txt": "x"})
    safe_extract_zip(src, tmp_path / "out", windows_safe=False)
    assert (tmp_path / "out" / "pkg" / "CON" / "x.txt").exists()


def test_windows_safe_on_rejects_reserved_names(tmp_path):
    src = _zip(tmp_path, {"pkg/CON/x.txt": "x"})
    with pytest.raises(ArchiveRejected):
        safe_extract_zip(src, tmp_path / "out", windows_safe=True)


def test_corrupt_archive(tmp_path):
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ArchiveRejected):
        safe_extract_zip(bad, tmp_path / "out")
