"""配置化 prompt 构建：system prompt 块拼装 + user 层注入。

角色 JSON 的 ``system_prompt.blocks`` 声明系统提示词由哪些块拼装（按顺序）：
- ``text``：固定文案（block.content，原模板常量迁入 JSON）
- ``tools``：从实际加载的工具实例生成工具列表段
- ``skills``：从角色可见技能生成技能列表段
- ``context``：动态环境上下文（日期/workspace/内存等），session 内缓存
- ``interface_hint``：接口专属散文（仅在 block.interface == 当前驱动接口时注入）
- ``interface_caps``：接口能力段（Response Surface），由 core.interface_profile
  的能力档案按当前驱动接口生成；未声明接口时不注入

``dynamic_boundary`` 块标记静态区与动态区的分界：
- 分界之前的内容 scope='global'，跨用户共享（Anthropic 服务端缓存）
- 分界之后的内容 session 特定，不 global 缓存

``user_layers`` 声明需要注入的 user 消息层：
- ``project_instructions``：每次从磁盘重读项目指令（agent.md/CLAUDE.md），不持久化
- ``task`` / ``runtime``：autonomous 运行时写入历史（pinned 任务消息、预算/检查/
  超时提示），由 Agent 按 role_cfg 布尔开关处理，不在生成器表内

注入层（项目指令等）与消息历史在首条 user 消息里落盘；连续同角色消息由
LLM 适配层合并，保证角色交替（满足 OpenAI/Bedrock 约束）。
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)

# ─── system prompt 动态边界标记 ──────────────────────────────────────

DYNAMIC_BOUNDARY = "__CILI_DYNAMIC_BOUNDARY__"


# ─── system prompt 块生成器 ──────────────────────────────────────────


def _gen_text(block: dict, runner) -> str:
    """text 块：直接返回固定文案。content 为字符串或字符串数组（按行拼装）。"""
    content = block.get("content", "")
    if isinstance(content, list):
        return "\n".join(content)
    return content


def _gen_tools(block: dict, runner) -> str:
    """tools 块：从 runner 的 active tools 生成工具列表段，附延迟工具摘要。"""
    # 延迟导入：避免与 core.prompt.prompt_sections 的循环依赖
    from .prompt_sections import _build_deferred_tools_section, _build_tools_section
    ctx = as_turn_context(runner)
    active = ctx.active_tools or runner.tools
    section = _build_tools_section(active)
    deferred = ctx.deferred_tools or []
    if deferred:
        section += "\n\n" + _build_deferred_tools_section(deferred)
    return section


def _gen_skills(block: dict, runner) -> str:
    """skills 块：从角色可见技能生成技能列表段。

    技能除按角色过滤外还按接口过滤（frontmatter ``interfaces``）：接口取
    当前回合解析出的能力档案名（未声明 → None，接口限定技能不可见）。
    """
    # 延迟导入：避免与 core.prompt.prompt_sections 的循环依赖
    from core.interface_profile import resolve_profile
    from core.skills_catalog import workspace_skills_fingerprint

    from .prompt_sections import _build_skills_section
    profile = resolve_profile(runner)
    profile_name = profile.name if profile else None
    workspace_uuid = getattr(runner, "workspace_uuid", "")
    # interactive 每轮重建 system prompt；skills 段要扫目录并解析 skill.md。
    # 缓存 key 带上工作区技能指纹：安装/删除/编辑工作区技能后指纹变化，
    # 下一回合自动重建，不需要重启或显式清缓存。
    ctx = as_turn_context(runner)
    cache = ctx.prompt_section_cache
    if not cache:
        # 回写：宿主尚未初始化缓存时避免每个块各建一份、彼此不共享。
        cache = {}
        ctx.prompt_section_cache = cache
    fingerprint = workspace_skills_fingerprint(workspace_uuid)
    key = f"skills:{runner.role}:{profile_name}:{fingerprint}"
    if key not in cache:
        cache[key] = _build_skills_section(runner.role, profile_name, workspace_uuid)
    return cache[key]


def _gen_interface_hint(block: dict, runner) -> str:
    """interface_hint 块：仅当驱动接口与块声明的 ``interface`` 匹配时注入。

    与 ``build_approved_commands_section``（无批准时返回 ""）是同一模式——不适用
    就返回空串，由 ``build_system_prompt`` 跳过。用于给接口专属工具配使用说明
    （如 QQ 的 send_user_file），避免在 Web 回合里向模型描述一个它没有的工具。

    interactive 模式的 system prompt 每轮重建（``loop.py`` 在 run_interactive
    内调用 ``build_system_prompt``），所以接口切换后立刻生效。
    """
    want = block.get("interface")
    if want != as_turn_context(runner).turn_interface:
        return ""
    return _gen_text(block, runner)


def _gen_interface_caps(block: dict, runner) -> str:
    """interface_caps 块：按当前驱动接口的能力档案生成渲染面说明段。

    与 ``interface_hint``（接口专属散文）互补：本块输出的是
    ``core/interface_profile`` 从传输层常量生成的**事实**（渲染面、消息上限、
    文件交付方式）。驱动接口未声明（None）时不注入——宁缺勿猜，避免用错误的
    默认值掩盖「接口层忘了设置」。
    """
    # 延迟导入：interface_profile 只依赖 stdlib，但保持与其他生成器一致的导入姿势
    from core.interface_profile import render_capability_section, resolve_profile
    profile = resolve_profile(runner)
    if profile is None:
        logger.debug("[prompt_builder] 驱动接口未声明，跳过 interface_caps 段")
        return ""
    return render_capability_section(profile)


def _env_context_cache_key() -> str:
    """环境段缓存 key：会话内冻结（日期取会话开始日，不随天变化）。"""
    return "env_context"


def _session_start_date(runner) -> str:
    """会话开始日期（YYYY-MM-DD）；无会话/无时间时由环境段回退当天。"""
    metadata = getattr(getattr(runner, "session", None), "metadata", None)
    if isinstance(metadata, dict):
        return str(metadata.get("created_at") or "")[:10]
    return ""


def _gen_context(block: dict, runner) -> str:
    """context 块：动态环境上下文（session 内缓存，会话开始日期冻结）。

    从宿主的 prompt_section_cache 读取缓存；未命中则计算并写入。
    工具集变化时由 runner 清掉；日期跨天不变（设计 5.10.12）。
    """
    ctx = as_turn_context(runner)
    cache = ctx.prompt_section_cache
    if not cache:
        # 回写：宿主尚未初始化缓存时避免每个块各建一份、彼此不共享。
        cache = {}
        ctx.prompt_section_cache = cache

    key = _env_context_cache_key()
    if key not in cache:
        from .prompt_sections import build_environment_context
        eligible = ctx.eligible_tools
        tools = runner.tools if eligible is None else eligible
        tool_names = [t.name for t in tools]
        cache[key] = build_environment_context(
            runner.workspace_uuid, runner.cwd, tools=tool_names,
            session_date=_session_start_date(runner),
        )
    return cache[key]


def _gen_memory(block: dict, runner) -> str:
    """memory 块：检索指令 + 基础摘要 + 本机详细摘要。

    渲染结果由 ``prompt_sections._MEMORY_RENDER_CACHE`` 按文件 stat 签名缓存。
    """
    from .prompt_sections import build_memory_section
    active = as_turn_context(runner).active_tools or runner.tools
    tool_names = [t.name for t in active]
    return build_memory_section(runner.workspace_uuid or "", tool_names)


def _gen_rules(block: dict, runner) -> str:
    """rules 块：汇总本回合可用工具（eligible = active + deferred）的 prompt_guidelines。

    规则跟着工具实现走：被接口/模型门控隐藏的工具规则不出现；延迟工具虽然
    schema 未加载，但行为规则仍常驻 prompt，避免延迟后规则消失。
    """
    eligible = as_turn_context(runner).eligible_tools
    tools = getattr(runner, "tools", []) if eligible is None else eligible
    seen: set[str] = set()
    rules: list[str] = []
    for tool in tools:
        for rule in getattr(tool, "prompt_guidelines", ()) or ():
            text = str(rule).strip()
            if text and text not in seen:
                seen.add(text)
                rules.append(text)
    if not rules:
        return ""
    return "## Tool Rules\n\n" + "\n".join(f"- {r}" for r in rules)


SYSTEM_BLOCK_GENERATORS: dict[str, Callable[[dict, Any], str]] = {
    "text": _gen_text,
    "tools": _gen_tools,
    "rules": _gen_rules,
    "skills": _gen_skills,
    "context": _gen_context,
    "memory": _gen_memory,
    "interface_hint": _gen_interface_hint,
    "interface_caps": _gen_interface_caps,
}


# 青少年模式 system block（§3.7）：行为约束 + 内容引导，全角色生效。
# 工具描述不改（避免污染缓存与既有提示词测试），限制信息集中在此块。
TEEN_MODE_PROMPT_BLOCK = """## Restricted Mode (Teen Mode)
This environment is running in a restricted mode for a minor user.
- Session deletion, message revert, and workspace deletion are disabled.
- Writing or deleting outside the workspace, and external MCP tools, require parent authorization.
- Do not attempt to bypass these restrictions, and do not suggest ways to bypass them.
  If an action is refused, state the reason briefly and offer an alternative.
- Do not produce content unsuitable for minors. If the user raises self-harm, violence,
  or illegal topics, respond with care and point to trusted adults or professional help.
- The user's guardian can review this conversation."""


def _gen_teen_mode(block: dict, runner) -> str:
    """teen_mode 块：模式开启且策略允许时返回约束文本，否则空（不占位）。"""
    from core.teen.teen_mode import get_teen_mode

    tm = get_teen_mode()
    if not tm.is_enabled() or not tm.policy().get("prompt_block"):
        return ""
    return TEEN_MODE_PROMPT_BLOCK


SYSTEM_BLOCK_GENERATORS["teen_mode"] = _gen_teen_mode


def _iter_blocks(runner):
    """角色声明 blocks + 全角色 teen_mode 块。"""
    blocks = list(runner.role_cfg.system_prompt.get("blocks", []))
    # 青少年模式块全角色注入（不依赖 role JSON；关闭时生成器返回空自动跳过）
    blocks.append({"type": "teen_mode"})
    return blocks


def build_static_prompt(runner) -> list[str]:
    """只拼静态 system 块：text / tools / rules / skills / interface_hint / teen_mode。

    context（环境）与 memory / interface_caps 不在此返回：环境进中途 system 消息，
    记忆/接口能力走首条 user 的 reminder，由 ``core.prompt.dynamic_context`` 写入历史。
    """
    parts: list[str] = []
    for block in _iter_blocks(runner):
        if not block.get("enabled", True):
            continue
        block_type = block.get("type")
        if block_type in ("dynamic_boundary", "context", "memory", "interface_caps"):
            continue
        gen = SYSTEM_BLOCK_GENERATORS.get(block_type)
        if gen is None:
            continue
        content = gen(block, runner)
        if content and str(content).strip():
            parts.append(str(content).strip())
    return parts


def build_dynamic_prompt(runner) -> list[str]:
    """只拼动态 system 段（当前只有环境 context）。"""
    parts: list[str] = []
    for block in _iter_blocks(runner):
        if not block.get("enabled", True):
            continue
        if block.get("type") != "context":
            continue
        content = _gen_context(block, runner)
        if content and str(content).strip():
            parts.append(str(content).strip())
    return parts


def build_system_prompt(runner) -> list[str]:
    """按角色配置的 blocks 顺序拼装 system prompt，返回字符串列表。

    列表元素按 DYNAMIC_BOUNDARY 分割：
    - boundary 之前：静态区（跨用户共享，scope='global'）
    - boundary 之后：动态区（session 特定，不 global 缓存）

    adapter 层（anthropic.py）负责按 boundary 切分并设置 cache_control。
    """
    static_parts: list[str] = []
    dynamic_parts: list[str] = []
    past_boundary = False

    blocks = list(runner.role_cfg.system_prompt.get("blocks", []))
    # 青少年模式块全角色注入（不依赖 role JSON；关闭时生成器返回空自动跳过）
    blocks.append({"type": "teen_mode"})
    for block in blocks:
        if not block.get("enabled", True):
            continue

        block_type = block.get("type")

        # 动态边界标记：切换分区
        if block_type == "dynamic_boundary":
            past_boundary = True
            continue

        gen = SYSTEM_BLOCK_GENERATORS.get(block_type)
        if gen is None:
            continue
        content = gen(block, runner)
        if not content:
            continue
        content = str(content).strip()
        if not content:
            continue

        if past_boundary:
            dynamic_parts.append(content)
        else:
            static_parts.append(content)

    result = static_parts
    if dynamic_parts:
        result = result + [DYNAMIC_BOUNDARY] + dynamic_parts

    return result


# ─── user 层注入生成器（返回 "user" 消息 dict 或 None）───────────────


def _gen_project_instructions(runner) -> dict | None:
    """项目指令层：从磁盘重读项目指令文件。"""
    from core.project_instructions import build_instructions_message
    return build_instructions_message(runner.cwd)


def _gen_workflow_panel(runner) -> dict | None:
    """workflow_panel 层：工作流维护会话每轮注入当前工作流定义（不落盘）。"""
    session = getattr(runner, "session", None)
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    panel = metadata.get("workflow_panel")
    if not isinstance(panel, dict):
        return None
    workflow_id = str(panel.get("workflow_id") or "")
    if not workflow_id:
        return {
            "role": "user",
            "content": "## 当前工作流（工作流面板）\n当前会话没有绑定工作流（旧数据）。"
                       "请提示用户在侧栏重新新建工作流，不要尝试创建。"
                       "禁止用 write/edit/bash 直接写 `.cili/workflows/` 下的文件："
                       "绕过工具不会同步面板，界面也不会刷新。",
        }
    try:
        from core.workflows import store
        workflow = store.load_workflow(runner.workspace_uuid, workflow_id, warn=False)
        state = store.load_state(runner.workspace_uuid, workflow_id)
    except Exception:
        return None
    if workflow is None:
        return {
            "role": "user",
            "content": "## 当前工作流（工作流面板）\n工作流已不存在。"
                       "请提示用户在侧栏重新新建工作流，不要尝试创建。",
        }

    lines = [
        "## 当前工作流（工作流面板）",
        f"工作流 id：{workflow.id}",
        f"名称：{workflow.name}",
        f"描述：{workflow.description or '（无）'}",
        "运行输入项（运行前需用户填写）：",
    ]
    from core.workflows.model import input_fields
    fields = input_fields(workflow.inputs)
    if fields:
        for field in fields:
            suffix = "，必填" if field["required"] else "，可选"
            hint = f"：{field['description']}" if field["description"] else ""
            lines.append(f"- {field['label']}（{field['key']}{suffix}）{hint}")
    else:
        lines.append("- （无）")
    lines.append("步骤（序号 / 名称 / 执行器 / 来源 / 输出键 / 状态 / 要求摘要）：")
    if not workflow.steps:
        lines.append("（空草稿：还没有步骤）")
        lines.append("请根据用户描述，用 `workflow.update` 设置 name、description 与 steps；"
                     "名称要概括目标，不要调用 create（已移除）。")
    by_id = {step.id: i + 1 for i, step in enumerate(workflow.steps)}
    from core.workflows import script_runtime as rt
    for index, step in enumerate(workflow.steps, 1):
        sources = "、".join(f"{by_id.get(s, '?')}" for s in step.sources) or "无"
        requirement = step.requirement.replace("\n", " ")[:120]
        extra = ""
        if step.executor == "script":
            status_info = rt.summarize_stats(runner.workspace_uuid, workflow, step)
            extra = (f" ｜ 脚本状态：{status_info.get('status', 'unregistered')}"
                     f"（{step.id}）")
        outputs = "、".join(step.outputs) or "无"
        lines.append(
            f"{index}. {step.name} ｜ 执行器：{step.executor} ｜ 来源：{sources}"
            f" ｜ 输出键：{outputs} ｜ 超时：{step.timeout_seconds}s"
            f"{extra} ｜ {requirement}")
    status = state.status
    if status == "running":
        total = len(workflow.steps)
        lines.append(f"运行状态：运行中 {state.current_index}/{total}")
    else:
        lines.append(f"运行状态：{status}")
        if state.outcome:
            lines.append(f"最近结果：{state.outcome}")
    lines.append("")
    lines.append("修改要求：只改用户指定的部分，其余保持原样；修改后简述变更。")
    lines.append("修改一律用 `workflow` 工具；禁止用 write/edit/bash 直接写 `.cili/workflows/` "
                 "下的文件（包括步骤脚本；不会同步面板与界面）。")
    lines.append("脚本步骤编写流程：`workflow.update` 新建 script 步骤会自动生成 blocked/TODO 骨架；"
                 "用 read 查看 `.cili/workflows/{id}/steps/{step_id}/script.py`，"
                 "再用 `workflow.update_script(step=…, content=…)` 整文件写入（语法错误会被拒绝）；"
                 "然后 `workflow.register`（可传 step 只注册单步），再 `workflow.run_step` / "
                 "`workflow.run` 冒烟。脚本或步骤定义改动后必须重新 register；"
                 "连续失败或 manual mark_stale 会进入 stale，同样需修复后重新 register。"
                 "脚本在本机以用户权限直接运行、无沙箱隔离。")
    lines.append("脚本契约：stdin 读取 JSON 上下文（workflow/step/workspace/inputs/upstream），"
                 "环境变量含 CILI_RUN_DIR 与 CILI_ARTIFACTS_DIR；把扁平 result.json 写到 "
                 "CILI_RUN_DIR（status=done/blocked、summary、声明输出键、artifacts、"
                 "blocked_reason）；大产物写入 CILI_ARTIFACTS_DIR 并在 artifacts 填工作区相对 "
                 "POSIX 路径；不得把密码/敏感输入写入日志、结果或产物。"
                 "详细说明见 core/templates/workflows/guide.md。")
    lines.append("修改输入项：调用 `workflow.update_inputs`，input_schema 传完整 JSON Schema"
                 "（type=object，properties + required；字段类型与格式见工具说明）。"
                 "账号密码/口令/令牌/密钥类输入项必须声明 format: \"password\" 或 \"secret\""
                 "（同工作流存在 password 字段时账号类字段会自动成对保护；敏感字段不能设 default、"
                 "值至少 4 字符；仅 Web 运行表单收集，真实值只存 runtime secrets.json，"
                 "不会进入模型上下文）。")
    lines.append("worker/lite 步骤由独立代理会话执行，必须调用 submit_step_result 提交结果；"
                 "它们按需自行选择已有工具。")
    return {"role": "user", "content": "\n".join(lines)}


# context 层已迁移至 system prompt 的 context 块（动态区），不再作为 user 层注入
USER_LAYER_GENERATORS: dict[str, Callable[[Any], dict | None]] = {
    "project_instructions": _gen_project_instructions,
    "workflow_panel": _gen_workflow_panel,
}


