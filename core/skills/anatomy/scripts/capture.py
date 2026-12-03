"""Capture screenshots of a built anatomy figure.

Usage:
    python scripts/capture.py figure.html --out shots/desk.png [options]

Options mirror the upstream capture.mjs: --width, --height, --scale, --wait,
--select, --zoom x,y,w,h, --zoom-scale, --hover fx,fy, --key a,b, --times,
--reduced, --theme, --no-webgl.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _browser  # noqa: E402


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Capture a figure screenshot.")
    parser.add_argument("target", help="built HTML file or URL")
    parser.add_argument("--out", default="capture.png")
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=1000)
    parser.add_argument("--scale", type=float, default=2)
    parser.add_argument("--wait", type=int, default=2500)
    parser.add_argument("--select", default=None)
    parser.add_argument("--zoom", default=None, help="x,y,w,h in CSS px")
    parser.add_argument("--zoom-scale", type=float, default=4)
    parser.add_argument("--hover", default=None, help="fx,fy")
    parser.add_argument("--key", default=None, help="comma separated keys")
    parser.add_argument("--times", default=None, help="comma separated delays in ms")
    parser.add_argument("--reduced", action="store_true")
    parser.add_argument("--theme", choices=("dark", "light"), default=None)
    parser.add_argument("--no-webgl", action="store_true")
    parser.add_argument("--browser", default=None)
    return parser.parse_args(argv)


def _numbers(text: str | None, count: int) -> list[float] | None:
    if not text:
        return None
    values = [float(part) for part in text.split(",")]
    if len(values) != count:
        raise SystemExit(f"需要 {count} 个数字，收到：{text}")
    return values


def _box(page, selector: str | None, width: int, height: int) -> dict:
    if selector:
        box = page.locator(selector).first.bounding_box()
        if box:
            return box
    return {"x": 0, "y": 0, "width": width, "height": height}


def _shoot(page, out: Path, selector: str | None, zoom: list[float] | None,
           origin: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    if zoom:
        x, y, width, height = zoom
        page.screenshot(path=str(out), clip={
            "x": origin["x"] + x, "y": origin["y"] + y, "width": width, "height": height,
        })
    elif selector:
        page.locator(selector).first.screenshot(path=str(out))
    else:
        page.screenshot(path=str(out))


def main(argv: list[str] | None = None) -> int:
    args = _parse(list(sys.argv[1:] if argv is None else argv))
    zoom = _numbers(args.zoom, 4)
    hover = _numbers(args.hover, 2)
    times = [int(v) for v in (args.times or "").split(",") if v.strip()]
    out = Path(args.out).resolve()

    errors: list[str] = []
    try:
        with _browser.open_page(
            None, args.browser, width=args.width, height=args.height,
            scale=args.zoom_scale if zoom else args.scale,
            reduced=args.reduced, theme=args.theme, no_webgl=args.no_webgl,
        ) as page:
            page.on("console", lambda msg: errors.append(f"console: {msg.text}")
                    if msg.type == "error" else None)
            page.on("pageerror", lambda exc: errors.append(f"exception: {exc}"))
            page.goto(_browser.target_url(args.target), wait_until="load")
            if args.theme:
                page.evaluate("theme => { document.body.dataset.theme = theme; }", args.theme)
            selector = args.select
            if selector is None and page.locator(".iso-plate").count():
                selector = ".iso-plate"
            page.wait_for_timeout(args.wait)
            origin = _box(page, selector, args.width, args.height)
            if hover:
                page.mouse.move(
                    origin["x"] + hover[0] * origin["width"],
                    origin["y"] + hover[1] * origin["height"],
                    steps=10,
                )
            if args.key:
                focus = page.locator('[tabindex="0"]').first
                if focus.count():
                    focus.focus()
                for key in args.key.split(","):
                    page.keyboard.press("," if key == "Comma" else key)
            _shoot(page, out, selector, zoom, origin)
            stem = out.stem
            started = time.monotonic()
            for delay in times:
                # Delays are measured from the first shot, not from each other.
                remaining = delay / 1000 - (time.monotonic() - started)
                if remaining > 0:
                    page.wait_for_timeout(int(remaining * 1000))
                _shoot(page, out.with_name(f"{stem}-{delay}.png"), selector, zoom, origin)
            sideways = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth")
            if zoom:
                print(f"shot {out} · clip {origin['x'] + zoom[0]:.0f},"
                      f"{origin['y'] + zoom[1]:.0f} {zoom[2]:.0f}x{zoom[3]:.0f} "
                      f"at {args.zoom_scale:g}x")
            else:
                print(f"shot {out} · clip {origin['x']:.0f},{origin['y']:.0f} "
                      f"{origin['width']:.0f}x{origin['height']:.0f}")
            if sideways:
                print("warning: page scrolls sideways")
    except _browser.BrowserUnavailable as exc:
        print(f"capture: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"capture: {exc}", file=sys.stderr)
        return 1

    for message in errors:
        print(message)
        print(message, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
