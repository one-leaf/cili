"""时间与长回合检查点注入：按本轮 API 调用次数追加。

每次 ``agent/pre-step`` 对交互式 master（非 cron）计数一次：第 1 次注入一条
仅含时间读数的 user ``<system-reminder>``（时间锚），之后每 N 次（默认 50，
``SystemConfig.turn_checkpoint_every_steps``）注入一条合并消息：时间读数 +
精简 todo 清单 + 条件式对账建议。检查点消息仍带 ``_meta.time_context``，
与时间读数共用同一套过滤。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime

from core.cron.runtime import is_cron_run
from core.kernel import PRE_STEP_TIME_CONTEXT, HookBus
from core.kernel.turn_context import as_turn_context
from core.session.session import is_message_in_context, is_real_user_input
from core.time_utils import parse_ts
from core.todo_store import read_todos

logger = logging.getLogger(__name__)

STATE_KEY = "time_context"
DEFAULT_CHECKPOINT_EVERY_STEPS = 50

NO_TODO_LINE = (
    "No todo list. If this task has several sub-goals, list them with todo_write (one item each)."
)
STAGNANT_LINE = (
    "The current item has not changed for two checkpoints. "
    "Reassess the approach or split the item - do not keep making the same attempt."
)
ADVICE_LINES = (
    "If the current item has produced no new evidence (file/test/output change) since the last\n"
    "checkpoint: reassess the approach.",
    "If you are working on something the user did not ask for, stop and ask first.",
    "When the current item is done: mark it completed with todo_write, then start the next one.",
)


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


def _checkpoint_every_steps(runner) -> int:
    config = getattr(runner, "config", None)
    system = getattr(config, "system", None)
    raw = getattr(system, "turn_checkpoint_every_steps", DEFAULT_CHECKPOINT_EVERY_STEPS)
    return max(0, _as_int(raw, DEFAULT_CHECKPOINT_EVERY_STEPS))


def _load_state(metadata: dict) -> dict:
    raw = metadata.get(STATE_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def _fresh_checkpoint(turn_id: str) -> dict:
    return {
        "turn_id": turn_id,
        "last_step": 0,
        "last_todo_sig": None,
        "stagnant_count": 0,
    }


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


def _read_todos_safe(runner, session) -> list[dict] | None:
    """读当前会话 todo 清单；读不到（无会话 id / 异常）返回 None。"""
    session_id = str(getattr(session, "session_id", "") or "")
    if not session_id:
        return None
    try:
        todos = read_todos(session_id, str(getattr(runner, "workspace_uuid", "") or ""))
    except Exception:  # noqa: BLE001 —— 读清单失败只影响检查点展示
        logger.debug("[time_context] 读取 todo 清单失败", exc_info=True)
        return None
    if not isinstance(todos, list):
        return None
    return [t for t in todos if isinstance(t, dict)]


def _todo_sig(todos: list[dict] | None) -> str:
    if not todos:
        return ""
    return "\n".join(
        f"{t.get('status', '')}:{t.get('content', '')}" for t in todos
    )


def _todo_summary_line(todos: list[dict]) -> str:
    total = len(todos)
    done = sum(1 for t in todos if t.get("status") == "completed")
    parts = [f"Todo: {done}/{total} completed"]
    current = next(
        ((i, t) for i, t in enumerate(todos, 1) if t.get("status") == "in_progress"),
        None,
    )
    if current is not None:
        idx, item = current
        parts.append(f"current: {item.get('content', '')} (#{idx})")
    nxt = next(
        ((i, t) for i, t in enumerate(todos, 1) if t.get("status") == "pending"),
        None,
    )
    if nxt is not None:
        idx, item = nxt
        parts.append(f"next: {item.get('content', '')} (#{idx})")
    return "; ".join(parts) + "."


def _build_checkpoint(step: int, todos: list[dict] | None, stagnant: int) -> str:
    head = f"Checkpoint - {step} API calls in this turn."
    if todos is None:
        return "\n".join([head, *ADVICE_LINES])
    if not todos:
        return "\n".join([head, NO_TODO_LINE])
    summary = f"{head} {_todo_summary_line(todos)}"
    lines = [summary]
    if stagnant >= 2:
        lines.append(STAGNANT_LINE)
    lines.extend(ADVICE_LINES)
    return "\n".join(lines)


def inject(host) -> None:
    """按本轮 API 调用步数判定是否注入时间读数 / 检查点。"""
    runner = as_turn_context(host)
    session = getattr(runner, "session", None)
    if session is None:
        return
    if runner.role != "master" or runner.mode != "interactive":
        return
    if is_cron_run(session):
        return
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return

    now = float(_now())
    turn_id = str(getattr(runner, "current_turn_id", "") or "")
    state = _load_state(metadata)
    turn_changed = False
    if not state:
        state = {
            "turn_id": turn_id,
            "turn": 1,
            "step": 0,
            "last_injection_at": None,
            "last_turn_injection_at": None,
        }
        turn_changed = True
    elif turn_id and state.get("turn_id") != turn_id:
        state["turn_id"] = turn_id
        state["turn"] = _as_int(state.get("turn"), 1) + 1
        state["step"] = 0
        state["last_turn_injection_at"] = None
        turn_changed = True
    checkpoint = state.get("checkpoint")
    if turn_changed or not isinstance(checkpoint, dict):
        checkpoint = _fresh_checkpoint(turn_id)
    else:
        checkpoint = dict(checkpoint)
    state["checkpoint"] = checkpoint
    state["step"] = _as_int(state.get("step"), 0) + 1
    metadata[STATE_KEY] = state

    turn = _as_int(state.get("turn"), 1)
    step = state["step"]

    if step == 1:
        messages = getattr(runner, "messages", None) or []
        boundary = _turn_boundary_index(messages)
        previous = _last_visible_time(messages, boundary)
        text = render_text(turn, step, now, previous, "model-visible message")
        _emit(runner, text)
        state["last_injection_at"] = now
        state["last_turn_injection_at"] = now
        metadata[STATE_KEY] = state
        return

    every = _checkpoint_every_steps(runner)
    last_step = _as_int(checkpoint.get("last_step"), 0)
    if every <= 0 or step - last_step < every:
        return

    todos = _read_todos_safe(runner, session)
    sig = _todo_sig(todos)
    last_sig = checkpoint.get("last_todo_sig")
    if sig and last_sig is not None and sig == last_sig:
        stagnant = _as_int(checkpoint.get("stagnant_count"), 0) + 1
    else:
        stagnant = 0
    checkpoint["last_step"] = step
    checkpoint["last_todo_sig"] = sig
    checkpoint["stagnant_count"] = stagnant

    previous = _as_float(state.get("last_turn_injection_at"))
    time_text = render_text(turn, step, now, previous, "step context")
    text = time_text + "\n" + _build_checkpoint(step, todos, stagnant)
    _emit(runner, text)
    state["last_injection_at"] = now
    state["last_turn_injection_at"] = now
    metadata[STATE_KEY] = state


def _emit(runner, text: str) -> None:
    runner.add_message(
        "user",
        [{"type": "text", "text": f"<system-reminder>\n{text}\n</system-reminder>"}],
        meta={"time_context": True},
    )


def register(bus: HookBus) -> None:
    """注册到 ``agent/pre-step``（通知 / 排队消息之后）。"""

    def on_pre_step(state, **kw):
        inject(state)

    bus.on("agent/pre-step", on_pre_step, priority=PRE_STEP_TIME_CONTEXT)
