"""Drive a built figure with scripted Playwright actions.

Usage:
    python scripts/drive.py figure.html '[["wait",1200],["move",".iso-plate",0.6,0.5],["shot","shots/hover.png"]]'
    python scripts/drive.py figure.html --actions steps.json

Supported actions: scroll, wait, move, click, drag, key, slow, until, eval,
shot, lines. 3D-only actions (turn, orbit, sheet) are not available.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _browser  # noqa: E402

DEFAULT_SELECTOR = ".iso-plate"
FOCUS_SELECTOR = '[tabindex="0"]'

SLOW_HOOK = """
(() => {
  let factor = 1;
  let virtual = 0;
  const realNow = performance.now.bind(performance);
  let lastReal = realNow();
  // Accumulate a continuous virtual clock so changing the factor never jumps.
  const tick = () => {
    const now = realNow();
    virtual += (now - lastReal) * factor;
    lastReal = now;
  };
  try {
    Object.defineProperty(performance, "now", {
      configurable: true,
      value: () => { tick(); return virtual; },
    });
  } catch (error) { /* keep the real clock */ }
  const realRaf = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = (callback) =>
    realRaf(() => { tick(); callback(virtual); });
  window.__anatomySetSlow = (value) => { tick(); factor = value; };
})();
"""


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Drive a figure with actions.")
    parser.add_argument("target", help="built HTML file or URL")
    parser.add_argument("actions", nargs="?", default=None, help="JSON action array")
    parser.add_argument("--actions", dest="actions_file", default=None)
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=1100)
    parser.add_argument("--scale", type=float, default=1)
    parser.add_argument("--reduced", action="store_true")
    parser.add_argument("--theme", choices=("dark", "light"), default=None)
    parser.add_argument("--no-webgl", action="store_true")
    parser.add_argument("--preload", default=None)
    parser.add_argument("--browser", default=None)
    return parser.parse_args(argv)


def _selector(selector: str | None, default: str = DEFAULT_SELECTOR) -> str:
    return selector or default


def _point(page, selector: str | None, fx: float = 0.5, fy: float = 0.5) -> tuple[float, float]:
    box = page.locator(_selector(selector)).first.bounding_box()
    if not box:
        raise RuntimeError(f"找不到元素：{_selector(selector)}")
    return box["x"] + fx * box["width"], box["y"] + fy * box["height"]


def _shot(page, out: str, selector: str | None, region: list[float] | None) -> None:
    path = Path(out).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if region:
        x, y, width, height = region
        if selector:
            box = page.locator(selector).first.bounding_box()
            if not box:
                raise RuntimeError(f"找不到元素：{selector}")
            x, y = box["x"] + x, box["y"] + y
        page.screenshot(path=str(path), clip={
            "x": x, "y": y, "width": width, "height": height,
        })
    elif selector:
        page.locator(selector).first.screenshot(path=str(path))
    else:
        page.screenshot(path=str(path))
    print(f"shot {path}")


def _line_check(page, out: str | None, selector: str | None,
                options: dict | None) -> int:
    options = options or {}
    result = _browser.check_line_ends(
        page,
        select=selector,
        tolerance=float(options.get("tolerance", 1)),
        show=bool(out),
    )
    if not result:
        print("lines: the check did not run")
        return 1
    problems = result.get("problems") or []
    print(f"line ends: {len(problems)} of {result.get('ends', 0)} ends on "
          f"{result.get('lines', 0)} lines float")
    for problem in problems:
        print(f"  {problem.get('what')}  {problem.get('end')}  {problem.get('d')}")
    if out:
        _shot(page, out, selector, None)
        page.evaluate("document.querySelector('[data-line-ends]')?.remove()")
    return len(problems)


def _sheet(page, out: str, every: int, count: int, selector: str,
           columns: int | None = None) -> None:
    """Take frames every ``every`` ms and tile them into one PNG."""
    frames: list[str] = []
    for _ in range(count):
        page.wait_for_timeout(every)
        frames.append(base64.b64encode(page.locator(selector).first.screenshot()).decode())
    data_url = page.evaluate(
        """async ({ frames, columns }) => {
          const images = await Promise.all(frames.map((src) => new Promise((done) => {
            const image = new Image();
            image.onload = () => done(image);
            image.src = "data:image/png;base64," + src;
          })));
          const width = images[0].width;
          const height = images[0].height;
          const rows = Math.ceil(images.length / columns);
          const canvas = document.createElement("canvas");
          canvas.width = width * columns;
          canvas.height = height * rows;
          const context = canvas.getContext("2d");
          images.forEach((image, index) => {
            context.drawImage(image, (index % columns) * width,
                              Math.floor(index / columns) * height);
            context.fillStyle = "#ff00aa";
            context.font = "bold 12px monospace";
            context.fillText(String(index), (index % columns) * width + 6,
                             Math.floor(index / columns) * height + 16);
          });
          return canvas.toDataURL("image/png").split(",")[1];
        }""",
        {"frames": frames, "columns": columns or 6},
    )
    path = Path(out).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(data_url))
    print(f"sheet {path} · {len(frames)} frames")


def _run_actions(page, actions: list, errors: list[str]) -> int:
    failed = 0
    for action in actions:
        if not isinstance(action, list) or not action:
            raise RuntimeError(f"动作格式不对：{action!r}")
        kind = action[0]
        args = action[1:]
        if kind == "scroll":
            page.locator(_selector(args[0] if args else None)).first.scroll_into_view_if_needed()
        elif kind == "wait":
            page.wait_for_timeout(int(args[0]))
        elif kind == "move":
            x, y = _point(page, args[0] if args else None,
                          float(args[1]) if len(args) > 1 else 0.5,
                          float(args[2]) if len(args) > 2 else 0.5)
            page.mouse.move(x, y, steps=20)
        elif kind == "click":
            x, y = _point(page, args[0] if args else None,
                          float(args[1]) if len(args) > 1 else 0.5,
                          float(args[2]) if len(args) > 2 else 0.5)
            button = str(args[3]) if len(args) > 3 else "left"
            page.mouse.click(x, y, button=button)
        elif kind == "drag":
            x0, y0 = _point(page, args[0], float(args[1]), float(args[2]))
            x1, y1 = _point(page, args[0], float(args[3]), float(args[4]))
            steps = int(args[5]) if len(args) > 5 else 20
            page.mouse.move(x0, y0)
            page.mouse.down()
            page.mouse.move(x1, y1, steps=steps)
            page.mouse.up()
        elif kind == "key":
            if len(args) > 2 and args[2]:
                raise RuntimeError("key 不支持 code 参数")
            key = "," if args[0] == "Comma" else args[0]
            selector = args[1] if len(args) > 1 and args[1] else FOCUS_SELECTOR
            focus = page.locator(selector).first
            if focus.count():
                focus.focus()
            page.keyboard.press(key)
        elif kind == "slow":
            page.evaluate("value => window.__anatomySetSlow?.(value)", float(args[0]))
        elif kind == "until":
            timeout = int(args[1]) if len(args) > 1 else 10_000
            page.wait_for_function(args[0], timeout=timeout)
        elif kind == "eval":
            print(page.evaluate(args[0]))
        elif kind == "shot":
            if len(args) > 3:
                raise RuntimeError("shot 的参数是 [out, sel?, region?]，不支持 scale")
            out = args[0]
            selector = args[1] if len(args) > 1 and args[1] else DEFAULT_SELECTOR
            region = args[2] if len(args) > 2 else None
            _shot(page, out, selector, region)
        elif kind == "sheet":
            if len(args) > 5:
                raise RuntimeError("sheet 的参数是 [out, every, count, sel?, columns?]")
            out, every, count = args[0], int(args[1]), int(args[2])
            selector = args[3] if len(args) > 3 and args[3] else DEFAULT_SELECTOR
            columns = int(args[4]) if len(args) > 4 and args[4] else None
            _sheet(page, out, every, count, selector, columns)
        elif kind == "lines":
            out = args[0] if args else None
            selector = args[1] if len(args) > 1 and args[1] else DEFAULT_SELECTOR
            options = args[2] if len(args) > 2 else None
            failed += _line_check(page, out, selector, options)
        else:
            raise RuntimeError(f"不支持的动作：{kind}")
    return failed


def main(argv: list[str] | None = None) -> int:
    args = _parse(list(sys.argv[1:] if argv is None else argv))
    raw = Path(args.actions_file).read_text(encoding="utf-8") if args.actions_file else args.actions
    if not raw:
        print("drive: 需要动作 JSON 或 --actions 文件", file=sys.stderr)
        return 1
    actions = json.loads(raw)
    if not isinstance(actions, list):
        raise SystemExit("drive: 动作必须是 JSON 数组")

    init_scripts: list[str] = [SLOW_HOOK]
    if args.preload:
        init_scripts.append(Path(args.preload).read_text(encoding="utf-8"))

    errors: list[str] = []
    failed = 0
    try:
        with _browser.open_page(
            None, args.browser, width=args.width, height=args.height,
            scale=args.scale, reduced=args.reduced, theme=args.theme,
            no_webgl=args.no_webgl, init_scripts=init_scripts,
        ) as page:
            page.on("console", lambda msg: errors.append(f"console: {msg.text}")
                    if msg.type == "error" else None)
            page.on("pageerror", lambda exc: errors.append(f"exception: {exc}"))
            page.goto(_browser.target_url(args.target), wait_until="load")
            failed = _run_actions(page, actions, errors)
    except _browser.BrowserUnavailable as exc:
        print(f"drive: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"drive: {exc}", file=sys.stderr)
        return 1

    for message in errors:
        print(message)
        print(message, file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
