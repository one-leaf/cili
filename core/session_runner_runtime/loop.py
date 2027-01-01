"""Loop - 统一循环编排层（Step 4）。

交互（master）与自主（worker/lite）两套循环统一为一个骨架：
LoopPolicy 携带行为参数，PhaseMachine 管理 autonomous 的执行/检查阶段转移。
单回合原子单位是 Runner.run_round（压缩→LLM 调用），本层只做编排：
迭代计数、stop、预算注入、检查阶段、外部占位等待、wait_for_external、
落盘触发、finalize。

职责边界：
- Context：消息状态
- Runner：单回合执行（run_round / execute_tool）
- Loop：while 编排与模式差异（差异点①无工具调用、②工具结果 handler）
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from core.kernel import Enter, PredicateReject, TurnContext, TurnStop
from core.kernel.turn_context import as_turn_context
from core.session_runner_runtime import hooks_bridge, prompts
from core.session_runner_runtime.loop_state import LoopTurnState, PhaseMachine
from core.session_runner_runtime.permission_resolution import (
    emit_resolved_permission_result,
    resolve_permission_results,
)
from core.session_runner_runtime.tool_batch import execute_tool_calls
from core.tools.result import Await, Conclude

logger = logging.getLogger(__name__)

_NO_RETURN = object()

# ─── autonomous 运行时常量（原 core/session_runner.py 模块级，迁移至此避免循环导入）───

SUBAGENT_WRAPUP_PROMPT = prompts.SUBAGENT_WRAPUP_PROMPT

CHECK_PROMPT = prompts.CHECK_PROMPT



_TRUNCATION_STOP_REASONS = ("length", "max_tokens")


def _response_message_meta(response) -> dict:
    """assistant 消息 meta：真实 LLMResponse 带思考耗时，测试替身退化为 model。"""
    builder = getattr(response, "message_meta", None)
    meta = builder() if callable(builder) else {"model": getattr(response, "model", "")}
    if getattr(response, "_usage_anchor_pending", False):
        meta = {**meta, "usage_anchor_pending": True}
    return meta


def _response_text(response) -> str:
    """响应正文（测试替身可能没有 get_text，按无正文处理）。"""
    getter = getattr(response, "get_text", None)
    if callable(getter):
        value = getter()
        if isinstance(value, str):
            return value
    return ""


def _response_stop_reason(response) -> str:
    value = getattr(response, "stop_reason", "")
    return value if isinstance(value, str) else ""


def _response_output_tokens(response) -> int:
    usage = getattr(response, "usage", None)
    value = getattr(usage, "output_tokens", 0) if usage is not None else 0
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _response_model(response, runner) -> str:
    value = getattr(response, "model", "")
    if isinstance(value, str) and value:
        return value
    return str(getattr(getattr(runner, "client", None), "model_name", "") or "")


def _response_truncated(response, runner) -> bool:
    """响应是否被输出上限截断：stop_reason 截断，或 output_tokens 顶到 max_output_tokens。"""
    if _response_stop_reason(response) in _TRUNCATION_STOP_REASONS:
        return True
    out = _response_output_tokens(response)
    if out <= 0:
        return False
    raw = getattr(getattr(runner, "model", None), "max_output_tokens", 0)
    if not (isinstance(raw, int) and not isinstance(raw, bool) and raw > 0):
        raw = getattr(getattr(runner, "client", None), "max_tokens", 0)
    return isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 and out >= raw


def _empty_reply_notice(response, runner=None) -> str:
    """空响应给用户的可见提示（中文 UI；落盘为 error_notice，不进模型上下文）。"""
    stop = _response_stop_reason(response)
    out = _response_output_tokens(response)
    detail = f"stop_reason={stop or '未知'}"
    if out:
        detail += f"，输出 {out:,} tokens"
    if runner is not None and _response_truncated(response, runner):
        detail += "（已顶到输出上限）"
    return f"错误: 模型返回空响应（无正文、无工具调用；{detail}），本轮已结束，可重新发送消息重试"


def _response_is_empty(response) -> bool:
    """响应是否没有对用户可见的正文或工具调用（纯思考 / 空文本块也算空）。"""
    if _response_text(response).strip():
        return False
    try:
        blocks = response.content_as_dicts()
    except Exception:  # noqa: BLE001 —— 测试替身缺方法时不判空
        return False
    if not isinstance(blocks, list):
        return False  # 测试替身（MagicMock）不判空，避免误报
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            if str(block.get("text") or "").strip():
                return False
        elif btype not in ("thinking", "redacted_thinking"):
            return False  # tool_use / image / server 等有效内容
    return True


def _log_response_anomaly(runner, ctx, n: int, response) -> None:
    """输出截断 / 空响应的 WARNING 日志（stop_reason、output_tokens 一行可定位）。"""
    role = getattr(runner, "role", "")
    stop_reason = _response_stop_reason(response)
    out_tokens = _response_output_tokens(response)
    model = _response_model(response, runner)
    if _response_truncated(response, runner):
        logger.warning(
            "[SessionRunner:%s] 模型输出被截断 (iter=%d, exec=%s, stop_reason=%s, "
            "output_tokens=%d, model=%s)",
            role, n, ctx.exec_id, stop_reason or "未知", out_tokens, model,
        )
    if _response_is_empty(response):
        logger.warning(
            "[SessionRunner:%s] 模型返回空响应 (iter=%d, exec=%s, stop_reason=%s, "
            "output_tokens=%d, model=%s)",
            role, n, ctx.exec_id, stop_reason or "未知", out_tokens, model,
        )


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
        except BaseException as exc:
            status = "error"
            # turn/end 的 summary 带上失败原因（与 autonomous 错误出口同口径），
            # 供 turn/end 监听器（错误提示落盘）与观察者使用。
            summary = str(exc).strip() or type(exc).__name__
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
        ``outcome`` 在此基础上多一个 ``awaiting``：回合因工作流运行表单等
        legacy 占位挂起，等 ``turn/resume`` 继续。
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
        state = LoopTurnState()
        max_iterations = policy.max_iterations

        while n < max_iterations:
            # ── stop 检查（父代理停止或流式中断标记）──
            if ctx.is_stopped or (autonomous and ctx.stop_check and ctx.stop_check()):
                return self._stopped_result(autonomous, n)

            n += 1
            ctx.turn_iterations = n  # 同步计数（resume 保留累计；子代理收尾比例要用）
            # 结论只属于产生它的那一批：新迭代开始时清空，避免上一批的结论
            # 在同一回合后续某次关闭时被重放。
            state.batch_conclusions = []
            state.conclude_turn = False

            pre_result = self._run_pre_step(autonomous, n, state)
            if pre_result is not _NO_RETURN:
                return pre_result

            response, early = self._call_round_llm(autonomous, n, policy)
            if early is not _NO_RETURN:
                return early

            _log_response_anomaly(runner, ctx, n, response)

            tool_calls = response.get_tool_calls()
            if tool_calls:
                self._record_loop_signature(state, response, tool_calls)

            if not tool_calls:
                keep_looping, result = self._handle_no_tool_calls(
                    autonomous, n, response, state
                )
                if keep_looping:
                    continue
                return result

            # ── 检查阶段轮次上限（autonomous 工具调用轮）──
            if autonomous and pm.on_tool_round():
                return self._finish_check_overflow(n, response)

            # ── 添加 assistant 消息（工具调用轮）──
            runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))

            keep_looping, result = self._handle_tool_batch(autonomous, n, tool_calls, state)
            if keep_looping:
                continue
            return result

        return self._finish_max_iterations(autonomous, max_iterations)

    def _stopped_result(self, autonomous: bool, n: int) -> dict[str, Any] | None:
        """用户停止 / 父代理停止的收口（不请求模型、不发 turn/stopping）。"""
        ctx = self.ctx
        runner = self.runner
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

    def _run_pre_step(self, autonomous: bool, n: int, state: LoopTurnState):
        """agent/pre-step 钩子：提供者注入警告或否决本步；返回提前出口或 _NO_RETURN。"""
        runner = self.runner
        ctx = self.ctx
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
        return _NO_RETURN

    def _call_round_llm(self, autonomous: bool, n: int, policy: LoopPolicy):
        """单轮 LLM 调用；返回 (response, early)，early 非 _NO_RETURN 表示提前收口。"""
        ctx = self.ctx
        runner = self.runner
        if autonomous:
            try:
                # llm/pre-call 在 run_round 内部、压缩之后分发（缺陷 B 修正）
                response = ctx.call_llm(streaming=policy.streaming)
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
                return None, self.autonomous_result("error", summary, n - 1)
            if ctx.is_stopped:
                ctx.finalize("stopped", "Stopped by user", n - 1)
                self._fire_step_end(n, had_tools=False)
                return None, self.autonomous_result("stopped", "Stopped by user", n - 1)
            return response, _NO_RETURN

        # llm/pre-call 在 run_round 内部、压缩之后分发（缺陷 B 修正）
        response = ctx.call_llm(streaming=policy.streaming)
        if ctx.is_stopped:
            logger.info(f"[SessionRunner:{ctx.role}] 已停止")
            ctx.sync_to_session()
            runner.session.save()
            self._fire_step_end(n, had_tools=False)
            return None, None
        return response, _NO_RETURN

    @staticmethod
    def _record_loop_signature(state: LoopTurnState, response, tool_calls: list) -> None:
        """记录本轮签名（循环重复检测用）。"""
        text_sig = response.get_text()[:80] if response.get_text() else ""
        # 工具签名包含 (名称, 参数JSON)，顺序敏感——
        # 不同参数产生不同签名，避免 Grep("foo") 与 Grep("bar") 被误判为重复
        tool_sig = tuple(
            (getattr(b, "name", ""), getattr(b, "arguments", ""))
            for b in tool_calls
        )
        state.loop_history.append((text_sig, tool_sig))

    def _handle_no_tool_calls(
        self, autonomous: bool, n: int, response, state: LoopTurnState
    ) -> tuple[bool, dict[str, Any] | None]:
        """无工具调用轮（差异点①）。返回 (继续循环?, 结果)。"""
        runner = self.runner
        ctx = self.ctx
        pm = self.phase_machine
        if not autonomous:
            runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
            if _response_is_empty(response):
                # 模型返回空响应（例如输出额度耗尽在思考里）：落一条 UI 可见提示，
                # 否则回合「静默结束」用户看不到任何原因，模型上下文不含 error_notice。
                runner.add_message("assistant", _empty_reply_notice(response, runner),
                                   meta={"error_notice": True})
            ctx.sync_to_session()
            runner.session.save()
            # ── 排队用户消息投递（安全边界②：自然结束出口）──
            # 模型本来要结束回合，但此时有排队输入：合并投递并继续，
            # 不必等用户再发一次（否则排队消息只能靠下次任意回合带走）。
            # 返回值决定「是否继续」——钩子表达不了，由 loop 直接调。
            from core.runtime.providers import user_queue

            if user_queue.drain(runner):
                self._fire_step_end(n, had_tools=False)
                return True, None
            # 确认本回合真的要关闭，才发 turn/stopping（§十三 #2）
            if self._close_step(n, state, had_tools=False):
                return True, None  # 监听器 steer：回合继续
            self._waiting_for_external = False
            return False, None

        outcome = pm.decide_no_tool_calls(
            ctx.budget_triggered("final"), ctx.wrapup_triggered
        )
        if not outcome.done:
            # 进入检查阶段：本回合仍在继续，不发 turn/stopping（§十三 #2）
            self._enter_check_phase(n, response)
            return True, None

        # 回合关闭：按 §4.2 顺序先 step/end 再 turn/stopping，然后交付/收尾
        if self._close_step(n, state, had_tools=False):
            return True, None         # 监听器 steer：回合继续
        self._waiting_for_external = False
        if outcome.action == "wrapup_deliver":
            # 90% 收尾提示已响应：直接以 wrapup 交回主代理，不再进检查阶段
            summary = response.get_text() or "（收尾总结为空）"
            runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
            ctx.finalize("wrapup", summary, n)
            return False, self.autonomous_result("wrapup", summary, n, wrapup_summary=summary)
        if outcome.action == "budget_wrapup":
            summary = response.get_text() or "预算耗尽，模型未输出总结"
            runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
            ctx.finalize("completed", summary, n)
            return False, self.autonomous_result("completed", summary, n, budget_wrapup=True)
        if outcome.action == "deliver":
            summary = response.get_text()
            runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
            ctx.finalize("completed", summary, n)
            return False, self.autonomous_result("completed", summary, n)
        # check_complete：检查阶段文本收尾 → 任务真正完成
        pm.mark_check_complete()
        summary = response.get_text()
        runner.add_message("assistant", response.content_as_dicts(), meta=_response_message_meta(response))
        ctx.save_progress(n, phase="finalizing", force=True)
        ctx.finalize("completed", summary, n)
        return False, self.autonomous_result(
            "completed", summary, n, check_iterations=pm.check_iters
        )

    def _enter_check_phase(self, n: int, response) -> None:
        """无工具调用且需检查：注入 CHECK_PROMPT、切换阶段并广播进度。"""
        runner = self.runner
        ctx = self.ctx
        pm = self.phase_machine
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

    def _finish_check_overflow(self, n: int, response) -> dict[str, Any]:
        """检查阶段工具调用轮超上限：以当前文本强制收尾。"""
        runner = self.runner
        ctx = self.ctx
        pm = self.phase_machine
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

    def _handle_tool_batch(
        self, autonomous: bool, n: int, tool_calls: list, state: LoopTurnState
    ) -> tuple[bool, dict[str, Any] | None]:
        """工具批执行（差异点②）：结果 handler 模式专属。返回 (继续循环?, 结果)。"""
        runner = self.runner
        ctx = self.ctx
        policy = self.policy
        pm = self.phase_machine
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
                return False, self.autonomous_result("failed", summary, n)
            self._fire_step_end(n, had_tools=True)
            return True, None

        if self._interactive_tool_batch(tool_calls, state):
            # 等待外部输入（工作流运行表单等 legacy 占位）——回合关闭
            logger.info(f"[SessionRunner:{ctx.role}] Waiting for external input (user or session)")
            ctx.sync_to_session()
            runner.session.save()
            if self._close_step(n, state, had_tools=True):
                return True, None      # 监听器 steer：回合继续
            return False, None
        if getattr(runner, "_end_after_batch", False):
            # 不可推送接口超时 / auto_resume=none：取消本批待答后结束回合，不再请求模型
            runner._end_after_batch = False
            logger.info(f"[SessionRunner:{ctx.role}] 待答超时结束本批")
            ctx.pad_dangling_tool_results()
            ctx.sync_to_session()
            runner.session.save()
            self._fire_step_end(n, had_tools=True)
            return False, None
        if ctx.is_stopped:
            logger.info(f"[SessionRunner:{ctx.role}] 已停止")
            # 中途停止可能留下未回应的 tool_use，补占位避免下次调用 400
            ctx.pad_dangling_tool_results()
            ctx.sync_to_session()
            runner.session.save()
            # 用户停止不是「模型不再欠响应」：发 step/end，不发 turn/stopping
            self._fire_step_end(n, had_tools=True)
            return False, None
        if state.conclude_turn:
            # 工具提议 Conclude：本步之后不再请求模型（§2.13）
            logger.info(f"[SessionRunner:{ctx.role}] 工具批提议结束回合")
            ctx.sync_to_session()
            runner.session.save()
            if self._close_step(n, state, had_tools=True):
                return True, None      # 监听器 steer：回合继续
            return False, None

        # 一步结束（一轮 LLM + 其工具），§4.2 #11
        self._fire_step_end(n, had_tools=True)
        return True, None

    def _finish_max_iterations(self, autonomous: bool, max_iterations: int):
        """迭代额度耗尽 → on_max_iterations（soft 提示 / hard 兜底）。"""
        ctx = self.ctx
        runner = self.runner
        # 最后那次迭代已在自己的出口发过 step/end（§4.2 #11），这里不再重复发，
        # 也不发 turn/stopping——后者语义是「模型不再欠响应」，额度耗尽不是模型决定的。
        if not autonomous:
            logger.warning(f"[SessionRunner:{ctx.role}] 达到最大调用次数 ({max_iterations})")
            ctx.sync_to_session()
            runner.session.save()
            runner.sink.on_text(
                f"\n\n[已达到最大工具调用次数限制 ({max_iterations})，请继续提问以继续对话]"
            )
            return None

        # 子代理不再续任 / 不开新 epoch：直接 hard-stop 交回主会话。
        # 模型一路调工具直到额度用尽时消息里没有可用正文——做一次无工具的
        # 兜底总结（tools=None，不占迭代），避免只回「Exceeded max iterations」
        # 让主代理无从判断进度而原样重派。失败/为空再退回已有文本。
        wrapped_up = ctx.wrapup_triggered
        status = "wrapup" if wrapped_up else "timeout"
        summary = ""
        stop_check = ctx.stop_check
        if not ctx.is_stopped and not (callable(stop_check) and stop_check()):
            try:
                summary = (ctx.summarize_for_exhaustion() or "").strip()
            except Exception as e:  # noqa: BLE001 —— 兜底总结失败不阻断收尾
                logger.warning(f"[SessionRunner:{ctx.role}] 兜底总结失败: {e}")
        if not summary:
            summary = self._last_assistant_text() or f"Exceeded max iterations ({max_iterations})"
        ctx.finalize(status, summary, max_iterations)
        return self.autonomous_result(
            status, summary, max_iterations, truncated=True,
            wrapup_summary=summary if wrapped_up else "",
        )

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

        # 判定分派（autonomous 无询问通道：allow 重执行，ask/deny 拒绝）
        resolve_permission_results(runner, results, tool_calls)

        tripped = False
        for result in results:
            # 安全网：正常流程下 META_KEY 已被分派消费；此处兜底降级
            ctx.downgrade_permission_result(result)
            emit_resolved_permission_result(runner, result)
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
            (r.get("meta") or {}).get("conclusion") for r in results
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


    _emit_resolved_permission_result = staticmethod(emit_resolved_permission_result)
    _resolve_permission_results = staticmethod(resolve_permission_results)

    def _interactive_tool_batch(self, tool_calls: list, state: LoopTurnState) -> bool:
        """interactive 工具批：经回合级协调器执行（ask_user / 审批原地挂起）。

        返回 True 表示需等待外部输入（工作流运行表单等 legacy Await 占位）。
        """
        from core.session_runner_runtime.tool_coordinator import (
            TurnInteractionCoordinator,
        )

        runner = self.runner
        ctx = self.ctx
        parallel = bool(getattr(runner.config, "system", None)
                        and getattr(runner.config.system, "parallel_tools", True))
        # 记录本轮工具调用数（供前端实时显示）
        ctx.save_progress(ctx.turn_iterations, phase="running", tool_calls=len(tool_calls))
        # 批前 flush：含 tool_use 的 assistant 消息先落盘，阻塞等待期间刷新/重启可重建
        try:
            runner.session.flush()
        except Exception:  # noqa: BLE001 —— 落盘失败不阻断执行
            logger.debug("[loop] 批前 flush 失败", exc_info=True)
        hub = getattr(runner, "pending_hub", None)
        coordinator = TurnInteractionCoordinator(
            runner, tool_calls, hub=hub, parallel=parallel,
        )
        runner._active_tool_coordinator = coordinator
        try:
            results = coordinator.execute_batch()
        finally:
            runner._last_tool_coordinator = coordinator
            if getattr(runner, "_active_tool_coordinator", None) is coordinator:
                runner._active_tool_coordinator = None
            if getattr(coordinator, "end_after_batch", False):
                runner._end_after_batch = True

        for result in results:
            if isinstance((result.get("meta") or {}).get("conclusion"), Await):
                state.wait_for_external = True
            runner.add_message("user", [result])
            ctx.sync_to_session()

        # 迭代边界批量落盘一次：本批工具结果一次性追加 jsonl + fsync。
        runner.session.flush()
        # tool_result 已落盘，清理对应的 resolved pending 镜像（清理前崩溃可由恢复补结果）
        ack = getattr(hub, "acknowledge_tool_uses", None)
        if callable(ack):
            try:
                ack([
                    str(getattr(tc, "id", "") or "")
                    for tc in tool_calls
                    if getattr(tc, "id", "")
                ])
            except Exception:  # noqa: BLE001 —— 清理镜像失败不影响本批
                logger.debug("[loop] 清理 resolved pending 记录失败", exc_info=True)

        # 工具批的回合结论（§2.13 / §十三 #1）：这里只裁决、不直接发钩子——
        # turn/stopping 统一在 loop 层、step/end 之后发（§4.2 顺序）。
        if state.wait_for_external:
            conclusions = [
                (r.get("meta") or {}).get("conclusion") for r in results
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
        from core.session_runner_runtime.events import prepare_turn_boundary

        for text in steer:
            text = str(text or "").strip()
            if not text:
                continue
            prepare_turn_boundary(self.runner)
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
            meta = result.get("meta") or {}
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
        from core.media.text_extract import message_text

        for msg in reversed(self.runner.messages):
            if msg.get("role") != "assistant":
                continue
            if (msg.get("meta") or {}).get("error_notice"):
                continue  # UI 错误提示不是模型正文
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
