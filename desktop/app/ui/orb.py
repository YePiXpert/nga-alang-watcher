"""悬浮球：常驻桌面的 60px 小球。三种样式（水位 / 光环 / 玻璃），可拖动，可贴着屏幕边缘半隐。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget

from app.ui import capture
from app.ui.theme import Palette, num_font, qc, ui_font

ORB = 60  # 大号球的直径（小号 46）
PAD = 14  # 球左右留给投影的透明边距
PAD_TOP = 12
PAD_BOTTOM = 18
SNAP = 20  # 松手时离屏幕边缘多近算贴边
IDLE_OPACITY = 0.5  # 平时半透明：鼠标不在球上、面板也没开时的不透明度（乘在设置的透明度上）


@dataclass
class OrbState:
    main: str = "--"  # 第一行：今日盈亏
    sub: str = ""  # 第二行：涨跌幅
    value: float = 0.0  # 决定颜色：正红、负绿、零灰
    pct: float = 0.0  # 涨跌幅（%），决定水位 / 光环有多满
    dim: bool = False  # 休市或还没数据：灰色
    animate: bool = False  # 交易中，水面轻轻晃动


def paint_orb(
    p: QPainter, rect: QRectF, pal: Palette, style: str, st: OrbState, phase: float = 0.0, hover: bool = False, quiet: bool = False
) -> None:
    """在 rect 里画一颗球（默认 60×60，字号随直径缩放），不含投影。
    quiet=True 是低调配色：颜色只淡淡地铺一点，涨跌靠数字的颜色表达，放在办公桌面上不扎眼。"""
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    cx, top, d = rect.center().x(), rect.top(), rect.width()
    k = d / 60.0  # 字号、线宽跟着球的大小走
    if st.dim or st.value == 0:
        oc = qc(pal.flat)
    else:
        oc = qc(pal.up if st.value > 0 else pal.down)
    if pal.stealth and style == "liquid":
        oc = qc(pal.flat)  # 素色主题下水位用暗灰，免得浅灰的水盖住浅灰的字

    # 球体
    body = QRadialGradient(QPointF(cx, top + d * 0.26), d * 0.9)
    body.setColorAt(0.0, qc(pal.orb1))
    body.setColorAt(0.74, qc(pal.orb2))
    body.setColorAt(1.0, qc(pal.orb2))
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(body))
    p.drawEllipse(rect)

    clip = QPainterPath()
    clip.addEllipse(rect)
    p.save()
    p.setClipPath(clip)
    amount = min(abs(st.pct), 2.4)
    if style == "liquid":
        level = (0.22 + amount * 0.12) if quiet else (0.42 + amount * 0.20)  # 水位占球高的比例
        surface = top + d * (1.0 - min(level, 0.9))
        waves = ((1.6 * k, 1.0, 0.0, 0.26), (1.4 * k, -0.62, math.pi, 0.14)) if quiet else ((2.3 * k, 1.0, 0.0, 0.52), (2.0 * k, -0.62, math.pi, 0.30))
        for amp, speed, shift, alpha in waves:
            wave = QPainterPath(QPointF(rect.left() - 2, rect.bottom() + 2))
            x = rect.left() - 2
            while x <= rect.right() + 2:
                wave.lineTo(x, surface + amp * math.sin((x - rect.left()) / (30.0 * k) * 2 * math.pi + phase * speed + shift))
                x += 2.0
            wave.lineTo(rect.right() + 2, rect.bottom() + 2)
            wave.closeSubpath()
            c = QColor(oc)
            c.setAlphaF(alpha)
            p.fillPath(wave, c)
    elif style == "glass":
        glow = QRadialGradient(QPointF(cx, top + d * 1.12), d * 1.23)
        c0 = QColor(oc)
        c0.setAlphaF(0.26 if quiet else 0.64)
        c1 = QColor(oc)
        c1.setAlphaF(0.0)
        glow.setColorAt(0.0, c0)
        glow.setColorAt(0.64, c1)
        glow.setColorAt(1.0, c1)
        p.fillRect(rect, QBrush(glow))
    if style != "ring":  # 顶部一抹高光
        gloss_rect = QRectF(rect.left() + d * 0.13, top + d * 0.05, d * 0.74, d * 0.34)
        gloss = QLinearGradient(0, gloss_rect.top(), 0, gloss_rect.bottom())
        gloss.setColorAt(0.0, QColor(255, 255, 255, 22 if quiet else 43))
        gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(gloss))
        p.drawEllipse(gloss_rect)
    p.restore()

    if style == "ring":
        ring_w = (2.0 if quiet else 3.0) * k
        inset = 1.5 + ring_w
        arc_rect = rect.adjusted(inset, inset, -inset, -inset)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(qc(pal.line2), ring_w))
        p.drawEllipse(arc_rect)
        if st.value != 0 or st.dim:
            share = max(0.04, min(1.0, abs(st.pct) / 2.0))
            arc_c = QColor(oc)
            if quiet:
                arc_c.setAlphaF(0.7)
            pen = QPen(arc_c, ring_w)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            span = int(share * 360 * 16)
            p.drawArc(arc_rect, 90 * 16, -span if st.value >= 0 else span)  # 涨顺时针，跌逆时针

    # 描边
    border = qc(pal.line2)
    if hover:
        border = QColor(oc)
        border.setAlphaF(0.75)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(border, 1.0))
    p.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))

    # 两行字
    def fit_font(text: str, px: float, weight: QFont.Weight, limit: float) -> QFont:
        ascii_only = text.isascii()
        size = px
        while True:
            f = num_font(size, weight) if ascii_only else ui_font(size - 2.0, weight)
            if QFontMetricsF(f).horizontalAdvance(text) <= limit or size <= 9:
                return f
            size -= 1.0

    main_font = fit_font(st.main, 15.5 * k, QFont.DemiBold, d - 9 * k)
    p.setFont(main_font)
    # 低调配色：涨跌只体现在数字颜色上（休市灰掉时用普通文字色）
    p.setPen(oc if quiet and not st.dim and st.value != 0 else qc(pal.t1))
    p.drawText(QRectF(rect.left(), top + d * 0.245, d, d * 0.32), Qt.AlignCenter, st.main)
    if st.sub:
        p.setFont(fit_font(st.sub, 10.5 * k, QFont.Medium, d - 14 * k))
        if quiet:
            sub_color = qc(pal.t2)
        else:
            sub_color = qc(pal.t1, 0.86) if style == "liquid" else oc
        p.setPen(sub_color)
        p.drawText(QRectF(rect.left(), top + d * 0.545, d, d * 0.24), Qt.AlignCenter, st.sub)
    p.restore()


class OrbWindow(QWidget):
    clicked = Signal()
    context_requested = Signal(QPoint)
    position_changed = Signal()  # 拖动或贴边之后，位置需要保存
    hovered = Signal(bool)

    def __init__(self, palette: Palette, style: str = "liquid", on_top: bool = True, size: int = 46, quiet: bool = True) -> None:
        super().__init__()
        self._pal = palette
        self._style = style
        self._state = OrbState()
        self._phase = 0.0
        self._hover = False
        self.locked = False
        self.edge_hide_enabled = True
        self.d = int(size)  # 球的直径
        self.quiet = quiet
        self._base_opacity = 1.0
        self._idle_fade = False
        self._opacity_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._opacity_anim.setDuration(180)

        self._anchor = QPoint(0, 0)  # 球左上角的屏幕坐标（未半隐时）
        self._dock = ""  # 贴靠的屏幕边：left / right / top
        self._hidden = False
        self._hold = False  # 面板开着时球不缩回去
        self._pressed = False
        self._dragging = False
        self._press_global = QPoint()
        self._drag_offset = QPoint()

        self._apply_flags(on_top)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedSize(self.d + PAD * 2, self.d + PAD_TOP + PAD_BOTTOM)
        self.setCursor(Qt.PointingHandCursor)
        self.setWindowTitle("StockFloater")

        self._wave_timer = QTimer(self)
        self._wave_timer.setInterval(50)
        self._wave_timer.timeout.connect(self._tick)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(700)
        self._hide_timer.timeout.connect(self._maybe_hide)
        self._slide = QPropertyAnimation(self, b"pos", self)
        self._slide.setDuration(180)
        self._slide.setEasingCurve(QEasingCurve.OutCubic)

    # ---------------------------------------------------------------- 外观

    def _apply_flags(self, on_top: bool) -> None:
        flags = Qt.FramelessWindowHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        if on_top:
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    def set_on_top(self, on_top: bool) -> None:
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) != on_top:
            visible = self.isVisible()
            self._apply_flags(on_top)
            if visible:
                self.show()

    def set_palette(self, palette: Palette) -> None:
        self._pal = palette
        self.update()

    def set_style(self, style: str) -> None:
        self._style = style
        self._sync_wave()
        self.update()

    def set_look(self, size: int, quiet: bool) -> None:
        """换球的大小和配色；换大小时保持球心不动（贴边的仍贴边）。"""
        self.quiet = quiet
        size = int(size)
        if size != self.d:
            c = self._anchor + QPoint(self.d // 2, self.d // 2)
            self.d = size
            self.setFixedSize(size + PAD * 2, size + PAD_TOP + PAD_BOTTOM)
            self._settle(c.x() - size // 2, c.y() - size // 2, self._dock)
            self._apply_pos(False)
        self.update()

    def set_opacity(self, base: float, idle_fade: bool) -> None:
        """base 是设置里的透明度；idle_fade 打开时，鼠标不在球上就再淡一半。"""
        self._base_opacity = max(0.3, min(1.0, base))
        self._idle_fade = idle_fade
        self._sync_opacity(animate=False)

    def _sync_opacity(self, animate: bool = True) -> None:
        awake = self._hover or self._hold or self._dragging or not self._idle_fade
        target = self._base_opacity * (1.0 if awake else IDLE_OPACITY)
        self._opacity_anim.stop()
        if animate and self.isVisible() and abs(self.windowOpacity() - target) > 0.01:
            self._opacity_anim.setStartValue(self.windowOpacity())
            self._opacity_anim.setEndValue(target)
            self._opacity_anim.start()
        else:
            self.setWindowOpacity(target)

    def set_state(self, state: OrbState) -> None:
        self._state = state
        self._sync_wave()
        self.update()

    def _sync_wave(self) -> None:
        run = self._style == "liquid" and self._state.animate and self.isVisible() and not self._hidden
        if run and not self._wave_timer.isActive():
            self._wave_timer.start()
        elif not run and self._wave_timer.isActive():
            self._wave_timer.stop()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.11) % (math.pi * 200)
        self.update()

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        capture.apply(self)  # 截图、共享屏幕时不出现
        self._sync_wave()

    def hideEvent(self, e) -> None:  # type: ignore[override]
        super().hideEvent(e)
        self._sync_wave()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        d = self.d
        rect = QRectF(PAD, PAD_TOP, d, d)
        # 投影（低调配色时淡很多）
        center = QPointF(rect.center().x(), rect.center().y() + 6 * d / ORB)
        radius = d / 2 + 11 * d / ORB
        shadow = QRadialGradient(center, radius)
        a = self._pal.shadow * (0.35 if self.quiet else 0.8)
        shadow.setColorAt(0.0, QColor(0, 0, 0, int(255 * a)))
        shadow.setColorAt(0.62, QColor(0, 0, 0, int(255 * a)))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(shadow))
        p.drawEllipse(center, radius, radius)
        paint_orb(p, rect, self._pal, self._style, self._state, self._phase, self._hover, quiet=self.quiet)
        p.end()

    # ---------------------------------------------------------------- 位置与贴边

    def anchor(self) -> QPoint:
        return QPoint(self._anchor)

    def dock(self) -> str:
        return self._dock

    def _peek(self) -> int:
        """半隐时还露在屏幕里的宽度：球的四成。"""
        return max(16, int(self.d * 0.4))

    def orb_rect_global(self) -> QRect:
        """球（未半隐时）在屏幕上的位置，面板据此定位。"""
        return QRect(self._anchor, QSize(self.d, self.d))

    def _screen(self):
        return QGuiApplication.screenAt(self._anchor + QPoint(self.d // 2, self.d // 2)) or QGuiApplication.primaryScreen()

    def _avail(self) -> QRect:
        screen = self._screen()
        return screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

    def _is_outer_edge(self, side: str) -> bool:
        """这一侧外面没有别的显示器才允许半隐，免得藏到另一块屏幕上。"""
        screen = self._screen()
        if screen is None:
            return False
        g = screen.geometry()
        c = self._anchor + QPoint(self.d // 2, self.d // 2)
        probe = {"left": QPoint(g.left() - 8, c.y()), "right": QPoint(g.right() + 8, c.y()), "top": QPoint(c.x(), g.top() - 8)}[side]
        return QGuiApplication.screenAt(probe) is None

    def _window_target(self) -> QPoint:
        avail = self._avail()
        x, y = self._anchor.x(), self._anchor.y()
        if self._hidden and self._dock:
            if self._dock == "left":
                x = avail.left() - (self.d - self._peek())
            elif self._dock == "right":
                x = avail.right() + 1 - self._peek()
            elif self._dock == "top":
                y = avail.top() - (self.d - self._peek())
        return QPoint(x - PAD, y - PAD_TOP)

    def _apply_pos(self, animate: bool) -> None:
        target = self._window_target()
        self._slide.stop()
        if animate and self.isVisible():
            self._slide.setStartValue(self.pos())
            self._slide.setEndValue(target)
            self._slide.start()
        else:
            self.move(target)

    def _settle(self, x: int, y: int, dock: str) -> None:
        """把球放到 (x, y)：贴边的那一侧对齐屏幕边缘，其余方向留在屏幕内。"""
        avail = self._avail()
        x = max(avail.left() + 4, min(x, avail.right() + 1 - self.d - 4))
        y = max(avail.top() + 4, min(y, avail.bottom() + 1 - self.d - 4))
        if dock == "left":
            x = avail.left()
        elif dock == "right":
            x = avail.right() + 1 - self.d
        elif dock == "top":
            y = avail.top()
        self._anchor = QPoint(x, y)
        self._dock = dock

    def restore(self, x: Optional[int], y: Optional[int], dock: str) -> None:
        """启动时恢复上次的位置；没有记录就放在右下角，并重新校验贴边是否仍为外边缘。"""
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        if x is None or y is None:
            x, y = avail.right() - self.d - 28, avail.bottom() - self.d - 120
        self._anchor = QPoint(x, y)
        if QGuiApplication.screenAt(self._anchor + QPoint(self.d // 2, self.d // 2)) is None:
            self._anchor = QPoint(avail.right() - self.d - 28, avail.bottom() - self.d - 120)
        safe_dock = dock if (self.edge_hide_enabled and dock in ("left", "right", "top") and self._is_outer_edge(dock)) else ""
        self._settle(self._anchor.x(), self._anchor.y(), safe_dock)
        self._hidden = False
        self._apply_pos(False)
        if self._dock:
            QTimer.singleShot(1500, self._maybe_hide)

    def ensure_on_screen(self) -> None:
        """显示器热插拔或分辨率变化时把悬浮球重新约束回可见屏幕，并重新校验外边缘贴靠。"""
        center = self._anchor + QPoint(self.d // 2, self.d // 2)
        if QGuiApplication.screenAt(center) is None:
            screen = QGuiApplication.primaryScreen()
            avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
            self._anchor = QPoint(avail.right() - self.d - 28, avail.bottom() - self.d - 120)
        safe_dock = self._dock if (self.edge_hide_enabled and self._dock and self._is_outer_edge(self._dock)) else ""
        self._settle(self._anchor.x(), self._anchor.y(), safe_dock)
        if not safe_dock:
            self._hidden = False
        self._apply_pos(False)

    def set_edge_hide(self, enabled: bool) -> None:
        self.edge_hide_enabled = enabled
        if not enabled and self._dock:
            self._dock = ""
            self._set_hidden(False)

    def set_hold(self, hold: bool) -> None:
        """面板开着（或有菜单、弹窗）时不要缩回去。"""
        self._hold = hold
        self._sync_opacity()
        if hold:
            self._hide_timer.stop()
            self._set_hidden(False)
        elif self._dock:
            self._hide_timer.start()

    def reveal(self) -> None:
        self._set_hidden(False)
        if self._dock and not self._hold:
            self._hide_timer.start(3000)

    def _set_hidden(self, hidden: bool) -> None:
        hidden = hidden and bool(self._dock) and self.edge_hide_enabled
        if hidden == self._hidden:
            return
        self._hidden = hidden
        self._apply_pos(True)
        self._sync_wave()

    def _maybe_hide(self) -> None:
        self._hide_timer.setInterval(700)
        if not self._dock or self._hold or self._dragging or not self.isVisible():
            return
        if self.geometry().contains(self.cursor().pos()):
            return
        self._set_hidden(True)

    # ---------------------------------------------------------------- 鼠标

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self._hover = True
        self._sync_opacity()
        self._hide_timer.stop()
        if self._hidden:
            self._set_hidden(False)
        self.update()
        self.hovered.emit(True)

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._hover = False
        self._sync_opacity()
        self.update()
        if self._dock and not self._hold and not self._dragging:
            self._hide_timer.start()
        self.hovered.emit(False)

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton:
            self._pressed = True
            self._dragging = False
            self._press_global = e.globalPosition().toPoint()
            self._drag_offset = self._press_global - self.frameGeometry().topLeft()
        e.accept()

    def mouseMoveEvent(self, e) -> None:  # type: ignore[override]
        if self._pressed and (e.buttons() & Qt.LeftButton) and not self.locked:
            cur = e.globalPosition().toPoint()
            if self._dragging or (cur - self._press_global).manhattanLength() >= 5:
                if not self._dragging:
                    self._dragging = True
                    self._slide.stop()
                    self._hidden = False
                self.move(cur - self._drag_offset)
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() != Qt.LeftButton or not self._pressed:
            e.accept()
            return
        self._pressed = False
        if self._dragging:
            self._dragging = False
            self._finish_drag()
        else:
            self.clicked.emit()
        e.accept()

    def _finish_drag(self) -> None:
        x, y = self.x() + PAD, self.y() + PAD_TOP
        self._anchor = QPoint(x, y)
        avail = self._avail()
        dock = ""
        if self.edge_hide_enabled:
            dist = {"left": x - avail.left(), "right": avail.right() + 1 - (x + self.d), "top": y - avail.top()}
            near = [(d, side) for side, d in dist.items() if d <= SNAP and self._is_outer_edge(side)]
            if near:
                dock = min(near)[1]
        self._settle(x, y, dock)
        self._hidden = False
        self._apply_pos(True)
        self.position_changed.emit()
        if self._dock and not self._hold:
            self._hide_timer.start()

    def contextMenuEvent(self, e) -> None:  # type: ignore[override]
        self.context_requested.emit(e.globalPos())
