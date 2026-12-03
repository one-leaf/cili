"""Build an anatomy figure and run the geometry audit.

Usage:
    python scripts/build.py build.js figure.html [--theme dark|light]
        [--audit|--no-audit] [--json] [--base URL] [--browser PATH] [--timeout 120]

The figure is a browser ES module exporting ``build({ theme })`` and returning
``{ html, audit }``. Python only loads it into a headless browser on the cili
origin, saves the HTML and prints the audit. No Node.js is required.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import quote

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _browser  # noqa: E402


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build an anatomy figure.")
    parser.add_argument("build_js", help="browser ES module exporting build()")
    parser.add_argument("out_html", help="output standalone HTML")
    parser.add_argument("--theme", choices=("dark", "light"), default="dark")
    parser.add_argument("--audit", action=argparse.BooleanOptionalAction, default=True,
                        help="run the geometry audit (default: on)")
    parser.add_argument("--json", action="store_true",
                        help="print a one-line machine-readable result")
    parser.add_argument("--base", default=None, help="override cili origin")
    parser.add_argument("--browser", default=None, help="override browser executable")
    parser.add_argument("--timeout", type=int, default=120, help="build timeout in seconds")
    return parser.parse_args(argv)


def _module_source(build_source: str, theme: str) -> str:
    return (
        build_source
        + "\n;\ntry {\n"
        + f"  globalThis.__anatomyResult = await build({{ theme: {json.dumps(theme)} }});\n"
        + "} catch (error) {\n"
        + "  globalThis.__anatomyError = String((error && error.stack) || error);\n"
        + "}\n"
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    build_js = Path(args.build_js).resolve()
    out_html = Path(args.out_html).resolve()

    if not build_js.is_file():
        print(f"build: 找不到 build.js：{build_js}", file=sys.stderr)
        return 1
    source = build_js.read_text(encoding="utf-8-sig")

    console_errors: list[str] = []

    def report_console() -> None:
        for message in console_errors:
            print(f"console: {message}", file=sys.stderr)

    try:
        base = _browser.resolve_base(args.base)
        blank = f"{base}{_browser.BLANK_URL}?base={quote(base, safe='')}"
        with _browser.open_page(base, args.browser) as page:
            page.on("console", lambda msg: console_errors.append(msg.text)
                    if msg.type == "error" else None)
            page.goto(blank, wait_until="load")
            page.add_script_tag(type="module", content=_module_source(source, args.theme))
            page.wait_for_function(
                "() => window.__anatomyResult !== undefined || window.__anatomyError !== undefined",
                timeout=args.timeout * 1000,
            )
            error = page.evaluate("window.__anatomyError")
            if error:
                report_console()
                print(f"build: build.js 抛出异常\n{error}", file=sys.stderr)
                return 1
            result = page.evaluate("window.__anatomyResult")
    except _browser.BrowserUnavailable as exc:
        report_console()
        print(f"build: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # 浏览器超时、页面异常等统一给出可读错误
        report_console()
        print(f"build: 构建失败：{exc}", file=sys.stderr)
        return 1

    if not isinstance(result, dict) or not isinstance(result.get("html"), str):
        print("build: build.js 必须返回 { html, audit }", file=sys.stderr)
        return 1
    if "audit" not in result:
        print("build: build.js 必须返回 audit；没有几何审计时显式返回 null", file=sys.stderr)
        return 1

    audit = result["audit"]
    if audit is None:
        skipped = True
        count = 0
        report = ""
    elif (
        isinstance(audit, dict)
        and isinstance(audit.get("failures"), int)
        and not isinstance(audit.get("failures"), bool)
        and audit["failures"] >= 0
    ):
        skipped = False
        count = audit["failures"]
        report = str(audit.get("report") or "")
    else:
        print("build: audit 必须是 null 或 { failures: 整数, report }", file=sys.stderr)
        return 1

    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(result["html"], encoding="utf-8")

    failed = bool(args.audit and count)
    status = "skipped" if skipped else ("failed" if count else "passed")
    if args.json:
        print(json.dumps({
            "ok": not failed,
            "output": str(out_html),
            "audit": status,
            "failures": count,
            "report": report,
            "console": console_errors,
        }, ensure_ascii=False))
    else:
        if report:
            print(report)
        report_console()
        if args.audit:
            if skipped:
                print("audit skipped (build.js returned null)")
            else:
                print("audit passed" if not count
                      else f"audit failed: {count} problems")
        print(f"wrote {out_html}")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
