"""一次性会话存储迁移脚本：旧 cache/root/exec 产物收拢与幂等。"""

from __future__ import annotations

from pathlib import Path

from scripts.migrate_session_storage import migrate_data_dir


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_legacy_data(tmp_path: Path) -> Path:
    data = tmp_path / "ws" / ".cili"
    s = data / "sessions" / "s1"
    _write(s / "index.json", "{}")
    _write(s / "meta.json", "{}")
    _write(s / "call_root.txt", "root out")
    _write(s / "ask_answer.txt", "answer")
    _write(s / "attachments" / "keep.png", "keep")
    _write(s / "exec_a" / "index.json", "{}")
    _write(s / "exec_a" / "meta.json", "{}")
    _write(s / "exec_a" / "exec_root.txt", "exec root")
    _write(s / "exec_a" / "attachments" / "e.png", "e")
    _write(s / "exec_b" / "index.json", "{}")
    cache = data / "cache" / "tool_output"
    _write(cache / "s1" / "call_cache.txt", "cache out")
    _write(cache / "s1" / "call_multi.json", '{"type": "multimodal"}')
    _write(cache / "s1" / "attachments" / "img.png", "img")
    _write(cache / "exec_a" / "call_exec.txt", "exec cache")
    _write(cache / "b" / "call_b.txt", "alt key cache")
    return data


def test_migrates_legacy_cache_and_roots_to_tool_results(tmp_path):
    data = _make_legacy_data(tmp_path)
    s = data / "sessions" / "s1"

    stats = migrate_data_dir(data)

    assert stats["files_moved"] == 7
    assert (s / "tool-results" / "call_root.txt").read_text(encoding="utf-8") == "root out"
    assert (s / "tool-results" / "ask_answer.txt").read_text(encoding="utf-8") == "answer"
    assert (s / "tool-results" / "call_cache.txt").read_text(encoding="utf-8") == "cache out"
    assert (s / "tool-results" / "call_multi.json").is_file()
    assert not (s / "call_root.txt").exists()
    assert not (s / "ask_answer.txt").exists()
    cache = data / "cache" / "tool_output"
    assert not (cache / "s1" / "call_cache.txt").exists()
    # 附件留会话目录（cache 源保留，旧路径仍可读）
    assert (s / "attachments" / "keep.png").is_file()
    assert (s / "attachments" / "img.png").read_text(encoding="utf-8") == "img"
    assert (cache / "s1" / "attachments" / "img.png").is_file()
    # exec 子目录
    assert (s / "exec_a" / "tool-results" / "exec_root.txt").is_file()
    assert (s / "exec_a" / "tool-results" / "call_exec.txt").is_file()
    assert not (cache / "exec_a" / "call_exec.txt").exists()
    assert (s / "exec_a" / "meta.json").is_file()
    assert (s / "exec_a" / "index.json").is_file()
    assert (s / "exec_a" / "attachments" / "e.png").is_file()
    assert (s / "exec_b" / "tool-results" / "call_b.txt").is_file()


def test_migration_is_idempotent(tmp_path):
    data = _make_legacy_data(tmp_path)
    first = migrate_data_dir(data)
    assert first["files_moved"] == 7
    second = migrate_data_dir(data)
    assert second["files_moved"] == 0
    assert second["conflicts"] == 0
    assert second["attachments_copied"] == 0
    assert second["skipped"] == 0


def test_conflicting_destination_keeps_source_and_logs(tmp_path):
    data = _make_legacy_data(tmp_path)
    s = data / "sessions" / "s1"
    _write(s / "tool-results" / "call_root.txt", "different")

    stats = migrate_data_dir(data)

    assert stats["conflicts"] == 1
    assert (s / "call_root.txt").read_text(encoding="utf-8") == "root out"
    assert (s / "tool-results" / "call_root.txt").read_text(encoding="utf-8") == "different"


def test_missing_data_dir_is_noop(tmp_path):
    stats = migrate_data_dir(tmp_path / "nope")
    assert stats["sessions"] == 0
    assert stats["files_moved"] == 0


def test_dry_run_counts_without_mutating(tmp_path):
    data = _make_legacy_data(tmp_path)
    s = data / "sessions" / "s1"

    stats = migrate_data_dir(data, dry_run=True)

    assert stats["sessions"] == 1
    assert stats["files_moved"] == 7
    assert stats["attachments_copied"] == 1
    assert stats["skipped"] == 0
    assert stats["conflicts"] == 0
    # 源文件全部保留，目标未创建
    assert (s / "call_root.txt").read_text(encoding="utf-8") == "root out"
    assert (s / "exec_a" / "exec_root.txt").is_file()
    assert not (s / "tool-results").exists()
    assert not (s / "exec_a" / "tool-results").exists()
    assert not (s / "attachments" / "img.png").exists()
    cache = data / "cache" / "tool_output"
    assert (cache / "s1" / "call_cache.txt").is_file()
    assert (cache / "exec_a" / "call_exec.txt").is_file()


def test_dry_run_counts_skipped_and_conflicts_without_mutation(tmp_path):
    data = tmp_path / "ws" / ".cili"
    s = data / "sessions" / "s1"
    _write(s / "same.txt", "same")
    _write(s / "tool-results" / "same.txt", "same")
    _write(s / "diff.txt", "source")
    _write(s / "tool-results" / "diff.txt", "different")

    stats = migrate_data_dir(data, dry_run=True)

    assert stats["skipped"] == 1
    assert stats["conflicts"] == 1
    assert stats["files_moved"] == 0
    assert (s / "same.txt").read_text(encoding="utf-8") == "same"
    assert (s / "diff.txt").read_text(encoding="utf-8") == "source"
    assert (s / "tool-results" / "diff.txt").read_text(encoding="utf-8") == "different"
