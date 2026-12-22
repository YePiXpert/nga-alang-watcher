"""精简清单：上班摸鱼用的低调面板（效果图 design/效果图5-摸鱼模式.png 的 A）。

一行今日盈亏、一行指数小字、每只股票一行（涨跌幅 + 今日盈亏），涨跌只靠淡红淡绿的数字表达，
没有大数字、色块和大图。点一行在下面展开细走势线和几个文字按钮；底部「完整面板」切到原来的大面板。
整块内容都是自己画的，数据和操作都找控制器（app.ui.floater.FloaterApp）。
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QBrush, QLinearGradient, QColor, QCursor, QFont, QFontMetricsF, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QVBoxLayout, QWidget

from app.ui import capture, fmt
from app.ui.charts import (
    TIME_NODES,
    TOTAL_SLOTS,
    SparkGeom,
    TradeMark,
    VolumeBar,
    build_series,
    build_volume_series,
    paint_price_levels,
    paint_sparkline,
    paint_trade_marks,
    paint_volume_bars,
    slot_to_time,
)
from app.ui.theme import Palette, draw_icon, draw_shadow, mix, num_font, qc, ui_font

if TYPE_CHECKING:
    from app.ui.floater import FloaterApp

CARD_W = 332
RADIUS = 10
SIDE, TOP, BOTTOM = 14, 8, 24  # 留给两层柔和投影的透明边距
PADX = 12
HEAD_H = 26
INDEX_H = 18
MKT_VOL_H = 18  # 两市量能一行小字
ALANG_H = 21  # 最新阿狼发言常驻一行摘要
ROW_H = 23
SECTION_H = 18  # 合并列表里分隔“持仓”与“自选”的细提示行
DETAIL_H = 120  # 含分时走势 + 分钟量柱 + 量能均线/持仓双行 + 快捷按钮
FOOT_H = 23
COLS_H = 15  # 列名那一行
CURVE_H = 64  # 点“今日”展开的今日收益曲线
INDEX_DETAIL_H = 98  # 点某个指数展开的走势 + 分钟量柱
# 各列的右边（从右往左）：持仓盈亏比例 | 今日盈亏 | 今日涨跌 | 现价 | 名称
COL_RIGHT = CARD_W - PADX
COL_TODAY = COL_RIGHT - 52
COL_MID = COL_TODAY - 46
COL_PRICE = COL_MID - 52
SPARK_W = 26  # 名称后面的小走势线
SPARK_R = COL_PRICE - 52 - 6
SPARK_L = SPARK_R - SPARK_W


@dataclass
class _Zone:
    rect: QRectF
    action: Callable[[], None]
    cursor: bool = True
    menu_code: str = ""  # 右键弹出这只股票的菜单
    tooltip: str = ""  # 悬停提示文本（如阿狼完整发言）


def muted(pal: Palette, value: Optional[float]) -> QColor:
    """淡一点的红绿：混进三成次要文字色。"""
    if value is None or abs(value) < 1e-9:
        return qc(pal.t3)
    return mix(pal.up if value > 0 else pal.down, pal.t2, 0.74)


class QuietBody(QWidget):
    """卡片里的全部内容。"""

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._zones: List[_Zone] = []
        self._hover_y = -1.0
        self._hover_pos: Optional[QPointF] = None
        self._marks: List[Tuple[QPointF, TradeMark]] = []  # 画出来的买卖点（悬停用）
        self._curves: List[Tuple[QRectF, SparkGeom, str, float, int]] = []  # (能悬停的范围, 位置换算, pnl/price, 基准, 小数位)
        self._curve_vols: Dict[int, Dict[int, VolumeBar]] = {}  # 曲线序号 -> 分钟槽位量柱表
        self._scroll = 0.0
        self._rows_view = 0.0  # 行区域可见高度（超出时可以滚）
        self._inside = False  # 鼠标在清单里：右上角图标才显示
        self._last_price: Dict[str, float] = {}
        self._flash: Dict[str, Tuple[float, bool]] = {}  # 代码 -> (开始闪的时刻, 是不是涨)
        self._flash_timer = QTimer(self)
        self._flash_timer.setInterval(33)
        self._flash_timer.timeout.connect(self._tick_flash)
        self._snap_cache: Optional[dict] = None
        self.setMouseTracking(True)
        self.setFixedWidth(CARD_W)

    def sync_snapshot(self) -> None:
        """在刷新周期里预计算视图数据与价格闪烁状态，避免 paintEvent 高频重算与起定时器。"""
        ctl = self.ctl
        held_rows, watch_rows = ctl.unified_rows()
        rows = held_rows + watch_rows
        now = time.monotonic()
        flashed = False
        for r in rows:
            if r.raw_price > 0:
                old = self._last_price.get(r.code)
                if old is not None and abs(old - r.raw_price) > 1e-9:
                    self._flash[r.code] = (now, r.raw_price > old)
                    flashed = True
                self._last_price[r.code] = r.raw_price
        if flashed and not self._flash_timer.isActive():
            self._flash_timer.start()
        self._snap_cache = {
            "head": ctl.header_data(),
            "hero_spark": ctl._hero_spark() if ctl.settings.quiet_curve else [],
            "items": ctl.index_items(),
            "mv": ctl.market_volume(),
            "alang_post": ctl.latest_alang_post(),
            "held_rows": held_rows,
            "watch_rows": watch_rows,
        }

    # ---------------------------------------------------------------- 尺寸

    def content_heights(self) -> Tuple[float, float]:
        """（行区域以外的高度, 行区域内容高度）"""
        ctl = self.ctl
        fixed = 4 + HEAD_H + 1 + FOOT_H + 3 + COLS_H
        if ctl.settings.quiet_curve:
            fixed += CURVE_H
        if ctl.index_items():
            fixed += INDEX_H
        if ctl.market_volume() is not None:
            fixed += MKT_VOL_H
        if ctl.index_selected:
            fixed += INDEX_DETAIL_H
        if ctl.latest_alang_post() is not None:
            fixed += ALANG_H
        held_rows, watch_rows = ctl.unified_rows()
        rows = held_rows + watch_rows
        has_divider = bool(held_rows and watch_rows)
        content = (len(rows) * ROW_H + (SECTION_H if has_divider else 0)) if rows else (ROW_H + 8)
        if ctl.selected and any(r.code == ctl.selected for r in rows):
            content += DETAIL_H
        return fixed, content + 4

    def fit(self, max_h: int) -> int:
        fixed, content = self.content_heights()
        room = max(0.0, float(max_h) - fixed)
        min_rows = min(ROW_H * 2.0, room)
        self._rows_view = max(min_rows, min(content, room))
        self._scroll = max(0.0, min(self._scroll, max(0.0, content - self._rows_view)))
        h = int(fixed + self._rows_view)
        self.setFixedHeight(h)
        return h

    # ---------------------------------------------------------------- 鼠标

    def _zone_at(self, pos: QPointF) -> Optional[_Zone]:
        for z in reversed(self._zones):
            if z.rect.contains(pos):
                return z
        return None

    def mouseMoveEvent(self, e) -> None:  # type: ignore[override]
        self._hover_y = e.position().y()
        self._hover_pos = QPointF(e.position())
        z = self._zone_at(e.position())
        self.setCursor(Qt.PointingHandCursor if z is not None and z.cursor else Qt.ArrowCursor)
        tip = z.tooltip if z is not None else ""
        if tip != self.toolTip():
            self.setToolTip(tip)
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self._inside = True
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._hover_y = -1.0
        self._hover_pos = None
        self._inside = False
        self.update()

    FLASH_S = 0.6

    def _tick_flash(self) -> None:
        now = time.monotonic()
        self._flash = {c: v for c, v in self._flash.items() if now - v[0] < self.FLASH_S}
        if not self._flash:
            self._flash_timer.stop()
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton:
            z = self._zone_at(e.position())
            if z is not None:
                QTimer.singleShot(0, z.action)  # 让这次点击先处理完再重画
        e.accept()

    def contextMenuEvent(self, e) -> None:  # type: ignore[override]
        z = self._zone_at(QPointF(e.pos()))
        if z is not None and z.menu_code:
            self.ctl.show_row_menu(z.menu_code, e.globalPos())

    def wheelEvent(self, e) -> None:  # type: ignore[override]
        _fixed, content = self.content_heights()
        if content > self._rows_view:
            self._scroll = max(0.0, min(self._scroll - e.angleDelta().y() / 120.0 * ROW_H * 2, content - self._rows_view))
            self.update()
        e.accept()

    # ---------------------------------------------------------------- 绘制

    def paintEvent(self, e) -> None:  # type: ignore[override]
        ctl, pal = self.ctl, self.ctl.palette
        s = ctl.settings
        privacy = s.privacy_mode
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        self._zones = []
        self._curves = []
        self._curve_vols = {}
        self._marks = []
        y = 4.0

        # 第一行：今日盈亏 + 图标（优先读 refresh 预计算的快照，避免鼠标移动 60FPS 重算行情模型）
        snap = self._snap_cache
        head = snap["head"] if snap is not None else ctl.header_data()
        uf, nf = ui_font(11), num_font(13, QFont.DemiBold)
        base = y + 17
        x = float(PADX)
        if head.warn:  # 行情连不上：“今日”前面一个橙点
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.warn, 0.85))
            p.drawEllipse(QPointF(x + 2.5, base - 4), 2.5, 2.5)
            x += 9
        p.setFont(uf)
        p.setPen(qc(pal.t3))
        p.drawText(QPointF(x, base), "今日")
        x += QFontMetricsF(uf).horizontalAdvance("今日") + 6
        if head.daily is None:
            p.setFont(nf)
            p.drawText(QPointF(x, base), "--")
        else:
            col = muted(pal, head.daily)
            text = fmt.MASK if privacy else (fmt.signed_money(head.daily, 0) if abs(head.daily) >= 1000 else fmt.signed_money(head.daily))
            pct_w = QFontMetricsF(num_font(11, QFont.Normal)).horizontalAdvance(fmt.signed_pct(head.daily_pct)) if head.daily_pct is not None else 0.0
            chip_w = QFontMetricsF(nf).horizontalAdvance(text) + (6 + pct_w if pct_w else 0) + 12
            tint = QColor(col)
            tint.setAlphaF(0.0 if privacy or abs(head.daily) < 1e-9 else 0.09)
            p.setPen(Qt.NoPen)
            p.setBrush(tint)
            p.drawRoundedRect(QRectF(x - 6, base - 14, chip_w, 19), 6, 6)
            p.setFont(nf)
            p.setPen(qc(pal.t2) if privacy else col)
            p.drawText(QPointF(x, base), text)
            x += QFontMetricsF(nf).horizontalAdvance(text) + 6
            if head.daily_pct is not None:
                pf = num_font(11, QFont.Normal)
                p.setFont(pf)
                p.setPen(col)
                pct_text = fmt.signed_pct(head.daily_pct)
                p.drawText(QPointF(x, base), pct_text)
                x += QFontMetricsF(pf).horizontalAdvance(pct_text) + 12
        total_pct = ctl.view.summary.total_pnl_pct if ctl.store.holdings and ctl.view.summary.quoted_count else None
        if total_pct is not None:  # 全部持仓相对成本赚了多少
            p.setFont(uf)
            p.setPen(qc(pal.t3))
            p.drawText(QPointF(x, base), "持仓")
            x += QFontMetricsF(uf).horizontalAdvance("持仓") + 4
            p.setFont(num_font(11, QFont.Normal))
            p.setPen(muted(pal, total_pct))
            p.drawText(QPointF(x, base), fmt.signed_pct(total_pct))
            x += QFontMetricsF(p.font()).horizontalAdvance(fmt.signed_pct(total_pct)) + 4
        # 小箭头：点“今日”这一行展开 / 收起今日收益曲线
        draw_icon(p, "up" if s.quiet_curve else "down", QRectF(x, base - 9, 10, 10), pal.t3, 1.4)
        self._zones.append(_Zone(QRectF(0, y, x + 14, HEAD_H), ctl.toggle_quiet_curve))
        icons =[("eye_off" if privacy else "eye", ctl.toggle_privacy, "隐私"), ("plus", lambda: ctl.open_trade(""), "记一笔"),
                 ("book", lambda: ctl.open_ledger("flow"), "账本"), ("gear", ctl.open_settings, "设置")]
        ix = CARD_W - PADX - len(icons) * 18 + 2
        for name, action, _tip in icons:
            if not self._inside and name != "eye_off":
                ix += 18
                continue
            r = QRectF(ix, y + 3, 17, 17)
            hover = r.contains(QPointF(self.mapFromGlobal(QCursor.pos())))
            color = pal.accent if (name == "eye_off") else (pal.t2 if hover else pal.t3)
            draw_icon(p, name, QRectF(r.center().x() - 6.5, r.center().y() - 6.5, 13, 13), color, 1.6)
            self._zones.append(_Zone(r, action))
            ix += 18
        y += HEAD_H
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(PADX, y + 0.5), QPointF(CARD_W - PADX, y + 0.5))
        y += 1

        # 今日收益曲线（全部持仓加起来，今天每分钟赚亏多少）
        if s.quiet_curve:
            area = QRectF(PADX, y + 6, CARD_W - PADX * 2, CURVE_H - 16)
            series = snap["hero_spark"] if snap is not None else ctl._hero_spark()
            if len(series) >= 2:
                geom = paint_sparkline(p, area, series, 0.0, _MutedPalette(pal), fill=True, min_span=1.0, nodes=True, dot=True)
                if geom is not None:
                    self._curves.append((QRectF(0, y, CARD_W, CURVE_H), geom, "pnl", 0.0, 0))
            else:
                p.setFont(ui_font(10.5))
                p.setPen(qc(pal.t3))
                p.drawText(area, Qt.AlignCenter, "走势加载中…" if ctl.store.holdings else "还没有持仓")
            p.setFont(num_font(9.5, QFont.Normal))
            p.setPen(qc(pal.t3))
            ty = y + CURVE_H - 12
            p.drawText(QRectF(PADX, ty, 60, 10), Qt.AlignLeft | Qt.AlignVCenter, "09:30")
            for slot, label in TIME_NODES:
                cx = area.left() + 1 + slot / TOTAL_SLOTS * (area.width() - 2)
                p.drawText(QRectF(cx - 40, ty, 80, 10), Qt.AlignCenter, label)
            p.drawText(QRectF(CARD_W - PADX - 60, ty, 60, 10), Qt.AlignRight | Qt.AlignVCenter, "15:00")
            y += CURVE_H
            p.setPen(QPen(qc(pal.line), 1.0))
            p.drawLine(QPointF(PADX, y - 0.5), QPointF(CARD_W - PADX, y - 0.5))

        # 指数一行小字
        items = snap["items"] if snap is not None else ctl.index_items()
        if items:
            x = float(PADX)
            lf, vf = ui_font(10.5), num_font(10.5, QFont.Medium)
            base = y + 12.5
            gap = 7 if len(items) >= 4 else 10
            for it in items:
                x0 = x
                txt = fmt.signed_pct(it.pct) if it.price is not None else "--"
                w = QFontMetricsF(lf).horizontalAdvance(it.name) + 3 + QFontMetricsF(vf).horizontalAdvance(txt)
                if x0 > PADX and x0 + w > CARD_W - PADX + 2:
                    break
                chosen = it.code == ctl.index_selected
                if chosen:  # 展开着的那个：淡底
                    p.setPen(Qt.NoPen)
                    p.setBrush(mix(pal.t1, pal.bg, 0.06))
                    p.drawRoundedRect(QRectF(x0 - 4, y + 1.5, w + 8, INDEX_H - 3), 5, 5)
                p.setFont(lf)
                p.setPen(qc(pal.t2 if chosen else pal.t3))
                p.drawText(QPointF(x, base), it.name)
                x += QFontMetricsF(lf).horizontalAdvance(it.name) + 3
                p.setFont(vf)
                p.setPen(muted(pal, it.pct if it.price is not None else None))
                p.drawText(QPointF(x, base), txt)
                x += QFontMetricsF(vf).horizontalAdvance(txt) + gap
                self._zones.append(_Zone(QRectF(x0 - 4, y, w + 8, INDEX_H), lambda c=it.code: ctl.toggle_index(c)))
            y += INDEX_H

        # 两市实时量能一行小字（放缩量 + 全天预估 + 风格强弱）
        mv = snap["mv"] if snap is not None else ctl.market_volume()
        if mv is not None:
            self._paint_market_vol_row(p, y, mv)
            y += MKT_VOL_H

        if ctl.index_selected:
            self._paint_index_detail(p, QRectF(0, y, CARD_W, INDEX_DETAIL_H))
            y += INDEX_DETAIL_H

        # 列名（统一单列表：有持仓时顶部按持仓列名，自选区在分隔线右侧标“成交额”）
        if snap is not None:
            held_rows, watch_rows = snap["held_rows"], snap["watch_rows"]
        else:
            held_rows, watch_rows = ctl.unified_rows()
        rows = held_rows + watch_rows
        has_held = bool(held_rows)
        has_divider = bool(held_rows and watch_rows)
        hf = ui_font(10)
        p.setFont(hf)
        p.setPen(qc(pal.t3))
        heads = [(COL_PRICE, "现价"), (COL_MID, "涨跌"), (COL_TODAY, "今日"), (COL_RIGHT, "盈亏比例")] if has_held \
            else [(COL_PRICE, "现价"), (COL_MID, "涨跌"), (COL_RIGHT, "成交额")]
        for right_x, label in heads:
            p.drawText(QRectF(right_x - 70, y, 70, COLS_H - 2), Qt.AlignVCenter | Qt.AlignRight, label)
        y += COLS_H

        # 行区域（可滚动：持仓在上 + 细分隔线 + 自选在下，一目了然无需切换）
        hold_pct = {x.holding.code: x.total_pnl_pct for x in ctl.view.summary.positions if x.has_quote}
        top, bottom = y, y + self._rows_view
        p.save()
        p.setClipRect(QRectF(0, top, CARD_W, self._rows_view))
        ry = top - self._scroll
        name_f, pf, vf = ui_font(12), num_font(12, QFont.Medium), num_font(12, QFont.Medium)
        if not rows:
            p.setFont(ui_font(11.5))
            p.setPen(qc(pal.t3))
            p.drawText(QRectF(PADX, ry + 4, 150, ROW_H), Qt.AlignVCenter | Qt.AlignLeft, "还没有持仓或自选")
            f_link = ui_font(11.5)
            link_w = "＋自选"
            lw_w = QFontMetricsF(f_link).horizontalAdvance(link_w)
            lr_w = QRectF(COL_RIGHT - lw_w, ry + 4, lw_w, ROW_H)
            p.setFont(f_link)
            p.setPen(qc(pal.accent))
            p.drawText(lr_w, Qt.AlignVCenter | Qt.AlignRight, link_w)
            self._zones.append(_Zone(lr_w.adjusted(-4, 0, 4, 0), ctl.open_watch_add))
            link_h = "记一笔"
            lw_h = QFontMetricsF(f_link).horizontalAdvance(link_h)
            lr_h = QRectF(lr_w.left() - 12 - lw_h, ry + 4, lw_h, ROW_H)
            p.drawText(lr_h, Qt.AlignVCenter | Qt.AlignRight, link_h)
            self._zones.append(_Zone(lr_h.adjusted(-4, 0, 4, 0), lambda: ctl.open_trade("")))
        now = time.monotonic()
        div_drawn = False
        for r in rows:
            if has_divider and not r.held and not div_drawn:
                div_drawn = True
                sf = ui_font(9.5)
                left_lbl = f"W {len(watch_rows)}" if pal.stealth else f"自选 {len(watch_rows)}"
                right_lbl = "VOL" if pal.stealth else "成交额"
                llw = QFontMetricsF(sf).horizontalAdvance(left_lbl)
                rlw = QFontMetricsF(sf).horizontalAdvance(right_lbl)
                cy = ry + SECTION_H / 2.0 + 0.5
                p.setFont(sf)
                p.setPen(qc(pal.t3))
                p.drawText(QRectF(PADX, ry + 1, llw + 2, SECTION_H - 1), Qt.AlignVCenter | Qt.AlignLeft, left_lbl)
                p.drawText(QRectF(COL_RIGHT - rlw - 2, ry + 1, rlw + 2, SECTION_H - 1), Qt.AlignVCenter | Qt.AlignRight, right_lbl)
                line_l = PADX + llw + 6
                line_r = COL_RIGHT - rlw - 6
                if line_r > line_l + 6:
                    p.setPen(QPen(qc(pal.line), 1.0))
                    p.drawLine(QPointF(line_l, cy), QPointF(line_r, cy))
                ry += SECTION_H
            rr = QRectF(0, ry, CARD_W, ROW_H)
            pill = QRectF(4, ry + 1, CARD_W - 8, ROW_H - 2)
            selected = r.code == ctl.selected
            p.setPen(Qt.NoPen)
            if selected:
                p.setBrush(mix(pal.t1, pal.bg, 0.05))
                p.drawRoundedRect(pill, 6, 6)
                p.setBrush(muted(pal, r.pct))
                p.drawRoundedRect(QRectF(pill.left(), pill.top() + 4, 2.2, pill.height() - 8), 1.1, 1.1)
            else:
                if rr.top() <= self._hover_y < rr.bottom() and top <= self._hover_y < bottom:
                    p.setBrush(mix(pal.t1, pal.bg, 0.03))
                    p.drawRoundedRect(pill, 6, 6)
                if r.held and has_divider:  # 合并列表中给持仓行左侧一条极淡竖标，一眼区分持仓与自选
                    p.setBrush(mix(pal.accent, pal.bg, 0.52))
                    p.drawRoundedRect(QRectF(6.0, ry + 6.5, 2.0, ROW_H - 13), 1.0, 1.0)
            # 价格闪烁由 sync_snapshot() 驱动，paintEvent 内仅做纯只读渲染
            fl = self._flash.get(r.code)
            if fl is not None and now - fl[0] < self.FLASH_S:
                k = 1.0 - (now - fl[0]) / self.FLASH_S
                c = QColor(muted(pal, 1.0 if fl[1] else -1.0))
                c.setAlphaF(0.18 * k)
                pw = QFontMetricsF(pf).horizontalAdvance(r.price) + 8
                p.setPen(Qt.NoPen)
                p.setBrush(c)
                p.drawRoundedRect(QRectF(COL_PRICE - pw + 4, ry + 4, pw, ROW_H - 8), 4, 4)
            if r.series:
                p.save()
                p.setOpacity(0.8)
                paint_sparkline(p, QRectF(SPARK_L, ry + 6, SPARK_W, ROW_H - 12), r.series, r.base, _MutedPalette(pal), min_span=r.base * 0.004)
                p.restore()
            p.setFont(name_f)
            p.setPen(qc(pal.t1) if r.held else mix(pal.t1, pal.t2, 0.45))
            name_w = SPARK_L - 4 - PADX
            p.drawText(QRectF(PADX, ry, name_w, ROW_H), Qt.AlignVCenter | Qt.AlignLeft,
                       QFontMetricsF(name_f).elidedText(r.name, Qt.ElideRight, name_w))
            p.setFont(pf)
            p.setPen(qc(pal.t2))  # 现价
            p.drawText(QRectF(COL_PRICE - 60, ry, 60, ROW_H), Qt.AlignVCenter | Qt.AlignRight, r.price)
            p.setPen(muted(pal, r.pct))
            p.drawText(QRectF(COL_MID - 60, ry, 60, ROW_H), Qt.AlignVCenter | Qt.AlignRight, fmt.signed_pct(r.pct) if r.pct is not None else "--")
            p.setFont(vf)
            if r.held:  # 持仓：今日盈亏 + 持仓盈亏比例（相对成本）
                if r.top_value is None:
                    today, color = "--", qc(pal.t3)
                elif privacy:
                    today, color = fmt.MASK, qc(pal.t3)
                else:
                    today, color = f"{'+' if r.top_value > 0 else ''}{r.top_value:,.0f}", muted(pal, r.top_value)
                p.setPen(color)
                p.drawText(QRectF(COL_TODAY - 56, ry, 56, ROW_H), Qt.AlignVCenter | Qt.AlignRight, today)
                hp = hold_pct.get(r.code)
                p.setPen(muted(pal, hp))
                p.drawText(QRectF(COL_RIGHT - 56, ry, 56, ROW_H), Qt.AlignVCenter | Qt.AlignRight, fmt.signed_pct(hp) if hp is not None else "--")
            else:  # 自选：成交额
                p.setPen(qc(pal.t3))
                p.drawText(QRectF(COL_RIGHT - 70, ry, 70, ROW_H), Qt.AlignVCenter | Qt.AlignRight, r.top or "--")
            if top <= ry + ROW_H and ry <= bottom:
                vis = QRectF(0, max(ry, top), CARD_W, min(ry + ROW_H, bottom) - max(ry, top))
                self._zones.append(_Zone(vis, lambda c=r.code: ctl.toggle_detail(c), menu_code=r.code))
            ry += ROW_H
            if selected:
                self._paint_detail(p, QRectF(0, ry, CARD_W, DETAIL_H), r, r.held, top, bottom)
                ry += DETAIL_H
        p.restore()
        y = bottom

        # 最新阿狼发言一行摘要（点击直达云端大脑「阿狼」页，悬停看全文）
        alang_post = snap.get("alang_post") if snap is not None else ctl.latest_alang_post()
        if alang_post is not None:
            self._paint_alang_row(p, y, alang_post)
            y += ALANG_H

        # 底部：持仓/自选统计、＋自选、仓位、完整面板
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(PADX, y + 2.5), QPointF(CARD_W - PADX, y + 2.5))
        y += 3
        ff = ui_font(11)
        x = float(PADX)
        summary_txt = f"持仓 {len(held_rows)} · 自选 {len(watch_rows)}" if not pal.stealth else f"H{len(held_rows)} · W{len(watch_rows)}"
        p.setFont(ff)
        p.setPen(qc(pal.t3))
        sw = QFontMetricsF(ff).horizontalAdvance(summary_txt)
        p.drawText(QRectF(x, y, sw + 2, FOOT_H - 2), Qt.AlignVCenter | Qt.AlignLeft, summary_txt)
        x += sw + 8
        add = "＋自选"
        aw = QFontMetricsF(ff).horizontalAdvance(add)
        ar = QRectF(x, y, aw + 2, FOOT_H - 2)
        p.setPen(mix(pal.accent, pal.t2, 0.7))
        p.drawText(ar, Qt.AlignVCenter | Qt.AlignLeft, add)
        self._zones.append(_Zone(ar.adjusted(-3, 0, 3, 2), ctl.open_watch_add))
        x += aw + 8
        if getattr(ctl.settings, "cloud_enabled", True):
            c_on = bool(getattr(ctl, "cloud_online", False))
            cloud_lbl = ("●" if c_on else "○") + (" C" if pal.stealth else " 云端")
            cw = QFontMetricsF(ff).horizontalAdvance(cloud_lbl)
            cr = QRectF(x, y, cw + 2, FOOT_H - 2)
            p.setPen(mix(pal.live if c_on else pal.t3, pal.t2, 0.55) if not pal.stealth else qc(pal.t2 if c_on else pal.t3))
            p.drawText(cr, Qt.AlignVCenter | Qt.AlignLeft, cloud_lbl)
            self._zones.append(_Zone(cr.adjusted(-3, 0, 3, 2), lambda: ctl.open_cloud_hub("events")))
        link = "完整面板 ›"
        lw = QFontMetricsF(ff).horizontalAdvance(link)
        lr = QRectF(COL_RIGHT - lw, y, lw, FOOT_H - 2)
        ratio = ctl.view.position_ratio  # 仓位 = 持仓市值 ÷ 总资产（要先填过现金）
        if ratio is not None:
            nf2 = num_font(11, QFont.Medium)
            val = f"{ratio * 100:.0f}%"
            vw = QFontMetricsF(nf2).horizontalAdvance(val)
            right = lr.left() - 14
            p.setFont(nf2)
            p.setPen(qc(pal.t2))
            p.drawText(QRectF(right - vw, y, vw, FOOT_H - 2), Qt.AlignVCenter | Qt.AlignRight, val)
            p.setFont(ff)
            p.setPen(qc(pal.t3))
            tw = QFontMetricsF(ff).horizontalAdvance("仓位 ")
            p.drawText(QRectF(right - vw - tw, y, tw, FOOT_H - 2), Qt.AlignVCenter | Qt.AlignRight, "仓位 ")
        p.setFont(ff)
        p.setPen(mix(pal.accent, pal.t2, 0.7))
        p.drawText(lr, Qt.AlignVCenter | Qt.AlignRight, link)
        self._zones.append(_Zone(lr.adjusted(-4, 0, 4, 2), lambda: ctl.set_panel_mode("full")))
        self._paint_hover(p)
        p.end()

    def _paint_hover(self, p: QPainter) -> None:
        """鼠标停在今日收益曲线或个股小走势上：那一分钟的竖线、圆点和数值。"""
        pos = self._hover_pos
        if pos is None:
            return
        pal = self.ctl.palette
        near = [m for c, m in self._marks if abs(c.x() - pos.x()) <= 7 and abs(c.y() - pos.y()) <= 9]
        if near:  # 停在操作点上：显示这笔买卖
            c = next(c for c, m in self._marks if m is near[0])
            text = "  ".join(m.text() for m in near[:2])
            f = num_font(10, QFont.Medium)
            p.save()
            p.setFont(f)
            tw = QFontMetricsF(f).horizontalAdvance(text) + 14
            bx = c.x() + 10 if c.x() + 10 + tw <= CARD_W - 4 else c.x() - 10 - tw
            box = QRectF(max(4.0, bx), c.y() - 22, tw, 17)
            p.setPen(QPen(qc(pal.line2), 1.0))
            p.setBrush(qc(pal.bg))
            p.drawRoundedRect(box, 5, 5)
            p.setPen(qc(pal.t1))
            p.drawText(box, Qt.AlignCenter, text)
            p.restore()
            return
        for idx_c, (hit, geom, kind, base, prec) in enumerate(self._curves):
            if not hit.contains(pos):
                continue
            sv = geom.nearest(pos.x())
            if sv is None:
                return
            slot, val = sv
            pt = geom.pt(slot, val)
            r = geom.rect
            p.save()
            p.setClipRect(hit)
            line = QPen(qc(pal.t3), 1.0, Qt.CustomDashLine)
            line.setDashPattern([2, 2])
            p.setPen(line)
            line_bottom = hit.bottom() - 2 if idx_c in self._curve_vols else r.bottom()
            p.drawLine(QPointF(pt.x(), r.top()), QPointF(pt.x(), line_bottom))
            color = muted(pal, val - base)
            p.setPen(QPen(qc(pal.bg), 1.5))
            p.setBrush(color)
            p.drawEllipse(pt, 3.2, 3.2)
            if kind == "pnl":
                money = fmt.MASK if self.ctl.settings.privacy_mode else fmt.signed_money(val)
                text = f"{slot_to_time(slot)}   {money}"
            else:
                pct = (val - base) / base * 100 if base else 0.0
                vol_part = ""
                vmap = self._curve_vols.get(idx_c)
                if vmap is not None:
                    vb = vmap.get(int(round(slot)))
                    if vb is not None:
                        if vb.amount > 0:
                            vol_part = f"  {fmt.amount_cn(vb.amount)}"
                        elif vb.volume > 0:
                            vol_part = f"  {fmt.volume_hands_cn(vb.volume)}"
                text = f"{slot_to_time(slot)}  {val:.{prec}f}  {fmt.signed_pct(pct)}{vol_part}"
            f = num_font(10, QFont.Medium)
            p.setFont(f)
            tw = QFontMetricsF(f).horizontalAdvance(text) + 14
            bx = pt.x() + 8 if pt.x() + 8 + tw <= r.right() else pt.x() - 8 - tw
            box = QRectF(max(r.left(), bx), r.top(), tw, 17)
            p.setPen(QPen(qc(pal.line2), 1.0))
            p.setBrush(qc(pal.bg))
            p.drawRoundedRect(box, 5, 5)
            p.setPen(qc(pal.t1))
            p.drawText(box, Qt.AlignCenter, text)
            p.restore()
            return

    def _paint_market_vol_row(self, p: QPainter, y: float, mv) -> None:
        """精简清单顶部：两市实时成交额 + 较昨日同期放缩量 + 全天预估 + 量能拐点 / 风格强弱。"""
        ctl, pal = self.ctl, self.ctl.palette
        stealth = pal.stealth
        lf = ui_font(10.0)
        vf = num_font(10.5, QFont.Medium)
        base = y + 12.5
        x = float(PADX)

        prefix = "VOL " if stealth else "两市 "
        p.setFont(lf)
        p.setPen(qc(pal.t3))
        p.drawText(QPointF(x, base), prefix)
        x += QFontMetricsF(lf).horizontalAdvance(prefix)

        tot_txt = fmt.amount_cn(mv.total_amount)
        p.setFont(vf)
        p.setPen(qc(pal.t2))
        p.drawText(QPointF(x, base), tot_txt)
        x += QFontMetricsF(vf).horizontalAdvance(tot_txt) + 6

        if mv.delta_amount is not None:
            d_txt = fmt.signed_amount_cn(mv.delta_amount)
            if mv.delta_pct is not None:
                d_txt += f"({mv.delta_pct:+.0f}%)"
            p.setFont(vf)
            p.setPen(muted(pal, mv.delta_amount))
            p.drawText(QPointF(x, base), d_txt)
            x += QFontMetricsF(vf).horizontalAdvance(d_txt) + 6

        # 优先在右侧展示盘中量能拐点（↗缩转放 / ↘放转缩）；无拐点时再画次要的风格强弱
        trend_txt = ""
        trend_font = vf
        trend_col = qc(pal.t2)
        trend_w = 0.0
        if getattr(mv, "vol_trend_label", ""):
            trend_txt = ("+V" if mv.vol_trend == "expand" else "-V") if stealth else mv.vol_trend_label
            trend_font = vf if stealth else ui_font(10.0, QFont.Medium)
            trend_col = qc(pal.t2) if stealth else muted(pal, 1.0 if mv.vol_trend == "expand" else -1.0)
            trend_w = QFontMetricsF(trend_font).horizontalAdvance(trend_txt)

        right_limit = CARD_W - PADX - (trend_w + 6 if trend_txt else 0.0)
        if not mv.is_closed and mv.est_full_amount is not None and mv.est_full_amount > 0:
            est_prefix = "~" if stealth else "估"
            est_val = fmt.amount_cn(mv.est_full_amount)
            est_w = QFontMetricsF(lf).horizontalAdvance(est_prefix) + QFontMetricsF(vf).horizontalAdvance(est_val)
            if x + est_w <= right_limit:
                p.setFont(lf)
                p.setPen(qc(pal.t3))
                p.drawText(QPointF(x, base), est_prefix)
                x += QFontMetricsF(lf).horizontalAdvance(est_prefix)
                p.setFont(vf)
                p.setPen(qc(pal.t2))
                p.drawText(QPointF(x, base), est_val)
                x += QFontMetricsF(vf).horizontalAdvance(est_val) + 6

        if trend_txt and x + trend_w <= CARD_W - PADX:
            p.setFont(trend_font)
            p.setPen(trend_col)
            p.drawText(QRectF(CARD_W - PADX - trend_w - 2, y, trend_w + 2, MKT_VOL_H), Qt.AlignVCenter | Qt.AlignRight, trend_txt)
        elif not trend_txt and mv.style_diff is not None and abs(mv.style_diff) >= 0.15:
            # 右侧微弱风格差（中证1000 vs 沪深300），只在有充足余宽时画，绝不挤碰
            if stealth:
                st_txt = f"S{mv.style_diff:+.1f}"
                st_font = vf
                st_col = qc(pal.t3)
            else:
                st_txt = f"小盘{mv.style_diff:+.1f}%" if mv.style_diff > 0 else f"权重{-mv.style_diff:+.1f}%"
                st_font = lf
                st_col = muted(pal, 1.0) if mv.style_diff > 0 else qc(pal.t3)
            sw = QFontMetricsF(st_font).horizontalAdvance(st_txt)
            if x + sw + 4 <= CARD_W - PADX:
                p.setFont(st_font)
                p.setPen(st_col)
                p.drawText(QRectF(CARD_W - PADX - sw - 2, y, sw + 2, MKT_VOL_H), Qt.AlignVCenter | Qt.AlignRight, st_txt)

        # 点两市量能行直接展开/收起上证分时+量柱
        self._zones.append(_Zone(QRectF(PADX - 4, y, CARD_W - PADX * 2 + 8, MKT_VOL_H), lambda: ctl.toggle_index("sh000001")))

    def _paint_alang_row(self, p: QPainter, y: float, post: dict) -> None:
        """精简清单底部常驻一行最新阿狼发言摘要（低调配色 + 悬停全文 + 点击直达）。"""
        ctl, pal = self.ctl, self.ctl.palette
        stealth = pal.stealth
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(PADX, y + 0.5), QPointF(CARD_W - PADX, y + 0.5))

        row_r = QRectF(4, y + 1.5, CARD_W - 8, ALANG_H - 2.5)
        if row_r.top() <= self._hover_y < row_r.bottom():
            p.setPen(Qt.NoPen)
            p.setBrush(mix(pal.t1, pal.bg, 0.035))
            p.drawRoundedRect(row_r, 5, 5)

        lou = int(post.get("lou") or 0)
        pdate = str(post.get("post_date") or "")
        hhmm = pdate[11:16] if len(pdate) >= 16 else pdate[-5:]
        preview = str(post.get("preview") or post.get("body_text") or "").strip()
        prefix = (f"LOG#{lou}" if lou else "LOG") if stealth else (f"阿狼#{lou}" if lou else "阿狼")
        if post.get("is_edited"):
            prefix += "*" if stealth else "·编"

        tf = ui_font(10.0, QFont.Medium)
        bf = ui_font(10.5)
        nf = num_font(9.5, QFont.Normal)
        x = float(PADX)
        pw = QFontMetricsF(tf).horizontalAdvance(prefix)
        p.setFont(tf)
        p.setPen(qc(pal.t2) if stealth else mix(pal.accent, pal.t2, 0.72))
        p.drawText(QRectF(x, y + 1, pw + 2, ALANG_H - 1), Qt.AlignVCenter | Qt.AlignLeft, prefix)
        x += pw + 6

        tw = QFontMetricsF(nf).horizontalAdvance(hhmm) if hhmm else 0.0
        if hhmm:
            p.setFont(nf)
            p.setPen(qc(pal.t3))
            p.drawText(QRectF(CARD_W - PADX - tw - 2, y + 1, tw + 2, ALANG_H - 1), Qt.AlignVCenter | Qt.AlignRight, hhmm)

        body_w = max(20.0, CARD_W - PADX - x - (tw + 6 if hhmm else 0.0))
        p.setFont(bf)
        p.setPen(qc(pal.t2))
        elided = QFontMetricsF(bf).elidedText(preview, Qt.ElideRight, body_w)
        p.drawText(QRectF(x, y + 1, body_w, ALANG_H - 1), Qt.AlignVCenter | Qt.AlignLeft, elided)

        tip_lines = [f"阿狼 #{lou} · {pdate}" + (" [编辑]" if post.get("is_edited") else "")]
        if post.get("quote_text"):
            tip_lines.append(f"回复 {post.get('quote_author') or '楼友'}：{str(post['quote_text'])[:80]}")
        tip_lines.append(str(post.get("body_text") or preview)[:360])
        tip_lines.append("点击打开云端大脑「阿狼」发言流")
        self._zones.append(
            _Zone(
                QRectF(PADX - 4, y + 1, CARD_W - PADX * 2 + 8, ALANG_H - 1),
                lambda: ctl.open_cloud_hub("alang"),
                tooltip="\n".join(tip_lines),
            )
        )

    def _paint_index_detail(self, p: QPainter, rect: QRectF) -> None:
        """点开的指数：今日分时 + 分钟量柱（能悬停看价量）+ 点位、涨跌、成交额与量比。"""
        ctl, pal = self.ctl, self.ctl.palette
        code = ctl.index_selected
        q = ctl.quotes.get(code)
        p.fillRect(rect, mix(pal.t1, pal.bg, 0.025))
        chart = QRectF(PADX, rect.top() + 5, CARD_W - PADX * 2, 42)
        vol_r = QRectF(PADX, rect.top() + 50, CARD_W - PADX * 2, 16)
        data = ctl.intraday.get(code)
        series = []
        vols: List[VolumeBar] = []
        base = 0.0
        if data is not None:
            series, _avg = build_series(data, q.price if q else 0.0)
            vols = build_volume_series(data)
            base = (q.prev_close if q and q.prev_close > 0 else data.prev_close)
        if len(series) >= 2 and base > 0:
            geom = paint_sparkline(p, chart, series, base, _MutedPalette(pal), fill=True, min_span=base * 0.002, nodes=True, dot=True)
            if geom is not None:
                paint_price_levels(p, chart, geom.lo, geom.hi, ctl.alert_levels_for(code), pal)
                p.setPen(QPen(qc(pal.line), 1.0))
                p.drawLine(QPointF(vol_r.left(), vol_r.top() - 1.5), QPointF(vol_r.right(), vol_r.top() - 1.5))
                if vols:
                    paint_volume_bars(p, vol_r, vols, _MutedPalette(pal), TOTAL_SLOTS, alpha=0.45)
                idx_c = len(self._curves)
                self._curves.append((QRectF(0, rect.top(), CARD_W, 70), geom, "price", base, 2))
                if vols:
                    self._curve_vols[idx_c] = {int(round(b.slot)): b for b in vols}
        else:
            p.setFont(ui_font(10.5))
            p.setPen(qc(pal.t3))
            p.drawText(chart, Qt.AlignCenter, "暂时拿不到分时" if code in ctl.intraday_failed else "走势加载中…")
        info = []
        if q is not None and q.price > 0:
            info.append(f"{ctl.name_of(code)} {q.price:.2f}")
            info.append(f"{'+' if q.change > 0 else ''}{q.change:.2f} {fmt.signed_pct(q.change_pct)}")
            if q.amount > 0:
                info.append(f"额 {fmt.amount_cn(q.amount)}")
            if q.volume_ratio > 0:
                info.append(f"量比 {q.volume_ratio:.2f}")
        lf = ui_font(11)
        close = "收起"
        cw = QFontMetricsF(lf).horizontalAdvance(close)
        cr = QRectF(CARD_W - PADX - cw, rect.top() + 72, cw, 18)

        idx_trend_txt = ""
        idx_trend_font = ui_font(10.0, QFont.Medium)
        idx_trend_col = qc(pal.t2)
        idx_trend_w = 0.0
        mv = ctl.market_volume() if code in ("sh000001", "sz399001") else None
        if mv is not None and getattr(mv, "vol_trend_label", ""):
            idx_trend_txt = ("+V" if mv.vol_trend == "expand" else "-V") if pal.stealth else mv.vol_trend_label
            idx_trend_font = num_font(10.0, QFont.Medium) if pal.stealth else ui_font(10.0, QFont.Medium)
            idx_trend_col = qc(pal.t2) if pal.stealth else muted(pal, 1.0 if mv.vol_trend == "expand" else -1.0)
        else:
            tr = ctl.stock_volume_trend(code)
            if tr.label:
                idx_trend_txt = tr.stealth_label if pal.stealth else tr.label
                idx_trend_font = num_font(10.0, QFont.Medium) if pal.stealth else ui_font(10.0, QFont.Medium)
                idx_trend_col = qc(pal.t2) if pal.stealth else muted(pal, 1.0 if tr.kind in ("expand", "expand_up") else -1.0)
        if idx_trend_txt:
            idx_trend_w = QFontMetricsF(idx_trend_font).horizontalAdvance(idx_trend_txt)
            p.setFont(idx_trend_font)
            p.setPen(idx_trend_col)
            p.drawText(QRectF(cr.left() - 8 - idx_trend_w - 2, rect.top() + 72, idx_trend_w + 2, 18), Qt.AlignVCenter | Qt.AlignRight, idx_trend_txt)

        info_f = num_font(10.0, QFont.Normal)
        info_w = cr.left() - PADX - (idx_trend_w + 14 if idx_trend_txt else 8)
        p.setFont(info_f)
        p.setPen(qc(pal.t3))
        p.drawText(QRectF(PADX, rect.top() + 72, max(40.0, info_w), 18), Qt.AlignVCenter | Qt.AlignLeft,
                   QFontMetricsF(info_f).elidedText(" · ".join(info), Qt.ElideRight, max(40.0, info_w)))
        p.setFont(lf)
        p.setPen(mix(pal.accent, pal.t2, 0.7))
        p.drawText(cr, Qt.AlignVCenter | Qt.AlignRight, close)
        self._zones.append(_Zone(cr.adjusted(-4, -2, 4, 2), lambda: ctl.toggle_index(code)))
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(PADX, rect.bottom() - 0.5), QPointF(CARD_W - PADX, rect.bottom() - 0.5))

    def _paint_detail(self, p: QPainter, rect: QRectF, r, held: bool, top: float, bottom: float) -> None:
        ctl, pal = self.ctl, self.ctl.palette
        privacy = ctl.settings.privacy_mode
        p.fillRect(rect, mix(pal.t1, pal.bg, 0.025))
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(0, rect.bottom() - 0.5), QPointF(CARD_W, rect.bottom() - 0.5))
        code = r.code
        q = ctl.quotes.get(code)
        data = ctl.intraday.get(code)
        vols = build_volume_series(data) if data is not None else []
        chart = QRectF(PADX, rect.top() + 5, CARD_W - PADX * 2, 38)
        vol_r = QRectF(PADX, rect.top() + 46, CARD_W - PADX * 2, 16)
        if r.series:
            p.save()
            p.setOpacity(0.88)
            geom = paint_sparkline(p, chart, r.series, r.base, _MutedPalette(pal), min_span=r.base * 0.004, nodes=True, dot=True)
            if geom is not None:
                paint_price_levels(p, chart, geom.lo, geom.hi, ctl.alert_levels_for(code), pal)
                p.setPen(QPen(qc(pal.line), 1.0))
                p.drawLine(QPointF(vol_r.left(), vol_r.top() - 1.5), QPointF(vol_r.right(), vol_r.top() - 1.5))
                if vols:
                    paint_volume_bars(p, vol_r, vols, _MutedPalette(pal), TOTAL_SLOTS, alpha=0.45)
                vis_top, vis_bottom = max(rect.top(), top), min(rect.top() + 65, bottom)
                if vis_bottom > vis_top:
                    prec = q.precision if q is not None else 2
                    idx_c = len(self._curves)
                    self._curves.append((QRectF(0, vis_top, CARD_W, vis_bottom - vis_top), geom, "price", r.base, prec))
                    if vols:
                        self._curve_vols[idx_c] = {int(round(b.slot)): b for b in vols}
            p.restore()
            if geom is not None and held is not None:  # 今天的买卖点：B 买 / S 卖
                for c, m in paint_trade_marks(p, geom.pt, chart, ctl.trade_marks(code), pal):
                    if top <= c.y() <= bottom:
                        self._marks.append((c, m))
        else:
            p.setFont(ui_font(10.5))
            p.setPen(qc(pal.t3))
            p.drawText(chart, Qt.AlignCenter, "走势加载中…")

        # 第一行小字：成交额 / 换手 / 量比 / 防守或 MA5，右侧附量能拐点（↗缩转放 / ↘放转缩）
        vol_info: List[str] = []
        if q is not None and q.price > 0:
            pr = q.precision
            if q.amount > 0:
                vol_info.append(f"额 {fmt.amount_cn(q.amount)}")
            if q.turnover > 0:
                vol_info.append(f"换 {q.turnover:.1f}%")
            if q.volume_ratio > 0:
                vol_info.append(f"量比 {q.volume_ratio:.2f}")
            # 优先展示防守价距离，其次展示 MA5
            low_alert = next((a.low_price for a in ctl.store.config.alerts if a.enabled and a.code == code and a.low_price), None)
            if low_alert is not None and low_alert > 0:
                buf = (q.price / low_alert - 1.0) * 100.0
                vol_info.append(f"防 {low_alert:.{pr}f}({buf:+.1f}%)")
            else:
                ma5 = ctl.ma_for(code).get(5)
                if ma5 is not None and ma5 > 0:
                    diff = (q.price / ma5 - 1.0) * 100.0
                    vol_info.append(f"MA5 {ma5:.{pr}f}({diff:+.1f}%)")

        trend = ctl.stock_volume_trend(code)
        t_txt = (trend.stealth_label if pal.stealth else trend.label) if trend.label else ""
        t_w = 0.0
        if t_txt:
            t_font = num_font(10.0, QFont.Medium) if pal.stealth else ui_font(10.0, QFont.Medium)
            t_col = qc(pal.t2) if pal.stealth else muted(pal, 1.0 if trend.kind in ("expand", "expand_up") else -1.0)
            t_w = QFontMetricsF(t_font).horizontalAdvance(t_txt)
            p.setFont(t_font)
            p.setPen(t_col)
            p.drawText(QRectF(CARD_W - PADX - t_w - 2, rect.top() + 66, t_w + 2, 15), Qt.AlignVCenter | Qt.AlignRight, t_txt)

        vf_info = num_font(10.0, QFont.Normal)
        avail_w = CARD_W - PADX * 2 - (t_w + 8 if t_txt else 0.0)
        p.setFont(vf_info)
        p.setPen(qc(pal.t3))
        p.drawText(QRectF(PADX, rect.top() + 66, avail_w, 15), Qt.AlignVCenter | Qt.AlignLeft,
                   QFontMetricsF(vf_info).elidedText(" · ".join(vol_info), Qt.ElideRight, avail_w))

        # 第二行小字：持仓成本/占比 或 自选昨收/均线
        info: List[str] = []
        if held:
            pos = next((x for x in ctl.view.summary.positions if x.holding.code == code), None)
            if pos is not None:
                info.append(f"成本 {pos.holding.cost:.3f}")
                if not privacy:
                    info.append(f"{fmt.shares_text(pos.holding.shares)}股")
                if pos.total_pnl_pct is not None:
                    info.append(f"持仓 {fmt.signed_pct(pos.total_pnl_pct)}")
                w = ctl.view.weights.get(code)
                if w is not None and pos.has_quote:
                    info.append(f"占比 {w * 100:.0f}%")
        elif q is not None:
            pr = q.precision
            info.append(f"昨收 {q.prev_close:.{pr}f}")
            mas = ctl.ma_for(code)
            has_low = any(a.enabled and a.code == code and a.low_price for a in ctl.store.config.alerts)
            if has_low and mas.get(5):
                info.append(f"MA5 {mas[5]:.{pr}f}")
            if mas.get(13):
                info.append(f"MA13 {mas[13]:.{pr}f}")
            if mas.get(20):
                info.append(f"MA20 {mas[20]:.{pr}f}")
        p.drawText(QRectF(PADX, rect.top() + 82, CARD_W - PADX * 2, 15), Qt.AlignVCenter | Qt.AlignLeft, " · ".join(info))

        links: List[Tuple[str, Callable[[], None]]] = [("买入", lambda: ctl.open_trade(code, "buy"))]
        if held:
            links.append(("卖出", lambda: ctl.open_trade(code, "sell")))
        links.append(("预警", lambda: ctl.open_alert(code)))
        if held:
            links.append(("改持仓", lambda: ctl.open_holding(code)))
        else:
            links.append(("移出自选", lambda: ctl.remove_watch(code)))
        links.append(("看大图", lambda: ctl.set_panel_mode("full", code)))
        lf = ui_font(11)
        x = float(PADX)
        ly = rect.top() + 99
        p.setFont(lf)
        p.setPen(mix(pal.accent, pal.t2, 0.7))
        for label, action in links:
            w = QFontMetricsF(lf).horizontalAdvance(label)
            lr = QRectF(x, ly, w, 18)
            p.drawText(lr, Qt.AlignVCenter | Qt.AlignLeft, label)
            if top <= lr.top() and lr.bottom() <= bottom:
                self._zones.append(_Zone(lr.adjusted(-3, -2, 3, 2), action))
            x += w + 13


class _MutedPalette:
    """给走势线用的淡色版色板（只替换涨跌色，其余照旧）。"""

    def __init__(self, pal: Palette) -> None:
        self._pal = pal
        self.up = muted(pal, 1.0).name()
        self.down = muted(pal, -1.0).name()
        self.flat = pal.flat

    def __getattr__(self, item):
        return getattr(self._pal, item)


class QuietPanel(QWidget):
    def __init__(self, ctl: "FloaterApp") -> None:
        super().__init__()
        self.ctl = ctl
        self._apply_flags(ctl.settings.always_on_top)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowTitle("StockFloater")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SIDE, TOP, SIDE, BOTTOM)
        lay.setSpacing(0)
        self.body = QuietBody(ctl, self)
        lay.addWidget(self.body)
        self._deactivate_timer = QTimer(self)
        self._deactivate_timer.setSingleShot(True)
        self._deactivate_timer.setInterval(140)
        self._deactivate_timer.timeout.connect(self._on_deactivated)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(120)
        self._fade.valueChanged.connect(lambda v: self.setWindowOpacity(float(v)))

    def _apply_flags(self, on_top: bool) -> None:
        flags = Qt.FramelessWindowHint | Qt.Tool
        if on_top:
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    def set_on_top(self, on_top: bool) -> None:
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) != on_top:
            visible = self.isVisible()
            self._apply_flags(on_top)
            if visible:
                self.show()

    def apply_palette(self) -> None:
        self.update()
        self.body.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.ctl.palette
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.body.geometry())
        draw_shadow(p, rect, RADIUS, blur=22, dy=7, alpha=pal.shadow * 0.20)  # 远处一层大而淡
        draw_shadow(p, rect, RADIUS, blur=6, dy=1, alpha=pal.shadow * 0.22)  # 贴边一层小而实
        grad = QLinearGradient(0, rect.top(), 0, rect.bottom())
        grad.setColorAt(0.0, qc(pal.bg))
        grad.setColorAt(1.0, mix(pal.t1, pal.bg, 0.018))
        p.setPen(QPen(qc(pal.line2), 1.0))
        p.setBrush(QBrush(grad))
        p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)
        p.end()

    # ---------------------------------------------------------------- 内容与位置

    def refresh(self) -> None:
        self.body.sync_snapshot()
        avail = self._avail()
        h = self.body.fit(avail.height() - 16 - TOP - BOTTOM)
        self.setFixedSize(CARD_W + SIDE * 2, h + TOP + BOTTOM)
        self.reposition()
        self.body.update()

    def _avail(self) -> QRect:
        orb = self.ctl.orb.orb_rect_global()
        screen = QGuiApplication.screenAt(orb.center()) or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

    def reposition(self) -> None:
        orb = self.ctl.orb.orb_rect_global()
        avail = self._avail()
        card_h = self.body.height()
        gap = 8
        x = orb.left() - gap - CARD_W if orb.center().x() > avail.center().x() else orb.right() + 1 + gap
        y = orb.bottom() + 1 - card_h if orb.center().y() > avail.center().y() else orb.top()
        x = max(avail.left() + 6, min(x, avail.right() + 1 - CARD_W - 6))
        y = max(avail.top() + 6, min(y, avail.bottom() + 1 - card_h - 6))
        self.move(x - SIDE, y - TOP)

    # ---------------------------------------------------------------- 显示 / 收起

    def show_panel(self, activate: bool = True) -> None:
        self.refresh()
        target = float(self.ctl.settings.opacity)
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
            self._fade.stop()
            self._fade.setStartValue(0.0)
            self._fade.setEndValue(target)
            self._fade.start()
        if activate:
            self.raise_()
            self.activateWindow()

    def hide_panel(self) -> None:
        self._fade.stop()
        self.hide()

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        capture.apply(self)  # 截图、共享屏幕时不出现

    def changeEvent(self, e) -> None:  # type: ignore[override]
        if e.type() == QEvent.ActivationChange and not self.isActiveWindow() and self.isVisible():
            self._deactivate_timer.start()
        super().changeEvent(e)

    def _on_deactivated(self) -> None:
        if not self.isActiveWindow() and self.isVisible():
            self.ctl.on_panel_deactivated()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self.ctl.on_hover("panel", True)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self.ctl.on_hover("panel", False)
        super().leaveEvent(e)

    def keyPressEvent(self, e) -> None:  # type: ignore[override]
        if e.key() == Qt.Key_Escape:
            self.ctl.hide_panel()
            e.accept()
            return
        super().keyPressEvent(e)

    def closeEvent(self, e) -> None:  # type: ignore[override]
        e.ignore()
        self.ctl.hide_panel()
