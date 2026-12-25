"""System prompt building tests + shared SkillTool tests."""

import os
import re

from core.skills_catalog import SKILLS_DIR

# ─── prompts.py tests ────────────────────────────────────────────────────────


class TestPrompts:
    """配置化 prompt 构建测试：system prompt 块拼装 + user 层注入/合并 + 环境上下文。"""

    def _make_fake_runner(self, blocks, tools=None, role="master"):
        """构造 build_system_prompt 所需的轻量 agent 替身。"""
        from types import SimpleNamespace
        return SimpleNamespace(
            role=role,
            tools=tools or [],
            role_cfg=SimpleNamespace(system_prompt={"blocks": blocks}),
        )

    # -- build_environment_context (context 层) --

    def test_environment_context_basic(self):
        """context 层包含 workspace/cwd 与会话开始日期；精确时间走 clock。"""
        from core.prompt.prompt_sections import build_environment_context
        ctx = build_environment_context(
            "test-uuid-123", "/test/workspace", session_date="2026-12-04",
        )
        assert "test-uuid-123" in ctx
        assert "/test/workspace" in ctx
        assert "clock" in ctx
        assert "Session start date: 2026-12-04" in ctx
        assert re.search(r"\d{2}:\d{2}", ctx) is None

    def test_environment_context_excludes_memory_section(self):
        """记忆已拆成独立 block，不再跟环境段一起缓存。"""
        from core.prompt.prompt_sections import build_environment_context
        ctx = build_environment_context("test-uuid", "/cwd")
        assert "## Memory" not in ctx
        assert "clock" in ctx
        assert "test-uuid" in ctx

    def test_memory_section_gating(self):
        """没有 memory 工具或没有工作区时不注入记忆段。"""
        from core.prompt.prompt_sections import build_memory_section
        assert build_memory_section("test-uuid", ["bash"]) == ""
        assert build_memory_section("", ["memory"]) == ""

    def test_environment_context_shell_table(self):
        """context 层含 shell 环境表格与 Python 执行说明（经 bash）。"""
        from core.prompt.prompt_sections import build_environment_context
        ctx = build_environment_context("u", "/cwd")
        assert "bash" in ctx
        assert "pwsh" in ctx
        assert "Python" in ctx
        assert "| `python` |" not in ctx  # 不再有独立 python 工具行

    def test_environment_context_filters_unavailable_tools(self):
        """lite 等角色没有 pwsh/temp 时，环境段不应描述这些工具。"""
        from core.prompt.prompt_sections import build_environment_context
        ctx = build_environment_context("u", "/cwd", tools=["bash"])
        assert "bash" in ctx
        assert "Python" in ctx
        assert "pwsh" not in ctx
        assert "`temp` tool" not in ctx

    # -- find_project_instructions / build_instructions_message (项目指令层) --

    def test_find_instructions_none(self, tmp_path):
        """无指令文件时返回 None。"""
        from core.project_instructions import find_project_instructions
        assert find_project_instructions(str(tmp_path)) is None

    def test_find_instructions_priority(self, tmp_path):
        """agent.md 优先于 CLAUDE.md。"""
        from core.project_instructions import find_project_instructions
        (tmp_path / "CLAUDE.md").write_text("claude content", encoding="utf-8")
        (tmp_path / "agent.md").write_text("agent content", encoding="utf-8")
        assert find_project_instructions(str(tmp_path)) == "agent content"

    def test_build_instructions_message_wraps(self, tmp_path):
        """指令文件被 <system-reminder> 包装为 user 消息。"""
        from core.project_instructions import build_instructions_message
        (tmp_path / "CLAUDE.md").write_text("do the thing", encoding="utf-8")
        msg = build_instructions_message(str(tmp_path))
        assert msg is not None
        assert msg["role"] == "user"
        assert "<system-reminder>" in msg["content"]
        assert "do the thing" in msg["content"]

    def test_build_instructions_message_none(self, tmp_path):
        """无指令文件时返回 None。"""
        from core.project_instructions import build_instructions_message
        assert build_instructions_message(str(tmp_path)) is None

    # -- build_system_prompt (块拼装) --

    def test_master_prompt_names_project_instruction_files(self):
        """master 的 role 块要点名 AGENTS.md/CLAUDE.md，否则模型不会想到去改它们。"""
        import json
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "core" / "agents" / "master.json"
        blocks = json.loads(path.read_text(encoding="utf-8"))["system_prompt"]["blocks"]
        role = next(b for b in blocks if b.get("id") == "role")
        lines = [line for line in role["content"] if "AGENTS.md" in line]
        assert len(lines) == 1
        assert "CLAUDE.md" in lines[0]
        # 措辞是条件句（只改过时的几行），不是无条件重写
        assert "Stale" in lines[0]
        assert "fix just those lines" in lines[0]
        assert "never rewrite the file" in lines[0]

    def test_system_prompt_text_block_only(self):
        """纯 text 块：按 content 原样输出（返回 list[str]）。"""
        from core.prompt.prompt_builder import build_system_prompt
        runner = self._make_fake_runner([
            {"id": "role", "type": "text", "content": "你是通用助手。"},
        ])
        assert build_system_prompt(runner) == ["你是通用助手。"]

    def test_system_prompt_text_block_lines(self):
        """text 块 content 为行数组时按行拼装。"""
        from core.prompt.prompt_builder import build_system_prompt
        runner = self._make_fake_runner([
            {"id": "role", "type": "text", "content": ["line one", "line two"]},
        ])
        assert build_system_prompt(runner) == ["line one\nline two"]

    def test_system_prompt_disabled_block_skipped(self):
        """enabled=false 的块被跳过。"""
        from core.prompt.prompt_builder import build_system_prompt
        runner = self._make_fake_runner([
            {"id": "a", "type": "text", "content": "A", "enabled": False},
            {"id": "b", "type": "text", "content": "B"},
        ])
        assert build_system_prompt(runner) == ["B"]

    def test_system_prompt_joins_blocks(self):
        """多个启用块按顺序放入列表（不再拼接为单字符串）。"""
        from core.prompt.prompt_builder import build_system_prompt
        runner = self._make_fake_runner([
            {"id": "a", "type": "text", "content": "AAA"},
            {"id": "b", "type": "text", "content": "BBB"},
        ])
        assert build_system_prompt(runner) == ["AAA", "BBB"]

    def test_system_prompt_tools_block(self):
        """tools 块列出工具名与首行描述。"""
        from types import SimpleNamespace

        from core.prompt.prompt_builder import build_system_prompt
        tool1 = SimpleNamespace(name="read", description="read a file\nmultiline")
        tool2 = SimpleNamespace(name="bash", description="run commands")
        runner = self._make_fake_runner(
            [{"id": "tools", "type": "tools"}], tools=[tool1, tool2])
        parts = build_system_prompt(runner)
        prompt = "\n\n".join(parts)
        assert "## Tools" in prompt
        assert "- **read** — read a file" in prompt
        assert "- **bash** — run commands" in prompt

    def test_system_prompt_rules_block_from_tools(self):
        """rules 块汇总 active 工具的 guidelines，去重保序。"""
        from types import SimpleNamespace

        from core.prompt.prompt_builder import build_system_prompt
        tool1 = SimpleNamespace(name="read", description="read", prompt_guidelines=("rule A", "rule B"))
        tool2 = SimpleNamespace(name="bash", description="bash", prompt_guidelines=("rule B", "rule C"))
        runner = self._make_fake_runner([{"id": "rules", "type": "rules"}], tools=[tool1, tool2])
        prompt = "\n\n".join(build_system_prompt(runner))
        assert prompt.count("- rule B") == 1
        assert "- rule A" in prompt
        assert "- rule C" in prompt

    def test_memory_basic_summary_lists_recent_titles_without_descriptions(self, tmp_path):
        """系统提示只给基础摘要（最近条目标题 + name），description 走 memory find。"""
        from core.memory.memory_store import MemoryStore
        from core.prompt.prompt_sections import _render_memory_section

        mem = tmp_path / "memory"
        (mem / "entries").mkdir(parents=True)
        store = MemoryStore(str(mem))
        store.store(type_="fact", name="cred", title="凭据明文", description="SECRET_DESC", content="body")

        text = _render_memory_section(mem)
        assert "### Basic Summary" in text
        assert "凭据明文" in text and "(`cred`)" in text
        assert "SECRET_DESC" not in text
        assert "### Memory Index" not in text

    def test_memory_basic_summary_budget(self, tmp_path):
        """基础摘要只列最近 10 条，不随条目数线性膨胀。"""
        from core.memory.memory_store import MemoryStore
        from core.prompt.prompt_sections import _render_memory_section

        mem = tmp_path / "memory"
        (mem / "entries").mkdir(parents=True)
        store = MemoryStore(str(mem))
        for i in range(80):
            store.store(type_="fact", name=f"entry-{i}", title="x" * 160, content="body")

        text = _render_memory_section(mem)
        assert "Index truncated" not in text
        assert text.count("(`entry-") == 10
        assert len(text) < 6_000

    def test_memory_summary_cache_invalidates_on_cache_write(self, tmp_path):
        """详细摘要写入 cache/memory/ 后，记忆段缓存必须失效并重新渲染。"""
        from core.memory.memory_store import MemoryStore
        from core.prompt.prompt_sections import _render_memory_section

        mem = tmp_path / ".cili" / "memory"
        (mem / "entries").mkdir(parents=True)
        MemoryStore(str(mem)).store(
            type_="fact", name="a", title="A", content="body")

        before = _render_memory_section(mem)
        assert "### Memory Summary (local)" not in before

        summary = tmp_path / ".cili" / "cache" / "memory" / "summary.md"
        summary.parent.mkdir(parents=True)
        summary.write_text("## Project State\nfresh detail", encoding="utf-8")
        after = _render_memory_section(mem)
        assert "fresh detail" in after

    def test_memory_section_generated_date_only(self, tmp_path):
        """记忆段生成时间只到日期（完整时间戳会让 system prompt 每次都变）。"""
        from core.memory.memory_store import MemoryStore
        from core.prompt.prompt_sections import _render_memory_section

        mem = tmp_path / "memory"
        (mem / "entries").mkdir(parents=True)
        MemoryStore(str(mem)).store(type_="fact", name="a", title="A", content="body")

        text = _render_memory_section(mem)
        m = re.search(r"generated: ([^ ]+)", text)
        assert m and re.fullmatch(r"\d{4}-\d{2}-\d{2}", m.group(1))

    def test_memory_section_frozen_within_turn(self, monkeypatch):
        """同一回合内记忆段冻结（不随记忆读写重渲染）；换回合后刷新。"""
        from types import SimpleNamespace

        from core.prompt.prompt_builder import build_system_prompt

        calls = []

        def fake(workspace_uuid, tool_names):
            calls.append(workspace_uuid)
            return f"MEM-{len(calls)}"

        monkeypatch.setattr(
            "core.prompt.prompt_sections.build_memory_section", fake)
        runner = SimpleNamespace(
            role="master",
            tools=[SimpleNamespace(name="memory", description="mem")],
            role_cfg=SimpleNamespace(system_prompt={"blocks": [{"type": "memory"}]}),
            workspace_uuid="w1",
            current_turn_id="t1",
            _prompt_section_cache={},
        )
        assert "MEM-1" in "\n\n".join(build_system_prompt(runner))
        assert "MEM-1" in "\n\n".join(build_system_prompt(runner))
        assert len(calls) == 1
        runner.current_turn_id = "t2"
        assert "MEM-2" in "\n\n".join(build_system_prompt(runner))
        assert len(calls) == 2

    def test_system_prompt_skills_block(self):
        """skills 块只给搜索指引，不常驻技能清单。"""
        from core.prompt.prompt_builder import build_system_prompt
        runner = self._make_fake_runner(
            [{"id": "skills", "type": "skills"}], role="master")
        parts = build_system_prompt(runner)
        prompt = "\n\n".join(parts)
        assert "## Available Skills" in prompt
        assert "skill(action='search'" in prompt
        assert "grilling" in prompt  # 技能名常驻
        assert "帮我推敲" not in prompt  # 描述不常驻

    def test_system_prompt_unknown_block_type_skipped(self):
        """未知块类型跳过，不影响其他块。"""
        from core.prompt.prompt_builder import build_system_prompt
        runner = self._make_fake_runner([
            {"id": "x", "type": "bogus", "content": "X"},
            {"id": "role", "type": "text", "content": "OK"},
        ])
        assert build_system_prompt(runner) == ["OK"]

    def test_system_prompt_master_has_no_placeholders(self):
        """master 固定文案不含动态占位符（动态内容走 context 层）。"""
        from types import SimpleNamespace

        from core.prompt.prompt_builder import build_system_prompt
        from core.role_config import load_role
        config = SimpleNamespace(model=SimpleNamespace(),
                                 system=SimpleNamespace(max_iterations=50))
        role_cfg = load_role("master", config)
        runner = self._make_fake_runner(role_cfg.system_prompt["blocks"])
        # context 块需要 workspace_uuid 和 cwd
        runner.workspace_uuid = "test-workspace"
        runner.cwd = "/test/cwd"
        parts = build_system_prompt(runner)
        prompt = "\n\n".join(parts)
        assert "{date}" not in prompt
        assert "{workspace_uuid}" not in prompt
        assert "{cwd}" not in prompt
        assert "{memory_dir}" not in prompt

    def test_system_prompt_mcp_catalog_dynamic_after_boundary(self):
        """mcp_catalog 生成器在 DYNAMIC_BOUNDARY 之后的动态区末尾。"""
        from core.prompt.prompt_builder import DYNAMIC_BOUNDARY, build_system_prompt
        runner = self._make_fake_runner([
            {"id": "role", "type": "text", "content": "STATIC"},
            {"id": "b", "type": "dynamic_boundary"},
            {"id": "dyn", "type": "text", "content": "DYN"},
        ])
        runner.collect_mcp_catalog = lambda: "## MCP Servers (On-Demand)\n### srv"
        parts = build_system_prompt(runner)
        assert parts[0] == "STATIC"
        boundary = parts.index(DYNAMIC_BOUNDARY)
        assert parts[boundary + 1:-1] == ["DYN"]
        assert parts[-1].startswith("## MCP Servers")
        assert not any("MCP Servers" in p for p in parts[:boundary])

    def test_system_prompt_without_boundary_synthesizes_dynamic_tail(self):
        """角色 blocks 缺 dynamic_boundary 时补合成边界，mcp_catalog 仍落动态区。"""
        from core.prompt.prompt_builder import DYNAMIC_BOUNDARY, build_system_prompt
        runner = self._make_fake_runner([
            {"id": "role", "type": "text", "content": "STATIC"},
        ])
        runner.collect_mcp_catalog = lambda: "CATALOG"
        parts = build_system_prompt(runner)
        assert parts == ["STATIC", DYNAMIC_BOUNDARY, "CATALOG"]
        # 无目录时也不会多出空块/边界
        runner.collect_mcp_catalog = lambda: ""
        assert build_system_prompt(runner) == ["STATIC"]

    def test_system_prompt_teen_then_mcp_catalog(self, teen):
        """全角色追加块顺序：teen_mode 在前、mcp_catalog 在后（动态区）。"""
        from core.prompt.prompt_builder import DYNAMIC_BOUNDARY, _iter_blocks, build_system_prompt
        teen.enable("parent123")
        runner = self._make_fake_runner([
            {"id": "role", "type": "text", "content": "STATIC"},
            {"id": "b", "type": "dynamic_boundary"},
        ])
        runner.collect_mcp_catalog = lambda: "CATALOG"
        types = [b.get("type") for b in _iter_blocks(runner)]
        assert types[-2:] == ["teen_mode", "mcp_catalog"]
        parts = build_system_prompt(runner)
        boundary = parts.index(DYNAMIC_BOUNDARY)
        assert "Restricted Mode" in parts[boundary + 1]
        assert parts[boundary + 2] == "CATALOG"

# ─── shared SkillTool tests ──────────────────────────────────────────────────


class TestSkillTool:
    """Tests for core/tools/skill.py — 统一 SkillTool + frontmatter roles 过滤。"""

    def test_list_skills_master(self):
        """master 可见全部 master-only skills 与 file-parsing（三角色可见）。"""
        from core.skills_catalog import list_skills
        ids = {s["id"] for s in list_skills("master")}
        assert "grilling" in ids
        assert "code-review" in ids
        assert "file-parsing" in ids
        assert "chunked-processing" not in ids  # worker-only

    def test_skill_files_are_lowercase(self):
        """内置技能文件名保持小写 ``skill.md``（仓库约定）。

        工作区技能兼容第三方常见的 ``SKILL.md``（``skills_catalog._skill_file``
        两种都找），但内置目录跟随仓库约定统一小写，避免同一批技能出现两种写法。
        """

        offenders = []
        for entry in os.listdir(SKILLS_DIR):
            d = os.path.join(SKILLS_DIR, entry)
            if not os.path.isdir(d):
                continue
            for f in os.listdir(d):
                if f.lower() == "skill.md" and f != "skill.md":
                    offenders.append(f"{entry}/{f}")
        assert not offenders, f"技能文件名必须是小写 skill.md：{offenders}"

    def test_diagram_skills_have_disjoint_triggers(self):
        """三个画图技能的触发词要按路由分层。

        技能改为搜索发现后，模型用任务关键词检索：
        - mermaid = 快速流程图/架构草图（前端直接渲染成 SVG）
        - diagram-design = 成品架构图/数据图表（手排 HTML + SVG）
        - tikz = 出版级/科学绘图（LaTeX 工具链）

        三者若都声称同一批触发词，检索会返回较重的那个；因此快速草图
        与成品图分开，TikZ 只保留自己的领域。
        """
        from core.skills_catalog import list_skills

        skills = {s["id"]: s["description"] for s in list_skills("master")}
        assert "mermaid" in skills and "tikz" in skills and "diagram-design" in skills

        def triggers(desc: str) -> set[str]:
            m = re.search(r'Use when 用户说"([^"]+)"', desc)
            return {t.strip() for t in m.group(1).split("/")} if m else set()

        mermaid = triggers(skills["mermaid"])
        tikz = triggers(skills["tikz"])

        assert not (mermaid & tikz), f"触发词重叠: {sorted(mermaid & tikz)}"
        # 快速草图归 mermaid（唯一命中 → 必然出 SVG）
        assert "画个流程图" in mermaid and "画个流程图" not in tikz
        assert "架构草图" in mermaid and "架构草图" not in tikz
        # 成品架构图/数据图表归 diagram-design
        assert "架构图" not in mermaid
        assert "架构图" in skills["diagram-design"]
        assert "柱状图" in skills["diagram-design"]
        # tikz 仍要能被它自己的领域发现
        assert "TikZ" in tikz and "PGFplots" in tikz

    def test_list_skills_worker(self):
        """worker 可见 worker-only 与 file-parsing，看不到 master-only。"""
        from core.skills_catalog import list_skills
        ids = {s["id"] for s in list_skills("worker")}
        assert "chunked-processing" in ids
        assert "file-parsing" in ids
        assert "grilling" not in ids

    def test_list_skills_lite(self):
        """lite 只见 file-parsing（roles 含 lite），其余均不可见。"""
        from core.skills_catalog import list_skills
        ids = {s["id"] for s in list_skills("lite")}
        assert "file-parsing" in ids
        assert "grilling" not in ids
        assert "chunked-processing" not in ids

    def test_skill_creator_visible_to_master_only(self):
        """skill-creator 只对 master 可见，worker/lite 不引导自建技能。"""
        from core.skills_catalog import list_skills

        assert "skill-creator" in {s["id"] for s in list_skills("master")}
        assert "skill-creator" not in {s["id"] for s in list_skills("worker")}
        assert "skill-creator" not in {s["id"] for s in list_skills("lite")}

    def test_winops_skill_visibility(self):
        """windows-health 对 master/worker 可见，对 lite 不可见（roles: [master, worker]）。"""
        from core.skills_catalog import list_skills

        master_ids = {s["id"] for s in list_skills("master")}
        worker_ids = {s["id"] for s in list_skills("worker")}
        lite_ids = {s["id"] for s in list_skills("lite")}
        assert "windows-health" in master_ids
        assert "windows-health" in worker_ids
        assert "windows-health" not in lite_ids

        # frontmatter 解析完整性
        winops = next(s for s in list_skills("master") if s["id"] == "windows-health")
        assert winops["name"] == "电脑体检"
        assert "体检" in winops["description"]
        assert "网速" in winops["description"]

    def test_skill_subfile_read(self):
        """skill 子文件：任意文本文件可读（含脚本）；路径穿越/绝对路径拒绝。"""
        from core.tools.skill import SkillTool

        tool = SkillTool(role="master")
        # 正常读取
        r = tool.execute(action="read", skill_id="windows-health", file="references/repair.md")
        assert not r.error and "Authorization tiers" in r.output
        r = tool.execute(action="read", skill_id="windows-health", file="references/collection.md")
        assert not r.error and "Batch 1" in r.output
        # 非 .md（Python 脚本）也可读
        r = tool.execute(action="read", skill_id="training-material", file="scripts/render_mindmap.py")
        assert not r.error and "plan JSON" in r.output
        # 不带 file 仍返回 skill.md 全文（前置 base directory 行）
        r = tool.execute(action="read", skill_id="windows-health")
        assert not r.error and "Base directory for this skill:" in r.output
        assert "---" in r.output
        # 路径穿越与绝对路径拒绝
        for bad in ["../config.py", "a/../../b.md", "/etc/passwd", "\\repair.md"]:
            r = tool.execute(action="read", skill_id="windows-health", file=bad)
            assert r.error, f"should reject: {bad!r}"
        # 不存在的子文件报错而非抛异常
        r = tool.execute(action="read", skill_id="windows-health", file="references/nope.md")
        assert r.error
        r = tool.execute(action="read", skill_id="windows-health", file="notes.txt")
        assert r.error
        # 不可见角色的技能连子文件一起拒绝
        tool_lite = SkillTool(role="lite")
        r = tool_lite.execute(action="read", skill_id="windows-health", file="references/repair.md")
        assert r.error

    def test_skill_base_dir_and_skill_dir_expansion(self, monkeypatch, tmp_path):
        """read 前置 base directory、替换 $SKILL_DIR；系统提示只给搜索指引。"""
        from core.tools.skill import SkillTool

        d = tmp_path / "demo"
        (d / "references").mkdir(parents=True)
        (d / "skill.md").write_text(
            "---\nname: Demo\n"
            f"description: {'x' * 2000}\n"
            "---\n# body $SKILL_DIR\n",
            encoding="utf-8",
        )
        (d / "references" / "sub.md").write_text("sub-content", encoding="utf-8")
        (d / "scripts").mkdir()
        (d / "scripts" / "run.py").write_text("print('script-content')", encoding="utf-8")
        import core.skills_catalog as catalog_mod
        monkeypatch.setattr(catalog_mod, "SKILLS_DIR", str(tmp_path))

        tool = SkillTool(role="master")
        # base directory 前置 + $SKILL_DIR 替换为实际目录
        r = tool.execute(action="read", skill_id="demo")
        assert not r.error
        assert r.output.startswith(f"Base directory for this skill: {d}")
        assert str(d) in r.output.split("Base directory for this skill:")[1]
        assert "$SKILL_DIR" not in r.output
        # 子文件同样前置 base directory
        r = tool.execute(action="read", skill_id="demo", file="references/sub.md")
        assert not r.error and r.output.startswith("Base directory for this skill:")
        assert "sub-content" in r.output
        # 脚本类文件同样可读
        r = tool.execute(action="read", skill_id="demo", file="scripts/run.py")
        assert not r.error and "script-content" in r.output
        # 系统提示只给数量与搜索指引，不列技能清单
        from core.prompt.prompt_sections import _build_skills_section

        section = _build_skills_section("master")
        assert "1 skills are installed" in section
        assert "skill(action='search'" in section
        assert "(`demo`)" in section

    def test_read_skill_master_skill(self):
        """read_skill(role, id) 返回 skill.md 全文。"""
        from core.skills_catalog import read_skill
        content = read_skill("master", "grilling")
        assert content is not None
        assert "---" in content

    def test_read_skill_nonexistent(self):
        from core.skills_catalog import read_skill
        assert read_skill("master", "nonexistent-skill-xyz") is None

    def test_skill_tool_list_action(self):
        """SkillTool execute(list) 返回格式化技能列表。"""
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")
        result = tool.execute(action="list")
        assert not result.error
        assert "Available skills for master" in result.output

    def test_skill_tool_search_action(self):
        """SkillTool execute(search) 按关键词找技能，空查询与无结果都有明确提示。"""
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")

        result = tool.execute(action="search", query="推敲")
        assert not result.error
        assert "[grilling]" in result.output

        result = tool.execute(action="search", query="帮我做个课件")
        assert "[courseware]" in result.output

        result = tool.execute(action="search", query="不存在的技能xyz")
        assert not result.error
        assert "No skills matched" in result.output

        result = tool.execute(action="search")
        assert result.error

    def test_skill_tool_read_action(self):
        """SkillTool execute(read) 返回完整 skill 内容。"""
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")
        result = tool.execute(action="read", skill_id="grilling")
        assert not result.error
        assert "---" in result.output

    def test_skill_tool_read_missing_skill(self):
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")
        result = tool.execute(action="read", skill_id="does-not-exist")
        assert result.error
        assert "not found" in result.output

    def test_skill_tool_read_invalid_id(self):
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")
        result = tool.execute(action="read", skill_id="../etc/passwd")
        assert result.error  # 非法 id 直接视为不存在

    def test_skill_tool_read_requires_skill_id(self):
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")
        result = tool.execute(action="read")
        assert result.error

    def test_skill_tool_unknown_action(self):
        from core.tools.skill import SkillTool
        tool = SkillTool(role="master", cwd=".", workspace_uuid="test")
        result = tool.execute(action="delete")
        assert result.error

    def test_skill_tool_role_visibility(self):
        """worker 角色看不到 master-only 技能，能读 worker 技能。"""
        from core.tools.skill import SkillTool
        tool = SkillTool(role="worker", cwd=".", workspace_uuid="test")
        ok = tool.execute(action="read", skill_id="chunked-processing")
        assert not ok.error
        denied = tool.execute(action="read", skill_id="grilling")
        assert denied.error


class TestParseSkillFrontmatter:
    """Tests for _parse_skill_frontmatter (shared parser)."""

    def test_basic_frontmatter(self):
        from core.skills_catalog import _parse_skill_frontmatter
        content = '---\nname: Test Skill\ndescription: A test\n---\nBody'
        result = _parse_skill_frontmatter(content)
        assert result["name"] == "Test Skill"
        assert result["description"] == "A test"

    def test_quoted_values(self):
        from core.skills_catalog import _parse_skill_frontmatter
        content = '---\nname: "Quoted Name"\ntitle: \'Single Quoted\'\n---\n'
        result = _parse_skill_frontmatter(content)
        assert result["name"] == "Quoted Name"
        assert result["title"] == "Single Quoted"

    def test_array_values(self):
        """tags: [a, b, c] should be parsed as a list."""
        from core.skills_catalog import _parse_skill_frontmatter
        content = '---\ntags: [python, async, networking]\n---\n'
        result = _parse_skill_frontmatter(content)
        assert result["tags"] == ["python", "async", "networking"]

    def test_no_frontmatter(self):
        from core.skills_catalog import _parse_skill_frontmatter
        assert _parse_skill_frontmatter("no frontmatter here") == {}

    def test_unclosed_frontmatter(self):
        from core.skills_catalog import _parse_skill_frontmatter
        assert _parse_skill_frontmatter("---\nname: broken") == {}



class TestRolePromptDelegation:


    """master 区分 agent 与 handoff；worker 只说明自动 epoch 续任。"""

    @staticmethod
    def _prompt(role):
        from core.role_config import load_role
        blocks = load_role(role).system_prompt["blocks"]
        parts = []
        for block in blocks:
            if block.get("type") != "text":
                continue
            content = block.get("content", [])
            if isinstance(content, str):
                content = [content]
            parts.append("\n".join(content))
        return "\n".join(parts)

    def test_master_distinguishes_agent_and_branch_sessions(self):
        prompt = self._prompt("master")
        assert "**Delegation vs branch sessions**" in prompt
        assert "`agent`" in prompt
        assert "分支会话" in prompt

    def test_worker_wraps_up_instead_of_new_epoch(self):
        """worker 不再声明自动开新 epoch：额度不足时收尾交回父代理（设计 5.9.1）。"""
        prompt = self._prompt("worker")
        assert "wrap up in your remaining iterations" in prompt
        assert "new epoch automatically" not in prompt
        assert "`handoff`" not in prompt
