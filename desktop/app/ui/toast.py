"""低调的提醒条：出现在球旁边，几秒后自己消失，不抢焦点、不进系统通知中心（无 HWND/引用环泄漏）。"""

from __future__ import annotations

from typing import Callable, List, Optional

from PySide6.QtCore import QObject, QPoint, QPropertyAnimation, QRect, QRectF, Qt, QTimer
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
        self._fading_out = False
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self._title_font = ui_font(12.5, QFont.DemiBold)
        self._body_font = ui_font(12)
        body_rect = QFontMetricsF(self._body_font).boundingRect(QRectF(0, 0, WIDTH - 28, 400), Qt.TextWordWrap, body)
        self._body_h = body_rect.height() if body else 0.0
        card_h = 12 + 18 + (4 + self._body_h if body else 0) + 12
        self.setFixedSize(WIDTH + MARGIN * 2, int(card_h) + MARGIN * 2 + 8)
        # 使用 QPropertyAnimation 替代闭包 lambda，彻底避免 C++/Python 引用环导致 HWND 泄漏
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(220)
        self._fade.finished.connect(self._on_fade_finished)
        if self._on_click is not None:
            self.setCursor(Qt.PointingHandCursor)

    def _on_fade_finished(self) -> None:
        if self._fading_out:
            self.close()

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
        self._fading_out = False
        self.setWindowOpacity(0.0)
        self.show()
        self._fade.stop()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()

    def fade_out(self) -> None:
        if self._fading_out:
            return
        self._fading_out = True
        self._fade.stop()
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        cb = self._on_click
        self.close()
        if cb is not None and e.button() == Qt.LeftButton:
            cb()


class ToastHost(QObject):
    """管理提醒条：最多同时叠三条，新的在最靠近球的位置，销毁时及时回收引用。"""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._toasts: List[Toast] = []
        self.enabled = True

    def _drop_toast(self, toast: Toast) -> None:
        self._toasts = [t for t in self._toasts if t is not toast]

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
        alive: List[Toast] = []
        for t in self._toasts:
            try:
                if t.isVisible():
                    alive.append(t)
                else:
                    t.deleteLater()
            except RuntimeError:
                pass
        self._toasts = alive
        while len(self._toasts) >= 3:
            old = self._toasts.pop(0)
            try:
                old.close()
            except RuntimeError:
                pass
        toast = Toast(title, body, palette, on_click=on_click)
        toast.destroyed.connect(lambda *_a, t=toast: self._drop_toast(t))
        screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        card = toast.card_rect()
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
        QTimer.singleShot(ms, toast.fade_out)

    def close_all(self) -> None:
        for t in list(self._toasts):
            try:
                t.close()
            except RuntimeError:
                pass
        self._toasts = []
