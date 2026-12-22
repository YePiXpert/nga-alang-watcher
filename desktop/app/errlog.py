"""出错记录：程序里没接住的错误写进数据文件夹的「错误记录.log」，平时一个字都不写。

用户反馈问题时，看这个文件就知道哪里出的错。文件超过 200KB 就只留后一半。
"""

from __future__ import annotations

import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

LOG_NAME = "错误记录.log"
MAX_BYTES = 200_000

_path: Optional[Path] = None
_lock = threading.Lock()


def write(text: str) -> None:
    with _lock:
        if _path is None:
            return
        try:
            if _path.exists() and _path.stat().st_size > MAX_BYTES:
                data = _path.read_text(encoding="utf-8", errors="replace")
                _path.write_text(data[len(data) // 2 :], encoding="utf-8")
            with _path.open("a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n{text.rstrip()}\n")
        except OSError:
            pass


def _hook(exc_type, exc, tb) -> None:
    write("".join(traceback.format_exception(exc_type, exc, tb)))
    if sys.__stderr__ is not None:  # 源码运行时照常打印到控制台
        traceback.print_exception(exc_type, exc, tb, file=sys.__stderr__)


def _thread_hook(args) -> None:
    _hook(args.exc_type, args.exc_value, args.exc_traceback)


def install(data_dir: Path) -> None:
    """装上记录：之后没接住的错误（包括界面回调和后台线程里的）都会写进去，程序不会因此退出。"""
    global _path
    _path = Path(data_dir) / LOG_NAME
    sys.excepthook = _hook
    threading.excepthook = _thread_hook
