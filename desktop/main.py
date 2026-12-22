"""StockFloater 入口：单实例检查后启动悬浮球。"""

from __future__ import annotations

from pathlib import Path
import sys

if not getattr(sys, "frozen", False):
    _DESKTOP_DIR = Path(__file__).resolve().parent
    _REPO_ROOT = _DESKTOP_DIR.parent
    for _p in (str(_REPO_ROOT), str(_DESKTOP_DIR)):
        if _p not in sys.path:
            sys.path.insert(0, _p)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from app.hotkey import SingleInstanceGuard
from app.ui.floater import FloaterApp


def main() -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("StockFloater")

    guard = SingleInstanceGuard()
    if not guard.acquire():
        QMessageBox.information(
            None,
            "已在运行",
            "悬浮球已经在运行了：看看屏幕边上和右下角托盘，或按老板键（默认 Alt+Q）唤出。",
        )
        return 0

    from app import errlog, paths

    errlog.install(paths.data_dir())
    try:
        floater = FloaterApp(app)
        app.aboutToQuit.connect(floater.cleanup)
        floater.start()
        return app.exec()
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
