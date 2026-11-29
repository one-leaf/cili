"""把培训脑图 plan JSON 渲染成单文件 HTML。

用法：
    python render_mindmap.py plan.json out.html

设计：模型只写 plan JSON；本脚本负责 SVG 布局、节点文字截断、详情页渲染、
模板拼装。产物无外部依赖，双击即可离线打开。
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
TEMPLATE_DIR = SKILL_DIR / "templates" / "business-v1"

SCHEMA_VERSION = "1.0"
TEMPLATE = "business-v1"

# 布局常量：三列严格对齐，组内等距、组间留白
LEAF_W, LEAF_H, LEAF_GAP = 300, 56, 14
BR_W, BR_H = 220, 60
ROOT_W, ROOT_H = 240, 56
GROUP_GAP = 30
X_ROOT, X_BR, X_LEAF = 20, 320, 600
TOP = 18
RIGHT_PAD = 30
BOTTOM_PAD = 90

NOTE_TONES = {"success", "warning", "info"}
NOTE_ICONS = {"success": "✔", "warning": "⚠", "info": "ℹ"}


class PlanError(Exception):
    """Plan 结构不合法：直接中止渲染并给出可修复的路径。"""


# ============ 文字宽度 ============


def char_width(ch: str, font_size: float) -> float:
    """估算字符宽度（与 qa_training.py 保持一致）。"""
    if "一" <= ch <= "鿿" or "　" <= ch <= "〿" or "＀" <= ch <= "￯":
        return font_size
    if ch in "→←↑↓":
        return font_size
    if ch.isascii() and (ch.isalnum()):
        return font_size * 0.55
    if ch == " ":
        return font_size * 0.35
    return font_size * 0.6


def text_width(text: str, font_size: float) -> float:
    return sum(char_width(ch, font_size) for ch in text)


def fit_text(text: str, max_width: float, font_size: float) -> str:
    """超宽文字截断并加省略号；未超宽原样返回。"""
    text = (text or "").strip()
    if text_width(text, font_size) <= max_width:
        return text
    out = ""
    for ch in text:
        if text_width(out + ch + "…", font_size) > max_width:
            break
        out += ch
    return (out or text[:1]) + "…"


# ============ 转义与内容 ============


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def inline(text: Any) -> str:
    """转义文本，仅支持 **加粗** 一种标记。"""
    raw = "" if text is None else str(text)
    parts = raw.split("**")
    out = [esc(parts[0])]
    for i, part in enumerate(parts[1:], start=1):
        out.append(f"<strong>{esc(part)}</strong>" if i % 2 == 1 else esc(part))
    return "".join(out)


def require(value: Any, path: str, what: str = "字段") -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise PlanError(f"缺少{what}：{path}")
    return value


def require_detail(node: dict[str, Any], path: str) -> dict[str, Any]:
    detail = node.get("detail")
    if not isinstance(detail, dict):
        raise PlanError(f"{path}.detail 必须是对象")
    require(detail.get("scenario"), f"{path}.detail.scenario")

    for field in ("fields", "steps", "flow"):
        value = detail.get(field)
        if value is not None and (
            not isinstance(value, list) or not all(isinstance(v, (str, int, float)) for v in value)
        ):
            raise PlanError(f"{path}.detail.{field} 必须是字符串数组")
    for field in ("note", "relation", "rule"):
        value = detail.get(field)
        if value is not None and not isinstance(value, dict):
            raise PlanError(f"{path}.detail.{field} 必须是对象")

    highlight = detail.get("field_highlight")
    if highlight is not None:
        if not isinstance(highlight, list) or not all(isinstance(v, int) for v in highlight):
            raise PlanError(f"{path}.detail.field_highlight 必须是整数数组")
        field_count = len(detail.get("fields") or [])
        if any(v < 0 or v >= field_count for v in highlight):
            raise PlanError(f"{path}.detail.field_highlight 下标超出 fields 范围")
    if detail.get("category") is not None and not isinstance(detail["category"], str):
        raise PlanError(f"{path}.detail.category 必须是字符串")
    return detail


# ============ 布局 ============


def compute_positions(branches: list[dict[str, Any]]) -> dict[str, Any]:
    """返回分支坐标、叶子坐标、画布尺寸与根/提示条 Y。"""
    group_heights = [
        len(b["leaves"]) * LEAF_H + (len(b["leaves"]) - 1) * LEAF_GAP
        for b in branches
    ]
    group_tops: list[float] = []
    y = TOP
    for h in group_heights:
        group_tops.append(y)
        y += h + GROUP_GAP
    total_h = y - GROUP_GAP + BOTTOM_PAD

    br_pos: list[tuple[dict[str, Any], float]] = []
    leaves_pos: list[tuple[dict[str, Any], float, int]] = []
    for i, branch in enumerate(branches):
        gtop = group_tops[i]
        gh = group_heights[i]
        branch_y = gtop + gh / 2 - BR_H / 2
        br_pos.append((branch, branch_y))
        for j, leaf in enumerate(branch["leaves"]):
            leaves_pos.append((leaf, gtop + j * (LEAF_H + LEAF_GAP), i))

    first_center = br_pos[0][1] + BR_H / 2
    last_center = br_pos[-1][1] + BR_H / 2
    root_y = (first_center + last_center) / 2 - ROOT_H / 2

    return {
        "br_pos": br_pos,
        "leaves_pos": leaves_pos,
        "width": X_LEAF + LEAF_W + RIGHT_PAD,
        "height": total_h,
        "root_y": root_y,
        "note_y": total_h - BOTTOM_PAD + 18,
    }


def elbow_path(x1: float, y1: float, x2: float, y2: float, radius: float = 10) -> str:
    """正交圆角折线：横-竖-横走线，拐角用 Q 曲线过渡。"""
    sign = 1 if y2 >= y1 else -1
    return (
        f"M{x1} {y1} H{x1 + 20} Q{x1 + 30} {y1} {x1 + 30} {y1 + sign * radius} "
        f"V{y2 - sign * radius} Q{x1 + 30} {y2} {x1 + 40} {y2} H{x2}"
    )


def straight_path(x1: float, y1: float, x2: float) -> str:
    return f"M{x1} {y1} H{x2}"


# ============ SVG 节点 ============


def render_root(root: dict[str, Any], y: float) -> str:
    name = fit_text(root.get("name", ""), ROOT_W - 24, 15)
    lines = [
        '      <g class="clickable nd nd-root" data-node="root" onclick="showDetail(\'root\')">',
        f'        <rect class="nd-box" x="{X_ROOT}" y="{y:.1f}" width="{ROOT_W}" height="{ROOT_H}" rx="12"/>',
        f'        <text class="th nd-title" x="{X_ROOT + ROOT_W / 2}" y="{y + 21:.1f}" '
        f'text-anchor="middle" dominant-baseline="central">{esc(name)}</text>',
    ]
    if root.get("sub"):
        sub = fit_text(root["sub"], ROOT_W - 24, 12)
        lines.append(
            f'        <text class="ts nd-sub" x="{X_ROOT + ROOT_W / 2}" y="{y + 40:.1f}" '
            f'text-anchor="middle" dominant-baseline="central">{esc(sub)}</text>'
        )
    lines.append("      </g>")
    return "\n".join(lines)


def render_branch(branch: dict[str, Any], y: float, idx: int) -> str:
    cls = "nd-b1" if idx % 2 == 0 else "nd-b2"
    name = fit_text(branch.get("name", ""), BR_W - 62, 15)
    lines = [
        f'      <g class="clickable nd {cls}" data-node="{esc(branch["_id"])}" '
        f'onclick="showDetail(\'{esc(branch["_id"])}\')">',
        f'        <rect class="nd-box" x="{X_BR}" y="{y:.1f}" width="{BR_W}" height="{BR_H}" rx="12"/>',
        f'        <text x="{X_BR + 22}" y="{y + 26:.1f}" dominant-baseline="central" font-size="16">'
        f'{esc(branch.get("icon", "•"))}</text>',
        f'        <text class="th nd-title" x="{X_BR + 50}" y="{y + 26:.1f}" '
        f'dominant-baseline="central">{esc(name)}</text>',
    ]
    if branch.get("sub"):
        sub = fit_text(branch["sub"], BR_W - 36, 12)
        lines.append(
            f'        <text class="ts nd-sub" x="{X_BR + 22}" y="{y + 45:.1f}" '
            f'dominant-baseline="central">{esc(sub)}</text>'
        )
    lines.append("      </g>")
    return "\n".join(lines)


def render_leaf(leaf: dict[str, Any], y: float, color_idx: int) -> str:
    cls = f"nd-l{(color_idx % 2) + 1}"
    name = fit_text(leaf.get("name", ""), LEAF_W - 58, 15)
    lines = [
        f'      <g class="clickable nd {cls}" data-node="{esc(leaf["_id"])}" '
        f'onclick="showDetail(\'{esc(leaf["_id"])}\')">',
        f'        <rect class="nd-box" x="{X_LEAF}" y="{y:.1f}" width="{LEAF_W}" height="{LEAF_H}" rx="10"/>',
        f'        <rect class="nd-bar" x="{X_LEAF + 2}" y="{y + 8:.1f}" width="4" height="40" rx="2"/>',
        f'        <text x="{X_LEAF + 20}" y="{y + 23:.1f}" dominant-baseline="central" font-size="15">'
        f'{esc(leaf.get("icon", "•"))}</text>',
        f'        <text class="th nd-title" x="{X_LEAF + 46}" y="{y + 23:.1f}" '
        f'dominant-baseline="central">{esc(name)}</text>',
    ]
    if leaf.get("sub"):
        sub = fit_text(leaf["sub"], LEAF_W - 34, 12)
        lines.append(
            f'        <text class="ts nd-sub" x="{X_LEAF + 20}" y="{y + 41:.1f}" '
            f'dominant-baseline="central">{esc(sub)}</text>'
        )
    lines.append("      </g>")
    return "\n".join(lines)


def build_svg(plan: dict[str, Any]) -> str:
    assign_ids(plan)
    root = plan["meta"]["root"]
    branches = plan["branches"]
    pos = compute_positions(branches)

    root_cy = pos["root_y"] + ROOT_H / 2
    edges: list[str] = []
    for branch, branch_y in pos["br_pos"]:
        edges.append(
            f'        <path class="edge" d="{elbow_path(X_ROOT + ROOT_W, root_cy, X_BR, branch_y + BR_H / 2)}"/>'
        )
    for i, (branch, branch_y) in enumerate(pos["br_pos"]):
        branch_cy = branch_y + BR_H / 2
        for leaf, leaf_y, branch_idx in pos["leaves_pos"]:
            if branch_idx != i:
                continue
            leaf_cy = leaf_y + LEAF_H / 2
            if abs(branch_cy - leaf_cy) < 2:
                edges.append(f'        <path class="edge" d="{straight_path(X_BR + BR_W, branch_cy, X_LEAF)}"/>')
            else:
                edges.append(
                    f'        <path class="edge" d="{elbow_path(X_BR + BR_W, branch_cy, X_LEAF, leaf_cy)}"/>'
                )

    out = [
        f'    <svg viewBox="0 0 {pos["width"]} {pos["height"]}" role="img" preserveAspectRatio="xMidYMid meet">',
        f'      <title>{esc(plan["meta"].get("title", ""))}</title>',
        "",
        "      <!-- 正交圆角折线连接：横-竖-横，拐角圆弧过渡，三列严格对齐 -->",
        '      <g fill="none" stroke-width="1.5" stroke-linecap="round">',
        *edges,
        "      </g>",
        "",
        "      <!-- 根节点 -->",
        render_root(root, pos["root_y"]),
    ]
    for i, (branch, branch_y) in enumerate(pos["br_pos"]):
        out.append("")
        out.append(f'      <!-- 分支：{esc(branch.get("name", ""))} -->')
        out.append(render_branch(branch, branch_y, i))
        out.append("")
        out.append("      <!-- 分支叶子 -->")
        for leaf, leaf_y, branch_idx in pos["leaves_pos"]:
            if branch_idx == i:
                out.append(render_leaf(leaf, leaf_y, i))

    note = plan["meta"].get("scope_note")
    if note:
        note_x = 60
        note_w = pos["width"] - 120
        out.append("")
        out.append("      <!-- 底部口径提示条 -->")
        out.append(f'      <g class="map-note"><rect x="{note_x}" y="{pos["note_y"]:.1f}" '
                   f'width="{note_w}" height="34" rx="8"/>')
        out.append(f'        <text x="{pos["width"] / 2:.1f}" y="{pos["note_y"] + 17:.1f}" '
                   f'text-anchor="middle" dominant-baseline="central">{esc(fit_text(note, note_w - 40, 13))}</text>')
        out.append("      </g>")
    out.append("    </svg>")
    return "\n".join(out)


# ============ 详情页 ============


def render_note(note: Any) -> str:
    if not note:
        return ""
    tone = note.get("tone", "info")
    if tone not in NOTE_TONES:
        raise PlanError(f"note.tone 只能是 {'/'.join(sorted(NOTE_TONES))}，收到：{tone}")
    text = note.get("text", "")
    if not str(text).strip():
        return ""
    return (
        '<div class="detail-section"><h3><span class="sec-icon orange">!</span>重点提醒</h3>'
        f'<div class="note-box {tone}"><span class="note-icon">{NOTE_ICONS[tone]}</span>'
        f'<div class="note-text">{inline(text)}</div></div></div>'
    )


def render_fields(detail: dict[str, Any], icon_cls: str) -> str:
    fields = [str(f) for f in (detail.get("fields") or [])]
    if not fields:
        return ""
    highlight = set(detail.get("field_highlight") or [])
    chips = []
    for i, name in enumerate(fields):
        cls = "field-chip highlight" if i in highlight else "field-chip"
        chips.append(f'<div class="{cls}">{esc(name)}</div>')
    body = '<div class="fields-grid">' + "".join(chips) + "</div>"

    rule = detail.get("rule")
    if isinstance(rule, dict) and rule.get("formula"):
        examples = "".join(
            f'<span class="rule-example">{inline(item)}</span>' for item in (rule.get("examples") or [])
        )
        body += (
            '<div class="rule-box">'
            f'<div class="rule-label">{esc(rule.get("label", "规则"))}</div>'
            f'<div class="rule-formula">{esc(rule["formula"])}</div>{examples}</div>'
        )
    return (
        f'<div class="detail-section"><h3><span class="sec-icon {icon_cls}">▤</span>核心字段</h3>'
        f"{body}</div>"
    )


def render_detail_page(entry: dict[str, Any]) -> str:
    """entry: {id, icon, title, crumb, category, tone, detail}"""
    detail = entry["detail"]
    tone = entry["tone"]
    hero_cls = " teal" if tone == "teal" else (" gray" if tone == "gray" else "")
    icon_cls = "teal" if tone == "teal" else "blue"

    parts = [
        f'<section class="detail-page" data-id="{esc(entry["id"])}" '
        f'data-crumb="{esc(entry["crumb"])}">',
        f'<div class="detail-hero{hero_cls}">'
        f'<span class="category-badge">{esc(entry["icon"])} {esc(entry["category"])}</span>'
        f'<h2>{esc(entry["title"])}</h2>'
        f'<div class="scenario">{inline(detail["scenario"])}</div></div>',
    ]

    parts.append(render_fields(detail, icon_cls))

    steps = [str(s) for s in (detail.get("steps") or [])]
    if steps:
        lis = "".join(f"<li>{inline(s)}</li>" for s in steps)
        parts.append(
            f'<div class="detail-section"><h3><span class="sec-icon {icon_cls}">①</span>操作步骤</h3>'
            f'<ol class="step-list{" teal" if tone == "teal" else ""}">{lis}</ol></div>'
        )

    flow = [str(f) for f in (detail.get("flow") or [])]
    if flow:
        chips = ""
        for i, item in enumerate(flow):
            if i:
                chips += '<span class="flow-arrow">→</span>'
            chips += f'<span class="flow-chip">{esc(item)}</span>'
        parts.append(
            '<div class="detail-section"><h3><span class="sec-icon orange">→</span>业务流转</h3>'
            f'<div class="flow-row{" teal" if tone == "teal" else ""}">{chips}</div></div>'
        )

    relation = detail.get("relation")
    if isinstance(relation, dict) and relation.get("text"):
        parts.append(
            '<div class="detail-section"><h3><span class="sec-icon teal">⇄</span>关联业务</h3>'
            '<div class="relation-card">'
            f'<div class="relation-title">{esc(relation.get("title", "关联业务"))}</div>'
            f'<div class="relation-text">{inline(relation["text"])}</div></div></div>'
        )

    parts.append(render_note(detail.get("note")))
    parts.append("</section>")
    return "".join(p for p in parts if p)


# ============ 校验 ============


def validate(plan: dict[str, Any]) -> None:
    if plan.get("schema_version") != SCHEMA_VERSION:
        raise PlanError(f'schema_version 必须是 "{SCHEMA_VERSION}"，收到：{plan.get("schema_version")!r}')
    if plan.get("template") != TEMPLATE:
        raise PlanError(f'template 必须是 "{TEMPLATE}"，收到：{plan.get("template")!r}')

    meta = require(plan.get("meta"), "meta")
    require(meta.get("title"), "meta.title")
    root = require(meta.get("root"), "meta.root")
    require(root.get("name"), "meta.root.name")
    require_detail(root, "meta.root")

    branches = plan.get("branches")
    if not isinstance(branches, list) or not branches:
        raise PlanError("branches 至少需要一个分支")

    seen: set[str] = set(["root"])
    for i, branch in enumerate(branches):
        path = f"branches[{i}]"
        require(branch.get("name"), f"{path}.name")
        require_detail(branch, path)
        branch_id = branch.get("id") or f"b{i + 1}"
        if branch_id in seen:
            raise PlanError(f"节点 id 重复：{branch_id}")
        seen.add(branch_id)

        leaves = branch.get("leaves")
        if not isinstance(leaves, list) or not leaves:
            raise PlanError(f"{path}.leaves 至少需要一个叶子节点")
        for j, leaf in enumerate(leaves):
            leaf_path = f"{path}.leaves[{j}]"
            require(leaf.get("name"), f"{leaf_path}.name")
            require_detail(leaf, leaf_path)
            leaf_id = leaf.get("id") or f"{branch_id}l{j + 1}"
            if leaf_id in seen:
                raise PlanError(f"节点 id 重复：{leaf_id}")
            seen.add(leaf_id)


def assign_ids(plan: dict[str, Any]) -> None:
    seen = {"root"}
    for i, branch in enumerate(plan["branches"]):
        branch["_id"] = branch.get("id") or f"b{i + 1}"
        if branch["_id"] in seen:
            raise PlanError(f"节点 id 重复：{branch['_id']}")
        seen.add(branch["_id"])
        for j, leaf in enumerate(branch["leaves"]):
            leaf["_id"] = leaf.get("id") or f"{branch['_id']}l{j + 1}"
            if leaf["_id"] in seen:
                raise PlanError(f"节点 id 重复：{leaf['_id']}")
            seen.add(leaf["_id"])


# ============ 组装 ============


def build_detail_pages(plan: dict[str, Any]) -> tuple[str, list[str]]:
    meta = plan["meta"]
    root = meta["root"]
    pages: list[str] = []
    leaf_order: list[str] = []

    pages.append(
        render_detail_page({
            "id": "root",
            "icon": root.get("icon", "🧭"),
            "title": root["name"],
            "crumb": root["name"],
            "category": root["detail"].get("category", "培训总览"),
            "tone": "gray",
            "detail": root["detail"],
        })
    )

    for i, branch in enumerate(plan["branches"]):
        tone = "blue" if i % 2 == 0 else "teal"
        branch_id = branch["_id"]
        pages.append(
            render_detail_page({
                "id": branch_id,
                "icon": branch.get("icon", "•"),
                "title": branch["name"],
                "crumb": branch["name"],
                "category": branch["detail"].get("category", f"{branch['name']} · 总览"),
                "tone": tone,
                "detail": branch["detail"],
            })
        )
        total = len(branch["leaves"])
        for j, leaf in enumerate(branch["leaves"]):
            leaf_id = leaf["_id"]
            leaf_order.append(leaf_id)
            pages.append(
                render_detail_page({
                    "id": leaf_id,
                    "icon": leaf.get("icon", "•"),
                    "title": leaf["name"],
                    "crumb": f"{branch['name']} / {leaf['name']}",
                    "category": leaf["detail"].get("category", f"{branch['name']} · {j + 1}/{total}"),
                    "tone": tone,
                    "detail": leaf["detail"],
                })
            )
    return "\n\n".join(pages), leaf_order


def build_html(plan: dict[str, Any]) -> str:
    assign_ids(plan)
    shell = (TEMPLATE_DIR / "shell.html").read_text(encoding="utf-8")
    style = (TEMPLATE_DIR / "shell.css").read_text(encoding="utf-8")
    script = (TEMPLATE_DIR / "shell.js").read_text(encoding="utf-8")

    detail_html, leaf_order = build_detail_pages(plan)
    data = json.dumps({"leafOrder": leaf_order}, ensure_ascii=False).replace("</", "<\\/")
    title = str(plan["meta"]["title"])

    replacements = {
        "{{TITLE}}": esc(title),
        "{{BADGE}}": esc(plan["meta"]["root"].get("icon", "🧭")),
        "{{STYLE}}": style,
        "{{MAP}}": build_svg(plan),
        "{{DETAIL}}": detail_html,
        "{{DATA}}": f"window.TRAINING_MAP = {data};",
        "{{SCRIPT}}": script,
    }
    for slot, value in replacements.items():
        shell = shell.replace(slot, value)
    if "{{" in shell:
        leftovers = sorted({slot for slot in replacements if slot in shell})
        if leftovers:
            raise PlanError("模板槽位未替换：" + ", ".join(leftovers))
    return shell


def main() -> int:
    parser = argparse.ArgumentParser(description="培训互动脑图渲染器")
    parser.add_argument("plan", help="plan JSON 路径")
    parser.add_argument("out", help="输出 HTML 路径")
    args = parser.parse_args()

    plan_path = Path(args.plan).resolve()
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        validate(plan)
        assign_ids(plan)
        html_text = build_html(plan)
    except PlanError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"[error] plan JSON 解析失败：{exc}", file=sys.stderr)
        return 1

    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_text, encoding="utf-8")

    total_leaves = sum(len(b["leaves"]) for b in plan["branches"])
    print(f"[ok] 已生成 {out_path}")
    print(f"  1 根 + {len(plan['branches'])} 分支 + {total_leaves} 叶子 = {1 + len(plan['branches']) + total_leaves} 页")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
