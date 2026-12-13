"""Memory tool tests (v3) - action=store/find/read/update/delete/list/stat/consolidate。

v3 数据模型：entries/{type}/{name}.md，定位键是全局唯一的 name（slug）。
type ∈ {fact, preference, skill, reference}，旧的 memory_type/topic/skill_name 已废弃。
"""


from core.tools import get_tool_by_name


def _memory_tool(tools):
    return get_tool_by_name(tools, "memory")


class TestMemoryToolStore:
    """store：按 type + name（缺省由 title 派生）写入。"""

    def test_store_fact(self, tools, test_workspace):
        result = _memory_tool(tools).execute(
            action="store",
            memory_type="fact",
            name="rest-api",
            title="REST API Design",
            description="Use plural nouns for resource names",
            content="## Rules\n- use plural nouns",
            tags=["api", "rest"],
            source="user",
        )
        assert not result.error
        assert "Stored fact 'rest-api'" in result.output

    def test_store_derives_name_from_title(self, tools, test_workspace):
        result = _memory_tool(tools).execute(
            action="store", memory_type="skill", title="Python Async", content="use asyncio"
        )
        assert not result.error
        assert "'python-async'" in result.output

    def test_find_partial_match_is_labeled(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="ab",
                  title="alpha beta", content="body")
        result = t.execute(action="find", query="alpha beta nosuchterm")
        assert "partial matches" in result.output
        assert "No entry matched all terms" in result.output

    def test_find_archived_result_is_labeled(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="gone",
                  title="Gone", content="body")
        t.execute(action="archive", name="gone")
        result = t.execute(action="find", query="gone", status="archived")
        assert "[fact/archived]" in result.output

    def test_update_writes_audit_journal(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="aud", title="A", content="v1")
        t.execute(action="update", name="aud", content="v2")
        keys = [r.get("key", "") for r in t.journal._read_records()]
        assert any(k.startswith("update:aud:") for k in keys)

    def test_store_chinese_title_hash_name(self, tools, test_workspace):
        result = _memory_tool(tools).execute(
            action="store", memory_type="preference", title="用户偏好简洁回复", content="用简洁中文回复"
        )
        assert not result.error
        assert "memory-" in result.output

    def test_store_replaces_same_name(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="same", title="V1", content="v1")
        result = t.execute(action="store", memory_type="fact", name="same", title="V2", content="v2")
        assert not result.error
        assert "Updated fact 'same'" in result.output

    def test_store_rejects_status(self, tools, test_workspace):
        result = _memory_tool(tools).execute(
            action="store", memory_type="fact", name="status-probe",
            title="X", content="Y", status="archived",
        )
        assert result.error
        assert "status is not supported for store" in result.output

    def test_store_missing_type(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="store", title="X", content="Y")
        assert result.error
        assert "type is required" in result.output

    def test_store_existing_without_type_infers_type(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="same", title="V1", content="v1")
        result = t.execute(action="store", name="same", description="only description")
        assert not result.error
        assert "Updated fact 'same'" in result.output

    def test_find_archived_entry_gives_restore_hint(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="archived-probe",
                  title="Archive probe", content="body")
        t.execute(action="archive", name="archived-probe")
        result = t.execute(action="find", query="archived-probe")
        assert not result.error
        assert "archived entry" in result.output
        assert "restore" in result.output

    def test_restore_preserves_stale_status(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="stale-probe",
                  title="Stale probe", content="body")
        t.execute(action="update", name="stale-probe", status="stale")
        t.execute(action="archive", name="stale-probe")
        t.execute(action="restore", name="stale-probe")
        result = t.execute(action="read", name="stale-probe")
        assert not result.error
        assert 'status: "stale"' in result.output

    def test_store_invalid_type(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="store", memory_type="bogus", title="X", content="Y")
        assert result.error
        assert "Unknown memory type" in result.output

    def test_store_rejects_space_and_underscore_name(self, tools, test_workspace):
        t = _memory_tool(tools)
        for bad in ("zz mt space", "zz_mt_underscore"):
            result = t.execute(action="store", memory_type="fact", name=bad,
                               title="X", content="Y")
            assert result.error
            assert "kebab-case" in result.output

    def test_name_is_normalized_across_actions(self, tools, test_workspace):
        """显式大写 name 在 store 后，read/update/delete 用同一字符串仍能命中。"""
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="ZZ-Up", title="Up", content="v1")
        read = t.execute(action="read", name="ZZ-Up")
        assert not read.error and "zz-up" in read.output
        updated = t.execute(action="update", name="ZZ-Up", content="v2")
        assert not updated.error
        deleted = t.execute(action="delete", name="ZZ-Up")
        assert not deleted.error

    def test_store_reject_uuid_name(self, tools, test_workspace):
        result = _memory_tool(tools).execute(
            action="store", memory_type="fact", name="550e8400-e29b-41d4-a716-446655440000",
            title="X", content="Y",
        )
        assert result.error
        assert "meaningful" in result.output

    def test_store_reject_path_traversal_name(self, tools, test_workspace):
        for evil in ("..", "../../../evil", "a/../b", "C:\\Users\\evil", "C:/Users/evil"):
            result = _memory_tool(tools).execute(
                action="store", memory_type="fact", name=evil, title="X", content="Y"
            )
            assert result.error, f"name={evil!r} 应被拒绝"

    def test_store_global_name_uniqueness(self, tools, test_workspace):
        """同一 name 不能跨类型复用。"""
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="dup", title="A", content="x")
        result = t.execute(action="store", memory_type="skill", name="dup", title="B", content="y")
        assert result.error
        assert "globally unique" in result.output


class TestMemoryToolFind:
    def test_find_matches_body_text(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="body-probe",
                  title="Body Probe", content="only-in-body ZEBRAQUOKKA7788")
        result = t.execute(action="find", query="ZEBRAQUOKKA7788")
        assert not result.error
        assert "body-probe" in result.output
    """find：frontmatter 关键词召回（name/title/description/tags/refs）。"""

    def test_find_by_title_keyword(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(
            action="store", memory_type="fact", name="k8s-guide", title="Kubernetes Deploy Guide",
            description="Deploy apps to kubernetes clusters", content="steps", tags=["k8s"],
        )
        result = t.execute(action="find", query="kubernetes")
        assert not result.error
        assert "[fact]" in result.output
        assert "Kubernetes Deploy Guide" in result.output
        assert "name: k8s-guide" in result.output

    def test_find_by_tag_and_case_insensitive(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="x", title="X Entry", content="c", tags=["FastAPI"])
        result = t.execute(action="find", query="FASTAPI")
        assert not result.error
        assert "[fact]" in result.output

    def test_find_multi_keyword(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="skill", name="svg-check", title="SVG 校验",
                  content="交付前跑 verify_geometry 与 self_check")
        result = t.execute(action="find", query="SVG 校验")
        assert not result.error
        assert "svg-check" in result.output

    def test_find_type_filter(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="dep-fact", title="Deploy Fact",
                  description="blue-green deploy pipeline", content="x")
        t.execute(action="store", memory_type="skill", name="dep-skill", title="Deploy Skill",
                  description="blue-green deploy for prod", content="x")
        result = t.execute(action="find", query="deploy", memory_type="skill")
        assert not result.error
        assert "[skill]" in result.output
        assert "[fact]" not in result.output

    def test_find_no_result(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="find", query="nonexistent-xyz-9182")
        assert not result.error
        assert "No memory matches" in result.output

    def test_find_missing_query(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="find")
        assert result.error
        assert "query is required" in result.output

    def test_find_does_not_increment_usage(self, tools, test_workspace):
        """find 只检索不递增 usage（真实使用以 read 为准）。"""
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="counter", title="C", content="body")
        t.execute(action="find", query="counter")
        result = t.execute(action="find", query="counter")
        assert "uses: 0" in result.output


class TestMemoryToolReadUpdateDelete:
    def test_read_increments_usage(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="counter", title="C", content="the body text")
        result = t.execute(action="read", name="counter")
        assert not result.error
        assert "the body text" in result.output
        # read 后 usage 从 0 → 1
        find = t.execute(action="find", query="counter")
        assert "uses: 1" in find.output

    def test_read_missing_name(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="read")
        assert result.error
        assert "name is required" in result.output

    def test_read_unknown_name(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="read", name="does-not-exist")
        assert result.error
        assert "no memory entry named" in result.output

    def test_update_entry(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="up", title="Old", content="v1")
        result = t.execute(action="update", name="up", title="New", content="v2")
        assert not result.error
        assert "Updated 'up'" in result.output
        read = t.execute(action="read", name="up")
        assert "v2" in read.output
        assert "v1" not in read.output

    def test_update_missing_name(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="update", content="x")
        assert result.error
        assert "name is required" in result.output

    def test_delete_entry(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="del", title="X", content="y")
        result = t.execute(action="delete", name="del")
        assert not result.error
        assert "Deleted fact 'del'" in result.output
        # 删除后 find 不到
        assert "No memory matches" in t.execute(action="find", query="del").output

    def test_delete_missing_name(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="delete")
        assert result.error
        assert "name is required" in result.output


class TestMemoryToolListStat:
    def test_list_entries(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="one", title="One Entry", content="x")
        result = t.execute(action="list")
        assert not result.error
        assert "1 memory entry" in result.output
        assert "One Entry" in result.output

    def test_list_empty(self, tools, test_workspace):
        result = _memory_tool(tools).execute(action="list")
        assert not result.error
        assert "No memory entries." in result.output

    def test_stat_shows_counts(self, tools, test_workspace):
        t = _memory_tool(tools)
        t.execute(action="store", memory_type="fact", name="f", title="F", content="x")
        result = t.execute(action="stat")
        assert not result.error
        assert "entries: 1" in result.output
        assert "fact: 1" in result.output


class TestMemoryToolConsolidate:
    def test_consolidate_delegates(self, monkeypatch, tools, test_workspace):
        """consolidate 动作委托 core.memory.memory_service.consolidate_all（方法内 import）。"""
        from core.memory import memory_pipeline

        fake_result = {
            "processed": 2,
            "applied": [{"op": "store", "name": "a"}, {"op": "update", "name": "b"}],
            "archived": [],
            "pending_after": 0,
        }
        monkeypatch.setattr(memory_pipeline, "run_consolidation", lambda *a, **kw: fake_result)

        result = _memory_tool(tools).execute(action="consolidate")
        assert not result.error
        assert "test-workspace" in result.output
        assert "1 stored, 1 updated" in result.output
        assert "0 archived" in result.output

    def test_consolidate_no_workspaces(self, monkeypatch, tools, test_workspace):
        from core.memory import memory_pipeline

        monkeypatch.setattr(memory_pipeline, "run_consolidation", lambda *a, **kw: {})
        result = _memory_tool(tools).execute(action="consolidate")
        assert not result.error
        assert "No workspace memory to consolidate." in result.output
