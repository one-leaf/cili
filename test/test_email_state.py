"""邮件游标与拦截记录（按账号分文件）。"""

import json
import time

import pytest

from interfaces.email import state as state_mod
from interfaces.email.cursor import (
    CursorData,
    cursor_path,
    ignored_events_path,
    ignored_summary,
    load_cursor,
    record_ignored,
    save_cursor,
)


@pytest.fixture
def email_data_dir(tmp_path, monkeypatch):
    """隔离 DATA_DIR：游标不落真实 data/cili。"""
    monkeypatch.setattr(state_mod, "DATA_DIR", tmp_path)
    import interfaces.email.cursor as cursor_mod
    monkeypatch.setattr(cursor_mod, "DATA_DIR", tmp_path)
    return tmp_path


class TestCursor:
    def test_missing_file_means_first_run(self, email_data_dir):
        assert load_cursor("me@example.com") is None

    def test_save_and_load(self, email_data_dir):
        cursor = CursorData(uidvalidity=42, last_uid=105)
        assert save_cursor("me@example.com", cursor)
        loaded = load_cursor("me@example.com")
        assert loaded is not None
        assert loaded.uidvalidity == 42
        assert loaded.last_uid == 105

    def test_accounts_have_separate_files(self, email_data_dir):
        save_cursor("a@example.com", CursorData(uidvalidity=1, last_uid=10))
        save_cursor("b@example.com", CursorData(uidvalidity=2, last_uid=20))
        assert cursor_path("a@example.com") != cursor_path("b@example.com")
        assert load_cursor("a@example.com").last_uid == 10
        assert load_cursor("b@example.com").last_uid == 20


class TestIgnoredStats:
    def test_summary_counts_recent_only(self, email_data_dir):
        record_ignored("agent@example.com", "spam", "a@evil.com")
        # 手工追加一条 30 小时前的记录
        old = {"reason": "auto", "from": "old@x.com", "at": time.time() - 30 * 3600}
        with ignored_events_path("agent@example.com").open("a", encoding="utf-8") as f:
            f.write(json.dumps(old) + "\n")
        summary = ignored_summary("agent@example.com")
        assert summary["total"] == 1
        assert summary["by_reason"] == {"spam": 1}
        assert summary["recent"][0]["from"] == "a@evil.com"

    def test_events_are_not_capped(self, email_data_dir):
        """JSONL 追加存储不设条数上限：300 条全部保留"""
        for i in range(300):
            record_ignored("agent@example.com", "spam", f"x{i}@evil.com")
        summary = ignored_summary("agent@example.com")
        assert summary["total"] == 300
        lines = ignored_events_path("agent@example.com").read_text(
            encoding="utf-8").splitlines()
        assert len(lines) == 300

    def test_corrupt_event_line_skipped(self, email_data_dir):
        """单行损坏只跳过该条，其余拦截记录照常统计"""
        record_ignored("agent@example.com", "spam", "a@evil.com")
        path = ignored_events_path("agent@example.com")
        lines = path.read_text(encoding="utf-8").split("\n")
        lines.insert(1, "{broken json")
        path.write_text("\n".join(lines), encoding="utf-8")
        assert ignored_summary("agent@example.com")["total"] == 1

    def test_legacy_ignored_migrated_to_jsonl(self, email_data_dir):
        """旧版游标内嵌 ignored 列表：首次加载迁移到 JSONL 并去掉旧字段"""
        path = cursor_path("agent@example.com")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "uidvalidity": 5,
            "last_uid": 9,
            "ignored": [{"reason": "spam", "from": "a@evil.com", "at": time.time()}],
        }), encoding="utf-8")

        cursor = load_cursor("agent@example.com")
        assert cursor.uidvalidity == 5
        assert cursor.last_uid == 9
        assert "ignored" not in json.loads(path.read_text(encoding="utf-8"))
        assert ignored_summary("agent@example.com")["total"] == 1

    def test_summary_without_file(self, email_data_dir):
        assert ignored_summary("nobody@example.com")["total"] == 0
