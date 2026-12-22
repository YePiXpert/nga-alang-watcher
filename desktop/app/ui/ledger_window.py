"""操作记录窗口（全部流水，能导出、撤销最近一笔），以及修改一笔流水、删除 / 撤销确认两个弹窗。

账户统计（总资产、盈亏日历、个股战绩、本金和现金对账）用户在同花顺看，这里不做。
旧账本里的转入、转出、分红、对账、设本金这些流水照样列出来，也能改、能删。

数据都来自 app.store.Store；改账一律走 Store 的方法。Store 改账失败时会撤回并抛 ValueError（中文原因），
这里就地显示出来，不弹系统对话框、不崩。弹窗成功后把一句给用户看的结果放在 .message 里。
外观照 design/mockup.html 的“④ 账本”：卡片、色块标签、等宽数字、矢量图标，全部自绘。"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QDateTime, QEasingCurve, QEvent, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QCursor, QFont, QFontMetricsF, QGuiApplication, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QDateTimeEdit,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollBar,
    QSizeGrip,
    QStackedWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from app.ledger import (
    BUY,
    CARRY,
    CASH_SET,
    DEPOSIT,
    DIVIDEND,
    KIND_LABELS,
    OPEN,
    POS_SET,
    PRINCIPAL_SET,
    SELL,
    TRADE_KINDS,
    WITHDRAW,
    AccountState,
    Effect,
    Entry,
    now_str,
    replay,
)
from app.portfolio import calibrate_fee_rates, estimate_trade_fee, get_today_str
from app.quote_service import Quote, is_etf_or_fund
from app.ui import fmt
from app.ui.base import SHADOW_BOTTOM, SHADOW_SIDE, SHADOW_TOP, CardDialog
from app.ui.theme import UI_FONT_CSS, Palette, draw_icon, form_qss, mix, num_font, pnl_color, qc, ui_font

if TYPE_CHECKING:
    from app.store import Store

__all__ = ["LedgerWindow", "EntryDialog", "ConfirmDialog"]

CARD_W = 840  # 操作记录窗口卡片宽度（不含投影边距）
CARD_H = 560
PADX = 16
LABEL_W = 44  # 弹窗里表单左侧标签的宽度
INPUT_H = 36  # 输入框高度（效果图 .in）
POS_KINDS = (OPEN, POS_SET)

# ====================================================================== 文字与格式小工具

Run = Tuple[str, QFont, object]  # (文字, 字体, 颜色)


def text_w(text: str, font: QFont) -> float:
    return QFontMetricsF(font).horizontalAdvance(text)


def runs_width(runs: Sequence[Run]) -> float:
    return sum(text_w(t, f) for t, f, _c in runs)


def draw_runs(p: QPainter, x: float, baseline: float, runs: Sequence[Run]) -> float:
    """沿同一条基线依次画几段文字（字体、颜色可以不同），返回结束位置。"""
    for text, font, color in runs:
        if not text:
            continue
        p.setFont(font)
        p.setPen(qc(color))
        p.drawText(QPointF(x, baseline), text)
        x += text_w(text, font)
    return x


def draw_runs_right(p: QPainter, right: float, baseline: float, runs: Sequence[Run]) -> float:
    left = right - runs_width(runs)
    draw_runs(p, left, baseline, runs)
    return left


def baseline_in(rect: QRectF, font: QFont) -> float:
    fm = QFontMetricsF(font)
    return rect.top() + (rect.height() + fm.ascent() - fm.descent()) / 2.0


def elide(text: str, font: QFont, width: float) -> str:
    return QFontMetricsF(font).elidedText(text, Qt.ElideRight, max(0, int(width)))


def mixed(text: str, nf: QFont, uf: QFont, color: object) -> List[Run]:
    """把一句话拆成数字段（等宽数字字体）和中文段（界面字体），免得中文落到别的回退字体上。"""
    runs: List[Run] = []
    buf, is_num = "", None
    for ch in text:
        n = ch.isascii()
        if is_num is None or n == is_num:
            buf += ch
        else:
            runs.append((buf, nf if is_num else uf, color))
            buf = ch
        is_num = n
    if buf:
        runs.append((buf, nf if is_num else uf, color))
    return runs


def css(color: object) -> str:
    """色板颜色转成样式表能稳定识别的 rgba(r, g, b, 0-255)。"""
    c = qc(color)  # type: ignore[arg-type]
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {c.alpha()})"


def code6(code: str) -> str:
    return code[2:] if len(code) == 8 and code[:2].isalpha() else code


def stealth_label(code: str) -> str:
    d = code6(code)
    return f"#{d[-4:]}" if len(d) >= 4 else f"#{d}"


def price_text(v: float, code: str = "") -> str:
    digits = 3 if code and is_etf_or_fund(code) else 2
    s = f"{v:.{digits}f}"
    if abs(float(s) - v) > 1e-9:  # 录入时多带了小数，照实显示
        s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s


def input_number(v: float, digits: int = 2) -> str:
    """填进输入框的数字：不带千分位，去掉多余的 0（整数就不带小数点）。"""
    s = f"{v:.{digits}f}"
    if "." in s:
        s = s.rstrip("0")
        if s.endswith("."):
            s = s[:-1]
        elif digits > 2 and len(s.split(".")[1]) < 2:
            s += "0"
    return s


def parse_number(text: str) -> Optional[float]:
    t = text.strip()
    for junk in (",", "，", " ", "元", "股", "+"):
        t = t.replace(junk, "")
    t = t.replace("−", "-")
    if not t:
        return None
    try:
        v = float(t)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def arrow(a: float, b: float, f: Callable[[float], str], eps: float = 0.005) -> str:
    return f(a) if abs(a - b) < eps else f"{f(a)} → {f(b)}"


def tag_colors(kind: str, pal: Palette) -> Tuple[str, str]:
    """流水类型标签的底色和字色：买红、卖绿、资金类用强调色、期初 / 调整 / 结转是灰的。"""
    if kind == BUY:
        return pal.up_soft, pal.up
    if kind == SELL:
        return pal.down_soft, pal.down
    if kind in (DIVIDEND, DEPOSIT, WITHDRAW, CASH_SET, PRINCIPAL_SET):
        return pal.accent_soft, pal.accent
    return pal.bg3, pal.t2


def paint_tag(p: QPainter, x: float, cy: float, text: str, bg: object, fg: object, font: Optional[QFont] = None) -> float:
    """画一个小色块标签（左边从 x 开始，竖直居中在 cy），返回宽度。"""
    font = font or ui_font(11.5)
    w = text_w(text, font) + 14
    r = QRectF(x, cy - 10, w, 20)
    p.setPen(Qt.NoPen)
    p.setBrush(qc(bg))  # type: ignore[arg-type]
    p.drawRoundedRect(r, 6, 6)
    p.setFont(font)
    p.setPen(qc(fg))  # type: ignore[arg-type]
    p.drawText(r, Qt.AlignCenter, text)
    return w


def make_icon(name: str, color: object, size: int = 16, width: float = 1.7) -> QIcon:
    ratio = 2
    pm = QPixmap(size * ratio, size * ratio)
    pm.setDevicePixelRatio(ratio)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    draw_icon(p, name, QRectF(0, 0, size, size), color, width)  # type: ignore[arg-type]
    p.end()
    return QIcon(pm)


def parse_time(text: str) -> QDateTime:
    for f in ("yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd HH:mm", "yyyy-MM-dd"):
        dt = QDateTime.fromString(text, f)
        if dt.isValid():
            return dt
    return QDateTime.fromString(now_str(), "yyyy-MM-dd HH:mm:ss")


def resolve_name(store: "Store", quotes: Dict[str, Quote], code: str, fallback: str = "") -> str:
    if not code:
        return fallback
    alias = store.config.aliases.get(code)
    if alias:
        return alias
    if fallback:
        return fallback
    known = store.state.names.get(code)
    if known:
        return known
    q = quotes.get(code)
    if q is not None and q.name:
        return q.name
    return code6(code)


def err_text(exc: Exception) -> str:
    """Store 抛的 ValueError 本身就是给人看的中文；写文件失败（被杀毒软件或 Excel 占着）换成一句好懂的话。"""
    if isinstance(exc, OSError):
        return "没存上：数据文件正被别的程序占用，稍等一下再试"
    return str(exc)


# ====================================================================== 通用自绘控件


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
        w = 10 + (19 if self._icon else 0) + text_w(self.text(), self._font) + 10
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


class SuffixEdit(QLineEdit):
    """输入框，右侧可以带一段小字（单位、说明），或者一个可点的链接（比如费用栏的“填入估算”）。"""

    def __init__(self, owner: CardDialog, suffix: str = "", text_font: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self._suffix = ""
        self._on_link: Optional[Callable[[], None]] = None
        self._sfont = ui_font(11.5)
        if text_font:  # 备注这类中文输入用界面字体
            self.setStyleSheet(f"font-family: {UI_FONT_CSS}; font-size: 13px;")
        self.setFixedHeight(INPUT_H)
        self.setMouseTracking(True)
        self.set_suffix(suffix)

    def set_suffix(self, text: str, on_link: Optional[Callable[[], None]] = None) -> None:
        self._suffix = text
        self._on_link = on_link
        w = text_w(text, self._sfont) + 10 if text else 0
        self.setTextMargins(0, 0, int(w), 0)
        self.update()

    def _suffix_rect(self) -> QRectF:
        w = text_w(self._suffix, self._sfont)
        return QRectF(self.width() - 11 - w, 0, w, self.height())

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        if self._on_link and self._suffix and self._suffix_rect().adjusted(-4, 0, 4, 0).contains(e.position()):
            self._on_link()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e) -> None:  # type: ignore[override]
        on = bool(self._on_link and self._suffix and self._suffix_rect().adjusted(-4, 0, 4, 0).contains(e.position()))
        self.viewport_cursor(on)
        super().mouseMoveEvent(e)

    def viewport_cursor(self, on_link: bool) -> None:
        self.setCursor(Qt.PointingHandCursor if on_link else Qt.IBeamCursor)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        super().paintEvent(e)
        if not self._suffix:
            return
        pal = self.owner.pal
        p = QPainter(self)
        p.setFont(self._sfont)
        p.setPen(qc(pal.accent if self._on_link else pal.t3))
        p.drawText(self._suffix_rect(), Qt.AlignVCenter | Qt.AlignRight, self._suffix)
        p.end()


class TimeEdit(QDateTimeEdit):
    """日期时间输入：没有上下箭头，点中日期或时间的某一段直接输入，或者用滚轮改。"""

    def __init__(self, owner: CardDialog, when: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self.setDisplayFormat("yyyy-MM-dd  HH:mm")
        self.setButtonSymbols(QAbstractSpinBox.NoButtons)
        # 里面那个输入框会套上通用的 QLineEdit 样式（再来一层底色和边框），这里清掉
        self.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0px; min-height: 0px; }")
        self.setFixedHeight(INPUT_H)
        self.setDateTime(parse_time(when or now_str()))
        self._initial = self.minute_text()

    def minute_text(self) -> str:
        return self.dateTime().toString("yyyy-MM-dd HH:mm")

    def changed(self) -> bool:
        return self.minute_text() != self._initial

    def _fix_edit(self) -> None:
        # 样式表把上下按钮宽度设成 0 以后，Qt 算出来的输入区只剩 1px 宽，文字就看不见了；手动摆一下
        self.lineEdit().setGeometry(11, 1, max(20, self.width() - 11 - 34), max(10, self.height() - 2))

    def resizeEvent(self, e) -> None:  # type: ignore[override]
        super().resizeEvent(e)
        self._fix_edit()

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        self._fix_edit()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        super().paintEvent(e)
        p = QPainter(self)
        draw_icon(p, "calendar", QRectF(self.width() - 26, (self.height() - 15) / 2.0, 15, 15), self.owner.pal.t3, 1.6)
        p.end()


class CheckLine(QAbstractButton):
    """自绘的勾选项：圆角小方框 + 对勾 + 一行字。"""

    def __init__(self, owner: CardDialog, text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self.setCheckable(True)
        self.setText(text)
        self._font = ui_font(12)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(22)
        self.setMinimumWidth(int(26 + text_w(text, self._font)))

    def sizeHint(self) -> QSize:  # type: ignore[override]
        return QSize(int(26 + text_w(self.text(), self._font)), 22)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.owner.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        box = QRectF(0.5, 3.5, 15, 15)
        on, enabled = self.isChecked(), self.isEnabled()
        if on and enabled:
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.accent))
            p.drawRoundedRect(box, 4, 4)
            draw_icon(p, "check", box.adjusted(1, 1, -1, -1), "#FFFFFF", 2.0)
        else:
            p.setPen(QPen(qc(pal.t3 if enabled else pal.line2), 1.2))
            p.setBrush(qc(pal.bg))
            p.drawRoundedRect(box, 4, 4)
        p.setFont(self._font)
        p.setPen(qc(pal.t1 if enabled else pal.t3))
        p.drawText(QRectF(24, 0, self.width() - 24, self.height()), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        p.end()


class SumBox(QWidget):
    """一块浅底的小结（效果图里的 .sum）：左边说明，右边数字。"""

    ROW = 20
    PAD_Y = 9

    def __init__(self, owner: CardDialog, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self._rows: List[Tuple[str, str, Optional[str]]] = []
        self.setFixedHeight(0)

    def set_rows(self, rows: Sequence[Tuple[str, str, Optional[str]]]) -> None:
        self._rows = list(rows)
        self.setFixedHeight(self.PAD_Y * 2 + self.ROW * len(self._rows) if self._rows else 0)
        self.setVisible(bool(self._rows))
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.owner.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(pal.bg2))
        p.drawRoundedRect(QRectF(self.rect()), 11, 11)
        uf, nf, vf = ui_font(12), num_font(13, QFont.Medium), ui_font(12.5)
        y = float(self.PAD_Y)
        for label, value, color in self._rows:
            r = QRectF(12, y, self.width() - 24, self.ROW)
            p.setFont(uf)
            p.setPen(qc(pal.t2))
            p.drawText(r, Qt.AlignVCenter | Qt.AlignLeft, label)
            draw_runs_right(p, r.right(), baseline_in(r, nf), mixed(value, nf, vf, color or pal.t1))
            y += self.ROW
        p.end()


def note_label(owner: CardDialog) -> QLabel:
    """浅蓝底的说明条（效果图里的 .note）。"""
    lab = QLabel()
    lab.setWordWrap(True)
    pal = owner.pal
    lab.setStyleSheet(
        f"QLabel {{ background-color: {css(pal.accent_soft)}; color: {pal.t2}; border-radius: 10px; padding: 8px 11px; font-size: 12px; }}"
    )
    return lab


def hint_label(text: str = "", name: str = "hint", indent: bool = True) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName(name)
    lab.setWordWrap(True)
    if indent:
        lab.setContentsMargins(LABEL_W + 10, 0, 0, 0)
    return lab


def field_row(label: str, widget: QWidget) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(10)
    row.setContentsMargins(0, 0, 0, 0)
    lab = QLabel(label)
    lab.setObjectName("field")
    lab.setFixedWidth(LABEL_W)
    row.addWidget(lab)
    row.addWidget(widget, 1)
    return row


def field_block(label: str, widget: QWidget, *hints: QLabel) -> QVBoxLayout:
    box = QVBoxLayout()
    box.setSpacing(5)
    box.setContentsMargins(0, 0, 0, 0)
    box.addLayout(field_row(label, widget))
    for h in hints:
        box.addWidget(h)
    return box


def footer_buttons(ok_text: str, ok_name: str = "primary", cancel_text: str = "取消") -> Tuple[QHBoxLayout, QPushButton, QPushButton]:
    row = QHBoxLayout()
    row.setSpacing(8)
    row.setContentsMargins(0, 4, 0, 0)
    cancel = QPushButton(cancel_text)
    ok = QPushButton(ok_text)
    ok.setObjectName(ok_name)
    for b in (cancel, ok):
        b.setFixedHeight(36)
        b.setCursor(Qt.PointingHandCursor)
    ok.setDefault(True)
    row.addWidget(cancel, 10)
    row.addWidget(ok, 16)
    return row, cancel, ok


class FormDialog(CardDialog):
    """固定宽度的表单弹窗：内容（会换行的提示、小结）变了以后，窗口高度跟着内容走。
    Qt 自带的 adjustSize 对会换行的 QLabel 算得偏矮，这里按当前宽度直接算一遍。"""

    def fit(self) -> None:
        lay = self.layout()
        if lay is None:
            return
        lay.invalidate()
        lay.activate()
        w = self.width()
        h = lay.totalHeightForWidth(w) if lay.hasHeightForWidth() else lay.totalSizeHint().height()
        h = max(h, lay.totalMinimumSize().height())
        if h > 0 and h != self.height():
            self.resize(w, h)

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        self.fit()


class ConfirmDialog(FormDialog):
    """小确认框：一句说明 + 取消 / 确定。danger=True 时确定按钮是红色。"""

    def __init__(
        self,
        palette: Palette,
        title: str,
        message: str,
        ok_text: str = "确定",
        danger: bool = True,
        parent: Optional[QWidget] = None,
        detail: str = "",
        entry: Optional[Tuple[str, str, str, str]] = None,
    ) -> None:
        """entry = (类型, 标题, 代码, 时间)：要处理的那一笔，画成和修改弹窗顶上一样的小卡片；没有就用 detail 文字。"""
        super().__init__(palette, title, parent, width=380)
        if entry is not None:
            self.body.addWidget(EntryHeader(self, *entry))
        elif detail:  # 要处理的那一笔，放在浅底小卡片里
            box = QLabel(detail)
            box.setWordWrap(True)
            box.setStyleSheet(
                f"QLabel {{ background-color: {palette.bg2}; color: {palette.t1}; border-radius: 10px; padding: 9px 12px; font-size: 13px; }}"
            )
            self.body.addWidget(box)
        lab = QLabel(message)
        lab.setObjectName("hintOk")
        lab.setWordWrap(True)
        lab.setStyleSheet("font-size: 12.5px;")
        self.body.addWidget(lab)
        row, cancel, ok = footer_buttons(ok_text, "buy" if danger else "primary")
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        self.body.addSpacing(4)
        self.body.addLayout(row)


# ====================================================================== 可滚动的自绘列表（表头固定）


class ScrollList(QWidget):
    """表头固定、内容自绘的列表。只画看得见的行，几百行也不卡；滚轮带一点缓动。"""

    HEADER_H = 30
    STEP = 38

    def __init__(self, owner: CardDialog, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self.sb = QScrollBar(Qt.Vertical, self)
        self.sb.setCursor(Qt.ArrowCursor)
        self.sb.valueChanged.connect(self._on_scroll)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(170)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(lambda v: self.sb.setValue(int(round(float(v)))))
        self._target = 0
        self.setMouseTracking(True)

    # 子类实现
    def content_height(self) -> int:
        return 0

    def paint_header(self, p: QPainter) -> None:
        pass

    def paint_body(self, p: QPainter, offset: int) -> None:
        pass

    def on_hover_moved(self) -> None:
        pass

    # 滚动
    def view_height(self) -> int:
        return max(0, self.height() - self.HEADER_H)

    def sync_range(self) -> None:
        vh = self.view_height()
        mx = max(0, self.content_height() - vh)
        self.sb.setRange(0, mx)
        self.sb.setPageStep(max(1, vh))
        self.sb.setSingleStep(self.STEP)
        self.sb.setVisible(mx > 0)
        self.sb.setGeometry(self.width() - 12, self.HEADER_H + 2, 10, max(0, vh - 4))
        self._target = min(self._target, mx)

    def resizeEvent(self, e) -> None:  # type: ignore[override]
        self.sync_range()
        super().resizeEvent(e)

    def _on_scroll(self, _v: int) -> None:
        if self._anim.state() != QVariantAnimation.Running:
            self._target = self.sb.value()
        self.on_hover_moved()
        self.update()

    def scroll_to_top(self) -> None:
        self._anim.stop()
        self._target = 0
        self.sb.setValue(0)

    def wheelEvent(self, e) -> None:  # type: ignore[override]
        if self.sb.maximum() <= 0:
            e.ignore()
            return
        pd = e.pixelDelta().y()
        delta = pd if pd else e.angleDelta().y() / 120.0 * self.STEP * 2
        self._target = int(max(0, min(self.sb.maximum(), self._target - delta)))
        self._anim.stop()
        self._anim.setStartValue(float(self.sb.value()))
        self._anim.setEndValue(float(self._target))
        self._anim.start()
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        self.paint_header(p)
        p.save()
        p.setClipRect(QRectF(0, self.HEADER_H, self.width(), self.view_height()))
        self.paint_body(p, self.sb.value())
        p.restore()
        p.end()


# ====================================================================== 流水


@dataclass
class FlowRow:
    id: str
    kind: str
    time: str
    tag: str
    name: str = ""
    code: str = ""
    note: str = ""
    price: str = ""
    shares: str = ""
    gross: str = ""
    fee: str = ""
    revised: bool = False
    cash: str = ""
    error: str = ""
    tip: str = ""


# (列名, 宽度, 右对齐)；宽度 0 的“证券”列吃掉剩下的空间
FLOW_COLS: Tuple[Tuple[str, int, bool], ...] = (
    ("time", 80, False),
    ("tag", 44, False),
    ("name", 0, False),
    ("price", 64, True),
    ("shares", 58, True),
    ("gross", 90, True),
    ("fee", 92, True),
    ("cash", 100, True),
    ("ops", 52, True),
)
FLOW_HEAD = {"time": "时间", "tag": "类型", "name": "证券", "price": "价格", "shares": "数量", "gross": "成交金额", "fee": "费用", "cash": "现金变动", "ops": ""}


def flow_columns(width: float) -> Dict[str, Tuple[float, float]]:
    gap = 8
    fixed = sum(w for _k, w, _r in FLOW_COLS)
    flex = max(110.0, width - PADX * 2 - fixed - gap * (len(FLOW_COLS) - 1))
    out: Dict[str, Tuple[float, float]] = {}
    x = float(PADX)
    for key, w, _r in FLOW_COLS:
        ww = float(w) if w else flex
        out[key] = (x, x + ww)
        x += ww + gap
    return out


class FlowList(ScrollList):
    ROW_H = 38
    HEADER_H = 30
    edit_requested = Signal(str)
    delete_requested = Signal(str)

    def __init__(self, owner: CardDialog, parent: Optional[QWidget] = None) -> None:
        super().__init__(owner, parent)
        self.rows: List[FlowRow] = []
        self._hover = -1
        self._part = ""
        self._stealth = False

    def set_rows(self, rows: List[FlowRow], stealth: bool) -> None:
        self.rows, self._stealth = rows, stealth
        self._hover, self._part = -1, ""
        self.sync_range()
        self.update()

    def content_height(self) -> int:
        return len(self.rows) * self.ROW_H + 4

    def _row_rect(self, i: int) -> QRectF:
        return QRectF(0, self.HEADER_H + i * self.ROW_H - self.sb.value(), self.width(), self.ROW_H)

    def _icon_rects(self, rect: QRectF) -> Tuple[QRectF, QRectF]:
        right = flow_columns(self.width())["ops"][1]
        cy = rect.center().y()
        trash = QRectF(right - 24, cy - 12, 24, 24)
        edit = QRectF(trash.left() - 26, cy - 12, 24, 24)
        return edit, trash

    def _hit(self, pos: QPointF) -> Tuple[int, str]:
        if pos.y() < self.HEADER_H or not self.rows:
            return -1, ""
        i = int((pos.y() - self.HEADER_H + self.sb.value()) // self.ROW_H)
        if not 0 <= i < len(self.rows):
            return -1, ""
        edit, trash = self._icon_rects(self._row_rect(i))
        if edit.contains(pos):
            return i, "edit"
        if trash.contains(pos):
            return i, "trash"
        return i, ""

    def on_hover_moved(self) -> None:
        """滚动以后，鼠标没动但底下换了一行，重新算一下悬停在哪。"""
        if not self.underMouse():
            return
        self._set_hover(*self._hit(QPointF(self.mapFromGlobal(QCursor.pos()))))

    def _set_hover(self, i: int, part: str) -> None:
        if (i, part) != (self._hover, self._part):
            self._hover, self._part = i, part
            self.setCursor(Qt.PointingHandCursor if part else Qt.ArrowCursor)
            self.update()

    def mouseMoveEvent(self, e) -> None:  # type: ignore[override]
        self._set_hover(*self._hit(e.position()))

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self._set_hover(-1, "")

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton:
            i, part = self._hit(e.position())
            if i >= 0 and part == "edit":
                self.edit_requested.emit(self.rows[i].id)
            elif i >= 0 and part == "trash":
                self.delete_requested.emit(self.rows[i].id)
        e.accept()

    def mouseDoubleClickEvent(self, e) -> None:  # type: ignore[override]
        i, part = self._hit(e.position())
        if e.button() == Qt.LeftButton and i >= 0 and not part:
            self.edit_requested.emit(self.rows[i].id)
        e.accept()

    def event(self, e) -> bool:  # type: ignore[override]
        if e.type() == QEvent.ToolTip:
            i, part = self._hit(QPointF(e.pos()))
            text = ""
            if i >= 0:
                text = {"edit": "修改这笔", "trash": "删除这笔"}.get(part, "") or self.rows[i].tip
            if text:
                QToolTip.showText(e.globalPos(), text, self)
            else:
                QToolTip.hideText()
                e.ignore()
            return True
        return super().event(e)

    def paint_header(self, p: QPainter) -> None:
        pal = self.owner.pal
        cols = flow_columns(self.width())
        p.setFont(ui_font(11))
        p.setPen(qc(pal.t3))
        for key, _w, right in FLOW_COLS:
            l, r = cols[key]
            label = "代码" if (key == "name" and self._stealth) else FLOW_HEAD[key]
            p.drawText(QRectF(l, 0, r - l, self.HEADER_H), Qt.AlignVCenter | (Qt.AlignRight if right else Qt.AlignLeft), label)

    def paint_body(self, p: QPainter, offset: int) -> None:
        pal = self.owner.pal
        if not self.rows:
            r = QRectF(0, self.HEADER_H, self.width(), self.view_height())
            draw_icon(p, "book", QRectF(r.center().x() - 16, r.center().y() - 44, 32, 32), pal.t3, 1.5)
            p.setFont(ui_font(13, QFont.Medium))
            p.setPen(qc(pal.t2))
            p.drawText(QRectF(r.left(), r.center().y() - 4, r.width(), 22), Qt.AlignCenter, "还没有流水")
            p.setFont(ui_font(11.5))
            p.setPen(qc(pal.t3))
            p.drawText(QRectF(r.left(), r.center().y() + 18, r.width(), 20), Qt.AlignCenter, "记一笔买卖或者录入持仓，都会出现在这里，之后随时能改")
            return
        cols = flow_columns(self.width())
        first = max(0, offset // self.ROW_H)
        last = min(len(self.rows), (offset + self.view_height()) // self.ROW_H + 1)
        for i in range(first, last):
            self._paint_row(p, i, self.rows[i], self._row_rect(i), cols)

    def _paint_row(self, p: QPainter, i: int, row: FlowRow, rect: QRectF, cols: Dict[str, Tuple[float, float]]) -> None:
        pal = self.owner.pal
        hover = i == self._hover
        if row.error:
            p.fillRect(rect, qc(pal.warn, 0.08 if not hover else 0.12))
            p.fillRect(QRectF(0, rect.top(), 3, rect.height()), qc(pal.warn))
        elif hover:
            p.fillRect(rect, qc(pal.hover))
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(0, rect.top() + 0.5), QPointF(rect.width(), rect.top() + 0.5))

        nf = num_font(13, QFont.Medium)
        base = baseline_in(rect, nf)
        cy = rect.center().y()

        def put(key: str, text: str, color: object = None, font: QFont = nf) -> None:
            if not text:
                return
            l, r = cols[key]
            draw_runs_right(p, r, base, [(text, font, color or pal.t1)])

        # 时间
        l, r = cols["time"]
        draw_runs(p, l, base, [(row.time, nf, pal.warn if row.error else pal.t2)])
        # 类型
        bg, fg = tag_colors(row.kind, pal)
        paint_tag(p, cols["tag"][0], cy, row.tag, bg, fg)
        # 证券 + 代码 + 备注；没生效的加一个小标签
        l, r = cols["name"]
        avail = r - l
        if row.error:
            ef = ui_font(10.5)
            tw = text_w("未生效", ef) + 12
            er = QRectF(r - tw, cy - 9, tw, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.warn, 0.18))
            p.drawRoundedRect(er, 5, 5)
            p.setFont(ef)
            p.setPen(qc(pal.warn))
            p.drawText(er, Qt.AlignCenter, "未生效")
            avail -= tw + 6
        uf = ui_font(13)
        name = elide(row.name, uf, avail)
        x = draw_runs(p, l, base, [(name, uf, pal.t1)])
        rest = l + avail - x
        if row.code and rest > 30:
            cf = num_font(11.5, QFont.Normal)
            x = draw_runs(p, x + 5, base, [(elide(row.code, cf, rest - 5), cf, pal.t3)])
            rest = l + avail - x
        if row.note and rest > 36:
            sf = ui_font(11.5)
            draw_runs(p, x + 6, base, [(elide(row.note, sf, rest - 6), sf, pal.t3)])
        # 数字列
        put("price", row.price)
        put("shares", row.shares)
        put("gross", row.gross)
        if row.fee:
            l, r = cols["fee"]
            left = draw_runs_right(p, r, base, [(row.fee, nf, pal.t1)])
            if row.revised:
                rf = ui_font(10.5)
                draw_runs_right(p, left - 5, base, [("已修订", rf, pal.warn)])
        put("cash", row.cash)
        # 操作图标
        edit, trash = self._icon_rects(rect)
        for part, box, icon in (("edit", edit, "edit"), ("trash", trash, "trash")):
            on = hover and self._part == part
            if on:
                p.setPen(Qt.NoPen)
                p.setBrush(qc(pal.line))
                p.drawRoundedRect(box.adjusted(1, 1, -1, -1), 6, 6)
            color = (pal.up if part == "trash" else pal.accent) if on else (pal.t2 if hover else pal.t3)
            draw_icon(p, icon, QRectF(box.center().x() - 7.5, box.center().y() - 7.5, 15, 15), color)


# ====================================================================== 底部状态条


class StatusBar(QWidget):
    """窗口底部一行：左边是当前页的说明，右边短暂显示刚做完的操作结果。"""

    def __init__(self, owner: CardDialog, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self.left = ""
        self.status = ""
        self.warn = False
        self.setFixedHeight(28)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.clear_status)

    def set_left(self, text: str) -> None:
        self.left = text
        self.update()

    def show_status(self, text: str, warn: bool = False, ms: int = 6000) -> None:
        self.status, self.warn = text, warn
        self._timer.start(ms)
        self.update()

    def clear_status(self) -> None:
        self.status = ""
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.owner.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(qc(pal.line), 1.0))
        p.drawLine(QPointF(0, 0.5), QPointF(self.width(), 0.5))
        uf = ui_font(11.5)
        right = self.width() - PADX
        sw = 0.0
        if self.status:
            color = pal.warn if self.warn else pal.t2
            icon = "bell" if self.warn else "check"
            st = elide(self.status, uf, self.width() * 0.62)
            sw = text_w(st, uf)
            p.setFont(uf)
            p.setPen(qc(color))
            p.drawText(QRectF(right - sw, 1, sw + 2, self.height()), Qt.AlignVCenter | Qt.AlignLeft, st)
            draw_icon(p, icon, QRectF(right - sw - 18, (self.height() - 13) / 2.0 + 0.5, 13, 13), pal.warn if self.warn else pal.live)
            sw += 30
        avail = self.width() - PADX * 2 - sw
        if self.left and avail > 40:
            nf = num_font(11.5, QFont.Normal)
            runs = mixed(elide(self.left, uf, avail), nf, uf, pal.t3)
            draw_runs(p, PADX, baseline_in(QRectF(0, 1, 1, self.height()), uf), runs)
        p.end()


class _Grip(QSizeGrip):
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


# ====================================================================== 操作记录窗口


class LedgerWindow(CardDialog):
    """操作记录（不模态，show() 打开）：全部流水，能改、能删、能导出、能撤销最近一笔。
    改过账以后发 changed；操作结果另外通过 notify 发一句话，方便主程序弹提醒。"""

    changed = Signal()
    notify = Signal(str)

    def __init__(self, store: "Store", quotes: Dict[str, Quote], palette: Palette, tab: str = "flow", parent: Optional[QWidget] = None) -> None:
        """tab 只为兼容旧的调用方式，现在只有流水这一页。"""
        super().__init__(palette, "操作记录", parent, width=0)
        self.store = store
        self.quotes: Dict[str, Quote] = dict(quotes or {})
        self.privacy = False
        self._placed = False
        self._missing_names: set = set()

        # 标题栏右侧按钮
        self.title_extra.addStretch(1)
        self.btn_export = LinkButton(self, "download", "导出 CSV", "把全部流水导出成 Excel 能直接打开的表格")
        self.btn_undo = LinkButton(self, "undo", "撤销最近一笔")
        for b in (self.btn_export, self.btn_undo):
            self.title_extra.addWidget(b)
        self.title_extra.addSpacing(2)
        self.btn_export.clicked.connect(self.export_csv)
        self.btn_undo.clicked.connect(self.undo_last)

        # 主体
        self.body.setContentsMargins(0, 2, 0, 12)
        self.body.setSpacing(6)
        self.flow = FlowList(self)
        self.flow.edit_requested.connect(self.edit_entry)
        self.flow.delete_requested.connect(self.delete_entry)
        self.body.addWidget(self.flow, 1)
        self.status = StatusBar(self)
        self.body.addWidget(self.status)

        self.grip = _Grip(self)
        self.setMinimumSize(760 + SHADOW_SIDE * 2, 470 + SHADOW_TOP + SHADOW_BOTTOM)
        self.resize(CARD_W + SHADOW_SIDE * 2, CARD_H + SHADOW_TOP + SHADOW_BOTTOM)

        self.refresh()

    # ------------------------------------------------------------ 对外接口

    def refresh(self) -> None:
        """重新读一遍 Store（账本、隐私模式）并刷新列表。"""
        self.privacy = bool(self.store.config.settings.privacy_mode)
        self.flow.set_rows(self._flow_rows(), self.pal.stealth)
        self._update_buttons()
        self._update_status_left()

    def set_quotes(self, quotes: Dict[str, Quote]) -> None:
        """行情更新：流水本身不看行情，只是有的股票名称要从行情里取，等到了再补上。"""
        self.quotes = dict(quotes or {})
        if self._missing_names and any(c in self.quotes for c in self._missing_names):
            self.flow.set_rows(self._flow_rows(), self.pal.stealth)

    def set_tab(self, key: str) -> None:
        """兼容旧接口：以前有盈亏日历、个股战绩几页，现在不管传什么都显示流水。"""
        self._update_status_left()

    def current_tab(self) -> str:
        return "flow"

    def set_palette(self, palette: Palette) -> None:
        """换主题（可选）：自绘控件都从 self.pal 取色，换掉后整体重画。"""
        self.pal = palette
        self.setStyleSheet(form_qss(palette))
        self.title_label.setStyleSheet(f"color: {palette.t1};")
        self.btn_close.set_palette(palette)
        self.refresh()
        for w in self.findChildren(QWidget):
            w.update()
        self.update()

    # ------------------------------------------------------------ 数据整理

    def _name(self, code: str, fallback: str = "") -> str:
        name = resolve_name(self.store, self.quotes, code, fallback)
        if name == code6(code):
            self._missing_names.add(code)
        return name

    def _flow_rows(self) -> List[FlowRow]:
        st = self.store.state
        year = (st.today or get_today_str())[:4]
        self._missing_names = set()
        return [self._flow_row(e, st.effects.get(e.id), year) for e in reversed(self.store.ledger.ordered())]

    def _flow_row(self, e: Entry, eff: Optional[Effect], year: str) -> FlowRow:
        kind = e.kind
        t = e.time[5:16] if e.time[:4] == year else e.time[:10]
        row = FlowRow(id=e.id, kind=kind, time=t, tag=KIND_LABELS.get(kind, kind))
        mask = lambda s: fmt.mask(s, self.privacy)  # noqa: E731
        tips: List[str] = []
        if e.code:
            name = self._name(e.code, e.name)
            row.name = stealth_label(e.code) if self.pal.stealth else name
            row.code = "" if self.pal.stealth else code6(e.code)
            row.note = e.note
        else:
            default = {
                DEPOSIT: "银证转入",
                WITHDRAW: "转出到银行",
                DIVIDEND: "现金分红",
                CASH_SET: f"现金设为 {mask(fmt.money(e.amount))}",
                PRINCIPAL_SET: f"本金设为 {mask(fmt.money(e.amount))}",
                CARRY: f"旧版带来的当日已清仓盈亏 {mask(fmt.signed_money(e.amount))}",
            }.get(kind, KIND_LABELS.get(kind, ""))
            if kind in (DEPOSIT, WITHDRAW, DIVIDEND) and e.note:
                row.name = e.note
            else:
                row.name, row.note = default, e.note
        if kind in TRADE_KINDS:
            row.price = price_text(e.price, e.code)
            row.shares = mask(fmt.shares_text(e.shares))
            row.gross = mask(fmt.money(e.gross))
            row.fee = f"{e.fee:.2f}"
            row.revised = e.revised
            if e.revised and e.fee_auto is not None:
                tips.append(f"费用改过：记账时估算 {e.fee_auto:.2f}，改成了 {e.fee:.2f}")
        elif kind in POS_KINDS:
            row.price = f"{e.price:.3f}"
            row.shares = mask(fmt.shares_text(e.shares))
            tips.append("录入持仓：价格一栏是成本价，不动现金" if kind == OPEN else "直接改持仓：股数和成本改成这一行的数，不动现金")
        if eff is not None and not eff.error and kind not in (OPEN, POS_SET, PRINCIPAL_SET, CARRY):
            row.cash = mask(fmt.signed_money(eff.cash_delta))
        if kind == CASH_SET and eff is not None:
            tips.append(f"对账：现金从 {mask(fmt.money(e.amount - eff.cash_delta))} 改成 {mask(fmt.money(e.amount))}")
        if eff is not None and eff.error:
            row.error = eff.error
            tips.insert(0, f"这笔没有生效：{eff.error}。点右边的笔改一下就好")
        if e.note:
            tips.append(f"备注：{e.note}")
        if e.time:
            tips.append(f"时间：{e.time[:16]}")
        row.tip = "\n".join(tips)
        return row

    def _update_buttons(self) -> None:
        last = self.store.last_entry()
        self.btn_undo.setEnabled(last is not None)
        if last is None:
            self.btn_undo.setToolTip("还没有可以撤销的流水")
        else:
            self.btn_undo.setToolTip(f"撤销最近录入的一笔：{self._describe(last)}")

    def _update_status_left(self) -> None:
        n = len(self.store.ledger.entries)
        errs = len(self.store.state.errors())
        text = f"共 {n} 笔流水 · 双击一行可以修改" if n else "记一笔以后，这里能改价格、数量、费用和时间"
        if errs:
            text += f" · {errs} 笔没有生效，鼠标移上去看原因"
        self.status.set_left(text)

    def _entry_card(self, e: Entry) -> Tuple[str, str, str, str]:
        """确认框里那张小卡片：(类型, 标题, 代码和数量, 时间)。"""
        mask = lambda s: fmt.mask(s, self.privacy)  # noqa: E731
        if e.code:
            title = stealth_label(e.code) if self.pal.stealth else self._name(e.code, e.name)
            code = "" if self.pal.stealth else code6(e.code)
        else:
            title, code = EntryDialog._header_title(e), ""
        if e.kind in TRADE_KINDS or e.kind in POS_KINDS:
            extra = f"{mask(fmt.shares_text(e.shares))} 股"
        elif e.kind == CARRY:
            extra = mask(fmt.signed_money(e.amount))
        else:
            extra = mask(fmt.money(e.amount))
        return e.kind, title, f"{code} · {extra}" if code else extra, e.time[:16]

    def _describe(self, e: Entry) -> str:
        label = KIND_LABELS.get(e.kind, e.kind)
        when = e.time[5:16]
        if e.kind in TRADE_KINDS or e.kind in POS_KINDS:
            return f"{when} {label} {self._name(e.code, e.name)} {fmt.shares_text(e.shares)} 股"
        if e.kind == DIVIDEND and e.code:
            return f"{when} {self._name(e.code, e.name)} 分红 {fmt.money(e.amount)}"
        return f"{when} {label} {fmt.money(e.amount)}"

    # ------------------------------------------------------------ 操作

    def _after_change(self, message: str) -> None:
        self.refresh()
        self.changed.emit()
        if message:
            self.status.show_status(message)
            self.notify.emit(message)

    def _fail(self, message: str) -> None:
        self.status.show_status(message, warn=True, ms=9000)

    def edit_entry(self, entry_id: str) -> None:
        dlg = EntryDialog(self.store, self.pal, entry_id, self)
        try:
            if dlg.exec():
                self._after_change(dlg.message)
        finally:
            dlg.deleteLater()

    def delete_entry(self, entry_id: str) -> None:
        e = self.store.ledger.get(entry_id)
        if e is None:
            self.refresh()
            return
        dlg = ConfirmDialog(self.pal, "删除这笔流水", "删掉以后，持仓和成本会按剩下的流水重新算。", "删除", True, self, entry=self._entry_card(e))
        try:
            if not dlg.exec():
                return
        finally:
            dlg.deleteLater()
        try:
            self.store.delete_entry(entry_id)
        except (ValueError, OSError) as exc:
            self._fail(f"没删：{err_text(exc)}")
            return
        self._after_change("已删除这笔流水")

    def undo_last(self) -> None:
        last = self.store.last_entry()
        if last is None:
            return
        dlg = ConfirmDialog(self.pal, "撤销最近一笔", "这是最近录入的一笔。撤销后，持仓和成本会自动重算。", "撤销", True, self, entry=self._entry_card(last))
        try:
            if not dlg.exec():
                return
        finally:
            dlg.deleteLater()
        try:
            self.store.undo_last()
        except (ValueError, OSError) as exc:
            self._fail(f"撤销不了：{err_text(exc)}")
            return
        self._after_change("已撤销最近一笔")

    def export_csv(self) -> None:
        stamp = get_today_str()
        base = Path.home() / "Documents"
        if not base.exists():
            base = Path.home()
        default = base / f"StockFloater流水_{stamp}.csv"
        path, _f = QFileDialog.getSaveFileName(self, "导出流水", str(default), "CSV 表格 (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        try:
            n = self.store.export_ledger(Path(path))
        except OSError:
            self._fail("导出失败：文件可能正被 Excel 打开，关掉再试一次")
            return
        msg = f"已导出 {n} 笔流水：{Path(path).name}"
        self.status.show_status(msg)
        self.notify.emit(msg)

    # ------------------------------------------------------------ 窗口

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        if not self._placed:
            self._placed = True
            screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            if screen is not None and self.parent() is None:
                g = screen.availableGeometry()
                self.move(g.center().x() - self.width() // 2, max(g.top(), g.center().y() - self.height() // 2))

    def resizeEvent(self, e) -> None:  # type: ignore[override]
        super().resizeEvent(e)
        card = self.card.geometry()
        self.grip.move(card.right() - 17, card.bottom() - 17)
        self.grip.raise_()


# ====================================================================== 修改一笔流水


class EntryHeader(QWidget):
    """修改弹窗顶上那块：类型标签 + 证券（或说明）+ 原来的时间。"""

    def __init__(self, owner: CardDialog, kind: str, title: str, code: str, when: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.owner = owner
        self.kind, self.title, self.code, self.when = kind, title, code, when
        self.setFixedHeight(44)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.owner.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(qc(pal.bg2))
        p.drawRoundedRect(r, 11, 11)
        cy = r.center().y()
        bg, fg = tag_colors(self.kind, pal)
        x = 12 + paint_tag(p, 12, cy, KIND_LABELS.get(self.kind, self.kind), bg, fg) + 10
        wf, wn = ui_font(11.5), num_font(11.5, QFont.Normal)
        when_runs = mixed(f"记于 {self.when}", wn, wf, pal.t3)
        ww = runs_width(when_runs)
        tf = ui_font(13.5, QFont.DemiBold)
        base = baseline_in(r, tf)
        avail = r.right() - 12 - ww - 10 - x
        cf, cu = num_font(12, QFont.Normal), ui_font(11.5)
        code_runs = mixed(self.code, cf, cu, pal.t3) if self.code else []
        cw = runs_width(code_runs) + 6 if code_runs else 0
        x = draw_runs(p, x, base, [(elide(self.title, tf, max(40, avail - cw)), tf, pal.t1)])
        if code_runs:
            draw_runs(p, x + 6, base, code_runs)
        draw_runs_right(p, r.right() - 12, base, when_runs)
        p.end()


class EntryDialog(FormDialog):
    """修改一笔流水（模态）。字段随类型变：买卖改时间 / 价格 / 数量 / 费用；资金类改时间 / 金额；期初和调整改股数 / 成本价。"""

    def __init__(self, store: "Store", palette: Palette, entry_id: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(palette, "修改流水", parent, width=380)
        self.store = store
        self.entry_id = entry_id
        self.message = ""
        self.deleted = False
        e = store.ledger.get(entry_id)
        self.entry: Optional[Entry] = copy.copy(e) if e is not None else None
        if self.entry is None:
            lab = QLabel("这笔流水已经不在了，可能刚被删掉或撤销。")
            lab.setObjectName("hintOk")
            self.body.addWidget(lab)
            row, cancel, ok = footer_buttons("知道了")
            cancel.hide()
            ok.clicked.connect(self.reject)
            self.body.addLayout(row)
            return

        e = self.entry
        self.kind = e.kind
        self.is_trade = e.kind in TRADE_KINDS
        self.is_pos = e.kind in POS_KINDS
        self.side = "buy" if e.kind == BUY else "sell"
        self.name = resolve_name(store, {}, e.code, e.name) if e.code else ""
        if palette.stealth and e.code:
            self.name = stealth_label(e.code)
        title = self._header_title(e)
        show_code = code6(e.code) if e.code and not palette.stealth else ""
        if palette.stealth and e.code:
            title = stealth_label(e.code)
        self.body.addWidget(EntryHeader(self, e.kind, title, show_code, e.time[:16]))

        self.ed_time = TimeEdit(self, e.time)
        self.ed_price: Optional[SuffixEdit] = None
        self.ed_shares: Optional[SuffixEdit] = None
        self.ed_fee: Optional[SuffixEdit] = None
        self.ed_amount: Optional[SuffixEdit] = None
        self.chk_cal: Optional[CheckLine] = None
        self.lb_fee = hint_label()
        self.lb_cal = hint_label()

        self.body.addLayout(field_block("时间", self.ed_time))
        if self.is_trade:
            self.ed_price = SuffixEdit(self, "元")
            self.ed_price.setText(price_text(e.price, e.code))
            self.ed_shares = SuffixEdit(self, "股")
            self.ed_shares.setText(fmt.shares_text(e.shares))
            self.ed_fee = SuffixEdit(self)
            self.ed_fee.setText(f"{e.fee:.2f}")
            self.body.addLayout(field_block("价格", self.ed_price))
            self.body.addLayout(field_block("数量", self.ed_shares))
            self.body.addLayout(field_block("费用", self.ed_fee, self.lb_fee))
            self.chk_cal = CheckLine(self, "用这笔的实际费用校准费率")
            cal_box = QVBoxLayout()
            cal_box.setSpacing(3)
            cal_row = QHBoxLayout()
            cal_row.setContentsMargins(LABEL_W + 10, 0, 0, 0)
            cal_row.addWidget(self.chk_cal)
            cal_row.addStretch(1)
            cal_box.addLayout(cal_row)
            cal_box.addWidget(self.lb_cal)
            self.body.addLayout(cal_box)
        elif self.is_pos:
            self.ed_shares = SuffixEdit(self, "股")
            self.ed_shares.setText(fmt.shares_text(e.shares))
            self.ed_price = SuffixEdit(self, "元")
            self.ed_price.setText(input_number(e.price, 4))
            self.body.addLayout(field_block("股数", self.ed_shares))
            self.body.addLayout(field_block("成本价", self.ed_price, hint_label("摊薄成本，和券商 App 上的“成本价”一致就行")))
        else:
            self.ed_amount = SuffixEdit(self, "元")
            self.ed_amount.setText(input_number(e.amount, 2))
            label = {CASH_SET: "现金", PRINCIPAL_SET: "本金"}.get(e.kind, "金额")
            hint = {
                CASH_SET: "对账那一刻券商 App 上的可用资金",
                PRINCIPAL_SET: "以前设的本金，改了不影响持仓",
                DIVIDEND: "到账的现金分红（税后）",
                CARRY: "可以是负数",
            }.get(e.kind, "")
            self.body.addLayout(field_block(label, self.ed_amount, *([hint_label(hint)] if hint else [])))
        self.ed_note = SuffixEdit(self, text_font=True)
        self.ed_note.setText(e.note)
        self.ed_note.setPlaceholderText("可以不填")
        self.body.addLayout(field_block("备注", self.ed_note))

        self.note = note_label(self)
        self.body.addWidget(self.note)
        self.sum = SumBox(self)
        self.body.addWidget(self.sum)
        self.lb_warn = hint_label(name="hintWarn", indent=False)
        self.lb_warn.hide()
        self.body.addWidget(self.lb_warn)

        # 底部：删除 + 取消 / 保存；点删除后换成确认条
        self.footer = QStackedWidget()
        normal = QWidget()
        nl = QHBoxLayout(normal)
        nl.setContentsMargins(0, 4, 0, 0)
        nl.setSpacing(8)
        self.btn_delete = QPushButton(" 删除这笔")
        self.btn_delete.setObjectName("danger")
        self.btn_delete.setIcon(make_icon("trash", palette.up, 15))
        self.btn_delete.setCursor(Qt.PointingHandCursor)
        self.btn_delete.setFixedHeight(36)
        self.btn_cancel = QPushButton("取消")
        self.btn_save = QPushButton("保存修改")
        self.btn_save.setObjectName("primary")
        for b in (self.btn_cancel, self.btn_save):
            b.setFixedSize(96 if b is self.btn_cancel else 124, 36)
            b.setCursor(Qt.PointingHandCursor)
        self.btn_save.setDefault(True)
        nl.addWidget(self.btn_delete)
        nl.addStretch(1)
        nl.addWidget(self.btn_cancel)
        nl.addWidget(self.btn_save)
        confirm = QWidget()
        cl = QHBoxLayout(confirm)
        cl.setContentsMargins(0, 4, 0, 0)
        cl.setSpacing(8)
        lab = QLabel("删掉后按剩下的流水重算")
        lab.setObjectName("hintWarn")
        lab.setWordWrap(True)
        self.btn_keep = QPushButton("再想想")
        self.btn_kill = QPushButton("确定删除")
        self.btn_kill.setObjectName("buy")
        for b in (self.btn_keep, self.btn_kill):
            b.setFixedHeight(36)
            b.setCursor(Qt.PointingHandCursor)
        cl.addWidget(lab, 1)
        cl.addWidget(self.btn_keep)
        cl.addWidget(self.btn_kill)
        self.footer.addWidget(normal)
        self.footer.addWidget(confirm)
        self.footer.setFixedHeight(42)
        self.body.addWidget(self.footer)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save.clicked.connect(self._save)
        self.btn_delete.clicked.connect(lambda: self.footer.setCurrentIndex(1))
        self.btn_keep.clicked.connect(lambda: self.footer.setCurrentIndex(0))
        self.btn_kill.clicked.connect(self._delete)
        if self.kind == OPEN:
            self.btn_delete.setToolTip("删掉这笔期初，这只股票就当没录入过（后面的卖出可能会对不上）")

        for ed in (self.ed_price, self.ed_shares, self.ed_fee, self.ed_amount, self.ed_note):
            if ed is not None:
                ed.textChanged.connect(self._update)
        self.ed_time.dateTimeChanged.connect(self._update)
        if self.chk_cal is not None:
            self.chk_cal.toggled.connect(self._update)
        self._update()

    # ------------------------------------------------------------ 字段

    @staticmethod
    def _header_title(e: Entry) -> str:
        if e.code:
            return e.name or code6(e.code)
        return {
            DEPOSIT: "转入资金",
            WITHDRAW: "转出资金",
            DIVIDEND: "现金分红",
            CASH_SET: "按券商余额对账",
            PRINCIPAL_SET: "设置本金",
            CARRY: "旧版结转的盈亏",
        }.get(e.kind, KIND_LABELS.get(e.kind, ""))

    def _num(self, ed: Optional[SuffixEdit], label: str, minimum: Optional[float] = 0.0, strict: bool = True) -> Tuple[Optional[float], str]:
        if ed is None:
            return None, ""
        v = parse_number(ed.text())
        if v is None:
            return None, f"{label}要填数字"
        if minimum is not None and (v <= minimum if strict else v < minimum):
            return None, f"{label}要大于 0" if strict else f"{label}不能是负数"
        return v, ""

    def _collect(self) -> Tuple[Dict[str, object], str]:
        """读输入框，返回（改动了的字段, 错误）。"""
        e = self.entry
        assert e is not None
        fields: Dict[str, object] = {}
        if self.ed_time.changed():
            fields["time"] = self.ed_time.minute_text() + ":00"
        if self.is_trade:
            price, err = self._num(self.ed_price, "价格")
            if err:
                return fields, err
            shares, err = self._num(self.ed_shares, "数量")
            if err:
                return fields, err
            fee, err = self._num(self.ed_fee, "费用", 0.0, strict=False)
            if err:
                return fields, err
            assert price is not None and shares is not None and fee is not None
            if abs(price - e.price) > 1e-9:
                fields["price"] = price
            if abs(shares - e.shares) > 1e-9:
                fields["shares"] = shares
            if abs(fee - e.fee) > 1e-6:
                fields["fee"] = round(fee, 2)
        elif self.is_pos:
            shares, err = self._num(self.ed_shares, "股数", 0.0, strict=(e.kind == OPEN))
            if err:
                return fields, err
            price, err = self._num(self.ed_price, "成本价", None)
            if err:
                return fields, err
            assert price is not None and shares is not None
            if abs(price - e.price) > 1e-9:
                fields["price"] = price
            if abs(shares - e.shares) > 1e-9:
                fields["shares"] = shares
        else:
            if e.kind == CARRY:
                amount, err = self._num(self.ed_amount, "金额", None)
            elif e.kind in (CASH_SET, PRINCIPAL_SET):
                amount, err = self._num(self.ed_amount, "金额", 0.0, strict=False)
            else:
                amount, err = self._num(self.ed_amount, "金额")
            if err:
                return fields, err
            assert amount is not None
            if abs(amount - e.amount) > 1e-6:
                fields["amount"] = round(amount, 2)
        note = self.ed_note.text().strip()
        if note != e.note:
            fields["note"] = note
        return fields, ""

    def _simulate(self, fields: Dict[str, object]) -> Tuple[AccountState, str]:
        """不落账，按改动后的流水重放一遍，看结果和会不会出问题。"""
        entries = [copy.copy(x) for x in self.store.ledger.entries]
        for x in entries:
            if x.id == self.entry_id:
                for k, v in fields.items():
                    setattr(x, k, v)
                if x.flows and ({"price", "shares"} & set(fields)):
                    x.flows = None
        st = replay(entries, self.store.config.aliases)
        had = set(self.store.state.errors())
        new = [eid for eid in st.errors() if eid not in had]
        if not new:
            return st, ""
        if self.entry_id in new:
            return st, st.effects[self.entry_id].error
        other = next((x for x in entries if x.id == new[0]), None)
        who = f"{other.time[5:16]} 那笔{other.name or ''}" if other is not None else "后面有一笔"
        return st, f"这样改之后，{who}流水会出问题：{st.effects[new[0]].error}"

    def _values(self) -> Tuple[float, float, float]:
        e = self.entry
        assert e is not None
        price = parse_number(self.ed_price.text()) if self.ed_price else None
        shares = parse_number(self.ed_shares.text()) if self.ed_shares else None
        fee = parse_number(self.ed_fee.text()) if self.ed_fee else None
        return (price if price is not None else e.price, shares if shares is not None else e.shares, fee if fee is not None else e.fee)

    # ------------------------------------------------------------ 实时说明

    def _change_text(self, fields: Dict[str, object]) -> str:
        e = self.entry
        assert e is not None
        parts: List[str] = []
        if "time" in fields:
            parts.append(f"时间 {e.time[5:16]} → {str(fields['time'])[5:16]}")
        if "price" in fields:
            label = "成本价" if self.is_pos else "价格"
            parts.append(f"{label} {price_text(e.price, e.code)} → {price_text(float(fields['price']), e.code)}")  # type: ignore[arg-type]
        if "shares" in fields:
            parts.append(f"{'股数' if self.is_pos else '数量'} {fmt.shares_text(e.shares)} → {fmt.shares_text(float(fields['shares']))}")  # type: ignore[arg-type]
        if "fee" in fields:
            new_fee = float(fields["fee"])  # type: ignore[arg-type]
            if len(fields) == 1 and e.fee_auto is not None and abs(e.fee - e.fee_auto) < 0.005:
                return f"正在修改这笔的费用：系统估算 {e.fee_auto:.2f}，按交割单改成 {new_fee:.2f}。"
            parts.append(f"费用 {e.fee:.2f} → {new_fee:.2f}")
        if "amount" in fields:
            parts.append(f"金额 {fmt.money(e.amount)} → {fmt.money(float(fields['amount']))}")  # type: ignore[arg-type]
        if "note" in fields:
            parts.append("备注")
        return f"正在修改：{'，'.join(parts)}。" if parts else ""

    def _effect_text(self) -> str:
        e = self.entry
        assert e is not None
        name = self.name
        if self.is_trade or self.is_pos:
            return f"保存后，{name}的持仓和成本会自动重算。"
        return {
            DIVIDEND: "这是以前记的一笔现金分红，不影响持仓。",
            DEPOSIT: "这是以前记的一笔资金转入，不影响持仓。",
            WITHDRAW: "这是以前记的一笔资金转出，不影响持仓。",
            CASH_SET: "这是以前的一笔现金对账，不影响持仓。",
            PRINCIPAL_SET: "这是以前设的本金，不影响持仓。",
            CARRY: "这是旧版本带过来的当日已清仓盈亏，不影响持仓。",
        }.get(e.kind, "保存后会自动重算。")

    def _update(self) -> None:
        e = self.entry
        assert e is not None
        fields, err = self._collect()
        change = self._change_text(fields)
        effect = self._effect_text()
        self.note.setText(f"{change}{effect}" if change else f"改哪一项都行。{effect}")

        if self.is_trade and self.ed_fee is not None and self.chk_cal is not None:
            price, shares, fee = self._values()
            rates = self.store.config.settings.fee_rates
            try:
                est, detail = estimate_trade_fee(e.code, self.side, price, shares, rates)
            except ValueError:
                est, detail = 0.0, ""
            differs = est > 0 and abs(est - fee) > 0.004
            fee_edit = self.ed_fee
            self.ed_fee.set_suffix(f"填入估算 {est:.2f}" if differs else "元", (lambda v=est: fee_edit.setText(f"{v:.2f}")) if differs else None)
            hint = f"估算：{detail}" if detail else ""
            if e.fee_auto is not None and abs(e.fee_auto - est) > 0.004:
                hint += f"（记账时估的是 {e.fee_auto:.2f}）"
            self.lb_fee.setText(hint)
            self.lb_fee.setVisible(bool(hint))
            can_cal = fee > 0 and differs
            self.chk_cal.setEnabled(can_cal)
            if not can_cal and self.chk_cal.isChecked():
                self.chk_cal.blockSignals(True)
                self.chk_cal.setChecked(False)
                self.chk_cal.blockSignals(False)
            if not can_cal:
                self.lb_cal.setText("费用和按费率算的一样，不用校准")
                self.lb_cal.setObjectName("hint")
            elif self.chk_cal.isChecked():
                res = calibrate_fee_rates(rates, e.code, self.side, price, shares, fee)
                self.lb_cal.setText(f"保存时费率会改成：{res[1]}" if res else "这笔推不出新的费率（可能含别的费用），保存时不改费率")
                self.lb_cal.setObjectName("hintOk" if res else "hint")
            else:
                self.lb_cal.setText("勾上后，以后记账按这笔的实际费用来估算")
                self.lb_cal.setObjectName("hint")
            self.lb_cal.style().unpolish(self.lb_cal)
            self.lb_cal.style().polish(self.lb_cal)

        if err:
            self._warn(err)
            self.sum.set_rows([])
            self.btn_save.setEnabled(False)
        else:
            st, problem = self._simulate(fields)
            self._warn(problem)
            self.btn_save.setEnabled(not problem)
            self.sum.set_rows([] if problem else self._preview_rows(st))
        self.fit()

    def _preview_rows(self, st: AccountState) -> List[Tuple[str, str, Optional[str]]]:
        e = self.entry
        assert e is not None
        pal = self.pal
        cur = self.store.state
        eff = st.effects.get(self.entry_id)
        rows: List[Tuple[str, str, Optional[str]]] = []
        if eff is None:
            return rows
        if self.is_trade:
            price, shares, _fee = self._values()
            rows.append(("成交金额", fmt.money(price * shares), None))
            rows.append(("这笔现金变动", fmt.signed_money(eff.cash_delta), None))
            if e.kind == SELL and eff.realized is not None:
                rows.append(("这笔实现盈亏", fmt.signed_money(eff.realized), pnl_color(eff.realized, pal)))
        elif not self.is_pos and e.kind not in (PRINCIPAL_SET, CARRY):
            rows.append(("这笔现金变动", fmt.signed_money(eff.cash_delta), None))
        if self.is_trade or self.is_pos:
            before, after = cur.holding(e.code), st.holding(e.code)
            sb, sa = (before.shares if before else 0.0), (after.shares if after else 0.0)
            cb, ca = (before.cost if before else 0.0), (after.cost if after else 0.0)
            rows.append(("现在持仓", arrow(sb, sa, lambda v: f"{fmt.shares_text(v)} 股", 1e-6), None))
            if sa > 0 or sb > 0:
                rows.append(("现在成本价", arrow(cb, ca, lambda v: f"{v:.3f}", 0.0005), None))
        return rows

    def _warn(self, text: str) -> None:
        self.lb_warn.setText(text)
        self.lb_warn.setVisible(bool(text))
        self.fit()  # 提示多一行少一行，窗口高度跟着变

    # ------------------------------------------------------------ 保存 / 删除

    def _save(self) -> None:
        e = self.entry
        assert e is not None
        fields, err = self._collect()
        if err:
            self._warn(err)
            return
        calibrate = bool(self.is_trade and self.chk_cal is not None and self.chk_cal.isEnabled() and self.chk_cal.isChecked())
        if not fields and not calibrate:
            self.message = "没有改动"
            self.accept()
            return
        try:
            if fields:
                self.store.update_entry(self.entry_id, **fields)
        except (ValueError, OSError) as exc:
            self._warn(err_text(exc))
            return
        msgs: List[str] = ["已保存修改"] if fields else []
        if calibrate:
            price, shares, fee = self._values()
            settings = self.store.config.settings
            res = calibrate_fee_rates(settings.fee_rates, e.code, self.side, price, shares, fee)
            if res is not None:
                settings.fee_rates = res[0]
                try:
                    self.store.save_config()
                    msgs.append(f"费率已校准：{res[1]}")
                except OSError:
                    msgs.append("费率没存上（设置文件写不进去）")
            else:
                msgs.append("费率不用改")
        self.message = "，".join(msgs)
        self.accept()

    def _delete(self) -> None:
        try:
            self.store.delete_entry(self.entry_id)
        except (ValueError, OSError) as exc:
            self.footer.setCurrentIndex(0)
            self._warn(f"没删：{err_text(exc)}")
            return
        self.deleted = True
        self.message = "已删除这笔流水"
        self.accept()
