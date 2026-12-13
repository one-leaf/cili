"""回合后钩子：记忆提取、git 自动提交与自动标题（均后台线程，不阻塞）。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅类型标注，避免运行期循环导入
    from core.session.session_runner import SessionRunner

logger = logging.getLogger(__name__)

# 最多 3 轮用户输入内尝试生成标题：超过后无论成功与否都不再调用，
# 避免「标题模型一直失败 → 每回合都重试」的成本失控，也避免长会话里
# 标题跟着细节漂移。
_TITLE_MAX_USER_MESSAGES = 3


def schedule_after_turn_hooks(runner: SessionRunner) -> None:
    """回合后的收尾钩子：记忆提取 + git 自动提交 + 自动标题（均后台线程）。"""
    _schedule_memory_extraction(runner)
    _schedule_git_commit(runner)
    _schedule_title_generation(runner)


def _schedule_memory_extraction(runner: SessionRunner) -> None:
    """v3 记忆：回合结束后后台提取（不阻塞；失败只记日志）。"""
    try:
        sm = getattr(runner, "session", None)
        if sm is None:
            return
        from core.memory.memory_service import (
            ensure_summary,
            memory_enabled,
            schedule_extraction,
        )
        if memory_enabled(runner.workspace_uuid or ""):
            schedule_extraction(
                runner.workspace_uuid or "",
                runner.current_session_id or "",
                list(sm.messages),
            )
            ensure_summary(runner.workspace_uuid or "")
    except Exception:
        logger.exception("Failed to schedule memory extraction")


def _schedule_git_commit(runner: SessionRunner) -> None:
    """Git 版本管理：回合结束后自动提交并同步远程（后台线程，不阻塞）。"""
    try:
        from core.workspace.workspaces import get_workspace_meta
        workspace_cfg = get_workspace_meta(runner.workspace_uuid or "")
        if not workspace_cfg.get("git_enabled", False):
            return
        import threading

        from core.session.session import recent_user_texts
        from core.workspace.workspace_git import auto_commit_workspace
        # 提交信息用本回合用户原话：可回溯、零成本，不调用模型
        texts = recent_user_texts(
            getattr(getattr(runner, "session", None), "messages", []) or [],
            limit=1,
            max_chars=200,
        )
        user_text = texts[-1] if texts else ""
        threading.Thread(
            target=auto_commit_workspace,
            args=(runner.workspace_uuid, runner.current_session_id or ""),
            kwargs={"sync_remote": True, "user_text": user_text},
            daemon=True,
        ).start()
    except Exception:
        logger.exception("Failed to schedule git auto-commit")


def _schedule_title_generation(runner: SessionRunner) -> None:
    """回合结束后后台生成自动标题（不阻塞；失败只记日志）。

    触发条件（全部满足）：
    1. ``role == "master"``——worker/lite/工作流会话没有侧栏条目；
    2. 会话仍是 ``derived`` 或 ``auto`` 级标题（用户手打过名字就让位）；
    3. 真实用户输入不超过 3 条（封顶尝试次数，压缩不重置）；
    4. 消息数比上次生成时多（避免同一内容重复调用）。
    """
    try:
        if getattr(runner, "role", "master") != "master":
            return
        sm = getattr(runner, "session", None)
        if sm is None:
            return
        from core.session.session import can_auto_title, is_real_user_input

        if not can_auto_title(sm.metadata):
            return
        messages = list(sm.messages or [])
        # 累计口径：压缩失效的老发言也算，否则每压缩一次封顶就被重置
        user_turns = sum(
            1 for m in messages
            if is_real_user_input(m, include_out_of_context=True)
        )
        if user_turns > _TITLE_MAX_USER_MESSAGES:
            return
        if sm.metadata.get("title_msg_count") == len(messages):
            return

        import threading

        threading.Thread(
            target=_generate_and_apply_title,
            args=(runner,),
            daemon=True,
        ).start()
    except Exception:
        logger.exception("Failed to schedule session title generation")


def _generate_and_apply_title(runner: SessionRunner) -> None:
    """后台线程：生成标题并写回会话；标题未变时不广播。"""
    try:
        from core.session.session import (
            TITLE_SOURCE_AUTO,
            TITLE_SOURCE_DERIVED,
            can_auto_title,
            title_source,
        )

        sm = getattr(runner, "session", None)
        if sm is None:
            return
        # 线程启动到真正执行之间用户可能已手动改名，再判一次
        if not can_auto_title(sm.metadata):
            return

        from core.session.session_title import generate_title

        # derived 级的名字（占位名）不是真标题，不能拿去做稳定性对照
        current = "" if title_source(sm.metadata) == TITLE_SOURCE_DERIVED else sm.name
        # 先存快照：title_msg_count 表示「这些消息已经被标题覆盖过了」。
        # 若用写回时的 len()，生成期间新进来的消息会被误标为已处理，
        # 导致它们永远没有参与标题生成的机会。
        message_count = len(sm.messages or [])
        title = generate_title(runner, current_title=current)
        if not title:
            return

        # 生成期间用户可能已手动改名，或下一回合已经开始写会话：两种情况都不该
        # 让后台线程再动 self.name / metadata（后者会与主回合的落盘竞争）。
        if not can_auto_title(sm.metadata):
            return
        is_running = getattr(runner, "is_running", None)
        if callable(is_running) and is_running():
            logger.debug("[title] 新回合已开始，放弃写回")
            return

        # runner 若已被 LRU 淘汰，磁盘上的会话可能已由新 runner 重新加载并写入了
        # 新消息；此时用手里这份旧 SessionStore 落盘会把新消息从 index.json
        # 的提交视图里抹掉。宁可不写标题。
        from core.session.session import session_key
        from core.session.session_registry import registry

        sid = runner.current_session_id or sm.session_id or ""
        if registry.get(session_key(runner.workspace_uuid or "", sid)) is not runner:
            logger.debug("[title] runner 已不在注册表中，放弃写回")
            return

        renamed = title != sm.name
        if renamed:
            sm.rename(title)
        sm.metadata["title_source"] = TITLE_SOURCE_AUTO
        sm.metadata["title_msg_count"] = message_count
        # 先落盘再广播：前端收到 renamed 会立刻重拉列表，而非运行中的会话
        # 是纯读 meta.json 的——顺序反了会读到旧名字（与 rename_session 路由一致）。
        sm.save(force=True)
        if renamed:
            from core.session.session_events import publish_session_changed

            publish_session_changed(runner.workspace_uuid or "", sid, "renamed")
    except Exception:
        logger.exception("Failed to generate session title")
