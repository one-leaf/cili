"""上下文报告：runtime_status 与 Web /context 共用的单一口径。

只报最后一次主回合请求的服务端实际值（``last_request``），不做下一轮预估；
累计用量按来源拆成 main / compact / subagent 三桶。子代理有独立上下文窗口，
不计入父会话的 ``last_request``，只计入累计用量与消息数。
"""

from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Any

from core.context_budget import compute_budget
from core.session.session import (
    is_real_user_input,
    read_meta,
    usage_total_for_session_dir,
)
from core.usage import COUNTER_KEYS, add_usage, cache_hit_ratio

# /context 每次轮询都会取一次报告：exec 目录扫描加短 TTL，避免子代理多时 I/O 放大
_EXEC_SCAN_TTL = 5.0
_exec_scan_cache: dict[str, tuple[float, dict, int]] = {}
_exec_scan_lock = threading.Lock()


def _counters(usage: dict | None) -> dict[str, int]:
    usage = usage if isinstance(usage, dict) else {}
    return {key: int(usage.get(key) or 0) for key in COUNTER_KEYS}


def _subtract(total: dict[str, int], part: dict[str, int]) -> dict[str, int]:
    return {key: max(0, total[key] - part[key]) for key in COUNTER_KEYS}


def _last_request(runner, session) -> dict | None:
    """服务端实际用量：新格式 state.context.usage 优先，旧格式回退 runner/metadata。"""
    raw = None
    if session is not None:
        getter = getattr(session, "get_server_usage", None)
        if callable(getter):
            try:
                raw = getter()
            except Exception:  # noqa: BLE001 —— 会话替身异常时走旧口径
                raw = None
    if not isinstance(raw, dict) and runner is not None:
        raw = getattr(runner, "_last_server_usage", None)
    if not isinstance(raw, dict) and session is not None:
        metadata = getattr(session, "metadata", None)
        if isinstance(metadata, dict):
            raw = metadata.get("last_server_usage")
    if not isinstance(raw, dict):
        return None
    prompt = int(raw.get("prompt_tokens") or 0)
    output = int(raw.get("output_tokens") or 0)
    total = raw.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        total = raw.get("total_tokens")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        total = prompt + output
    return {
        "prompt_tokens": prompt,
        "output_tokens": output,
        "total_tokens": int(total),
        "input_tokens": int(raw.get("input_tokens") or 0),
        "cache_read_tokens": int(raw.get("cache_read_tokens") or 0),
        "cache_write_tokens": int(raw.get("cache_write_tokens") or 0),
        "model": str(raw.get("model") or ""),
        "protocol": str(raw.get("protocol") or ""),
        "captured_at": str(raw.get("captured_at") or ""),
    }


def _last_compaction_at(session, metadata: dict) -> str:
    """最近一次 L2 压缩时间：新格式取最新 compaction checkpoint，旧格式 metadata。"""
    session_dir = getattr(session, "session_dir", None) if session is not None else None
    if session_dir is not None:
        try:
            from core.session.session_format import read_checkpoints

            for ck in reversed(read_checkpoints(session_dir)):
                if ck.get("reason") == "compaction":
                    stamp = str(ck.get("timestamp") or "")
                    if stamp:
                        return stamp
        except Exception:  # noqa: BLE001 —— 读取失败退回旧口径
            pass
    return str(metadata.get("last_compact_at") or "")


def _usage_report(runner, session) -> dict:
    """累计用量：总量（含旧平铺字段）+ main / compact / subagent 三桶。"""
    base: dict[str, Any] = {}
    if runner is not None and callable(getattr(runner, "get_usage", None)):
        base = dict(runner.get_usage() or {})
    elif session is not None and callable(getattr(session, "get_usage", None)):
        base = dict(session.get_usage() or {})

    session_dir = getattr(session, "session_dir", None) if session is not None else None
    sub_usage, _ = _scan_exec(session_dir)
    total = copy.deepcopy(base)
    add_usage(total, sub_usage)

    kinds = base.get("kinds") if isinstance(base.get("kinds"), dict) else {}
    compact = _counters(kinds.get("compact"))
    base_counters = _counters(base)
    report = dict(total)
    report.update({
        "total": _counters(total),
        "main": _subtract(base_counters, compact),
        "compact": compact,
        "subagent": _subtract(_counters(total), base_counters),
        "models": total.get("models") if isinstance(total.get("models"), dict) else {},
    })
    return report


def _scan_exec(session_dir) -> tuple[dict, int]:
    """扫一次 exec_* 目录：子代理累计用量 + 各 stats.message_count 之和。

    ``/context`` 每次轮询都会取报告，子代理多时全量读盘会放大 I/O，
    这里按 session 目录加短 TTL 缓存（子代理完成才变化，5 秒足够）。
    """
    if session_dir is None:
        return {}, 0
    key = str(session_dir)
    now = time.monotonic()
    with _exec_scan_lock:
        cached = _exec_scan_cache.get(key)
    if cached is not None and now - cached[0] < _EXEC_SCAN_TTL:
        return cached[1], cached[2]

    usage = usage_total_for_session_dir(Path(session_dir), base={})
    count = 0
    for exec_dir in sorted(Path(session_dir).glob("exec_*")):
        meta = read_meta(exec_dir) or {}
        metadata = meta.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("exec_id") != exec_dir.name:
            continue  # 旧格式：不解析、按 0 计
        stats = metadata.get("stats")
        if isinstance(stats, dict):
            count += int(stats.get("message_count") or 0)

    with _exec_scan_lock:
        for stale in [k for k, v in _exec_scan_cache.items() if now - v[0] >= _EXEC_SCAN_TTL]:
            del _exec_scan_cache[stale]
        _exec_scan_cache[key] = (now, usage, count)
    return usage, count


def _subagent_message_count(session_dir) -> int:
    """各 exec meta.json 的 stats.message_count 之和（只读 meta，不遍历历史）。"""
    return _scan_exec(session_dir)[1]


def _resolve_model(runner, session, config):
    model = getattr(runner, "model", None) if runner is not None else None
    if model is not None:
        return model
    if config is None or session is None:
        return None
    metadata = getattr(session, "metadata", {})
    ref = metadata.get("model_ref") if isinstance(metadata, dict) else ""
    if not ref:
        try:
            ref = config.role_refs().get("master") or ""
        except Exception:  # noqa: BLE001 —— 模型配置缺失不影响报告
            ref = ""
    try:
        return config.resolve_model(ref) if ref else None
    except Exception:  # noqa: BLE001
        return None


def build_context_report(runner=None, session=None, config=None) -> dict:
    """生成上下文报告（字段见设计 5.7.1）。"""
    if session is None and runner is not None:
        session = getattr(runner, "session", None)
    metadata = getattr(session, "metadata", {}) if session is not None else {}
    if not isinstance(metadata, dict):
        metadata = {}

    model = _resolve_model(runner, session, config)
    max_tokens = int(getattr(model, "max_context_tokens", 0) or 0)
    protocol = getattr(model, "protocol", "") or ""

    last_request = _last_request(runner, session)
    if last_request is not None:
        last_request["ratio"] = (
            round(last_request["total_tokens"] / max_tokens, 4) if max_tokens > 0 else 0.0
        )
        # 模型切换：last_request 保留旧模型值，ratio 已按新窗口计算；
        # 超过 100% 时明确标注「旧值仅参考」，避免误以为当前模型真的超窗。
        current_name = getattr(model, "name", "") or ""
        if (current_name and last_request["model"]
                and last_request["model"] != current_name and last_request["ratio"] > 1.0):
            last_request["model_changed"] = True
            last_request["note"] = "模型已切换，旧值仅参考"

    usage = _usage_report(runner, session)
    usage["cache_hit_ratio"] = cache_hit_ratio(usage, protocol)

    consumed = last_request["total_tokens"] if last_request is not None else 0
    budget = compute_budget(
        consumed,
        max_tokens,
        getattr(model, "max_output_tokens", 0) if model is not None else 0,
    )
    thresholds = {
        "max_context_tokens": max_tokens,
        "effective_context_tokens": budget.effective_window,
        "output_reserve_tokens": budget.output_reserve,
        "warn_threshold_tokens": budget.warn_line,
        "compact_threshold_tokens": budget.compact_line,
        "blocking_threshold_tokens": budget.block_line,
        "soft_context_tokens": budget.compact_line,
        "hard_context_tokens": max_tokens,
        "remaining_tokens": budget.remaining,
    }

    messages = []
    if session is not None and callable(getattr(session, "get_valid_messages", None)):
        messages = session.get_valid_messages() or []
    main_message_count = len(messages)
    subagent_message_count = _subagent_message_count(getattr(session, "session_dir", None))

    compacted_at = _last_compaction_at(session, metadata)
    captured_at = last_request["captured_at"] if last_request is not None else ""
    return {
        "last_request": last_request,
        "usage": usage,
        "thresholds": thresholds,
        "session": {
            "message_count": main_message_count + subagent_message_count,
            "main_message_count": main_message_count,
            "subagent_message_count": subagent_message_count,
            # 按真实用户输入计：messages[0] 是 block 数组（baseline + 正文），也算一轮
            "user_turn_count": sum(1 for m in messages if is_real_user_input(m)),
            "created_at": str(metadata.get("created_at") or ""),
            "updated_at": str(metadata.get("updated_at") or ""),
        },
        "stale": bool(captured_at and compacted_at and compacted_at > captured_at),
        "compacted_at": compacted_at,
    }
