"""窗口基类和通用小控件：带投影的无边框卡片弹窗、图标按钮、文字按钮、分段切换、改大小的手柄。"""

from __future__ import annotations

import math
from typing import Dict, Optional, Sequence, Tuple

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QAbstractButton, QDialog, QHBoxLayout, QLabel, QSizeGrip, QVBoxLayout, QWidget

from app.ui import capture
from app.ui.theme import Palette, build_app_icon, draw_card, draw_icon, form_qss, mix, qc, ui_font

# 卡片四周留给投影的透明边距（投影向下偏移，所以下边留得多）
SHADOW_SIDE = 22
SHADOW_TOP = 16
SHADOW_BOTTOM = 28


class IconButton(QAbstractButton):
    """只有一个线性图标的小按钮，悬停时出现浅色底。图标名见 theme.ICON_NAMES。"""

    def __init__(self, icon: str, palette: Palette, tip: str = "", size: QSize = QSize(26, 24), parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._icon = icon
        self._pal = palette
        self._active = False
        self.setFixedSize(size)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        if tip:
            self.setToolTip(tip)

    def set_icon(self, icon: str) -> None:
        self._icon = icon
        self.update()

    def set_palette(self, palette: Palette) -> None:
        self._pal = palette
        self.update()

    def set_active(self, active: bool) -> None:
        """高亮显示（比如隐私模式已开启）。"""
        self._active = active
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self._pal
        hover = self.underMouse() and self.isEnabled()
        if hover or self._active:
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.accent_soft if self._active else pal.line))
            p.drawRoundedRect(QRectF(self.rect()), 7, 7)
        color = pal.accent if self._active else (pal.t1 if hover else pal.t2)
        if not self.isEnabled():
            color = pal.t3
        s = 16.0
        draw_icon(p, self._icon, QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s), color)
        p.end()


class SegBar(QWidget):
    """分段切换。big=True 是弹窗顶部的大号（买入 / 卖出），否则是小号（分时 / 日K）。
    colors 可以给某个选项指定选中时的文字颜色，比如 {"buy": palette.up}。"""

    changed = Signal(str)

    def __init__(
        self,
        options: Sequence[Tuple[str, str]],
        palette: Palette,
        big: bool = False,
        colors: Optional[Dict[str, str]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._options = list(options)
        self._pal = palette
        self._big = big
        self._colors = dict(colors or {})
        self._current = self._options[0][0] if self._options else ""
        self._font = ui_font(13 if big else 11.5, QFont.DemiBold if big else QFont.Normal)
        self.setCursor(Qt.PointingHandCursor)
        if big:
            self.setFixedHeight(38)
        else:
            fm = QFontMetricsF(self._font)
            width = sum(fm.horizontalAdvance(label) + 20 for _k, label in self._options) + 4
            self.setFixedSize(int(width), 24)

    def current(self) -> str:
        return self._current

    def set_current(self, key: str, emit: bool = False) -> None:
        if key != self._current and any(k == key for k, _ in self._options):
            self._current = key
            self.update()
            if emit:
                self.changed.emit(key)

    def set_palette(self, palette: Palette, colors: Optional[Dict[str, str]] = None) -> None:
        self._pal = palette
        if colors is not None:
            self._colors = dict(colors)
        self.update()

    def _cells(self):
        pad = 3 if self._big else 2
        inner = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        if self._big:
            w = inner.width() / max(1, len(self._options))
            return [(k, label, QRectF(inner.left() + i * w, inner.top(), w, inner.height())) for i, (k, label) in enumerate(self._options)]
        fm = QFontMetricsF(self._font)
        x, cells = inner.left(), []
        for k, label in self._options:
            w = fm.horizontalAdvance(label) + 20
            cells.append((k, label, QRectF(x, inner.top(), w, inner.height())))
            x += w
        return cells

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton:
            for key, _label, rect in self._cells():
                if rect.contains(e.position()):
                    self.set_current(key, emit=True)
                    break
        e.accept()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self._pal
        radius = 10.0 if self._big else 8.0
        p.setPen(Qt.NoPen)
        p.setBrush(qc(pal.bg2 if self._big else pal.bg3))
        p.drawRoundedRect(QRectF(self.rect()), radius, radius)
        p.setFont(self._font)
        for key, label, rect in self._cells():
            active = key == self._current
            if active:
                p.setPen(QPen(qc(pal.line2), 1.0))
                p.setBrush(qc(pal.bg))
                p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius - 2, radius - 2)
            p.setPen(qc(self._colors.get(key, pal.t1) if active else pal.t2))
            p.drawText(rect, Qt.AlignCenter, label)
        p.end()


class CardDialog(QDialog):
    """带投影和圆角的无边框弹窗。标题栏可拖动，右上角是关闭按钮，Esc 关闭。

    往 self.body（QVBoxLayout）里加内容；标题右侧要放东西（标签页、导出按钮）用 self.title_extra（QHBoxLayout）。
    width 是卡片本身的宽度（不含投影边距）；传 0 表示不固定宽度，自己 resize。
    """

    RADIUS = 14

    def __init__(self, palette: Palette, title: str, parent: Optional[QWidget] = None, width: int = 372, on_top: bool = True) -> None:
        super().__init__(parent)
        self.pal = palette
        flags = Qt.Dialog | Qt.FramelessWindowHint
        if on_top:
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowTitle(title)
        self.setWindowIcon(build_app_icon(palette.key))
        self.setStyleSheet(form_qss(palette))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW_SIDE, SHADOW_TOP, SHADOW_SIDE, SHADOW_BOTTOM)
        outer.setSpacing(0)
        self.card = QWidget(self)
        outer.addWidget(self.card)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        self.title_bar = QWidget(self.card)
        tb = QHBoxLayout(self.title_bar)
        tb.setContentsMargins(16, 10, 10, 6)
        tb.setSpacing(10)
        self.title_label = QLabel(title)
        self.title_label.setFont(ui_font(14, QFont.DemiBold))
        self.title_label.setStyleSheet(f"color: {palette.t1};")
        tb.addWidget(self.title_label)
        self.title_extra = QHBoxLayout()
        self.title_extra.setSpacing(6)
        tb.addLayout(self.title_extra, 1)
        self.btn_close = IconButton("x", palette, "关闭")
        self.btn_close.clicked.connect(self.reject)
        tb.addWidget(self.btn_close)
        card_layout.addWidget(self.title_bar)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(16, 4, 16, 14)
        self.body.setSpacing(10)
        card_layout.addLayout(self.body, 1)

        if width:
            self.setFixedWidth(width + SHADOW_SIDE * 2)

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        capture.apply(self)  # 截图、共享屏幕时不出现

    def set_title(self, title: str) -> None:
        self.title_label.setText(title)
        self.setWindowTitle(title)

    def card_rect(self) -> QRectF:
        return QRectF(self.card.geometry())

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        draw_card(p, self.card_rect(), self.RADIUS, self.pal)
        p.end()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton:
            bar = self.title_bar.geometry().translated(self.card.pos())
            if bar.contains(e.position().toPoint()):
                handle = self.windowHandle()
                if handle is not None:
                    handle.startSystemMove()
                e.accept()
                return
        super().mousePressEvent(e)

    def grab_card(self):
        """只截卡片和投影（冒烟截图用）。"""
        return self.grab()


class LinkButton(QAbstractButton):
    """标题栏右侧的小按钮（效果图里的 .lk）：浅色底 + 线性图标 + 文字。"""

    def __init__(self, owner: CardDialog, icon: str, text: str, tip: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self._icon = icon
        self._font = ui_font(12, QFont.Medium)
        self.setText(text)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        if tip:
            self.setToolTip(tip)
        self._fit()

    def _fit(self) -> None:
        w = 10 + (19 if self._icon else 0) + QFontMetricsF(self._font).horizontalAdvance(self.text()) + 10
        self.setFixedSize(int(math.ceil(w)), 26)

    def set_label(self, text: str) -> None:
        self.setText(text)
        self._fit()
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.owner.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        hover = self.underMouse() and self.isEnabled()
        p.setPen(Qt.NoPen)
        p.setBrush(mix(pal.t1, pal.bg3, 0.08) if hover else qc(pal.bg3))
        p.drawRoundedRect(QRectF(self.rect()), 8, 8)
        color = pal.t1 if self.isEnabled() else pal.t3
        x = 10.0
        if self._icon:
            draw_icon(p, self._icon, QRectF(x, (self.height() - 14) / 2.0, 14, 14), color)
            x += 19
        p.setFont(self._font)
        p.setPen(qc(color))
        p.drawText(QRectF(x, 0, self.width() - x, self.height()), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        p.end()


class SizeGrip(QSizeGrip):
    """右下角拖动改大小的手柄，画成几个小点。"""

    def __init__(self, owner: CardDialog) -> None:
        super().__init__(owner)
        self.owner = owner
        self.setFixedSize(16, 16)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(self.owner.pal.t3, 0.7))
        for x, y in ((11, 5), (8, 8), (11, 8), (5, 11), (8, 11), (11, 11)):
            p.drawEllipse(QPointF(x, y), 1.0, 1.0)
        p.end()
