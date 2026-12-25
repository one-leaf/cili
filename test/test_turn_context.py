"""TurnContext 契约测试：只读访问器转发、显式变更方法真正写宿主。"""

from __future__ import annotations

from types import SimpleNamespace

from core.kernel import TurnContext


class _Host:
    """最小宿主替身：只实现契约实际用到的成员。"""

    def __init__(self):
        self.role = "master"
        self.role_cfg = SimpleNamespace(mode="interactive")
        self.config = SimpleNamespace()
        self.cwd = "."
        self.workspace_uuid = "ws"
        self.current_session_id = "sess"
        self._session_id = "sess"
        self.master_session_id = "sess"
        self._exec_id = "exec"
        self.task = "任务"
        self._mode = "interactive"
        self.session = None
        self.session_dir = None
        self.model = SimpleNamespace(name="m")
        self.client = None
        self.cache_state = None
        self.sink = None
        self.tools = []
        self.tool_schemas = []
        self.max_iterations = 10
        self.epoch = 1
        self.max_epochs = 1
        self.current_turn_id = "turn"
        self.messages = []
        self._turn_iterations = 0
        self._usage = {"api_calls": 0}
        self._started_at = None
        self._budget_warn_triggered = False
        self._budget_final_triggered = False
        self._pending_compact_notified = False
        self._force_compact_failed = False
        self._last_usage_anchor = None
        self._pending_usage_anchor = None
        self._demoted_image_paths = set()
        self._retired_image_carriers = set()
        self._turn_image_index = {}
        self._stopped = False
        self.stop_check = None
        self._hook_bus = None
        self._prompt_section_cache = {}
        self._event_publisher = None
        self.calls: list[tuple] = []

    # 以下方法与真实宿主同名，用于断言「契约转到的就是它」
    def _count_messages_tokens(self, messages):
        return len(messages) * 10

    def _get_messages_with_header(self):
        return [{"role": "user", "content": "x"}]

    def _build_system_prompt(self):
        return ["system"]

    def get_valid_messages(self, strip_meta=True):
        return [{"role": "user"}]

    def invalidate_all_messages(self):
        return 2

    def _invalidate_message_cache(self):
        self.calls.append(("invalidate_message_cache",))

    def _find_split_by_user_messages(self, messages, keep):
        return keep

    def _find_split_by_token_budget(self, messages, keep):
        return keep

    def _summarize_messages(self, **kwargs):
        return "摘要"

    def _update_usage(self, **kwargs):
        self.calls.append(("update_usage", kwargs))

    def get_usage(self):
        return self._usage

    def _reset_usage_anchor(self):
        self._last_usage_anchor = None
        self._pending_usage_anchor = None
        self.calls.append(("reset_usage_anchor",))

    def _elapsed_seconds(self):
        return 3.0

    def _sync_to_session(self):
        self.calls.append(("sync_to_session",))

    def _image_history_mode(self):
        return "current_turn"

    def _demote_all_current_turn_images(self):
        return 2

    def _mark_all_images_invalid(self):
        self.calls.append(("mark_all_images_invalid",))

    def _last_user_input_text(self):
        return "最后输入"

    def _check_and_compress(self, record=None):
        self.calls.append(("check_and_compress", record))

    def ensure_baseline_record(self, *, persist=True):
        self.calls.append(("ensure_baseline_record", persist))
        return {"id": "bl_test", "state": {"system": [], "tools": [], "user_blocks": []}}

    def last_baseline_for_aux(self):
        self.calls.append(("last_baseline_for_aux",))
        return None

    def ephemeral_baseline_record(self):
        self.calls.append(("ephemeral_baseline_record",))
        return {"id": "bl_e", "state": {"system": [], "tools": [], "user_blocks": []}}

    def baseline_for_aux(self):
        self.calls.append(("baseline_for_aux",))
        return {"id": "bl_a", "state": {"system": [], "tools": [], "user_blocks": []}}

    def _prepare_messages_for_llm(self, **kwargs):
        self.calls.append(("prepare_messages_for_llm", kwargs))
        return ["msg"]

    def _call_llm(self, streaming=False, system_prompt=""):
        self.calls.append(("call_llm", streaming, system_prompt))
        return "resp"

    def _save_progress(self, iterations, **kwargs):
        self.calls.append(("save_progress", iterations, kwargs))

    def _finalize(self, status, summary, iterations):
        self.calls.append(("finalize", status, summary, iterations))

    def _persist_exec_messages(self):
        self.calls.append(("persist_exec_messages",))

    def _execute_tool(self, name, input_data, tool_use_id):
        return {"name": name}

    def _activate_tools(self, names):
        self.calls.append(("activate_tools", names))

    def add_message(self, role, content, meta=None):
        self.messages.append({"role": role, "content": content, "_meta": meta})

    def insert_message(self, index, role, content, meta=None):
        self.messages.insert(index, {"role": role, "content": content})

    def stats(self, iterations):
        return SimpleNamespace(iterations=iterations)

def _ctx():
    host = _Host()
    return host, TurnContext(host)


class TestReadOnlyAccessors:
    def test_identity_fields(self):
        _, ctx = _ctx()
        assert ctx.role == "master"
        assert ctx.cwd == "."
        assert ctx.workspace_uuid == "ws"
        assert ctx.session_id == "sess"
        assert ctx.exec_id == "exec"
        assert ctx.mode == "interactive"
        assert ctx.max_iterations == 10

    def test_session_id_falls_back_to_exec_id(self):
        host, ctx = _ctx()
        host.current_session_id = ""
        assert ctx.session_id == "sess"     # 回退 _session_id
        host._session_id = ""
        assert ctx.session_id == ""

    def test_message_helpers(self):
        host, ctx = _ctx()
        assert ctx.count_messages_tokens([{}, {}]) == 20
        assert ctx.get_messages_with_header() == [{"role": "user", "content": "x"}]
        assert ctx.get_valid_messages() == [{"role": "user"}]
        assert ctx.build_system_prompt() == ["system"]

    def test_messages_is_live_reference(self):
        host, ctx = _ctx()
        host.messages.append({"role": "user"})
        assert ctx.messages is host.messages

    def test_stats_optional_on_fake_host(self):
        host, ctx = _ctx()
        assert ctx.stats(4).iterations == 4


class TestExplicitMutations:
    def test_budget_flags(self):
        host, ctx = _ctx()
        assert ctx.budget_triggered("warn") is False
        ctx.mark_budget_triggered("warn")
        assert host._budget_warn_triggered is True
        assert ctx.budget_triggered("warn") is True
        ctx.reset_budget_flags()
        assert host._budget_warn_triggered is False
        assert host._budget_final_triggered is False

    def test_compact_flags(self):
        host, ctx = _ctx()
        ctx.pending_compact_notified = True
        ctx.force_compact_failed = True
        assert host._pending_compact_notified is True
        assert host._force_compact_failed is True

    def test_usage_anchor(self):
        host, ctx = _ctx()
        ctx.last_usage_anchor = {"a": 1}
        ctx.pending_usage_anchor = {"b": 2}
        assert host._last_usage_anchor == {"a": 1}
        assert ctx.pending_usage_anchor == {"b": 2}
        ctx.reset_usage_anchor()
        assert host._last_usage_anchor is None
        assert host.calls[-1] == ("reset_usage_anchor",)

    def test_turn_image_state_reset(self):
        host, ctx = _ctx()
        host._demoted_image_paths.add("p")
        host._retired_image_carriers.add("r")
        host._turn_image_index["k"] = "v"
        ctx.reset_turn_image_state()
        assert not host._demoted_image_paths
        assert not host._retired_image_carriers
        assert not host._turn_image_index

    def test_stop(self):
        host, ctx = _ctx()
        assert ctx.is_stopped is False
        ctx.stop()
        assert ctx.is_stopped is True

    def test_image_demote_delegates_to_host(self):
        host, ctx = _ctx()
        assert ctx.demote_all_current_turn_images() == 2
        assert ctx.last_user_input_text() == "最后输入"

    def test_save_progress_and_finalize(self):
        host, ctx = _ctx()
        ctx.save_progress(3, phase="check")
        ctx.finalize("completed", "done", 3)
        assert host.calls[0] == ("save_progress", 3, {"phase": "check"})
        assert host.calls[1] == ("finalize", "completed", "done", 3)

    def test_execute_tool_and_activate(self):
        host, ctx = _ctx()
        assert ctx.execute_tool("read", {}, "t1") == {"name": "read"}
        ctx.activate_tools(["read"])
        assert host.calls[-1] == ("activate_tools", ["read"])

    def test_baseline_contract_forwarding(self):
        host, ctx = _ctx()
        assert ctx.ensure_baseline_record()["id"] == "bl_test"
        assert host.calls[-1] == ("ensure_baseline_record", True)
        assert ctx.last_baseline_for_aux() is None
        assert ctx.ephemeral_baseline_record()["id"] == "bl_e"
        assert ctx.baseline_for_aux()["id"] == "bl_a"

    def test_check_and_compress_forwards_record(self):
        host, ctx = _ctx()
        rec = {"id": "bl_1", "state": {"system": [], "tools": [], "user_blocks": []}}
        ctx.check_and_compress(rec)
        assert host.calls[-1] == ("check_and_compress", rec)

    def test_prepare_messages_and_call_llm_passthrough(self):
        host, ctx = _ctx()
        assert ctx.prepare_messages_for_llm(
            pad_dangling=False, include_baseline=True, record={"id": "bl_1"}
        ) == ["msg"]
        assert host.calls[-1][1]["include_baseline"] is True
        assert ctx.call_llm(streaming=True) == "resp"
        assert host.calls[-1] == ("call_llm", True, "")

    def test_baseline_methods_return_none_without_host_impl(self):
        host = SimpleNamespace()
        ctx = TurnContext(host)
        assert ctx.ensure_baseline_record() is None
        assert ctx.last_baseline_for_aux() is None
        assert ctx.ephemeral_baseline_record() is None
        assert ctx.baseline_for_aux() is None
