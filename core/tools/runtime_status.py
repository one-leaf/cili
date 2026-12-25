"""RuntimeStatusTool — 按需查询当前上下文占用与运行状态（只读）。"""

from __future__ import annotations

from datetime import datetime

from core.prompt.context_report import build_context_report
from core.time_utils import parse_ts
from core.tools.base import Tool
from core.tools.result import ToolResult
from core.usage import COUNTER_KEYS


def _fmt_int(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _usage_line(label: str, usage: dict) -> str:
    return (
        f"{label}: input {_fmt_int(usage.get('input_tokens'))},"
        f" output {_fmt_int(usage.get('output_tokens'))},"
        f" cache read {_fmt_int(usage.get('cache_read_tokens'))},"
        f" api calls {_fmt_int(usage.get('api_calls'))}"
    )


def _has_usage(usage: dict) -> bool:
    return any(int(usage.get(key) or 0) > 0 for key in COUNTER_KEYS)


def _fmt_elapsed(started: datetime | None) -> str:
    if started is None:
        return "unknown"
    seconds = max(0, int((datetime.now() - started).total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


class RuntimeStatusTool(Tool):
    name = "runtime_status"
    concurrency_safe = True
    description = (
        "Report current context usage and run status from the last server response: "
        "prompt/output tokens, context window ratio and remaining budget, iterations "
        "used this turn, session start time and elapsed time, and accumulated usage of "
        "the current agent (main/compact; visible subagent usage is listed separately).\n"
        "Call it when you are unsure how much context is left, or before starting a long "
        "task. Values come from the last successful main request — no local re-estimation."
    )
    parameters = {"type": "object", "properties": {}, "required": []}
    search_keywords = ("context", "runtime", "status", "上下文", "运行状态", "剩余上下文")

    def __init__(self, *args, config=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.config = config
        self._runtime_provider = None

    def set_runtime_provider(self, provider) -> None:
        """runner 回调：每次调用时取当前 runner（模型/用量随回合变化）。"""
        self._runtime_provider = provider

    def execute(self, **_kwargs) -> ToolResult:
        provider = self._runtime_provider
        runner = provider() if callable(provider) else None
        if runner is None:
            return ToolResult("runtime unavailable", error=True)

        report = build_context_report(runner=runner, config=self.config)
        last = report.get("last_request")
        thresholds = report.get("thresholds") or {}
        max_tokens = int(thresholds.get("max_context_tokens") or 0)

        if last is None:
            context_line = "Context (last request): no response yet"
            last_model = ""
        else:
            total = int(last["total_tokens"])
            ratio = (total / max_tokens * 100) if max_tokens > 0 else 0.0
            last_model = str(last.get("model") or "")
            context_line = (
                f"Context (last request): prompt {_fmt_int(last['prompt_tokens'])}"
                f" + output {_fmt_int(last['output_tokens'])} = {_fmt_int(total)}"
                f" / {_fmt_int(max_tokens)} ({ratio:.1f}%),"
                f" remaining ~{_fmt_int(thresholds.get('remaining_tokens'))}"
            )
        current_model = getattr(getattr(runner, "model", None), "name", "") or ""
        model_note = (
            f" (last response from {last_model})"
            if last_model and current_model and last_model != current_model else ""
        )

        iterations = int(getattr(runner, "_turn_iterations", 0) or 0)
        max_iterations = getattr(runner, "max_iterations", None)
        turn_line = (
            f"Iterations this turn: {iterations} / {max_iterations} used"
            if max_iterations else f"Iterations this turn: {iterations} used"
        )

        started = getattr(runner, "_started_at", None)
        if not isinstance(started, datetime):
            started = parse_ts(report["session"].get("created_at"))
        session_line = (
            f"Session: started {report['session'].get('created_at') or 'unknown'},"
            f" elapsed {_fmt_elapsed(started)}"
        )

        usage = report.get("usage") or {}
        # usage 顶层是 main + compact + subagent 合计；这里按来源分行，
        # 「自身」只取当前 runner 的 main / compact 两桶（设计 3.9）。
        main_usage = usage.get("main") or {}
        compact_usage = usage.get("compact") or {}
        subagent_usage = usage.get("subagent") or {}

        lines: list[str] = []
        role = str(getattr(runner, "role", "") or "")
        session_id = str(
            getattr(runner, "_session_id", "")
            or getattr(getattr(runner, "session", None), "session_id", "")
            or ""
        )
        if role:
            lines.append(
                f"Agent: {role}" + (f" (session {session_id})" if session_id else "")
            )
        if current_model or last_model:
            lines.append(f"Model: {current_model or last_model}{model_note}")
        lines.extend([context_line, turn_line, session_line])
        lines.append(_usage_line("Usage main", main_usage))
        if _has_usage(compact_usage):
            lines.append(_usage_line("Usage compact", compact_usage))
        if _has_usage(subagent_usage):
            lines.append(_usage_line("Usage subagents", subagent_usage))
        if any(getattr(t, "name", "") == "browser_navigate"
               for t in getattr(runner, "tools", []) or []):
            lines.append(
                "Browser capabilities: Playwright MCP-style browser_* tools "
                "(snapshot/click/type/evaluate/tabs/screenshot/dialog/upload/drop/"
                "close/run_code_unsafe); extensions browser_observe, browser_extract, "
                "browser_scroll, browser_debug (storage/api/route/verify/evidence/"
                "context/download/pdf/reset)."
            )
            try:
                from core.browser.browser_service import get_service

                status = get_service().session_status(session_id)
                if status.get("active"):
                    lines.append(
                        f"Browser session: tabs {status['tabs']}"
                        f" (active {status['active_tab']}, url {status['url'] or '-'}),"
                        f" worker {'alive' if status['worker_alive'] else 'down'}"
                        f" gen {status['generation']}, recoveries {status['recoveries']},"
                        f" Chrome pid {status['chrome_pid'] or '-'}"
                        f" port {status['port']}"
                        + (f", last error: {status['last_error']}"
                           if status.get("last_error") else "")
                    )
            except Exception:
                pass
        return ToolResult("\n".join(lines))
