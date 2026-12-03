"""Print a built figure to PDF.

Usage:
    python scripts/print.py figure.html figure-a4.pdf [--paper A4|Letter] [--wait 1500]

The first version prints the page as a plain A4 sheet; the upstream
poster/drawing/detailed layouts are not ported yet.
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
    parser = argparse.ArgumentParser(description="Print a figure to PDF.")
    parser.add_argument("target", help="built HTML file or URL")
    parser.add_argument("output", help="output PDF path")
    parser.add_argument("--paper", choices=("A4", "Letter"), default="A4")
    parser.add_argument("--wait", type=int, default=1500)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=1000)
    parser.add_argument("--browser", default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(list(sys.argv[1:] if argv is None else argv))
    output = Path(args.output).resolve()

    try:
        with _browser.open_page(
            None, args.browser, width=args.width, height=args.height,
        ) as page:
            page.goto(_browser.target_url(args.target), wait_until="load")
            page.wait_for_timeout(args.wait)
            page.emulate_media(media="print")
            output.parent.mkdir(parents=True, exist_ok=True)
            page.pdf(
                path=str(output),
                format=args.paper,
                print_background=True,
                margin={"top": "12mm", "bottom": "12mm", "left": "10mm", "right": "10mm"},
            )
    except _browser.BrowserUnavailable as exc:
        print(f"print: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"print: {exc}", file=sys.stderr)
        return 1

    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
