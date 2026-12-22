"""时间上下文注入：按会话最小间隔追加中性时间读数。

每次 ``agent/pre-step`` 在符合间隔条件时，向会话追加一条 user 角色的
``<system-reminder>`` 消息（持久保留在历史里直到压缩），包含当前时间、
回合号 / 步号与距上一条模型可见消息（或本回合上次读数）的经过时间。
读数只陈述事实，不给行动指令。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime

from core.kernel import PRE_STEP_TIME_CONTEXT, HookBus
from core.kernel.turn_context import as_turn_context
from core.session.session import is_message_in_context, is_real_user_input
from core.time_utils import parse_ts

logger = logging.getLogger(__name__)

STATE_KEY = "time_context"
DEFAULT_INTERVAL_SECONDS = 600


def _now() -> float:
    """当前 Unix 时间戳（秒）；测试可替换。"""
    return time.time()


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def format_duration(seconds: float) -> str:
    """把秒数格式化为紧凑英文时长：Xd Xh Xm Xs（整秒，秒始终显示）。"""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def format_timestamp(now: float) -> str:
    """本地 ISO 形式时间戳 + 数字偏移：YYYY-MM-DDTHH:MM:SS±HH:MM。"""
    local = datetime.fromtimestamp(now).astimezone()
    text = local.strftime("%Y-%m-%dT%H:%M:%S%z")
    if len(text) >= 5:
        text = text[:-2] + ":" + text[-2:]
    return text


def _interval_seconds(runner) -> int:
    config = getattr(runner, "config", None)
    system = getattr(config, "system", None)
    raw = getattr(system, "time_context_interval_seconds", DEFAULT_INTERVAL_SECONDS)
    return max(0, _as_int(raw, DEFAULT_INTERVAL_SECONDS))


def _load_state(metadata: dict) -> dict:
    raw = metadata.get(STATE_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def _turn_boundary_index(messages: list[dict]) -> int | None:
    """本回合边界：最后一条真实 user 消息或 pinned 任务消息的下标。"""
    boundary = None
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        if not is_message_in_context(msg):
            continue
        meta = msg.get("_meta") or {}
        if is_real_user_input(msg) or meta.get("pinned"):
            boundary = i
    return boundary


def _created_epoch(msg: dict) -> float | None:
    meta = msg.get("_meta") or {}
    created = meta.get("created_at")
    if not created:
        return None
    dt = parse_ts(created)
    if dt is None:
        return None
    try:
        return dt.timestamp()
    except (OSError, ValueError, OverflowError):
        return None


def _last_visible_time(messages: list[dict], boundary: int | None) -> float | None:
    """边界之前最后一条模型可见消息（user / assistant）的时间。"""
    end = boundary if boundary is not None else len(messages)
    for msg in reversed(messages[:end]):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") not in ("user", "assistant"):
            continue
        if not is_message_in_context(msg):
            continue
        return _created_epoch(msg)
    return None


def render_text(
    turn: int,
    step: int,
    now: float,
    previous: float | None,
    baseline: str,
) -> str:
    elapsed = "unavailable" if previous is None else format_duration(now - previous)
    return (
        f"Time sampled while preparing turn {turn}, step {step}: {format_timestamp(now)}\n"
        f"Elapsed since the preceding {baseline}: {elapsed}."
    )


def inject(host) -> None:
    """按间隔判定是否注入一条时间读数。"""
    runner = as_turn_context(host)
    session = getattr(runner, "session", None)
    if session is None:
        return
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return

    now = float(_now())
    turn_id = str(getattr(runner, "current_turn_id", "") or "")
    state = _load_state(metadata)
    if not state:
        state = {
            "turn_id": turn_id,
            "turn": 1,
            "step": 0,
            "last_injection_at": None,
            "last_turn_injection_at": None,
        }
    elif turn_id and state.get("turn_id") != turn_id:
        state["turn_id"] = turn_id
        state["turn"] = _as_int(state.get("turn"), 1) + 1
        state["step"] = 0
        state["last_turn_injection_at"] = None
    state["step"] = _as_int(state.get("step"), 0) + 1
    metadata[STATE_KEY] = state

    interval = _interval_seconds(runner)
    last = _as_float(state.get("last_injection_at"))
    if interval > 0 and last is not None and now >= last and now - last < interval:
        return

    turn = _as_int(state.get("turn"), 1)
    step = state["step"]
    if step == 1:
        messages = getattr(runner, "messages", None) or []
        boundary = _turn_boundary_index(messages)
        previous = _last_visible_time(messages, boundary)
        baseline = "model-visible message"
    else:
        previous = _as_float(state.get("last_turn_injection_at"))
        baseline = "step context"

    text = render_text(turn, step, now, previous, baseline)
    runner.add_message(
        "user",
        [{"type": "text", "text": f"<system-reminder>\n{text}\n</system-reminder>"}],
        meta={"time_context": True},
    )
    state["last_injection_at"] = now
    state["last_turn_injection_at"] = now
    metadata[STATE_KEY] = state


def register(bus: HookBus) -> None:
    """注册到 ``agent/pre-step``（通知 / 排队消息之后）。"""

    def on_pre_step(state, **kw):
        inject(state)

    bus.on("agent/pre-step", on_pre_step, priority=PRE_STEP_TIME_CONTEXT)
