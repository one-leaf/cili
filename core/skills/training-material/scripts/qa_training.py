"""培训材料质检：plan 规则检查 + 浏览器溢出检查 + 逐页截图。

用法：
    python qa_training.py --plan plan.json --html out.html --out .cili/tmp/training/slug

有 blocker 时退出码为 1；报告写到 <out>/report.json。
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

# 节点文字上限（汉字字数，与 references/training-plan.md 一致）
LIMITS = {
    "root": {"name": 14, "sub": 14},
    "branch": {"name": 6, "sub": 14},
    "leaf": {"name": 8, "sub": 16},
}

MAX_BYTES = 15 * 1024 * 1024
EXTERNAL_RE = re.compile(r"""(?:src|href)\s*=\s*["']https?://|url\(\s*["']?https?://""", re.I)
SECTION_PREFIX_RE = re.compile(r"^\s*\d+\s*节\s*·")
SPACED_ARROW_RE = re.compile(r"\s→\s|\s←\s")


def char_width(ch: str, font_size: float) -> float:
    """估算字符宽度（与 render_mindmap.py 保持一致）。"""
    if "一" <= ch <= "鿿" or "　" <= ch <= "〿" or "＀" <= ch <= "￯":
        return font_size
    if ch in "→←↑↓":
        return font_size
    if ch.isascii() and ch.isalnum():
        return font_size * 0.55
    if ch == " ":
        return font_size * 0.35
    return font_size * 0.6


def text_units(text: str) -> float:
    """按汉字宽度折算字数（英文/数字算半个字），用于对照文字上限。"""
    return sum(char_width(ch, 1.0) for ch in text)


def iter_nodes(plan: dict[str, Any]):
    """按页面顺序产出 (path, kind, node, detail)。"""
    meta = plan.get("meta") or {}
    root = meta.get("root") or {}
    yield "meta.root", "root", root, root.get("detail") or {}
    for i, branch in enumerate(plan.get("branches") or []):
        yield f"branches[{i}]", "branch", branch, branch.get("detail") or {}
        for j, leaf in enumerate(branch.get("leaves") or []):
            yield f"branches[{i}].leaves[{j}]", "leaf", leaf, leaf.get("detail") or {}


def check_plan(plan: dict[str, Any]) -> tuple[list[str], list[str]]:
    blockers: list[str] = []
    warnings: list[str] = []
    if plan.get("schema_version") != "1.0":
        blockers.append(f"schema_version 必须是 \"1.0\"，收到：{plan.get('schema_version')!r}")
    if plan.get("template") != "business-v1":
        blockers.append(f"template 必须是 \"business-v1\"，收到：{plan.get('template')!r}")
    title = (plan.get("meta") or {}).get("title")
    if not title:
        blockers.append("缺少 meta.title")
    elif text_units(str(title)) > 20:
        warnings.append(f"meta.title 偏长（{text_units(str(title)):.0f} 字），顶栏可能换行")
    branches = plan.get("branches") or []
    if not branches:
        blockers.append("branches 至少需要一个分支")
    elif len(branches) > 5:
        warnings.append(f"分支数 {len(branches)} 个，建议 2–5 个，脑图会变高")
    for i, branch in enumerate(branches):
        leaves = branch.get("leaves") or []
        if len(leaves) > 6:
            warnings.append(f"branches[{i}] 有 {len(leaves)} 个叶子，建议 ≤6 个，考虑拆分支")

    for path, kind, node, detail in iter_nodes(plan):
        for field, max_units in LIMITS[kind].items():
            value = str(node.get(field) or "")
            if value and text_units(value) > max_units:
                label = "副标题" if field == "sub" else "标题"
                blockers.append(f"{path}.{field} {label}超长（折算 {text_units(value):.1f} 字 > {max_units} 字）：{value}")
        sub = str(node.get("sub") or "")
        if kind == "leaf" and not sub.strip():
            warnings.append(f"{path} 叶子节点缺少副标题，建议补一句话结论")
        if SECTION_PREFIX_RE.match(sub):
            blockers.append(f"{path}.sub 不要加「X 节·」前缀：{sub}")
        if SPACED_ARROW_RE.search(sub):
            warnings.append(f"{path}.sub 箭头两侧有空格，建议用紧凑箭头：{sub}")
        if not str(detail.get("scenario") or "").strip():
            blockers.append(f"{path}.detail.scenario 为空")
        if kind == "leaf" and not any(detail.get(k) for k in ("fields", "steps", "flow", "relation", "note")):
            warnings.append(f"{path} 详情页只有场景说明，内容偏少")

    ids: list[str] = []
    for _, _, node, _ in iter_nodes(plan):
        if node.get("id"):
            ids.append(str(node["id"]))
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        blockers.append("节点 id 重复：" + ", ".join(dupes))
    return blockers, warnings


def check_html(html_text: str, size: int, plan: dict[str, Any] | None) -> tuple[list[str], list[str], int]:
    blockers: list[str] = []
    warnings: list[str] = []
    if size > MAX_BYTES:
        blockers.append(f"文件过大：{size / 1024 / 1024:.1f}MB（上限 15MB）")
    elif size > 10 * 1024 * 1024:
        warnings.append(f"文件偏大：{size / 1024 / 1024:.1f}MB（预览可能较慢）")
    if EXTERNAL_RE.search(html_text):
        blockers.append("存在外部 http(s) 资源引用，违反离线要求")
    leftovers = sorted(set(re.findall(r"\{\{[A-Z_]+\}\}", html_text)))
    if leftovers:
        blockers.append("模板槽位未替换：" + ", ".join(leftovers[:8]))
    if 'id="mapView"' not in html_text:
        blockers.append("没有找到脑图视图（#mapView）")
    if "window.TRAINING_MAP" not in html_text:
        blockers.append("没有找到节点导航数据（window.TRAINING_MAP）")

    pages = html_text.count('class="detail-page"')
    if plan is not None:
        expected = sum(1 for _ in iter_nodes(plan))
        if pages != expected:
            blockers.append(f"详情页数量不符：HTML {pages} 页，plan {expected} 个节点")
    return blockers, warnings, pages


def run_browser(html_path: Path, out_dir: Path) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    blockers: list[str] = []
    warnings: list[str] = []
    pages_report: list[dict[str, Any]] = []
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return blockers, [f"Playwright 不可用，跳过浏览器检查：{exc}"], pages_report

    out_dir.mkdir(parents=True, exist_ok=True)
    uri = html_path.resolve().as_uri()
    try:
        with sync_playwright() as p:
            browser = None
            for kwargs in ({"channel": "chrome"}, {"args": ["--allow-file-access-from-files"]}):
                try:
                    browser = p.chromium.launch(headless=True, **kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
            page.goto(uri, wait_until="load")
            page.wait_for_function("window.TRAINING_READY === true", timeout=15000)
            page.wait_for_timeout(300)

            overflows = page.evaluate(
                """() => {
                  const out = [];
                  document.querySelectorAll('#mapView g.nd').forEach((g) => {
                    const box = g.querySelector('.nd-box');
                    if (!box) return;
                    const b = box.getBBox();
                    g.querySelectorAll('text').forEach((t) => {
                      const r = t.getBBox();
                      if (!r.width) return;
                      if (r.x < b.x - 1 || r.x + r.width > b.x + b.width + 1 ||
                          r.y < b.y - 1 || r.y + r.height > b.y + b.height + 1) {
                        out.push(g.getAttribute('data-node') + ' · ' + (t.textContent || '').trim());
                      }
                    });
                  });
                  return out;
                }"""
            )
            for item in overflows:
                blockers.append("节点文字溢出：" + item)

            page.locator("#mapView").screenshot(path=str(out_dir / "map.png"))

            ids = page.evaluate(
                "() => Array.from(document.querySelectorAll('.detail-page')).map(p => p.getAttribute('data-id'))"
            )
            for i, node_id in enumerate(ids):
                page.evaluate("(id) => window.showDetail(id)", node_id)
                page.wait_for_timeout(650)  # 等 slideUp 动画结束再截图
                info = page.evaluate(
                    """() => {
                      const active = document.querySelector('.detail-page.active');
                      return {
                        activeId: active ? active.getAttribute('data-id') : null,
                        crumb: (document.getElementById('crumbPath') || {}).textContent || '',
                        navIndex: (document.getElementById('navIndex') || {}).textContent || '',
                        sections: active ? active.querySelectorAll('.detail-section').length : 0,
                      };
                    }"""
                )
                if info["activeId"] != node_id:
                    blockers.append(f"详情页无法打开：{node_id}")
                    continue
                if info["sections"] == 0:
                    warnings.append(f"详情页只有一个场景说明：{node_id}")
                info.update({"page": i + 1, "id": node_id})
                pages_report.append(info)
                page.screenshot(path=str(out_dir / f"page-{i + 1:02d}.png"))

            page.evaluate("() => window.goBack()")
            page.wait_for_timeout(120)
            if not page.evaluate("() => !document.getElementById('mapView').classList.contains('hidden')"):
                blockers.append("返回脑图失败")
            browser.close()
    except Exception as exc:
        blockers.append(f"浏览器质检失败：{exc}")
    return blockers, warnings, pages_report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", default="")
    parser.add_argument("--html", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--skip-browser", action="store_true")
    args = parser.parse_args()

    html_path = Path(args.html).resolve()
    out_dir = Path(args.out).resolve()
    if not html_path.is_file():
        print(json.dumps({"ok": False, "blockers": [f"HTML 不存在：{html_path}"]}, ensure_ascii=False))
        return 1

    blockers: list[str] = []
    warnings: list[str] = []
    report: dict[str, Any] = {}

    plan = None
    if args.plan:
        plan_path = Path(args.plan).resolve()
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            b, w = check_plan(plan)
            blockers.extend(b)
            warnings.extend(w)
        except Exception as exc:
            blockers.append(f"plan 无法读取：{exc}")

    html_text = html_path.read_text(encoding="utf-8", errors="replace")
    size = html_path.stat().st_size
    b, w, pages = check_html(html_text, size, plan)
    blockers.extend(b)
    warnings.extend(w)
    report["detail_pages"] = pages

    if not args.skip_browser:
        b, w, detail_pages = run_browser(html_path, out_dir)
        blockers.extend(b)
        warnings.extend(w)
        report["pages"] = detail_pages

    report.update({
        "ok": not blockers,
        "html": str(html_path),
        "bytes": size,
        "blockers": blockers,
        "warnings": warnings,
        "screenshots": sorted(str(p) for p in out_dir.glob("*.png")),
    })
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
