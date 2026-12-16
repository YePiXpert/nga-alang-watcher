"""生成打包 .exe 使用的低调极简 .ico 图标文件。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtGui import QGuiApplication

from app.ui.theme import build_app_icon


def main() -> None:
    app = QGuiApplication(sys.argv)
    out_path = Path(__file__).resolve().parent.parent / "assets" / "app.ico"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    icon = build_app_icon("dark")
    pixmap = icon.pixmap(64, 64)
    if not pixmap.save(str(out_path), "ICO"):
        raise RuntimeError(f"无法保存图标到 {out_path}")
    print(f"Generated icon: {out_path}")
    del app


if __name__ == "__main__":
    main()
