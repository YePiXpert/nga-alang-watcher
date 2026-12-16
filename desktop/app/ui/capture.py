"""截图、录屏、共享屏幕时让悬浮窗“隐身”：自己屏幕上照常显示，别人和截图里看不到。

用的是 Windows 10 2004 起支持的 SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)。
每个顶层窗口（球、面板、提醒条、弹窗）显示时调一次 apply()；窗口改过置顶标志会重建句柄，所以放在 showEvent 里。
"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication, QWidget

WDA_NONE = 0x0
WDA_EXCLUDEFROMCAPTURE = 0x11

_enabled = True


def enabled() -> bool:
    return _enabled


def apply(widget: QWidget) -> None:
    """按当前开关给这个窗口设置或取消“截图里不出现”。失败（老系统）就算了。"""
    if sys.platform != "win32" or not widget.isWindow():
        return
    try:
        import ctypes

        hwnd = int(widget.winId())
        ctypes.windll.user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), WDA_EXCLUDEFROMCAPTURE if _enabled else WDA_NONE)
    except Exception:
        pass


def set_enabled(on: bool) -> None:
    """改开关后，把已经开着的窗口都改一遍。"""
    global _enabled
    on = bool(on)
    if on == _enabled:
        return
    _enabled = on
    app = QApplication.instance()
    if app is None:
        return
    for w in app.topLevelWidgets():
        if w.isVisible():
            apply(w)
