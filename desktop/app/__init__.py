"""A股实时持仓盈亏悬浮窗核心包（双端一体桌面终端）。"""

from __future__ import annotations

from pathlib import Path
import sys

if not getattr(sys, "frozen", False):
    _DESKTOP_DIR = Path(__file__).resolve().parent.parent
    _REPO_ROOT = _DESKTOP_DIR.parent
    for _p in (str(_REPO_ROOT), str(_DESKTOP_DIR)):
        if _p not in sys.path:
            sys.path.insert(0, _p)

__version__ = "4.1.0"
