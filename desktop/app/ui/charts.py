"""图表：行内走势线、分时图（悬停十字线）、日 K 图。全部自绘。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from app.quote_service import BEIJING_TZ, IntradayData, KBar, get_market_status
from app.ui import fmt
from app.ui.theme import Palette, get_palette, mix, num_font, pnl_color, qc, ui_font

TOTAL_SLOTS = 241  # 09:30-11:30 => 0..120，13:00-15:00 => 121..241
Series = List[Tuple[float, float]]  # (分钟槽位, 数值)


def minute_slot(time_str: str) -> Optional[float]:
    """HH:MM -> A 股全天分钟槽位；无法解析返回 None。"""
    parts = time_str.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        minutes = int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None
    if minutes <= 9 * 60 + 30:
        return 0.0
    if minutes <= 11 * 60 + 30:
        return float(minutes - (9 * 60 + 30))
    if minutes < 13 * 60:
        return 120.0
    if minutes <= 15 * 60:
        return float(121 + minutes - 13 * 60)
    return float(TOTAL_SLOTS)


def slot_to_time(slot: float) -> str:
    s = int(round(slot))
    minutes = 9 * 60 + 30 + s if s <= 120 else 13 * 60 + (s - 121)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def build_series(data: Optional[IntradayData], live_price: float = 0.0) -> Tuple[Series, Series]:
    """分时价格序列与均价序列；交易中把最新价接到末尾。"""
    prices: Series = []
    avgs: Series = []
    if data is not None:
        for pt in data.points:
            slot = minute_slot(pt.time_str)
            if slot is None:
                continue
            prices.append((slot, pt.price))
            if pt.avg_price:
                avgs.append((slot, pt.avg_price))
    if live_price > 0 and get_market_status()[1]:
        now = datetime.now(BEIJING_TZ)
        now_slot = minute_slot(now.strftime("%H:%M"))
        if now_slot is not None:
            if prices and now_slot <= prices[-1][0]:
                prices[-1] = (prices[-1][0], live_price)
            elif data is not None and (not data.date or data.date in (now.strftime("%Y%m%d"), now.strftime("%Y-%m-%d"))):
                prices.append((now_slot, live_price))
    return prices, avgs


@dataclass
class VolumeBar:
    """单分钟分时成交量柱。"""

    slot: float
    volume: float  # 手
    amount: float  # 元
    up: bool = True


@dataclass
class PriceLevel:
    """叠加在走势图上的防守 / 压力参考线（如预警跌破价、涨破价）。"""

    price: float
    label: str
    color: str


def build_volume_series(data: Optional[IntradayData]) -> List[VolumeBar]:
    """从分时数据提取每分钟量柱，涨跌色按本分钟相对上一分钟（首分钟相对昨收）确定。"""
    if data is None or not data.points:
        return []
    bars: List[VolumeBar] = []
    prev_p = data.prev_close
    for pt in data.points:
        slot = minute_slot(pt.time_str)
        if slot is None:
            continue
        up = pt.price >= prev_p if prev_p > 0 else True
        prev_p = pt.price
        if pt.volume > 0 or pt.amount > 0:
            bars.append(VolumeBar(slot=slot, volume=pt.volume, amount=pt.amount, up=up))
    return bars


def paint_volume_bars(
    p: QPainter,
    rect: QRectF,
    bars: Sequence[VolumeBar],
    palette: Palette,
    total_slots: float = TOTAL_SLOTS,
    alpha: float = 0.55,
) -> Tuple[float, bool]:
    """在 rect 里画分时分钟量柱。返回 (最大单分钟数值, 是否用成交额绘图)。"""
    if not bars or rect.height() <= 2 or rect.width() <= 2:
        return 0.0, False
    use_amount = not any(b.volume > 0 for b in bars)
    vals = [b.amount if use_amount else b.volume for b in bars]
    max_v = max(vals) if vals else 0.0
    if max_v <= 0:
        return 0.0, use_amount
    p.save()
    p.setRenderHint(QPainter.Antialiasing, False)
    p.setPen(Qt.NoPen)
    bw = max(1.0, min(2.4, (rect.width() - 2) / max(1.0, total_slots) * 0.78))
    up_c = qc(palette.up, alpha)
    dn_c = qc(palette.down, alpha)
    h_avail = max(1.0, rect.height() - 2.0)
    for b, v in zip(bars, vals):
        if v <= 0:
            continue
        cx = rect.left() + 1.0 + b.slot / total_slots * (rect.width() - 2.0)
        bh = max(1.0, (v / max_v) * h_avail)
        p.setBrush(up_c if b.up else dn_c)
        p.drawRect(QRectF(cx - bw / 2.0, rect.bottom() - bh, bw, bh))
    p.restore()
    return max_v, use_amount


def paint_price_levels(
    p: QPainter,
    plot: QRectF,
    lo: float,
    hi: float,
    levels: Sequence[PriceLevel],
    palette: Palette,
    align_left: bool = False,
) -> None:
    """在纵轴范围内画防守 / 压力虚线和内侧小标牌（不在范围内的不撑爆纵轴）。"""
    if not levels or hi <= lo:
        return
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    font = num_font(8.5, QFont.Medium)
    p.setFont(font)
    fm = QFontMetricsF(font)
    for lv in levels:
        if lv.price < lo or lv.price > hi:
            continue
        y = plot.bottom() - (lv.price - lo) / (hi - lo) * plot.height()
        pen = QPen(qc(lv.color, 0.62), 1.0, Qt.CustomDashLine)
        pen.setDashPattern([2, 3])
        p.setPen(pen)
        p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        if lv.label:
            tw = fm.horizontalAdvance(lv.label) + 8
            bh = 13.0
            by = max(plot.top() + 1.0, min(y - bh / 2.0, plot.bottom() - bh - 1.0))
            bx = (plot.left() + 3.0) if align_left else (plot.right() - tw - 2.0)
            box = QRectF(bx, by, tw, bh)
            p.setPen(Qt.NoPen)
            p.setBrush(qc(palette.bg, 0.86))
            p.drawRoundedRect(box, 3, 3)
            p.setPen(qc(lv.color, 0.92))
            p.drawText(box, Qt.AlignCenter, lv.label)
    p.restore()


@dataclass
class TradeMark:
    """走势线上的一个操作点：今天记过的一笔买入 / 卖出。"""

    slot: float  # 分钟槽位
    price: float
    buy: bool
    shares: float
    time: str = ""  # HH:MM

    def text(self) -> str:
        sh = f"{int(round(self.shares))}" if abs(self.shares - round(self.shares)) < 1e-6 else f"{self.shares:g}"
        return f"{self.time} {'买入' if self.buy else '卖出'} {sh} 股 @{self.price:g}"


def paint_trade_marks(p: QPainter, to_point, rect: QRectF, marks: Sequence[TradeMark], palette: Palette, r: float = 5.5) -> List[Tuple[QPointF, TradeMark]]:
    """在线上画操作点：红底 B 是买、绿底 S 是卖。to_point(槽位, 价格) 换算成屏幕坐标；超出图的范围就贴着边画。
    返回每个点的位置（悬停时用）。"""
    out: List[Tuple[QPointF, TradeMark]] = []
    if not marks:
        return out
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    font = num_font(7.5, QFont.Bold)
    p.setFont(font)
    for m in marks:
        c = to_point(m.slot, m.price)
        c = QPointF(max(rect.left() + r, min(c.x(), rect.right() - r)), max(rect.top() + r, min(c.y(), rect.bottom() - r)))
        fill = mix(palette.up if m.buy else palette.down, palette.t2, 0.85)
        p.setPen(QPen(qc(palette.bg), 1.2))
        p.setBrush(fill)
        p.drawEllipse(c, r, r)
        p.setPen(qc("#FFFFFF"))
        p.drawText(QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r), Qt.AlignCenter, "B" if m.buy else "S")
        out.append((c, m))
    p.restore()
    return out


# 盘中的几个时间节点（分钟槽位, 标注）：画淡竖线、在横轴下面标出来
TIME_NODES = ((60.0, "10:30"), (120.5, "11:30/13:00"), (181.0, "14:00"))


def smooth_path(points: Sequence[QPointF], min_dx: float = 1.2) -> QPainterPath:
    """把一串点连成平滑的线：先把横向挤在一个像素里的点合并（取平均，去掉锯齿和毛刺），
    再用“经过相邻两点中点”的二次曲线连起来——线条圆顺，但不会冲过真实的最高、最低点。"""
    pts: List[QPointF] = []
    bucket: List[QPointF] = []
    for q in points:
        if bucket and q.x() - bucket[0].x() >= min_dx:
            pts.append(QPointF(sum(b.x() for b in bucket) / len(bucket), sum(b.y() for b in bucket) / len(bucket)))
            bucket = []
        bucket.append(q)
    if bucket:
        pts.append(QPointF(bucket[-1].x(), sum(b.y() for b in bucket) / len(bucket)))
    if points:
        pts[-1] = QPointF(points[-1])  # 最后一个点保持原样：它就是“现在”
    path = QPainterPath(pts[0]) if pts else QPainterPath()
    if len(pts) < 3:
        for q in pts[1:]:
            path.lineTo(q)
        return path
    for i in range(1, len(pts) - 1):
        mid = QPointF((pts[i].x() + pts[i + 1].x()) / 2, (pts[i].y() + pts[i + 1].y()) / 2)
        path.quadTo(pts[i], mid)
    path.lineTo(pts[-1])
    return path


def paint_time_nodes(p: QPainter, left: float, width: float, top: float, bottom: float, palette: Palette, total_slots: float = TOTAL_SLOTS) -> None:
    """10:30、11:30/13:00、14:00 三条很淡的竖线。"""
    p.save()
    pen = QPen(qc(palette.line), 1.0, Qt.CustomDashLine)
    pen.setDashPattern([2, 3])
    p.setPen(pen)
    for slot, _label in TIME_NODES:
        x = left + slot / total_slots * width
        p.drawLine(QPointF(x, top), QPointF(x, bottom))
    p.restore()


class SparkGeom:
    """一条走势线在屏幕上的位置换算，悬停取数用。"""

    def __init__(self, rect: QRectF, lo: float, hi: float, total_slots: float, series: Sequence[Tuple[float, float]]) -> None:
        self.rect, self.lo, self.hi, self.total = QRectF(rect), lo, hi, total_slots
        self.series = list(series)

    def pt(self, slot: float, val: float) -> QPointF:
        r = self.rect
        return QPointF(r.left() + 1 + slot / self.total * (r.width() - 2), r.bottom() - 1 - (val - self.lo) / (self.hi - self.lo) * (r.height() - 2))

    def nearest(self, x: float) -> Optional[Tuple[float, float]]:
        """离横坐标 x 最近的那个点 (槽位, 数值)；鼠标在已经走过的时间之外就取最后一个点。"""
        if not self.series:
            return None
        r = self.rect
        slot = (x - r.left() - 1) / max(1.0, r.width() - 2) * self.total
        return min(self.series, key=lambda sv: abs(sv[0] - slot))


def paint_sparkline(
    p: QPainter,
    rect: QRectF,
    series: Sequence[Tuple[float, float]],
    base: float,
    palette: Palette,
    fill: bool = False,
    min_span: float = 0.0,
    total_slots: float = TOTAL_SLOTS,
    nodes: bool = False,
    dot: bool = False,
) -> Optional[SparkGeom]:
    """在 rect 里画一条小走势线。base 是基准值（昨收或 0），线的颜色看最后一个点在基准之上还是之下。
    nodes：画 10:30 / 11:30 / 14:00 的淡竖线；dot：末端画个小圆点标出“现在”。返回位置换算（悬停取数用）。"""
    if len(series) < 2:
        return None
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    vals = [v for _, v in series] + [base]
    lo, hi = min(vals), max(vals)
    span = max(hi - lo, min_span, 1e-9)
    mid = (hi + lo) / 2
    lo, hi = mid - span / 2 * 1.08, mid + span / 2 * 1.08
    geom = SparkGeom(rect, lo, hi, total_slots, series)
    pt = geom.pt

    if nodes:
        paint_time_nodes(p, rect.left() + 1, rect.width() - 2, rect.top(), rect.bottom(), palette, total_slots)
    last = series[-1][1]
    color = qc(pnl_color(last - base, palette))
    path = smooth_path([pt(s, v) for s, v in series])
    if fill:
        area = QPainterPath(path)
        area.lineTo(pt(series[-1][0], lo).x(), rect.bottom())
        area.lineTo(pt(series[0][0], lo).x(), rect.bottom())
        area.closeSubpath()
        grad = QLinearGradient(0, rect.top(), 0, rect.bottom())
        top = QColor(color)
        top.setAlphaF(0.24)
        bottom = QColor(color)
        bottom.setAlphaF(0.0)
        grad.setColorAt(0.0, top)
        grad.setColorAt(1.0, bottom)
        p.fillPath(area, QBrush(grad))
    base_y = pt(0, base).y()
    pen = QPen(qc(palette.line2), 1.0, Qt.CustomDashLine)
    pen.setDashPattern([2, 2])
    p.setPen(pen)
    p.drawLine(QPointF(rect.left() + 1, base_y), QPointF(rect.right() - 1, base_y))
    p.setPen(QPen(color, 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawPath(path)
    if dot:
        end = pt(*series[-1])
        halo = QColor(color)
        halo.setAlphaF(0.22)
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(end, 4.2, 4.2)
        p.setBrush(color)
        p.drawEllipse(end, 2.2, 2.2)
    p.restore()
    return geom


class _ChartBase(QWidget):
    HEIGHT = 172
    VOL_H = 30.0  # 底部成交量柱区域高度
    VOL_GAP = 6.0  # 价格区与量柱区之间的间距
    L, R, T, B = 4.0, 46.0, 8.0, 16.0  # 左、右（留给刻度）、上、下（留给时间）

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(self.HEIGHT)
        self.setMouseTracking(True)
        self._pal: Palette = get_palette("dark")
        self._hover_x: Optional[float] = None
        self._message = "加载中…"
        self._levels: List[PriceLevel] = []

    def set_palette(self, palette: Palette) -> None:
        self._pal = palette
        self.update()

    def set_levels(self, levels: Sequence[PriceLevel]) -> None:
        self._levels = list(levels)
        self.update()

    def plot_rect(self) -> QRectF:
        """主价格绘图区域（上部）。"""
        total_h = self.height() - self.T - self.B
        price_h = max(40.0, total_h - self.VOL_H - self.VOL_GAP)
        return QRectF(self.L, self.T, self.width() - self.L - self.R, price_h)

    def vol_rect(self) -> QRectF:
        """成交量柱绘图区域（下部）。"""
        pr = self.plot_rect()
        return QRectF(pr.left(), pr.bottom() + self.VOL_GAP, pr.width(), self.VOL_H)

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._hover_x = None
        self.update()

    def mouseMoveEvent(self, e) -> None:  # type: ignore[override]
        self._hover_x = e.position().x()
        self.update()
        e.ignore()

    def _grid(self, p: QPainter, plot: QRectF, vol: Optional[QRectF] = None) -> None:
        p.setPen(QPen(qc(self._pal.line), 1.0))
        p.drawLine(plot.topLeft(), plot.topRight())
        p.drawLine(plot.bottomLeft(), plot.bottomRight())
        if vol is not None:
            p.drawLine(vol.topLeft(), vol.topRight())
            p.drawLine(vol.bottomLeft(), vol.bottomRight())
        for slot, _label in TIME_NODES:  # 10:30、11:30/13:00、14:00
            x = plot.left() + slot / TOTAL_SLOTS * plot.width()
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            if vol is not None:
                p.drawLine(QPointF(x, vol.top()), QPointF(x, vol.bottom()))

    def _empty(self, p: QPainter) -> None:
        p.setFont(ui_font(11.5))
        p.setPen(qc(self._pal.t3))
        p.drawText(QRectF(self.rect()), Qt.AlignCenter, self._message)

    def _tip(self, p: QPainter, plot: QRectF, x: float, text: str) -> None:
        font = num_font(10, QFont.Medium)
        p.setFont(font)
        tw = QFontMetricsF(font).horizontalAdvance(text) + 14
        bx = x + 8 if x + 8 + tw < plot.right() else x - 8 - tw
        box = QRectF(max(plot.left(), bx), plot.top() + 2, tw, 17)
        p.setPen(QPen(qc(self._pal.line2), 1.0))
        p.setBrush(qc(self._pal.bg))
        p.drawRoundedRect(box, 5, 5)
        p.setPen(qc(self._pal.t1))
        p.drawText(box, Qt.AlignCenter, text)


class IntradayChart(_ChartBase):
    """分时图：昨收基准线、均价线、分钟量柱、防守参考线与涨跌幅刻度，悬停看每分钟价量。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._data: Optional[IntradayData] = None
        self._prices: Series = []
        self._avgs: Series = []
        self._vols: List[VolumeBar] = []
        self._vol_by_slot: dict[int, VolumeBar] = {}
        self._marks: List[TradeMark] = []  # 今天的买卖点

    def set_marks(self, marks: Sequence[TradeMark]) -> None:
        self._marks = list(marks)
        self.update()

    def clear(self, message: str = "加载中…") -> None:
        self._data, self._prices, self._avgs, self._vols = None, [], [], []
        self._vol_by_slot = {}
        self._message = message
        self.update()

    def set_data(self, data: Optional[IntradayData], live_price: float = 0.0) -> None:
        self._data = data
        if data is None:
            self._prices, self._avgs, self._vols, self._vol_by_slot = [], [], [], {}
            self._message = "暂时拿不到分时数据"
        else:
            self._prices, self._avgs = build_series(data, live_price)
            self._vols = build_volume_series(data)
            self._vol_by_slot = {int(round(b.slot)): b for b in self._vols}
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self._pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self._data is None or not self._prices:
            self._empty(p)
            p.end()
            return
        plot = self.plot_rect()
        vrect = self.vol_rect()
        pc = self._data.prev_close
        prec = self._data.precision
        vals = [v for _, v in self._prices] + [v for _, v in self._avgs]
        dev = max([abs(v - pc) for v in vals] + [pc * 0.002]) * 1.15
        lo, hi = pc - dev, pc + dev

        def xy(slot: float, val: float) -> QPointF:
            return QPointF(plot.left() + slot / TOTAL_SLOTS * plot.width(), plot.bottom() - (val - lo) / (hi - lo) * plot.height())

        self._grid(p, plot, vrect)
        base_y = xy(0, pc).y()
        zero = QPen(qc(pal.t3, 0.7), 1.0, Qt.CustomDashLine)
        zero.setDashPattern([3, 3])
        p.setPen(zero)
        p.drawLine(QPointF(plot.left(), base_y), QPointF(plot.right(), base_y))

        last = self._prices[-1][1]
        color = qc(pnl_color(last - pc, pal))
        line = smooth_path([xy(s, v) for s, v in self._prices])
        area = QPainterPath(line)
        area.lineTo(xy(self._prices[-1][0], lo).x(), plot.bottom())
        area.lineTo(xy(self._prices[0][0], lo).x(), plot.bottom())
        area.closeSubpath()
        grad = QLinearGradient(0, plot.top(), 0, plot.bottom())
        c0 = QColor(color)
        c0.setAlphaF(0.24)
        c1 = QColor(color)
        c1.setAlphaF(0.0)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(1.0, c1)
        p.fillPath(area, QBrush(grad))

        # 防守 / 压力预警虚线（落在可视范围内才画）
        paint_price_levels(p, plot, lo, hi, self._levels, pal)

        p.setBrush(Qt.NoBrush)
        if len(self._avgs) >= 2 and not self._data.is_index:
            avg = smooth_path([xy(s, v) for s, v in self._avgs])
            p.setPen(QPen(qc(pal.warn), 1.1))
            p.drawPath(avg)
        p.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(line)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(xy(*self._prices[-1]), 2.6, 2.6)
        mark_pts = paint_trade_marks(p, xy, plot, self._marks, pal)

        # 下部：分钟成交量柱
        max_vol, used_amt = paint_volume_bars(p, vrect, self._vols, pal, TOTAL_SLOTS, alpha=0.58)

        # 刻度
        f = num_font(9.5, QFont.Medium)
        p.setFont(f)
        dev_pct = dev / pc * 100.0
        rx = plot.right() + 5
        rw = self.width() - rx
        p.setPen(qc(pal.up))
        p.drawText(QRectF(rx, plot.top() - 6, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, f"+{dev_pct:.2f}%")
        p.setPen(qc(pal.t3))
        p.drawText(QRectF(rx, base_y - 6, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, "0.00%")
        p.setPen(qc(pal.down))
        p.drawText(QRectF(rx, plot.bottom() - 6, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, f"-{dev_pct:.2f}%")
        p.setPen(qc(pal.t3))
        p.drawText(QRectF(plot.left() + 3, plot.top() + 2, 90, 12), Qt.AlignLeft | Qt.AlignVCenter, f"{hi:.{prec}f}")
        p.drawText(QRectF(plot.left() + 3, plot.bottom() - 14, 90, 12), Qt.AlignLeft | Qt.AlignVCenter, f"{lo:.{prec}f}")
        if max_vol > 0:
            vol_label = fmt.amount_cn(max_vol) if used_amt else fmt.volume_hands_cn(max_vol).replace("手", "")
            p.drawText(QRectF(rx, vrect.top() - 1, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, vol_label)
            p.setFont(ui_font(8.5))
            p.drawText(QRectF(rx, vrect.bottom() - 11, rw, 11), Qt.AlignLeft | Qt.AlignVCenter, "分时量")
            p.setFont(f)
        ty = vrect.bottom() + 3
        p.drawText(QRectF(plot.left(), ty, 50, 12), Qt.AlignLeft | Qt.AlignVCenter, "09:30")
        for slot, label in TIME_NODES:  # 和网格竖线对齐
            cx = plot.left() + slot / TOTAL_SLOTS * plot.width()
            p.drawText(QRectF(cx - 40, ty, 80, 12), Qt.AlignCenter, label)
        p.drawText(QRectF(plot.right() - 50, ty, 50, 12), Qt.AlignRight | Qt.AlignVCenter, "15:00")

        # 悬停十字线（贯通价格区 + 量柱区）
        if self._hover_x is not None and plot.left() <= self._hover_x <= plot.right():
            slot = (self._hover_x - plot.left()) / plot.width() * TOTAL_SLOTS
            idx = min(range(len(self._prices)), key=lambda i: abs(self._prices[i][0] - slot))
            s, v = self._prices[idx]
            hp = xy(s, v)
            cross = QPen(qc(pal.t2, 0.6), 1.0, Qt.CustomDashLine)
            cross.setDashPattern([3, 3])
            p.setPen(cross)
            p.drawLine(QPointF(hp.x(), plot.top()), QPointF(hp.x(), vrect.bottom()))
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawEllipse(hp, 3.0, 3.0)
            pct = (v - pc) / pc * 100.0
            near = [m for c, m in mark_pts if abs(c.x() - self._hover_x) <= 7]
            if near:  # 鼠标在操作点上：显示这笔买卖
                self._tip(p, plot, hp.x(), "  ".join(m.text() for m in near[:2]))
            else:
                vb = self._vol_by_slot.get(int(round(s)))
                vol_part = ""
                if vb is not None:
                    if vb.amount > 0:
                        vol_part = f"  {fmt.amount_cn(vb.amount)}"
                    elif vb.volume > 0:
                        vol_part = f"  {fmt.volume_hands_cn(vb.volume)}"
                self._tip(p, plot, hp.x(), f"{slot_to_time(s)}  {v:.{prec}f}  {'+' if pct > 0 else ''}{pct:.2f}%{vol_part}")
        p.end()


class KlineChart(_ChartBase):
    """日 K：蜡烛 + MA5 / MA13 / MA20 + 日 K 成交量柱 + 防守参考线，悬停看当天开收量。"""

    SHOW = 46

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._bars: List[KBar] = []
        self._prec = 2

    def clear(self, message: str = "加载中…") -> None:
        self._bars = []
        self._message = message
        self.update()

    def set_bars(self, bars: Optional[Sequence[KBar]], precision: int = 2) -> None:
        self._prec = precision
        if not bars:
            self._bars = []
            self._message = "暂时拿不到日 K 数据"
        else:
            self._bars = list(bars)
        self.update()

    def _draw_ma(self, p: QPainter, plot: QRectF, bars: Sequence[KBar], offset: int, bw: float, y_fn, period: int, color: QColor) -> None:
        ma = QPainterPath()
        started = False
        for i in range(len(bars)):
            gi = offset + i
            if gi < period - 1:
                continue
            v = sum(b.close for b in self._bars[gi - (period - 1): gi + 1]) / float(period)
            pt = QPointF(plot.left() + bw * (i + 0.5), y_fn(v))
            if started:
                ma.lineTo(pt)
            else:
                ma.moveTo(pt)
                started = True
        if started:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(color, 1.05))
            p.drawPath(ma)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self._pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if not self._bars:
            self._empty(p)
            p.end()
            return
        plot = self.plot_rect()
        vrect = self.vol_rect()
        bars = self._bars[-self.SHOW:]
        offset = len(self._bars) - len(bars)
        hi = max(b.high for b in bars)
        lo = min(b.low for b in bars)
        span = max(hi - lo, hi * 0.004)
        bw = plot.width() / len(bars)

        def y(v: float) -> float:
            return plot.top() + (hi - v) / span * plot.height()

        self._grid(p, plot, vrect)
        paint_price_levels(p, plot, lo, hi, self._levels, pal, align_left=True)

        max_v = max((b.volume for b in bars), default=0.0)
        for i, b in enumerate(bars):
            cx = plot.left() + bw * (i + 0.5)
            is_up = b.close >= b.open
            color = qc(pal.up if is_up else pal.down)
            p.setPen(QPen(color, 1.0))
            p.drawLine(QPointF(cx, y(b.high)), QPointF(cx, y(b.low)))
            top, bottom = y(max(b.open, b.close)), y(min(b.open, b.close))
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawRect(QRectF(cx - bw * 0.32, top, bw * 0.64, max(1.0, bottom - top)))
            # 日 K 成交量柱
            if max_v > 0 and b.volume > 0:
                vh = max(1.0, (b.volume / max_v) * (vrect.height() - 2.0))
                p.setBrush(qc(pal.up if is_up else pal.down, 0.58))
                p.drawRect(QRectF(cx - bw * 0.32, vrect.bottom() - vh, bw * 0.64, vh))

        # MA5（黄）/ MA13（蓝）/ MA20（紫，素色隐蔽模式降饱和）
        ma20_c = qc(pal.t2, 0.72) if pal.stealth else qc("#A78BFA" if pal.key == "dark" else "#7C3AED", 0.85)
        self._draw_ma(p, plot, bars, offset, bw, y, 20, ma20_c)
        self._draw_ma(p, plot, bars, offset, bw, y, 13, qc(pal.accent, 0.85))
        self._draw_ma(p, plot, bars, offset, bw, y, 5, qc(pal.warn, 0.95))

        f = num_font(9.5, QFont.Medium)
        p.setFont(f)
        p.setPen(qc(pal.t3))
        rx = plot.right() + 5
        rw = self.width() - rx
        p.drawText(QRectF(rx, plot.top() - 6, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, f"{hi:.{self._prec}f}")
        p.drawText(QRectF(rx, plot.bottom() - 6, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, f"{lo:.{self._prec}f}")
        if max_v > 0:
            p.drawText(QRectF(rx, vrect.top() - 1, rw, 12), Qt.AlignLeft | Qt.AlignVCenter, fmt.volume_hands_cn(max_v).replace("手", ""))
            p.setFont(ui_font(8.5))
            p.drawText(QRectF(rx, vrect.bottom() - 11, rw, 11), Qt.AlignLeft | Qt.AlignVCenter, "成交量")
            p.setFont(f)
        ty = vrect.bottom() + 3
        p.drawText(QRectF(plot.left(), ty, 52, 12), Qt.AlignLeft | Qt.AlignVCenter, bars[0].date[5:])
        p.drawText(QRectF(plot.right() - 52, ty, 52, 12), Qt.AlignRight | Qt.AlignVCenter, bars[-1].date[5:])
        p.setFont(ui_font(9))
        legend = "MA5 · MA13 · MA20" if pal.stealth else "黄MA5 · 蓝MA13 · 紫MA20"
        p.drawText(QRectF(plot.center().x() - 90, ty, 180, 12), Qt.AlignCenter, legend)

        if self._hover_x is not None and plot.left() <= self._hover_x <= plot.right():
            i = max(0, min(len(bars) - 1, int((self._hover_x - plot.left()) / bw)))
            b = bars[i]
            cx = plot.left() + bw * (i + 0.5)
            cross = QPen(qc(pal.t2, 0.6), 1.0, Qt.CustomDashLine)
            cross.setDashPattern([3, 3])
            p.setPen(cross)
            p.drawLine(QPointF(cx, plot.top()), QPointF(cx, vrect.bottom()))
            prev = self._bars[offset + i - 1].close if offset + i > 0 else b.open
            pct = (b.close / prev - 1) * 100.0 if prev > 0 else 0.0
            pr = self._prec
            vol_s = f"  {fmt.volume_hands_cn(b.volume)}" if b.volume > 0 else ""
            self._tip(p, plot, cx, f"{b.date[5:]}  {b.open:.{pr}f}→{b.close:.{pr}f}  {'+' if pct > 0 else ''}{pct:.2f}%{vol_s}")
        p.end()
