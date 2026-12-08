"""项目指令文件（AGENTS.md / CLAUDE.md）子系统。

五个模块按职责分开：

- ``detect``：查找、注入消息、类型判定
- ``facts``：从磁盘抽取语言 / 命令 / 入口 / 目录统计
- ``render``：骨架渲染、受管区标记
- ``apply``：受管区与槽位写入
- ``rebuild``：完整流程（判定 → 抽取 → 渲染 → 写入）

全部纯确定性：不联网、不调模型。工作区向导与 Web 重建端点在模型不可用时
也要能产出 AGENTS.md，所以逻辑放在这里，技能只做薄包装。
"""

from .apply import (
    END_MARK,
    START_MARK,
    apply_refresh,
    fill_slots,
    instruction_file,
    instruction_origin,
)
from .detect import (
    CODE_MANIFESTS,
    PROJECT_INSTRUCTION_FILES,
    build_instructions_message,
    detect_category,
    find_project_instructions,
)
from .facts import extract_facts
from .rebuild import rebuild
from .render import render_agents_md

__all__ = [
    "CODE_MANIFESTS",
    "END_MARK",
    "PROJECT_INSTRUCTION_FILES",
    "START_MARK",
    "apply_refresh",
    "build_instructions_message",
    "detect_category",
    "extract_facts",
    "fill_slots",
    "find_project_instructions",
    "instruction_file",
    "instruction_origin",
    "rebuild",
    "render_agents_md",
]
