# -*- coding: utf-8 -*-
"""动态路径权限：静态前缀、opaque 目标、会话批准与规则落盘。"""

import os

from core.security.path_policy import PathPolicy
from core.security.permission_rules import PermissionRules, build_granted_rule
from core.security.python_targets import collect_python_targets
from core.tools.permission import PermissionStore


def test_fstring_prefix_target(tmp_path):
    target = collect_python_targets(
        'open(f".cili/tmp/pricing/{name}.txt", "w")', str(tmp_path)
    )[0]
    assert target.dynamic_kind == "prefixed"
    assert target.static_prefix == os.path.realpath(tmp_path / ".cili/tmp/pricing")
    assert target.suggested_rule["type"] == "prefix"
    assert "文件名运行时确定" in target.display


def test_opaque_target_has_no_prefix(tmp_path):
    target = collect_python_targets(
        'for path, url in targets:\n    open(path, "w")', str(tmp_path)
    )[0]
    assert target.dynamic_kind == "opaque"
    assert target.static_prefix is None
    assert target.suggested_rule is None
    assert "无法静态解析" in target.display


def test_opaque_decision_ids_are_unique(tmp_path):
    a = collect_python_targets(
        'for path, url in targets:\n    open(path, "w")', str(tmp_path)
    )[0]
    b = collect_python_targets(
        'for path, url in targets:\n    open("x", "w")\n    open(path, "w")',
        str(tmp_path),
    )[0]
    policy = PathPolicy(
        workspace_root=str(tmp_path), cwd=str(tmp_path),
        permission_store=PermissionStore(),
    )
    assert policy.decision_id(a) != policy.decision_id(b)


def test_dynamic_session_approval(tmp_path):
    store = PermissionStore()
    target = collect_python_targets(
        'for path, url in targets:\n    open(path, "w")', str(tmp_path)
    )[0]
    policy = PathPolicy(
        workspace_root=str(tmp_path), cwd=str(tmp_path),
        permission_store=store,
    )
    did = policy.decision_id(target)

    assert policy.permission_policy.path_verdict(
        "path:write", None, decision_id=did
    ).action == "ask"

    store.approve(did, target.raw, kind="path:write")
    assert policy.permission_policy.path_verdict(
        "path:write", None, decision_id=did
    ).action == "allow"


def test_command_verdict_honors_dynamic_target_approval(tmp_path):
    """命令级判定必须用与 PathPolicy 相同的 decision_id 命中已批准目标。

    回归：``PermissionResolver._target_verdict`` 曾丢 static_prefix/code_hash/
    target_index，动态目标批过仍反复弹卡。
    """
    from core.approval.permission_settings import PermissionConfig
    from core.security.permission_policy import PermissionResolver

    store = PermissionStore()
    code = 'for path, url in targets:\n    open(path, "w")'
    target = collect_python_targets(code, str(tmp_path))[0]
    policy = PermissionResolver(
        PermissionConfig(), None, store,
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )
    did = policy.path_decision_id(
        target.op, target.resolved, target.raw,
        static_prefix=target.static_prefix,
        code_hash=target.code_hash,
        target_index=target.target_index,
    )
    store.approve(did, target.raw, kind="path:write")

    verdict = policy.command_verdict("bash", code, [target])
    assert verdict.action == "allow"
    # 路径批准只覆盖该路径，不能吞掉命令级静态证据
    verdict = policy.command_verdict(
        "bash", code, [target],
        [{"id": "python-dynamic-exec", "evidence": "exec"}],
    )
    assert verdict.action == "ai"


def test_command_approval_covers_opaque_shell_targets(tmp_path):
    """批准整条命令后，重发同一命令不能因通配符删目标再次弹卡。

    回归：`rm -rf dir/*` 的 opaque 删目标在命令已批准（会话批准或落盘规则）后
    仍把结论提升为 ask，导致用户点「一直允许」后同一命令重复询问。
    """
    from core.approval.permission_settings import PermissionConfig
    from core.security.permission_policy import PermissionResolver
    from core.security.shell_targets import collect_shell_targets
    from core.tools.permission import permission_decision_id

    command = "rm -rf .cili/tmp/probe-* && echo cleaned"
    targets = collect_shell_targets(command, "bash", str(tmp_path), str(tmp_path))
    assert targets
    assert all(t.resolved is None and t.static_prefix is None for t in targets)

    store = PermissionStore()
    policy = PermissionResolver(
        PermissionConfig(), None, store,
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )
    assert policy.command_verdict("bash", command, targets).action == "ask"

    # 会话批准：整条命令及其 opaque 目标都已被用户确认
    did = permission_decision_id(command)
    store.approve(did, command, kind="command")
    assert policy.command_verdict(
        "bash", command, targets, decision_id=did).action == "allow"

    # 落盘规则同样覆盖：多段命令按段落规则，必须整组落盘
    built = build_granted_rule(
        kind="command", tool="bash", action=command, granted_by="user")
    assert built.rule is not None
    assert built.rule["match"]["type"] == "exact"
    rules = PermissionRules(tmp_path / "permission_rules.json")
    for rule in built.rules:
        rules.add_rule(rule)
    policy2 = PermissionResolver(
        PermissionConfig(), rules, PermissionStore(),
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )
    assert policy2.command_verdict("bash", command, targets).action == "allow"


def test_opaque_rule_cannot_be_persisted():
    result = build_granted_rule(kind="path:write", tool="bash", action="path")
    assert result.rule is None
    assert result.reason


def test_prefixed_rule_persisted_and_matched(tmp_path):
    target = collect_python_targets(
        'open(f".cili/tmp/pricing/{name}.txt", "w")', str(tmp_path)
    )[0]
    result = build_granted_rule(
        kind="path:write", tool="bash", action=target.display,
        suggested=target.suggested_rule, granted_by="user",
    )
    assert result.rule is not None
    assert result.rule["match"]["type"] == "prefix"

    rules = PermissionRules(tmp_path / "permission_rules.json")
    added = rules.add_rule(result.rule)
    assert added is not None
    assert rules.evaluate_path(
        "path:write",
        os.path.realpath(tmp_path / ".cili/tmp/pricing/other.txt"),
        tool="bash",
    )[0] == "allow"


def test_standard_preset_dynamic_write_goes_to_judge(tmp_path):
    """standard 预设下动态/opaque 写目标交 AI 判定，而非直接弹人工审批。"""
    from core.approval.permission_settings import PRESETS, PermissionConfig
    from core.security.permission_policy import PermissionResolver

    cfg = PermissionConfig.from_dict({**PRESETS["standard"], "judge": {"enabled": True}})
    resolver = PermissionResolver(
        cfg, None, PermissionStore(),
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )
    target = collect_python_targets(
        'for path, url in targets:\n    open(path, "w")', str(tmp_path)
    )[0]
    verdict = resolver.path_verdict(
        "path:write", None, static_prefix=target.static_prefix,
        tool="bash", raw=target.raw,
    )
    assert verdict.action == "ai"


def test_opaque_question_hides_remember_option():
    from core.tools.permission import REMEMBER_LABEL, build_permission_question
    q = build_permission_question({
        "kind": "path:write",
        "display": "写入运行时确定的路径（path；无法静态解析）",
        "dynamic_kind": "opaque",
        "decision_id": "d-opaque",
    })
    assert REMEMBER_LABEL not in q
    assert "无法生成持久规则" in q


def test_prefixed_question_keeps_remember_option():
    from core.tools.permission import REMEMBER_LABEL, build_permission_question
    q = build_permission_question({
        "kind": "path:write",
        "display": "写入 C:/tmp/pricing 下的文件（文件名运行时确定）",
        "dynamic_kind": "prefixed",
        "decision_id": "d-prefixed",
    })
    assert REMEMBER_LABEL in q


def test_prefixed_inside_workspace_allowed(tmp_path):
    """动态前缀在安全区内时不再弹人工审批。"""
    target = collect_python_targets(
        'open(f".cili/tmp/pricing/{name}.txt", "w")', str(tmp_path)
    )[0]
    policy = PathPolicy(
        workspace_root=str(tmp_path), cwd=str(tmp_path),
        permission_store=PermissionStore(),
    )
    verdict = policy.permission_policy.path_verdict(
        "path:write", None, static_prefix=target.static_prefix,
        tool="bash", raw=target.raw,
    )
    assert verdict.action == "allow"


def test_prefixed_traversal_still_asks(tmp_path):
    """含 ../ 的动态表达式仍走审批，避免明显逃逸。"""
    policy = PathPolicy(
        workspace_root=str(tmp_path), cwd=str(tmp_path),
        permission_store=PermissionStore(),
    )
    verdict = policy.permission_policy.path_verdict(
        "path:write", None,
        static_prefix=os.path.realpath(tmp_path / ".cili/tmp"),
        tool="bash", raw="f'.cili/tmp/../{name}'",
    )
    assert verdict.action != "allow"


def test_prefixed_path_verdict_hits_rule(tmp_path):
    target = collect_python_targets(
        'open(f".cili/tmp/pricing/{name}.txt", "w")', str(tmp_path)
    )[0]
    built = build_granted_rule(
        kind="path:write", tool="bash", action=target.display,
        suggested=target.suggested_rule, granted_by="user",
    )
    rules = PermissionRules(tmp_path / "permission_rules.json")
    rules.add_rule(built.rule)
    policy = PathPolicy(
        workspace_root=str(tmp_path), cwd=str(tmp_path),
        permission_rules=rules, permission_store=PermissionStore(),
    )
    verdict = policy.permission_policy.path_verdict(
        "path:write", None, static_prefix=target.static_prefix, tool="bash",
    )
    assert verdict.action == "allow"


def test_relative_path_rule_is_rejected(tmp_path):
    rules = PermissionRules(tmp_path / "permission_rules.json")
    rule = {
        "kind": "path:write", "decision": "allow", "tool": "bash",
        "match": {"type": "prefix", "value": "f'.cili/tmp"},
    }
    assert rules.add_rule(rule) is None


def test_permission_meta_exposes_dynamic_fields(tmp_path):
    target = collect_python_targets(
        'for path, url in targets:\n    open(path, "w")', str(tmp_path)
    )[0]
    policy = PathPolicy(
        workspace_root=str(tmp_path), cwd=str(tmp_path),
        permission_store=PermissionStore(),
    )
    meta = policy.permission_meta(target, tool="bash")
    assert meta["dynamic_kind"] == "opaque"
    assert meta["suggested_rule"] is None
    assert meta["display"]
    assert "无法静态解析" in meta["reason"]
