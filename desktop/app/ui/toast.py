"""低调的提醒条：出现在球旁边，几秒后自己消失，不抢焦点、不进系统通知中心。"""

from __future__ import annotations

from typing import Callable, List, Optional

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QFont, QFontMetricsF, QGuiApplication, QPainter
from PySide6.QtWidgets import QWidget

from app.ui import capture
from app.ui.theme import Palette, draw_card, qc, ui_font

WIDTH = 280
MARGIN = 20  # 留给投影


class Toast(QWidget):
    def __init__(
        self,
        title: str,
        body: str,
        palette: Palette,
        on_click: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__()
        self._title, self._body, self._pal = title, body, palette
        self._on_click = on_click
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._title_font = ui_font(12.5, QFont.DemiBold)
        self._body_font = ui_font(12)
        body_rect = QFontMetricsF(self._body_font).boundingRect(QRectF(0, 0, WIDTH - 28, 400), Qt.TextWordWrap, body)
        self._body_h = body_rect.height() if body else 0.0
        card_h = 12 + 18 + (4 + self._body_h if body else 0) + 12
        self.setFixedSize(WIDTH + MARGIN * 2, int(card_h) + MARGIN * 2 + 8)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(220)
        self._fade.valueChanged.connect(lambda v: self.setWindowOpacity(float(v)))
        if self._on_click is not None:
            self.setCursor(Qt.PointingHandCursor)

    def card_rect(self) -> QRectF:
        return QRectF(MARGIN, MARGIN - 6, WIDTH, self.height() - MARGIN * 2 - 8)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        r = self.card_rect()
        draw_card(p, r, 12, self._pal)
        p.setFont(self._title_font)
        p.setPen(qc(self._pal.t1))
        p.drawText(QRectF(r.left() + 14, r.top() + 12, r.width() - 28, 18), Qt.AlignVCenter | Qt.AlignLeft, self._title)
        if self._body:
            p.setFont(self._body_font)
            p.setPen(qc(self._pal.t2))
            p.drawText(QRectF(r.left() + 14, r.top() + 34, r.width() - 28, self._body_h + 2), Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignTop, self._body)
        p.end()

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        capture.apply(self)  # 截图、共享屏幕时不出现

    def fade_in(self) -> None:
        self.setWindowOpacity(0.0)
        self.show()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()

    def fade_out(self) -> None:
        self._fade.stop()
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.close)
        self._fade.start()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        cb = self._on_click
        self.close()
        if cb is not None and e.button() == Qt.LeftButton:
            cb()


class ToastHost(QObject):
    """管理提醒条：最多同时叠三条，新的在最靠近球的位置。"""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._toasts: List[Toast] = []
        self.enabled = True

    def show(
        self,
        title: str,
        body: str,
        palette: Palette,
        anchor: QRect,
        ms: int = 4000,
        on_click: Optional[Callable[[], None]] = None,
    ) -> None:
        if not self.enabled:
            return
        self._toasts = [t for t in self._toasts if t.isVisible()]
        while len(self._toasts) >= 3:
            self._toasts.pop(0).close()
        toast = Toast(title, body, palette, on_click=on_click)
        screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        card = toast.card_rect()
        # 横向：球在右半屏就右对齐球，否则左对齐；纵向：优先放在球上方
        if anchor.center().x() > avail.center().x():
            x = anchor.right() + 1 - int(card.right())
        else:
            x = anchor.left() - int(card.left())
        stack = sum(int(t.card_rect().height()) + 8 for t in self._toasts)
        above = anchor.top() - 10 - int(card.bottom()) - stack
        if above >= avail.top() + 4:
            y = above
        else:
            y = anchor.bottom() + 10 - int(card.top()) + stack
        x = max(avail.left() - MARGIN + 4, min(x, avail.right() - toast.width() + MARGIN - 4))
        toast.move(QPoint(x, y))
        toast.fade_in()
        self._toasts.append(toast)
        QTimer.singleShot(ms, lambda t=toast: t.fade_out() if t.isVisible() else None)

    def close_all(self) -> None:
        for t in self._toasts:
            t.close()
        self._toasts = []
