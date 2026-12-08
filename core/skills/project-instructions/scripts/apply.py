"""项目指引文件写入：薄 CLI 包装，逻辑全在 ``core.project_instructions``。

用法：
    python apply.py <cwd> --mode create            # 不存在才建
    python apply.py <cwd> --mode refresh           # 只重写受管区、补槽位
    python apply.py <cwd> --mode auto  --dry-run   # 预览 diff，不改文件
    python apply.py <cwd> --mode auto --uuid <id>

退出码：0 正常（含"无需改动"）；2 create 遇到已存在文件；3 需用户确认（人工文件 / 判不出类型）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 独立脚本运行（cwd 可能是工作区）：把项目根加入 sys.path 再导入 core
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from core.project_instructions import rebuild  # noqa: E402


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    parser = argparse.ArgumentParser()
    parser.add_argument("cwd", nargs="?", default=".")
    parser.add_argument("--mode", default="auto", choices=("auto", "create", "refresh"))
    parser.add_argument("--uuid", default="")
    parser.add_argument("--category", default="", help="显式指定类型，覆盖自动判定")
    parser.add_argument("--dry-run", action="store_true", help="只返回预览，不写文件")
    args = parser.parse_args()

    result = rebuild(
        str(Path(args.cwd).resolve()),
        args.uuid,
        mode=args.mode,
        category=args.category,
        apply=not args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))

    # create 落到已存在文件时 mode 会被 auto 解析成 refresh；这里按请求的 mode 判定
    if args.mode == "create" and not result.get("changed"):
        return 2
    # 人工文件（user）与判不出类型（none）都不能擅自写，交回用户确认
    if result.get("origin") in ("user", "none") and not result.get("changed"):
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
