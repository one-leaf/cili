"""WechatSink：把 runner 的输出回调变成微信的一条完整回复。

**与 QQ 的根本差别**：iLink **不支持更新已发送的消息**，所以 QQ 那种「一条流式消息
边生成边更新」在这里做不出来。策略改成节拍制：

- 工具调用累计到 **1/2/4/8/16/32/64 次**时各发一条进度消息（指数节拍：短回合最多
  1-2 条不打扰，长回合也有界——7 条进度封顶，给正文正好留第 8 条）
- 回合末：正文（**不含工具轨迹**——轨迹已在进度里）按 ``text_chunk_limit``（默认
  1800）切分，逐条发出；上次进度之后若还有工具调用，正文前补一行累计数

**为什么整段清洗而不是逐块清洗**：成对标签可能被切在两次流式回调之间，逐块清洗会
漏掉（``core/text_sanitize`` 的正则要求成对出现）。

**扇出 base**：``layer_sink`` 的覆盖语义是替换而非叠加，所以这里像 Web 的
``default_sink`` 与 QQ 一样**手动扇出到 base**——否则微信驱动的回合在 Web 的
``/api/events`` 全局流里就看不见了。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import suppress
from typing import Any

from core.interfaces.common.ask_user import render_questions
from core.interfaces.common.sink import BaseSink
from core.interfaces.wechat.protocol import WechatApiError, WechatAuthError
from core.interfaces.wechat.runtime import WechatRuntime
from core.interfaces.wechat.sanitize import sanitize_wechat_text
from core.output_sink import OutputSink
from core.pending.formatting import format_pending_card
from core.session.base_session_runner import RETRY_CLEAR_SENTINEL
from core.text_chunk import chunk_markdown

logger = logging.getLogger(__name__)

# 进度节拍：第 k 条进度消息在累计 PROGRESS_CHECKPOINTS[k-1] 次工具调用后发出。
# 指数间隔 = 短回合最多 1-2 条、长回合也有界（7 条封顶，给正文留第 8 条）。
PROGRESS_CHECKPOINTS = (1, 2, 4, 8, 16, 32, 64)


class WechatSink(BaseSink):
    """一次微信回合的输出接收端（工具进度节拍 + 正文缓冲 + 回合末切分发送）。"""

    def __init__(
        self,
        runtime: WechatRuntime,
        user_id: str,
        *,
        base: OutputSink | None = None,
    ) -> None:
        self._rt = runtime
        self._user_id = user_id
        super().__init__(base=base)

        self._buffer = ""              # 累积正文（只含回答与 ask_user，不含工具轨迹）
        self._tool_count = 0           # 本回合累计工具调用次数
        self._progress_sent = 0        # 已发出的进度消息条数
        self._tools_since: list[str] = []   # 上条进度之后的工具名（进度里去重展示）
        self._pending_head_id: str = ""
        self._lock = threading.Lock()

    # ── OutputSink 回调 ─────────────────────────────────────────────

    def on_text(self, text: str) -> None:
        # 413 去图重试：要求清空已累积的正文
        if text == RETRY_CLEAR_SENTINEL:
            with self._lock:
                self._buffer = ""
            self._base.on_text(text)   # 全局流仍收到清理信号（前端据此清屏）
            return

        self._base.on_text(text)
        with self._lock:
            self._buffer += text

    # thinking 不推给微信（清洗后本就不剩什么），只走全局流；工具结果同理只转发全局流。

    def on_pending_update(self, snapshot: dict) -> None:
        """待答队列快照：队首卡片变化时立即发一条文本（微信无编辑能力）。"""
        self._base.on_pending_update(snapshot)
        pending = list((snapshot or {}).get("pending") or [])
        head_id = str((snapshot or {}).get("head_request_id") or "")
        head = next(
            (p for p in pending if str(p.get("request_id") or "") == head_id),
            pending[0] if pending else None,
        )
        if not isinstance(head, dict) or not head.get("request_id"):
            with self._lock:
                self._pending_head_id = ""
            return
        rid = str(head.get("request_id") or "")
        with self._lock:
            if rid == self._pending_head_id:
                return
            self._pending_head_id = rid
        total = int((snapshot or {}).get("total") or len(pending) or 1)
        block = format_pending_card(head, index=1, total=total)
        if not block:
            return
        with self._lock:
            self._buffer += block
            pending_text = self._buffer
            self._buffer = ""
        self._submit(self._flush(pending_text))

    def on_tool_call(self, tool_name: str, tool_input: dict, tool_use_id: str) -> None:
        self._base.on_tool_call(tool_name, tool_input, tool_use_id)

        if tool_name == "ask_user":
            # 新流程由 pending_update 统一渲染队首卡片，避免与多待答重复下发
            try:
                from core.tools.call_context import current_tool_call

                ctx = current_tool_call()
                if ctx is not None and getattr(ctx, "pending_hub", None) is not None:
                    return
            except Exception:  # noqa: BLE001
                pass
            # 交互提示折进正文（微信没有「另发一条」的余地——每条都吃配额）
            block = render_questions(tool_input)
            if block:
                immediate = False
                try:
                    from core.tools.call_context import current_tool_call

                    immediate = current_tool_call() is not None
                except Exception:  # noqa: BLE001
                    pass
                with self._lock:
                    self._buffer += block
                    pending = self._buffer if immediate else ""
                    if immediate:
                        self._buffer = ""
                if immediate:
                    # 新流程工具原地阻塞等答案，回合不会结束：问题必须现在发出去
                    self._submit(self._flush(pending))
            return

        with self._lock:
            self._tool_count += 1
            self._tools_since.append(tool_name)
            due = (
                self._rt.cfg.tool_progress
                and self._progress_sent < len(PROGRESS_CHECKPOINTS)
                and self._tool_count >= PROGRESS_CHECKPOINTS[self._progress_sent]
            )
        if due:
            self._progress_sent += 1
            with self._lock:
                names = self._tools_since
                self._tools_since = []
                count = self._tool_count
            self._submit(self._send_progress(count, names))

    def on_turn_complete(self) -> None:
        """回合收尾：把缓冲交给宿主 loop 去发（这里在 runner 线程上，不能 await）。"""
        with self._lock:
            pending = self._buffer
            self._buffer = ""
        self._submit(self._flush(pending))
        self._base.on_turn_complete()

    # ── 内部 ────────────────────────────────────────────────────────

    def _submit(self, coro: Any) -> None:
        """把协程派到宿主 loop（同 QQ 的 ``_QQStreamTarget._submit``）。"""
        loop = self._rt.loop
        if loop is None or loop.is_closed():
            logger.warning("[wechat/sink] 宿主 loop 不可用，丢弃本次回复")
            coro.close()  # 未提交的协程必须关闭，否则 "never awaited" 警告
            return
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as e:  # loop 已关闭等
            logger.warning(f"[wechat/sink] 提交发送任务失败：{e}")
            coro.close()
            return

        def _done(fut) -> None:
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001 —— 后台发送失败只记日志
                logger.warning(f"[wechat/sink] 发送任务异常：{exc}")

        future.add_done_callback(_done)

    async def _send_progress(self, count: int, names: list[str]) -> None:
        """按节拍发一条工具进度（累计 1/2/4/8/16/32/64 次时各一条）。

        进度是心跳不是内容：发送失败（含 -2 配额、-14 登录失效）直接丢弃，
        不进 defer 队列也不重试——不能让心跳挤掉正文的位置。
        """
        rt = self._rt
        if rt.outbound is None:
            return
        shown = "、".join(dict.fromkeys(names[:3]))
        more = f" 等 {len(names)} 次" if len(names) > 3 else ""
        text = f"🔧 已调用 {count} 次工具（{shown}{more}），仍在进行…"
        try:
            await rt.outbound.send_text(self._user_id, text, defer=False)
        except Exception:  # noqa: BLE001 — 心跳失败只记日志
            logger.warning("[wechat/sink] 进度消息发送失败（忽略）")

    async def _flush(self, raw: str) -> None:
        """回合末：停 typing → 整段清洗 → 切分 → 逐条发。"""
        rt = self._rt
        if rt.typing is not None:
            with suppress(Exception):
                await rt.typing.stop(self._user_id)

        text = sanitize_wechat_text(raw)
        with self._lock:
            tools_pending = list(self._tools_since)
            self._tools_since = []
        # 收尾累计行只在「确实发过进度」时补——进度关着的时候，工具调用
        # 本来就不产生任何消息，不该凭空冒出一行累计数
        if self._progress_sent and tools_pending:
            text = f"🔧 累计 {self._tool_count} 次工具调用\n\n{text}".strip()
        if not text:
            return
        if rt.outbound is None:
            logger.warning("[wechat/sink] 发送层未就绪，丢弃本次回复")
            return

        # 正文与进度消息共享同一份额度；这里不能再额外 reserve 1，否则
        # 「进度用到 7/8 → budget=0 → 正文一条都发不出」。出站文件由
        # _deliver_outbox 用剩余额度处理，发不完会显式通知。
        budget = rt.outbound.budget_left(self._user_id, reserve=0)
        chunks = chunk_markdown(text, limit=rt.cfg.text_chunk_limit)
        if len(chunks) > max(1, budget):
            keep = max(1, budget)
            chunks = chunks[:keep]
            # 不静默丢内容：截断就显式标注（照 QQ 静态兜底的做法）
            chunks[-1] += "\n\n…（内容过长，已截断）"
            logger.warning(
                f"[wechat/sink] 回复超出本轮预算，已截断为 {keep} 条"
            )

        try:
            for chunk in chunks:
                ok = await rt.outbound.send_text(self._user_id, chunk, reserve=0)
                if not ok:
                    break
        except WechatAuthError:
            # 登录失效：发不进任何地方，只能记日志提示重新扫码
            logger.error("[wechat/sink] 登录已失效，本回合回复未能送达")
        except WechatApiError as e:
            logger.warning(f"[wechat/sink] 正文发送失败：{e}")
