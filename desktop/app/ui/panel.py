"""面板：点球后在旁边弹出。账户概览、指数、持仓 / 自选列表，点一行展开个股详情。
数据都从控制器（app.ui.floater.FloaterApp）取，用户操作直接调控制器的方法。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from app.portfolio import PositionMetrics
from app.quote_service import INDEX_LABEL_MAP, IntradayData, KBar, MarketVolumeSnapshot, Quote
from app.ui import capture, fmt
from app.ui.base import SHADOW_BOTTOM, SHADOW_SIDE, SHADOW_TOP, IconButton, SegBar
from app.ui.charts import IntradayChart, KlineChart, Series, paint_sparkline
from app.ui.theme import NUM_FAMILY, Palette, draw_card, draw_icon, form_qss, mix, num_font, pnl_color, qc, ui_font

if TYPE_CHECKING:
    from app.ui.floater import FloaterApp

CARD_W = 380
RADIUS = 16
PADX = 14  # 列表区左右内边距
ROW_H = 50

# 列表各列的横向位置（相对卡片左边）
COL_PNL = (CARD_W - PADX - 72, CARD_W - PADX)
COL_PILL = (COL_PNL[0] - 6 - 62, COL_PNL[0] - 6)
COL_PRICE = (COL_PILL[0] - 6 - 62, COL_PILL[0] - 6)
COL_SPARK = (COL_PRICE[0] - 6 - 46, COL_PRICE[0] - 6)
COL_NAME = (PADX, COL_SPARK[0] - 6)

Run = Tuple[str, QFont, object]  # (文字, 字体, 颜色)


def runs_width(runs: Sequence[Run]) -> float:
    return sum(QFontMetricsF(f).horizontalAdvance(t) for t, f, _c in runs)


def draw_runs(p: QPainter, x: float, baseline: float, runs: Sequence[Run]) -> float:
    """从 x 开始沿同一条基线依次画几段文字（可以是不同字体、颜色），返回结束位置。"""
    for text, font, color in runs:
        p.setFont(font)
        p.setPen(qc(color))
        p.drawText(QPointF(x, baseline), text)
        x += QFontMetricsF(font).horizontalAdvance(text)
    return x


def draw_runs_right(p: QPainter, right: float, baseline: float, runs: Sequence[Run]) -> None:
    draw_runs(p, right - runs_width(runs), baseline, runs)


def baseline_in(rect: QRectF, font: QFont) -> float:
    fm = QFontMetricsF(font)
    return rect.top() + (rect.height() + fm.ascent() - fm.descent()) / 2.0


def elide(text: str, font: QFont, width: float) -> str:
    return QFontMetricsF(font).elidedText(text, Qt.ElideRight, width)


# ====================================================================== 账户概览


@dataclass
class HeaderData:
    status: str = ""
    live: bool = False  # 交易中：状态点亮
    warn: bool = False  # 行情连不上
    privacy: bool = False
    ready: bool = False  # 本金和现金都设置过
    big_label: str = "持仓市值"
    big_value: Optional[float] = None
    daily: Optional[float] = None
    daily_pct: Optional[float] = None
    second_label: str = "持仓盈亏"
    second: Optional[float] = None
    second_pct: Optional[float] = None
    market_value: float = 0.0
    ratio: Optional[float] = None  # 仓位
    cash: Optional[float] = None
    spark: Series = field(default_factory=list)  # 今天账户盈亏的走势
    has_holdings: bool = False


class HeaderWidget(QWidget):
    HEIGHT = 196

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._d = HeaderData()
        self.setFixedSize(CARD_W, self.HEIGHT)
        pal = ctl.palette
        self.btn_eye = IconButton("eye", pal, "隐私模式：隐藏金额", parent=self)
        self.btn_add = IconButton("plus", pal, "记一笔", parent=self)
        self.btn_book = IconButton("book", pal, "操作记录", parent=self)
        self.btn_gear = IconButton("gear", pal, "设置", parent=self)
        self.btn_fold = IconButton("down", pal, "换回精简清单", parent=self)
        self.buttons = [self.btn_eye, self.btn_add, self.btn_book, self.btn_gear, self.btn_fold]
        for i, b in enumerate(self.buttons):
            b.move(CARD_W - 12 - 26 * (len(self.buttons) - i), 9)
        self.btn_eye.clicked.connect(ctl.toggle_privacy)
        self.btn_add.clicked.connect(lambda: ctl.open_trade(""))
        self.btn_book.clicked.connect(lambda: ctl.open_ledger("flow"))
        self.btn_gear.clicked.connect(lambda: ctl.open_settings())
        self.btn_fold.clicked.connect(lambda: ctl.set_panel_mode("quiet"))

    def set_data(self, d: HeaderData) -> None:
        self._d = d
        pal = self.ctl.palette
        for b in self.buttons:
            b.set_palette(pal)
        self.btn_eye.set_icon("eye_off" if d.privacy else "eye")
        self.btn_eye.set_active(d.privacy)
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        d, pal = self._d, self.ctl.palette
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        # 顶部随今日涨跌变化的色调
        if d.daily and not pal.stealth:
            tint = qc(pal.tint) if d.daily > 0 else qc(pal.down, qc(pal.tint).alphaF())
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(1, 1, CARD_W - 2, self.HEIGHT + RADIUS), RADIUS - 1, RADIUS - 1)
            p.save()
            p.setClipPath(clip)
            grad = QRadialGradient(QPointF(0, 0), CARD_W * 0.95)
            grad.setColorAt(0.0, tint)
            grad.setColorAt(0.64, QColor(tint.red(), tint.green(), tint.blue(), 0))
            grad.setColorAt(1.0, QColor(tint.red(), tint.green(), tint.blue(), 0))
            p.fillRect(QRectF(0, 0, CARD_W, self.HEIGHT), QBrush(grad))
            p.restore()

        # 状态
        p.setPen(Qt.NoPen)
        p.setBrush(qc(pal.warn if d.warn else (pal.live if d.live else pal.t3)))
        p.drawEllipse(QPointF(15, 21), 3, 3)
        p.setFont(ui_font(11.5))
        p.setPen(qc(pal.t3))
        p.drawText(QRectF(24, 9, 200, 24), Qt.AlignVCenter | Qt.AlignLeft, d.status)

        # 大数字
        p.setFont(ui_font(11.5))
        p.setPen(qc(pal.t2))
        p.drawText(QRectF(14, 40, 200, 16), Qt.AlignVCenter | Qt.AlignLeft, d.big_label)
        big = num_font(30, QFont.DemiBold)
        p.setFont(big)
        p.setPen(qc(pal.t1))
        if d.big_value is None:
            text = "--"
        else:
            text = fmt.mask(fmt.money(d.big_value), d.privacy)
        p.drawText(QRectF(14, 56, 240, 36), Qt.AlignVCenter | Qt.AlignLeft, text)
        if len(d.spark) >= 2:
            paint_sparkline(p, QRectF(CARD_W - 14 - 104, 52, 104, 38), d.spark, 0.0, pal, fill=True, min_span=1.0)

        # 两张小卡：今日盈亏 / 累计盈亏（或持仓盈亏）
        card_w = (CARD_W - 24 - 8) / 2.0
        for i, (label, value, pct) in enumerate(((("今日盈亏"), d.daily, d.daily_pct), (d.second_label, d.second, d.second_pct))):
            r = QRectF(12 + i * (card_w + 8), 100, card_w, 50)
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.card))
            p.drawRoundedRect(r, 10, 10)
            p.setFont(ui_font(11))
            p.setPen(qc(pal.t3))
            p.drawText(QRectF(r.left() + 10, r.top() + 6, r.width() - 14, 15), Qt.AlignVCenter | Qt.AlignLeft, fmt.mask(label, False))
            vfont = num_font(16, QFont.DemiBold)
            base = baseline_in(QRectF(r.left(), r.top() + 22, r.width(), 22), vfont)
            if value is None:
                draw_runs(p, r.left() + 10, base, [("--", vfont, pal.t3)])
            else:
                color = pnl_color(value, pal)
                runs: List[Run] = [(fmt.mask(fmt.signed_money(value), d.privacy), vfont, pal.t2 if d.privacy else color)]
                if pct is not None:
                    runs.append(("  " + fmt.signed_pct(pct), num_font(12, QFont.DemiBold), color))
                draw_runs(p, r.left() + 10, base, runs)

        # 仓位条（设过本金现金才有）和持仓市值一行；不再提示去设本金——账户统计用户在券商 App 里看
        track = QRectF(14, 160, CARD_W - 28, 4)
        p.setPen(Qt.NoPen)
        if d.ratio is not None:
            p.setBrush(qc(pal.bg3))
            p.drawRoundedRect(track, 2, 2)
            p.setBrush(qc(pal.accent))
            p.drawRoundedRect(QRectF(track.left(), track.top(), max(4.0, track.width() * max(0.0, min(1.0, d.ratio))), 4), 2, 2)
        if d.ratio is not None or d.cash is not None:  # 没设过本金现金时，大数字已经是持仓市值，这行就不重复了
            uf, nf = ui_font(11.5), num_font(11.5, QFont.Medium)
            base = baseline_in(QRectF(0, 168, 10, 18), uf)
            left: List[Run] = [("持仓 ", uf, pal.t2), (fmt.mask(fmt.money(d.market_value), d.privacy), nf, pal.t1)]
            if d.ratio is not None:
                left += [(" · 仓位 ", uf, pal.t2), (f"{d.ratio * 100:.0f}%", nf, pal.t1)]
            draw_runs(p, 14, base, left)
            if d.cash is not None:
                draw_runs_right(p, CARD_W - 14, base, [("现金 ", uf, pal.t2), (fmt.mask(fmt.money(d.cash), d.privacy), nf, pal.t1)])
        p.end()


# ====================================================================== 指数


@dataclass
class IndexItem:
    code: str
    name: str
    price: Optional[float] = None
    pct: float = 0.0


class IndexStrip(QWidget):
    clicked = Signal(str)
    CELL_H = 46

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._items: List[IndexItem] = []
        self._selected = ""
        self._hover = -1
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedWidth(CARD_W)

    def set_data(self, items: List[IndexItem], selected: str) -> None:
        self._items, self._selected = items, selected
        rows = (len(items) + 2) // 3
        self.setFixedHeight(rows * self.CELL_H + max(0, rows - 1) * 6 + 10 if rows else 0)
        self.update()

    def _cell(self, i: int) -> QRectF:
        w = (CARD_W - 24 - 12) / 3.0
        return QRectF(12 + (i % 3) * (w + 6), (i // 3) * (self.CELL_H + 6), w, self.CELL_H)

    def _hit(self, pos: QPointF) -> int:
        for i in range(len(self._items)):
            if self._cell(i).contains(pos):
                return i
        return -1

    def mouseMoveEvent(self, e) -> None:  # type: ignore[override]
        h = self._hit(e.position())
        if h != self._hover:
            self._hover = h
            self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._hover = -1
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        i = self._hit(e.position())
        if e.button() == Qt.LeftButton and i >= 0:
            self.clicked.emit(self._items[i].code)
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.ctl.palette
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        for i, it in enumerate(self._items):
            r = self._cell(i)
            selected = it.code == self._selected
            p.setPen(QPen(qc(pal.accent), 1.0) if selected else Qt.NoPen)
            p.setBrush(mix(pal.t1, pal.bg2, 0.05) if i == self._hover and not selected else qc(pal.bg2))
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
            p.setFont(ui_font(11.5))
            p.setPen(qc(pal.t2))
            p.drawText(QRectF(r.left() + 9, r.top() + 6, 60, 15), Qt.AlignVCenter | Qt.AlignLeft, it.name)
            if it.price is None:
                p.setFont(num_font(13.5, QFont.Medium))
                p.setPen(qc(pal.t3))
                p.drawText(QRectF(r.left() + 9, r.top() + 22, r.width() - 18, 18), Qt.AlignVCenter | Qt.AlignLeft, "--")
                continue
            p.setFont(num_font(11.5, QFont.DemiBold))
            p.setPen(qc(pnl_color(it.pct, pal)))
            p.drawText(QRectF(r.left(), r.top() + 6, r.width() - 9, 15), Qt.AlignVCenter | Qt.AlignRight, fmt.signed_pct(it.pct))
            p.setFont(num_font(13.5, QFont.Medium))
            p.setPen(qc(pal.t1))
            p.drawText(QRectF(r.left() + 9, r.top() + 22, r.width() - 18, 18), Qt.AlignVCenter | Qt.AlignLeft, f"{it.price:.2f}")
        p.end()


class MarketVolBar(QWidget):
    """完整面板：两市实时总成交额、较昨日同期放缩量、全天预估与大小盘风格差。"""

    clicked = Signal(str)
    HEIGHT = 34  # 28px 圆角条 + 6px 下边距

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._mv: Optional[MarketVolumeSnapshot] = None
        self._hover = False
        self.setFixedSize(CARD_W, self.HEIGHT)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

    def set_data(self, mv: Optional[MarketVolumeSnapshot]) -> None:
        self._mv = mv
        if mv is None:
            self.setToolTip("")
        else:
            lines = [
                f"沪深两市实时成交额：{fmt.amount_cn(mv.total_amount)}（沪 {fmt.amount_cn(mv.sh_amount)} + 深 {fmt.amount_cn(mv.sz_amount)}）",
            ]
            if mv.delta_amount is not None and mv.prev_same_amount > 0:
                pct_s = f"（{mv.delta_pct:+.1f}%）" if mv.delta_pct is not None else ""
                lines.append(f"较昨日同期：{fmt.signed_amount_cn(mv.delta_amount)}{pct_s}（昨同期 {fmt.amount_cn(mv.prev_same_amount)} / 昨全天 {fmt.amount_cn(mv.prev_full_amount)}）")
            if not mv.is_closed and mv.est_full_amount is not None:
                lines.append(f"按昨日分时曲线预估全天：{fmt.amount_cn(mv.est_full_amount)}")
            if mv.style_diff is not None:
                leader = "中小盘/题材占优" if mv.style_diff > 0 else "大盘权重占优"
                lines.append(f"中证1000 − 沪深300：{mv.style_diff:+.2f}%（{leader}）")
            if getattr(mv, "vol_trend_label", "") and mv.vol_trend_ratio is not None:
                lines.append(f"盘中量能拐点：{mv.vol_trend_label}（近5分钟相对昨日增速为前15分钟的 {mv.vol_trend_ratio:.2f} 倍）")
            lines.append("点击查看上证分时与分钟量柱")
            self.setToolTip("\n".join(lines))
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self._hover = True
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._hover = False
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit("sh000001")
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        mv = self._mv
        if mv is None:
            return
        pal = self.ctl.palette
        stealth = pal.stealth
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(12, 0, CARD_W - 24, 28)
        p.setPen(Qt.NoPen)
        p.setBrush(mix(pal.t1, pal.bg2, 0.05) if self._hover else qc(pal.bg2))
        p.drawRoundedRect(r, 8, 8)

        uf = ui_font(11.0)
        nf = num_font(12.0, QFont.DemiBold)
        nf_sm = num_font(11.5, QFont.Medium)
        base = baseline_in(r, nf)

        left_runs: List[Run] = [
            ("VOL " if stealth else "两市 ", uf, pal.t3),
            (fmt.amount_cn(mv.total_amount), nf, pal.t1),
        ]
        if mv.delta_amount is not None:
            d_col = pal.t2 if stealth else pnl_color(mv.delta_amount, pal)
            d_txt = f"  {fmt.signed_amount_cn(mv.delta_amount)}"
            if mv.delta_pct is not None:
                d_txt += f"({mv.delta_pct:+.0f}%)"
            left_runs.append((d_txt, nf_sm, d_col))
        end_x = draw_runs(p, r.left() + 10, base, left_runs)

        right_runs: List[Run] = []
        trend_runs: List[Run] = []
        if getattr(mv, "vol_trend_label", ""):
            t_txt = ("+V" if mv.vol_trend == "expand" else "-V") if stealth else mv.vol_trend_label
            t_col = pal.t2 if stealth else (pal.up if mv.vol_trend == "expand" else pal.down)
            t_font = nf_sm if stealth else ui_font(10.5, QFont.Medium)
            trend_runs = [(t_txt, t_font, t_col)]

        if not mv.is_closed and mv.est_full_amount is not None and mv.est_full_amount > 0:
            est_runs: List[Run] = [("~" if stealth else "预估 ", uf, pal.t3), (fmt.amount_cn(mv.est_full_amount), nf_sm, pal.t1)]
            if trend_runs:
                combined = trend_runs + [("  ", uf, pal.t3)] + est_runs
                right_runs = combined if end_x + runs_width(combined) + 8 <= r.right() - 10 else trend_runs
            else:
                right_runs = est_runs
        elif trend_runs:
            right_runs = trend_runs
        elif mv.style_diff is not None:
            if stealth:
                right_runs = [(f"S {mv.style_diff:+.1f}%", nf_sm, pal.t3)]
            else:
                tag = "小盘强 " if mv.style_diff > 0 else "权重强 "
                col = pal.up if mv.style_diff > 0 else pal.t2
                right_runs = [(tag, uf, pal.t3), (f"{abs(mv.style_diff):.1f}%", nf_sm, col)]
        if right_runs and end_x + runs_width(right_runs) + 8 <= r.right() - 10:
            draw_runs_right(p, r.right() - 10, base, right_runs)
        p.end()


class AlangPostBar(QWidget):
    """完整面板底部常驻条：展示最新一条阿狼发言，点击左/中直达「阿狼」，点右侧「全楼 ›」直达「全楼热议」。"""

    HEIGHT = 34
    clicked = Signal(str)

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._post: Optional[dict] = None
        self._hover = False
        self._crowd_rect = QRectF()
        self.setFixedSize(CARD_W, self.HEIGHT)
        self.setCursor(Qt.PointingHandCursor)

    def set_post(self, post: Optional[dict]) -> None:
        self._post = post
        if not isinstance(post, dict):
            self.setToolTip("")
        else:
            lou = int(post.get("lou") or 0)
            pdate = str(post.get("post_date") or "")
            lines = [f"阿狼 #{lou} · {pdate}" + (" [编辑]" if post.get("is_edited") else "")]
            if post.get("quote_text"):
                lines.append(f"回复 {post.get('quote_author') or '楼友'}：{str(post['quote_text'])[:80]}")
            lines.append(str(post.get("body_text") or post.get("preview") or "")[:400])
            lines.append("点击查看阿狼发言 · 点右侧「全楼」看全楼热议")
            self.setToolTip("\n".join(lines))
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self._hover = True
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._hover = False
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            tab = "crowd" if self._crowd_rect.contains(e.position()) else "alang"
            self.clicked.emit(tab)
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        post = self._post
        if not isinstance(post, dict):
            return
        pal = self.ctl.palette
        stealth = pal.stealth
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(12, 3, CARD_W - 24, 26)
        p.setPen(Qt.NoPen)
        p.setBrush(mix(pal.t1, pal.bg2, 0.05) if self._hover else qc(pal.bg2))
        p.drawRoundedRect(r, 8, 8)

        lou = int(post.get("lou") or 0)
        pdate = str(post.get("post_date") or "")
        hhmm = pdate[11:16] if len(pdate) >= 16 else pdate[-5:]
        preview = str(post.get("preview") or post.get("body_text") or "").strip()
        tag = (f"LOG#{lou}" if lou else "LOG") if stealth else (f"阿狼#{lou}" if lou else "阿狼")
        if post.get("is_edited"):
            tag += "*" if stealth else "·编"

        tf = ui_font(10.5, QFont.DemiBold)
        bf = ui_font(11.0)
        nf = num_font(10.0, QFont.Normal)
        cf = ui_font(10.5)
        base = baseline_in(r, bf)

        x = r.left() + 9
        p.setFont(tf)
        p.setPen(qc(pal.t2) if stealth else qc(pal.accent))
        p.drawText(QPointF(x, base), tag)
        x += QFontMetricsF(tf).horizontalAdvance(tag) + 7

        crowd_txt = "BRD›" if stealth else "全楼›"
        cw = QFontMetricsF(cf).horizontalAdvance(crowd_txt)
        crowd_x = r.right() - 8 - cw
        self._crowd_rect = QRectF(crowd_x - 5, r.top(), cw + 13, r.height())
        p.setFont(cf)
        p.setPen(qc(pal.t3) if stealth else mix(pal.accent, pal.t2, 0.65))
        p.drawText(QPointF(crowd_x, base), crowd_txt)

        right_edge = crowd_x - 6
        if hhmm:
            tw = QFontMetricsF(nf).horizontalAdvance(hhmm)
            p.setFont(nf)
            p.setPen(qc(pal.t3))
            p.drawText(QPointF(right_edge - tw, base), hhmm)
            right_edge -= tw + 6

        body_w = max(20.0, right_edge - x)
        p.setFont(bf)
        p.setPen(qc(pal.t1 if not stealth else pal.t2))
        p.drawText(QPointF(x, base), elide(preview, bf, body_w))
        p.end()


# ====================================================================== 标签栏、列头


class TabsBar(QWidget):
    HEIGHT = 36
    tab_changed = Signal(str)
    sort_clicked = Signal(QPoint)
    add_clicked = Signal()

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._tab = "h"
        self._counts = (0, 0)
        self._right = ""
        self._zones: Dict[str, QRectF] = {}
        self.setFixedSize(CARD_W, self.HEIGHT)
        self.setCursor(Qt.PointingHandCursor)

    def set_state(self, tab: str, counts: Tuple[int, int], right_text: str) -> None:
        self._tab, self._counts, self._right = tab, counts, right_text
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton:
            for key, rect in self._zones.items():
                if rect.contains(e.position()):
                    if key in ("all", "h", "w"):
                        self.tab_changed.emit(key)
                    elif key == "sort":
                        self.sort_clicked.emit(self.mapToGlobal(QPoint(int(rect.left()), self.HEIGHT)))
                    elif key == "add":
                        self.add_clicked.emit()
                    break
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.ctl.palette
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(0, 0.5), QPointF(CARD_W, 0.5))
        x = float(PADX)
        self._zones = {}
        total_cnt = self._counts[0] + self._counts[1]
        for key, label, count in (("all", "全部", total_cnt), ("h", "持仓", self._counts[0]), ("w", "自选", self._counts[1])):
            active = key == self._tab
            lf = ui_font(12.5, QFont.DemiBold if active else QFont.Normal)
            runs: List[Run] = [(label, lf, pal.t1 if active else pal.t2), (f" {count}", num_font(10.5, QFont.Normal), pal.t3)]
            w = runs_width(runs)
            base = baseline_in(QRectF(0, 2, 10, self.HEIGHT - 4), lf)
            draw_runs(p, x, base, runs)
            if active:
                p.setPen(Qt.NoPen)
                p.setBrush(qc(pal.accent))
                p.drawRoundedRect(QRectF(x, self.HEIGHT - 2, w, 2), 1, 1)
            self._zones[key] = QRectF(x - 5, 0, w + 10, self.HEIGHT)
            x += w + 13
        # 右侧：持仓/全部页可排序，自选/全部页可添加自选
        f = ui_font(11.5)
        right = CARD_W - PADX
        if self._tab in ("all", "h"):
            text = self._right
            tw = QFontMetricsF(f).horizontalAdvance(text)
            icon_rect = QRectF(right - tw - 4 - 13, (self.HEIGHT - 13) / 2 + 1, 13, 13)
            draw_icon(p, "sort", icon_rect, pal.t3, 1.6)
            p.setFont(f)
            p.setPen(qc(pal.t3))
            p.drawText(QRectF(right - tw, 1, tw + 1, self.HEIGHT), Qt.AlignVCenter | Qt.AlignLeft, text)
            self._zones["sort"] = QRectF(icon_rect.left() - 4, 0, tw + 24, self.HEIGHT)
            right = icon_rect.left() - 10
        if self._tab in ("all", "w"):
            add_txt = "自选" if self._tab == "all" else "添加"
            aw = QFontMetricsF(f).horizontalAdvance(add_txt)
            icon_rect = QRectF(right - aw - 3 - 12, (self.HEIGHT - 12) / 2 + 1, 12, 12)
            draw_icon(p, "plus", icon_rect, pal.accent, 1.6)
            p.setFont(f)
            p.setPen(qc(pal.accent))
            p.drawText(QRectF(right - aw, 1, aw + 1, self.HEIGHT), Qt.AlignVCenter | Qt.AlignLeft, add_txt)
            self._zones["add"] = QRectF(icon_rect.left() - 4, 0, aw + 22, self.HEIGHT)
        p.end()


class ColsHeader(QWidget):
    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._last = "今日盈亏"
        self.setFixedSize(CARD_W, 24)

    def set_last(self, text: str) -> None:
        self._last = text
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.ctl.palette
        p = QPainter(self)
        p.setFont(ui_font(10.5))
        p.setPen(qc(pal.t3))
        y, h = 6, 16
        p.drawText(QRectF(COL_NAME[0], y, 80, h), Qt.AlignVCenter | Qt.AlignLeft, "ID" if pal.stealth else "名称")
        p.drawText(QRectF(COL_PRICE[0], y, COL_PRICE[1] - COL_PRICE[0], h), Qt.AlignVCenter | Qt.AlignRight, "现价")
        p.drawText(QRectF(COL_PILL[0], y, COL_PILL[1] - COL_PILL[0], h), Qt.AlignCenter, "涨跌幅")
        p.drawText(QRectF(COL_PNL[0] - 20, y, COL_PNL[1] - COL_PNL[0] + 20, h), Qt.AlignVCenter | Qt.AlignRight, self._last)
        p.end()


# ====================================================================== 列表行


@dataclass
class RowData:
    code: str
    name: str
    sub: List[Tuple[str, bool]] = field(default_factory=list)  # 第二行小字：(文字, 是否数字)
    price: str = "--"
    pct: Optional[float] = None
    top: str = ""  # 最右列第一行
    top_value: Optional[float] = None  # 决定第一行颜色；None 用次要色
    bottom: List[Tuple[str, bool]] = field(default_factory=list)  # 最右列第二行
    bottom_value: Optional[float] = None
    series: Series = field(default_factory=list)
    base: float = 0.0
    raw_price: float = 0.0
    held: bool = True  # True=持仓，False=自选观察


class WatchDivider(QWidget):
    """全部列表模式下，分隔“持仓”与“自选”的细提示条。"""

    HEIGHT = 24

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._count = 0
        self.setFixedSize(CARD_W, self.HEIGHT)

    def set_count(self, n: int) -> None:
        self._count = n
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.ctl.palette
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        f = ui_font(10.5)
        left_txt = f"W {self._count}" if pal.stealth else f"自选观察 · {self._count}"
        right_txt = "成交额 / 换手" if not pal.stealth else "VOL"
        lw = QFontMetricsF(f).horizontalAdvance(left_txt)
        rw = QFontMetricsF(f).horizontalAdvance(right_txt)
        cy = self.HEIGHT / 2.0 + 1.0
        p.setFont(f)
        p.setPen(qc(pal.t3))
        p.drawText(QRectF(PADX, 2, lw + 4, self.HEIGHT - 2), Qt.AlignVCenter | Qt.AlignLeft, left_txt)
        p.drawText(QRectF(CARD_W - PADX - rw - 2, 2, rw + 2, self.HEIGHT - 2), Qt.AlignVCenter | Qt.AlignRight, right_txt)
        line_l = PADX + lw + 8
        line_r = CARD_W - PADX - rw - 8
        if line_r > line_l + 6:
            p.setPen(QPen(qc(pal.line), 1.0))
            p.drawLine(QPointF(line_l, cy), QPointF(line_r, cy))
        p.end()


class StockRow(QWidget):
    clicked = Signal(str)
    menu_requested = Signal(str, QPoint)

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self.data = RowData(code="", name="")
        self._selected = False
        self._flash = 0.0
        self._flash_up = True
        self.setFixedSize(CARD_W, ROW_H)
        self.setCursor(Qt.PointingHandCursor)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(480)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.valueChanged.connect(self._on_flash)

    def _on_flash(self, v) -> None:
        self._flash = float(v)
        self.update()

    def set_data(self, d: RowData, selected: bool) -> None:
        old = self.data
        if old.code == d.code and old.raw_price > 0 and d.raw_price > 0 and abs(old.raw_price - d.raw_price) > 1e-9:
            self._flash_up = d.raw_price > old.raw_price  # 价格跳动时闪一下
            self._anim.stop()
            self._anim.start()
        self.data, self._selected = d, selected
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit(self.data.code)
        e.accept()

    def contextMenuEvent(self, e) -> None:  # type: ignore[override]
        self.menu_requested.emit(self.data.code, e.globalPos())

    def paintEvent(self, e) -> None:  # type: ignore[override]
        d, pal = self.data, self.ctl.palette
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self._selected:
            p.fillRect(self.rect(), qc(pal.sel))
        elif self.underMouse():
            p.fillRect(self.rect(), qc(pal.hover))

        # 合并列表时给持仓行左侧一条克制的细强调条，一眼区分持仓与自选
        if d.held and self.ctl.tab == "all":
            p.setPen(Qt.NoPen)
            p.setBrush(mix(pal.accent, pal.bg, 0.55))
            p.drawRoundedRect(QRectF(4, 13, 2.5, ROW_H - 26), 1.25, 1.25)

        # 名称 + 第二行
        nf = ui_font(13.5, QFont.DemiBold if d.held else QFont.Medium) if not d.name.startswith("#") else num_font(14, QFont.DemiBold)
        p.setFont(nf)
        p.setPen(qc(pal.t1) if d.held else mix(pal.t1, pal.t2, 0.45))
        name_w = COL_NAME[1] - COL_NAME[0]
        p.drawText(QRectF(COL_NAME[0], 7, name_w, 20), Qt.AlignVCenter | Qt.AlignLeft, elide(d.name, nf, name_w))
        sub_num, sub_ui = num_font(11, QFont.Normal), ui_font(10.5)
        draw_runs(p, COL_NAME[0], baseline_in(QRectF(0, 27, 10, 16), sub_num), [(t, sub_num if is_num else sub_ui, pal.t3) for t, is_num in d.sub])

        if d.series:
            paint_sparkline(p, QRectF(COL_SPARK[0], 15, COL_SPARK[1] - COL_SPARK[0], 20), d.series, d.base, pal, min_span=d.base * 0.004)

        # 现价
        p.setFont(num_font(14, QFont.Medium))
        p.setPen(qc(pal.t1))
        p.drawText(QRectF(COL_PRICE[0] - 10, 0, COL_PRICE[1] - COL_PRICE[0] + 10, ROW_H), Qt.AlignVCenter | Qt.AlignRight, d.price)

        # 涨跌幅色块
        pill = QRectF(COL_PILL[0], (ROW_H - 24) / 2, COL_PILL[1] - COL_PILL[0], 24)
        if d.pct is None:
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.bg3))
            p.drawRoundedRect(pill, 7, 7)
            p.setPen(qc(pal.t3))
            p.setFont(num_font(12.5, QFont.DemiBold))
            p.drawText(pill, Qt.AlignCenter, "--")
        else:
            up = d.pct >= 0
            fill = qc(pal.pill_up if up else pal.pill_down)
            if d.pct == 0:
                fill = qc(pal.bg3)
            if self._flash > 0:
                fill = mix("#FFFFFF", fill, 0.28 * self._flash)
            p.setPen(Qt.NoPen)
            p.setBrush(fill)
            p.drawRoundedRect(pill, 7, 7)
            p.setPen(qc(pal.t2 if d.pct == 0 else (pal.pill_up_text if up else pal.pill_down_text)))
            p.setFont(num_font(12.5, QFont.DemiBold))
            p.drawText(pill, Qt.AlignCenter, fmt.signed_pct(d.pct))

        # 最右列两行
        tf = num_font(13.5, QFont.DemiBold) if d.top_value is not None else num_font(13, QFont.Medium)
        p.setFont(tf)
        p.setPen(qc(pnl_color(d.top_value, pal) if d.top_value is not None else pal.t2))
        if d.top == fmt.MASK:
            p.setPen(qc(pal.t2))
        p.drawText(QRectF(COL_PNL[0] - 16, 7, COL_PNL[1] - COL_PNL[0] + 16, 20), Qt.AlignVCenter | Qt.AlignRight, d.top)
        bottom_color = pnl_color(d.bottom_value, pal) if d.bottom_value is not None else pal.t3
        draw_runs_right(p, COL_PNL[1], baseline_in(QRectF(0, 27, 10, 16), sub_num), [(t, sub_num if is_num else sub_ui, bottom_color) for t, is_num in d.bottom])
        p.end()


# ====================================================================== 个股详情


class StatsGrid(QWidget):
    """今开 / 最高 / 最低 / 昨收 / 成交额 / 换手 / 涨停 / 跌停"""

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self._cells: List[Tuple[str, str, Optional[str]]] = []
        self.setFixedHeight(76)

    def set_quote(self, q: Optional[Quote], is_index: bool, ma5: Optional[float] = None) -> None:
        pal = self.ctl.palette
        if q is None:
            self._cells = []
        else:
            pr = q.precision

            def px(v: float, ref: Optional[float] = None) -> Tuple[str, Optional[str]]:
                if v <= 0:
                    return "--", None
                color = None
                if ref is not None and ref > 0 and abs(v - ref) > 1e-9:
                    color = pal.up if v > ref else pal.down
                return f"{v:.{pr}f}", color

            pc = q.prev_close
            vr_str = f"{q.volume_ratio:.2f}" if q.volume_ratio > 0 else "--"
            vr_col = (pal.warn if q.volume_ratio >= 1.5 else (pal.down if 0 < q.volume_ratio < 0.7 else None)) if not pal.stealth else None
            if ma5 is not None and ma5 > 0:
                last_cell = ("MA5", f"{ma5:.{pr}f}", (pal.up if q.price >= ma5 else pal.down) if q.price > 0 else None)
            elif q.limit_up > 0:
                last_cell = ("涨停", f"{q.limit_up:.{pr}f}", pal.up)
            else:
                last_cell = ("MA5", "--", None)

            self._cells = [
                ("今开", *px(q.open_price, pc)),
                ("最高", *px(q.high, pc)),
                ("最低", *px(q.low, pc)),
                ("昨收", *px(pc)),
                ("成交额", fmt.amount_cn(q.amount) if q.amount > 0 else "--", None),
                ("换手", f"{q.turnover:.2f}%" if q.turnover > 0 and not is_index else "--", None),
                ("量比", vr_str, vr_col),
                last_cell,
            ]
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.ctl.palette
        p = QPainter(self)
        w = self.width() / 4.0
        for i, (label, value, color) in enumerate(self._cells):
            x, y = (i % 4) * w, 8 + (i // 4) * 36
            p.setFont(ui_font(10.5))
            p.setPen(qc(pal.t3))
            p.drawText(QRectF(x, y, w, 14), Qt.AlignVCenter | Qt.AlignLeft, label)
            p.setFont(num_font(12.5, QFont.Medium))
            p.setPen(qc(color or pal.t1))
            p.drawText(QRectF(x, y + 14, w, 17), Qt.AlignVCenter | Qt.AlignLeft, value)
        p.end()


class DetailBox(QWidget):
    """点开一行后出现在它下面：分时 / 日K、行情指标、我的持仓、操作按钮。指数也用它（只有图和指标）。"""

    action = Signal(str, str)  # (动作, 代码)：buy / sell / alert / hold / unwatch
    mode_changed = Signal(str)  # "t" 分时 / "k" 日K

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self.code = ""
        self.kind = "held"  # held / watch / index
        self._vol_trend = None
        self._ma55_text = ""
        self.setFixedWidth(CARD_W)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 2, 10, 10)
        self.box = QWidget(self)
        outer.addWidget(self.box)
        lay = QVBoxLayout(self.box)
        lay.setContentsMargins(10, 10, 10, 12)
        lay.setSpacing(0)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 6)
        self.seg = SegBar([("t", "分时"), ("k", "日K")], ctl.palette)
        self.seg.changed.connect(self._on_mode)
        self.lbl_legend = QLabel("")
        self.lbl_legend.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        top.addWidget(self.seg)
        top.addStretch(1)
        top.addWidget(self.lbl_legend)
        lay.addLayout(top)

        self.chart_t = IntradayChart(self.box)
        self.chart_k = KlineChart(self.box)
        self.chart_k.setVisible(False)
        lay.addWidget(self.chart_t)
        lay.addWidget(self.chart_k)

        self.stats = StatsGrid(ctl, self.box)
        lay.addWidget(self.stats)

        self.sep = QFrame(self.box)
        self.sep.setObjectName("sep")
        self.sep.setFixedHeight(1)
        lay.addSpacing(6)
        lay.addWidget(self.sep)
        self.lbl_pos = QLabel("")
        self.lbl_pos.setWordWrap(True)
        self.lbl_pos.setTextFormat(Qt.RichText)
        self.lbl_pos.setContentsMargins(0, 8, 0, 0)
        lay.addWidget(self.lbl_pos)

        self.btn_row = QWidget(self.box)
        br = QHBoxLayout(self.btn_row)
        br.setContentsMargins(0, 10, 0, 0)
        br.setSpacing(6)
        self.btn_buy = QPushButton("买入")
        self.btn_buy.setObjectName("buy")
        self.btn_sell = QPushButton("卖出")
        self.btn_sell.setObjectName("sell")
        self.btn_alert = QPushButton("预警")
        self.btn_extra = QPushButton("改持仓")
        for b, key in ((self.btn_buy, "buy"), (self.btn_sell, "sell"), (self.btn_alert, "alert"), (self.btn_extra, "extra")):
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedHeight(30)
            b.clicked.connect(lambda _=False, k=key: self._on_btn(k))
            br.addWidget(b, 1)
        lay.addWidget(self.btn_row)
        self.apply_palette()

    def apply_palette(self) -> None:
        pal = self.ctl.palette
        self.box.setStyleSheet(form_qss(pal) + "QPushButton { min-height: 30px; }")
        self.seg.set_palette(pal)
        self.chart_t.set_palette(pal)
        self.chart_k.set_palette(pal)
        self._set_legend()
        self.update()

    def _set_legend(self) -> None:
        pal = self.ctl.palette
        if self.seg.current() == "t":
            base_html = f"均价 <span style='color:{pal.warn}'>━</span> · 下方分时量柱" if self.kind != "index" else "上方分时 · 下方分钟量柱"
            if self._ma55_text:
                base_html = f"{self._ma55_text} · {base_html}"
            tr = self._vol_trend
            if tr is not None and getattr(tr, "label", ""):
                lbl = tr.stealth_label if pal.stealth else tr.label
                col = pal.t1 if pal.stealth else (pal.up if tr.kind in ("expand", "expand_up") else pal.down)
                html = f"<span style='color:{col}; font-weight:600'>{lbl}</span> · {base_html}"
            else:
                html = base_html
        else:
            html = "MA5/13/20 · 下方日量柱"
        self.lbl_legend.setText(f"<span style='font-size:11px; color:{pal.t3}'>{html}</span>")

    def set_vol_trend(self, trend, ma55_text: str = "") -> None:
        self._vol_trend = trend
        self._ma55_text = ma55_text
        self._set_legend()

    def _on_mode(self, key: str) -> None:
        self.chart_t.setVisible(key == "t")
        self.chart_k.setVisible(key == "k")
        self._set_legend()
        self.mode_changed.emit(key)

    def _on_btn(self, key: str) -> None:
        if key == "extra":
            key = "hold" if self.kind == "held" else "unwatch"
        self.action.emit(key, self.code)

    def open_for(self, code: str, kind: str, mode: str) -> None:
        self.code, self.kind = code, kind
        self._vol_trend = None
        self._ma55_text = ""
        self.seg.set_current(mode)
        self.chart_t.setVisible(mode == "t")
        self.chart_k.setVisible(mode == "k")
        self.chart_t.clear()
        self.chart_k.clear()
        index = kind == "index"
        self.sep.setVisible(not index)
        self.lbl_pos.setVisible(not index)
        self.btn_row.setVisible(not index)
        self.btn_sell.setVisible(kind == "held")
        self.btn_extra.setText("改持仓" if kind == "held" else "移出自选")
        self._set_legend()

    def set_quote(self, q: Optional[Quote], ma5: Optional[float] = None) -> None:
        self.stats.set_quote(q, self.kind == "index", ma5=ma5)

    def set_position_html(self, html: str) -> None:
        pal = self.ctl.palette
        self.lbl_pos.setText(f"<div style='font-size:12px; color:{pal.t2}; line-height:150%'>{html}</div>")

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(self.ctl.palette.bg2))
        p.drawRoundedRect(QRectF(self.box.geometry()), 12, 12)
        p.end()


class EmptyBox(QWidget):
    """没有持仓 / 没有自选时的引导。"""

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self.setFixedWidth(CARD_W)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 24)
        lay.setSpacing(6)
        self.lbl_title = QLabel("")
        self.lbl_title.setAlignment(Qt.AlignCenter)
        self.lbl_text = QLabel("")
        self.lbl_text.setAlignment(Qt.AlignCenter)
        self.lbl_text.setWordWrap(True)
        lay.addWidget(self.lbl_title)
        lay.addWidget(self.lbl_text)
        lay.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_a = QPushButton("")
        self.btn_a.setObjectName("primary")
        self.btn_b = QPushButton("")
        row.addStretch(1)
        row.addWidget(self.btn_a)
        row.addWidget(self.btn_b)
        row.addStretch(1)
        lay.addLayout(row)
        self._kind = ""
        self.btn_a.clicked.connect(lambda: self._go(True))
        self.btn_b.clicked.connect(lambda: self._go(False))

    def _go(self, first: bool) -> None:
        if self._kind == "h":
            self.ctl.open_trade("") if first else self.ctl.open_holding("")
        elif self._kind == "all":
            self.ctl.open_trade("") if first else self.ctl.open_watch_add()
        else:
            self.ctl.open_watch_add()

    def show_kind(self, kind: str) -> None:
        pal = self.ctl.palette
        self._kind = kind
        self.setStyleSheet(form_qss(pal))
        if kind == "h":
            title, text = "还没有持仓", "买了之后记一笔，或者把已经持有的股票录进来。"
            self.btn_a.setText("记一笔买入")
            self.btn_b.setText("录入已有持仓")
            self.btn_b.setVisible(True)
        elif kind == "all":
            title, text = "还没有持仓或自选", "记一笔买入，或者把想盯着的观察股加进来。"
            self.btn_a.setText("记一笔买入")
            self.btn_b.setText("添加自选")
            self.btn_b.setVisible(True)
        else:
            title, text = "还没有自选股", "把想盯着的股票加进来，不用买也能看行情。"
            self.btn_a.setText("添加自选")
            self.btn_b.setVisible(False)
        self.lbl_title.setText(f"<span style='font-size:13.5px; font-weight:600; color:{pal.t1}'>{title}</span>")
        self.lbl_text.setText(f"<span style='font-size:12px; color:{pal.t2}'>{text}</span>")


# ====================================================================== 面板窗口


class FadeEdge(QWidget):
    """列表还能往下滚时，在底部盖一条渐隐，最后一行不会被生硬地切开。"""

    HEIGHT = 26

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFixedHeight(self.HEIGHT)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        card = self.parentWidget()
        if card is not None:  # 卡片底部是圆角，渐隐不能画出圆角外面
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(-self.x(), -self.y(), card.width(), card.height()), RADIUS, RADIUS)
            p.setClipPath(clip)
        bg = qc(self.ctl.palette.bg)
        grad = QLinearGradient(0, 0, 0, self.height())
        grad.setColorAt(0.0, QColor(bg.red(), bg.green(), bg.blue(), 0))
        grad.setColorAt(1.0, QColor(bg.red(), bg.green(), bg.blue(), 235))
        p.fillRect(self.rect(), QBrush(grad))
        p.end()


class PanelWindow(QWidget):
    def __init__(self, ctl: "FloaterApp") -> None:
        super().__init__()
        self.ctl = ctl
        self._rows: List[StockRow] = []
        self._row_codes: List[str] = []
        self._row_held_flags: List[bool] = []
        self._detail_code = ""
        self._apply_flags(ctl.settings.always_on_top)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowTitle("StockFloater")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW_SIDE, SHADOW_TOP, SHADOW_SIDE, SHADOW_BOTTOM)
        outer.setSpacing(0)
        self.card = QWidget(self)
        self.card.setFixedWidth(CARD_W)
        outer.addWidget(self.card)
        col = QVBoxLayout(self.card)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        self.header = HeaderWidget(ctl, self.card)
        col.addWidget(self.header)
        self.index_strip = IndexStrip(ctl, self.card)
        self.index_strip.clicked.connect(ctl.toggle_index)
        col.addWidget(self.index_strip)
        self.market_vol_bar = MarketVolBar(ctl, self.card)
        self.market_vol_bar.clicked.connect(ctl.toggle_index)
        self.market_vol_bar.setVisible(False)
        col.addWidget(self.market_vol_bar)
        self.index_detail = DetailBox(ctl, self.card)
        self.index_detail.mode_changed.connect(ctl.set_index_mode)
        self.index_detail.setVisible(False)
        col.addWidget(self.index_detail)
        self.tabs = TabsBar(ctl, self.card)
        self.tabs.tab_changed.connect(ctl.set_tab)
        self.tabs.sort_clicked.connect(ctl.show_sort_menu)
        self.tabs.add_clicked.connect(ctl.open_watch_add)
        col.addWidget(self.tabs)
        self.cols = ColsHeader(ctl, self.card)
        col.addWidget(self.cols)

        self.scroll = QScrollArea(self.card)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.scroll.viewport().setAutoFillBackground(False)
        self.host = QWidget()
        self.host.setAutoFillBackground(False)
        self.host.setAttribute(Qt.WA_TranslucentBackground, True)
        self.rows_lay = QVBoxLayout(self.host)
        self.rows_lay.setContentsMargins(0, 0, 0, 6)
        self.rows_lay.setSpacing(0)
        self.rows_lay.addStretch(1)
        self.scroll.setWidget(self.host)
        self.host.setAutoFillBackground(False)  # setWidget 会把它打开，透明窗口里那块就成了镂空
        col.addWidget(self.scroll)

        self.detail = DetailBox(ctl, self.host)
        self.detail.action.connect(ctl.on_detail_action)
        self.detail.mode_changed.connect(ctl.set_chart_mode)
        self.detail.setVisible(False)
        self.watch_divider = WatchDivider(ctl, self.host)
        self.watch_divider.setVisible(False)
        self.empty = EmptyBox(ctl, self.card)
        self.empty.setVisible(False)
        col.addWidget(self.empty)

        self.alang_bar = AlangPostBar(ctl, self.card)
        self.alang_bar.clicked.connect(ctl.open_cloud_hub)
        self.alang_bar.setVisible(False)
        col.addWidget(self.alang_bar)

        self.fade_edge = FadeEdge(ctl, self.card)
        self.fade_edge.setVisible(False)
        bar = self.scroll.verticalScrollBar()
        bar.valueChanged.connect(lambda _v: self._sync_fade())
        bar.rangeChanged.connect(lambda _a, _b: self._sync_fade())

        self._deactivate_timer = QTimer(self)
        self._deactivate_timer.setSingleShot(True)
        self._deactivate_timer.setInterval(140)
        self._deactivate_timer.timeout.connect(self._on_deactivated)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(140)
        self._fade.valueChanged.connect(lambda v: self.setWindowOpacity(float(v)))
        self.apply_palette()

    # ---------------------------------------------------------------- 外观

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
        pal = self.ctl.palette
        self.scroll.verticalScrollBar().setStyleSheet(
            f"QScrollBar:vertical {{ width: 5px; background: transparent; margin: 2px 1px; }}"
            f"QScrollBar::handle:vertical {{ background: {pal.line2}; border-radius: 2px; min-height: 20px; }}"
            f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}"
            f"QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}"
        )
        self.detail.apply_palette()
        self.index_detail.apply_palette()
        self.alang_bar.update()
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        draw_card(p, QRectF(self.card.geometry()), RADIUS, self.ctl.palette)
        p.end()

    # ---------------------------------------------------------------- 内容

    def refresh(self) -> None:
        """按控制器当前的数据重画整个面板。"""
        ctl = self.ctl
        self.header.set_data(ctl.header_data())
        items = ctl.index_items()
        self.index_strip.setVisible(bool(items))
        self.index_strip.set_data(items, ctl.index_selected)

        mv = ctl.market_volume()
        self.market_vol_bar.setVisible(mv is not None)
        self.market_vol_bar.set_data(mv)

        ap = ctl.latest_alang_post()
        self.alang_bar.setVisible(ap is not None)
        self.alang_bar.set_post(ap)

        if ctl.index_selected:
            if self.index_detail.code != ctl.index_selected or self.index_detail.isHidden():
                self.index_detail.open_for(ctl.index_selected, "index", ctl.index_mode)
            self._fill_detail(self.index_detail)
            self.index_detail.setVisible(True)
        else:
            self.index_detail.setVisible(False)
            self.index_detail.code = ""

        rows = ctl.row_data()
        held_rows, watch_rows = ctl.unified_rows()
        counts = (len(held_rows), len(watch_rows))
        self.tabs.set_state(ctl.tab, counts, ctl.sort_label())
        has_held_in_view = any(r.held for r in rows)
        self.cols.set_last("今日盈亏" if has_held_in_view else "成交额")
        has_rows = bool(rows)
        self.cols.setVisible(has_rows)
        self.scroll.setVisible(has_rows)
        self.empty.setVisible(not has_rows)
        if not has_rows:
            self.empty.show_kind(ctl.tab)
        self._sync_rows(rows)
        self._sync_detail()
        self.relayout()

    def _sync_rows(self, rows: List[RowData]) -> None:
        codes = [r.code for r in rows]
        held_flags = [r.held for r in rows]
        need_div = self.ctl.tab == "all" and any(held_flags) and any(not f for f in held_flags)
        watch_cnt = sum(1 for f in held_flags if not f)
        if codes != self._row_codes or held_flags != self._row_held_flags:
            self.rows_lay.removeWidget(self.detail)
            self.rows_lay.removeWidget(self.watch_divider)
            self.watch_divider.setVisible(False)
            for w in self._rows:
                self.rows_lay.removeWidget(w)
                w.hide()  # deleteLater 要等回到事件循环才执行，先藏起来免得旧行残影
                w.deleteLater()
            self._rows = []
            div_inserted = False
            for r in rows:
                if need_div and not r.held and not div_inserted:
                    self.watch_divider.set_count(watch_cnt)
                    self.rows_lay.insertWidget(self.rows_lay.count() - 1, self.watch_divider)
                    self.watch_divider.setVisible(True)
                    div_inserted = True
                w = StockRow(self.ctl, self.host)
                w.clicked.connect(self.ctl.toggle_detail)
                w.menu_requested.connect(self.ctl.show_row_menu)
                self.rows_lay.insertWidget(self.rows_lay.count() - 1, w)
                self._rows.append(w)
            self._row_codes = codes
            self._row_held_flags = held_flags
            self._detail_code = ""
        elif need_div:
            self.watch_divider.set_count(watch_cnt)
        for w, d in zip(self._rows, rows):
            w.set_data(d, d.code == self.ctl.selected)

    def _sync_detail(self) -> None:
        ctl = self.ctl
        code = ctl.selected if ctl.selected in self._row_codes else ""
        if not code:
            if self._detail_code:
                self.rows_lay.removeWidget(self.detail)
                self.detail.setVisible(False)
                self._detail_code = ""
            return
        if code != self._detail_code:
            self.rows_lay.removeWidget(self.detail)
            row_idx = self._row_codes.index(code)
            target_row = self._rows[row_idx]
            lay_idx = self.rows_lay.indexOf(target_row)
            self.rows_lay.insertWidget(lay_idx + 1, self.detail)
            is_held = ctl.store.find(code) is not None
            self.detail.open_for(code, "held" if is_held else "watch", ctl.chart_mode)
            self.detail.setVisible(True)
            self._detail_code = code
        self._fill_detail(self.detail)

    def _fill_detail(self, box: DetailBox) -> None:
        ctl = self.ctl
        code = box.code
        q = ctl.quotes.get(code)
        mas = ctl.ma_for(code, trigger_fetch=False)
        box.set_quote(q, ma5=mas.get(5))
        levels = ctl.alert_levels_for(code)
        if box.seg.current() == "t":
            trend = ctl.stock_volume_trend(code)
            if box.kind == "index" and code in ("sh000001", "sz399001"):
                mv = ctl.market_volume()
                if mv is not None and mv.vol_trend_label:
                    from app.quote_service import VolumeTrend
                    trend = VolumeTrend(
                        kind=mv.vol_trend,
                        label=mv.vol_trend_label,
                        stealth_label="+V" if mv.vol_trend == "expand" else "-V",
                        ratio=mv.vol_trend_ratio,
                    )
            m15 = ctl.ma55_for(code, "m15")
            prec = q.precision if q is not None else 2
            ma55_txt = (f"55线 {m15.ma55:.{prec}f}" if ctl.palette.stealth else f"15m55 {m15.ma55:.{prec}f}") if (m15 is not None and m15.ma55 > 0) else ""
            box.set_vol_trend(trend, ma55_text=ma55_txt)
            box.chart_t.set_levels(levels)
            box.chart_t.set_marks(ctl.trade_marks(code) if box.kind != "index" else [])
            data = ctl.intraday.get(code)
            if data is not None:
                box.chart_t.set_data(data, q.price if q else 0.0)
            elif code in ctl.intraday_failed:
                box.chart_t.set_data(None)
        else:
            box.chart_k.set_levels(levels)
            bars = ctl.kline_for(code)
            if bars is not None:
                box.chart_k.set_bars(bars, q.precision if q else 2)
        if box.kind != "index":
            box.set_position_html(ctl.position_html(code))

    def relayout(self) -> None:
        """按内容算出面板高度，并贴着球摆好位置。"""
        avail = self._avail()
        fixed = self.header.height() + self.tabs.height()
        # 用 isHidden 而不是 isVisible：窗口还没显示时 isVisible 全是 False，第一次算出的高度会不对
        if not self.index_strip.isHidden():
            fixed += self.index_strip.height()
        if not self.market_vol_bar.isHidden():
            fixed += self.market_vol_bar.height()
        if not self.index_detail.isHidden():
            fixed += self.index_detail.sizeHint().height()
        if not self.alang_bar.isHidden():
            fixed += self.alang_bar.height()
        if not self.scroll.isHidden():
            fixed += self.cols.height()
            content = len(self._rows) * ROW_H + 6
            if not self.watch_divider.isHidden():
                content += WatchDivider.HEIGHT
            if self._detail_code:
                content += self.detail.sizeHint().height()
            room = max(0.0, avail.height() - 16 - fixed)
            min_scroll = min(float(ROW_H * 2), room)
            self.scroll.setFixedHeight(int(max(min_scroll, min(content, room))))
            fixed += self.scroll.height()
        else:
            fixed += self.empty.sizeHint().height()
        self.card.setFixedHeight(int(fixed))
        self.setFixedSize(CARD_W + SHADOW_SIDE * 2, int(fixed) + SHADOW_TOP + SHADOW_BOTTOM)
        self.reposition()
        QTimer.singleShot(0, self._sync_fade)

    def _sync_fade(self) -> None:
        bar = self.scroll.verticalScrollBar()
        show = not self.scroll.isHidden() and bar.maximum() > 0 and bar.value() < bar.maximum() - 2
        if show:
            g = self.scroll.geometry()
            self.fade_edge.setGeometry(0, g.bottom() + 1 - FadeEdge.HEIGHT, CARD_W - 8, FadeEdge.HEIGHT)
            self.fade_edge.raise_()
        self.fade_edge.setVisible(show)

    def _avail(self) -> QRect:
        orb = self.ctl.orb.orb_rect_global()
        screen = QGuiApplication.screenAt(orb.center()) or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

    def reposition(self) -> None:
        orb = self.ctl.orb.orb_rect_global()
        avail = self._avail()
        card_h = self.card.height()
        gap = 10
        if orb.center().x() > avail.center().x():
            x = orb.left() - gap - CARD_W
        else:
            x = orb.right() + 1 + gap
        if orb.center().y() > avail.center().y():
            y = orb.bottom() + 1 - card_h
        else:
            y = orb.top()
        x = max(avail.left() + 8, min(x, avail.right() + 1 - CARD_W - 8))
        y = max(avail.top() + 8, min(y, avail.bottom() + 1 - card_h - 8))
        self.move(x - SHADOW_SIDE, y - SHADOW_TOP)

    # ---------------------------------------------------------------- 显示 / 收起

    def show_panel(self, activate: bool = True) -> None:
        self.refresh()
        target = self.ctl.settings.opacity
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
            self._fade.stop()
            self._fade.setStartValue(0.0)
            self._fade.setEndValue(float(target))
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
