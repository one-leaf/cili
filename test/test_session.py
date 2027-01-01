"""会话管理测试 - 使用 SessionStore"""

from pathlib import Path

from core.session.session import SessionStore


class TestSessionManagement:
    """会话管理功能测试"""

    def test_session_creation(self, test_workspace):
        """测试会话创建"""
        sessions_dir = Path(test_workspace) / ".sessions"
        session = SessionStore.create_new_session(sessions_dir, "Test")
        sessions = SessionStore.list_sessions(sessions_dir)
        assert len(sessions) >= 1
        assert sessions[0]["session_id"] == session.session_id

    def test_session_new(self, test_workspace):
        """测试创建新会话"""
        sessions_dir = Path(test_workspace) / ".sessions_new"
        SessionStore.create_new_session(sessions_dir, "Session 1")
        initial_count = len(SessionStore.list_sessions(sessions_dir))

        SessionStore.create_new_session(sessions_dir, "Test Session")
        sessions = SessionStore.list_sessions(sessions_dir)
        assert len(sessions) == initial_count + 1
        assert any(s["name"] == "Test Session" for s in sessions)

    def test_session_messages(self, test_workspace):
        """测试会话消息管理"""
        sessions_dir = Path(test_workspace) / ".sessions_msgs"
        session = SessionStore.create_new_session(sessions_dir, "Msg Test")

        session.add_message("user", "Hello")
        session.add_message("assistant", [{"type": "text", "text": "Hi!"}])

        assert session.get_message_count() == 2
        messages = session.messages
        assert messages[0]["role"] == "user"
        assert messages[1]["role"] == "assistant"

    def test_session_persistence(self, test_workspace):
        """测试会话持久化"""
        sessions_dir = Path(test_workspace) / ".sessions_persist"

        # 创建会话并添加消息
        session1 = SessionStore.create_new_session(sessions_dir, "Persist Test")
        session1.add_message("user", "Test message")
        session1.save()
        session_id = session1.session_id

        # 从磁盘加载（模拟重启）
        session2 = SessionStore.load_session(session_id, sessions_dir)
        assert session2 is not None
        assert session2.get_message_count() == 1

        # 列出会话应该能找到
        sessions = SessionStore.list_sessions(sessions_dir)
        assert any(s["session_id"] == session_id for s in sessions)

    def test_session_delete(self, test_workspace):
        """测试会话删除"""
        sessions_dir = Path(test_workspace) / ".sessions_del"
        session = SessionStore.create_new_session(sessions_dir, "To Delete")
        session_id = session.session_id

        initial_count = len(SessionStore.list_sessions(sessions_dir))
        session.delete()
        sessions = SessionStore.list_sessions(sessions_dir)

        assert len(sessions) == initial_count - 1
        assert not any(s["session_id"] == session_id for s in sessions)

    def test_session_clear(self, test_workspace):
        """测试清空会话"""
        sessions_dir = Path(test_workspace) / ".sessions_clear"
        session = SessionStore.create_new_session(sessions_dir, "Clear Test")
        session.add_message("user", "Message 1")
        session.add_message("user", "Message 2")

        assert session.get_message_count() == 2

        session.clear()
        assert session.get_message_count() == 0

    def test_valid_messages_filter(self, test_workspace):
        """测试有效消息过滤（消息级别 _meta.valid=False）"""
        sessions_dir = Path(test_workspace) / ".sessions_filter"
        session = SessionStore.create_new_session(sessions_dir, "Filter Test")

        session.add_message("user", "Hello")
        session.add_message("assistant", [
            {"type": "thinking", "thinking": "Let me think..."},
            {"type": "text", "text": "Response"},
        ], meta={"valid": False})  # 整条消息无效
        session.add_message("assistant", "Valid response")

        valid = session.get_valid_messages()
        assert len(valid) == 2  # user + last assistant
        assert valid[0]["content"] == "Hello"
        assert valid[1]["content"] == "Valid response"

    def test_usage_tracking(self, test_workspace):
        """测试使用量追踪"""
        sessions_dir = Path(test_workspace) / ".sessions_usage"
        session = SessionStore.create_new_session(sessions_dir, "Usage Test")

        session.update_usage(input_tokens=100, output_tokens=50, api_calls=1)
        session.update_usage(input_tokens=200, output_tokens=100, api_calls=1)

        usage = session.get_usage()
        assert usage["input_tokens"] == 300
        assert usage["output_tokens"] == 150
        assert usage["api_calls"] == 2

    def test_usage_legacy_timestamps_stripped(self, test_workspace):
        """旧版 first_token_time/last_token_time 字段读出时剥离，不再参与计速。"""
        sessions_dir = Path(test_workspace) / ".sessions_legacy_usage"
        session = SessionStore.create_new_session(sessions_dir, "Legacy Test")
        session.metadata["usage"] = {
            "input_tokens": 100,
            "output_tokens": 50,
            "api_calls": 1,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "first_token_time": 1000.0,
            "last_token_time": 1010.0,
        }

        usage = session.get_usage()
        assert "first_token_time" not in usage
        assert "last_token_time" not in usage
        assert usage["input_tokens"] == 100

    def test_rename_session(self, test_workspace):
        """测试会话重命名"""
        sessions_dir = Path(test_workspace) / ".sessions_rename"
        session = SessionStore.create_new_session(sessions_dir, "Old Name")

        session.rename("New Name")
        assert session.name == "New Name"

        session.save()
        loaded = SessionStore.load_session(session.session_id, sessions_dir)
        assert loaded.name == "New Name"


class TestCopySemantics:
    """C2: get_usage()/to_dict() 返回副本，调用方修改不污染内部状态。"""

    def test_get_usage_returns_copy(self, test_workspace):
        """修改 get_usage() 返回值不影响内部 usage。"""
        sessions_dir = Path(test_workspace) / ".sessions_copy_usage"
        session = SessionStore.create_new_session(sessions_dir, "Copy Test")
        session.update_usage(input_tokens=100)

        usage = session.get_usage()
        usage["input_tokens"] = 9999
        assert session.get_usage()["input_tokens"] == 100

    def test_to_dict_returns_copy(self, test_workspace):
        """修改 to_dict() 返回值不影响内部 messages/metadata。"""
        sessions_dir = Path(test_workspace) / ".sessions_copy_dict"
        session = SessionStore.create_new_session(sessions_dir, "Copy Test")
        session.add_message("user", "Hello")

        d = session.to_dict()
        d["messages"].append({"role": "user", "content": "mutated"})
        d["metadata"]["usage"]["input_tokens"] = 12345

        assert session.get_message_count() == 1
        assert session.get_usage()["input_tokens"] == 0


class TestCacheInvalidation:
    """C1: 压缩等原地修改共享消息后，session valid 缓存必须失效重建。"""

    def test_invalidate_message_cache_rebuilds_valid_cache(self, runner):
        """agent 原地修改共享消息后，_invalidate_message_cache() 使缓存重建。"""
        sm = runner.session
        # 交互模式：runner.messages 与 sm.messages 是同一引用
        sm.add_message("user", "Hello")
        sm.add_message("assistant", "Hi")

        # 构建缓存
        assert sm.get_valid_messages()
        assert sm._messages_dirty is False

        # 模拟压缩原地改 _meta.valid（不经过 add_message）
        sm.messages[0]["_meta"] = {"valid": False}
        # 缓存未失效 → 仍返回旧快照
        assert len(sm.get_valid_messages()) == 2

        # 压缩入口调用 _invalidate_message_cache 后 → 重建
        runner._invalidate_message_cache()
        assert sm._messages_dirty is True
        assert len(sm.get_valid_messages()) == 1


class TestSessionDisplayName:
    """会话展示名（core/session.py::session_display_name）—— Web 与 QQ 共用的唯一一份。"""

    def test_placeholder_name_falls_back_to_preview(self):
        from core.session.session import session_display_name
        assert session_display_name("新会话", "帮我看下这个报错") == "帮我看下这个报错"

    def test_placeholder_without_preview_keeps_name(self):
        """刚建、还没说话的会话没有预览，此时「新会话」就是最准确的展示名。"""
        from core.session.session import session_display_name
        assert session_display_name("新会话", "") == "新会话"

    def test_explicit_name_wins_over_preview(self):
        from core.session.session import session_display_name
        assert session_display_name("我的项目", "随便一句话") == "我的项目"

    def test_empty_name_uses_preview(self):
        from core.session.session import session_display_name
        assert session_display_name("", "预览文本") == "预览文本"

    def test_all_empty_is_unnamed(self):
        from core.session.session import session_display_name
        assert session_display_name("", "") == "未命名"

    def test_whitespace_is_normalized(self):
        """浏览器原逻辑不 strip，空白预览会渲染出一个空白条目——这里规范化掉。"""
        from core.session.session import session_display_name
        assert session_display_name("  项目  ", "") == "项目"
        assert session_display_name("新会话", "   ") == "新会话"

    def test_none_inputs_are_tolerated(self):
        from core.session.session import session_display_name
        assert session_display_name(None, None) == "未命名"

    def test_list_sessions_exposes_display_name(self, tmp_path):
        """list_sessions 必须带上 display_name —— QQ 的 /session 直接用它。

        preview 由消息推导（meta.json 里是顶层 preview 字段，不是 metadata 里的），
        所以要真加一条 user 消息，不能直接塞 metadata。
        """
        from core.session.session import SessionStore
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        s = SessionStore.create_new_session(sessions_dir, "新会话")
        s.add_message("user", "第一句话", flush=False)
        s.save(force=True)

        listed = SessionStore.list_sessions(sessions_dir)
        assert listed
        assert listed[0]["preview"].startswith("第一句话")
        assert listed[0]["display_name"] == listed[0]["preview"]

    def test_list_sessions_order_is_deterministic(self, tmp_path):
        """同一秒创建的会话，排序必须稳定（否则「按序号切换」会切错）。"""
        from core.session.session import SessionStore
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        for name in ("甲", "乙", "丙"):
            SessionStore.create_new_session(sessions_dir, name).save(force=True)

        a = [s["session_id"] for s in SessionStore.list_sessions(sessions_dir)]
        b = [s["session_id"] for s in SessionStore.list_sessions(sessions_dir)]
        assert a == b


class TestPreviewFromMessages:
    """会话列表预览（core/session.py::preview_from_messages）——合成消息不算用户输入。"""

    def test_takes_last_user_text(self):
        from core.session.session import preview_from_messages
        msgs = [
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": "回复"},
            {"role": "user", "content": "最新一句"},
        ]
        assert preview_from_messages(msgs) == "最新一句"

    def test_skips_background_notification(self):
        """[子 Runner 完成通知] 等合成 user 消息不算输入，继续往前找。"""
        from core.session.session import preview_from_messages
        msgs = [
            {"role": "user", "content": "真正的输入"},
            {"role": "user", "content": "[子 Runner 完成通知] exec_id=x, status=completed",
             "_meta": {"background_notification": True}},
        ]
        assert preview_from_messages(msgs) == "真正的输入"

    def test_skips_loop_warning(self):
        """循环重复检测警告（交互/自主共用注入）是合成消息，不进预览。"""
        from core.session.session import preview_from_messages
        msgs = [
            {"role": "user", "content": "查看日志"},
            {"role": "user", "content": "## ⚠️ 操作重复警告 ...",
             "_meta": {"loop_warning": True}},
        ]
        assert preview_from_messages(msgs) == "查看日志"

    def test_notification_only_falls_back_empty(self):
        """只有通知消息时没有可用预览，返回空串（展示名回退会话名）。"""
        from core.session.session import preview_from_messages
        msgs = [{"role": "user", "content": "[子 Runner 完成通知] x",
                 "_meta": {"background_notification": True}}]
        assert preview_from_messages(msgs) == ""

    def test_block_content_takes_first_text(self):
        """content 为块列表时取第一个文本块（新消息正文块在最前）。"""
        from core.session.session import preview_from_messages
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "帮我看下", "_valid": True},
            {"type": "text", "text": "[Attachment] `uploads/a.png` (image)",
             "_meta": {"attachment": {"path": "uploads/a.png"}}},
        ]}]
        assert preview_from_messages(msgs) == "帮我看下"

    def test_skips_summary_and_error_notice(self):
        from core.session.session import preview_from_messages
        msgs = [
            {"role": "user", "content": "早先输入"},
            {"role": "user", "content": "摘要文本", "_meta": {"summary": True}},
            {"role": "user", "content": "错误提示", "_meta": {"error_notice": True}},
        ]
        assert preview_from_messages(msgs) == "早先输入"


class TestRealUserText:
    """real_user_text：messages[0] 只取真实输入，不取注入 block。"""

    def test_uses_real_input_block(self):
        from core.media.text_extract import real_user_text
        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "<memory>记忆</memory>"},
                {"type": "text", "text": "<project_instructions>规则</project_instructions>"},
                {"type": "text", "text": "帮我重构登录"},
            ],
            "_meta": {"injected_blocks": [0, 1], "real_input_block": 2},
        }
        assert real_user_text(msg) == "帮我重构登录"

    def test_falls_back_to_first_non_injected_block(self):
        from core.media.text_extract import real_user_text
        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "baseline"},
                {"type": "text", "text": "真实输入"},
                {"type": "text", "text": "<ide_opened_file>a.py</ide_opened_file>"},
            ],
            "_meta": {"user_layer_blocks": [0]},
        }
        assert real_user_text(msg) == "真实输入"

    def test_summary_message_returns_empty(self):
        from core.media.text_extract import real_user_text
        msg = {"role": "user", "content": "摘要", "_meta": {"summary": True}}
        assert real_user_text(msg) == ""

    def test_join_all_concatenates_text_blocks(self):
        """合并队列等多段正文场景：join_all 拼接全部文本块。"""
        from core.media.text_extract import real_user_text
        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "第一段"},
                {"type": "text", "text": "@a.py"},
                {"type": "text", "text": "第二段"},
            ],
        }
        assert real_user_text(msg) == "第一段"
        assert real_user_text(msg, join_all=True) == "第一段\n@a.py\n第二段"

    def test_join_all_skips_injected_blocks(self):
        from core.media.text_extract import real_user_text
        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "baseline"},
                {"type": "text", "text": "第一段"},
                {"type": "text", "text": "第二段"},
            ],
            "_meta": {"injected_blocks": [0]},
        }
        assert real_user_text(msg, join_all=True) == "第一段\n第二段"

    def test_preview_skips_injected_blocks(self):
        from core.session.session import preview_from_messages
        msgs = [{
            "role": "user",
            "content": [
                {"type": "text", "text": "记忆 baseline"},
                {"type": "text", "text": "帮我重构登录"},
            ],
            "_meta": {"injected_blocks": [0], "real_input_block": 1},
        }]
        assert preview_from_messages(msgs) == "帮我重构登录"

    def test_jsonl_line_keeps_injection_meta(self):
        from core.session.session import _jsonl_line
        msg = {
            "role": "user",
            "content": [{"type": "text", "text": "hi"}],
            "_meta": {
                "id": "m1", "injected_blocks": [0], "real_input_block": 1,
                "attachment": {"path": "a.txt"}, "separate": True,
            },
        }
        line = _jsonl_line(msg, 3)
        assert line["meta"]["injected_blocks"] == [0]
        assert line["meta"]["real_input_block"] == 1
        assert line["meta"]["separate"] is True

    def test_jsonl_line_keeps_zero_index(self):
        """block 下标 0 不能被 `if value` 当成空值丢掉。"""
        from core.session.session import _jsonl_line
        msg = {
            "role": "user",
            "content": [{"type": "text", "text": "hi"}],
            "_meta": {"id": "m1", "real_input_block": 0, "summary_block": 0},
        }
        line = _jsonl_line(msg, 1)
        assert line["meta"]["real_input_block"] == 0
        assert line["meta"]["summary_block"] == 0


class TestViewRebuild:
    """旧格式 index.json 提交视图缺失/损坏时从 messages.jsonl 重建（旧会话兼容）"""

    def _make_session(self, tmp_path):
        sessions_dir = Path(tmp_path) / ".sessions_rebuild"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        session = SessionStore("legacy01", sessions_dir)
        session._new_format = False
        session.name = "Rebuild"
        session.add_message("user", "hello")
        session.add_message("assistant", [{"type": "text", "text": "hi"}])
        session.save(force=True)
        return sessions_dir, session

    def test_missing_view_rebuilt_from_jsonl(self, tmp_path):
        sessions_dir, session = self._make_session(tmp_path)
        session_dir = sessions_dir / session.session_id
        assert (session_dir / "index.json").exists()  # 旧格式夹具确认
        (session_dir / "index.json").unlink()

        loaded = SessionStore.load_session(session.session_id, sessions_dir)
        assert loaded is not None
        assert [m["role"] for m in loaded.messages] == ["user", "assistant"]
        assert (session_dir / "index.json").exists()
        # 重建后的会话可继续追加并落盘
        loaded.add_message("user", "again")
        loaded.save(force=True)
        assert SessionStore.load_session(session.session_id, sessions_dir).get_message_count() == 3

    def test_corrupt_view_rebuilt_and_backed_up(self, tmp_path):
        sessions_dir, session = self._make_session(tmp_path)
        session_dir = sessions_dir / session.session_id
        (session_dir / "index.json").write_text("{not json", encoding="utf-8")

        loaded = SessionStore.load_session(session.session_id, sessions_dir)
        assert loaded is not None
        assert [m["role"] for m in loaded.messages] == ["user", "assistant"]
        assert any(p.name.startswith("index.json.corrupt-") for p in session_dir.iterdir())


def test_empty_injected_blocks_not_written(tmp_path):
    """新格式消息级 meta 走白名单：injected_blocks/real_input_block 均不落盘。"""
    sessions_dir = tmp_path / "sessions"
    session = SessionStore.create_new_session(sessions_dir, "S")
    session.add_message(
        "user", [{"type": "text", "text": "你好"}],
        meta={"injected_blocks": [], "real_input_block": 0},
        flush=True,
    )
    session.save()

    loaded = SessionStore.load_session(session.session_id, sessions_dir)
    meta = loaded.messages[0]["_meta"]
    assert "injected_blocks" not in meta
    assert "real_input_block" not in meta


class TestTitleSource:
    """标题来源三级制：derived < auto < user，用户手打的名字永不被自动覆盖。"""

    def test_placeholder_names_both_variants(self):
        """前端传「新会话」、接口默认「New Session」，两个都要认作占位名。"""
        from core.session.session import is_placeholder_session_name

        assert is_placeholder_session_name("新会话") is True
        assert is_placeholder_session_name("New Session") is True
        assert is_placeholder_session_name("  新会话  ") is True
        assert is_placeholder_session_name("我的会话") is False
        assert is_placeholder_session_name("") is False

    def test_display_name_treats_both_placeholders_as_unnamed(self):
        """展示名逻辑：占位名 + 有预览 → 用预览（此前只认「新会话」）。"""
        from core.session.session import session_display_name

        assert session_display_name("新会话", "首条消息") == "首条消息"
        assert session_display_name("New Session", "首条消息") == "首条消息"
        assert session_display_name("我的会话", "首条消息") == "我的会话"

    def test_title_source_defaults_to_derived(self):
        """未标注来源的旧会话按 derived 处理，允许自动标题接管。"""
        from core.session.session import title_source

        assert title_source({}) == "derived"
        assert title_source(None) == "derived"
        assert title_source({"title_source": "bogus"}) == "derived"
        assert title_source({"title_source": "auto"}) == "auto"
        assert title_source({"title_source": "user"}) == "user"

    def test_can_auto_title_respects_user(self):
        """只有 user 级挡住自动标题；derived / auto 都可以被覆盖。"""
        from core.session.session import can_auto_title

        assert can_auto_title({}) is True
        assert can_auto_title({"title_source": "derived"}) is True
        assert can_auto_title({"title_source": "auto"}) is True
        assert can_auto_title({"title_source": "user"}) is False
