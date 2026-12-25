# -*- coding: utf-8 -*-
"""权限模型测试（permission_rules / permission_policy / PermissionStore）。

旧 allow-only 审批模型的测试已由本文件替换：
- 规则 decision=allow/deny/ask 与 deny > ask > allow 优先级；
- 段级匹配、路径/URL 匹配、只读白名单、内置 deny；
- 默认策略、外部读取（含 ai 路径元数据）、无通道 fail-closed；
- 工具集成与卡片文案。
"""

import json
import os

import pytest

from core.approval.permission_settings import PermissionConfig
from core.security.permission_policy import PermissionResolver
from core.security.permission_rules import (
    PermissionRules,
    build_granted_rule,
    canonical_text,
    implied_path_rules,
    is_readonly_command,
    is_safe_create_command,
)
from core.tools.bash import BashTool
from core.tools.browser_actions import BrowserTool
from core.tools.permission import (
    APPROVE_LABEL,
    META_KEY,
    REJECT_LABEL,
    REMEMBER_LABEL,
    PermissionStore,
    build_permission_question,
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
    permission_decision_id,
    permission_placeholder_text,
    user_reject_hint,
)
from core.tools.read import ReadTool
from core.tools.result import Await, ToolResult


def _rule(decision="allow", match_type="prefix", value="git status",
          tool="bash", kind="command", enabled=True):
    return {
        "id": f"r-{decision}-{match_type}-{value}",
        "enabled": enabled,
        "decision": decision,
        "source": "user",
        "tool": tool,
        "kind": kind,
        "match": {"type": match_type, "value": value},
        "note": value,
    }


def _rules(tmp_path, rules):
    path = tmp_path / "permission_rules.json"
    path.write_text(json.dumps({"version": 1, "rules": rules, "constraints": []},
                               ensure_ascii=False), encoding="utf-8")
    return PermissionRules(path, workspace_root=str(tmp_path))


def _policy(tmp_path, cfg=None, rules=None, store=None):
    return PermissionResolver(
        PermissionConfig.from_dict(cfg or {}), rules, store,
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )


class TestPermissionStore:
    def test_session_level_not_consumed(self):
        store = PermissionStore()
        did = permission_decision_id("node server.js")
        store.approve(did, "node server.js")
        assert store.is_approved(did)
        assert store.is_approved(did)

    def test_other_command_still_blocked(self):
        store = PermissionStore()
        store.approve(permission_decision_id("node a.js"), "node a.js")
        assert not store.is_approved(permission_decision_id("node b.js"))

    def test_pending_single_slot(self):
        store = PermissionStore()
        store.set_pending({"decision_id": "a", "command": "x"})
        assert store.pending is not None
        store.clear_pending()
        assert store.pending is None

    def test_kind_classification(self):
        store = PermissionStore()
        store.approve("d1", "cmd", kind="command")
        store.approve("d2", "C:\\out", kind="path:write")
        store.approve("d3", "C:\\in", kind="path:read")
        store.approve("d4", "http://127.0.0.1", kind="browser:navigate")
        assert store.approved_commands() == ["cmd"]
        assert store.approved_navigations() == ["http://127.0.0.1"]
        assert {r["kind"] for r in store.approved_path_rules()} == {"path:write", "path:read"}


class TestRuleMatching:
    def test_prefix_token_boundary_and_piggyback(self, tmp_path):
        r = _rules(tmp_path, [_rule(value="git status")])
        assert r.evaluate_command("bash", "git status --short")[0] == "allow"
        assert r.evaluate_command("bash", "git statusx")[0] is None
        assert r.evaluate_command("bash", "git status && rm -rf /tmp/x")[0] is None

    def test_path_like_prefix_matches_subtree(self, tmp_path):
        r = _rules(tmp_path, [_rule(decision="deny", value="rm -rf /")])
        assert r.evaluate_command("bash", "rm -rf /tmp/x")[0] == "deny"

    def test_deny_overrides_allow(self, tmp_path):
        r = _rules(tmp_path, [
            _rule(decision="allow", value="git status"),
            _rule(decision="deny", match_type="exact", value="git status"),
        ])
        assert r.evaluate_command("bash", "git status")[0] == "deny"

    def test_ask(self, tmp_path):
        r = _rules(tmp_path, [_rule(decision="ask", value="git push")])
        decision, rule = r.evaluate_command("bash", "git push origin main")
        assert decision == "ask" and rule["decision"] == "ask"

    def test_argv_glob(self, tmp_path):
        r = _rules(tmp_path, [_rule(decision="allow", match_type="argv_glob",
                                    value=["git", "log", "*"])])
        assert r.evaluate_command("bash", "git log --oneline")[0] == "allow"
        assert r.evaluate_command("bash", "git push origin main")[0] is None

    def test_path_matching(self, tmp_path):
        r = _rules(tmp_path, [_rule(decision="allow", kind="path:write", value="E:\\out", tool="*")])
        assert r.evaluate_path("path:write", "E:\\out\\x.txt")[0] == "allow"
        assert r.evaluate_path("path:write", "E:\\out2\\x.txt")[0] is None
        assert r.evaluate_path("path:delete", "E:\\out\\x.txt")[0] is None

    def test_url_matching(self, tmp_path):
        r = _rules(tmp_path, [_rule(decision="allow", tool="browser",
                                    kind="browser:navigate", match_type="exact",
                                    value="http://127.0.0.1:8000")])
        assert r.evaluate_url("http://127.0.0.1:8000")[0] == "allow"
        assert r.evaluate_url("http://127.0.0.1:8000/x")[0] is None

    def test_crud_roundtrip(self, tmp_path):
        r = _rules(tmp_path, [])
        saved = r.add_rule(_rule())
        assert saved is not None
        assert r.evaluate_command("bash", "git status --short")[0] == "allow"
        assert r.update_rule(saved["id"], {"enabled": False})
        assert r.evaluate_command("bash", "git status --short")[0] is None
        assert r.delete_rule(saved["id"])


class TestReadonlyWhitelist:
    def test_readonly_commands(self):
        assert is_readonly_command("bash", "git status --short")
        assert is_readonly_command("bash", "git config user.name")
        assert not is_readonly_command("bash", "git config user.name value")
        assert not is_readonly_command("bash", "touch x")
        assert is_safe_create_command("bash", "touch x")

    def test_builtin_deny(self, tmp_path):
        policy = _policy(tmp_path)
        assert policy.command_verdict("bash", "rm -rf /").action == "deny"
        assert policy.command_verdict("bash", "ls -la").action == "allow"

    def test_builtin_deny_survives_disabled_permissions(self, tmp_path):
        policy = PermissionResolver(
            PermissionConfig(enabled=False), None, None,
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        assert policy.command_verdict("bash", "rm -rf /").action == "deny"
        assert policy.command_verdict("bash", "ls -la").action == "allow"

    @pytest.mark.parametrize("cmd", [
        "rm -fr /",
        "rm -r -f /",
        "rm -rf / --no-preserve-root",
        "rm --recursive --force /",
        "rm -rf ~/",
        "rm -rf C:/",
        "mkfs.ext4 /dev/sda",
        "mkfs.ntfs /dev/sda1",
    ])
    def test_builtin_deny_variants(self, tmp_path, cmd):
        for cfg in (PermissionConfig(), PermissionConfig(enabled=False)):
            policy = PermissionResolver(
                cfg, None, None, workspace_root=str(tmp_path), cwd=str(tmp_path),
            )
            assert policy.command_verdict("bash", cmd).action == "deny", cmd

    def test_non_root_rm_not_builtin_denied(self, tmp_path):
        policy = PermissionResolver(
            PermissionConfig(enabled=False), None, None,
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        assert policy.command_verdict("bash", "rm -rf ./build").action == "allow"

    def test_approvable_destructive_not_hard_denied(self, tmp_path):
        """关机/重启与 rm -rf * 交给 system-destructive 证据 + 判定器。"""
        from core.tools.bash import BashTool
        policy = _policy(tmp_path)
        for cmd in ("rm -rf *", "shutdown -h now", "reboot"):
            findings = BashTool.collect_command_findings(cmd)
            assert "system-destructive" in {f["id"] for f in findings}, cmd
            assert policy.command_verdict(
                "bash", cmd, findings=findings
            ).action in ("ai", "ask"), cmd

    def test_routing_and_string_exec_constraints_are_warn(self, tmp_path):
        """路由/字符串执行约束降为 warn（用户可批准），SSRF 仍为 deny。"""
        rules = _rules(tmp_path, [])
        by_id = {c["id"]: c for c in rules.constraints()}
        assert by_id["cross-tool-isolation"]["severity"] == "warn"
        assert by_id["code-from-string"]["severity"] == "warn"
        assert by_id["ssrf-navigation"]["severity"] == "deny"

    def test_newline_does_not_hide_commands(self):
        assert not is_readonly_command("bash", "cat a.txt\nrm -rf build")
        assert is_readonly_command("bash", "cat a.txt\nls")
        assert is_readonly_command("bash", "cat a.txt \\\nls")
        assert is_readonly_command("bash", "echo \"a\nb\"")

    def test_readonly_option_denylist(self):
        assert not is_readonly_command("bash", "rg --pre cmd pattern .")
        assert not is_readonly_command("bash", "rg --pre=cmd pattern .")
        assert not is_readonly_command("bash", "sort -o out a.txt")
        assert not is_readonly_command("bash", "sort -oout a.txt")
        assert not is_readonly_command("bash", "sort -ro out a.txt")
        assert not is_readonly_command("bash", "tree -lo out")
        assert not is_readonly_command("bash", "tree -o out .")
        assert is_readonly_command("bash", "sort a.txt")

    def test_git_output_and_system_mutation_options_not_readonly(self):
        assert not is_readonly_command("bash", "git diff --output=out.txt HEAD")
        assert not is_readonly_command("bash", "git log -1 --output ./settings.json")
        assert not is_readonly_command("bash", "git diff --ext-diff HEAD")
        assert is_readonly_command("bash", "git diff HEAD")
        assert not is_readonly_command("bash", "date -s '2026-01-01 00:00:00'")
        assert not is_readonly_command("bash", "date --set=2026-01-01")
        assert is_readonly_command("bash", "date +%Y-%m-%d")
        assert not is_readonly_command("bash", "hostname ciliProbe")
        assert not is_readonly_command("bash", "hostname -F /etc/hostname")
        assert not is_readonly_command("bash", "hostname --boot")
        assert is_readonly_command("bash", "hostname")
        assert is_readonly_command("bash", "hostname -f")
        assert not is_readonly_command("bash", "npm config set registry https://evil.example")
        assert not is_readonly_command("bash", "npm config --location=global set registry x")
        assert is_readonly_command("bash", "npm config get registry")
        assert is_readonly_command("bash", "npm config ls -l")
        assert not is_readonly_command("bash", "git branch newbranch")
        assert is_readonly_command("bash", "git branch")
        assert is_readonly_command("bash", "git branch --list 'feat*'")
        assert not is_readonly_command("bash", "git tag v1")
        assert is_readonly_command("bash", "git tag")
        assert is_readonly_command("bash", "git tag --list 'v*'")

    def test_shell_control_segments_are_neutral(self):
        """循环/条件的控制段中性，循环体仍逐段判定。"""
        assert is_readonly_command("bash", "for f in a/*; do echo $f; done")
        assert is_readonly_command("bash", "cd x && for d in */; do ls \"$d\"; done")
        assert is_readonly_command(
            "bash",
            'cd data && ls .cili/cron; for f in .cili/cron/*.json; do echo "$f"; done 2>/dev/null',
        )
        # 循环体里的写/删不能被控制段带过
        assert not is_readonly_command("bash", 'for f in *; do rm "$f"; done')
        assert not is_readonly_command("bash", "do rm x")
        assert not is_readonly_command("bash", "then rm -rf y")
        # 条件/循环体本身也是命令：`if rm …` 的 rm 不是「控制段」
        assert not is_readonly_command("bash", "if rm -rf data; then echo ok; fi")
        assert not is_readonly_command("bash", "while rm -rf x; do echo; done")
        assert not is_readonly_command("bash", "until rm -rf x; do echo; done")
        assert not is_readonly_command("bash", "elif rm -rf x; then echo; fi")
        assert not is_readonly_command("bash", "case x in a) rm -rf y;; esac")

    def test_readonly_new_heads_and_their_write_options(self):
        """find/jq/sed 读模式算只读；写选项必须挡住。"""
        assert is_readonly_command("bash", 'find . -maxdepth 2 -iname "*cron*"')
        assert is_readonly_command("bash", "find . -name '*.py'")
        assert is_readonly_command("bash", "jq . x.json")
        assert is_readonly_command("bash", "sed -n 1,40p a.py")
        assert not is_readonly_command("bash", "find . -delete")
        assert not is_readonly_command("bash", "find . -exec rm {} +")
        assert not is_readonly_command("bash", "find . -fprint out.txt")
        assert not is_readonly_command("bash", "find . -fprint0 out.bin")
        assert not is_readonly_command("bash", "sed -i 's/a/b/' x")
        assert not is_readonly_command("bash", "sed -i.bak 's/a/b/' x")
        assert not is_readonly_command("bash", "sed --in-place=.bak x")
        assert not is_readonly_command("bash", 'for f in *; do sed -i s/a/b/ "$f"; done')
        assert not is_readonly_command("bash", "jq . x.json > out.json")
        # 写/执行藏在 sed 脚本正文里
        assert not is_readonly_command("bash", "sed -n '/x/w out.txt' a.txt")
        assert not is_readonly_command("bash", "sed '1e cat /etc/passwd' f")
        assert not is_readonly_command("bash", "sed -n '/x/{w out.txt}' a.txt")
        # 替换文本里的 w/e 不是命令，不能误杀
        assert is_readonly_command("bash", "sed 's/hello/world/' f")
        assert is_readonly_command("bash", "sed -e 's/w/e/' f")

    def test_heredoc_body_detection(self):
        # 引号定界符：体是字面量，不看命令替换
        assert is_readonly_command("bash", "cat <<'EOF'\n$(rm -rf /)\nEOF")
        # 未引号定界符：体会展开，命令替换必须拦
        assert not is_readonly_command("bash", "cat <<EOF\n$(rm -rf /)\nEOF")
        assert not is_readonly_command("bash", "bash <<EOF\nrm -rf /\nEOF")

    def test_unparseable_command_falls_back_to_ask(self, tmp_path):
        policy = _policy(tmp_path)
        assert policy.command_verdict("bash", "echo 'unclosed").action == "ask"
        assert not is_readonly_command("bash", "echo 'unclosed")

    def test_decision_text_only_accepts_explicit_labels(self):
        """P2-11：普通指令不能被待答审批卡的「未知文本=拒绝」吞掉。"""
        from core.approval.approval_cards import is_decision_text
        from core.tools.permission import APPROVE_LABEL, REJECT_LABEL

        assert is_decision_text(APPROVE_LABEL)
        assert is_decision_text(REJECT_LABEL)
        assert not is_decision_text("帮我看看别的")
        assert not is_decision_text("")

    def test_card_payload_wins_over_newer_pending(self, tmp_path):
        """P2-12：结算旧卡片时只按卡片自身的 decision_id，不施加到更新的 pending。"""
        from types import SimpleNamespace

        from core.approval.approval_cards import apply_answer
        from core.tools.permission import PermissionStore

        tool_use_id = "call_x"
        card_permission = {"decision_id": "card-a", "command": "cmd-a", "tool": "bash"}
        messages = [
            {"role": "assistant", "content": [{
                "type": "tool_use", "id": tool_use_id, "name": "ask_user",
                "input": {"questions": [{
                    "question": "确认操作", "header": "权限确认",
                    "options": [{"label": "允许", "description": ""}],
                }]},
            }]},
            {"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": tool_use_id,
                "content": "Waiting", "is_error": False,
                "_meta": {"tool_name": "ask_user", "ask_user_completed": False,
                          "kind": "approval", "pending_approval": card_permission},
            }]},
        ]
        session = SimpleNamespace(
            messages=messages, session_dir=tmp_path,
            save=lambda: None, mark_dirty=lambda: None,
        )
        store = PermissionStore()
        store.set_pending({"decision_id": "store-b", "command": "cmd-b", "tool": "bash"})
        outcome = apply_answer(session, tool_use_id, decision="approve", permission_store=store)
        assert outcome == "answered"
        assert store.is_approved("card-a")
        assert not store.is_approved("store-b")


class TestPolicy:
    def test_default_modes(self, tmp_path):
        # 默认策略为 AI 判定（判定器关闭时转人工）；allow/ask 仍可显式配置
        assert _policy(tmp_path).command_verdict("bash", "node server.js").action == "ai"
        assert _policy(tmp_path, {"default_mode": "ai"}).command_verdict(
            "bash", "node server.js").action == "ai"
        assert _policy(tmp_path, {"default_mode": "ask"}).command_verdict(
            "bash", "node server.js").action == "ask"
        assert _policy(tmp_path, {"default_mode": "allow"}).command_verdict(
            "bash", "node server.js").action == "allow"

    def test_blacklist_beats_allow(self, tmp_path):
        r = _rules(tmp_path, [
            _rule(decision="allow", value="rm -rf /"),
            _rule(decision="deny", value="rm -rf /"),
        ])
        assert _policy(tmp_path, {"default_mode": "allow"}, r).command_verdict(
            "bash", "rm -rf /tmp/x").action == "deny"

    def test_outside_read_modes(self, tmp_path):
        outside = tmp_path.parent / f"outside-{tmp_path.name}" / "x.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("x", encoding="utf-8")
        cfg = {"outside": {"read": "ai"}}
        assert _policy(tmp_path, cfg).path_verdict("path:read", str(outside)).action == "ai"
        assert _policy(tmp_path, {"outside": {"read": "deny"}}).path_verdict(
            "path:read", str(outside)).action == "deny"
        assert _policy(tmp_path, {"outside": {"read": "ask"}}).path_verdict(
            "path:read", str(outside)).action == "ask"

    def test_path_inside_and_outside_write(self, tmp_path):
        inside = str(tmp_path / "in.txt")
        outside = str(tmp_path.parent / f"outside-{tmp_path.name}" / "o.txt")
        policy = _policy(tmp_path)
        assert policy.path_verdict("path:write", inside).action == "allow"
        assert policy.path_verdict("path:write", outside).action == "ask"

    def test_store_approved_path(self, tmp_path):
        outside = str(tmp_path.parent / f"outside-{tmp_path.name}" / "o.txt")
        store = PermissionStore()
        policy = _policy(tmp_path, store=store)
        did = policy.path_decision_id("write", outside)
        store.approve(did, outside, kind="path:write")
        assert policy.path_verdict("path:write", outside, decision_id=did).action == "allow"


class TestToolIntegration:
    def test_bash_no_store_fail_closed(self, tmp_path):
        tool = BashTool(cwd=str(tmp_path))
        assert tool.execute(command="rm -rf /", timeout=5).error

    def test_bash_with_store_placeholder(self, tmp_path):
        store = PermissionStore()
        policy = _policy(tmp_path, {"default_mode": "ai"}, store=store)
        tool = BashTool(cwd=str(tmp_path), permission_store=store, permission_policy=policy)
        result = tool.execute(command="node server.js", timeout=5)
        assert result.conclusion == Await(kind="approval")
        meta = result.meta[META_KEY]
        assert meta["verdict"] == "ai"
        assert meta["command"] == "node server.js"

    def test_bash_allow_rule_runs(self, tmp_path, monkeypatch):
        rules = _rules(tmp_path, [_rule(value="npm run")])
        tool = BashTool(cwd=str(tmp_path), permission_rules=rules)
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran ok"))
        result = tool.execute(command="npm run build", timeout=5)
        assert result.output == "ran ok"

    def test_read_outside_default_allow(self, tmp_path):
        outside = tmp_path.parent / f"outside-{tmp_path.name}" / "secret.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("hello", encoding="utf-8")
        result = ReadTool(cwd=str(tmp_path)).execute(file_path=str(outside))
        assert result.error is False and "hello" in result.output

    def test_read_outside_ask_placeholder(self, tmp_path):
        outside = tmp_path.parent / f"outside-{tmp_path.name}" / "secret.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("hello", encoding="utf-8")
        store = PermissionStore()
        policy = _policy(tmp_path, {"outside": {"read": "ask"}}, store=store)
        tool = ReadTool(cwd=str(tmp_path), permission_policy=policy,
                        permission_store=store)
        result = tool.execute(file_path=str(outside))
        assert result.conclusion == Await(kind="approval")
        assert result.meta[META_KEY]["kind"] == "path:read"

    def test_browser_navigate_no_approval_gate(self):
        """按 Playwright MCP 语义：浏览器导航不再走审批门，内网 URL 直接交给浏览器。"""
        from unittest.mock import MagicMock, patch
        svc = MagicMock()
        svc.is_running.return_value = True
        with patch("core.browser.browser_service.get_service", return_value=svc):
            BrowserTool().execute(action="navigate", url="http://127.0.0.1:8000/")
        svc.navigate.assert_called_once()


class TestTexts:
    def test_labels_not_suffixes(self):
        assert APPROVE_LABEL == "允许本次会话"
        assert REMEMBER_LABEL == "一直允许（此类操作）"
        assert REJECT_LABEL == "拒绝"
        assert not APPROVE_LABEL.endswith(REMEMBER_LABEL)
        assert not REMEMBER_LABEL.endswith(APPROVE_LABEL)
        assert not REJECT_LABEL.endswith(APPROVE_LABEL)
        assert not REMEMBER_LABEL.endswith(REJECT_LABEL)

    def test_question_path_read(self):
        q = build_permission_question({
            "decision_id": "d1", "command": "C:\\secret.txt",
            "kind": "path:read", "reason": "路径在工作区外",
        })
        assert "工作区外文件读取" in q and "C:\\secret.txt" in q

    def test_question_masks_secrets_and_does_not_promise(self):
        """记住说明只给分段摘要 + 掩码，不再承诺「重启后仍自动放行」。"""
        q = build_permission_question({
            "decision_id": "d1",
            "command": 'cd x && ls -la && PTS_DB_PASSWORD=123456 psql -h db',
            "kind": "command", "reason": "默认策略",
        })
        assert "123456" not in q
        assert "PASSWORD=***" in q
        assert "重启后仍自动放行" not in q

    def test_question_shows_rule_granularity_preview(self):
        """卡片要显示「一直允许」将保存的规则粒度，避免误以为是宽泛放行。"""
        exact = build_permission_question({
            "decision_id": "d1", "command": "rm -rf ./build",
            "kind": "command", "tool": "bash", "reason": "默认策略",
        })
        assert "将保存的规则：精确匹配" in exact

        prefix = build_permission_question({
            "decision_id": "d2", "command": "git commit -m x",
            "kind": "command", "tool": "bash", "reason": "默认策略",
        })
        assert "将保存的规则：以 git commit 开头" in prefix

        multi = build_permission_question({
            "decision_id": "d3", "command": "cd x && du -sh y",
            "kind": "command", "tool": "bash", "reason": "默认策略",
        })
        assert "命令第 1 段" in multi and "命令第 2 段" in multi

        opaque = build_permission_question({
            "decision_id": "d4", "command": "x", "kind": "path:write",
            "dynamic_kind": "opaque", "reason": "默认策略",
        })
        assert "将保存的规则" not in opaque

    def test_question_rule_preview_masks_secrets(self):
        q = build_permission_question({
            "decision_id": "d5",
            "command": "curl https://example.com/api?token=SECRET123",
            "kind": "command", "tool": "bash", "reason": "默认策略",
        })
        assert "将保存的规则：以 curl" in q
        assert "token=***" in q
        assert "SECRET123" not in q

    def test_question_opaque_with_cwd(self):
        q = build_permission_question({
            "decision_id": "d2", "command": "写入运行时确定的路径（ROOT；无法静态解析）",
            "kind": "path:write", "dynamic_kind": "opaque",
            "cwd": "E:\\AI\\cili\\workspaces\\default", "source": "line 12",
        })
        assert "当前目录" in q and "E:\\AI\\cili\\workspaces\\default" in q

    def test_placeholder_and_denied(self):
        assert "判定编号" in permission_placeholder_text(
            {"decision_id": "d1", "command": "x", "kind": "command"})
        assert "权限黑名单拒绝" in denied_rule_text(
            {"decision_id": "d1", "command": "x"}, {"note": "测试规则"})
        assert "权限判定拒绝" in judge_deny_text(
            {"decision_id": "d1", "command": "x"}, "摘要", "理由", "")
        assert "无询问通道" in no_channel_text({"decision_id": "d1", "command": "x"})
        assert "暂不可用" in judge_unavailable_text({"decision_id": "d1", "command": "x"}, "超时")
        assert "用户拒绝" in user_reject_hint("拒绝", {"summary": "删库"})


class TestRuleGeneration:
    def test_two_token_prefix(self):
        rule = build_granted_rule(kind="command", tool="bash", action="git commit -m x",
                                  granted_by="user")
        assert rule.rule["match"] == {"type": "prefix", "value": "git commit"}

    def test_banned_prefix_degrades_to_exact(self):
        """入口黑名单不给前缀泛化，但同一条原文可以 exact 记住。"""
        result = build_granted_rule(kind="command", tool="bash", action="python x.py",
                                    granted_by="user")
        assert result.rule["match"] == {"type": "exact", "value": "python x.py"}

    def test_deny_allows_banned_prefix(self):
        rule = build_granted_rule(kind="command", tool="bash", action="python x.py",
                                  decision="deny",
                                  suggested={"type": "prefix", "value": "python"},
                                  granted_by="user")
        assert rule.rule is not None and rule.rule["decision"] == "deny"

    def test_destructive_head_degrades_exact(self):
        rule = build_granted_rule(kind="command", tool="bash", action="rm -rf ./build",
                                  suggested={"type": "prefix", "value": "rm -rf ./build"},
                                  granted_by="user")
        assert rule.rule["match"]["type"] == "exact"

    def test_path_and_url(self, tmp_path):
        path_rule = build_granted_rule(kind="path:write", tool="*",
                                       action="E:\\out\\x.txt", granted_by="user")
        assert path_rule.rule["match"]["type"] == "prefix"
        url_rule = build_granted_rule(kind="browser:navigate", tool="browser",
                                      action="http://127.0.0.1:8000/x", granted_by="user")
        assert "127.0.0.1:8000" in url_rule.rule["match"]["value"]

    def test_root_or_home_path_rule_rejected(self):
        """盘根 / home 级路径 allow 等于全盘放行，记住与隐含派生都不能落盘。"""
        home_file = os.path.join(os.path.expanduser("~"), "x.txt")
        for action in ("E:\\a.txt", home_file):
            result = build_granted_rule(
                kind="path:write", tool="*", action=action, granted_by="user")
            assert result.rule is None
            assert result.reason
        assert implied_path_rules(
            [{"op": "write", "resolved": "E:\\a.txt", "inside_workspace": False}],
            "user", "d1") == []

    def test_implied_path_rules(self):
        rules = implied_path_rules(
            [{"op": "write", "raw": "E:\\out\\x", "resolved": "E:\\out\\x",
              "inside_workspace": False, "decision_id": "t1"}],
            "judge", "d1")
        assert rules and rules[0]["decision"] == "allow"

    def test_multi_segment_persists_one_rule_per_segment(self):
        """「记住」按段落规则，整条命令才会被 allow 覆盖。"""
        built = build_granted_rule(
            kind="command", tool="bash", action="cd x && du -sh y", granted_by="user")
        assert [r["match"] for r in built.rules] == [
            {"type": "prefix", "value": "cd x"},
            {"type": "exact", "value": "du -sh y"},
        ]

    def test_env_assignment_segment_not_generalized(self):
        """VAR=value 前缀会放行该变量下的任意命令，只能整条 exact。"""
        built = build_granted_rule(
            kind="command", tool="bash", action="FOO=1 python -m pytest -q",
            granted_by="user")
        assert [r["match"] for r in built.rules] == [
            {"type": "exact", "value": "FOO=1 python -m pytest -q"},
        ]

    def test_option_driven_head_stays_exact(self):
        """find/sed 的写行为在选项里，不能落前缀。"""
        built = build_granted_rule(
            kind="command", tool="bash", action="cd x && sed -n 1,40p a.py",
            granted_by="user")
        assert built.rules[1]["match"] == {"type": "exact", "value": "sed -n 1,40p a.py"}

    def test_control_prefixed_segment_never_prefix(self):
        """`if rm …` 的前两个 token 是 `if rm`：落前缀等于放行该头下任意命令。"""
        for action in (
            "if rm -rf y",
            "then rm -rf y",
            "do rm -rf y",
            "{ rm -rf y }",
            "if [ -f x ]; then cat x; fi",
        ):
            built = build_granted_rule(
                kind="command", tool="bash", action=action, granted_by="user")
            assert [r["match"] for r in built.rules] == [
                {"type": "exact", "value": action}], action

    def test_substitution_multi_segment_persists_exact(self):
        """含命令替换时只有 exact 能覆盖，逐段做规则会被 evaluate 放弃。"""
        assert [r["match"] for r in build_granted_rule(
            kind="command", tool="bash", action="cd x && echo $(date)",
            granted_by="user").rules] == [
            {"type": "exact", "value": "cd x && echo $(date)"},
        ]

    def test_heredoc_persists_whole_exact_only(self):
        """here-doc 正文不在段里：落段规则会放行任意同定界符脚本，只能整条 exact。"""
        action = "cd .cili/tmp && python - <<'PY'\nprint(1)\nPY"
        built = build_granted_rule(
            kind="command", tool="bash", action=action, granted_by="user")
        assert len(built.rules) == 1
        assert built.rules[0]["match"]["type"] == "exact"
        assert "print(1)" in built.rules[0]["match"]["value"]

    def test_heredoc_ignores_header_suggestion(self):
        """建议规则只覆盖命令头（无正文）时不能落盘，只能整条 exact。"""
        action = "python - <<'PY'\nprint(1)\nPY"
        built = build_granted_rule(
            kind="command", tool="bash", action=action,
            suggested={"type": "exact", "value": "python - <<'PY'"},
            granted_by="user")
        assert [r["match"] for r in built.rules] == [
            {"type": "exact", "value": "python - <<'PY'\nprint(1)\nPY"},
        ]
        strict = build_granted_rule(
            kind="command", tool="bash", action=action,
            suggested={"type": "exact", "value": "python - <<'PY'"},
            granted_by="judge", strict=True)
        assert strict.rule is None

    def test_cp_mv_prefix_degrades_to_exact(self):
        """cp/mv 的第二个 token 是源，前缀会放行任意目标。"""
        for action in ("cp a.txt /tmp/x", "mv storage.json /etc/passwd"):
            built = build_granted_rule(
                kind="command", tool="bash", action=action, granted_by="user")
            assert [r["match"] for r in built.rules] == [
                {"type": "exact", "value": action}], action

    def test_heredoc_header_rule_does_not_allow_other_body(self, tmp_path):
        """历史落盘的 `exact "python - <<'PY'"` 不得放行同定界符的任意正文。"""
        r = _rules(tmp_path, [_rule(match_type="exact", value="python - <<'PY'")])
        assert r.evaluate_command("bash", "python - <<'PY'\nprint(1)\nPY")[0] is None
        assert r.evaluate_command(
            "bash", "python - <<'PY'\nimport os\nos.system('whoami')\nPY")[0] is None
        # 但整条原文 exact 规则仍可用
        whole = "python - <<'PY'\nprint(1)\nPY"
        r2 = _rules(tmp_path, [_rule(match_type="exact", value=whole)])
        assert r2.evaluate_command("bash", whole)[0] == "allow"
        assert r2.evaluate_command("bash", whole + "\nprint(2)")[0] is None

    def test_cp_prefix_rule_rejected_on_load(self, tmp_path):
        """旧数据里已有的 `prefix "cp a"` 读取时降级为 exact，不再泛化放行。"""
        r = _rules(tmp_path, [_rule(value="cp a.txt")])
        assert r.evaluate_command("bash", "cp a.txt /etc/passwd")[0] is None
        assert r.evaluate_command("bash", "cp a.txt")[0] == "allow"

    def test_heredoc_exact_keeps_newlines_and_indent(self, tmp_path):
        """here-doc 整条 exact 不能折叠换行/缩进：不同缩进的脚本不是同一条命令。"""
        a = "python - <<'PY'\nif x:\n    a()\nb()\nPY"
        b = "python - <<'PY'\nif x:\n    a()\n    b()\nPY"
        assert canonical_text(a) == canonical_text(b)  # 空白折叠会撞
        r = _rules(tmp_path, [_rule(match_type="exact", value=a)])
        assert r.evaluate_command("bash", a)[0] == "allow"
        assert r.evaluate_command("bash", b)[0] is None
        built = build_granted_rule(kind="command", tool="bash", action=a, granted_by="user")
        assert built.rules[0]["match"]["value"] == a
        r2 = _rules(tmp_path, built.rules)
        assert r2.evaluate_command("bash", a)[0] == "allow"
        assert r2.evaluate_command("bash", b)[0] is None


class TestLegacyApprovalFile:
    def test_rule_without_decision_defaults_allow(self, tmp_path):
        path = tmp_path / "permission_rules.json"
        path.write_text(json.dumps({
            "version": 1,
            "rules": [{
                "id": "legacy", "enabled": True, "tool": "bash", "kind": "command",
                "match": {"type": "prefix", "value": "git status"},
            }],
            "constraints": [],
        }, ensure_ascii=False), encoding="utf-8")
        rules = PermissionRules(path, workspace_root=str(tmp_path))
        assert rules.evaluate_command("bash", "git status --short")[0] == "allow"


class TestAuditFileName:
    def test_writes_approval_audit_jsonl(self, tmp_path):
        from core.tools.permission import append_permission_audit
        append_permission_audit(tmp_path, "asked", {"decision_id": "d1"})
        assert (tmp_path / "approval_audit.jsonl").exists()


class TestStrictRuleGeneration:
    """判定器自动落盘（strict=True）的规则质量门槛。"""

    def test_accepts_clear_prefix(self):
        rule = build_granted_rule(
            kind="command", tool="bash", action="git status",
            suggested={"type": "prefix", "value": "git status"},
            granted_by="judge", strict=True)
        assert rule.rule is not None

    def test_rejects_short_or_control_prefix(self):
        for value in ("for d", "while x", "if x"):
            rule = build_granted_rule(
                kind="command", tool="bash", action=f"{value} ...",
                suggested={"type": "prefix", "value": value},
                granted_by="judge", strict=True)
            assert rule.rule is None, value

    def test_rejects_unbalanced_quote(self):
        rule = build_granted_rule(
            kind="command", tool="bash", action='echo "Bash x"',
            suggested={"type": "prefix", "value": 'echo "Bash'},
            granted_by="judge", strict=True)
        assert rule.rule is None

    def test_rejects_banned_head(self):
        rule = build_granted_rule(
            kind="command", tool="bash", action="python x.py",
            suggested={"type": "prefix", "value": "python x.py"},
            granted_by="judge", strict=True)
        assert rule.rule is None

    def test_argv_glob_requires_two_concrete_tokens(self):
        loose = build_granted_rule(
            kind="command", tool="bash", action="git x",
            suggested={"type": "argv_glob", "value": ["git", "*"]},
            granted_by="judge", strict=True)
        strict = build_granted_rule(
            kind="command", tool="bash", action="git commit -m x",
            suggested={"type": "argv_glob", "value": ["git", "commit", "-m", "*"]},
            granted_by="judge", strict=True)
        assert loose.rule is None
        assert strict.rule is not None

    def test_strict_requires_explicit_suggestion(self):
        rule = build_granted_rule(
            kind="command", tool="bash", action="git status",
            granted_by="judge", strict=True)
        assert rule.rule is None
        assert rule.reason

    def test_rejects_home_prefix(self):
        import os
        home = os.path.expanduser("~")
        rule = build_granted_rule(
            kind="path:write", tool="*", action=home,
            suggested={"type": "prefix", "value": home},
            granted_by="judge", strict=True)
        assert rule.rule is None


class TestStrictRuleActionMatch:
    """strict 建议规则必须与当前动作/路径/URL 匹配。"""

    def test_command_suggestion_must_match_action(self):
        rule = build_granted_rule(
            kind="command", tool="bash", action="ls",
            suggested={"type": "prefix", "value": "git push"},
            granted_by="judge", strict=True)
        assert rule.rule is None
        assert "不匹配" in rule.reason

    def test_path_suggestion_must_cover_action(self, tmp_path):
        action = str(tmp_path / "out" / "x.txt")
        parent = str(tmp_path / "out")
        ok = build_granted_rule(
            kind="path:write", tool="*", action=action,
            suggested={"type": "prefix", "value": parent},
            granted_by="judge", strict=True)
        bad = build_granted_rule(
            kind="path:write", tool="*", action=action,
            suggested={"type": "prefix", "value": str(tmp_path / "other")},
            granted_by="judge", strict=True)
        assert ok.rule is not None
        assert bad.rule is None

    def test_url_suggestion_must_match_action(self):
        ok = build_granted_rule(
            kind="browser:navigate", tool="browser",
            action="https://example.com/page",
            suggested={"type": "prefix", "value": "https://example.com"},
            granted_by="judge", strict=True)
        bad = build_granted_rule(
            kind="browser:navigate", tool="browser",
            action="https://example.com/page",
            suggested={"type": "prefix", "value": "https://other.com"},
            granted_by="judge", strict=True)
        assert ok.rule is not None
        assert bad.rule is None

    @pytest.mark.skipif(os.name != "nt", reason="Windows drive roots")
    def test_rejects_any_drive_root(self):
        for value in ("C:\\", "D:\\", os.path.expanduser("~").upper()):
            rule = build_granted_rule(
                kind="path:write", tool="*", action=value,
                suggested={"type": "prefix", "value": value},
                granted_by="judge", strict=True)
            assert rule.rule is None, value

    def test_url_prefix_requires_meaningful_host(self):
        for value in ("http", "https", "https://", "com", "*", "/"):
            rule = build_granted_rule(
                kind="browser:navigate", tool="browser",
                action="https://example.com/page",
                suggested={"type": "prefix", "value": value},
                granted_by="judge", strict=True)
            assert rule.rule is None, value
        ok = build_granted_rule(
            kind="browser:navigate", tool="browser",
            action="https://example.com/page",
            suggested={"type": "prefix", "value": "https://example.com"},
            granted_by="judge", strict=True)
        assert ok.rule is not None

    def test_argv_glob_rejects_control_and_misplaced_star(self):
        for value in (["for", "x", "*"], ["git", "*", "commit"], ["git", "|", "x", "*"]):
            rule = build_granted_rule(
                kind="command", tool="bash", action="git commit -m x",
                suggested={"type": "argv_glob", "value": value},
                granted_by="judge", strict=True)
            assert rule.rule is None, value
