"""接入端输出接收端公共基类。

各接入端（QQ / 微信 / 邮件）的 sink 只覆写自己关心的回调，其余默认扇出到
``_base``（通常是 Web 全局事件流），并共用统一的 ``build()``。
"""

from __future__ import annotations

from core.output_sink import OutputSink


class BaseSink:
    """默认 passthrough sink：所有回调转发到 ``_base``。"""

    def __init__(self, *, base: OutputSink | None = None) -> None:
        self._base = base or OutputSink()

    def on_thinking(self, text: str) -> None:
        self._base.on_thinking(text)

    def on_tool_result(self, tool_name: str, output: str, is_error: bool, tool_use_id: str) -> None:
        self._base.on_tool_result(tool_name, output, is_error, tool_use_id)

    def on_session_start(self, exec_id: str, task_summary: str) -> None:
        self._base.on_session_start(exec_id, task_summary)

    def on_session_complete(self, exec_id: str, status: str = "completed") -> None:
        self._base.on_session_complete(exec_id, status)

    def on_turn_complete(self) -> None:
        self._base.on_turn_complete()

    def on_pending_update(self, snapshot: dict) -> None:
        self._base.on_pending_update(snapshot)

    def build(self) -> OutputSink:
        """产出交给 ``runner.run(sink=...)`` 的 OutputSink。"""
        return OutputSink(
            on_text=self.on_text,
            on_thinking=self.on_thinking,
            on_tool_call=self.on_tool_call,
            on_tool_result=self.on_tool_result,
            on_session_start=self.on_session_start,
            on_session_complete=self.on_session_complete,
            on_turn_complete=self.on_turn_complete,
            on_pending_update=self.on_pending_update,
        )
