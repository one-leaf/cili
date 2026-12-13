"""日志初始化：终端输出 + 三个轮转文件（全量 / ERROR / 访问日志）。"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

from bootstrap import paths


def setup_logging() -> None:
    """配置日志系统：输出到终端（stdout）+ 轮转文件。

    data/cili/logs/cili.log 为全量日志；error.log 单独收 ERROR 及以上。
    """
    # 创建根日志记录器
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # 清除已有的处理器（避免重复添加）
    root_logger.handlers.clear()

    # 日志格式
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    # 控制台处理器（输出到 stdout）
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)
    root_logger.addHandler(console_handler)

    # 文件处理器（10MB 轮转保留 5 份；UTF-8 保证中文可读）
    os.makedirs(paths.LOG_DIR, exist_ok=True)
    file_handler = RotatingFileHandler(
        paths.LOG_FILE,
        maxBytes=paths.LOG_MAX_BYTES,
        backupCount=paths.LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)

    # 错误日志单独落盘（只收 ERROR 及以上）
    error_handler = RotatingFileHandler(
        paths.ERROR_LOG_FILE,
        maxBytes=paths.LOG_MAX_BYTES,
        backupCount=paths.LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    error_handler.setFormatter(formatter)
    error_handler.setLevel(logging.ERROR)
    root_logger.addHandler(error_handler)

    # 降低第三方库的日志级别
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
