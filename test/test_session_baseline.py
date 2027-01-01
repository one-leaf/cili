"""统一基线（baseline.jsonl）与 SessionRunner 生命周期测试。

覆盖记录 schema/读写、变化比较、SessionStore 基线生命周期、runner 采集/恢复/
attach/fork/clear 与 persist 边界。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.session import baseline
from core.session.session import SessionStore
from test.support import make_dgx_config


def _schema(name: str) -> dict:
    return {"name": name, "description": f"{name} tool", "input_schema": {"type": "object"}}


class _FakeTool:
    """最小工具替身：满足可见性/schema 生成所需字段。"""

    description = "fake tool"
    prompt_snippet = "fake"

    def __init__(self, name: str):
        self.name = name

    def to_schema(self):
        return _schema(self.name)

    def set_interface_profile(self, profile):
        pass


def _fake_tools(names):
    def _create(*args, **kwargs):
        return [_FakeTool(n) for n in names]
    return _create


def _make_master(tmp_path, *, session=None, tools=None):
    from core.session.session_runner import SessionRunner

    if session is None:
        session = SessionStore.create_new_session(tmp_path / "sessions", "S")
    config = make_dgx_config("anthropic")
    with patch("core.session.session_runner.create_llm_client", return_value=MagicMock()), \
         patch("core.session.session_runner.create_tools", side_effect=_fake_tools(tools or [])):
        runner = SessionRunner(
            config, role="master", cwd=str(tmp_path),
            workspace_uuid="test-workspace", initial_session=session,
        )
    return runner, session


def _runner_worker(tmp_path, *, session_dir=None):
    from core.session.session_runner import SessionRunner

    config = make_dgx_config("anthropic")
    with patch("core.session.session_runner.create_llm_client", return_value=MagicMock()), \
         patch("core.session.session_runner.create_tools", return_value=[]):
        return SessionRunner(
            config, role="worker", task="t", exec_id="exec_b1",
            session_dir=session_dir, workspace_uuid="test-workspace",
            cwd=str(tmp_path),
        )


# ─── 记录 schema / 规范化 / 比较 ─────────────────────────────────────


class TestRecordSchema:
    def test_make_record_shape(self):
        state = {
            "system": "SYS",
            "tools": [{"name": "bash"}],
            "user_blocks": [{"kind": "project_instructions", "text": "R"}],
        }
        rec = baseline.make_record(state, {"model": "m", "base_url": "u", "interface": "web"})
        assert rec["type"] == "baseline"
        assert rec["version"] == 1
        assert rec["id"].startswith("bl_")
        assert rec["timestamp"]
        assert rec["request"] == {
            "model": "m", "base_url": "u", "interface": "web",
            "model_ref": "", "protocol": "", "reasoning": "", "model_type": "",
            "max_output_tokens": 0, "max_context_tokens": 0, "cache_control": "",
        }
        # 字符串 system 归一为列表；未知字段丢弃
        assert rec["state"] == {
            "system": ["SYS"],
            "tools": [{"name": "bash"}],
            "user_blocks": [{"kind": "project_instructions", "text": "R"}],
        }

    def test_request_extended_fields_and_coercion(self):
        state = {"system": ["S"], "tools": [], "user_blocks": []}
        req = {
            "model": "deepseek-chat", "base_url": "https://api.example.com",
            "interface": "web", "model_ref": "ds/chat",
            "protocol": "openai", "reasoning": "high", "model_type": "reasoning",
            "max_output_tokens": 8192, "max_context_tokens": 128000,
            "cache_control": "auto", "unknown": "drop-me",
        }
        rec = baseline.make_record(state, req)
        assert rec["request"] == {k: v for k, v in req.items() if k != "unknown"}
        # 旧记录缺字段：归一化补默认值；非法数值不抛错
        old = {"model": "m"}
        assert baseline.normalize_request(old) == {
            "model": "m", "base_url": "", "interface": "",
            "model_ref": "", "protocol": "", "reasoning": "", "model_type": "",
            "max_output_tokens": 0, "max_context_tokens": 0, "cache_control": "",
        }
        bad = baseline.normalize_request({
            "max_output_tokens": "not-a-number",
            "max_context_tokens": True,
        })
        assert bad["max_output_tokens"] == 0
        assert bad["max_context_tokens"] == 0

    def test_normalize_state_rejects_bad_types(self):
        state = baseline.normalize_state({
            "system": 123, "tools": "x", "user_blocks": ["bad", {"kind": "k"}],
            "extra": 1,
        })
        assert state == {
            "system": [],
            "tools": [],
            "user_blocks": [{"kind": "k", "text": ""}],
        }

    def test_canonical_state_dict_order_insensitive_list_order_sensitive(self):
        a = {"system": ["A", "B"], "tools": [{"name": "x", "description": "d"}], "user_blocks": []}
        b = {"user_blocks": [], "tools": [{"description": "d", "name": "x"}], "system": ["A", "B"]}
        c = {"system": ["B", "A"], "tools": a["tools"], "user_blocks": []}
        assert baseline.canonical_state(a) == baseline.canonical_state(b)
        assert baseline.canonical_state(a) != baseline.canonical_state(c)

    def test_record_changed(self):
        state = {"system": ["S"], "tools": [], "user_blocks": []}
        req = {"model": "m", "base_url": "u", "interface": "web"}
        rec = baseline.make_record(state, req)
        assert baseline.record_changed(rec, state, req) is False
        assert baseline.record_changed(None, state, req) is True
        # 内容变化
        changed = {"system": ["S2"], "tools": [], "user_blocks": []}
        assert baseline.record_changed(rec, changed, req) is True
        # 顺序变化
        reordered = {"system": ["S"], "tools": [{"name": "a"}, {"name": "b"}], "user_blocks": []}
        rec2 = baseline.make_record(reordered, req)
        reordered2 = {"system": ["S"], "tools": [{"name": "b"}, {"name": "a"}], "user_blocks": []}
        assert baseline.record_changed(rec2, reordered2, req) is True
        # 请求身份变化（模型/接口）
        assert baseline.record_changed(rec, state, dict(req, model="m2")) is True
        assert baseline.record_changed(rec, state, dict(req, interface="qq")) is True
        # 模型配置参数变化也触发新基线
        for key, value in (
            ("model_ref", "p/m2"), ("protocol", "openai"),
            ("reasoning", "high"), ("model_type", "chat"),
            ("max_output_tokens", 8192), ("max_context_tokens", 128000),
            ("cache_control", "false"),
        ):
            assert baseline.record_changed(rec, state, dict(req, **{key: value})) is True

    def test_state_fingerprint_changes_with_state(self):
        a = {"system": ["S"], "tools": [], "user_blocks": []}
        b = {"system": ["S2"], "tools": [], "user_blocks": []}
        assert baseline.state_fingerprint(a) == baseline.state_fingerprint(a)
        assert baseline.state_fingerprint(a) != baseline.state_fingerprint(b)

    def test_parse_record_validation(self):
        good = baseline.make_record(
            {"system": ["S"], "tools": [], "user_blocks": []}, {}
        )
        assert baseline.parse_record(good)["id"] == good["id"]
        assert baseline.parse_record(dict(good, type="other")) is None
        assert baseline.parse_record(dict(good, version=2)) is None
        bad_state = dict(good, state={"system": "not-list", "tools": [], "user_blocks": []})
        assert baseline.parse_record(bad_state) is None
        assert baseline.parse_record("{not json") is None
        # 缺 id 自动补齐
        no_id = dict(good)
        no_id.pop("id")
        parsed = baseline.parse_record(no_id)
        assert parsed["id"].startswith("bl_")


class TestAfterMessageId:
    def test_make_and_normalize(self):
        state = {"system": ["S"], "tools": [], "user_blocks": []}
        rec = baseline.make_record(state, {"model": "m"}, after_message_id="m1")
        assert rec["after_message_id"] == "m1"
        empty = baseline.make_record(state, {"model": "m"})
        assert empty["after_message_id"] is None

        # 旧记录无该字段：保持缺失（按最新处理）；旧 after_seq 忽略
        old = baseline.make_record(state, {"model": "m"})
        old.pop("after_message_id")
        old["after_seq"] = 12
        norm = baseline.normalize_record(old)
        assert "after_message_id" not in norm
        assert "after_seq" not in norm
        bad = dict(old, after_message_id=123)
        assert baseline.normalize_record(bad)["after_message_id"] is None

    def test_ensure_baseline_record_tracks_last_context_message(self, tmp_path):
        runner, session = _make_master(tmp_path)
        first = runner.ensure_baseline_record()
        assert first["after_message_id"] is None

        runner.add_message("user", "hello")
        runner.add_message("assistant", "world")
        session.save(force=True)
        last_id = session.messages[-1]["meta"]["id"]
        runner._build_user_layer_blocks = lambda: [{"kind": "x", "text": "T"}]
        second = runner.ensure_baseline_record()
        assert second["id"] != first["id"]
        assert second["after_message_id"] == last_id


class TestBaselineFileIO:
    def test_append_and_read_last(self, tmp_path):
        path = tmp_path / "sessions" / "s1" / "baseline.jsonl"
        states = [
            {"system": ["S1"], "tools": [], "user_blocks": []},
            {"system": ["S2"], "tools": [], "user_blocks": []},
        ]
        records = [baseline.make_record(s, {"model": "m"}) for s in states]
        for rec in records:
            baseline.append_record(path, rec)

        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2  # 每行完整快照，非 delta
        assert all('"type": "baseline"' in line for line in lines)
        last = baseline.read_last_valid_record(path)
        assert last["id"] == records[-1]["id"]
        assert last["state"]["system"] == ["S2"]

    def test_missing_empty_corrupt_fallbacks(self, tmp_path):
        path = tmp_path / "baseline.jsonl"
        assert baseline.read_last_valid_record(path) is None
        path.write_text("", encoding="utf-8")
        assert baseline.read_last_valid_record(path) is None

        rec = baseline.make_record(
            {"system": ["S"], "tools": [], "user_blocks": []}, {"model": "m"}
        )
        bad_type = dict(rec, id="bl_bad1", type="other")
        bad_version = dict(rec, id="bl_bad2", version=9)
        path.write_text(
            "\n".join([
                '{"type": "baseline", "version": 1, "state": {"system": ["S"], "tools": [], "user_blocks": []}}',
                __import__("json").dumps(bad_type),
                __import__("json").dumps(bad_version),
                "{broken tail",
            ]) + "\n",
            encoding="utf-8",
        )
        # 只认合法记录，损坏/非法尾行回退到上一条有效
        last = baseline.read_last_valid_record(path)
        assert last is not None
        assert last["state"]["system"] == ["S"]
        assert last["id"].startswith("bl_")


# ─── SessionStore 基线生命周期 ───────────────────────────────────────


class TestSessionStoreBaseline:
    def test_append_read_clear_copy(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        src = SessionStore.create_new_session(sessions_dir, "src")
        rec = baseline.make_record(
            {"system": ["S"], "tools": [], "user_blocks": []}, {"model": "m"}
        )
        src.append_baseline_record(rec)
        assert src.last_baseline_record()["id"] == rec["id"]

        # copy_baseline_to：目标会话获得同一文件
        dst = SessionStore.create_new_session(sessions_dir, "dst")
        src.copy_baseline_to(dst.session_dir)
        assert (dst.session_dir / "baseline.jsonl").exists()
        assert dst.last_baseline_record()["id"] == rec["id"]

        # 无基线源 no-op
        empty = SessionStore.create_new_session(sessions_dir, "empty")
        empty.copy_baseline_to(dst.session_dir)
        assert dst.last_baseline_record()["id"] == rec["id"]

        # clear 删除基线并清派生 metadata，保留会话配置
        src.metadata["model_ref"] = "dgx/dgx"
        src.metadata["context_overhead"] = {"overhead_tokens": 10}
        src.metadata["last_server_usage"] = {"total_tokens": 5}
        src.clear()
        assert not (src.session_dir / "baseline.jsonl").exists()
        assert src.last_baseline_record() is None
        assert "context_overhead" not in src.metadata
        assert "last_server_usage" not in src.metadata
        assert src.metadata["model_ref"] == "dgx/dgx"

    def test_revert_does_not_touch_baseline(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sm = SessionStore.create_new_session(sessions_dir, "S")
        sm.add_message("user", "q1", flush=True)
        sm.add_message("assistant", "a1", flush=True)
        rec = baseline.make_record(
            {"system": ["S"], "tools": [], "user_blocks": []}, {"model": "m"}
        )
        sm.append_baseline_record(rec)
        raw_before = (sm.session_dir / "baseline.jsonl").read_bytes()

        sm.revert_to_message(sm.messages[0]["meta"]["id"])

        assert (sm.session_dir / "baseline.jsonl").read_bytes() == raw_before
        assert sm.last_baseline_record()["id"] == rec["id"]


# ─── SessionRunner 采集 / 辅助 / 生命周期 ────────────────────────────


class TestEnsureBaseline:
    def test_collect_includes_model_config_and_change_appends(self, tmp_path):
        runner, session = _make_master(tmp_path)
        runner.client.model_name = "dgx"
        runner.client.base_url = "http://192.168.3.3:8080"
        req = runner.collect_baseline_request()
        assert req == {
            "model": "dgx",
            "base_url": "http://192.168.3.3:8080",
            "interface": "",
            "model_ref": "dgx/dgx",
            "protocol": "anthropic",
            "reasoning": "off",
            "model_type": "reasoning",
            "max_output_tokens": 4096,
            "max_context_tokens": 256000,
            "cache_control": "auto",
        }
        first = runner.ensure_baseline_record()
        assert first["request"] == req
        # 同一模型/端点但推理档位变化 → 追加新基线并记录新参数
        runner.model.reasoning = "high"
        second = runner.ensure_baseline_record()
        assert second["id"] != first["id"]
        assert second["request"]["reasoning"] == "high"
        assert len(
            (session.session_dir / "baseline.jsonl").read_text(encoding="utf-8").splitlines()
        ) == 2

    def test_first_append_then_idempotent_then_change(self, tmp_path):
        runner, session = _make_master(tmp_path)
        path = session.session_dir / "baseline.jsonl"

        first = runner.ensure_baseline_record()
        assert baseline.is_valid_record(first)
        assert len(path.read_text(encoding="utf-8").splitlines()) == 1
        # 状态未变 → 复用同一记录，不追加
        second = runner.ensure_baseline_record()
        assert second["id"] == first["id"]
        assert len(path.read_text(encoding="utf-8").splitlines()) == 1

        # user_blocks 变化 → 追加新记录
        runner._build_user_layer_blocks = lambda: [
            {"kind": "project_instructions", "text": "<system-reminder>新规则</system-reminder>"}
        ]
        third = runner.ensure_baseline_record()
        assert third["id"] != first["id"]
        assert third["state"]["user_blocks"][0]["kind"] == "project_instructions"
        assert len(path.read_text(encoding="utf-8").splitlines()) == 2

    def test_persist_false_with_session_neither_writes_nor_updates_last(self, tmp_path):
        runner, session = _make_master(tmp_path)
        path = session.session_dir / "baseline.jsonl"

        rec = runner.ensure_baseline_record(persist=False)
        assert baseline.is_valid_record(rec)
        assert not path.exists()
        assert runner._last_baseline_record is None

        written = runner.ensure_baseline_record()
        assert written["id"] != rec["id"]
        assert path.exists()
        assert len(path.read_text(encoding="utf-8").splitlines()) == 1

    def test_write_failure_keeps_old_last_and_retries(self, tmp_path):
        runner, session = _make_master(tmp_path)
        calls = []
        original = session.append_baseline_record

        def flaky(record):
            calls.append(record)
            if len(calls) == 1:
                raise OSError("disk full")
            original(record)

        session.append_baseline_record = flaky
        first = runner.ensure_baseline_record()
        assert len(calls) == 1
        assert runner._last_baseline_record is None
        assert session.last_baseline_record() is None

        second = runner.ensure_baseline_record()
        assert len(calls) == 2
        assert second["id"] != first["id"]
        assert runner._last_baseline_record["id"] == second["id"]
        assert session.last_baseline_record()["id"] == second["id"]

    def test_memory_only_without_session(self, tmp_path):
        runner = _runner_worker(tmp_path)
        assert getattr(runner, "session", None) is None
        first = runner.ensure_baseline_record()
        assert baseline.is_valid_record(first)
        second = runner.ensure_baseline_record()
        assert second["id"] == first["id"]
        runner._build_user_layer_blocks = lambda: [{"kind": "x", "text": "T"}]
        third = runner.ensure_baseline_record()
        assert third["id"] != first["id"]
        assert third["state"]["user_blocks"] == [{"kind": "x", "text": "T"}]

    def test_memory_only_persist_false_updates_last(self, tmp_path):
        """无 session 时 persist 参数无落盘语义，正常更新内存 last。"""
        runner = _runner_worker(tmp_path)
        rec = runner.ensure_baseline_record(persist=False)
        assert runner._last_baseline_record["id"] == rec["id"]


class TestAuxBaselineAndOverhead:
    def test_last_reads_disk_and_ephemeral_does_not_write(self, tmp_path):
        runner, session = _make_master(tmp_path)
        rec = runner.ensure_baseline_record()
        path = session.session_dir / "baseline.jsonl"
        before = path.read_text(encoding="utf-8")

        runner._last_baseline_record = None
        assert runner.last_baseline_for_aux()["id"] == rec["id"]
        assert runner._last_baseline_record["id"] == rec["id"]

        eph = runner.ephemeral_baseline_record()
        assert eph["id"] != rec["id"]
        assert path.read_text(encoding="utf-8") == before
        assert runner._last_baseline_record["id"] == rec["id"]

    def test_baseline_for_aux_matches_model_and_ephemeral_when_mismatch(self, tmp_path):
        runner, session = _make_master(tmp_path)
        rec = runner.ensure_baseline_record()
        assert runner.baseline_for_aux()["id"] == rec["id"]

        other = SimpleNamespace(model_name="other-model", base_url="https://other")
        runner.client = other
        before = (session.session_dir / "baseline.jsonl").read_text(encoding="utf-8")
        fresh = runner.baseline_for_aux()
        assert fresh["id"] != rec["id"]
        assert fresh["request"]["model"] == "other-model"
        assert (session.session_dir / "baseline.jsonl").read_text(encoding="utf-8") == before
        assert runner._last_baseline_record["id"] == rec["id"]

    def test_prompt_overhead_uses_baseline_state(self, tmp_path):
        runner, session = _make_master(tmp_path)
        runner._build_user_layer_blocks = lambda: [
            {"kind": "project_instructions", "text": "规则" * 20}
        ]
        rec = runner.ensure_baseline_record()
        expected = baseline.overhead_breakdown(rec["state"])
        assert runner.executor._prompt_overhead_tokens(rec) == expected["overhead_tokens"]
        assert expected["baseline_context_tokens"] > 0
        # 有合法 record 时不依赖 _build_system_prompt
        runner._build_system_prompt = MagicMock(side_effect=AssertionError("不应渲染"))
        assert runner.executor._prompt_overhead_tokens(rec) == expected["overhead_tokens"]

    def test_context_overhead_derived_from_baseline_not_metadata(self, tmp_path):
        runner, session = _make_master(tmp_path)
        rec = runner.ensure_baseline_record()
        expected = baseline.overhead_breakdown(rec["state"])
        assert not hasattr(runner, "_snapshot_context_overhead")
        assert "context_overhead" not in session.metadata
        assert runner.executor._prompt_overhead_tokens(rec) == expected["overhead_tokens"]
        from core.session.session_format import BASELINE_FILE

        stored = baseline.read_last_valid_record(session.session_dir / BASELINE_FILE)
        assert stored["id"] == rec["id"]
        assert baseline.overhead_breakdown(stored["state"])["overhead_tokens"] == expected["overhead_tokens"]


class TestSessionBindingLifecycle:
    def test_restore_from_baseline_on_construct_and_attach(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        store = SessionStore.create_new_session(sessions_dir, "src")
        # 预置一条表明 temp 已激活的基线
        state = {
            "system": ["SYS"],
            "tools": [_schema("bash"), _schema("temp")],
            "user_blocks": [],
        }
        store.append_baseline_record(baseline.make_record(state, {}))
        runner, _ = _make_master(tmp_path, session=store, tools=["bash", "temp"])

        assert "temp" in {s["name"] for s in runner.tool_schemas}
        assert "temp" not in runner._deferred_names

        # attach 无基线新会话：旧激活清空，可见性重算无残留
        fresh = SessionStore.create_new_session(sessions_dir, "fresh")
        runner.attach_session(fresh)
        assert runner._activated_names == set()
        assert runner._last_baseline_record is None
        assert "temp" not in {s["name"] for s in runner.tool_schemas}
        assert "temp" in runner._deferred_names

        # 切回带基线的会话：恢复激活
        runner.attach_session(store)
        assert "temp" in runner._activated_names
        assert "temp" in {s["name"] for s in runner.tool_schemas}

    def test_activate_then_new_baseline_appends(self, tmp_path):
        runner, session = _make_master(tmp_path, tools=["bash", "temp"])
        rec1 = runner.ensure_baseline_record()
        assert "temp" not in {s["name"] for s in runner.tool_schemas}
        assert "temp" in runner._deferred_names

        runner._activate_tools(["temp"])
        assert "temp" in {s["name"] for s in runner.tool_schemas}
        assert "temp" not in runner._deferred_names

        rec2 = runner.ensure_baseline_record()
        assert rec2["id"] != rec1["id"]
        assert "temp" in baseline.active_names_from_state(rec2["state"])
        lines = (session.session_dir / "baseline.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2

    def test_attach_resets_request_state(self, tmp_path):
        runner, session = _make_master(tmp_path)
        runner._last_server_usage = {"total_tokens": 1}
        runner._last_request_prefix = {"baseline_id": "bl_x"}
        fresh = SessionStore.create_new_session(tmp_path / "sessions", "fresh")
        runner.attach_session(fresh)
        assert runner._last_server_usage is None
        assert runner._last_request_prefix is None

    def test_attach_rebinds_judge_session_dir(self, tmp_path):
        """切会话后判定器审计目录必须跟随，否则 judge 事件写进旧会话目录。"""
        runner, session = _make_master(tmp_path)
        fresh = SessionStore.create_new_session(tmp_path / "sessions", "fresh")
        runner.attach_session(fresh)
        assert runner.permission_judge.session_dir == fresh.session_dir
        runner.permission_judge._audit("asked", {"decision_id": "d1"}, {"source": "judge"})
        assert (fresh.session_dir / "approval_audit.jsonl").exists()
        assert not (session.session_dir / "approval_audit.jsonl").exists()

    def test_clear_then_bind_removes_activation(self, tmp_path):
        runner, session = _make_master(tmp_path, tools=["bash", "temp"])
        runner._activate_tools(["temp"])
        assert "temp" in {s["name"] for s in runner.tool_schemas}
        session.clear()
        runner._bind_session_runtime()
        assert runner._activated_names == set()
        assert "temp" not in {s["name"] for s in runner.tool_schemas}

    def test_fork_snapshot_copies_baseline_and_restores_activation(self, tmp_path):
        runner, session = _make_master(tmp_path, tools=["bash", "temp"])
        runner._activate_tools(["temp"])
        runner.ensure_baseline_record()
        runner.add_message("user", "hello")
        runner.add_message("assistant", "world")
        runner.session.save(force=True)

        with patch("core.session.session_runner.create_tools",
                   side_effect=_fake_tools(["bash", "temp"])), \
             patch("core.session.session_runner.create_llm_client",
                   return_value=MagicMock()):
            result = runner.fork_session(label="branch")
        assert result["mode"] == "snapshot"
        loaded = SessionStore.load_session(result["session_id"], runner.sessions_dir)
        assert loaded is not None
        assert (loaded.session_dir / "baseline.jsonl").exists()
        last = loaded.last_baseline_record()
        assert baseline.is_valid_record(last)
        assert "temp" in baseline.active_names_from_state(last["state"])

    def test_prepare_messages_resolves_record_readonly(self, tmp_path):
        runner, session = _make_master(tmp_path)
        runner.add_message("user", "hello")
        runner._build_user_layer_blocks = lambda: [{"kind": "x", "text": "BLOCK"}]
        record = runner.ensure_baseline_record()
        runner._last_baseline_record = None
        path = session.session_dir / "baseline.jsonl"
        before = path.read_text(encoding="utf-8")

        messages = runner._prepare_messages_for_llm()
        assert path.read_text(encoding="utf-8") == before  # 只读，不追加
        first_texts = [getattr(b, "text", "") for b in messages[0].content]
        assert first_texts[:2] == ["BLOCK", "hello"]
        assert runner._last_baseline_record["id"] == record["id"]
