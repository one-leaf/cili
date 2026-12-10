"""Loop - 统一循环编排层（Step 4）。

交互（master）与自主（worker/lite）两套循环统一为一个骨架：
LoopPolicy 携带行为参数，PhaseMachine 管理 autonomous 的执行/检查阶段转移。
单回合原子单位是 Runner.run_round（压缩→LLM 调用），本层只做编排：
迭代计数、stop、预算注入、检查阶段、审批卡合成、wait_for_external、
落盘触发、finalize。

职责边界：
- Context：消息状态
- Runner：单回合执行（run_round / execute_tool）
- Loop：while 编排与模式差异（差异点①无工具调用、②工具结果 handler）
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core.permission_settings import PermissionConfig, get_permission_config
from core.security.permission_judge import JudgeDecision
from core.security.permission_rules import build_granted_rule, implied_path_rules
from core.security.permission_state import append_permission_audit
from core.session import get_turn_user_intent, recent_user_texts
from core.session_runner_runtime import hooks_bridge
from core.session_runner_runtime.tool_batch import execute_tool_calls
from core.tools.permission import (
    META_KEY,
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
)
from core.untrusted import (
    TRUSTED_COMMAND_HEADER,
    UNTRUSTED_DATA_BEGIN,
    UNTRUSTED_DATA_END,
    split_inbox_messages,
)

logger = logging.getLogger(__name__)

# ─── autonomous 运行时常量（原 core/session_runner.py 模块级，迁移至此避免循环导入）───

BUDGET_WARN_RATIO = 0.8  # 迭代额度使用率达到 80% 时注入一次预警提示
BUDGET_FINAL_RATIO = 0.95  # 达到 95% 时跳过检查阶段，直接兜底总结交付

BUDGET_WARN_PROMPT = (
    "## 额度预警\n\n"
    "迭代额度已使用 {used}/{total}。请评估当前进度：\n"
    "- 不要再扩展新的工作面\n"
    "- 已开始的工作尽快完成，准备收尾总结"
)

BUDGET_FINAL_PROMPT = (
    "## 额度即将耗尽\n\n"
    "迭代额度即将用尽（{used}/{total}）。**立即停止发起新的工具调用**，"
    "直接输出最终总结报告，必须包含：\n"
    "1. 已完成的工作与产出位置\n"
    "2. 未完成/未验证的部分及原因\n"
    "3. 供父代理继续的后续建议"
)

SUBAGENT_WRAPUP_PROMPT = (
    "## 收尾交接\n\n"
    "本次执行的额度即将用尽。**不要再发起新的工具调用**，直接在最终回复里输出"
    "交接总结，用固定小标题组织：\n"
    "1. 已完成的工作与产出位置\n"
    "2. 未完成/未验证的部分及原因\n"
    "3. 关键决策与注意事项\n"
    "4. 验证状态（已运行/未运行的检查）\n"
    "5. 下一步建议"
)

# Check phase prompt (injected after main execution completes)
CHECK_PROMPT = (
    "## 检查阶段\n\n"
    "执行阶段已完成。现在进入 **检查** 环节，逐项验证任务是否正确完成，"
    "不允许只凭之前的工具结果印象下结论：\n\n"
    "1. 重新阅读上方的「任务目标」和「执行计划」，提炼可验证的验收标准\n"
    "2. 逐项核对执行结果：每一项都要**用工具取证**（运行测试、读取实际文件、"
    "检查输出与配置），不要仅凭记忆\n"
    "3. 如发现遗漏或错误，**立即修复**，并在修复后重新验证该项\n"
    "4. 全部核对完成后，输出最终总结报告，**必须包含**：\n"
    "   - 已逐项验证的内容（附取证来源）\n"
    "   - 未能验证或未验证的项及原因\n"
    "   - 检查过程中修复的问题\n"
    "5. 总结前回顾本次任务：若发现值得跨会话复用的**非显然知识**"
    "（操作经验、关键决策、踩坑教训），用 `memory(action='store')` 存入"
    "（type 选 skill 或 fact）\n"
)

# 循环重复警告（检测到连续相同操作时注入）
# 等待/轮询类调用重复是合理的，不计入「相同操作」死循环。
# 按 action 收窄：clock 只有 sleep 合理，clock now 连续重复仍应警告。
LOOP_REPEAT_EXEMPT_ACTIONS: dict[str, frozenset[str]] = {
    "clock": frozenset({"sleep"}),
    "agent": frozenset({"status", "list"}),
    "message_bus": frozenset({"check", "receive"}),
    "workflow": frozenset({"status", "runs", "get_run"}),
    "cron": frozenset({"history"}),
}
_BASH_SLEEP_RE = re.compile(r"^\s*sleep\s+\d+(?:\.\d+)?\s*$")


def _is_wait_call(name: str, args_json: str) -> bool:
    """单个工具调用是否是合理等待/轮询。"""
    try:
        args = json.loads(args_json) if args_json else {}
    except (json.JSONDecodeError, TypeError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    if name == "bash":
        return bool(_BASH_SLEEP_RE.match(str(args.get("command") or "")))
    if name == "browser_wait_for":
        return True
    exempt = LOOP_REPEAT_EXEMPT_ACTIONS.get(name)
    if not exempt:
        return False
    return str(args.get("action") or "") in exempt


def _is_wait_signature(tool_sig: tuple) -> bool:
    return bool(tool_sig) and all(_is_wait_call(name, args) for name, args in tool_sig)

LOOP_REPEAT_WARNING = (
    "## ⚠️ 操作重复警告\n\n"
    "检测到你在最近 **{count} 次**连续迭代中重复执行了以下操作，但未能取得实质进展：\n\n"
    "> {detail}\n\n"
    "**请立即改变策略**：\n"
    "- 反复调用同一工具结果相同 → 换一种查询方式或完全不同的工具\n"
    "- 确实无法继续 → 直接输出当前已知内容的总结报告，**不要继续重复**\n"
)

LOOP_REPEAT_STRONG_WARNING = (
    "## 🛑 严重重复警告（第 {strong_count} 次）\n\n"
    "你已连续 **{count} 次**重复执行以下操作，系统已多次警告但未见改善：\n\n"
    "> {detail}\n\n"
    "**必须立即停止当前策略，重新评估任务**：\n"
    "1. 停止当前方法，回顾任务目标和已有进展\n"
    "2. 采用完全不同的工具或方法（例如：用 browser 替代 web_search）\n"
    "3. 如果判断无法继续，直接输出总结报告，不要再次重复\n"
)


def should_persist_judge_decision(decision, cfg, teen_unlocked: bool) -> bool:
    """判定器放行后是否允许自动落盘规则：只接受低风险 + 显式建议。"""
    return bool(
        cfg.judge.persist_allow
        and decision.risk == "low"
        and decision.source == "judge"
        and decision.suggested_rule
        and not teen_unlocked
    )


def _response_message_meta(response) -> dict:
    """assistant 消息 _meta：真实 LLMResponse 带思考耗时，测试替身退化为 model。"""
    builder = getattr(response, "message_meta", None)
    if callable(builder):
        return builder()
    return {"model": getattr(response, "model", "")}


class LoopPolicy:
    """循环行为参数：结构参数冻结，运行参数实时读 runner。

    结构参数（mode / on_max_iterations）由 SessionRunner 构造时固定；
    运行参数（迭代/检查/预算/流式）读 runner 与 role_cfg 的实时值——
    运行时改 runner.max_iterations / role_cfg.check_iterations 立即生效
    （测试与 config 热重载均依赖此行为）。
    """

    def __init__(
        self,
        runner: Any,
        mode: str = "interactive",
        on_max_iterations: str = "soft",
    ):
        self.runner = runner
        self.mode = mode
        self.on_max_iterations = on_max_iterations  # "soft" 提示 / "hard" 兜底总结

    @property
    def max_iterations(self) -> int:
        return self.runner.max_iterations

    @property
    def check_phase(self) -> bool:
        return self.runner.role_cfg.check_phase

    @property
    def check_iterations(self) -> int | None:
        return self.runner.role_cfg.check_iterations

    @property
    def budget_notice(self) -> bool:
        return self.runner.role_cfg.budget_notice

    @property
    def max_consecutive_failures(self) -> int | None:
        return getattr(self.runner, "max_consecutive_failures", None)

    @property
    def streaming(self) -> bool:
        if self.mode == "interactive":
            return bool(getattr(self.runner, "_streaming", True))
        return self.runner.role_cfg.streaming


@dataclass
class LoopTurnState:
    """循环内的跨轮临时状态（不落盘，每次 _run_loop 重建）。

    与 ``core.exec_state.ExecStatus`` 无关：后者是落盘的执行生命周期，
    这里是熔断计数、审批待答等循环局部量。
    """

    consecutive_failures: int = 0
    wait_for_external: bool = False
    external_already: bool = False
    loop_history: list[tuple[str, tuple]] = field(default_factory=list)
    loop_warned_at: int = 0


class NoToolCallOutcome:
    """无工具调用轮的后续动作决定（差异点①）。"""

    __slots__ = ("done", "action")

    def __init__(self, done: bool, action: str):
        self.done = done
        self.action = action  # complete/deliver/budget_wrapup/enter_check/check_complete


class PhaseMachine:
    """autonomous 执行/检查阶段状态机；interactive 单相（无阶段转移）。"""

    def __init__(self, policy: LoopPolicy):
        self.policy = policy
        self.in_check_phase = False
        self.check_iters = 0
        self.max_check_iterations: int | None = None

    def decide_no_tool_calls(self, budget_final_triggered: bool) -> NoToolCallOutcome:
        """无工具调用轮：决定是交付/进入检查还是继续等待。"""
        if self.policy.mode != "autonomous":
            return NoToolCallOutcome(done=True, action="complete")
        if not self.in_check_phase:
            if self.policy.budget_notice and budget_final_triggered:
                # 额度兜底下跳过检查阶段，直接交付总结
                return NoToolCallOutcome(done=True, action="budget_wrapup")
            if not self.policy.check_phase:
                return NoToolCallOutcome(done=True, action="deliver")
            return NoToolCallOutcome(done=False, action="enter_check")
        return NoToolCallOutcome(done=True, action="check_complete")

    def enter_check(self, current_iteration: int) -> None:
        """主阶段结束 → 进入检查阶段。

        current_iteration 为进入检查那一轮的 0 基迭代号；检查轮次上限
        以 max(已耗迭代, 配置) 起算，保证已耗用额度不会压缩检查轮次。
        None = 不设上限，仅由总迭代额度兜底。
        """
        self.in_check_phase = True
        self.check_iters = 0
        ci = self.policy.check_iterations
        self.max_check_iterations = max(current_iteration, ci) if ci is not None else None

    def on_tool_round(self) -> bool:
        """检查阶段工具调用轮：计数；返回 True 表示超上限应强制收尾。"""
        if not self.in_check_phase:
            return False
        self.check_iters += 1
        return self.max_check_iterations is not None and self.check_iters > self.max_check_iterations

    def mark_check_complete(self) -> None:
        """检查阶段文本收尾轮：计数（check_iterations 含收尾轮）。"""
        self.check_iters += 1


class Loop:
    """统一循环编排：交互与自主共用同一 while 骨架。"""

    def __init__(self, runner: Any, policy: LoopPolicy):
        self.runner = runner
        self.policy = policy
        self.phase_machine = PhaseMachine(policy)

    # ─── 入口 ───────────────────────────────────────────────────────

    def run_interactive(self) -> None:
        """交互回合循环主体（run()/resume_* 薄入口调用）。"""
        runner = self.runner
        # 入口结算过期审批（只结算、不恢复）：重启/淘汰后首次加载或看门狗
        # 未覆盖时，避免用户新消息被误判为旧审批的答案。duck-typing：测试替身可缺。
        settle = getattr(runner, "_settle_expired_approvals", None)
        if callable(settle):
            settle()
        # 入口排空：用户发新消息前后台子代理已完成的通知，注入到 messages，LLM 第一轮即可见
        self._drain_session_notifications()
        runner._sync_to_session()
        runner.session.save()
        # P0 插桩：无监听器时为空操作（§4.2 #1/#13）
        hooks_bridge.waterfall(runner, "turn/start", state=runner)
        self._run_loop(autonomous=False)
        # 异常路径不发 turn/end：保持原有「异常上抛」语义，收尾由 P1 persistence 承接
        hooks_bridge.emit(
            runner, "turn/end", state=runner,
            status="stopped" if runner._stopped else "completed",
            summary=self._last_assistant_text(),
        )

    def run_autonomous(self) -> dict[str, Any]:
        """自主执行循环，返回结构化结果。"""
        runner = self.runner
        runner._started_at = datetime.now()
        runner._stopped = False
        runner._running = True
        runner._budget_warn_triggered = False
        runner._budget_final_triggered = False
        # 构建 pinned 任务消息（任务+计划，压缩免疫）
        runner.add_message("user", runner._build_task_message(), meta={"pinned": True})
        from core import dynamic_context
        # pinned 任务落盘后写记忆/接口 baseline 与环境 system（与 interactive 同形）
        dynamic_context.ensure_baseline(runner)
        hooks_bridge.waterfall(runner, "turn/start", state=runner)
        result: dict[str, Any] = {}
        try:
            result = self._run_loop(autonomous=True) or {}
            return result
        finally:
            hooks_bridge.emit(
                runner, "turn/end", state=runner,
                status=str(result.get("status", "completed")),
                summary=str(result.get("summary", "")),
            )
            # 循环结束后按块对比追加记忆/接口 diff
            dynamic_context.sync_diff(runner)
            runner._running = False

    # ─── 统一骨架 ───────────────────────────────────────────────────

    def _run_loop(self, autonomous: bool) -> dict[str, Any] | None:
        """两套循环统一骨架：interactive 返回 None，autonomous 返回结果 dict。

        各 break 出口均用 return，因此 while 正常结束（条件为假）等价于
        迭代额度耗尽 → on_max_iterations（soft 提示 / hard 兜底总结）。
        """
        runner = self.runner
        policy = self.policy
        pm = self.phase_machine

        # 迭代计数：interactive 用 runner._turn_iterations（resume 累计基准），
        # autonomous 用局部 n 从 0 起（每执行独立）
        n = 0 if autonomous else runner._turn_iterations

        # 批处理跨轮状态（熔断计数跨轮累计；审批/等待每轮重置）
        # 循环重复检测：loop_history 为 [(text_sig, tool_sig), ...]，
        # loop_warned_at 为上次警告时的重复次数（避免同一阈值重复警告）
        state = LoopTurnState()

        max_iterations = policy.max_iterations

        while n < max_iterations:
            # ── stop 检查（父代理停止或流式中断标记）──
            if runner._stopped or (autonomous and runner.stop_check and runner.stop_check()):
                if autonomous:
                    runner._finalize("stopped", "Stopped by user", n)
                    return self.autonomous_result("stopped", "Stopped by user", n)
                logger.info(f"[SessionRunner:{runner.role}] 已停止")
                runner._sync_to_session()
                runner.session.save()
                runner.sink.on_text("\n\n[已停止]")
                return None

            # ── message_bus 待读消息排空（两种模式）──
            # interactive：后台子代理完成通知（子 Runner → master）；
            # autonomous：master/兄弟代理发来的定向消息——子代理只在这里能
            # 看到消息（此前只有 interactive 排空，发给运行中子代理的消息
            # 无人消费，终态后随注册一起消失）。
            # 注入为 user 消息并标记 _meta.background_notification=True
            # （LLM 可见但前端跳过渲染）。仍在迭代顶部投递，绝不在工具批
            # 中间插入（保住 tool_use → tool_result 配对）。
            self._drain_session_notifications()
            if not autonomous:
                # ── 排队用户消息投递（安全边界①：迭代顶部）──
                # stop 检查与后台通知之后、压缩与 LLM 调用之前：把运行中
                # 用户追加的消息合并成一条 user 消息插入，本轮 LLM 即可见。
                # 绝不在工具批执行中间投递（保住 tool_use → tool_result 配对）。
                runner._drain_queued_user_messages()

            # ── 额度预警（autonomous，stop 已排除）──
            if autonomous and policy.budget_notice:
                runner._inject_budget_notice(n)

            n += 1
            runner._turn_iterations = n  # 同步计数（resume 保留累计；子代理收尾比例要用）

            # P0 插桩：pre-step 在消息入上下文前（§4.2 #2）；无监听器时为空操作
            hooks_bridge.waterfall(runner, "agent/pre-step", state=runner, pending=[])

            # ── 循环重复检测（在 LLM 调用前注入警告，使 LLM 可见）──
            self._check_loop_repetition(state)

            # ── LLM 调用 ──
            if autonomous:
                try:
                    # P0 插桩：请求定型前（§4.2 #4，waterfall；无监听器返回 None）
                    hooks_bridge.waterfall(runner, "llm/pre-call", state=runner, spec=None)
                    response = runner._call_llm(
                        streaming=policy.streaming,
                        system_prompt=runner._system_prompt,
                    )
                except Exception as e:
                    # runner 已抛用户可读 RuntimeError（统一 taxonomy 文案），直接取 str(e)，
                    # 避免二次 format_llm_error 把文案再包一层「LLM 请求失败: ...」。
                    summary = str(e)
                    task_brief = runner.task[:50].replace("\n", " ")
                    logger.error(
                        f"[SessionRunner:{runner.role}] LLM 错误 (iter={n - 1}, exec={runner._exec_id}, "
                        f"task='{task_brief}'): {summary}"
                    )
                    runner._finalize("error", summary, n - 1)
                    return self.autonomous_result("error", summary, n - 1)
                if runner._stopped:
                    runner._finalize("stopped", "Stopped by user", n - 1)
                    return self.autonomous_result("stopped", "Stopped by user", n - 1)
            else:
                system_prompt = runner._build_system_prompt()
                # P0 插桩：请求定型前（§4.2 #4，waterfall）
                hooks_bridge.waterfall(runner, "llm/pre-call", state=runner, spec=None)
                response = runner._call_llm(
                    streaming=policy.streaming,
                    system_prompt=system_prompt,
                )
                if runner._stopped:
                    logger.info(f"[SessionRunner:{runner.role}] 已停止")
                    runner._sync_to_session()
                    runner.session.save()
                    return None

            tool_calls = response.get_tool_calls()

            # ── 记录本轮签名（循环重复检测用）──
            if tool_calls:
                text_sig = response.get_text()[:80] if response.get_text() else ""
                # 工具签名包含 (名称, 参数JSON)，顺序敏感——
                # 不同参数产生不同签名，避免 Grep("foo") 与 Grep("bar") 被误判为重复
                tool_sig = tuple(
                    (getattr(b, "name", ""), getattr(b, "arguments", ""))
                    for b in tool_calls
                )
                state.loop_history.append((text_sig, tool_sig))

            if not tool_calls:
                # P0 插桩：模型不再欠响应，回合即将关闭（§4.2 #12）
                hooks_bridge.serial(runner, "turn/stopping", state=runner, n=n)
                # 差异点①：无工具调用 → 交付/转检查（autonomous）或回合完成（interactive）
                if not autonomous:
                    runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                    runner._sync_to_session()
                    runner.session.save()
                    # ── 排队用户消息投递（安全边界②：自然结束出口）──
                    # 模型本来要结束回合，但此时有排队输入：合并投递并继续，
                    # 不必等用户再发一次（否则排队消息只能靠下次任意回合带走）。
                    if runner._drain_queued_user_messages():
                        continue
                    return None

                outcome = pm.decide_no_tool_calls(runner._budget_final_triggered)
                if outcome.done:
                    if outcome.action == "budget_wrapup":
                        summary = response.get_text() or "预算耗尽，模型未输出总结"
                        runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                        runner._finalize("completed", summary, n)
                        return self.autonomous_result("completed", summary, n, budget_wrapup=True)
                    if outcome.action == "deliver":
                        summary = response.get_text()
                        runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                        runner._finalize("completed", summary, n)
                        return self.autonomous_result("completed", summary, n)
                    # check_complete：检查阶段文本收尾 → 任务真正完成
                    pm.mark_check_complete()
                    summary = response.get_text()
                    runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                    runner._save_progress(n, phase="finalizing", force=True)
                    runner._finalize("completed", summary, n)
                    return self.autonomous_result(
                        "completed", summary, n, check_iterations=pm.check_iters
                    )

                # enter_check：主阶段结束 → 注入检查提示转检查
                summary = response.get_text()
                runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                runner.add_message("user", CHECK_PROMPT, meta={"pinned": True})
                pm.enter_check(n - 1)
                # 立即广播阶段切换（不等下一批工具调用，否则前端最长几十秒
                # 仍显示旧状态；检查阶段曾被误渲染为「任务已结束」）
                runner._save_progress(n - 1, phase="check", force=True)
                logger.debug(
                    f"[SessionRunner:{runner.role}] 进入检查阶段 (iter={n - 1}, "
                    f"max_check={pm.max_check_iterations}, exec={runner._exec_id})"
                )
                continue

            # ── 检查阶段轮次上限（autonomous 工具调用轮）──
            if autonomous and pm.on_tool_round():
                summary = response.get_text() or "检查阶段超出最大迭代次数"
                runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                runner._finalize("completed", summary, n)
                logger.warning(
                    f"[SessionRunner:{runner.role}] 检查阶段超出迭代上限 "
                    f"(iter={n - 1}, max={pm.max_check_iterations})"
                )
                return self.autonomous_result(
                    "completed", summary, n, check_iterations=pm.check_iters
                )

            # ── 添加 assistant 消息（工具调用轮）──
            runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))

            # ── 工具批执行（差异点②：结果 handler 模式专属）──
            if autonomous:
                phase = "check" if pm.in_check_phase else "running"
                # 不再在此处 _save_progress：_autonomous_tool_batch 批前会以同样的
                # 参数调用一次，重复调用会让 _tool_call_count 翻倍
                if self._autonomous_tool_batch(tool_calls, n, phase, state):
                    # 连续失败熔断
                    cap = policy.max_consecutive_failures
                    summary = f"Exceeded max consecutive failures ({cap})"
                    runner._finalize("failed", summary, n)
                    return self.autonomous_result("failed", summary, n)
            else:
                if self._interactive_tool_batch(tool_calls, state):
                    # 等待外部输入（ask_user/session 占位或审批卡）
                    logger.info(f"[SessionRunner:{runner.role}] Waiting for external input (user or session)")
                    runner._sync_to_session()
                    runner.session.save()
                    return None
                if runner._stopped:
                    logger.info(f"[SessionRunner:{runner.role}] 已停止")
                    # 中途停止可能留下未回应的 tool_use，补占位避免下次调用 400
                    runner._pad_dangling_tool_results()
                    runner._sync_to_session()
                    runner.session.save()
                    return None

            # P0 插桩：一步结束（一轮 LLM + 其工具），§4.2 #11
            hooks_bridge.emit(runner, "step/end", state=runner, n=n, had_tools=True)

        # 迭代额度耗尽 → on_max_iterations
        if not autonomous:
            logger.warning(f"[SessionRunner:{runner.role}] 达到最大调用次数 ({max_iterations})")
            runner._sync_to_session()
            runner.session.save()
            runner.sink.on_text(
                f"\n\n[已达到最大工具调用次数限制 ({max_iterations})，请继续提问以继续对话]"
            )
            return None

        # 子代理不再续任 / 不再额外调用 LLM 兜底：直接 hard-stop 交回主会话。
        # 触发过 90% 收尾记 wrapup，否则 timeout；两者都标 truncated。
        wrapped_up = bool(getattr(runner, "_wrapup_triggered", False))
        status = "wrapup" if wrapped_up else "timeout"
        summary = self._last_assistant_text() or f"Exceeded max iterations ({max_iterations})"
        runner._finalize(status, summary, max_iterations)
        result = self.autonomous_result(
            status, summary, max_iterations, truncated=True,
            wrapup_summary=summary if wrapped_up else "",
        )
        return result

    # ─── 工具批执行（差异点②） ─────────────────────────────────────

    def _autonomous_tool_batch(
        self,
        tool_calls: list,
        n: int,
        phase: str,
        state: LoopTurnState,
    ) -> bool:
        """autonomous 工具批：降级审批 + 实时进度 + 连续失败熔断。

        返回 True 表示熔断触发（结果已组装），本批与整个执行应终止。

        并发安全工具批内并行执行（execute_tool_calls），结果按输入顺序返回；
        _save_progress 降到批级（批前/批后各一次），避免逐工具写 index.json 竞态。
        """
        runner = self.runner
        policy = self.policy
        runner._save_progress(n, phase=phase, tool_calls=len(tool_calls))
        parallel = bool(getattr(runner.config, "system", None)
                        and getattr(runner.config.system, "parallel_tools", True))
        results = execute_tool_calls(
            runner, tool_calls,
            parallel=parallel,
            on_execute=lambda names: runner._save_progress(n, phase=phase, current_tool=names),
        )

        # lite 判定分派（autonomous 无询问通道：allow 落盘并重执行，ask/deny 拒绝）
        self._resolve_permission_results(runner, results, tool_calls, has_channel=False)

        tripped = False
        for result in results:
            # 安全网：正常流程下 META_KEY 已被分派消费；此处兜底降级
            runner._downgrade_permission_result(result)
            self._emit_resolved_permission_result(runner, result)
            runner.add_message("user", [result])

            # 熔断后继续把本批结果发完/落完，避免尾部 tool_use 悬挂无结果；
            # 但不再更新失败计数（成功结果不能把已触发的熔断冲掉）。
            if tripped:
                continue
            if result.get("is_error"):
                state.consecutive_failures += 1
                if (
                    policy.max_consecutive_failures is not None
                    and state.consecutive_failures >= policy.max_consecutive_failures
                ):
                    tripped = True
            else:
                state.consecutive_failures = 0
        runner._save_progress(n, phase=phase)
        return tripped

    # ── lite 判定分派（设计 §3.1 ②③） ─────────────────────────────

    def _resolve_permission_results(self, runner, results: list[dict], tool_calls: list,
                                    has_channel: bool) -> dict | None:
        """处理工具结果中的权限占位（META_KEY），返回待合成确认卡的 permission。

        占位携带 ``verdict``：
        - deny：黑名单/内置保护 → 直接拒绝 + 审计；
        - ask：跳过判定，有通道 → 确认卡；无通道 → 拒绝；
        - ai：调用 lite 判定器，按 allow/ask/deny 分派；allow 可落盘规则并重执行。
        同批多条 pending 只处理第一条（单槽语义不变）。
        """
        judge = getattr(runner, "permission_judge", None)
        rules = getattr(runner, "permission_rules", None)
        store = getattr(runner, "permission_store", None)
        cfg = get_permission_config(runner.config) if getattr(runner, "config", None) is not None else PermissionConfig()
        from core.teen_mode import get_teen_mode

        teen = get_teen_mode()
        teen_active = teen.is_enabled() and teen.approval_strict()
        teen_unlocked = teen.is_enabled() and teen.is_unlocked()
        ask_permission: dict | None = None
        first = True
        for idx, result in enumerate(results):
            meta = result.get("_meta") or {}
            if META_KEY not in meta:
                continue
            # 占位的 tool_result 事件已在 executor 抑制；解析完由批循环补发最终结果
            meta["permission_resolved"] = True
            permission = meta.pop(META_KEY)
            meta.pop("completed", None)
            meta.pop("ask_user_completed", None)
            if not first:
                result["is_error"] = True
                result["content"] = "该操作需要权限判定，本批仅处理一条，请稍后重试其余操作。"
                continue
            first = False

            if teen_active and not teen_unlocked:
                teen.audit("deny", action="permission",
                           target=str(permission.get("command") or permission.get("path") or "")[:200],
                           source="loop")
                teen.record_denied("permission")
                result["is_error"] = True
                result["content"] = (
                    "青少年模式已开启：该操作需要家长授权。\n"
                    f"操作：`{permission.get('command') or permission.get('path') or permission.get('kind', '')}`\n"
                    "请等待家长开启解锁窗口后重试。"
                )
                continue

            verdict = str(permission.get("verdict") or permission.get("mode") or "ai")
            if verdict == "deny":
                result["is_error"] = True
                result["content"] = denied_rule_text(permission, permission.get("rule"))
                append_permission_audit(getattr(runner, "session_dir", None), "denied_rule", {
                    "decision_id": permission.get("decision_id", ""),
                    "tool": permission.get("tool", ""),
                    "kind": permission.get("kind", "command"),
                    "action": str(permission.get("command", ""))[:300],
                    "rule": (permission.get("rule") or {}).get("id", ""),
                })
                continue

            if verdict == "ask":
                if not has_channel:
                    result["is_error"] = True
                    result["content"] = no_channel_text(permission, permission.get("summary", ""))
                    continue
                permission["summary"] = permission.get("summary") or ""
                permission["risk"] = permission.get("risk") or "medium"
                permission["reason"] = permission.get("reason") or "权限设置：人工询问"
                permission["rule_display"] = (permission.get("rule") or {}).get("display", "")
                ask_permission = permission
                result["is_error"] = True
                result["content"] = "该操作需要用户确认，正在询问用户..."
                result.setdefault("_meta", {})["awaiting_approval"] = True
                continue

            # verdict == "ai"（或旧占位未带 verdict）
            if judge is not None and cfg.judge.intent_context:
                intent = get_turn_user_intent(
                    getattr(runner, "session", None),
                    getattr(runner, "current_turn_id", ""),
                )
                permission["user_intent"] = intent or recent_user_texts(
                    getattr(runner, "messages", []))
            if judge is None:
                decision = JudgeDecision(decision="deny", summary="", reason="判定器缺失",
                                              source="failure", error="no judge")
            else:
                decision = judge.decide(permission)
            if decision.usage:
                try:
                    runner._update_usage(
                        input_tokens=decision.usage.get("input_tokens", 0),
                        output_tokens=decision.usage.get("output_tokens", 0),
                        api_calls=1,
                        cache_read_tokens=decision.usage.get("cache_read_tokens", 0),
                        cache_creation_tokens=decision.usage.get("cache_creation_tokens", 0),
                        model=decision.usage.get("model", ""),
                    )
                except Exception:  # noqa: BLE001 —— 用量记账失败不影响判定本身
                    logger.debug("[permission] 判定用量记账失败", exc_info=True)

            if decision.decision == "allow":
                if teen_unlocked and decision.risk == "high":
                    result["is_error"] = True
                    result["content"] = judge_deny_text(
                        permission, decision.summary,
                        f"青少年模式：高风险动作需家长逐次授权（risk={decision.risk}）",
                        decision.alternative)
                    continue
                persistable = (
                    rules is not None
                    and should_persist_judge_decision(decision, cfg, teen_unlocked)
                )
                if persistable:
                    built = build_granted_rule(
                        kind=permission.get("kind", "command"), tool=permission.get("tool", "*"),
                        action=str(permission.get("command") or ""), decision="allow",
                        suggested=decision.suggested_rule, granted_by="judge",
                        summary=decision.summary, decision_id=permission.get("decision_id", ""),
                        strict=True)
                    if built.rule:
                        rules.add_rule(built.rule, "workspace")
                        for extra in implied_path_rules(
                                permission.get("targets") or [], "judge",
                                permission.get("decision_id", ""), strict=True):
                            rules.add_rule(extra, "workspace")
                        append_permission_audit(getattr(runner, "session_dir", None),
                                                "rule_persisted", {
                            "decision_id": permission.get("decision_id", ""),
                            "rule_id": built.rule.get("id", ""),
                            "match": built.rule.get("match", {}),
                            "risk": decision.risk,
                        })
                    elif built.reason:
                        logger.info(f"[permission] 判定放行未落盘：{built.reason}")
                if store:
                    store.approve(permission.get("decision_id", ""),
                                  str(permission.get("command") or ""),
                                  kind=permission.get("kind", "command"))
                # 原地重执行（规则/会话批准此时放行），结果替换占位
                tc = next((t for t in tool_calls if t.id == result.get("tool_use_id")), None)
                if tc is not None:
                    new_result = runner._execute_tool(tc.name, tc.parse_arguments(), tc.id)
                    nmeta = new_result.get("_meta") or {}
                    if META_KEY in nmeta:
                        nmeta.pop(META_KEY, None)
                        nmeta.pop("completed", None)
                        nmeta.pop("ask_user_completed", None)
                        new_result["is_error"] = True
                        new_result["content"] = "判定放行后重执行仍被拦截，已终止自动重试。"
                        # 该结果同样是未发出的占位，由批循环补发
                        nmeta["permission_resolved"] = True
                    results[idx] = new_result
            elif decision.decision == "ask" and has_channel:
                permission["summary"] = decision.summary
                permission["risk"] = decision.risk
                permission["reason"] = decision.reason
                permission["rule_display"] = (decision.suggested_rule or {}).get("display", "")
                ask_permission = permission
                result["is_error"] = True
                result["content"] = "该操作需要用户确认，正在询问用户..."
                result.setdefault("_meta", {})["awaiting_approval"] = True
            else:
                result["is_error"] = True
                if decision.source == "failure":
                    result["content"] = judge_unavailable_text(permission, decision.error)
                elif decision.decision == "ask":
                    result["content"] = no_channel_text(permission, decision.summary)
                else:
                    result["content"] = judge_deny_text(permission, decision.summary,
                                                        decision.reason, decision.alternative)
        return ask_permission

    @staticmethod
    def _emit_resolved_permission_result(runner, result: dict) -> None:
        """权限占位解析后的补发：ask 留给审批卡，其余发最终结果。

        executor 对权限门占位抑制了 on_tool_result（当时判定未知），否则前端会
        先收到「等待权限判定」再没有后续，deny 时看不到任何结果。
        """
        meta = result.get("_meta") or {}
        if not meta.pop("permission_resolved", False):
            return
        if meta.get("awaiting_approval"):
            return
        content = result.get("content")
        text = content if isinstance(content, str) else ""
        if len(text) > 500:
            text = text[:500] + f"\n... ({len(text)} chars total)"
        runner.sink.on_tool_result(
            str(meta.get("tool_name") or ""),
            text,
            bool(result.get("is_error")),
            str(result.get("tool_use_id") or ""),
        )

    def _interactive_tool_batch(self, tool_calls: list, state: LoopTurnState) -> bool:
        """interactive 工具批：判定分派 + 占位标注 + 批后合成 ask_user 卡。

        返回 True 表示需等待外部输入（ask_user/session 占位或审批卡）。

        并发安全工具批内并行执行（execute_tool_calls），结果按输入顺序返回；
        判定分派先行处理 pending 占位（allow 重执行 / ask 卡片 / deny 拒绝），
        占位/单槽等顺序相关逻辑在结果循环中保持输入顺序处理。
        """
        runner = self.runner
        parallel = bool(getattr(runner.config, "system", None)
                        and getattr(runner.config.system, "parallel_tools", True))
        # 记录本轮工具调用数（供前端实时显示）
        runner._save_progress(runner._turn_iterations, phase="running", tool_calls=len(tool_calls))
        results = execute_tool_calls(runner, tool_calls, parallel=parallel)

        # lite 判定分派（设计 §3.1 ②③）：META_KEY 占位在此被替换/降级
        ask_permission = self._resolve_permission_results(
            runner, results, tool_calls,
            has_channel=bool(getattr(runner.role_cfg, "approval", False)),
        )

        for result in results:
            rmeta = result.get("_meta") or {}
            placeholder = (
                rmeta.get("ask_user_completed") is False
                or ("ask_user_completed" not in rmeta and rmeta.get("completed") is False)
            )
            if placeholder:
                # 模型自发的 ask_user/session 占位：正常等待，不叠加审批卡
                state.wait_for_external = True
                state.external_already = True
            self._emit_resolved_permission_result(runner, result)
            runner.add_message("user", [result])
            runner._sync_to_session()

        # 合成确认卡（放在所有工具结果之后，保持消息配对正确；本批已有模型自发的
        # 占位时顺延不合成——判定结论已缓存，模型下轮重发该命令零判定开销）
        if ask_permission and not state.external_already and not runner._stopped:
            runner._handle_permission_required(ask_permission)
            state.wait_for_external = True
        # 迭代边界批量落盘一次：本批工具结果已入内存，一次性追加 jsonl + fsync（非逐条）。
        # 已由 _handle_permission_required 的 save() 落盘时此处为幂等 no-op。
        runner.session.flush()
        return state.wait_for_external

    # ─── 辅助 ───────────────────────────────────────────────────────

    @staticmethod
    def _format_tool_sig(tool_sig: tuple) -> str:
        """把 tool_sig 格式化为可读描述，用于警告消息。

        tool_sig 格式：((name, args_json), ...) 有序元组。
        输出示例：`Grep`(pattern="foo", path="src/")
        """
        def fmt_one(name: str, args_json: str) -> str:
            try:
                args = json.loads(args_json) if args_json else {}
            except (json.JSONDecodeError, TypeError):
                args = {}
            if not args:
                return f"`{name}`"
            # 格式化每个参数，截断过长值
            parts = []
            for k, v in list(args.items())[:5]:
                vstr = str(v)
                if len(vstr) > 40:
                    vstr = vstr[:37] + "..."
                parts.append(f'{k}="{vstr}"')
            arg_str = ", ".join(parts)
            suffix = ", ..." if len(args) > 5 else ""
            return f"`{name}`({arg_str}{suffix})"

        return "、".join(fmt_one(n, a) for n, a in tool_sig)

    def _check_loop_repetition(self, state: LoopTurnState) -> None:
        """检测连续相同操作并注入警告。

        检测逻辑：比较最近若干轮的 (text_sig, tool_sig) 签名，若连续 N 轮完全相同
        则认为陷入死循环。在阈值 3/6/10 处分别注入警告，警告信息会作为 user 消息
        出现在 LLM 下一轮的上下文里，让 LLM 感知并调整策略。

        text_sig 取 assistant 输出文字的前 80 字符；
        tool_sig 为 (工具名, 参数JSON) 的有序元组——顺序敏感且参数纳入比较，
        因此 Grep("foo") 与 Grep("bar") 产生不同签名，不会误判为重复。
        警告消息中包含具体的重复工具及参数，便于 LLM 识别并更换策略。
        """
        history = state.loop_history
        if len(history) < 3:
            return
        last = history[-1]
        if _is_wait_signature(last[1]):
            return  # clock sleep / agent status / message_bus check 等合理等待
        # 末尾「连续」相同签名的次数：中途夹了其他操作即中断计数
        # （此前统计的是历史中等于 last 的全部出现次数，会误报死循环）
        count = 0
        for sig in reversed(history):
            if sig != last:
                break
            count += 1
        if count < 3:
            return
        # 按阈值警告，避免每轮都注入（阈值：3 / 6 / 10）
        last_warned = state.loop_warned_at
        thresholds = [3, 6, 10]
        next_threshold = next((t for t in thresholds if t > last_warned), None)
        if next_threshold is None or count < next_threshold:
            return
        state.loop_warned_at = count
        # 构造重复操作的具體描述（last[1] 为 tool_sig）
        detail = self._format_tool_sig(last[1])
        # 根据严重程度选择不同警告文案
        if count >= 10:
            strong_count = count // 5  # 大约第几次强警告
            warning = LOOP_REPEAT_STRONG_WARNING.format(
                count=count, strong_count=strong_count, detail=detail
            )
        else:
            warning = LOOP_REPEAT_WARNING.format(count=count, detail=detail)
        from core.session_runner_runtime.events import add_system_event

        add_system_event(self.runner, warning, {"loop_warning": True, "scope": "turn"})
        logger.warning(
            f"[SessionRunner:{self.runner.role}] 循环重复检测: 连续 {count} 次相同操作 "
            f"({detail}, exec={getattr(self.runner, '_exec_id', '?')})"
        )

    def _drain_session_notifications(self) -> None:
        """排空 message_bus 待读消息（interactive 与 autonomous 共用）。

        来源：后台子 Runner 完成通知（发给 master）；master/兄弟代理发给
        运行中子代理的定向消息。本方法在每次 LLM 调用前（loop 迭代顶部 +
        run_interactive 入口）排空——autonomous 循环没有其它注入点，
        不在此排空则消息永远无人消费。

        通知注入为 user 消息并标记 _meta.background_notification=True：
        - LLM 可见：作为继续对话的上下文（避免 LLM 凭空编造"用户说继续"）
        - 前端跳过渲染：renderMessages 检查 _meta.background_notification 后跳过
        """
        runner = self.runner
        session_id = getattr(runner, "_session_id", None)
        if not session_id:
            return

        try:
            from core.agent_mailbox import get_agent_mailbox
            mbus = get_agent_mailbox()
            if mbus.has_unread(session_id):
                # 先读不标记，注入成功后再确认消费：add_message 失败时通知保持
                # 未读、下轮重投，不再「消费后失败即丢失」（审查 P2）
                unread = mbus.receive(session_id, mark_read=False)
                if unread:
                    # 按来源分流：父代理下发的 command 属可信指令，其余（含兄弟代理、
                    # 通知、转述网页内容）一律仍按不可信数据处理，包不可信边界。
                    # 发送者 id 由邮箱在服务端按调用方身份赋值，无法冒充父会话。
                    master_id = getattr(runner, "master_session_id", "") or ""
                    trusted_cmds, untrusted = split_inbox_messages(
                        unread, {master_id} if master_id else set())
                    parts: list[str] = []
                    if trusted_cmds:
                        parts.append(TRUSTED_COMMAND_HEADER + "\n"
                                     + "\n".join(m.get("content", "") for m in trusted_cmds))
                    if untrusted:
                        # 跨会话/跨代理消息可能转述网页等外部内容：与 receive 工具一致，
                        # 整段包一次不可信边界（合并后包一次，不逐条包）。
                        parts.append(UNTRUSTED_DATA_BEGIN
                                     + "\n".join(m.get("content", "") for m in untrusted)
                                     + UNTRUSTED_DATA_END)
                    if parts:
                        # 单条消息注入：避免相邻两条 user 消息触发角色交替限制，
                        # 也避免第二条失败时第一条已被消费、下轮重复注入可信指令。
                        runner.add_message(
                            "user",
                            "\n\n".join(parts),
                            meta={"background_notification": True},
                        )
                        # 只确认本次注入的这批；注入期间新到的消息保持未读。
                        mbus.mark_read(
                            session_id,
                            [m.get("message_id", "") for m in unread if m.get("message_id")],
                        )
        except Exception as e:
            # message_bus 不可用时跳过；但不可静默——失败要留痕
            # （曾因参数名写错而整条路径失效）
            logger.warning(f"[Loop] 后台通知注入失败: {e}")

    def _last_assistant_text(self) -> str:
        """最近一条非空 assistant 纯文本（收尾交接的兜底摘要）。"""
        from core.text_extract import message_text

        for msg in reversed(self.runner.messages):
            if msg.get("role") != "assistant":
                continue
            text = message_text(msg.get("content"), image_placeholder="").strip()
            if text:
                return text
        return ""

    def autonomous_result(self, status: str, summary: str, iterations: int, **extra: Any) -> dict[str, Any]:
        """组装 autonomous 结果 dict（stats 与 usage 都取当前快照）。"""
        result = {
            "status": status,
            "summary": summary,
            "stats": self.runner.stats(iterations).to_dict(),
            # 拷贝：调用方改动不得污染 runner 的内部 usage
            "usage": dict(self.runner._usage),
        }
        result.update(extra)
        return result
