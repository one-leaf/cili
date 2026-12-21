#!/usr/bin/env python3
"""{{purpose_text}}

任务 slug：{{slug}}（web_task 骨架，生成于 {{date}}）
按实际页面补全 task() 的实现，register 通过后用 web_task(action="run") 执行。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

from playwright.async_api import async_playwright

VIEWPORT = {"width": 1280, "height": 1800}
# script.py 在 {ws}/.cili/web-tasks/<slug>/，runtime 在 {ws}/.cili/runtime/web-tasks/<slug>/
RUNTIME_DIR = Path(__file__).resolve().parents[2] / "runtime" / "web-tasks" / "{{slug}}"
STORAGE_STATE = RUNTIME_DIR / "storage.json"
# meta.outputs 声明的 result.json 顶层键
OUTPUT_KEYS = [
    # {{outputs_init}}
]


def next_run_dir(base: Path) -> Path:
    """在 runs/ 下取下一个未用编号 run_N 并创建（含 screenshots/）。"""
    base.mkdir(parents=True, exist_ok=True)
    n = 1 + max(
        (int(p.name[4:]) for p in base.glob("run_*") if p.name[4:].isdigit()),
        default=0,
    )
    run_dir = base / f"run_{n:04d}"
    (run_dir / "screenshots").mkdir(parents=True, exist_ok=True)
    return run_dir


def append_log(log_path: Path, line: str) -> None:
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")


async def task(page, run_dir: Path, log_path: Path, args) -> dict:
    """任务主体：在这里写 Playwright 操作并返回 result.json 的 dict。

    约定：
    - 约束动作写 append_log(log_path, f"step N action: ...")
    - 每个关键点一张截图到 run_dir / "screenshots" / "NN_<action>.png"
      （视口 1280x1800，不要 full_page=True）
    """
    raise NotImplementedError("请补全 task() 的实现")


async def main(args) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else next_run_dir(RUNTIME_DIR / "runs")
    screenshots = run_dir / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "log.txt"
    log_path.write_text("", encoding="utf-8")
    append_log(log_path, "step 0 params: " + json.dumps(vars(args), ensure_ascii=False, default=str))

    async with async_playwright() as p:
        browser = None
        last_exc: Exception | None = None
        for channel in ("msedge", "chrome"):
            try:
                browser = await p.chromium.launch(channel=channel, headless=True)
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if browser is None:
            raise RuntimeError(f"无法启动系统 Edge/Chrome：{last_exc}")
        try:
            context_kwargs = dict(viewport=VIEWPORT, locale="zh-CN")
            if STORAGE_STATE.is_file():
                context_kwargs["storage_state"] = str(STORAGE_STATE)
            context = await browser.new_context(**context_kwargs)
            page = await context.new_page()
            result = await task(page, run_dir, log_path, args)
            result = dict(result or {})
            for key in OUTPUT_KEYS:
                result.setdefault(key, None)
            result.setdefault("generated_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            (run_dir / "result.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    # {{params_argparse}}
    parser.add_argument("--run-dir", default="", help="本次运行目录（由 web_task run 传入）")
    parsed = parser.parse_args()
    try:
        sys.exit(asyncio.run(main(parsed)))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(1)
