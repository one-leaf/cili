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

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core.kernel import Enter, PredicateReject, TurnContext, TurnStop
from core.kernel.turn_context import as_turn_context
from core.permission_settings import PermissionConfig, get_permission_config
from core.security.permission_judge import JudgeDecision
from core.security.permission_rules import build_granted_rule, implied_path_rules
from core.security.permission_state import append_permission_audit, audit_action_fields
from core.session.session import get_turn_user_intent, recent_user_texts
from core.session_runner_runtime import hooks_bridge, prompts
from core.session_runner_runtime.tool_batch import execute_tool_calls
from core.tools.permission import (
    META_KEY,
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
)
from core.tools.result import Await, Conclude

logger = logging.getLogger(__name__)

# ─── autonomous 运行时常量（原 core/session_runner.py 模块级，迁移至此避免循环导入）───

SUBAGENT_WRAPUP_PROMPT = prompts.SUBAGENT_WRAPUP_PROMPT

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

    与 ``core.turn.exec_state.ExecStatus`` 无关：后者是落盘的执行生命周期，
    这里是熔断计数、审批待答等循环局部量。
    """

    consecutive_failures: int = 0
    wait_for_external: bool = False
    external_already: bool = False
    # 工具批带了 Conclude：本回合到此为止（不改等待语义，只是「不再请求」）
    conclude_turn: bool = False
    # 本批工具结果里的回合结论；loop 层据此在回合关闭时发 turn/stopping（§十三 #1）
    batch_conclusions: list = field(default_factory=list)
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
        # runner 仍保留为宿主（钩子载荷 state、测试替身语义不变）；
        # 内核自身的读写一律经 ctx 契约（惰性属性，见下）。
        self.runner = runner
        self.policy = policy
        self.phase_machine = PhaseMachine(policy)
        # 本回合是否因等待外部输入而挂起（turn/end 的 outcome 读它，§十三 #5）
        self._waiting_for_external = False

    @property
    def ctx(self) -> TurnContext:
        """宿主契约视图。

        ``as_turn_context`` 会复用宿主自己持有的实例，所以循环、执行器、
        测试钉住的是同一个对象。惰性求值：``Loop.__new__`` 绕过 ``__init__``
        的测试也能用。
        """
        cached = self.__dict__.get("_ctx")
        if cached is None or cached.host is not self.runner:
            cached = self.__dict__["_ctx"] = as_turn_context(self.runner)
        return cached

    # ─── 入口 ───────────────────────────────────────────────────────

    def run_interactive(self, reason: str = "new") -> None:
        """交互回合循环主体（run()/resume_* 薄入口调用）。

        ``reason`` 透传给 ``turn/start``：``new`` 新回合 / ``resume`` 恢复回合。
        由调用方显式传入，避免从 runner 读「是否在恢复」这种隐式标志（有竞态）。
        """
        runner = self.runner
        ctx = self.ctx
        # 入口结算过期审批（只结算、不恢复）：重启/淘汰后首次加载或看门狗
        # 未覆盖时，避免用户新消息被误判为旧审批的答案。duck-typing：测试替身可缺。
        settle = getattr(runner, "_settle_expired_approvals", None)
        if callable(settle):
            settle()
        # turn/start 已在 _run_interactive 的准入门分发（T4.3）；这里不再分发。
        # 与 autonomous 一致走 finally：异常路径同样发 turn/end（§十三 #4）。
        # 入口落盘也放进 try：它抛异常时回合同样已经打开，观察者要收到 turn/end。
        self._waiting_for_external = False
        status, summary = "completed", ""
        try:
            self.ctx.sync_to_session()
            runner.session.save()
            self._run_loop(autonomous=False)
            summary = self._last_assistant_text()
            if ctx.is_stopped:
                status = "stopped"
        except BaseException:
            status = "error"
            raise
        finally:
            # §4.5：turn/end 在落盘之后（§十三 #13）。正常出口在 loop 内各自
            # sync + save 之后才返回，这里不再重复（_sync_to_session 会置脏，
            # save() 不会短路，重复调用就是一次多余的全量重写）；只有异常
            # 出口需要兜底，保证观察者看到的是已落盘状态。兜底失败不得覆盖
            # 原始异常（否则调用方看到的错误被替换）。
            if status == "error" and getattr(runner, "session", None) is not None:
                try:
                    self.ctx.sync_to_session()
                    runner.session.save()
                except Exception:  # noqa: BLE001 —— 收尾失败不掩盖原始异常
                    logger.exception(
                        "[SessionRunner:%s] turn/end 前落盘失败",
                        getattr(runner, "role", "?"),
                    )
            hooks_bridge.emit(
                runner, "turn/end", state=runner, status=status, summary=summary,
                outcome=self._turn_outcome(status, self._waiting_for_external),
            )

    @staticmethod
    def _turn_outcome(status: str, waiting: bool) -> str:
        """turn/end 的细化结论：区分「暂停等外部输入」与「正常结束」（§十三 #5）。

        ``status`` 沿用落盘的执行状态词表（completed / stopped / error）；
        ``outcome`` 在此基础上多一个 ``awaiting``：回合因 ask_user / 审批挂起，
        等 ``turn/resume`` 继续。
        """
        return "awaiting" if waiting and status == "completed" else status

    def run_autonomous(self) -> dict[str, Any]:
        """自主执行循环，返回结构化结果。"""
        runner = self.runner
        ctx = self.ctx
        ctx.started_at = datetime.now()
        ctx.reset_stopped()
        ctx.is_running = True
        ctx.reset_budget_flags()
        # 构建 pinned 任务消息（任务+计划，压缩免疫）
        ctx.add_message("user", ctx.build_task_message(), meta={"pinned": True})
        from core.prompt import dynamic_context
        # pinned 任务落盘后写记忆/接口 baseline 与环境 system（与 interactive 同形）
        dynamic_context.ensure_baseline(runner)
        # 载荷与交互路径同形：严格签名 (state, reason, ...) 的监听器两个路径都能收
        hooks_bridge.waterfall(runner, "turn/start", state=runner, reason="new")
        status, summary = "error", ""
        try:
            result = self._run_loop(autonomous=True) or {}
            status = str(result.get("status", "completed"))
            summary = str(result.get("summary", ""))
            return result
        finally:
            hooks_bridge.emit(
                runner, "turn/end", state=runner, status=status, summary=summary,
                outcome=status,
            )
            # 循环结束后按块对比追加记忆/接口 diff
            dynamic_context.sync_diff(ctx.host)
            ctx.is_running = False

    # ─── 统一骨架 ───────────────────────────────────────────────────

    def _run_loop(self, autonomous: bool) -> dict[str, Any] | None:
        """两套循环统一骨架：interactive 返回 None，autonomous 返回结果 dict。

        各 break 出口均用 return，因此 while 正常结束（条件为假）等价于
        迭代额度耗尽 → on_max_iterations（soft 提示 / hard 兜底总结）。
        """
        runner = self.runner
        ctx = self.ctx
        policy = self.policy
        pm = self.phase_machine

        # 迭代计数：interactive 用上下文的 turn_iterations（resume 累计基准），
        # autonomous 用局部 n 从 0 起（每执行独立）
        n = 0 if autonomous else ctx.turn_iterations

        # 批处理跨轮状态（熔断计数跨轮累计；审批/等待每轮重置）
        # 循环重复检测：loop_history 为 [(text_sig, tool_sig), ...]，
        # loop_warned_at 为上次警告时的重复次数（避免同一阈值重复警告）
        state = LoopTurnState()

        max_iterations = policy.max_iterations

        while n < max_iterations:
            # ── stop 检查（父代理停止或流式中断标记）──
            if ctx.is_stopped or (autonomous and ctx.stop_check and ctx.stop_check()):
                if autonomous:
                    ctx.finalize("stopped", "Stopped by user", n)
                    return self.autonomous_result("stopped", "Stopped by user", n)
                logger.info(f"[SessionRunner:{ctx.role}] 已停止")
                ctx.sync_to_session()
                runner.session.save()
                # 尚未开始本轮迭代，没有 step 可结束；用户停止不是「模型不再欠响应」，
                # 也不发 turn/stopping（§4.2 #12 的语义只覆盖模型决定的关闭）。
                runner.sink.on_text("\n\n[已停止]")
                return None

            n += 1
            ctx.turn_iterations = n  # 同步计数（resume 保留累计；子代理收尾比例要用）
            # 结论只属于产生它的那一批：新迭代开始时清空，避免上一批的结论
            # 在同一回合后续某次关闭时被重放。
            state.batch_conclusions = []
            state.conclude_turn = False

            # pre-step：消息入上下文前。loop_guard 等提供者在这里注入警告（§4.2 #2）
            pre = hooks_bridge.waterfall(
                runner, "agent/pre-step",
                state=runner, pending=[], loop_state=state, n=n,
            )
            if isinstance(pre, PredicateReject):
                # 监听器否决本步：不请求模型，按关闭出口收口（模型没有欠响应）
                logger.info(f"[SessionRunner:{ctx.role}] 本步被否决: {pre.reason}")
                self._close_step(n, state, had_tools=False)
                self._waiting_for_external = False
                return self.autonomous_result("completed", pre.reason, n) if autonomous else None
            if isinstance(pre, Enter) and pre.messages:
                for msg in pre.messages:
                    ctx.add_message("user", msg)

            # ── LLM 调用 ──
            if autonomous:
                try:
                    # llm/pre-call 在 run_round 内部、压缩之后分发（缺陷 B 修正）
                    response = ctx.call_llm(
                        streaming=policy.streaming,
                        system_prompt=ctx.system_prompt,
                    )
                except Exception as e:
                    # runner 已抛用户可读 RuntimeError（统一 taxonomy 文案），直接取 str(e)，
                    # 避免二次 format_llm_error 把文案再包一层「LLM 请求失败: ...」。
                    summary = str(e)
                    task_brief = ctx.task[:50].replace("\n", " ")
                    logger.error(
                        f"[SessionRunner:{ctx.role}] LLM 错误 (iter={n - 1}, exec={ctx.exec_id}, "
                        f"task='{task_brief}'): {summary}"
                    )
                    ctx.finalize("error", summary, n - 1)
                    self._fire_step_end(n, had_tools=False)
                    return self.autonomous_result("error", summary, n - 1)
                if ctx.is_stopped:
                    ctx.finalize("stopped", "Stopped by user", n - 1)
                    self._fire_step_end(n, had_tools=False)
                    return self.autonomous_result("stopped", "Stopped by user", n - 1)
            else:
                system_prompt = ctx.build_system_prompt()
                # llm/pre-call 在 run_round 内部、压缩之后分发（缺陷 B 修正）
                response = ctx.call_llm(
                    streaming=policy.streaming,
                    system_prompt=system_prompt,
                )
                if ctx.is_stopped:
                    logger.info(f"[SessionRunner:{ctx.role}] 已停止")
                    ctx.sync_to_session()
                    runner.session.save()
                    self._fire_step_end(n, had_tools=False)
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
                # 差异点①：无工具调用 → 交付/转检查（autonomous）或回合完成（interactive）
                if not autonomous:
                    runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                    ctx.sync_to_session()
                    runner.session.save()
                    # ── 排队用户消息投递（安全边界②：自然结束出口）──
                    # 模型本来要结束回合，但此时有排队输入：合并投递并继续，
                    # 不必等用户再发一次（否则排队消息只能靠下次任意回合带走）。
                    # 返回值决定「是否继续」——钩子表达不了，由 loop 直接调。
                    from core.runtime.providers import user_queue

                    if user_queue.drain(runner):
                        self._fire_step_end(n, had_tools=False)
                        continue
                    # 确认本回合真的要关闭，才发 turn/stopping（§十三 #2）
                    if self._close_step(n, state, had_tools=False):
                        continue          # 监听器 steer：回合继续
                    self._waiting_for_external = False
                    return None

                outcome = pm.decide_no_tool_calls(ctx.budget_triggered("final"))
                if not outcome.done:
                    # 进入检查阶段：本回合仍在继续，不发 turn/stopping（§十三 #2）
                    summary = response.get_text()
                    runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                    runner.add_message("user", CHECK_PROMPT, meta={"pinned": True})
                    pm.enter_check(n - 1)
                    # 立即广播阶段切换（不等下一批工具调用，否则前端最长几十秒
                    # 仍显示旧状态；检查阶段曾被误渲染为「任务已结束」）
                    ctx.save_progress(n - 1, phase="check", force=True)
                    logger.debug(
                        f"[SessionRunner:{runner.role}] 进入检查阶段 (iter={n - 1}, "
                        f"max_check={pm.max_check_iterations}, exec={ctx.exec_id})"
                    )
                    self._fire_step_end(n, had_tools=False)
                    continue

                # 回合关闭：按 §4.2 顺序先 step/end 再 turn/stopping，然后交付/收尾
                if self._close_step(n, state, had_tools=False):
                    continue              # 监听器 steer：回合继续
                self._waiting_for_external = False
                if outcome.action == "budget_wrapup":
                    summary = response.get_text() or "预算耗尽，模型未输出总结"
                    runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                    ctx.finalize("completed", summary, n)
                    return self.autonomous_result("completed", summary, n, budget_wrapup=True)
                if outcome.action == "deliver":
                    summary = response.get_text()
                    runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                    ctx.finalize("completed", summary, n)
                    return self.autonomous_result("completed", summary, n)
                # check_complete：检查阶段文本收尾 → 任务真正完成
                pm.mark_check_complete()
                summary = response.get_text()
                runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                ctx.save_progress(n, phase="finalizing", force=True)
                ctx.finalize("completed", summary, n)
                return self.autonomous_result(
                    "completed", summary, n, check_iterations=pm.check_iters
                )

            # ── 检查阶段轮次上限（autonomous 工具调用轮）──
            if autonomous and pm.on_tool_round():
                summary = response.get_text() or "检查阶段超出最大迭代次数"
                runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
                ctx.finalize("completed", summary, n)
                logger.warning(
                    f"[SessionRunner:{runner.role}] 检查阶段超出迭代上限 "
                    f"(iter={n - 1}, max={pm.max_check_iterations})"
                )
                self._fire_step_end(n, had_tools=True)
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
                    ctx.finalize("failed", summary, n)
                    self._fire_step_end(n, had_tools=True)
                    return self.autonomous_result("failed", summary, n)
            else:
                if self._interactive_tool_batch(tool_calls, state):
                    # 等待外部输入（ask_user/session 占位或审批卡）——回合关闭
                    logger.info(f"[SessionRunner:{ctx.role}] Waiting for external input (user or session)")
                    ctx.sync_to_session()
                    runner.session.save()
                    if self._close_step(n, state, had_tools=True):
                        continue          # 监听器 steer：回合继续
                    return None
                if ctx.is_stopped:
                    logger.info(f"[SessionRunner:{ctx.role}] 已停止")
                    # 中途停止可能留下未回应的 tool_use，补占位避免下次调用 400
                    ctx.pad_dangling_tool_results()
                    ctx.sync_to_session()
                    runner.session.save()
                    # 用户停止不是「模型不再欠响应」：发 step/end，不发 turn/stopping
                    self._fire_step_end(n, had_tools=True)
                    return None
                if state.conclude_turn:
                    # 工具提议 Conclude：本步之后不再请求模型（§2.13）
                    logger.info(f"[SessionRunner:{ctx.role}] 工具批提议结束回合")
                    ctx.sync_to_session()
                    runner.session.save()
                    if self._close_step(n, state, had_tools=True):
                        continue          # 监听器 steer：回合继续
                    return None

            # 一步结束（一轮 LLM + 其工具），§4.2 #11
            self._fire_step_end(n, had_tools=True)

        # 迭代额度耗尽 → on_max_iterations。最后那次迭代已在自己的出口发过
        # step/end（§4.2 #11），这里不再重复发，也不发 turn/stopping——后者语义是
        # 「模型不再欠响应」，额度耗尽不是模型决定的。
        if not autonomous:
            logger.warning(f"[SessionRunner:{ctx.role}] 达到最大调用次数 ({max_iterations})")
            ctx.sync_to_session()
            runner.session.save()
            runner.sink.on_text(
                f"\n\n[已达到最大工具调用次数限制 ({max_iterations})，请继续提问以继续对话]"
            )
            return None

        # 子代理不再续任 / 不再额外调用 LLM 兜底：直接 hard-stop 交回主会话。
        # 触发过 90% 收尾记 wrapup，否则 timeout；两者都标 truncated。
        wrapped_up = ctx.wrapup_triggered
        status = "wrapup" if wrapped_up else "timeout"
        summary = self._last_assistant_text() or f"Exceeded max iterations ({max_iterations})"
        ctx.finalize(status, summary, max_iterations)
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
        ctx = self.ctx
        policy = self.policy
        ctx.save_progress(n, phase=phase, tool_calls=len(tool_calls))
        parallel = bool(getattr(runner.config, "system", None)
                        and getattr(runner.config.system, "parallel_tools", True))
        results = execute_tool_calls(
            runner, tool_calls,
            parallel=parallel,
            on_execute=lambda names: ctx.save_progress(n, phase=phase, current_tool=names),
        )

        # lite 判定分派（autonomous 无询问通道：allow 落盘并重执行，ask/deny 拒绝）
        self._resolve_permission_results(runner, results, tool_calls, has_channel=False)

        tripped = False
        for result in results:
            # 安全网：正常流程下 META_KEY 已被分派消费；此处兜底降级
            ctx.downgrade_permission_result(result)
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
        self._adjudicate_batch(results, state, autonomous=True)
        ctx.save_progress(n, phase=phase)
        return tripped

    # ── 批后结论裁决（两批共用，R6.6） ───────────────────────────────

    def _adjudicate_batch(
        self, results: list[dict], state: LoopTurnState, *, autonomous: bool
    ) -> None:
        """收取一批工具结果里的回合结论并落到 ``state``。

        规则见 §2.13：任一 ``Await`` 就在等外部输入；全部 ``Conclude`` 且本批无失败
        才结束回合；失败只抑制 ``Conclude``、不抑制 ``Await``。

        autonomous 的 ``Await`` 不挂起（没有询问通道），因此不置 wait_for_external
        ——否则回合会停在等待一个永远不会到来的答复上。
        """
        conclusions = [
            (r.get("_meta") or {}).get("conclusion") for r in results
        ]
        conclusions = [c for c in conclusions if c is not None]
        verdict = self._conclude_batch(results)
        if verdict == "await" and not autonomous:
            state.batch_conclusions = [c for c in conclusions if isinstance(c, Await)]
            self._waiting_for_external = True
        elif verdict == "conclude":
            state.batch_conclusions = [c for c in conclusions if isinstance(c, Conclude)]
            state.conclude_turn = True
            self._waiting_for_external = False
        else:
            state.batch_conclusions = []
            self._waiting_for_external = False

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
        # runner 是显式入参（可能不是 self.runner：循环内按批传入）
        ctx = as_turn_context(runner)
        judge = getattr(runner, "permission_judge", None)
        rules = getattr(runner, "permission_rules", None)
        store = getattr(runner, "permission_store", None)
        cfg = getattr(runner, "permission_cfg", None)
        if cfg is None:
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
            # 权限占位带的 Await(approval) 在这里已经被消费（下面按 verdict 重新裁决，
            # 需问人的走 ask_permission → 合成审批卡）。若留在 _meta，批循环会把
            # 它当成「模型自发占位」置 external_already，反而短路掉卡片合成。
            meta.pop("conclusion", None)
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
                    **audit_action_fields(permission.get("command", "")),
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
                    ctx.update_usage(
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
                        for rule in built.rules:
                            rules.add_rule(rule)
                        for extra in implied_path_rules(
                                permission.get("targets") or [], "judge",
                                permission.get("decision_id", ""), strict=True):
                            rules.add_rule(extra)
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
                    new_result = ctx.execute_tool(tc.name, tc.parse_arguments(), tc.id)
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
        # 与执行路径同一格式（截断 + 参数顺序），共用 executor 模块的函数
        from core.session_runner_runtime.executor import emit_tool_result

        emit_tool_result(
            runner.sink,
            str(meta.get("tool_name") or ""),
            content if isinstance(content, str) else "",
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
        ctx = self.ctx
        parallel = bool(getattr(runner.config, "system", None)
                        and getattr(runner.config.system, "parallel_tools", True))
        # 记录本轮工具调用数（供前端实时显示）
        ctx.save_progress(ctx.turn_iterations, phase="running", tool_calls=len(tool_calls))
        results = execute_tool_calls(runner, tool_calls, parallel=parallel)

        # lite 判定分派（设计 §3.1 ②③）：META_KEY 占位在此被替换/降级
        ask_permission = self._resolve_permission_results(
            runner, results, tool_calls,
            has_channel=bool(getattr(runner.role_cfg, "approval", False)),
        )

        for result in results:
            # 占位判定改读结论：_meta 只承担「卡片是否待答」的落盘状态，
            # 不再兼作循环控制流信号。Await 的三种 kind 都表示「等外部输入」。
            if isinstance((result.get("_meta") or {}).get("conclusion"), Await):
                # 模型自发的 ask_user/session 占位：正常等待，不叠加审批卡
                state.wait_for_external = True
                state.external_already = True
            self._emit_resolved_permission_result(runner, result)
            runner.add_message("user", [result])
            ctx.sync_to_session()

        # 合成确认卡（放在所有工具结果之后，保持消息配对正确；本批已有模型自发的
        # 占位时顺延不合成——判定结论已缓存，模型下轮重发该命令零判定开销）
        if ask_permission and not state.external_already and not ctx.is_stopped:
            ctx.handle_permission_required(ask_permission)
            state.wait_for_external = True
        # 迭代边界批量落盘一次：本批工具结果已入内存，一次性追加 jsonl + fsync（非逐条）。
        # 已由 _handle_permission_required 的 save() 落盘时此处为幂等 no-op。
        runner.session.flush()

        # 工具批的回合结论（§2.13 / §十三 #1）：这里只裁决、不直接发钩子——
        # turn/stopping 统一在 loop 层、step/end 之后发（§4.2 顺序）。
        # 审批卡（本批合成）也在等外部输入：载荷只留 Await，Conclude 与之无关。
        if state.wait_for_external:
            conclusions = [
                (r.get("_meta") or {}).get("conclusion") for r in results
            ]
            state.batch_conclusions = [
                c for c in conclusions if isinstance(c, Await)
            ]
            self._waiting_for_external = True
            return True
        self._adjudicate_batch(results, state, autonomous=False)
        return state.wait_for_external

    # ─── 回合收口（§2.13 / §十三 #1） ─────────────────────────────

    def _fire_turn_stopping(self, n: int, conclusions: list | None = None) -> list[str]:
        """分发 ``turn/stopping``，返回监听器追加的 ``steer``（T4.4）。

        只在「模型不再欠响应」的关闭出口调用：无工具调用收口（两模式共用）、
        工具批 Await / Conclude。用户停止、LLM 错误、额度耗尽不发——那些不是
        模型决定的关闭。

        数据通道：``TurnStop`` 里的 ``steer`` 非空表示监听器要求回合继续，
        调用方据此注入消息并 ``continue``；为空时行为与原来完全一致。
        """
        stop = TurnStop(conclusions=list(conclusions or []))
        hooks_bridge.serial(
            self.runner, "turn/stopping", state=self.runner, n=n, stop=stop,
            conclusions=stop.conclusions,
        )
        return list(stop.steer)

    def _steer_into_turn(self, steer: list[str]) -> None:
        """把 steer 文本写成 user 消息；下一轮 ``agent/pre-step`` 就会带上它。"""
        from core.prompt import dynamic_context

        for text in steer:
            text = str(text or "").strip()
            if not text:
                continue
            dynamic_context.prepare_turn_boundary(self.runner)
            self.ctx.add_message("user", text)
        if steer:
            self.ctx.sync_to_session()

    def _fire_step_end(self, n: int, had_tools: bool) -> None:
        """分发 ``step/end``：迭代的每个出口都发一次，``had_tools`` 取真实值（§十三 #15）。

        原实现只在「有工具且未结束」的路径发，纯文本收口步与提前返回的步都漏掉。
        """
        hooks_bridge.emit(self.runner, "step/end", state=self.runner, n=n, had_tools=had_tools)

    def _close_step(self, n: int, state: LoopTurnState, *, had_tools: bool) -> bool:
        """模型决定收口：按 §4.2 顺序先 step/end、再 turn/stopping（§十三 #2/#3）。

        返回 True 表示监听器通过 ``steer`` 要求继续，调用方应 ``continue``。

        只用于「模型不再欠响应」的出口（无工具调用收口 / Await / Conclude）。
        用户停止、LLM 错误、额度耗尽不走这里——它们只发 ``step/end``。
        工具批的结论经 ``state.batch_conclusions`` 带过来；无结论也发。
        """
        self._fire_step_end(n, had_tools=had_tools)
        steer = self._fire_turn_stopping(n, state.batch_conclusions)
        if not steer:
            return False
        self._steer_into_turn(steer)
        return True

    @staticmethod
    def _conclude_batch(results: list[dict]) -> str:
        """收取一批工具结果里的回合结论，返回 ``""`` / ``"await"`` / ``"conclude"``。

        规则见 §2.13：

        - 任一 ``Await`` → ``"await"``（等外部输入）。同批其它工具失败不改变这一点：
          「等用户回答」不因旁边的工具报错而失效。
        - 无 ``Await``、全部 ``Conclude`` 且本批无失败 → ``"conclude"``。
        - 有失败时的 ``Conclude`` 被忽略（对齐 deepseek「失败不能结束」）。
        """
        conclusions = []
        has_error = False
        for result in results:
            meta = result.get("_meta") or {}
            conclusion = meta.get("conclusion")
            if conclusion is not None:
                conclusions.append(conclusion)
            if result.get("is_error"):
                has_error = True
        if any(isinstance(c, Await) for c in conclusions):
            return "await"
        if not conclusions or has_error:
            return ""
        if all(isinstance(c, Conclude) for c in conclusions):
            return "conclude"
        return ""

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
            "stats": self.ctx.stats(iterations).to_dict(),
            # 拷贝：调用方改动不得污染 runner 的内部 usage
            "usage": dict(self.ctx.usage),
        }
        result.update(extra)
        return result
