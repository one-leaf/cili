"""ask_user 兼容层测试：工具契约、结构化答案、旧占位卡分类与回复 JSON、工作流运行表单。

新流程（工具原地挂起）的单元与集成测试见 ``test_ask_user_suspend.py`` /
``test_pending_routing.py``。
"""

from __future__ import annotations

import pytest

from core.tools.ask_user import AskUserTool


# ── 工具契约：参数校验与卡片契约 ──────────────────────────────────────

class TestAskUserContract:
    def test_empty_questions_is_error(self):
        """questions 为空 → error，进入待答前就返回。"""
        result = AskUserTool(cwd=".").execute(questions=[])
        assert result.error is True
        assert result.conclusion is None

    def test_schema_matches_card_contract(self):
        """1-4 题、每题 2-6 选项、多选题标记——前端卡片按这套字段渲染。"""
        params = AskUserTool(cwd=".").parameters
        questions = params["properties"]["questions"]
        assert questions["minItems"] == 1 and questions["maxItems"] == 4
        item = questions["items"]
        assert item["required"] == ["question", "header", "options"]
        assert item["properties"]["options"]["minItems"] == 2
        assert item["properties"]["options"]["maxItems"] == 6
        assert item["properties"]["multi_select"]["type"] == "boolean"


# ── 结构化答案：多题 / 多选 / 自定义 / id 与下标 ─────────────────────

def _question_session(tmp_path, questions, tool_use_id="tu_q1"):
    """构造带提问卡占位符的最小 session 替身。"""
    from types import SimpleNamespace

    messages = [
        {"role": "assistant", "content": [{
            "type": "tool_use", "id": tool_use_id, "name": "ask_user",
            "input": {"questions": questions},
        }]},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": "Waiting for user input...", "is_error": False,
            "meta": {"tool_name": "ask_user", "ask_user_completed": False},
        }]},
    ]
    session_dir = tmp_path / "sessions" / "sess-q"
    session_dir.mkdir(parents=True, exist_ok=True)
    sm = SimpleNamespace(messages=messages, session_dir=session_dir)
    sm.saved = []
    sm.save = lambda: sm.saved.append(True)
    sm.mark_dirty = lambda: None
    return sm, tool_use_id


TWO_QUESTIONS = [
    {"question": "你喜欢的颜色？", "header": "颜色",
     "options": [{"label": "红色", "description": ""}, {"label": "蓝色", "description": ""}]},
    {"question": "接受的方案？", "header": "方案", "multi_select": True,
     "options": [{"label": "A", "description": ""}, {"label": "B", "description": ""},
                 {"label": "C", "description": ""}]},
]


class TestStructuredAnswers:
    def test_multi_question_by_index(self, tmp_path):
        from core.approval.approval_cards import format_structured_answers

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        text = format_structured_answers(sm, tu, [
            {"id": "0", "selected": ["红色"], "custom": ""},
            {"id": "1", "selected": ["A", "B"], "custom": "并把 C 记下来"},
        ])
        assert text == "你喜欢的颜色？ 红色\n接受的方案？ A, B, 并把 C 记下来"

    def test_by_question_id(self, tmp_path):
        from core.approval.approval_cards import format_structured_answers

        questions = [dict(TWO_QUESTIONS[0], id="q-color"),
                     dict(TWO_QUESTIONS[1], id="q-plan")]
        sm, tu = _question_session(tmp_path, questions)
        text = format_structured_answers(sm, tu, [
            {"id": "q-plan", "selected": ["C"], "custom": ""},
            {"id": "q-color", "selected": [], "custom": "紫色"},
        ])
        assert text == "你喜欢的颜色？ 紫色\n接受的方案？ C"

    def test_missing_answer_keeps_question_line(self, tmp_path):
        from core.approval.approval_cards import format_structured_answers

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        text = format_structured_answers(sm, tu, [{"id": "0", "selected": ["蓝色"], "custom": ""}])
        lines = text.split("\n")
        assert lines[0] == "你喜欢的颜色？ 蓝色"
        assert lines[1].startswith("接受的方案？")

    def test_no_questions_falls_back_to_join(self, tmp_path):
        from core.approval.approval_cards import format_structured_answers

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        sm.messages[0]["content"] = []  # tool_use 丢失（旧数据/裁剪）
        text = format_structured_answers(sm, tu, [
            {"id": "0", "selected": ["A", "B"], "custom": "X"},
        ])
        assert text == "A, B, X"

    def test_apply_answer_settles_and_writes_file(self, tmp_path):
        from core.approval.approval_cards import apply_answer, format_structured_answers

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        answers = [{"id": "0", "selected": ["红色"], "custom": ""},
                   {"id": "1", "selected": ["A"], "custom": ""}]
        assert apply_answer(sm, tu, answers=answers) == "answered"

        expected = format_structured_answers(sm, tu, answers)
        block = sm.messages[1]["content"][0]
        assert block["content"] == expected
        assert block["meta"]["ask_user_completed"] is True
        assert block["meta"]["outcome"] == "answered"
        assert sm.messages[0]["content"][0]["meta"]["answered"] is True
        assert "output_path" not in block["meta"]
        from core.session.session_format import read_reply_json
        reply = read_reply_json(sm.session_dir, tu)
        assert reply["version"] == 1
        assert reply["tool_use_id"] == tu
        assert reply["kind"] == "question"
        assert reply["outcome"] == "answered"
        assert reply["text"] == expected
        assert reply["settled_at"]

    def test_apply_answer_single_turn_idempotent(self, tmp_path):
        from core.approval.approval_cards import apply_answer

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        assert apply_answer(sm, tu, text="红色") == "answered"
        # 重复提交不再改写历史
        assert apply_answer(sm, tu, text="蓝色") != "answered"
        assert "红色" in sm.messages[1]["content"][0]["content"]


# ── 卡片分类：提问卡不能被审批状态劫持 ───────────────────────────────

class TestClassifyPending:
    def test_question_card(self, tmp_path):
        from core.approval.approval_cards import classify_pending

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        assert classify_pending(sm) == ("question", tu)

    def test_settled_card_is_none(self, tmp_path):
        from core.approval.approval_cards import apply_answer, classify_pending

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        apply_answer(sm, tu, text="红色")
        assert classify_pending(sm) is None

    def test_legacy_approval_by_header(self, tmp_path):
        """升级前的审批卡没有 kind/payload，靠 header「权限确认」识别。"""
        from core.approval.approval_cards import classify_pending

        questions = [{"question": "批准该命令？", "header": "权限确认",
                      "options": [{"label": "允许本次会话", "description": ""}]}]
        sm, tu = _question_session(tmp_path, questions)
        assert classify_pending(sm) == ("approval", tu)

    def test_approval_payload_wins(self, tmp_path):
        from core.approval.approval_cards import APPROVAL_META_KEY, classify_pending

        questions = [{"question": "批准该命令？", "header": "命令",
                      "options": [{"label": "允许本次会话", "description": ""}]}]
        sm, tu = _question_session(tmp_path, questions)
        sm.messages[1]["content"][0]["meta"].update({
            "kind": "approval", APPROVAL_META_KEY: {"decision_id": "d1", "command": "ls"}})
        assert classify_pending(sm) == ("approval", tu)

    def test_question_card_with_approval_header_not_hijacked(self, tmp_path):
        """header 恰好叫「权限确认」的普通提问卡，不能只因 header 被当成审批。"""
        from core.approval.approval_cards import apply_answer, classify_pending
        from core.tools.permission import PermissionStore

        questions = [{"question": "继续吗？", "header": "权限确认",
                      "options": [{"label": "继续", "description": ""}]}]
        sm, tu = _question_session(tmp_path, questions)
        store = PermissionStore()
        store.set_pending({"decision_id": "stale", "command": "rm -rf /tmp/x"})

        assert classify_pending(sm, store) == ("question", tu)
        assert apply_answer(sm, tu, text="继续", permission_store=store) == "answered"
        block = sm.messages[1]["content"][0]
        assert block["content"] == "继续"
        assert block["meta"]["outcome"] == "answered"

    def test_question_card_not_hijacked_by_stale_pending(self, tmp_path):
        """回归：单槽 pending 残留时，提问卡不能被判成审批卡。

        曾经的顺序是「header → store.pending → tool_name」，残留 pending 会让
        提问卡走审批分支，用户答案被按「未知文本＝拒绝」处理掉。
        """
        from core.approval.approval_cards import classify_pending
        from core.tools.permission import PermissionStore

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        store = PermissionStore()
        store.set_pending({"decision_id": "stale", "command": "rm -rf /tmp/x"})
        assert classify_pending(sm, store) == ("question", tu)

    def test_apply_answer_treats_question_card_as_question(self, tmp_path):
        """结算路径与分类路径一致：残留 pending 不该把提问卡结算成「拒绝」。"""
        from core.approval.approval_cards import apply_answer
        from core.tools.permission import PermissionStore

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        store = PermissionStore()
        store.set_pending({"decision_id": "stale", "command": "rm -rf /tmp/x"})

        outcome = apply_answer(
            sm, tu,
            answers=[{"id": "0", "selected": ["红色"], "custom": ""},
                     {"id": "1", "selected": ["A"], "custom": ""}],
            permission_store=store,
        )
        assert outcome == "answered"
        block = sm.messages[1]["content"][0]
        assert block["content"] == "你喜欢的颜色？ 红色\n接受的方案？ A"
        assert block["meta"]["outcome"] == "answered"
        # 提问卡结算不碰别人的 pending
        assert store.pending is not None


# ── 工作流运行表单卡（Await kind=workflow_inputs） ─────────────────────

WORKFLOW_FORM_SCHEMA = {
    "type": "object",
    "properties": {
        "document_no": {"type": "string", "title": "单据号"},
        "pwd": {"type": "string", "format": "password", "title": "密码"},
    },
    "required": ["document_no", "pwd"],
}


def _workflow_form_session(tmp_path, workflow, tool_use_id="tu_wf1", session_id="chat1"):
    """构造带工作流运行表单占位符的最小 session 替身。"""
    from types import SimpleNamespace

    payload = {
        "workflow_id": workflow.id,
        "workflow_name": workflow.name,
        "input_schema": workflow.inputs,
        "values": {},
        "missing": ["pwd"],
    }
    messages = [
        {"role": "assistant", "content": [{
            "type": "tool_use", "id": tool_use_id, "name": "workflow",
            "input": {"action": "run", "workflow_id": workflow.id},
        }]},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": "Waiting for workflow inputs...", "is_error": False,
            "meta": {
                "tool_name": "workflow", "kind": "workflow_inputs",
                "workflow_inputs": payload, "ask_user_completed": False,
            },
        }]},
    ]
    session_dir = tmp_path / "sessions" / "sess-wf"
    session_dir.mkdir(parents=True, exist_ok=True)
    sm = SimpleNamespace(messages=messages, session_dir=session_dir,
                         session_id=session_id)
    sm.saved = []
    sm.save = lambda: sm.saved.append(True)
    sm.mark_dirty = lambda: None
    return sm, tool_use_id


def _make_form_workflow():
    from core.workflows import store

    return store.create_workflow("test", {
        "version": 3,
        "name": "表单工作流",
        "inputs": WORKFLOW_FORM_SCHEMA,
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })


class TestWorkflowInputFormCard:
    def test_classify_and_find_pending(self, tmp_path):
        from core.approval.approval_cards import classify_pending, find_pending_ask_user

        workflow = _make_form_workflow()
        sm, tu = _workflow_form_session(tmp_path, workflow)
        assert classify_pending(sm) == ("workflow_inputs", tu)
        assert find_pending_ask_user(sm) == tu

    def test_submit_inputs_starts_workflow_and_redacts_password(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from core.approval.approval_cards import apply_answer, classify_pending
        from core.workflows import service

        workflow = _make_form_workflow()
        sm, tu = _workflow_form_session(tmp_path, workflow)
        captured = {}

        def fake_run(ws, wid, inputs=None, origin_session_id=""):
            captured.update(workspace=ws, workflow=wid, inputs=inputs,
                            origin=origin_session_id)
            return SimpleNamespace(panel_session_id="wfres1")

        monkeypatch.setattr(service, "run_workflow", fake_run)
        outcome = apply_answer(
            sm, tu, inputs={"document_no": "PO-1", "pwd": "s3cret"},
            workspace_uuid="test")
        assert outcome == "answered"
        assert captured == {
            "workspace": "test", "workflow": workflow.id,
            "inputs": {"document_no": "PO-1", "pwd": "s3cret"},
            "origin": "chat1",
        }

        block = sm.messages[1]["content"][0]
        text = block["content"]
        assert "PO-1" in text and "***" in text
        assert "s3cret" not in text
        meta = block["meta"]
        assert meta["ask_user_completed"] is True
        assert meta["outcome"] == "answered"
        assert meta["workflow_link"] == {
            "workflow_id": workflow.id,
            "workflow_name": workflow.name,
            "session_id": "wfres1",
        }
        assert sm.messages[0]["content"][0]["meta"]["answered"] is True
        assert "output_path" not in meta
        from core.session.session_format import read_reply_json
        reply = read_reply_json(sm.session_dir, tu)
        assert reply["kind"] == "workflow_inputs"
        assert reply["text"] == text
        assert reply["workflow_link"] == meta["workflow_link"]
        assert "s3cret" not in reply["text"]
        assert classify_pending(sm) is None

    def test_text_answer_settles_without_starting_workflow(self, tmp_path, monkeypatch):
        from core.approval.approval_cards import apply_answer
        from core.workflows import service

        workflow = _make_form_workflow()
        sm, tu = _workflow_form_session(tmp_path, workflow)

        def _fail(*args, **kwargs):
            raise AssertionError("自由文本答复不应启动工作流")

        monkeypatch.setattr(service, "run_workflow", _fail)
        assert apply_answer(sm, tu, text="先不运行", workspace_uuid="test") == "answered"
        block = sm.messages[1]["content"][0]
        assert block["content"] == "先不运行"
        assert block["meta"]["ask_user_completed"] is True

    def test_missing_required_inputs_raise_validation_error(self, tmp_path):
        from core.approval.approval_cards import apply_answer, classify_pending
        from core.workflows.model import WorkflowValidationError

        workflow = _make_form_workflow()
        sm, tu = _workflow_form_session(tmp_path, workflow)
        with pytest.raises(WorkflowValidationError):
            apply_answer(sm, tu, inputs={"document_no": "PO-1"},
                         workspace_uuid="test")
        # 校验失败不结算占位符，用户可修正后重试
        assert classify_pending(sm) == ("workflow_inputs", tu)

    def test_reuse_saved_secret_and_clear_conflicts(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from core.approval.approval_cards import apply_answer, classify_pending
        from core.workflows import service, store
        from core.workflows.model import WorkflowValidationError

        workflow = _make_form_workflow()
        store.save_secrets("test", workflow.id, {"pwd": "S3CR3T-old"})
        sm, tu = _workflow_form_session(tmp_path, workflow)
        captured = {}

        def fake_run(ws, wid, inputs=None, origin_session_id=""):
            captured.update(inputs=inputs, origin=origin_session_id)
            return SimpleNamespace(panel_session_id="wfres2")

        monkeypatch.setattr(service, "run_workflow", fake_run)
        # 表单留空密码 → 沿用已保存值
        assert apply_answer(sm, tu, inputs={"document_no": "PO-1"},
                            workspace_uuid="test") == "answered"
        assert captured["inputs"] == {"document_no": "PO-1", "pwd": "S3CR3T-old"}
        block = sm.messages[1]["content"][0]
        assert "PO-1" in block["content"] and "***" in block["content"]
        assert "S3CR3T-old" not in block["content"]
        assert classify_pending(sm) is None

        # 清除必填密码且无新值 → 校验失败，占位符不结算
        sm2, tu2 = _workflow_form_session(tmp_path, workflow, tool_use_id="tu_wf2")
        with pytest.raises(WorkflowValidationError):
            apply_answer(sm2, tu2, inputs={"document_no": "PO-1"},
                         clear_secrets=["pwd"], workspace_uuid="test")
        assert classify_pending(sm2) == ("workflow_inputs", tu2)
        # 同时给新值与清除 → 错误不回显值
        with pytest.raises(WorkflowValidationError) as exc:
            apply_answer(sm2, tu2,
                         inputs={"document_no": "PO-1", "pwd": "S3CR3T-new"},
                         clear_secrets=["pwd"], workspace_uuid="test")
        assert "S3CR3T-new" not in str(exc.value)

    def test_clear_optional_secret_persists_through_form_answer(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from core.approval.approval_cards import apply_answer
        from core.workflows import service, store

        workflow = store.create_workflow("test", {
            "version": 3,
            "name": "可选敏感表单",
            "inputs": {
                "type": "object",
                "properties": {
                    "document_no": {"type": "string", "title": "单据号"},
                    "pwd": {"type": "string", "format": "password", "title": "密码"},
                },
                "required": ["document_no"],
            },
            "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
        })
        store.save_secrets("test", workflow.id, {"pwd": "S3CR3T-old"})
        sm, tu = _workflow_form_session(tmp_path, workflow)
        captured = {}

        def fake_start(ws, wf, state, inputs=None, origin_session_id=""):
            captured.update(ws=ws, wid=wf.id, inputs=inputs, origin=origin_session_id)
            return SimpleNamespace(workflow_id=wf.id)

        monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: False)
        monkeypatch.setattr(service.runner_mod, "start_workflow_runner", fake_start)

        outcome = apply_answer(
            sm, tu, inputs={"document_no": "PO-1"},
            clear_secrets=["pwd"], workspace_uuid="test")
        assert outcome == "answered"
        assert store.load_secrets("test", workflow.id) == {}
        assert captured == {
            "ws": "test", "wid": workflow.id,
            "inputs": {"document_no": "PO-1"}, "origin": "chat1",
        }
        block = sm.messages[1]["content"][0]
        assert "PO-1" in block["content"]
        assert "S3CR3T-old" not in block["content"]
        assert "- 密码" not in block["content"]


# ── 回复 JSON 结算（新格式 append-only） ─────────────────────────────


class TestReplyJsonSettlement:
    def test_real_session_store_keeps_placeholder_row_and_overlays_on_reload(self, tmp_path):
        """结算写回复 JSON；messages.jsonl 占位行保持 pending，重载叠加答案。"""
        from core.approval.approval_cards import apply_answer
        from core.session.session import MESSAGES_FILE, SessionStore, read_jsonl
        from core.session.session_format import reply_json_path

        store = SessionStore.create_new_session(tmp_path / "sessions", "S")
        tid = "tu_real_store"
        store.add_message("assistant", [{
            "type": "tool_use", "id": tid, "name": "ask_user",
            "input": {"questions": TWO_QUESTIONS},
        }])
        store.add_message("user", [{
            "type": "tool_result", "tool_use_id": tid,
            "content": "Waiting for user input...", "is_error": False,
            "meta": {"tool_name": "ask_user", "ask_user_completed": False,
                      "kind": "question"},
        }])
        store.save(force=True)

        outcome = apply_answer(store, tid, text="红色")
        assert outcome == "answered"

        # 占位行保持原样（append-only 不回写）
        rows = read_jsonl(store.session_dir / MESSAGES_FILE)
        row_block = rows[-1]["content"][0]
        assert row_block["content"] == "Waiting for user input..."
        assert row_block["meta"]["ask_user_completed"] is False

        reply_path = reply_json_path(store.session_dir, tid)
        assert reply_path.is_file()
        assert not (store.session_dir / f"{tid}.txt").exists()
        block = store.messages[-1]["content"][0]
        assert "output_path" not in block["meta"]

        loaded = SessionStore.load_session(store.session_id, tmp_path / "sessions")
        assert loaded is not None
        block = loaded.messages[-1]["content"][0]
        assert block["content"] == "红色"
        assert block["meta"]["ask_user_completed"] is True
        assert block["meta"]["outcome"] == "answered"
        assert block["meta"]["settled_at"]
        assert loaded.messages[-2]["content"][0]["meta"]["answered"] is True

    def test_write_failure_keeps_pending_and_allows_retry(self, tmp_path):
        """写回复文件失败：不结算、保持待答；恢复后重试成功并拒绝重复提交。"""
        from core.approval.approval_cards import apply_answer, classify_pending

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        blocker = tmp_path / "sessions" / "sess-q" / "tool-results"
        blocker.write_text("not a directory", encoding="utf-8")

        outcome = apply_answer(sm, tu, text="红色")
        assert outcome == "failed"
        block = sm.messages[1]["content"][0]
        assert block["content"] == "Waiting for user input..."
        assert block["meta"]["ask_user_completed"] is False
        assert "outcome" not in block["meta"]
        assert "answered" not in (sm.messages[0]["content"][0].get("meta") or {})
        assert classify_pending(sm) == ("question", tu)

        blocker.unlink()
        assert apply_answer(sm, tu, text="红色") == "answered"
        assert classify_pending(sm) is None
        assert apply_answer(sm, tu, text="蓝色") == "not_found"
        assert "红色" in sm.messages[1]["content"][0]["content"]

    def test_invalid_reply_json_still_pending(self, tmp_path):
        """损坏/字段不符的回复 JSON 视为未结算（待答）。"""
        from core.approval.approval_cards import classify_pending
        from core.session.session_format import reply_json_path

        sm, tu = _question_session(tmp_path, TWO_QUESTIONS)
        path = reply_json_path(sm.session_dir, tu)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"version": 2, "tool_use_id": "other"}', encoding="utf-8")
        assert classify_pending(sm) == ("question", tu)

    def test_executor_resolver_reads_reply_json_for_placeholder(self, tmp_path):
        from types import SimpleNamespace

        from core.config import Config
        from core.session.session_format import write_reply_json
        from core.session_runner_runtime.executor import TurnExecutor

        session_dir = tmp_path / "sess"
        session_dir.mkdir()
        tid = "tu_reply"
        write_reply_json(
            session_dir, tid, kind="question", outcome="answered", text="来自回复 JSON",
        )
        messages = [
            {"role": "assistant", "content": [{
                "type": "tool_use", "id": tid, "name": "ask_user", "input": {},
            }]},
            {"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": tid,
                "content": "Waiting for user input...", "meta": {
                    "tool_name": "ask_user", "ask_user_completed": False,
                    "kind": "question",
                },
            }]},
        ]
        fake = SimpleNamespace(
            config=Config(), messages=messages, session_dir=session_dir,
            cwd=str(tmp_path), current_turn_id="t1",
            model=SimpleNamespace(input=["text"]),
        )
        fake._get_messages_with_header = lambda: messages
        fake._invalidate_message_cache = lambda: None
        resolved = TurnExecutor(fake)._resolved_messages()
        assert resolved[1]["content"][0]["content"] == "来自回复 JSON"
