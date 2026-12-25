"""AGENTS.md 骨架渲染：纯字符串拼接，不读磁盘、不调模型。"""

from __future__ import annotations

import re
from datetime import datetime

# 受管区标记：refresh 只重写 START/END 之间，标记外一行不动
START_MARK = "<!-- AGENTS-GENERATED:START {section} -->"
END_MARK = "<!-- AGENTS-GENERATED:END {section} -->"

_PENDING = "（待补）"


def _clean(value, default: str = "", limit: int = 200) -> str:
    """profile 值是一行文字：去掉换行/控制字符，否则能插出新的 ``##`` 标题。"""
    text = re.sub(r"[\r\n\t\x00-\x08\x0b\x0c\x0e-\x1f]", " ", str(value or ""))
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text[:limit] or default

# ─── 渲染 ───────────────────────────────────────────────────────────

_CATEGORY_NAMES_CN = {
    "code": "编程项目",
    "study": "学习项目",
    "office": "日常办公",
    "research": "科研项目",
    "blank": "空白项目",
}

_MAINTENANCE_NOTE = (
    "> 本文件记录**本项目特有**的事实；通用工作原则见系统提示，不必重复。\n"
    "> 发现某条约定过时，用 `edit` 更新那几行，不要整篇重写；"
    "「项目概况 / 命令」由「按当前项目重建」生成，手改会被覆盖。"
)

_CODE_GENERIC_PRINCIPLES = (
    "工作方式遵循系统提示中的编码准则（先思考 / 简单优先 / 外科手术式修改 / 目标驱动执行）。"
)


def _fmt_dir_stats(stats: list[dict]) -> str:
    """目录统计 → 一句话；只报数量与扩展名，不猜用途。"""
    parts = []
    for item in stats:
        if item["files"] == 0:
            parts.append(f"`{item['dir']}/`（空）")
            continue
        top = sorted(item["exts"].items(), key=lambda kv: -kv[1])[:2]
        kinds = "/".join(ext.lstrip(".") for ext, _ in top if ext)
        parts.append(f"`{item['dir']}/`（{item['files']} 个文件{'，' + kinds if kinds else ''}）")
    return "、".join(parts)


def _render_code_section(facts: dict, profile: dict) -> list[str]:
    language = facts.get("language") or ""
    language_names = {
        "python": "Python", "ts": "TypeScript/JavaScript", "go": "Go", "rust": "Rust",
        "java": "Java", "kotlin": "Kotlin", "csharp": "C#", "cpp": "C/C++",
        "php": "PHP", "swift": "Swift",
    }
    project_types = {
        "web-api": "Web 后端（HTTP API）", "web-frontend": "Web 前端",
        "fullstack": "全栈 Web 应用", "cli": "命令行工具", "desktop": "桌面应用",
        "mobile": "移动应用", "data": "数据处理 / 脚本", "library": "库 / SDK",
        "game": "游戏",
    }
    # 未知语言（如用户自填 "Lua"）按原样显示——profile 里明确写了就不该退化成待补
    declared = _clean(profile.get("language"), "", 40)
    language_label = (
        language_names.get(language)
        or language_names.get(declared)
        or declared
        or language
        or _PENDING
    )
    type_label = project_types.get(_clean(profile.get("project_type"), "", 40), _PENDING)

    lines = [
        "## 项目概况",
        "",
        f"- 开发语言：{language_label}",
        f"- 项目类型：{type_label}",
        f"- 入口：{'、'.join(f'`{e}`' for e in facts.get('entrypoints') or []) or _PENDING}",
        f"- 目录：{_fmt_dir_stats(facts.get('dir_stats') or []) or _PENDING}",
        f"- 清单：{'、'.join(f'`{m}`' for m in facts.get('manifests') or []) or _PENDING}",
        "",
        _CODE_GENERIC_PRINCIPLES,
    ]

    commands = facts.get("commands") or []
    lines.extend(["", "## 命令", ""])
    if commands:
        lines.append("| 任务 | 命令 | 来源 |")
        lines.append("|---|---|---|")
        for item in commands:
            lines.append(f"| {item['task']} | `{item['cmd']}` | {item['source']} |")
    else:
        lines.append("- 构建 / 测试 / 格式：（待补：扫描未发现清单里的命令，请按实际项目补上）")

    return lines


def _unmanaged_tail_section() -> list[str]:
    """受管区**之外**的尾部小节：内容只能由人或模型写，脚本永不触碰。

    放在 END 标记之后，refresh 才不会把它们覆盖回「（待补）」。
    """
    return [
        "",
        "## 约定（偏离语言默认的才写）",
        "",
        f"- {_PENDING}",
        "",
        "## 已知的坑",
        "",
        f"- {_PENDING}",
    ]


def _render_study_section(profile: dict, subject: str) -> list[str]:
    stage = _clean(profile.get("stage"), "小学", 20)
    grade = _clean(profile.get("grade"), "", 20)
    learner = _clean(profile.get("learner_name"), "同学", 40)
    minutes = profile.get("daily_minutes")
    try:
        minutes = int(minutes) if minutes else 0
    except (TypeError, ValueError):
        minutes = 0
    lines = [
        "## 学习概况",
        "",
        f"- 学段 / 年级：{stage}{(' ' + grade) if grade else ''}",
        f"- 学科：{subject or '综合学习'}",
        f"- 每日学习时长：{f'{minutes} 分钟' if minutes else _PENDING}",
        f"- 教材版本：{_clean(profile.get('textbook_edition'), _PENDING, 80)}",
        "",
        "## 角色",
        "",
        f"你是 {learner} 的{subject or ''}学科教练，负责引导思考、陪伴练习，"
        "而不是直接代替完成作业。",
        "",
        "## 约定",
        "",
        "- 先问后讲：先确认孩子卡在哪一步，再给提示。",
        "- 不直接给答案，给分步提示与同类变式。",
        "- 错题记入 `错题本.md`。",
    ]
    return lines


def _render_office_section(profile: dict) -> list[str]:
    role = _clean(profile.get("role"), "办公助理", 80)
    language = _clean(profile.get("doc_language"), "中文", 20)
    return [
        "## 办公概况",
        "",
        f"- 岗位 / 角色：{role}",
        f"- 文档语言：{language}",
        "",
        "## 约定",
        "",
        "- 先给结论，再给要点；表格优先于长段落。",
        "- 文件名使用 `YYYY-MM-DD-主题`；完成文件放入 `归档/YYYY-MM/`。",
        "- 不外发文件；删除前必须确认。",
        "- 目录：（待补：收件箱 / 文档 / 表格 / 演示 / 归档 各自的用途）",
    ]


def _render_research_section(profile: dict) -> list[str]:
    field = _clean(profile.get("field"), "综合研究", 80)
    direction = _clean(profile.get("direction"), _PENDING, 200)
    citation = _clean(profile.get("citation_style"), "GB/T 7714", 40)
    return [
        "## 研究概况",
        "",
        f"- 学科：{field}",
        f"- 方向：{direction}",
        f"- 引用格式：{citation}",
        "",
        "## 约定",
        "",
        "- 不编造文献、数据、页码；不确定的引用标注「待核实」。",
        "- 文献记录到 `文献库.md`。",
        "- 数据、代码、结果保持可复现分离。",
        "- 目录：（待补：文献 / 数据 / 初稿 / 输出 各自的用途）",
    ]


def _render_blank_section() -> list[str]:
    return [
        "## 项目说明",
        "",
        "- 本工作区未预设项目类型；请在了解需求后与用户一起补全本文件。",
        "- 目录职责：（待补）",
        "- 常用命令：（待补）",
    ]


def _managed_overview_body(facts: dict, profile: dict) -> str:
    """受管区正文：不含 ``## 项目概况`` 标题，直接接在已有标题下面。"""
    section = _render_code_section(facts, profile)
    if "## 项目概况" in section:
        section = section[section.index("## 项目概况") + 1:]
    return "\n".join(section).strip("\n")


def render_agents_md(
    *,
    category: str,
    name: str,
    profile: dict | None = None,
    subject: str = "",
    facts: dict | None = None,
    section_body: list[str] | None = None,
    today: str = "",
) -> str:
    """渲染 AGENTS.md 骨架；facts 为空时全部留「（待补）」槽位。

    ``section_body`` 供调用方注入现成的类型正文（学习项目用学科教练模板渲染，
    内容来自 ``core/templates/subjects``，不是本模块能凭空生成的）。给了就不用
    内置的通用小节。

    纯字符串拼接，不读磁盘、不调模型——工作区向导在模型不可用时也要能用。
    """
    profile = profile or {}
    facts = facts or {}

    today = today or datetime.now().strftime("%Y-%m-%d")
    category_name = _CATEGORY_NAMES_CN.get(category, category)
    lines = [
        f"# {_clean(name, 'workspace', 80)}",
        "",
        f"> 本文件由 cili 生成；类别：{category_name}；生成时间：{today}。",
        _MAINTENANCE_NOTE,
        "",
        "## 工作区约定",
        "- 先读本文件，再开始改动。",
        "- 大范围改动前先说明计划；不确定时先问。",
        "- 不要自动执行 git commit / push。",
        "- 工具参数用工作区相对路径；不要用 `../` 跳出工作区。",
        "- 临时文件放 `.cili/tmp/`。",
        "- 成品文档放 `docs/<类型>/`（如 `docs/research/`、`docs/paper/`、`docs/review/`、`docs/diagrams/`、`docs/reports/`），不要散放在根目录。",
    ]

    if section_body is not None:
        lines.extend(["", *section_body])
    elif category == "code":
        # 受管区标记从 create 就写上：否则新建的产物在第一次 refresh 时
        # 会先被当成「无标记旧文件」追加一节，产生一次无意义的改动。
        lines.extend([
            "", "## 项目概况", "",
            START_MARK.format(section="project-overview"),
            _managed_overview_body(facts, profile),
            END_MARK.format(section="project-overview"),
            *_unmanaged_tail_section(),
        ])

    elif category == "study":
        lines.extend(["", *_render_study_section(profile, subject)])
    elif category == "office":
        lines.extend(["", *_render_office_section(profile)])
    elif category == "research":
        lines.extend(["", *_render_research_section(profile)])
    else:
        lines.extend(["", *_render_blank_section()])

    return "\n".join(lines) + "\n"
