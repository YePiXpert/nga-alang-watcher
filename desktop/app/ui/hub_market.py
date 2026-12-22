"""云端大脑「盘面」页：权限与仓位上限、关键价位、15 分钟做 T、市场。

只负责画；内容全部来自 app.hub_model.MarketModel。条形、价位表和行情列自绘，说明文字用 QLabel。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QFont, QFontMetricsF, QPainter, QPainterPath
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QToolTip, QVBoxLayout, QWidget

from app.hub_model import OWN_KINDS, MarketModel, pct
from app.ui.hub_html import pairs
from app.ui.theme import Palette, mix, note_text, num_font, pnl_color, qc, ui_font, warn_text


def _width(text: str, font: QFont) -> float:
    return QFontMetricsF(font).horizontalAdvance(text)


def _elide(text: str, font: QFont, width: float) -> str:
    return QFontMetricsF(font).elidedText(text, Qt.ElideRight, max(0.0, width))


class GaugeBar(QWidget):
    """仓位对照上限：上限以内一种颜色，超出的部分另一种颜色，上限处有刻度和文字。"""

    BAR = 8

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._pos = 0.0
        self._cap: Optional[float] = None
        self.setFixedHeight(31)

    def set_values(self, pos: float, cap: Optional[float]) -> None:
        self._pos = max(0.0, min(100.0, pos))
        self._cap = cap if cap is not None and 0 <= cap < 100 else None
        # 没有上限就不留刻度文字的位置
        self.setFixedHeight(31 if self._cap is not None else self.BAR + 4)
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal, stealth = self.pal, self.pal.stealth
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w = float(self.width())
        bar = QRectF(0, self.height() - self.BAR - 3, w, self.BAR)
        track = QPainterPath()
        track.addRoundedRect(bar, 4, 4)
        p.fillPath(track, qc(pal.bg3))
        p.save()
        p.setClipPath(track)
        cap = self._cap
        inside = self._pos if cap is None else min(self._pos, cap)
        p.fillRect(QRectF(0, bar.top(), w * inside / 100, self.BAR), qc(pal.t3 if stealth else pal.accent))
        if cap is not None and self._pos > cap:
            x = w * cap / 100 + 2
            p.fillRect(QRectF(x, bar.top(), max(0.0, w * self._pos / 100 - x), self.BAR), qc(pal.t1 if stealth else pal.warn))
        p.restore()
        if cap is not None:
            x = w * cap / 100
            p.fillRect(QRectF(x - 1, bar.top() - 3, 2, self.BAR + 6), qc(pal.t1))
            text, font = f"上限 {cap:g}%", ui_font(12)
            tw = _width(text, font)
            p.setFont(font)
            p.setPen(qc(pal.t2))
            p.drawText(QRectF(max(0.0, min(w - tw - 1, x - tw / 2)), 0, tw + 2, 16), Qt.AlignVCenter | Qt.AlignLeft, text)
        p.end()


class Ladder(QWidget):
    """关键价位表：从高到低，现价插在中间。自己设的线（止损、成本、箱体）加粗，贴近或跌破时用提醒色。"""

    ROW = 25

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._rows: List[Optional[Dict[str, Any]]] = []
        self._price_text = ""
        self._chg: Optional[float] = None

    def set_model(self, m: MarketModel, show_all: bool) -> None:
        shown = m.levels if show_all else [lv for lv in m.levels if lv.get("primary")]
        self._rows = [lv for lv in shown if lv["price"] > m.price] + [None] + [lv for lv in shown if lv["price"] <= m.price]
        self._price_text, self._chg = f"{m.price:.{m.digits}f}", m.chg
        self.setFixedHeight(len(self._rows) * self.ROW)
        self.update()

    def event(self, e) -> bool:  # type: ignore[override]
        if e.type() == QEvent.ToolTip:
            i = e.pos().y() // self.ROW
            lv = self._rows[i] if 0 <= i < len(self._rows) else None
            if lv is not None and len(lv["labels"]) > 1:
                QToolTip.showText(e.globalPos(), f"{lv['text']}　{'、'.join(lv['labels'])}", self)
            else:
                QToolTip.hideText()
            return True
        return super().event(e)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        if not self._rows:
            return
        pal = self.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        nf, nb, df = num_font(13, QFont.Medium), num_font(13.5, QFont.DemiBold), num_font(12, QFont.Normal)
        uf, ub, sf = ui_font(12.5), ui_font(12.5, QFont.DemiBold), ui_font(12)
        texts = [lv["text"] if lv else self._price_text for lv in self._rows]
        price_w = max(_width(t, nb) for t in texts)
        dist_w = max((_width(pct(lv["dist_pct"]), df) for lv in self._rows if lv), default=0.0)
        left, right = 8.0, self.width() - 8.0
        label_x = left + price_w + 12
        label_end = right - dist_w - 8
        both = Qt.AlignVCenter | Qt.AlignLeft
        alert, faint = warn_text(pal), note_text(pal)
        for i, lv in enumerate(self._rows):
            r = QRectF(0, i * self.ROW, self.width(), self.ROW)

            def put(x: float, w: float, text: str, font: QFont, color: Any, align: Any = both) -> None:
                p.setFont(font)
                p.setPen(qc(color))
                p.drawText(QRectF(x, r.top(), w, r.height()), align, text)

            if lv is None:
                p.setPen(Qt.NoPen)
                p.setBrush(mix(pal.t1, pal.bg2, 0.10))
                p.drawRoundedRect(r.adjusted(0, 1, 0, -1), 7, 7)
                put(left, price_w, self._price_text, nb, pal.t1, Qt.AlignVCenter | Qt.AlignRight)
                put(label_x, 60, "现价", ub, pal.t1)
                put(label_x + _width("现价", ub) + 8, 90, pct(self._chg), df, pnl_color(self._chg or 0.0, pal))
                continue
            own = lv["kind"] in OWN_KINDS
            hot = own and (lv.get("near") or lv.get("broken"))
            name = lv["labels"][0] + ("　已跌破" if lv.get("broken") else "")
            put(left, price_w, lv["text"], nf, alert if hot else pal.t1, Qt.AlignVCenter | Qt.AlignRight)
            font = ub if own else uf
            room = label_end - label_x
            name = _elide(name, font, room)
            put(label_x, room, name, font, alert if hot else (pal.t1 if own else pal.t2))
            rest = "、".join(lv["labels"][1:])
            x = label_x + _width(name, font) + 8
            if rest and label_end - x > 28:
                put(x, label_end - x, _elide(rest, sf, label_end - x), sf, faint)
            put(right - dist_w - 2, dist_w + 2, pct(lv["dist_pct"]), df, alert if hot else pal.t2, Qt.AlignVCenter | Qt.AlignRight)
        p.end()


class QuoteList(QWidget):
    """指数、风向标与权重：名称、现价、涨跌幅三列。"""

    ROW = 23

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._rows: List[Tuple[str, float, Optional[float]]] = []

    def set_rows(self, rows: Sequence[Tuple[str, float, Optional[float]]]) -> None:
        self._rows = list(rows)
        self.setFixedHeight(len(self._rows) * self.ROW)
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.pal
        p = QPainter(self)
        uf, nf = ui_font(12.5), num_font(12.5, QFont.Medium)
        chg_w = max((_width(pct(c), nf) for _n, _v, c in self._rows), default=0.0)
        price_w = max((_width(f"{v:.2f}", nf) for _n, v, _c in self._rows), default=0.0)
        right = float(self.width())
        for i, (name, price, chg) in enumerate(self._rows):
            y = i * self.ROW
            price_right = right - chg_w - 14
            p.setFont(uf)
            p.setPen(qc(pal.t1))
            room = price_right - price_w - 8
            p.drawText(QRectF(0, y, room, self.ROW), Qt.AlignVCenter | Qt.AlignLeft, _elide(name, uf, room))
            p.setFont(nf)
            p.drawText(QRectF(price_right - price_w - 2, y, price_w + 2, self.ROW), Qt.AlignVCenter | Qt.AlignRight, f"{price:.2f}")
            p.setPen(qc(pnl_color(chg or 0.0, pal)))
            p.drawText(QRectF(right - chg_w - 2, y, chg_w + 2, self.ROW), Qt.AlignVCenter | Qt.AlignRight, pct(chg))
        p.end()


class MarketPage(QScrollArea):
    """整页：上面是权限与仓位，下面左边价位表、右边做 T 与市场。"""

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._model: Optional[MarketModel] = None
        self._css = ""
        self._show_all = False
        self.setObjectName("hubPage")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        inner = QWidget()
        inner.setObjectName("hubInner")
        self.setWidget(inner)
        v = QVBoxLayout(inner)
        v.setContentsMargins(14, 12, 14, 14)
        v.setSpacing(0)

        self.lbl_empty = QLabel("还没有盘面数据。服务器在交易时段会自动扫描，连上之后就会显示。")
        self.lbl_empty.setWordWrap(True)
        v.addWidget(self.lbl_empty)

        self.lbl_state = QLabel()
        self.lbl_state.setFont(ui_font(17, QFont.DemiBold))
        self.lbl_cap = QLabel()
        self.lbl_cap.setWordWrap(True)
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(self.lbl_state, 0, Qt.AlignVCenter)
        head.addWidget(self.lbl_cap, 1, Qt.AlignVCenter)
        v.addLayout(head)
        v.addSpacing(6)
        self.gauge = GaugeBar(palette)
        v.addWidget(self.gauge)
        v.addSpacing(3)
        self.lbl_gauge = QLabel()
        self.lbl_gauge.setWordWrap(True)
        v.addWidget(self.lbl_gauge)
        v.addSpacing(5)
        self.lbl_reasons = QLabel()
        self.lbl_reasons.setWordWrap(True)
        self.lbl_reasons.setTextFormat(Qt.RichText)
        v.addWidget(self.lbl_reasons)
        v.addSpacing(14)

        cols = QHBoxLayout()
        cols.setSpacing(22)
        left, right = QVBoxLayout(), QVBoxLayout()
        for col in (left, right):
            col.setSpacing(4)
        cols.addLayout(left, 11)
        cols.addLayout(right, 9)
        v.addLayout(cols)
        v.addStretch(1)

        self.btn_all = QPushButton()
        self.btn_all.setObjectName("link")
        self.btn_all.setCursor(Qt.PointingHandCursor)
        self.btn_all.setAutoDefault(False)
        self.btn_all.clicked.connect(self._toggle_all)
        self.sec_levels, self.note_levels = self._section("关键价位", left, self.btn_all)
        self.lbl_no_levels = QLabel("服务器更新到最新版本后，这里会按价格排出止损、成本、箱体、均线和黄金分割。")
        self.lbl_no_levels.setWordWrap(True)
        left.addWidget(self.lbl_no_levels)
        self.ladder = Ladder(palette)
        left.addWidget(self.ladder)
        left.addStretch(1)

        self.sec_t, self.note_t = self._section("15 分钟做 T", right)
        self.lbl_t = QLabel()
        self.lbl_t.setWordWrap(True)
        self.lbl_t.setTextFormat(Qt.RichText)
        right.addWidget(self.lbl_t)
        right.addSpacing(10)
        self.sec_quotes, _note = self._section("市场", right)
        self.lbl_mood = QLabel()
        self.lbl_mood.setWordWrap(True)
        right.addWidget(self.lbl_mood)
        self.quotes = QuoteList(palette)
        right.addWidget(self.quotes)
        right.addStretch(1)

    def _section(self, title: str, box: QVBoxLayout, extra: Optional[QWidget] = None) -> Tuple[QWidget, QLabel]:
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        name, note = QLabel(title), QLabel()
        name.setObjectName("section")
        row.addWidget(name)
        row.addWidget(note)
        row.addStretch(1)
        if extra is not None:
            row.addWidget(extra)
        w.setFixedHeight(24)
        box.addWidget(w)
        return w, note

    def _toggle_all(self) -> None:
        self._show_all = not self._show_all
        self._render()

    def set_palette(self, palette: Palette, css: str) -> None:
        self.pal, self._css = palette, css
        for w in (self.gauge, self.ladder, self.quotes):
            w.pal = palette
            w.update()
        small = f"color: {palette.t2}; font-size: 12.5px;"
        for lbl in (self.lbl_empty, self.lbl_cap, self.lbl_no_levels, self.lbl_mood):
            lbl.setStyleSheet(small)
        self.lbl_gauge.setStyleSheet(f"color: {palette.t1}; font-size: 12.5px;")
        for lbl in (self.note_levels, self.note_t):
            lbl.setStyleSheet(f"color: {note_text(palette)}; font-size: 12px;")
        self._render()

    def set_model(self, model: MarketModel) -> None:
        if model != self._model:
            self._model = model
            self._render()

    def _render(self) -> None:
        m, pal = self._model, self.pal
        if m is None:
            m = MarketModel()
        ready = bool(m.price > 0 or m.state)
        self.lbl_empty.setVisible(not ready)
        for w in (self.sec_levels, self.sec_quotes, self.sec_t):
            w.setVisible(ready)

        self.lbl_state.setVisible(bool(m.state_label))
        self.lbl_state.setText(m.state_label)
        self.lbl_state.setStyleSheet(f"color: {warn_text(pal) if m.state == 'RISK' else pal.t1};")
        self.lbl_cap.setVisible(bool(m.cap_text))
        self.lbl_cap.setText(f"仓位 {m.cap_text}")
        self.gauge.setVisible(m.pos_pct is not None)
        self.gauge.set_values(m.pos_pct or 0.0, m.cap_pct)
        self.lbl_gauge.setVisible(bool(m.gauge_text))
        self.lbl_gauge.setText(m.gauge_text)
        self.lbl_reasons.setVisible(bool(m.reasons))
        self.lbl_reasons.setText(self._rich(pairs(m.reasons, 78)))

        self.lbl_no_levels.setVisible(ready and not m.has_levels)
        self.ladder.setVisible(m.has_levels)
        self.btn_all.setVisible(m.has_levels)
        self.btn_all.setText("只看附近" if self._show_all else f"全部 {len(m.levels)} 档")
        self.note_levels.setText(f"{m.snapshot_at[11:16]} 更新" if len(m.snapshot_at) >= 16 else "")
        if m.has_levels:
            self.ladder.set_model(m, self._show_all)

        self.note_t.setText(m.window)
        self.lbl_t.setVisible(ready)
        self.lbl_t.setText(self._rich(pairs(m.intraday, 62)) if m.intraday else "暂无数据")
        self.lbl_mood.setVisible(bool(m.mood))
        self.lbl_mood.setText(m.mood)
        self.quotes.setVisible(bool(m.quotes))
        self.quotes.set_rows(m.quotes)

    def _rich(self, body: str) -> str:
        return f"<style>{self._css}</style><div style='font-size:12.5px'>{body}</div>"
