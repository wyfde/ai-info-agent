"""日志层：从「print」换成「分级日志」，本地看得清、云端查得到。

为什么不用 print：
- 无法分级（INFO/DEBUG 混在一起），云端 Actions 日志里全是噪音；
- 无法关闭，也拿不到统一时间戳，出问题时对不上「哪一步慢、哪一步坏」；
- Web 与 CLI 共用一套 print 会互相污染。

用法：入口处调用 configure()，模块里 get_logger(__name__) 取 logger。
"""

from __future__ import annotations

import logging
import os
import sys

LOGGER_ROOT = "ai_job_intel"
_LOG_FORMAT_FILE = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_LOG_FORMAT_CONSOLE = "%(levelname)-7s %(message)s"


def get_logger(name: str) -> logging.Logger:
    """拿到带统一前缀的 logger，例如 ai_job_intel.pipeline。"""
    short = name.split(".")[-1] if name.startswith(LOGGER_ROOT) else name
    return logging.getLogger(f"{LOGGER_ROOT}.{short}")


def configure(verbose: bool = True, log_file: str | None = None, force: bool = False) -> None:
    """初始化日志。重复调用不会重复挂 handler（force=True 可重建）。"""
    root = logging.getLogger(LOGGER_ROOT)
    if root.handlers and not force:
        return
    if force:
        for handler in list(root.handlers):
            root.removeHandler(handler)

    root.setLevel(logging.DEBUG)
    root.propagate = False

    if verbose:
        console = logging.StreamHandler(sys.stdout)
        console.setLevel(logging.INFO)
        console.setFormatter(logging.Formatter(_LOG_FORMAT_CONSOLE))
        root.addHandler(console)

    path = log_file or os.environ.get("AI_JOB_INTEL_LOG_FILE", "")
    if path:
        try:
            handler = logging.FileHandler(path, encoding="utf-8")
        except OSError:
            # 日志文件写不了不能拖垮主流程
            get_logger("logging_setup").warning("无法写入日志文件：%s", path)
            return
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT_FILE))
        root.addHandler(handler)
