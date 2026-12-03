"""Check that every texture line in a built figure ends on something.

Usage:
    python scripts/lines.py figure.html [--out shots/lines.png]
        [--select css] [--tolerance 1] [--wait 1500]

Every open subpath of every .iso-line must end on another stroke, a dot or an
outline within the tolerance (viewBox px), or under a fill painted later.
Exits 1 if any end floats; --out marks the failures with rings.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _browser  # noqa: E402


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check line ends.")
    parser.add_argument("target", help="built HTML file or URL")
    parser.add_argument("--out", default=None, help="write a marked PNG")
    parser.add_argument("--select", default=None)
    parser.add_argument("--tolerance", type=float, default=1)
    parser.add_argument("--wait", type=int, default=1500)
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=1100)
    parser.add_argument("--scale", type=float, default=1)
    parser.add_argument("--reduced", action="store_true")
    parser.add_argument("--browser", default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(list(sys.argv[1:] if argv is None else argv))
    out = Path(args.out).resolve() if args.out else None

    try:
        with _browser.open_page(
            None, args.browser, width=args.width, height=args.height,
            scale=args.scale, reduced=args.reduced,
        ) as page:
            page.goto(_browser.target_url(args.target), wait_until="load")
            page.wait_for_timeout(args.wait)
            result = _browser.check_line_ends(
                page, select=args.select, tolerance=args.tolerance, show=bool(out))
            if not result:
                print("lines: the check did not run")
                return 1
            problems = result.get("problems") or []
            print(f"line ends: {len(problems)} of {result.get('ends', 0)} ends on "
                  f"{result.get('lines', 0)} lines float")
            for problem in problems:
                gap = problem.get("gap")
                where = "nothing nearby" if gap is None else f"{gap:.2f} px from anything"
                print(f"  {problem.get('what')}  {problem.get('end')}  {where}"
                      f"  at card {problem.get('at')}  length {problem.get('length')}")
            if out:
                out.parent.mkdir(parents=True, exist_ok=True)
                selector = args.select or (".iso-plate"
                                           if page.locator(".iso-plate").count() else None)
                if selector:
                    page.locator(selector).first.screenshot(path=str(out))
                else:
                    page.screenshot(path=str(out))
                page.evaluate("document.querySelector('[data-line-ends]')?.remove()")
                print(f"shot {out}")
    except _browser.BrowserUnavailable as exc:
        print(f"lines: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"lines: {exc}", file=sys.stderr)
        return 1

    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
