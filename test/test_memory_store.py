"""MemoryStore + Journal 单元测试（v3 记忆存储引擎）。

不依赖 LLM：直接构造 MemoryStore / Journal，验证条目读写、
检索、老化归档、恰好一次游标。
"""

import datetime as dt
from pathlib import Path

import pytest

from core.memory.memory_journal import Journal
from core.memory.memory_store import MemoryStore, cleanup_memory_git, slugify


@pytest.fixture
def store(tmp_path):
    return MemoryStore(str(tmp_path / "memory"))


# ── store / 索引 ─────────────────────────────────────

class TestStore:
    def test_store_creates_entry_and_index(self, store, tmp_path):
        r = store.store(
            type_="fact", name="rest-api", title="REST API Design",
            description="Use plural nouns for resource names",
            content="## Rules\n- use plural nouns",
            tags=["api", "rest"], source="user",
        )
        assert r["name"] == "rest-api"
        assert r["type"] == "fact"
        assert r["replaced"] is False
        path = tmp_path / "memory" / "entries" / "fact" / "rest-api.md"
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert 'name: "rest-api"' in text
        assert "Use plural nouns" in text

    def test_store_derived_name_ascii(self, store):
        r = store.store(type_="skill", title="Python Async", content="use asyncio")
        assert r["name"] == "python-async"
        assert r["replaced"] is False

    def test_store_same_title_reuses_existing_entry(self, store):
        """派生 name 与已有条目标题相同 → 原地更新，不再新建近重复条目。"""
        first = store.store(type_="fact", name="build-cmd", title="构建命令", content="a")
        second = store.store(type_="fact", title=" 构建命令 ", content="b")

        assert second["name"] == first["name"]
        assert second["replaced"] is True
        assert len(store.list()) == 1

    def test_store_title_match_ignores_case(self, store):
        """标题大小写不同也视为同一条，避免产生 -2/-3 递增副本。"""
        first = store.store(type_="fact", name="build-cmd", title="Build Command", content="a")
        second = store.store(type_="fact", title="build command", content="b")

        assert second["name"] == first["name"]
        assert second["replaced"] is True
        assert len(store.list()) == 1

    def test_store_derived_name_chinese_hash(self, store):
        """中文标题 → memory-{md5[:8]}，确定性且全局唯一。"""
        r1 = store.store(type_="fact", title="用户偏好简洁回复", content="x")
        r2 = store.store(type_="fact", title="用户偏好简洁回复", content="y")
        assert r1["name"].startswith("memory-")
        assert r1["name"] == r2["name"]
        assert r1["replaced"] is False
        assert r2["replaced"] is True

    def test_store_same_slug_different_title_suffix(self, store):
        """派生 name 与既有不同标题冲突时加 -2，避免误覆盖。"""
        store.store(type_="fact", title="Deploy Guide", content="v1")
        r = store.store(type_="fact", title="Deploy Guide!", content="v2")
        assert r["name"] == "deploy-guide-2"
        assert store.find("deploy-guide")

    def test_store_global_name_uniqueness(self, store):
        """同一 name 不能跨类型复用。"""
        store.store(type_="fact", name="kibana", title="A", content="x")
        with pytest.raises(ValueError):
            store.store(type_="skill", name="kibana", title="B", content="y")

    def test_store_validates_type(self, store):
        with pytest.raises(ValueError):
            store.store(type_="bogus", title="X", content="Y")

    def test_store_validates_description_length(self, store):
        # Agent Skill / 记忆统一按 1024 字符上限
        with pytest.raises(ValueError):
            store.store(type_="fact", title="X", content="Y", description="a" * 1025)
        result = store.store(type_="fact", title="Y", content="Z", description="b" * 1024)
        fm, _ = store.peek(result["name"])
        assert len(fm["description"]) == 1024

    def test_store_name_validation(self, store):
        """拒绝路径穿越 / 非 ASCII / UUID 样式的 name。"""
        for evil in ("..", "a/../b", "a\\b", "C:\\evil"):
            with pytest.raises(ValueError):
                store.store(type_="fact", name=evil, title="X", content="Y")
        with pytest.raises(ValueError):
            store.store(type_="fact", name="中文名字", title="X", content="Y")
        with pytest.raises(ValueError):
            store.store(type_="fact", name="550e8400-e29b-41d4-a716-446655440000", title="X", content="Y")

    def test_store_preserves_usage_after_replace(self, store):
        """原地替换保留 created 与 usage_count。"""
        store.store(type_="fact", name="keep-me", title="A", content="v1")
        store.read("keep-me")
        r = store.store(type_="fact", name="keep-me", title="A", content="v2")
        assert r["replaced"] is True
        fm, _ = store.peek("keep-me")
        assert fm["usage_count"] == 1

    def test_store_preserve_missing_keeps_fields(self, store):
        """preserve_missing=True：只覆盖传入的字段，其余沿用旧值。"""
        store.store(
            type_="fact", name="keep-fields", title="旧标题",
            description="旧描述", content="旧正文", tags=["old"], source="user",
        )
        r = store.store(
            type_="fact", name="keep-fields", content="新正文",
            preserve_missing=True,
        )
        assert r["replaced"] is True
        assert {"description", "tags", "title", "source", "refs"}.issubset(
            set(r["preserved"]))
        fm, body = store.peek("keep-fields")
        assert fm["description"] == "旧描述"
        assert fm["tags"] == ["old"]
        assert fm["title"] == "旧标题"
        assert body.strip() == "新正文"

    def test_store_preserve_missing_honors_explicit_empty(self, store):
        """显式传空值仍然清空；只有 None（未传）才保留。"""
        store.store(
            type_="fact", name="clear-fields", title="旧标题",
            description="旧描述", content="旧正文", tags=["old"],
        )
        store.store(
            type_="fact", name="clear-fields", title="",
            description="", content="", tags=[],
            preserve_missing=True,
        )
        fm, body = store.peek("clear-fields")
        # 显式空标题回退到 name（只有未传 None 才保留旧标题）
        assert fm["title"] == "clear-fields"
        assert fm["description"] == ""
        assert not fm.get("tags")
        assert body.strip() == ""

    def test_slugify(self):
        assert slugify("REST API Design") == "rest-api-design"
        assert slugify("  multiple   spaces  ") == "multiple-spaces"
        assert slugify("") == "untitled"
        assert slugify("用户偏好").startswith("memory-")


# ── 目录 / 基础摘要 ──────────────────────────────────

class TestCatalog:
    def test_catalog_fields_and_fingerprint(self, store):
        store.store(type_="fact", name="a", title="A", content="x", tags=["t1"])
        items = store.catalog()
        assert len(items) == 1
        assert items[0]["name"] == "a"
        assert items[0]["type"] == "fact"
        assert items[0]["title"] == "A"
        assert items[0]["tags"] == ["t1"]

        fp1 = store.catalog_fingerprint()
        assert fp1.startswith("sha256:")
        assert store.catalog_fingerprint() == fp1

        store.store(type_="skill", name="b", title="B", content="y")
        assert store.catalog_fingerprint() != fp1

    def test_basic_summary_counts_tags_recent(self, store):
        store.store(type_="fact", name="f1", title="F1", content="x", tags=["cili", "git"])
        store.store(type_="fact", name="f2", title="F2", content="x", tags=["cili"])
        store.store(type_="preference", name="p1", title="P1", content="x", tags=["style"])
        store.store(type_="reference", name="gone", title="Gone", content="x")
        store.archive("gone")

        summary = store.basic_summary()
        assert summary["entries"] == 3
        assert summary["by_type"] == {
            "fact": 2, "preference": 1, "skill": 0, "reference": 0,
        }
        assert summary["archived"] == 1
        assert summary["stale"] == 0
        assert summary["top_tags"]["fact"][0] == "cili"
        assert summary["top_tags"]["preference"] == ["style"]
        assert {r["name"] for r in summary["recent"]} == {"f1", "f2", "p1"}
        assert len(store.basic_summary(recent=2)["recent"]) == 2


# ── find / read / peek / list ────────────────────────

class TestFindRead:
    def _seed(self, store):
        store.store(type_="fact", name="k8s-guide", title="Kubernetes Deploy Guide",
                    description="Deploy apps to kubernetes clusters", content="steps", tags=["k8s"])
        store.store(type_="skill", name="flask-fastapi", title="Flask Migration",
                    description="Migrate legacy flask apps", content="steps", tags=["python"])

    def test_find_by_title_keyword(self, store):
        self._seed(store)
        hits = store.find("kubernetes")
        assert [h["name"] for h in hits] == ["k8s-guide"]

    def test_find_case_insensitive_and_tag(self, store):
        self._seed(store)
        assert store.find("K8S")
        assert store.find("python")

    def test_find_type_filter(self, store):
        self._seed(store)
        hits = store.find("migration", type_="skill")
        assert [h["name"] for h in hits] == ["flask-fastapi"]
        assert store.find("migration", type_="fact") == []

    def test_find_no_result(self, store):
        assert store.find("nonexistent-xyz") == []

    def test_find_multi_term_requires_all_terms(self, store):
        """多词查询优先 AND：只返回同时命中全部词的条目。"""
        store.store(type_="fact", name="both", title="Alpha Beta", content="alpha beta")
        store.store(type_="fact", name="one", title="Alpha Only", content="alpha")
        hits = store.find("alpha beta")
        assert [h["name"] for h in hits] == ["both"]

    def test_find_multi_term_partial_fallback(self, store):
        """全部命中为空时退化为部分命中（约 60%），按命中数排序。"""
        store.store(type_="fact", name="two-of-three", title="Alpha Beta", content="alpha beta")
        store.store(type_="fact", name="one-of-three", title="Alpha", content="alpha")
        hits = store.find("alpha beta gamma")
        assert [h["name"] for h in hits] == ["two-of-three"]

    def test_find_multi_term_chinese(self, store):
        store.store(type_="fact", name="pagoda", title="宋式方塔剖切", content="剖切轴测图")
        hits = store.find("宋式方塔 剖切")
        assert [h["name"] for h in hits] == ["pagoda"]

    def test_find_multi_term_no_result(self, store):
        store.store(type_="fact", name="alpha", title="Alpha", content="alpha")
        assert store.find("alpha nonexistent") == []

    def test_find_requires_query(self, store):
        with pytest.raises(ValueError):
            store.find("")

    def test_read_increments_usage_peek_does_not(self, store):
        store.store(type_="fact", name="counter", title="C", content="body")
        fm0, _ = store.peek("counter")
        assert fm0["usage_count"] == 0
        fm1, body = store.read("counter")
        assert fm1["usage_count"] == 1
        assert body.strip() == "body"
        assert fm1["last_used"]
        # read 后再 peek：不递增
        fm2, _ = store.peek("counter")
        assert fm2["usage_count"] == 1

    def test_read_usage_throttled_per_day(self, store):
        """同一天重复 read 不再写盘/累加；跨天后首次 read 才 +1。"""
        store.store(type_="fact", name="daily", title="D", content="body")
        store.read("daily")
        store.read("daily")
        fm, _ = store.peek("daily")
        assert fm["usage_count"] == 1

        path = store._entry_path("fact", "daily")
        fm, body = store._load_file(path)
        yesterday = dt.datetime.now() - dt.timedelta(days=1)
        fm["last_used"] = yesterday.strftime("%Y-%m-%d %H:%M:%S")
        store._save_file(path, fm, body)

        assert store.read("daily")[0]["usage_count"] == 2

    def test_find_status_stale_includes_age_and_manual(self, store):
        """status=stale 既包含超 30 天的条目，也包含手动标记 stale 的条目。"""
        store.store(type_="fact", name="old", title="Old", content="common body")
        store.store(type_="fact", name="fresh", title="Fresh", content="common body")
        store.store(type_="fact", name="manual", title="Manual", content="common body")
        store.update("manual", status="stale")

        path = store._entry_path("fact", "old")
        fm, body = store._load_file(path)
        fm["updated"] = "2020-01-01 00:00:00"
        store._save_file(path, fm, body)

        names = {e["name"] for e in store.find("common", status="stale")}
        assert {"old", "manual"} <= names
        assert "fresh" not in names

    def test_find_explained_reports_partial_match(self, store):
        """部分匹配兜底必须显式标记，避免把 2/3 词命中当成完整命中。"""
        store.store(type_="fact", name="ab", title="alpha beta", content="body")

        page, total, partial = store.find_explained("alpha beta nosuchterm")
        assert page and page[0]["name"] == "ab"
        assert total == 1
        assert partial is True

    def test_find_excludes_archived(self, store):
        store.store(type_="fact", name="gone", title="Gone Entry", content="x")
        store.archive("gone")
        # find 默认只召回 active/stale；显式 status=archived 时检索归档
        assert store.find("gone") == []
        assert store.find("gone", status="archived")[0]["name"] == "gone"
        # 归档条目也可走 list(status="archived")
        assert store.list(status="archived")[0]["name"] == "gone"

    def test_read_missing_raises(self, store):
        with pytest.raises(ValueError):
            store.read("nope")

    def test_list_defaults_exclude_archived(self, store):
        store.store(type_="fact", name="a1", title="A", content="x")
        store.store(type_="fact", name="a2", title="B", content="y")
        store.archive("a2")
        names = [e["name"] for e in store.list()]
        assert names == ["a1"]
        archived = [e["name"] for e in store.list(status="archived")]
        assert archived == ["a2"]


# ── update / delete / archive / restore ──────────────

class TestMutation:
    def test_update_preserves_created(self, store):
        store.store(type_="fact", name="up", title="Old", description="d", content="v1")
        store.update("up", title="New", content="v2", tags=["t1"])
        fm, body = store.peek("up")
        assert fm["title"] == "New"
        assert fm["tags"] == ["t1"]
        assert body.strip() == "v2"
        assert fm["created"]
        assert fm["usage_count"] == 0

    def test_update_moves_entry_to_new_type(self, store, tmp_path):
        """整合时纠正分类：update(type_=...) 把条目移到对应类型目录。"""
        store.store(type_="fact", name="up", title="How to", content="steps")
        result = store.update("up", type_="skill")

        assert result["path"].endswith(str(Path("entries") / "skill" / "up.md"))
        fm, _ = store.peek("up")
        assert fm["type"] == "skill"
        assert not (tmp_path / "memory" / "entries" / "fact" / "up.md").exists()

    def test_update_refs_append_and_clear(self, store):
        store.store(type_="fact", name="up", title="Old", content="v1", refs=["a"])
        store.update("up", refs=["b"])
        assert store.peek("up")[0]["refs"] == ["a", "b"]
        store.update("up", refs=[])
        assert (store.peek("up")[0].get("refs") or []) == []

    def test_update_description_too_long(self, store):
        store.store(type_="fact", name="up", title="Old", content="v1")
        with pytest.raises(ValueError):
            store.update("up", description="b" * 1025)

    def test_update_missing_raises(self, store):
        with pytest.raises(ValueError):
            store.update("nope", content="x")

    def test_delete_removes_file(self, store, tmp_path):
        store.store(type_="fact", name="del", title="X", content="y")
        path = tmp_path / "memory" / "entries" / "fact" / "del.md"
        assert path.is_file()
        store.delete("del")
        assert not path.exists()

    def test_store_unarchives_and_cleans_empty_dir(self, store, tmp_path):
        store.store(type_="fact", name="back", title="Back", content="v1")
        store.archive("back")
        assert (tmp_path / "memory" / "archive" / "fact" / "back.md").is_file()

        result = store.store(type_="fact", name="back", title="Back", content="v2")

        assert result["unarchived"] is True
        assert not (tmp_path / "memory" / "archive" / "fact").exists()
        assert store.peek("back")[0]["status"] == "active"

    def test_restore_active_gives_clear_error(self, store):
        store.store(type_="fact", name="alive", title="Alive", content="x")
        with pytest.raises(ValueError, match="already active"):
            store.restore("alive")

    def test_archive_restore_roundtrip(self, store, tmp_path):
        store.store(type_="fact", name="arch", title="A", content="body")
        store.archive("arch")
        archived_path = tmp_path / "memory" / "archive" / "fact" / "arch.md"
        assert archived_path.is_file()
        assert store.find("arch") == []
        store.restore("arch", type_="fact")
        fm, _ = store.peek("arch")
        assert fm["status"] == "active"
        assert store.find("arch")[0]["name"] == "arch"

    def test_archive_missing_raises(self, store):
        with pytest.raises(ValueError):
            store.archive("nope")

    def test_archive_stale_zero_use(self, store):
        """usage_count=0 且超过 90 天 → archive_stale 归档（用旧时间戳模拟）。"""
        store.store(type_="fact", name="old", title="Old", content="x")
        path = store._entry_path("fact", "old")
        # 直接改写 updated 为 100 天前，模拟长期未使用
        old = dt.datetime.now() - dt.timedelta(days=100)
        fm, body = store._load_file(path)
        fm["updated"] = old.strftime("%Y-%m-%d %H:%M:%S")
        store._save_file(path, fm, body)
        archived = store.archive_stale()
        assert "old" in archived
        assert store.find("old") == []

    def _age_entry(self, store, name, *, last_used_days: int | None) -> None:
        """把条目的 updated / last_used 拨到指定天数前。"""
        path = store._entry_path("fact", name)
        fm, body = store._load_file(path)
        old = dt.datetime.now() - dt.timedelta(days=100)
        fm["updated"] = old.strftime("%Y-%m-%d %H:%M:%S")
        if last_used_days is not None:
            used = dt.datetime.now() - dt.timedelta(days=last_used_days)
            fm["last_used"] = used.strftime("%Y-%m-%d %H:%M:%S")
        store._save_file(path, fm, body)

    def test_archive_stale_restore_preserves_stale(self, store):
        """自动归档也要记住 previous_status；restore 不能一律置 active。"""
        store.store(type_="fact", name="old-stale", title="Old", content="x")
        store.update("old-stale", status="stale")
        self._age_entry(store, "old-stale", last_used_days=None)
        assert "old-stale" in store.archive_stale()
        store.restore("old-stale")
        fm, _ = store.peek("old-stale")
        assert fm["status"] == "stale"

    def test_archive_stale_used_long_ago(self, store):
        """读过但最近一次使用也超过 90 天 → 仍可归档。"""
        store.store(type_="fact", name="old-used", title="Old", content="x")
        store.read("old-used")
        self._age_entry(store, "old-used", last_used_days=100)
        assert "old-used" in store.archive_stale()

    def test_archive_stale_recently_used_kept(self, store):
        """最近 90 天内用过 → 不归档。"""
        store.store(type_="fact", name="recent-used", title="Recent", content="x")
        store.read("recent-used")
        self._age_entry(store, "recent-used", last_used_days=10)
        assert store.archive_stale() == []
        assert store.find("recent-used")

    def test_stat(self, store):
        store.store(type_="fact", name="f1", title="F", content="x")
        store.store(type_="skill", name="s1", title="S", content="y")
        store.store(type_="preference", name="p1", title="P", content="z")
        store.archive("p1")
        s = store.stat()
        assert s["total"] == 2
        assert s["archived"] == 1
        assert s["by_type"]["fact"] == 1
        assert s["by_type"]["skill"] == 1


# ── Journal（恰好一次）───────────────────────────────

class TestJournal:
    def _journal(self, tmp_path):
        return Journal(str(tmp_path / "memory"))

    def test_append_dedup_by_key(self, tmp_path):
        j = self._journal(tmp_path)
        c1 = j.append(key="extract:s1:m1:0", title="A", content="x")
        c2 = j.append(key="extract:s1:m1:0", title="A", content="x")
        assert c1 == c2 == 1
        assert j.pending_count() == 1

    def test_cursor_monotonic(self, tmp_path):
        j = self._journal(tmp_path)
        assert j.cursor() == 0
        j.advance(5)
        assert j.cursor() == 5
        j.advance(2)  # 不回退
        assert j.cursor() == 5

    def test_read_pending_after_cursor(self, tmp_path):
        j = self._journal(tmp_path)
        j.append(key="k1", title="A", content="x")
        j.append(key="k2", title="B", content="y")
        assert j.pending_count() == 2
        pending = j.read_pending(limit=10)
        assert [p["cursor"] for p in pending] == [1, 2]
        j.advance(1)
        assert j.pending_count() == 1
        assert [p["cursor"] for p in j.read_pending()] == [2]

    def test_read_pending_prefers_fresh_over_skipped(self, tmp_path):
        """skip 记录（pending 标记）不占用批次头部，新记录优先。"""
        j = self._journal(tmp_path)
        j.append(key="k1", title="Skip", content="x")
        j.mark_pending([1])
        j.advance(1)
        j.append(key="k2", title="Fresh", content="y")

        assert [p["cursor"] for p in j.read_pending(limit=1)] == [2]
        assert [p["cursor"] for p in j.read_pending(limit=10)] == [2, 1]

    def test_pending_excludes_integrated(self, tmp_path):
        j = self._journal(tmp_path)
        j.append(key="k1", title="A", content="x", integrated=True)
        assert j.pending_count() == 0

    def test_two_instances_alternate_append_keeps_cursor_unique(self, tmp_path):
        """回归 D5：同目录两个实例交替 append，cursor 必须全局单调、不重号。"""
        j1 = self._journal(tmp_path)
        j2 = self._journal(tmp_path)
        assert j1.append(key="k1", title="A", content="x") == 1
        assert j2.append(key="k2", title="B", content="y") == 2
        assert j1.append(key="k3", title="C", content="z") == 3   # 缓存在 j1 里已过期
        cursors = [int(r["cursor"]) for r in j1._read_records()]
        assert cursors == [1, 2, 3]

    def test_compact_keeps_recent(self, tmp_path):
        j = self._journal(tmp_path)
        for i in range(10):
            j.append(key=f"k{i}", title=f"t{i}", content="x")
        j.advance(10)  # 全部已整合，才允许裁剪
        removed = j.compact(keep=3)
        assert removed == 7
        records = j._read_records()
        assert len(records) == 3


# ── memory git 目录清理 ─────────────────────────────────────────────


class TestCleanupMemoryGit:
    def test_cleanup_removes_git_dir(self, tmp_path):
        """cleanup_memory_git 删除 memory/.git 目录，不影响条目文件。"""
        mem = tmp_path / "memory"
        mem.mkdir()
        git_dir = mem / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref", encoding="utf-8")
        (mem / "summary.md").write_text("summary", encoding="utf-8")

        removed = cleanup_memory_git(mem)
        assert removed == 1
        assert not git_dir.exists()
        assert (mem / "summary.md").exists()

    def test_cleanup_removes_bak_dirs(self, tmp_path):
        """cleanup_memory_git 同时清理 .git.bak.* 备份目录。"""
        mem = tmp_path / "memory"
        mem.mkdir()
        bak1 = mem / ".git.bak.1000"
        bak2 = mem / ".git.bak.2000"
        bak1.mkdir()
        bak2.mkdir()
        (bak1 / "HEAD").write_text("ref", encoding="utf-8")

        removed = cleanup_memory_git(mem)
        assert removed == 2
        assert not bak1.exists()
        assert not bak2.exists()

    def test_cleanup_no_git_returns_zero(self, tmp_path):
        """没有 .git 目录时返回 0。"""
        mem = tmp_path / "memory"
        mem.mkdir()
        assert cleanup_memory_git(mem) == 0
