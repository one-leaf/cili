"""教材下载：按目录筛选或指定 content_id，把 PDF 源文件下载到工作区 ``教材/``。

用法：
    python download.py --stage 小学 --subject 数学 --grade 一年级 --list
    python download.py --stage 小学 --subject 数学 --edition 人教版 --grade 一年级
    python download.py --book <content_id> [--book ...] [--overwrite]

说明：
    - 匹配书目来自数据包索引（``core.textbooks.pack_store.dataset_catalog``）；
    - 下载前先复制已生成的教材 Markdown，PDF 由 ``core.textbooks.downloader``
      在进程内下载并写入 ``教材/.manifest.json``；
    - 退出码：0 成功（含已有文件跳过）；1 失败或参数错误。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 独立脚本运行（cwd 通常是工作区）：把项目根加入 sys.path 再导入 core
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from core.textbooks import TextbookTaskManager  # noqa: E402
from core.textbooks.markdown_copy import copy_textbook_markdown  # noqa: E402
from core.textbooks.pack_store import dataset_catalog  # noqa: E402


def _book_line(book) -> str:
    meta = " ".join(x for x in (book.stage, book.subject, book.edition, book.grade, book.volume) if x)
    return f"- {book.title}" + (f" | {meta}" if meta else "") + f" | {book.content_id}"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    parser = argparse.ArgumentParser(description="下载教材 PDF 到工作区 教材/ 目录")
    parser.add_argument("--workspace", default=".", help="工作区目录（默认当前目录）")
    parser.add_argument("--book", action="append", default=[], dest="books",
                        metavar="CONTENT_ID", help="指定教材 content_id，可重复")
    parser.add_argument("--stage", default="", help="学段，如 小学/初中/高中")
    parser.add_argument("--subject", default="", help="学科，如 数学")
    parser.add_argument("--edition", default="", help="版本，如 人教版")
    parser.add_argument("--grade", default="", help="年级，如 一年级")
    parser.add_argument("--volume", default="", help="册次，如 上册/下册")
    parser.add_argument("--list", action="store_true", dest="list_only",
                        help="只列出匹配教材，不下载")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在的教材文件")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        print(f"工作区目录不存在: {workspace}", file=sys.stderr)
        return 1

    try:
        catalog = dataset_catalog()
    except Exception as e:  # noqa: BLE001 —— 索引缺失/损坏统一转可读错误
        print(f"教材索引不可用: {e}", file=sys.stderr)
        return 1
    if args.books:
        books = []
        seen: set[str] = set()
        for key in args.books:
            key = key.strip()
            if key in seen:
                print(f"教材重复指定: {key}", file=sys.stderr)
                return 1
            seen.add(key)
            book = catalog.get_by_key(key)
            if not book:
                print(f"教材不在索引中: {key}", file=sys.stderr)
                return 1
            books.append(book)
    else:
        if not any((args.stage, args.subject, args.edition, args.grade, args.volume)):
            print("需要指定 --book，或至少一个筛选条件（--stage/--subject/--edition/--grade/--volume）",
                  file=sys.stderr)
            return 1
        books = catalog.find_books(
            stage=args.stage.strip(),
            subject=args.subject.strip(),
            edition=args.edition.strip(),
            grade=args.grade.strip(),
            semester=args.volume.strip(),
        )

    if not books:
        print("没有匹配到教材。请放宽筛选条件，或先用 textbook_find 查 content_id。")
        return 1

    print(f"匹配到 {len(books)} 本教材：")
    for book in books:
        print(_book_line(book))

    if args.list_only:
        return 0

    copied = copy_textbook_markdown(workspace, catalog, books)
    if copied:
        print(f"已复制 Markdown {len(copied)} 份到 {workspace / '教材'}", flush=True)

    print(f"开始下载 {len(books)} 本教材到 {workspace / '教材'} ...", flush=True)

    async def _run():
        manager = TextbookTaskManager()
        task = manager.start(
            workspace_uuid="",
            workspace_dir=workspace,
            data_dir=workspace / ".cili",
            catalog=catalog,
            books=books,
            overwrite=args.overwrite,
        )
        await task.async_task
        return task

    task = asyncio.run(_run())
    print(f"下载状态：{task.status}")
    for progress in task.books.values():
        line = f"  {progress.status}: {progress.title} -> {progress.target_path}"
        if progress.error:
            line += f"（{progress.error}）"
        print(line)
    return 0 if task.status == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
