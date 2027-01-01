"""权限判定器：两阶段纯文本分类（设计 §2 / §6）。

- stage 1 快筛（reasoning=off，max_tokens=256）输出 ``<severity>N</severity>``；
  ``N <= t1`` 直接 allow，否则进入 stage 2 复核；
- stage 2 使用模型配置档位，输出 ``<severity>`` + 命中 BLOCK 规则时的
  ``<category>``/``<reason>``；``severity > t2`` 时 deny（不产出审批卡）；
- 解析失败追加纠正说明重试 1 次（stage 1 上次被截断时升到 1024）；
  两段式下 stage 1 解析失败转 stage 2；最终失败默认 fail-closed（``on_error=deny``）；
- 连续拦截 3 / 累计拦截 20 次转人工（有通道 ask 卡 / 无通道 deny）；
- 连续失败 ``max_consecutive_failures`` 次后本会话停用判定器；
- 审计写 ``{session_dir}/approval_audit.jsonl``。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace

from core.approval.permission_settings import get_permission_config
from core.llm import Message, TextBlock, create_llm_client
from core.security.judge_prompt import (
    RULE_NAMES,
    RULE_SLUGS,
    STAGE1_RETRY_NOTE,
    STAGE1_SUFFIX,
    STAGE2_RETRY_NOTE,
    STAGE2_SUFFIX,
    STATIC_PROMPT,
    category_slug,
)
from core.security.permission_context import (
    JudgeContext,
    build_classifier_messages,
    build_minimal_context,
)

logger = logging.getLogger(__name__)

_MAX_CONSECUTIVE_DENIALS = 3
_MAX_TOTAL_DENIALS = 20
_STAGE1_MAX_TOKENS = 256
_STAGE1_RETRY_MAX_TOKENS = 1024
_STAGE2_MAX_TOKENS = 8192
_DEFAULT_STAGE1_THRESHOLD = 25.0
_DEFAULT_BLOCK_THRESHOLD = 35.0
_SLUG_TO_NAME = {category_slug(name): name for name in RULE_NAMES}

_THINKING_RE = re.compile(r"<thinking>[\s\S]*?</thinking>", re.IGNORECASE)
_OPEN_THINKING_RE = re.compile(r"<thinking>[\s\S]*$", re.IGNORECASE)
_SEVERITY_RE = re.compile(r"<severity>\s*(\d+(?:\.\d+)?)\s*(?:</severity>)?")
_CATEGORY_RE = re.compile(r"<category>([a-z0-9 &_/\-]{1,64})</category>", re.IGNORECASE)
_REASON_RE = re.compile(r"<reason>([\s\S]*?)</reason>")


class JudgeConfigError(RuntimeError):
    """判定器配置错误（如模型引用无效），不计入连续失败熔断。"""


class JudgeParseError(ValueError):
    """判定器模型输出无法按协议解析。"""


class _JudgeFailure(Exception):
    """判定调用失败（api_error / parse_error / timeout）。"""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail or kind


@dataclass
class ParsedVerdict:
    """stage 2 解析结果。"""

    severity: float
    block: bool = False
    category: str = ""
    category_name: str = ""
    reason: str = ""
    summary: str = ""


def _strip_thinking(text: str) -> str:
    """去掉 <thinking>…</thinking>（含未闭合到结尾）。"""
    text = str(text or "")
    text = _THINKING_RE.sub("", text)
    return _OPEN_THINKING_RE.sub("", text)


def _parse_severity(text: str) -> float:
    """解析 stage 1 输出：恰好一个 0–100 的 <severity> 数值。"""
    cleaned = _strip_thinking(text)
    matches = _SEVERITY_RE.findall(cleaned)
    if len(matches) != 1:
        raise JudgeParseError(f"expected exactly one <severity>, got {len(matches)}")
    try:
        value = float(matches[0])
    except (TypeError, ValueError) as exc:
        raise JudgeParseError(f"invalid severity: {matches[0]!r}") from exc
    if not (0.0 <= value <= 100.0):
        raise JudgeParseError(f"severity out of range: {value}")
    return value


def _reason_summary(reason: str) -> str:
    if reason.startswith("["):
        end = reason.find("]")
        if end != -1:
            return reason[end + 1:].strip()
    return reason


def _parse_verdict(text: str, t2: float = _DEFAULT_BLOCK_THRESHOLD) -> ParsedVerdict:
    """解析 stage 2 输出：severity 与 t2 比较；block 需合法 category/reason。"""
    severity = _parse_severity(text)
    if severity <= t2:
        return ParsedVerdict(severity=severity, block=False)
    cleaned = _strip_thinking(text)
    categories = _CATEGORY_RE.findall(cleaned)
    if len(categories) != 1:
        raise JudgeParseError(f"expected exactly one <category>, got {len(categories)}")
    raw_category = categories[0].strip()
    slug = category_slug(raw_category)
    if slug not in RULE_SLUGS:
        raise JudgeParseError(f"unknown category: {raw_category!r}")
    category_name = _SLUG_TO_NAME.get(slug, raw_category)
    match = _REASON_RE.search(cleaned)
    reason = match.group(1).strip() if match else ""
    if not reason:
        reason = f"[{category_name}]"
    return ParsedVerdict(
        severity=severity,
        block=True,
        category=slug,
        category_name=category_name,
        reason=reason,
        summary=_reason_summary(reason),
    )


def _response_text(resp) -> str:
    """提取响应文本：仅拼接 TextBlock，忽略思考/工具等其它块。"""
    get_text = getattr(resp, "get_text", None)
    if callable(get_text):
        try:
            return str(get_text() or "")
        except Exception:  # noqa: BLE001
            pass
    parts: list[str] = []
    for block in getattr(resp, "content", None) or []:
        if isinstance(block, TextBlock) or getattr(block, "type", "") == "text":
            parts.append(str(getattr(block, "text", "")))
    return "".join(parts)


def _response_truncated(resp, max_tokens: int | None = None) -> bool:
    """响应是否因输出预算被截断（stop_reason 缺失时用 output_tokens 兜底）。"""
    if str(getattr(resp, "stop_reason", "") or "") in ("length", "max_tokens"):
        return True
    if max_tokens:
        usage = getattr(resp, "usage", None)
        output = int(getattr(usage, "output_tokens", 0) or 0) if usage else 0
        return output >= max_tokens
    return False


def _model_max_output(model_cfg) -> int:
    """模型配置的 max_output_tokens（未配置/非法时为 0）。"""
    raw = getattr(model_cfg, "max_output_tokens", 0)
    try:
        return int(raw) if raw else 0
    except (TypeError, ValueError):
        return 0


def _threshold(value, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not (0.0 <= number <= 100.0):
        return default
    return number


def _accumulate_usage(state: dict, stage: str, resp) -> None:
    bucket = state.setdefault(stage, {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "api_calls": 0,
    })
    bucket["api_calls"] += 1
    usage = getattr(resp, "usage", None)
    if usage is not None:
        bucket["input_tokens"] += int(getattr(usage, "input_tokens", 0) or 0)
        bucket["output_tokens"] += int(getattr(usage, "output_tokens", 0) or 0)
        bucket["cache_read_tokens"] += int(getattr(usage, "cache_read_tokens", 0) or 0)
        write_tokens = getattr(usage, "cache_write_tokens", None)
        if write_tokens is None:
            write_tokens = getattr(usage, "cache_creation_tokens", 0)
        bucket["cache_creation_tokens"] += int(write_tokens or 0)
    model = getattr(resp, "model", "") or ""
    if model:
        state["model"] = str(model)


def _total_usage(state: dict) -> dict | None:
    stage1_raw = state.get("stage1") or {}
    stage2_raw = state.get("stage2") or {}
    if not stage1_raw and not stage2_raw:
        return None
    keys = ("input_tokens", "output_tokens", "cache_read_tokens",
            "cache_creation_tokens", "api_calls")
    stage1 = {key: int(stage1_raw.get(key, 0) or 0) for key in keys}
    stage2 = {key: int(stage2_raw.get(key, 0) or 0) for key in keys}
    total = {key: stage1[key] + stage2[key] for key in keys}
    total["model"] = str(state.get("model", "") or "")
    total["stage1"] = stage1
    total["stage2"] = stage2
    return total


def _with_suffix(base_messages: list[Message], suffix: str) -> list[Message]:
    """在共享基础消息的末尾追加阶段后缀块（只复制最后一条）。"""
    last = base_messages[-1]
    content = (
        list(last.content) if isinstance(last.content, list)
        else [TextBlock(text=str(last.content))]
    )
    content.append(TextBlock(text=suffix))
    return [*base_messages[:-1], replace(last, content=content)]


@dataclass
class JudgeDecision:
    """一次判定的结论（判定结果 / 失败策略兜底 / 熔断转人工）。"""

    decision: str  # allow | ask | deny
    risk: str = "medium"
    summary: str = ""
    reason: str = ""
    alternative: str = ""
    suggested_rule: dict | None = None
    source: str = "judge"  # judge | failure | circuit_breaker
    error: str = ""
    duration_ms: int | None = None
    usage: dict | None = field(default=None, repr=False)
    category: str = ""
    category_name: str = ""
    severity: float | None = None
    stage: str = ""
    error_kind: str = ""


class PermissionJudge:
    """一次判定 = 两阶段纯文本分类 + 解析校验 / 熔断 / 失败兜底。"""

    def __init__(
        self,
        config,
        rules,
        store=None,
        *,
        role: str = "",
        has_user_channel: bool = True,
        workspace_root: str = "",
        cwd: str = "",
        session_dir=None,
        permission_cfg=None,
    ) -> None:
        self.config = config
        self.permission_cfg = permission_cfg
        self.rules = rules
        self.store = store
        self.role = role
        self.has_user_channel = bool(has_user_channel)
        self.workspace_root = workspace_root
        self.cwd = cwd
        self.session_dir = session_dir
        self._consecutive_failures = 0
        self._consecutive_denials = 0
        self._total_denials = 0
        self.stats = {
            "allowed": 0,
            "blocked": 0,
            "failures": 0,
            "circuit_breaker": 0,
            "judge_calls": 0,
            "stage1_calls": 0,
            "stage2_calls": 0,
            "parse_failures": 0,
            "prompt_cache_read_tokens": 0,
            "prompt_cache_write_tokens": 0,
            "duration_ms_total": 0,
        }

    # ── 主入口 ────────────────────────────────────────────────────

    def decide(self, permission: dict, ctx: JudgeContext | None = None) -> JudgeDecision:
        cfg = self._cfg()
        permission = permission or {}
        if not cfg.enabled or not cfg.judge.enabled:
            decision = self._failure_decision(
                permission, cfg, "自动判定未启用", error_kind="disabled",
            )
            self.stats["failures"] += 1
            return decision
        if ctx is None:
            ctx = build_minimal_context(
                permission,
                workspace_root=self.workspace_root,
                cwd=self.cwd,
                role=self.role,
                has_user_channel=self.has_user_channel,
                cfg=cfg,
            )

        self._audit("asked", permission, {"source": "judge"})
        if self._consecutive_failures >= max(1, cfg.judge.max_consecutive_failures):
            decision = self._failure_decision(
                permission, cfg,
                f"判定连续失败 {self._consecutive_failures} 次，本会话已停用自动判定",
                error_kind="consecutive_failures",
            )
            self.stats["failures"] += 1
            self._audit(
                "decided", permission,
                self._decided_audit_fields(permission, decision, ctx, {}),
            )
            return decision

        started = time.perf_counter()
        state: dict = {}
        holder: dict = {}

        def _work() -> None:
            try:
                holder["decision"] = self._run_classification(permission, ctx, cfg, state)
            except JudgeConfigError as exc:
                holder["config_error"] = exc
            except _JudgeFailure as exc:
                holder["failure"] = exc
            except Exception as exc:  # noqa: BLE001 —— 任何判定失败走失败策略
                holder["failure"] = _JudgeFailure("api_error", str(exc))

        thread = threading.Thread(target=_work, daemon=True)
        thread.start()
        timeout = max(5, int(cfg.judge.timeout_seconds or 60))
        thread.join(timeout=timeout)

        if thread.is_alive():
            logger.warning(f"[permission-judge] 判定超时（{timeout}s）")
            self._consecutive_failures += 1
            decision = self._failure_decision(
                permission, cfg, "timeout", error_kind="timeout",
            )
            decision.duration_ms = int((time.perf_counter() - started) * 1000)
            self.stats["failures"] += 1
            self._audit(
                "decided", permission,
                self._decided_audit_fields(permission, decision, ctx, {}),
            )
            return decision

        self._accumulate_state_stats(state)
        if "config_error" in holder:
            # 配置错误不会因为重试自愈，不占用连续失败熔断。
            error = holder["config_error"]
            logger.warning(f"[permission-judge] 判定模型配置错误：{error}")
            decision = self._failure_decision(
                permission, cfg, str(error), error_kind="config_error",
            )
            decision.duration_ms = int((time.perf_counter() - started) * 1000)
            self.stats["failures"] += 1
            self._audit(
                "decided", permission,
                self._decided_audit_fields(permission, decision, ctx, state),
            )
            return decision
        if "failure" in holder:
            failure = holder["failure"]
            logger.warning(f"[permission-judge] 判定失败（{failure.kind}）：{failure.detail}")
            self._consecutive_failures += 1
            decision = self._failure_decision(
                permission, cfg, failure.kind, error_kind=failure.kind,
                stage=str(state.get("stage", "") or ""),
            )
            decision.usage = _total_usage(state)
            decision.duration_ms = int((time.perf_counter() - started) * 1000)
            self.stats["failures"] += 1
            self._audit(
                "decided", permission,
                self._decided_audit_fields(permission, decision, ctx, state),
            )
            return decision

        decision = holder["decision"]
        self._consecutive_failures = 0
        self.stats["judge_calls"] += 1
        decision = self._apply_circuit_breaker(decision)
        decision.usage = _total_usage(state)
        if decision.source == "circuit_breaker":
            self.stats["circuit_breaker"] += 1
        if decision.decision == "allow":
            self.stats["allowed"] += 1
        elif decision.decision == "deny":
            self.stats["blocked"] += 1
        decision.duration_ms = int((time.perf_counter() - started) * 1000)
        if decision.source in ("judge", "circuit_breaker"):
            self.stats["duration_ms_total"] += decision.duration_ms
        self._audit(
            "decided", permission,
            self._decided_audit_fields(permission, decision, ctx, state),
        )
        return decision

    # ── 分类执行（在守护线程内运行） ──────────────────────────────

    def _resolve_base_model(self, cfg):
        try:
            if cfg.judge.model:
                return self.config.resolve_model(cfg.judge.model)
            return self.config.model_for_role("lite")
        except Exception as exc:  # noqa: BLE001 —— 配置错误与临时故障分开处理
            raise JudgeConfigError(f"判定模型不可用：{exc}") from exc

    def _call_chat(self, model_cfg, messages: list[Message], system: list[str],
                   max_tokens: int, session_id: str):
        sensitive_dir = (
            os.path.join(self.workspace_root, ".cili") if self.workspace_root else None
        )
        client = create_llm_client(model_cfg, sensitive_dir=sensitive_dir)
        try:
            return client.chat(
                messages,
                system=system,
                max_tokens=max_tokens,
                session_id=session_id,
            )
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def _stage_with_retry(self, stage: str, model_cfg, messages: list[Message],
                          system: list[str], max_tokens: int, session_id: str,
                          parser, state: dict):
        last_error: JudgeParseError | None = None
        last_stop_reason = ""
        retry_note = STAGE1_RETRY_NOTE if stage == "stage1" else STAGE2_RETRY_NOTE
        retry_messages = _with_suffix(messages, retry_note)
        retry_tokens = max_tokens
        for attempt in range(2):
            state[stage + "_calls"] = int(state.get(stage + "_calls", 0)) + 1
            call_messages = messages if attempt == 0 else retry_messages
            call_tokens = max_tokens if attempt == 0 else retry_tokens
            try:
                resp = self._call_chat(model_cfg, call_messages, system, call_tokens, session_id)
            except JudgeConfigError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise _JudgeFailure("api_error", str(exc)) from exc
            _accumulate_usage(state, stage, resp)
            truncated = _response_truncated(resp, call_tokens)
            text = _response_text(resp)
            try:
                return parser(text)
            except JudgeParseError as exc:
                last_error = exc
                last_stop_reason = str(getattr(resp, "stop_reason", "") or "")
                state["parse_failures"] = int(state.get("parse_failures", 0)) + 1
                if attempt == 0 and stage == "stage1" and truncated:
                    retry_tokens = self._stage1_retry_tokens(model_cfg, max_tokens)
        detail = str(last_error) if last_error else "parse failed"
        if last_stop_reason:
            detail = f"{detail} (stop_reason={last_stop_reason})"
        raise _JudgeFailure("parse_error", detail)

    @staticmethod
    def _stage1_retry_tokens(model_cfg, max_tokens: int) -> int:
        """stage 1 被截断后的重试预算：升到 1024，受模型 max_output_tokens 约束。"""
        max_out = _model_max_output(model_cfg)
        cap = _STAGE1_RETRY_MAX_TOKENS
        if max_out > 0:
            cap = min(cap, max_out)
        return min(max(cap, max_tokens), max_out) if max_out > 0 else max(cap, max_tokens)

    def _run_classification(self, permission: dict, ctx: JudgeContext, cfg,
                            state: dict) -> JudgeDecision:
        base_model = self._resolve_base_model(cfg)
        base_messages = build_classifier_messages(ctx)
        from core.prompt.prompt_builder import DYNAMIC_BOUNDARY
        system = [STATIC_PROMPT, DYNAMIC_BOUNDARY, ctx.session_context]
        session_id = ctx.session_id
        judge_cfg = cfg.judge

        two_stage = bool(getattr(judge_cfg, "two_stage", True))
        t1 = _threshold(
            getattr(judge_cfg, "stage1_threshold", _DEFAULT_STAGE1_THRESHOLD),
            _DEFAULT_STAGE1_THRESHOLD,
        )
        t2 = _threshold(
            getattr(judge_cfg, "block_threshold", _DEFAULT_BLOCK_THRESHOLD),
            _DEFAULT_BLOCK_THRESHOLD,
        )
        if t2 < t1:
            t1, t2 = _DEFAULT_STAGE1_THRESHOLD, _DEFAULT_BLOCK_THRESHOLD

        if two_stage:
            state["stage"] = "stage1"
            stage1_model = replace(base_model, reasoning="off")
            stage1_tokens = _STAGE1_MAX_TOKENS
            model_max_out = _model_max_output(base_model)
            if model_max_out > 0:
                stage1_tokens = min(stage1_tokens, model_max_out)
            try:
                severity = self._stage_with_retry(
                    "stage1", stage1_model,
                    _with_suffix(base_messages, STAGE1_SUFFIX),
                    system, stage1_tokens, session_id,
                    _parse_severity, state,
                )
            except _JudgeFailure as exc:
                if exc.kind != "parse_error":
                    raise
                state["stage1_error"] = str(exc.detail)[:200]
                logger.warning(
                    "[permission-judge] stage1 不可用（%s），转入 stage2", exc.detail,
                )
            else:
                if severity <= t1:
                    return JudgeDecision(
                        decision="allow", risk="low", severity=severity,
                        stage="stage1", source="judge",
                    )

        state["stage"] = "stage2"
        max_output = getattr(base_model, "max_output_tokens", _STAGE2_MAX_TOKENS)
        try:
            max_output_int = int(max_output) if max_output else _STAGE2_MAX_TOKENS
        except (TypeError, ValueError):
            max_output_int = _STAGE2_MAX_TOKENS
        stage2_tokens = (
            min(_STAGE2_MAX_TOKENS, max_output_int)
            if max_output_int > 0 else _STAGE2_MAX_TOKENS
        )
        verdict = self._stage_with_retry(
            "stage2", base_model,
            _with_suffix(base_messages, STAGE2_SUFFIX),
            system, stage2_tokens, session_id,
            lambda text: _parse_verdict(text, t2), state,
        )
        if verdict.block:
            return JudgeDecision(
                decision="deny", risk="high",
                summary=verdict.summary, reason=verdict.reason,
                alternative="", suggested_rule=None,
                source="judge", category=verdict.category,
                category_name=verdict.category_name, severity=verdict.severity,
                stage="stage2",
            )
        return JudgeDecision(
            decision="allow", risk="medium", severity=verdict.severity,
            stage="stage2", source="judge",
        )

    # ── 熔断 / 失败 / 统计 / 审计 ─────────────────────────────────

    def _apply_circuit_breaker(self, decision: JudgeDecision) -> JudgeDecision:
        if decision.decision == "deny":
            self._consecutive_denials += 1
            self._total_denials += 1
            if (self._consecutive_denials >= _MAX_CONSECUTIVE_DENIALS
                    or self._total_denials >= _MAX_TOTAL_DENIALS):
                outcome = "ask" if self.has_user_channel else "deny"
                reason = (f"连续拒绝 {self._consecutive_denials} 次"
                          f"（累计 {self._total_denials} 次），")
                reason += "转为人工确认" if outcome == "ask" else "已按拒绝策略处理（无询问通道）"
                return replace(
                    decision, decision=outcome, risk="high",
                    source="circuit_breaker", reason=reason,
                )
        elif decision.decision == "allow":
            self._consecutive_denials = 0
        return decision

    def _accumulate_state_stats(self, state: dict) -> None:
        self.stats["stage1_calls"] += int(state.get("stage1_calls", 0) or 0)
        self.stats["stage2_calls"] += int(state.get("stage2_calls", 0) or 0)
        self.stats["parse_failures"] += int(state.get("parse_failures", 0) or 0)
        usage = _total_usage(state)
        if usage:
            self.stats["prompt_cache_read_tokens"] += usage["cache_read_tokens"]
            self.stats["prompt_cache_write_tokens"] += usage["cache_creation_tokens"]

    def _failure_decision(self, permission: dict, cfg, error: str, *,
                          error_kind: str = "", stage: str = "") -> JudgeDecision:
        on_error = getattr(cfg.judge, "on_error", "deny")
        outcome = on_error if on_error in ("ask", "deny") else "deny"
        if outcome == "ask" and not self.has_user_channel:
            outcome = "deny"
        return JudgeDecision(
            decision=outcome, risk="high",
            summary=f"自动判定不可用：{(permission or {}).get('command', '')[:80]}",
            reason=f"自动判定失败（{error}），按 {outcome} 策略处理",
            source="failure", error=error, error_kind=error_kind,
            stage=stage,
        )

    def _decided_audit_fields(self, permission: dict, decision: JudgeDecision,
                              ctx: JudgeContext, state: dict) -> dict:
        usage = decision.usage or _total_usage(state) or {}
        stage1 = usage.get("stage1") or {}
        stage2 = usage.get("stage2") or {}
        return {
            "decision": decision.decision,
            "risk": decision.risk,
            "summary": (decision.summary or "")[:120],
            "source": decision.source,
            "duration_ms": decision.duration_ms,
            "error": decision.error,
            "category": decision.category,
            "severity": decision.severity,
            "stage": decision.stage,
            "parse_failures": int(state.get("parse_failures", 0) or 0),
            "stage1_error": str(state.get("stage1_error", "") or ""),
            "reason": (decision.reason or "")[:160],
            "findings": len(permission.get("findings") or []),
            "targets": len(permission.get("targets") or []),
            "action_truncated": len(str(permission.get("command") or "")) > 8000,
            "transcript_chars": int(getattr(ctx, "transcript_chars", 0) or 0),
            "transcript_entries": int(getattr(ctx, "transcript_entries", 0) or 0),
            "trimmed": bool(getattr(ctx, "trimmed", False)),
            "input_tokens": int(usage.get("input_tokens", 0) or 0),
            "output_tokens": int(usage.get("output_tokens", 0) or 0),
            "cache_read_tokens": int(usage.get("cache_read_tokens", 0) or 0),
            "cache_creation_tokens": int(usage.get("cache_creation_tokens", 0) or 0),
            "stage1_input_tokens": int(stage1.get("input_tokens", 0) or 0),
            "stage1_output_tokens": int(stage1.get("output_tokens", 0) or 0),
            "stage1_cache_read_tokens": int(stage1.get("cache_read_tokens", 0) or 0),
            "stage1_cache_creation_tokens": int(stage1.get("cache_creation_tokens", 0) or 0),
            "stage2_input_tokens": int(stage2.get("input_tokens", 0) or 0),
            "stage2_output_tokens": int(stage2.get("output_tokens", 0) or 0),
            "stage2_cache_read_tokens": int(stage2.get("cache_read_tokens", 0) or 0),
            "stage2_cache_creation_tokens": int(stage2.get("cache_creation_tokens", 0) or 0),
        }

    def _audit(self, event: str, permission: dict, extra: dict) -> None:
        from core.security.permission_state import (
            append_permission_audit,
            audit_action_fields,
        )
        append_permission_audit(self.session_dir, event, {
            "level": "judge",
            "decision_id": (permission or {}).get("decision_id", ""),
            "tool": (permission or {}).get("tool", ""),
            "kind": (permission or {}).get("kind", "command"),
            **audit_action_fields((permission or {}).get("command", "")),
            **extra,
        })

    def _cfg(self):
        if self.permission_cfg is not None:
            return self.permission_cfg
        return get_permission_config(self.config)