"""Skill tool - list and read skills.

Built-in skills live flat in core/skills/{name}/skill.md; workspace skills live
in {workspace}/.cili/skills/{name}/skill.md and override same-id built-ins.
Each skill's frontmatter declares its applicable roles via
``roles: [master, worker, lite]``; a skill without ``roles`` is visible to every
role.
"""

from __future__ import annotations

import os
import re

from core import skills_catalog
from core.tools.base import Tool, ToolResult


class SkillTool(Tool):
    """Access built-in and workspace skills. Parameterised by the agent role."""

    name = "skill"
    concurrency_safe = True
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["search", "list", "read"],
                "description": (
                    "Action type: 'search' (find skills by keyword), "
                    "'list' (browse every skill), 'read' (get skill content)."
                ),
            },
            "query": {
                "type": "string",
                "description": "Task keywords for the 'search' action (e.g. '做课件', 'PDF 提取'). Chinese or English.",
            },
            "skill_id": {
                "type": "string",
                "description": "Skill directory name (e.g., 'pdf'). Required for 'read' action.",
            },
            "file": {
                "type": "string",
                "description": (
                    "Optional sub-file path relative to the skill directory (e.g. 'references/repair.md', "
                    "'scripts/render.py') for progressive disclosure — read only the file you need. "
                    "Without it, 'read' returns the full skill.md. Any UTF-8 text file inside the skill directory is allowed."
                ),
            },
        },
        "required": ["action"],
    }

    def __init__(self, role: str = "master", **kwargs):
        """role: agent 角色名（master/worker/lite），决定可见技能集合。"""
        super().__init__(**kwargs)
        self._role = role
        self.description = (
            f"Access skills for the {role} role. Skills are not listed in the prompt — search to find them.\n\n"
            "## Actions:\n"
            "- **search**: Find skills by task keywords (matches name/id/description). Call this FIRST for any task that may need a skill.\n"
            "- **list**: Browse every available skill with descriptions (use when search finds nothing).\n"
            "- **read**: Read full skill content by skill_id.\n\n"
            "**Workflow:** skill(action='search', query='课件') → pick a match → skill(action='read', skill_id='...') → follow instructions. "
            "Large skills split procedures into `references/*.md` or `scripts/*`; read one at the phase that needs it, never preload everything."
        )

    def execute(self, action: str = "search", skill_id: str | None = None,
                file: str | None = None, query: str | None = None) -> ToolResult:
        if action == "search":
            return self._search_skills(query or "")
        if action == "list":
            return self._list_skills()
        elif action == "read":
            if not skill_id:
                return ToolResult("Error: 'skill_id' is required for 'read' action", error=True)
            return self._read_skill(skill_id, file)
        else:
            return ToolResult(f"Error: unknown action '{action}'", error=True)

    @property
    def _interface(self) -> str | None:
        """当前驱动接口名（来自统一的能力档案）。"""
        return getattr(self.interface_profile, "name", None)

    def _search_skills(self, query: str) -> ToolResult:
        if not query.strip():
            return ToolResult("Error: 'query' is required for 'search' action", error=True)

        matches = skills_catalog.search_skills(
            self._role, query, self._interface, self.workspace_uuid
        )
        if not matches:
            return ToolResult(
                f"No skills matched query '{query}'. "
                "Try shorter keywords, or use skill(action='list') to browse all skills."
            )

        lines = [f"Found {len(matches)} skill(s) matching '{query}':", ""]
        for s in matches:
            lines.append(f"  [{s['id']}] {s['name']} ({s.get('source', 'builtin')})")
            if s.get("description"):
                lines.append(f"    {s['description']}")
            if s.get("when_to_use"):
                lines.append(f"    Use when: {s['when_to_use']}")
            lines.append("")
        lines.append("Use skill(action='read', skill_id='...') to load one.")
        return ToolResult("\n".join(lines))

    def _list_skills(self) -> ToolResult:
        skills = skills_catalog.list_skills(self._role, self._interface, self.workspace_uuid)
        if not skills:
            return ToolResult(f"No skills available for role '{self._role}'.")

        lines = [f"Available skills for {self._role} ({len(skills)}):", ""]
        for s in skills:
            source = s.get("source", "builtin")
            lines.append(f"  [{s['id']}] {s['name']} ({source})")
            if s["description"]:
                lines.append(f"    {s['description']}")
            if s.get("when_to_use"):
                lines.append(f"    Use when: {s['when_to_use']}")
            lines.append("")
        lines.append("Use skill(action='read', skill_id='...') to read full content.")
        return ToolResult("\n".join(lines))

    def _read_skill(self, skill_id: str, file: str | None = None) -> ToolResult:
        resolved = skills_catalog.resolve_skill(
            skill_id, self._role, self._interface, self.workspace_uuid
        )
        if resolved is None:
            available = [
                s["id"] for s in skills_catalog.list_skills(
                    self._role, self._interface, self.workspace_uuid
                )
            ]
            return ToolResult(
                f"Error: skill '{skill_id}' not found. "
                f"Available: {', '.join(available) if available else 'none'}",
                error=True,
            )
        # 前置技能目录：agent 由此得知子文件与捆绑资源的落点，可用 read
        # 工具直接访问；正文里的 $SKILL_DIR 占位符一并替换。
        skill_dir = resolved["dir"]
        header = f"Base directory for this skill: {skill_dir}\n\n"
        content = resolved["content"]
        content = content.replace("${SKILL_DIR}", skill_dir).replace("$SKILL_DIR", skill_dir)
        if not file:
            return ToolResult(header + content)
        return self._read_sub_file(skill_dir, skill_id, file, header)

    @staticmethod
    def _read_sub_file(skill_dir: str, skill_id: str, file: str, header: str = "") -> ToolResult:
        """读取技能目录内的子文件（渐进式披露）。

        允许任意 UTF-8 文本文件（.md / .py / .json / 模板等）；仍禁绝对路径、
        反斜杠、``..`` 与隐藏文件，越界一律拒绝（fail-closed）。
        """
        if not re.match(r'^[a-zA-Z0-9_][a-zA-Z0-9._\-/]*$', file) or '..' in file:
            return ToolResult(
                f"Error: invalid sub-file path '{file}' "
                f"(relative path inside the skill directory only)",
                error=True,
            )
        path = os.path.join(skill_dir, *file.split("/"))
        if not os.path.isfile(path):
            return ToolResult(
                f"Error: sub-file '{file}' not found in skill '{skill_id}'", error=True
            )
        try:
            with open(path, encoding="utf-8") as f:
                return ToolResult(header + f.read())
        except Exception:
            return ToolResult(f"Error: failed to read sub-file '{file}'", error=True)
