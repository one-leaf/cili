"""输入敏感规则、secrets 生命周期与运行表单合并语义单测。"""

from __future__ import annotations

import pytest

from core.workflows import store
from core.workflows.model import (
    SECRET_MASK,
    Workflow,
    WorkflowInputRequiredError,
    WorkflowValidationError,
    input_fields,
    merge_form_input_values,
    sensitive_keys,
    validate_run_inputs,
)

WS = "test"


def _wf(props, required=None, name="敏感输入测试"):
    schema = {"type": "object", "properties": props}
    if required is not None:
        schema["required"] = required
    return Workflow.from_dict({
        "version": 3,
        "name": name,
        "inputs": schema,
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })


def test_secret_format_and_account_pairing():
    # 无 password 字段时，account 不自动敏感，可显式声明 secret
    plain = _wf({
        "account": {"type": "string", "title": "账号"},
        "note": {"type": "string"},
    })
    assert input_fields(plain.inputs)[0]["kind"] == "text"
    assert sensitive_keys(plain) == set()

    paired = _wf({
        "account": {"type": "string", "title": "登录账号"},
        "username": {"type": "string"},
        "user_name": {"type": "string", "title": "用户名"},
        "note": {"type": "string", "title": "备注"},
        "password": {"type": "string", "format": "password", "title": "密码"},
        "api_token": {"type": "string", "format": "secret"},
    })
    props = paired.inputs["properties"]
    assert props["account"]["format"] == "secret"
    assert props["username"]["format"] == "secret"
    assert props["user_name"]["format"] == "secret"
    assert "format" not in props["note"]
    assert props["password"]["format"] == "password"
    assert props["api_token"]["format"] == "secret"
    kinds = {f["key"]: f["kind"] for f in input_fields(paired.inputs)}
    assert kinds["account"] == "password"  # 渲染为掩码框
    assert kinds["note"] == "text"
    assert sensitive_keys(paired) == {"account", "username", "user_name", "password", "api_token"}

    # 显式 secret 不依赖 password 存在
    explicit = _wf({"token_x": {"type": "string", "format": "secret"}})
    assert sensitive_keys(explicit) == {"token_x"}

    # 显式 format=secret 的密码字段同样触发账号配对保护
    explicit_pair = _wf({
        "account": {"type": "string", "title": "登录账号"},
        "password": {"type": "string", "format": "secret"},
    })
    assert explicit_pair.inputs["properties"]["account"]["format"] == "secret"
    assert sensitive_keys(explicit_pair) == {"account", "password"}


def test_sensitive_defaults_and_types_rejected():
    with pytest.raises(WorkflowValidationError, match="不能声明 default"):
        _wf({"account": {"type": "string", "title": "账号", "default": "alice"},
             "password": {"type": "string", "format": "password"}})
    with pytest.raises(WorkflowValidationError, match="不能声明 default"):
        _wf({"x": {"type": "string", "format": "secret", "default": "v"}})
    with pytest.raises(WorkflowValidationError):
        _wf({"x": {"type": "integer", "format": "secret"}})
    with pytest.raises(WorkflowValidationError):
        _wf({"x": {"type": "string", "format": "bogus"}})


def test_sensitive_value_min_length_and_mask_rejected():
    wf = _wf({"password": {"type": "string", "format": "password"}})
    with pytest.raises(WorkflowValidationError, match="至少需要 4 个字符"):
        validate_run_inputs(wf, {"password": "abc"})
    with pytest.raises(WorkflowValidationError, match="掩码"):
        validate_run_inputs(wf, {"password": SECRET_MASK})
    assert validate_run_inputs(wf, {"password": "abcd"}) == {"password": "abcd"}


def test_merge_form_inputs_reuse_override_clear_and_missing():
    wf = _wf({
        "url": {"type": "string", "title": "网址"},
        "account": {"type": "string", "title": "账号"},
        "password": {"type": "string", "format": "password", "title": "密码"},
        "otp": {"type": "string", "format": "secret", "title": "动态码"},
    }, required=["url", "account", "password"], name="合并测试")

    existing = {"account": "alice", "password": "S3CR3T-old", "otp": "123456",
                "stale_key": "should-drop"}
    # 留空沿用已保存值，非敏感重新提供
    visible, merged, effective = merge_form_input_values(
        wf, existing, {"url": "https://x"}, [])
    assert visible == {"url": "https://x", "account": SECRET_MASK,
                       "password": SECRET_MASK, "otp": SECRET_MASK}
    assert merged == {"account": "alice", "password": "S3CR3T-old", "otp": "123456"}
    assert effective == {"url": "https://x", "account": "alice",
                         "password": "S3CR3T-old", "otp": "123456"}

    # 覆盖密码
    visible, merged, effective = merge_form_input_values(
        wf, existing, {"url": "https://x", "password": "S3CR3T-new"})
    assert visible["password"] == SECRET_MASK
    assert merged["password"] == "S3CR3T-new"
    assert effective["password"] == "S3CR3T-new"
    assert effective["account"] == "alice"

    # 清除可选敏感值（clear_secrets）
    visible, merged, effective = merge_form_input_values(
        wf, existing, {"url": "https://x"}, clear_secrets=["otp"])
    assert "otp" not in merged and "otp" not in effective and "otp" not in visible

    # 同一 key 同时给新值与清除 → 校验错误，且错误文本不回显值
    with pytest.raises(WorkflowValidationError, match="不能同时提交新值与清除请求"):
        merge_form_input_values(wf, existing,
                                {"url": "https://x", "password": "S3CR3T-new"},
                                clear_secrets=["password"])
    # 清除非敏感键 → 错误
    with pytest.raises(WorkflowValidationError, match="只能清除敏感"):
        merge_form_input_values(wf, existing, {"url": "https://x"},
                                clear_secrets=["url"])


def test_merge_form_inputs_required_missing_and_error_text_no_secret():
    wf = _wf({
        "url": {"type": "string", "title": "网址"},
        "password": {"type": "string", "format": "password", "title": "密码"},
    }, required=["url", "password"])
    with pytest.raises(WorkflowInputRequiredError) as exc:
        merge_form_input_values(wf, {}, {"url": "https://x"})
    assert exc.value.missing[0]["key"] == "password"
    assert "S3CR3T" not in str(exc.value)
    # 清除后必填缺失
    with pytest.raises(WorkflowInputRequiredError):
        merge_form_input_values(wf, {"password": "S3CR3T-old"},
                                {"url": "https://x"}, clear_secrets=["password"])
    # 过短新值错误不回显值内容
    with pytest.raises(WorkflowValidationError) as exc2:
        merge_form_input_values(wf, {}, {"url": "https://x", "password": "abc"})
    assert "abc" not in str(exc2.value)
    # 已保存值过短/掩码视为不可用
    with pytest.raises(WorkflowInputRequiredError):
        merge_form_input_values(wf, {"password": "abc"}, {"url": "https://x"})
    with pytest.raises(WorkflowInputRequiredError):
        merge_form_input_values(wf, {"password": SECRET_MASK}, {"url": "https://x"})


def test_merge_form_inputs_optional_secret_absent_and_bad_types():
    wf = _wf({
        "url": {"type": "string", "title": "网址"},
        "password": {"type": "string", "format": "password", "title": "密码"},
    }, required=["url"])
    visible, merged, effective = merge_form_input_values(wf, {}, {"url": "https://x"})
    assert visible == {"url": "https://x"}
    assert merged == {} and effective == {"url": "https://x"}
    with pytest.raises(WorkflowValidationError):
        merge_form_input_values(wf, {}, "bad")
    with pytest.raises(WorkflowValidationError):
        merge_form_input_values(wf, {}, {"url": "https://x"}, clear_secrets="password")


def test_secrets_store_update_prune_and_cleanup():
    workflow = store.create_workflow(WS, {
        "version": 3,
        "name": "secrets 存储测试",
        "inputs": {"type": "object", "properties": {
            "password": {"type": "string", "format": "password"},
        }},
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    wid = workflow.id
    assert store.load_secrets(WS, wid) == {}
    store.save_secrets(WS, wid, {"password": "S3CR3T-old", "tmp": "x1234"})
    assert store.load_secrets(WS, wid) == {"password": "S3CR3T-old", "tmp": "x1234"}
    store.update_secrets(WS, wid, {"password": "S3CR3T-new"}, ["tmp"])
    assert store.load_secrets(WS, wid) == {"password": "S3CR3T-new"}
    store.prune_secrets(WS, wid, {"account"})
    assert store.load_secrets(WS, wid) == {}
    assert store.delete_workflow(WS, wid) is True


def test_update_workflow_prunes_removed_sensitive_fields():
    from core.workflows import service

    workflow = service.create_workflow(WS, {
        "version": 3,
        "name": "schema 清理测试",
        "inputs": {"type": "object", "properties": {
            "password": {"type": "string", "format": "password"},
            "account": {"type": "string", "title": "账号"},
        }},
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    store.save_secrets(WS, workflow.id, {"password": "S3CR3T-old", "account": "alice"})
    service.update_workflow(WS, workflow.id, {
        "version": 3,
        "name": "schema 清理测试",
        "inputs": {"type": "object", "properties": {
            "url": {"type": "string"},
        }},
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    assert store.load_secrets(WS, workflow.id) == {}
    store.delete_workflow(WS, workflow.id)


def test_script_edit_register_stale_require_owner_and_not_running(monkeypatch):
    from core.workflows import script_runtime as rt
    from core.workflows import service

    workflow = service.create_workflow(WS, {
        "version": 3,
        "name": "脚本权限测试",
        "steps": [{"name": "一", "requirement": "做事", "executor": "script",
                   "outputs": ["a"]}],
    })
    wid = workflow.id
    script = "import json\nresult = {'status': 'done', 'summary': 'ok', 'a': 1}\n"
    service.update_workflow_script(WS, wid, 0, script)
    service.register_workflow_scripts(WS, wid)
    assert rt.effective_status(WS, workflow, workflow.steps[0])[0] == "ok"

    # 运行中禁止改脚本 / 注册 / 标 stale
    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: True)
    for fn in (
        lambda: service.update_workflow_script(WS, wid, 0, script + "\n"),
        lambda: service.register_workflow_scripts(WS, wid),
        lambda: service.mark_workflow_step_stale(WS, wid, 0, "r"),
    ):
        with pytest.raises(service.WorkflowBusyError):
            fn()
    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: False)

    # 非创建者禁止
    loaded = store.load_workflow(WS, wid)
    loaded.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "other-user", "owner_user_label": "Other",
    }
    store.save_workflow(WS, loaded)
    for fn in (
        lambda: service.update_workflow_script(WS, wid, 0, script + "\n"),
        lambda: service.register_workflow_scripts(WS, wid),
        lambda: service.mark_workflow_step_stale(WS, wid, 0, "r"),
    ):
        with pytest.raises(service.WorkflowForbiddenError):
            fn()
    store.delete_workflow(WS, wid)


def test_legacy_run_inputs_secret_not_used_without_secrets_file():
    """旧 state.run_inputs 里的敏感值不再作为密码来源（无旧兼容回退）。"""
    from core.workflows import service

    workflow = service.create_workflow(WS, {
        "version": 3,
        "name": "旧回退测试",
        "inputs": {"type": "object", "properties": {
            "password": {"type": "string", "format": "password"},
        }, "required": ["password"]},
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker"}],
    })
    state = store.load_state(WS, workflow.id)
    state.run_inputs = {"password": "OLD-SECRET"}
    store.save_state(WS, workflow.id, state)
    with pytest.raises(WorkflowInputRequiredError):
        service.run_workflow(WS, workflow.id, inputs={})
    store.delete_workflow(WS, workflow.id)


def test_sensitive_keys_declared_in_schema_not_stored_in_state_on_run(monkeypatch):
    """运行保存 state.run_inputs 只有掩码/非敏感值，真实密码只在 secrets.json。"""
    from types import SimpleNamespace

    from core.workflows import service

    workflow = service.create_workflow(WS, {
        "version": 3,
        "name": "掩码落盘测试",
        "inputs": {"type": "object", "properties": {
            "url": {"type": "string"},
            "password": {"type": "string", "format": "password"},
        }, "required": ["url", "password"]},
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker"}],
    })
    captured = {}

    def fake_start(workspace_uuid, wf, state, inputs=None, origin_session_id=""):
        captured["inputs"] = inputs
        return SimpleNamespace()

    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: False)
    monkeypatch.setattr(service.runner_mod, "start_workflow_runner", fake_start)
    service.run_workflow(WS, workflow.id, inputs={
        "url": "https://x", "password": "S3CR3T-pw"})
    assert captured["inputs"]["url"] == "https://x"
    assert captured["inputs"]["password"] == SECRET_MASK
    state = store.load_state(WS, workflow.id)
    assert "S3CR3T-pw" not in str(state.to_dict())
    # runner 收到的是掩码可见输入；落盘也不得包含真实密码
    state.run_inputs = dict(captured["inputs"])
    assert "S3CR3T-pw" not in str(state.to_dict())
    assert store.load_secrets(WS, workflow.id) == {"password": "S3CR3T-pw"}
    store.delete_workflow(WS, workflow.id)