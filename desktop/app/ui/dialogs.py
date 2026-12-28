"""弹窗：记一笔、录入 / 修改持仓、预警、加自选、设置。

全部是带投影的无边框卡片弹窗（base.CardDialog），排版和尺寸照效果图 design/mockup.html 的
“③ 记一笔”（.win / .seg2 / .f / .in / .hint / .chips / .sum / .ft）。弹窗只改 Store 里的数据，
不注册老板键、不改开机自启；这些由控制器（app.ui.floater）在弹窗关掉后处理。
"""

from __future__ import annotations

import copy
import math
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, QSize, QStringListModel, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QDoubleValidator, QFont, QFontMetricsF, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFrame,
    QGridLayout,
    QScrollArea,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from core.market_view import price_digits
from app import paths
from app.alerts import rules_now
from app.hotkey import parse_hotkey
from app.portfolio import ORB_STYLES, AppConfig, FeeRates, PriceAlert, detect_security_type, estimate_trade_fee
from app.quote_service import AVAILABLE_INDICES, BEIJING_TZ, Quote, SearchHit, fetch_quotes, normalize_a_share_code, search_securities
from app.store import Store
from app.ui import fmt
from app.ui.base import CardDialog, IconButton, SegBar
from app.ui.orb import OrbState, paint_orb
from app.ui.theme import NUM_FONT_CSS, THEMES, UI_FONT_CSS, Palette, draw_icon, form_qss, get_palette, num_font, pnl_color, qc, ui_font

__all__ = [
    "LOOKUP_FETCHER",
    "QuoteLookup",
    "TradeDialog",
    "HoldingDialog",
    "AlertDialog",
    "WatchDialog",
    "SettingsDialog",
]

# 冒烟脚本 / 测试可以把它换成假的行情函数（签名同 fetch_quotes：codes -> (dict, err)），就不会联网。
LOOKUP_FETCHER: Optional[Callable] = None
# 同上，换掉按名称 / 拼音搜索股票的函数（签名同 search_securities：keyword -> [SearchHit]）。
SEARCH_FETCHER: Optional[Callable] = None

CARD_W = 372
PADX = 16  # 卡片左右内边距
RING = 3  # 输入框获得焦点时外圈光晕的宽度；输入框控件四周各多留这么多
LABEL_W = 40  # 左侧字段名（股票 / 价格 / 数量 / 费用）
GAP = 10
FIELD_H = 36
INDENT = PADX + LABEL_W + GAP  # 66：输入框、提示、快捷按钮的左边缘
ARROW = " → "


# ====================================================================== 小工具


def _num(text: str) -> Optional[float]:
    t = (text or "").strip().replace(",", "").replace("，", "")
    if not t:
        return None
    try:
        v = float(t)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _repolish(w: QWidget) -> None:
    st = w.style()
    st.unpolish(w)
    st.polish(w)
    w.update()


def _span(text: str, px: int = 12) -> str:
    """富文本里的一段数字，用数字字体。"""
    return f'<span style="font-family:Bahnschrift; font-size:{px}px">{text}</span>'


def _cost(v: float) -> str:
    return f"{v:.3f}"


def _disp_name(pal: Palette, code: str, name: str) -> str:
    """素色隐蔽主题下不显示股票名，只显示 #代码后四位（和面板一致）。"""
    if pal.stealth and code:
        return f"#{code[-4:]}"
    return name or (code[2:] if code else "")


def _lot(code: str) -> int:
    try:
        return 10 if detect_security_type(code) in ("sh_bond", "sz_bond") else 100
    except ValueError:
        return 100


def _max_buy(budget: float, price: float, code: str, rates: FeeRates, lot: int) -> int:
    """budget 元（含费用）最多能买多少股，按整手。"""
    if budget <= 0 or price <= 0:
        return 0
    n = int(budget // (price * lot)) * lot
    while n > 0:
        fee, _ = estimate_trade_fee(code, "buy", price, n, rates)
        if n * price + fee <= budget + 1e-6:
            return n
        n -= lot
    return 0


def _sell_part(held: float, frac: float, lot: int) -> float:
    if frac >= 1.0:
        return held
    n = math.floor(held * frac / lot) * lot
    if n <= 0:
        n = lot if held >= lot else held
    return float(min(n, held))


def _fee_breakdown(detail: str) -> str:
    """“佣金 1.22 + 过户 0.14 = 1.36元” -> “佣金 1.22 + 过户费 0.14”。"""
    d = detail.split(" = ")[0].replace("过户 ", "过户费 ").replace("元", "")
    i = d.find("佣金")
    return (d[i:] if i > 0 else d).strip()


def _stock_items(store: Store, quotes: Dict[str, Quote]) -> List[Tuple[str, str]]:
    """下拉列表：先持仓，后自选。"""
    out: List[Tuple[str, str]] = []
    seen = set()
    for code in [h.code for h in store.holdings] + list(store.config.watchlist):
        if code in seen:
            continue
        seen.add(code)
        q = quotes.get(code)
        name = store.config.aliases.get(code) or store.state.names.get(code) or (q.name if q else "")
        out.append((code, name))
    return out


def _known_name(store: Store, quotes: Dict[str, Quote], code: str) -> str:
    if not code:
        return ""
    q = quotes.get(code)
    return store.config.aliases.get(code) or store.state.names.get(code) or (q.name if q else "")


def _extra_qss(p: Palette) -> str:
    """在 theme.form_qss 之上补的样式：输入框外壳里的“光秃”编辑框、小字、摘要块、大按钮。"""
    return f"""
    QWidget#fieldbox QLineEdit, QWidget#fieldbox QComboBox {{
        background: transparent; border: none; border-radius: 0; padding: 0; margin: 0; min-height: 0;
        font-family: {NUM_FONT_CSS}; font-size: 15px; color: {p.t1}; placeholder-text-color: {p.t3};
    }}
    QWidget#fieldbox QLineEdit:focus, QWidget#fieldbox QComboBox:focus {{ border: none; }}
    QWidget#fieldbox QLineEdit#text {{ font-family: {UI_FONT_CSS}; font-size: 13.5px; }}
    QWidget#fieldbox QLineEdit#small, QWidget#fieldbox QComboBox#small {{ font-size: 13.5px; }}
    QWidget#fieldbox QLineEdit#smallText, QWidget#fieldbox QComboBox#smallText {{ font-family: {UI_FONT_CSS}; font-size: 12.5px; }}
    QWidget#fieldbox QComboBox::drop-down {{ width: 0; border: none; }}
    QLabel#em {{ font-size: 11.5px; color: {p.t3}; }}
    QLabel#unit {{ font-size: 12px; color: {p.t3}; }}
    QLabel#stockName {{ font-size: 13.5px; font-weight: 600; color: {p.t1}; }}
    QLabel#stockCode {{ font-family: {NUM_FONT_CSS}; font-size: 12px; color: {p.t3}; }}
    QLabel#sumk {{ font-size: 12px; color: {p.t2}; }}
    QLabel#sumv {{ font-family: {NUM_FONT_CSS}; font-size: 13px; font-weight: 500; color: {p.t1}; }}
    QLabel#cellLabel {{ font-size: 12px; color: {p.t2}; }}
    QLabel#numValue {{ font-family: {NUM_FONT_CSS}; font-size: 12.5px; color: {p.t2}; }}
    QPushButton#link, QPushButton#danger {{ font-size: 12px; }}
    QPushButton#link:disabled, QPushButton#danger:disabled {{ background: transparent; color: {p.t3}; }}
    QPushButton[big="true"] {{ min-height: 36px; border-radius: 10px; font-size: 13.5px; }}
    QPushButton#dangerFill {{ background-color: {p.pill_up}; color: {p.pill_up_text}; }}
    QPushButton#dangerFill:hover {{ border: 1px solid {p.line2}; }}
    QPushButton#chip:disabled {{ background-color: {p.bg2}; border: 1px solid {p.line}; color: {p.t3}; }}
    QFrame#confirm {{ background-color: {p.up_soft}; border-radius: 11px; }}
    QFrame#confirm QLabel {{ color: {p.t1}; font-size: 12px; }}
    """


def _link(text: str, danger: bool = False, tip: str = "") -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("danger" if danger else "link")
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.NoFocus)
    b.setAutoDefault(False)
    if tip:
        b.setToolTip(tip)
    return b


def _label(text: str = "", name: str = "hint", wrap: bool = False, rich: bool = False) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName(name)
    if wrap:
        lbl.setWordWrap(True)
    if rich:
        lbl.setTextFormat(Qt.RichText)
    return lbl


def _set_hint(lbl: QLabel, text: str, kind: str = "hint") -> None:
    lbl.setText(text)
    if lbl.objectName() != kind:
        lbl.setObjectName(kind)
        _repolish(lbl)


def _bare_edit(placeholder: str = "", kind: str = "") -> QLineEdit:
    """放进 Field 外壳里的编辑框。kind：""=数字大号，"text"=中文，"small"=数字小号，"smallText"。"""
    e = QLineEdit()
    if kind:
        e.setObjectName(kind)
    e.setFrame(False)
    e.setPlaceholderText(placeholder)
    return e


# ====================================================================== 代码联网识别


from concurrent.futures import ThreadPoolExecutor as _DialogPool

_LOOKUP_POOL = _DialogPool(max_workers=2, thread_name_prefix="sf-lookup")


class QuoteLookup(QObject):
    """输入代码后联网查名称和现价：防抖 delay_ms 后在后台线程里查，只把最后一次请求的结果交回界面线程。

    lookup(原始输入) 返回规范代码（认不出时返回 "" 并取消之前的请求）。
    结果：found(code, Quote) 或 failed(说明文字)；failed 时 network_error 表示是不是连不上网。"""

    found = Signal(str, object)
    failed = Signal(str)
    _done = Signal(int, str, object, str)

    def __init__(self, fetcher: Optional[Callable] = None, parent: Optional[QObject] = None, delay_ms: int = 350) -> None:
        super().__init__(parent)
        self._fetcher = fetcher
        self._seq = 0
        self._pending = ""
        self.network_error = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(delay_ms)
        self._timer.timeout.connect(self._start)
        self._done.connect(self._on_done)

    def lookup(self, raw_text: str) -> str:
        text = (raw_text or "").strip()
        try:
            code = normalize_a_share_code(text) if text else ""
        except ValueError:
            code = ""
        self._seq += 1  # 之前没回来的结果作废
        self._pending = code
        if code:
            self._timer.start()
        else:
            self._timer.stop()
        return code

    def cancel(self) -> None:
        self._seq += 1
        self._pending = ""
        self._timer.stop()

    def _start(self) -> None:
        code, self._pending = self._pending, ""
        if not code:
            return
        fetcher = self._fetcher or LOOKUP_FETCHER or fetch_quotes
        _LOOKUP_POOL.submit(self._run, self._seq, code, fetcher)

    def _run(self, seq: int, code: str, fetcher: Callable) -> None:
        quote, err = None, ""
        try:
            result = fetcher([code])
            quotes, e = result if isinstance(result, tuple) else (result, None)
            quote = (quotes or {}).get(code)
            err = str(e or "")
        except Exception as exc:  # 网络异常都算查不到
            err = str(exc) or exc.__class__.__name__
        try:
            self._done.emit(seq, code, quote, err)
        except RuntimeError:
            pass  # 弹窗已经关了

    def _on_done(self, seq: int, code: str, quote: object, err: str) -> None:
        if seq != self._seq:
            return
        if isinstance(quote, Quote):
            self.network_error = False
            self.found.emit(code, quote)
            return
        self.network_error = bool(err)
        if err:
            self.failed.emit(f"连不上行情服务器，暂时查不到 {code[2:]}")
        else:
            self.failed.emit(f"没查到 {code[2:]}，请确认代码")


class SecuritySearch(QObject):
    """按汉字名称、拼音首字母或部分代码搜全市场：防抖后在后台线程里查，只交回最后一次的结果。
    结果：results(搜的词, [SearchHit])；连不上网时给空列表，界面照常只用持仓和自选匹配。"""

    results = Signal(str, list)
    _done = Signal(int, str, list)

    def __init__(self, fetcher: Optional[Callable] = None, parent: Optional[QObject] = None, delay_ms: int = 250) -> None:
        super().__init__(parent)
        self._fetcher = fetcher
        self._seq = 0
        self._pending = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(delay_ms)
        self._timer.timeout.connect(self._start)
        self._done.connect(self._on_done)

    def search(self, keyword: str) -> None:
        self._seq += 1
        self._pending = (keyword or "").strip()
        if self._pending:
            self._timer.start()
        else:
            self._timer.stop()

    def cancel(self) -> None:
        self._seq += 1
        self._pending = ""
        self._timer.stop()

    def _start(self) -> None:
        kw, self._pending = self._pending, ""
        if kw:
            fetcher = self._fetcher or SEARCH_FETCHER or search_securities
            _LOOKUP_POOL.submit(self._run, self._seq, kw, fetcher)

    def _run(self, seq: int, kw: str, fetcher: Callable) -> None:
        try:
            hits = list(fetcher(kw) or [])
        except Exception:  # 连不上就当没搜到
            hits = []
        try:
            self._done.emit(seq, kw, hits)
        except RuntimeError:
            pass  # 弹窗已经关了

    def _on_done(self, seq: int, kw: str, hits: list) -> None:
        if seq == self._seq:
            self.results.emit(kw, hits)


# ====================================================================== 输入框外壳和小控件


class Field(QWidget):
    """效果图里的输入框 .in：圆角底色 + 细描边；里面的编辑框获得焦点时描边变成强调色，外面再加一圈浅色光晕。
    控件四周各留 RING 像素画光晕，所以排版时要把这几个像素扣掉（见 _Form）。"""

    def __init__(self, pal: Palette, height: int = FIELD_H, on_group: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("fieldbox")
        self.pal = pal
        self.on_group = on_group  # 放在 bg2 的分组卡片里时，输入框用更深一级的底色
        self.force_focus = False  # 截图时模拟“正在输入”
        self._warn = False
        self._watched: List[QWidget] = []
        self.setFixedHeight(height + 2 * RING)
        self.lay = QHBoxLayout(self)
        pad = 11 if height >= FIELD_H else 9
        self.lay.setContentsMargins(RING + pad, RING, RING + pad, RING)
        self.lay.setSpacing(6)

    def add(self, w: QWidget, stretch: int = 0) -> QWidget:
        self.lay.addWidget(w, stretch)
        if isinstance(w, (QLineEdit, QComboBox)):
            self.watch(w)
        return w

    def watch(self, w: QWidget) -> None:
        w.installEventFilter(self)
        self._watched.append(w)

    def editor(self) -> Optional[QWidget]:
        return self._watched[0] if self._watched else None

    def eventFilter(self, obj, ev) -> bool:  # type: ignore[override]
        if ev.type() in (QEvent.FocusIn, QEvent.FocusOut):
            self.update()
        return False

    def has_focus(self) -> bool:
        return self.force_focus or any(w.hasFocus() for w in self._watched)

    def set_warn(self, on: bool) -> None:
        if on != self._warn:
            self._warn = on
            self.update()

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        ed = self.editor()
        if ed is not None and ed.isVisible():
            ed.setFocus(Qt.MouseFocusReason)
            if isinstance(ed, QComboBox):
                ed.showPopup()
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.pal
        box = QRectF(self.rect()).adjusted(RING, RING, -RING, -RING)
        radius = 10.0 if box.height() >= FIELD_H else 9.0
        focus = self.has_focus()
        if focus:
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.accent_soft))
            p.drawRoundedRect(box.adjusted(-RING, -RING, RING, RING), radius + RING, radius + RING)
        border = pal.accent if focus else (pal.warn if self._warn else (pal.line2 if self.on_group else pal.line))
        p.setPen(QPen(qc(border), 1.0))
        p.setBrush(qc(pal.bg if self.on_group else pal.bg2))
        p.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        p.end()


class StockField(Field):
    """选股票的输入框：可以输代码或名称，也可以点右边的箭头从持仓和自选里挑。
    认出代码后自动联网查名称和现价；没在输入时显示成“名称（粗体）+ 代码（小字）”。"""

    code_changed = Signal(str)  # 认出的代码变了（"" 表示没认出）
    status_changed = Signal()  # 行情查到了 / 查不到
    committed = Signal()  # 从列表里选中或按了回车

    def __init__(
        self,
        pal: Palette,
        store: Store,
        quotes: Dict[str, Quote],
        items: Sequence[Tuple[str, str]],
        placeholder: str = "输入 6 位代码或名称",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(pal, parent=parent)
        self.store = store
        self.quotes = quotes
        self.items = list(items)
        self.code = ""
        self.status = ""  # "" / "pending" / "ok" / "failed"
        self.fail_text = ""
        self.network_error = False
        self.lay.setContentsMargins(RING + 11, RING, RING + 6, RING)

        self.edit = _bare_edit(placeholder, "text")
        self.add(self.edit, 1)

        self.display = QWidget()
        dl = QHBoxLayout(self.display)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(6)
        self.name_lbl = _label("", "stockName")
        self.code_lbl = _label("", "stockCode")
        self.state_lbl = _label("", "em")
        dl.addWidget(self.name_lbl)
        dl.addWidget(self.code_lbl)
        dl.addStretch(1)
        dl.addWidget(self.state_lbl)
        self.display.hide()
        self.lay.addWidget(self.display, 1)

        self.btn_list = IconButton("down", pal, "从持仓和自选里选", QSize(24, 24))
        self.btn_list.clicked.connect(self.show_list)
        self.btn_list.setVisible(bool(self.items))
        self.lay.addWidget(self.btn_list)

        self.lookup = QuoteLookup(parent=self)
        self.lookup.found.connect(self._on_found)
        self.lookup.failed.connect(self._on_failed)

        # 候选列表自己管：先列持仓和自选里能对上的，再接全市场搜索的结果（汉字、拼音首字母、部分代码都行）。
        # 不用 setCompleter，免得 Qt 再按输入文字过滤一遍把拼音搜到的结果滤掉。
        self._choice_code: Dict[str, str] = {}  # 列表里的一行文字 -> 代码
        self._hit_names: Dict[str, str] = {}  # 搜索搜到的代码 -> 名称
        self._hits: List[SearchHit] = []
        self.model = QStringListModel([], self)
        self.completer = QCompleter(self.model, self)
        self.completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.completer.setCompletionMode(QCompleter.UnfilteredPopupCompletion)
        self.completer.setMaxVisibleItems(8)
        self.completer.setWidget(self.edit)
        self.completer.activated[str].connect(self._on_pick)
        self._style_popup()
        self.search = SecuritySearch(parent=self)
        self.search.results.connect(self._on_search_results)

        self.edit.textEdited.connect(self._on_text)
        self.edit.returnPressed.connect(self._on_return)

    # ---------- 对外 ----------

    def quote(self) -> Optional[Quote]:
        return self.quotes.get(self.code) if self.code else None

    def name(self) -> str:
        """真实名称（不受素色主题影响），查不到返回 ""。"""
        if not self.code:
            return ""
        return _known_name(self.store, self.quotes, self.code) or dict(self.items).get(self.code, "") or self._hit_names.get(self.code, "")

    def set_code(self, code: str) -> None:
        self.edit.setText(code[2:] if code else "")
        self._apply_code(code)
        if code:
            self._show_display()

    def set_text(self, text: str) -> None:
        """模拟用户在框里打字（冒烟脚本用）。"""
        self._show_edit(select=False, focus=False)
        self.edit.setText(text)
        self._on_text(text)

    def start_edit(self) -> None:
        self._show_edit(select=True, focus=True)

    def show_list(self) -> None:
        """点右边箭头：列出全部持仓和自选。"""
        self._show_edit(select=False, focus=True)
        self._set_choices([(c, n, "") for c, n in self.items])
        self._open_popup(select_first=False)

    def set_palette(self, pal: Palette) -> None:
        super().set_palette(pal)
        self.btn_list.set_palette(pal)
        self._style_popup()
        self._update_display()

    # ---------- 候选列表 ----------

    def _choice_text(self, code: str, name: str, kind: str) -> str:
        text = self._item_text(code, name)
        return f"{text}  · {kind}" if kind and not self.pal.stealth else text

    def _set_choices(self, rows: Sequence[Tuple[str, str, str]]) -> None:
        """rows: (代码, 名称, 类型)。同一只只列一次。"""
        self._choice_code = {}
        texts: List[str] = []
        seen = set()
        for code, name, kind in rows:
            if code in seen:
                continue
            seen.add(code)
            text = self._choice_text(code, name, kind)
            self._choice_code[text] = code
            texts.append(text)
        self.model.setStringList(texts)

    def _local_matches(self, text: str) -> List[Tuple[str, str, str]]:
        t = text.strip().lower()
        return [(c, n, "") for c, n in self.items if t and (t in n.lower() or t in c[2:] or t in c)]

    def _open_popup(self, select_first: bool) -> None:
        popup = self.completer.popup()
        if not self.model.rowCount() or not self.edit.isVisible():
            popup.hide()
            return
        box = QRectF(self.rect()).adjusted(RING, RING, -RING, -RING)
        eg = self.edit.geometry()
        rect = QRect(int(box.left() - eg.x()), int(box.top() - eg.y()), int(box.width()), int(box.height() + 4))
        self.completer.setCompletionPrefix("")
        self.completer.complete(rect)
        # Qt 按默认行高估列表高度，样式里加了内边距后会少一截、冒出滚动条：按实际行高重算
        rows = min(self.model.rowCount(), self.completer.maxVisibleItems())
        row_h = max(popup.sizeHintForRow(0), 1)
        popup.resize(popup.width(), rows * row_h + popup.frameWidth() * 2 + 10)
        if select_first:  # 直接回车就选第一个
            popup.setCurrentIndex(self.completer.completionModel().index(0, 0))

    def _on_search_results(self, keyword: str, hits: list) -> None:
        if keyword != self.edit.text().strip() or not self.edit.isVisible():
            return  # 用户已经改了输入，这批结果过时了
        self._hits = [h for h in hits if isinstance(h, SearchHit)]
        for h in self._hits:
            self._hit_names[h.code] = h.name
        rows = self._local_matches(keyword) + [(h.code, h.name, h.kind) for h in self._hits]
        self._set_choices(rows)
        if self.edit.hasFocus():
            self._open_popup(select_first=True)

    # ---------- 内部 ----------

    def _item_text(self, code: str, name: str) -> str:
        shown = _disp_name(self.pal, code, name)
        return f"{shown} {code[2:]}" if shown != code[2:] else code[2:]

    def _style_popup(self) -> None:
        p = self.pal
        self.completer.popup().setStyleSheet(
            f"""
            QListView {{ background: {p.bg}; color: {p.t1}; border: 1px solid {p.line2}; border-radius: 8px; padding: 4px;
                         outline: none; font-family: {UI_FONT_CSS}; font-size: 12.5px; }}
            QListView::item {{ padding: 5px 8px; border-radius: 6px; }}
            QListView::item:selected, QListView::item:hover {{ background: {p.sel}; color: {p.t1}; }}
            QScrollBar:vertical {{ width: 6px; background: transparent; margin: 2px; }}
            QScrollBar::handle:vertical {{ background: {p.line2}; border-radius: 3px; min-height: 24px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
            """
        )

    def _match(self, text: str) -> str:
        t = text.strip()
        if not t:
            return ""
        if t in self._choice_code:
            return self._choice_code[t]
        for code, name in self.items:
            if t in (code, code[2:], name, f"{name} {code[2:]}", self._item_text(code, name)) and t:
                return code
        for h in self._hits:  # 名字打全了也算选中
            if t == h.name:
                return h.code
        for tok in reversed(t.replace("　", " ").split()):
            try:
                return normalize_a_share_code(tok)
            except ValueError:
                continue
        return ""

    def _apply_code(self, code: str) -> None:
        changed = code != self.code
        self.code = code
        if not code:
            self.status, self.fail_text = "", ""
            self.lookup.cancel()
        elif code in self.quotes:
            self.status, self.fail_text = "ok", ""
            self.lookup.cancel()
        elif changed or self.status != "pending":
            self.status, self.fail_text = "pending", ""
            self.lookup.lookup(code)
        self._update_display()
        if changed:
            self.code_changed.emit(code)

    def _on_text(self, text: str) -> None:
        code = self._match(text)
        self._apply_code(code)
        t = text.strip()
        try:
            full_code = bool(normalize_a_share_code(t)) if t else False
        except ValueError:
            full_code = False
        local = self._local_matches(t)
        self._hits = []
        self._set_choices(local)
        if t and not full_code and not code:
            self.search.search(t)  # 汉字、拼音、部分代码：去全市场搜
        else:
            self.search.cancel()
        if local and not full_code and self.edit.hasFocus():
            self._open_popup(select_first=True)
        else:
            self.completer.popup().hide()

    def _on_pick(self, text: str) -> None:
        code = self._choice_code.get(text) or self._match(text)
        if not code:
            return
        self.search.cancel()
        self.edit.setText(code[2:])
        self._apply_code(code)
        QTimer.singleShot(0, self._show_display)
        self.committed.emit()

    def _on_return(self) -> None:
        if not self.code and self.model.rowCount():  # 没选中但有候选：取第一个
            self._on_pick(self.model.stringList()[0])
            return
        if self.code:
            self._show_display()
            self.committed.emit()

    def _on_found(self, code: str, quote: object) -> None:
        if isinstance(quote, Quote):
            self.quotes[code] = quote
        if code == self.code:
            self.status, self.fail_text = "ok", ""
            self._update_display()
            self.status_changed.emit()

    def _on_failed(self, message: str) -> None:
        if self.status == "pending":
            self.status, self.fail_text = "failed", message
            self.network_error = self.lookup.network_error
            self._update_display()
            self.status_changed.emit()

    def _show_edit(self, select: bool, focus: bool) -> None:
        self.display.hide()
        self.edit.show()
        if self.code and not self.edit.text().strip():
            self.edit.setText(self.code[2:])
        if focus:
            self.edit.setFocus(Qt.MouseFocusReason)
        if select:
            self.edit.selectAll()

    def _show_display(self) -> None:
        if not self.code or self.edit.hasFocus() and self.completer.popup().isVisible():
            return
        self.edit.hide()
        self.display.show()
        self.update()

    def _update_display(self) -> None:
        c = self.code
        if not c:
            self.name_lbl.setText("")
            self.code_lbl.setText("")
            self.state_lbl.setText("")
            return
        name = self.name()
        if name or self.pal.stealth:
            self.name_lbl.setText(_disp_name(self.pal, c, name))
            self.code_lbl.setText(c[2:])
        else:
            self.name_lbl.setText(c[2:])
            self.code_lbl.setText("")
        self.state_lbl.setText({"pending": "正在识别…", "failed": "没查到行情"}.get(self.status, ""))

    def eventFilter(self, obj, ev) -> bool:  # type: ignore[override]
        if obj is self.edit:
            if ev.type() == QEvent.FocusOut and ev.reason() != Qt.PopupFocusReason:
                QTimer.singleShot(0, self._maybe_display)
            elif ev.type() == QEvent.KeyPress and ev.key() in (_kv(Qt.Key_Return), _kv(Qt.Key_Enter)):
                if not self.completer.popup().isVisible():
                    self._on_return()  # 回车只表示“选好了”，不要顺手触发弹窗的确认按钮
                    return True
        return super().eventFilter(obj, ev)

    def _maybe_display(self) -> None:
        if self.code and not self.edit.hasFocus():
            self._show_display()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        if self.display.isVisible() or not self.edit.hasFocus():
            self.start_edit()
        e.accept()


class ChipRow(QWidget):
    """数量下面的一排快捷按钮（.chips）。"""

    picked = Signal(str, float)

    def __init__(self, count: int = 5, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)
        self._btns: List[QPushButton] = []
        self._vals: List[Optional[float]] = []
        self._vis: List[bool] = []
        for i in range(count):
            b = QPushButton("")
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setFocusPolicy(Qt.NoFocus)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _c=False, i=i: self._click(i))
            h.addWidget(b, 1)
            self._btns.append(b)
            self._vals.append(None)
            self._vis.append(True)

    def _click(self, i: int) -> None:
        v = self._vals[i]
        if v:
            self.picked.emit(self._btns[i].text(), v)

    def set_chips(self, chips: Sequence[Tuple[str, Optional[float], bool]], current: Optional[float], prefer: Optional[str]) -> None:
        for i, b in enumerate(self._btns):
            if i < len(chips):
                label, val, vis = chips[i]
                b.setText(label)
                self._vals[i] = val if val and val > 0 else None
                self._vis[i] = vis
                b.setVisible(vis)
                b.setEnabled(self._vals[i] is not None)
            else:
                self._vals[i] = None
                self._vis[i] = False
                b.setVisible(False)
        matches = [
            i for i in range(len(self._btns))
            if self._vis[i] and self._vals[i] is not None and current is not None and abs(self._vals[i] - current) < 1e-6
        ]
        chosen = next((i for i in matches if self._btns[i].text() == prefer), matches[0] if matches else None)
        for i, b in enumerate(self._btns):
            b.setChecked(i == chosen)


class SummaryBox(QFrame):
    """成交后的现金、持仓、成本（.sum）：左边灰字，右边数字右对齐。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("group")
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(12, 10, 12, 10)
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(5)
        self.grid.setColumnStretch(1, 1)
        self._rows: List[Tuple[QLabel, QLabel]] = []

    def set_rows(self, rows: Sequence[Tuple[str, str, Optional[str]]]) -> None:
        while len(self._rows) < len(rows):
            k = _label("", "sumk")
            v = _label("", "sumv")
            v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            i = len(self._rows)
            self.grid.addWidget(k, i, 0)
            self.grid.addWidget(v, i, 1)
            self._rows.append((k, v))
        for i, (k, v) in enumerate(self._rows):
            if i < len(rows):
                label, value, color = rows[i]
                k.setText(label)
                v.setText(value)
                style = f"color: {color};" if color else ""
                if v.styleSheet() != style:
                    v.setStyleSheet(style)
                k.show()
                v.show()
            else:
                k.hide()
                v.hide()


class Toggle(QAbstractButton):
    """开关：圆角滑轨 + 圆钮，旁边是文字。switch_left=True 时开关在左边。"""

    SW, SH = 30, 18

    def __init__(self, text: str, pal: Palette, switch_left: bool = False, tip: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.pal = pal
        self._left = switch_left
        self._font = ui_font(12.5)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.setFixedHeight(28)
        if tip:
            self.setToolTip(tip)

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.update()

    def sizeHint(self) -> QSize:  # type: ignore[override]
        return QSize(int(QFontMetricsF(self._font).horizontalAdvance(self.text())) + self.SW + 12, 28)

    def minimumSizeHint(self) -> QSize:  # type: ignore[override]
        return QSize(self.SW + 40, 28)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.pal
        if not self.isEnabled():
            p.setOpacity(0.45)
        w, h = self.width(), self.height()
        on = self.isChecked()
        sx = 0.0 if self._left else w - self.SW - 0.5
        track = QRectF(sx + 0.5, (h - self.SH) / 2.0, self.SW, self.SH)
        if on:
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.accent))
        else:
            p.setPen(QPen(qc(pal.line2), 1.0))
            p.setBrush(qc(pal.bg3))
        p.drawRoundedRect(track, self.SH / 2.0, self.SH / 2.0)
        r = self.SH / 2.0 - 2.5
        cx = track.right() - self.SH / 2.0 if on else track.left() + self.SH / 2.0
        cy = track.center().y()
        p.setPen(Qt.NoPen)
        shade = qc("#000000", 0.18)
        p.setBrush(shade)
        p.drawEllipse(QPointF(cx, cy + 0.8), r, r)
        knob = qc("#FFFFFF") if (on or pal.key == "light") else qc(pal.t2)
        p.setBrush(knob)
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.setFont(self._font)
        p.setPen(qc(pal.t1))
        if self._left:
            tr = QRectF(self.SW + 9, 0, w - self.SW - 9, h)
        else:
            tr = QRectF(0, 0, w - self.SW - 8, h)
        text = QFontMetricsF(self._font).elidedText(self.text(), Qt.ElideRight, tr.width())
        p.drawText(tr, Qt.AlignVCenter | Qt.AlignLeft, text)
        p.end()


class QuoteCard(QWidget):
    """一只股票的名片：名称、代码、现价、涨跌幅色块；没数据时居中显示一行提示。"""

    def __init__(self, pal: Palette, height: int = 62, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = pal
        self.setFixedHeight(height)
        self._code = ""
        self._name = ""
        self._quote: Optional[Quote] = None
        self._tags: List[str] = []
        self._msg = ""
        self._warn = False

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.update()

    def set_quote(self, code: str, name: str, quote: Optional[Quote], tags: Sequence[str] = (), note: str = "") -> None:
        self._code, self._name, self._quote, self._tags = code, name, quote, list(tags)
        self._msg, self._warn = note, False
        self.update()

    def set_message(self, text: str, warn: bool = False) -> None:
        self._code, self._quote, self._tags = "", None, []
        self._msg, self._warn = text, warn
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.pal
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(qc(pal.bg2))
        p.drawRoundedRect(r, 11, 11)
        if not self._code:
            p.setFont(ui_font(12))
            p.setPen(qc(pal.warn if self._warn else pal.t3))
            p.drawText(r.adjusted(14, 0, -14, 0), Qt.AlignCenter | Qt.TextWordWrap, self._msg)
            p.end()
            return
        q = self._quote
        right = r.right() - 14
        # 右边：现价 + 涨跌幅色块
        right_w = 0.0
        if q is not None:
            pf = num_font(19, QFont.DemiBold)
            price = f"{q.price:.{q.precision}f}"
            pw = QFontMetricsF(pf).horizontalAdvance(price)
            p.setFont(pf)
            p.setPen(qc(pal.t1))
            p.drawText(QPointF(right - pw, r.top() + 27), price)
            ff = num_font(12, QFont.DemiBold)
            pct = fmt.signed_pct(q.change_pct)
            tw = QFontMetricsF(ff).horizontalAdvance(pct)
            pill = QRectF(right - tw - 14, r.top() + 34, tw + 14, 19)
            if q.change_pct > 0:
                bg, fg = pal.pill_up, pal.pill_up_text
            elif q.change_pct < 0:
                bg, fg = pal.pill_down, pal.pill_down_text
            else:
                bg, fg = pal.bg3, pal.t2
            p.setPen(Qt.NoPen)
            p.setBrush(qc(bg))
            p.drawRoundedRect(pill, 6, 6)
            p.setFont(ff)
            p.setPen(qc(fg))
            p.drawText(pill, Qt.AlignCenter, pct)
            right_w = max(pw, pill.width())
        elif self._msg:
            ef = ui_font(11.5)
            p.setFont(ef)
            p.setPen(qc(pal.warn if self._warn else pal.t3))
            mw = QFontMetricsF(ef).horizontalAdvance(self._msg)
            p.drawText(QPointF(right - mw, r.top() + 36), self._msg)
            right_w = mw
        # 左边：名称、代码、标签
        x = r.left() + 14
        avail = right - right_w - 12 - x
        nf = ui_font(14, QFont.DemiBold)
        cf = num_font(12, QFont.Normal)
        name = _disp_name(pal, self._code, self._name)
        code_txt = self._code[2:] if name != self._code[2:] else ""
        cw = QFontMetricsF(cf).horizontalAdvance(code_txt) + 6 if code_txt else 0
        name = QFontMetricsF(nf).elidedText(name, Qt.ElideRight, max(20.0, avail - cw))
        p.setFont(nf)
        p.setPen(qc(pal.t1))
        p.drawText(QPointF(x, r.top() + 26), name)
        if code_txt:
            p.setFont(cf)
            p.setPen(qc(pal.t3))
            p.drawText(QPointF(x + QFontMetricsF(nf).horizontalAdvance(name) + 6, r.top() + 26), code_txt)
        if self._tags:
            tf = ui_font(11)
            p.setFont(tf)
            tx = x
            for tag in self._tags:
                tw = QFontMetricsF(tf).horizontalAdvance(tag) + 12
                tr = QRectF(tx, r.top() + 36, tw, 18)
                p.setPen(Qt.NoPen)
                p.setBrush(qc(pal.accent_soft))
                p.drawRoundedRect(tr, 5, 5)
                p.setPen(qc(pal.accent))
                p.drawText(tr, Qt.AlignCenter, tag)
                tx += tw + 6
        p.end()


class ThemeCard(QAbstractButton):
    """主题选择卡：画一张那个主题的小面板缩略图。"""

    def __init__(self, key: str, pal: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.key = key
        self.pal = pal
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(76)

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal, th = self.pal, THEMES[self.key]
        on = self.isChecked()
        hover = self.underMouse()
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QPen(qc(pal.accent if on else (pal.line2 if hover else pal.line)), 1.5 if on else 1.0))
        p.setBrush(qc(pal.accent_soft if on else pal.bg2))
        p.drawRoundedRect(r, 11, 11)
        pv = QRectF(r.left() + 8, r.top() + 8, r.width() - 16, 38)
        p.setPen(QPen(qc(th.line2), 1.0))
        p.setBrush(qc(th.bg))
        p.drawRoundedRect(pv, 7, 7)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(th.t1))
        p.drawRoundedRect(QRectF(pv.left() + 7, pv.top() + 8, pv.width() * 0.34, 5), 2.5, 2.5)
        p.setBrush(qc(th.t3))
        p.drawRoundedRect(QRectF(pv.left() + 7, pv.top() + 18, pv.width() * 0.5, 4), 2, 2)
        p.drawRoundedRect(QRectF(pv.left() + 7, pv.top() + 27, pv.width() * 0.42, 4), 2, 2)
        p.setBrush(qc(th.pill_up))
        p.drawRoundedRect(QRectF(pv.right() - 25, pv.top() + 7, 18, 9), 3, 3)
        p.setBrush(qc(th.pill_down))
        p.drawRoundedRect(QRectF(pv.right() - 25, pv.top() + 21, 18, 9), 3, 3)
        p.setFont(ui_font(12, QFont.DemiBold if on else QFont.Normal))
        p.setPen(qc(pal.accent if on else pal.t2))
        p.drawText(QRectF(r.left(), pv.bottom() + 2, r.width(), r.bottom() - pv.bottom() - 2), Qt.AlignCenter, th.label)
        p.end()


class OrbCard(QAbstractButton):
    """球的样式选择卡：直接画一颗那种样式的球。"""

    LABELS = {"liquid": "水位球", "ring": "光环球", "glass": "玻璃球"}

    def __init__(self, style: str, pal: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.style_key = style
        self.pal = pal
        self.quiet = False
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(92)

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.pal
        on = self.isChecked()
        hover = self.underMouse()
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QPen(qc(pal.accent if on else (pal.line2 if hover else pal.line)), 1.5 if on else 1.0))
        p.setBrush(qc(pal.accent_soft if on else pal.bg2))
        p.drawRoundedRect(r, 11, 11)
        d = 52.0
        orb = QRectF(r.center().x() - d / 2, r.top() + 9, d, d)
        p.setPen(Qt.NoPen)
        p.setBrush(qc("#000000", 0.22))
        p.drawEllipse(orb.translated(0, 2.5))
        paint_orb(p, orb, pal, self.style_key, OrbState(main="+775", sub="+0.75%", value=775.0, pct=0.75), quiet=self.quiet)
        p.setFont(ui_font(12, QFont.DemiBold if on else QFont.Normal))
        p.setPen(qc(pal.accent if on else pal.t2))
        p.drawText(QRectF(r.left(), orb.bottom() + 3, r.width(), r.bottom() - orb.bottom() - 4), Qt.AlignCenter, self.LABELS.get(self.style_key, self.style_key))
        p.end()


def _draw_folder(p: QPainter, rect: QRectF, color) -> None:
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    s = min(rect.width(), rect.height()) / 24.0
    p.translate(rect.center().x() - 12 * s, rect.center().y() - 12 * s)
    p.scale(s, s)
    pen = QPen(qc(color), 1.7)
    pen.setCosmetic(True)
    pen.setJoinStyle(Qt.RoundJoin)
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    path = QPainterPath(QPointF(3.5, 7))
    path.lineTo(3.5, 18)
    path.quadTo(3.5, 19.5, 5, 19.5)
    path.lineTo(19, 19.5)
    path.quadTo(20.5, 19.5, 20.5, 18)
    path.lineTo(20.5, 9.5)
    path.quadTo(20.5, 8, 19, 8)
    path.lineTo(11.5, 8)
    path.lineTo(9.5, 5.5)
    path.lineTo(5, 5.5)
    path.quadTo(3.5, 5.5, 3.5, 7)
    p.drawPath(path)
    p.restore()


class ActionRow(QAbstractButton):
    """设置“数据”页里的一行操作：图标块 + 标题 + 小字说明 + 右箭头。"""

    def __init__(self, icon: str, title: str, subtitle: str, pal: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.icon = icon
        self.title = title
        self.subtitle = subtitle
        self.pal = pal
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(50)
        self.setToolTip(subtitle)

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.update()

    def set_subtitle(self, text: str) -> None:
        self.subtitle = text
        self.setToolTip(text)
        self.update()

    def enterEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[override]
        self.update()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.pal
        r = QRectF(self.rect())
        if self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(qc(pal.hover))
            p.drawRoundedRect(r, 9, 9)
        ib = QRectF(8, (r.height() - 30) / 2.0, 30, 30)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(pal.accent_soft))
        p.drawRoundedRect(ib, 8, 8)
        icon_rect = ib.adjusted(7, 7, -7, -7)
        if self.icon == "folder":
            _draw_folder(p, icon_rect, pal.accent)
        elif self.icon == "upload":
            p.save()
            p.translate(icon_rect.center())
            p.rotate(180)
            p.translate(-icon_rect.center())
            draw_icon(p, "download", icon_rect, pal.accent)
            p.restore()
        else:
            draw_icon(p, self.icon, icon_rect, pal.accent)
        x = ib.right() + 11
        tf = ui_font(12.5, QFont.DemiBold)
        sf = ui_font(11)
        p.setFont(tf)
        p.setPen(qc(pal.t1))
        p.drawText(QPointF(x, r.height() / 2.0 - 3), self.title)
        p.setFont(sf)
        p.setPen(qc(pal.t3))
        sub = QFontMetricsF(sf).elidedText(self.subtitle, Qt.ElideMiddle, r.width() - x - 30)
        p.drawText(QPointF(x, r.height() / 2.0 + 13), sub)
        pen = QPen(qc(pal.t3), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        cx, cy = r.right() - 14, r.height() / 2.0
        p.drawPolyline(QPolygonF([QPointF(cx - 3, cy - 4.5), QPointF(cx + 1.5, cy), QPointF(cx - 3, cy + 4.5)]))
        p.end()


_KEY_NAMES = {
    Qt.Key_Space: "Space", Qt.Key_Tab: "Tab", Qt.Key_Return: "Enter", Qt.Key_Enter: "Enter", Qt.Key_Home: "Home",
    Qt.Key_End: "End", Qt.Key_PageUp: "PgUp", Qt.Key_PageDown: "PgDn", Qt.Key_Insert: "Insert", Qt.Key_Delete: "Delete",
    Qt.Key_Up: "Up", Qt.Key_Down: "Down", Qt.Key_Left: "Left", Qt.Key_Right: "Right", Qt.Key_QuoteLeft: "`",
    Qt.Key_Minus: "-", Qt.Key_Equal: "=", Qt.Key_BracketLeft: "[", Qt.Key_BracketRight: "]", Qt.Key_Backslash: "\\",
    Qt.Key_Semicolon: ";", Qt.Key_Apostrophe: "'", Qt.Key_Comma: ",", Qt.Key_Period: ".", Qt.Key_Slash: "/",
}


def _kv(k) -> int:
    return k.value if hasattr(k, "value") else int(k)


_KEY_NAMES_INT = {_kv(k): v for k, v in _KEY_NAMES.items()}


class HotkeyEdit(QLineEdit):
    """按键录入框：点一下，再按下想要的组合键（如 Alt+Q）。Esc 取消，退格恢复原来的。"""

    captured = Signal(str)
    invalid = Signal(str)

    def __init__(self, value: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(value, parent)
        self._value = value
        self.setObjectName("small")
        self.setFrame(False)
        self.setAttribute(Qt.WA_InputMethodEnabled, False)
        self.setContextMenuPolicy(Qt.NoContextMenu)
        self.setCursor(Qt.PointingHandCursor)

    def value(self) -> str:
        return self._value

    def event(self, e) -> bool:  # type: ignore[override]
        if e.type() == QEvent.ShortcutOverride:
            e.accept()
            return True
        return super().event(e)

    def focusOutEvent(self, e) -> None:  # type: ignore[override]
        self.setText(self._value)
        super().focusOutEvent(e)

    def keyPressEvent(self, e) -> None:  # type: ignore[override]
        key = e.key()
        mods = e.modifiers()
        parts = []
        if mods & Qt.ControlModifier:
            parts.append("Ctrl")
        if mods & Qt.AltModifier:
            parts.append("Alt")
        if mods & Qt.ShiftModifier:
            parts.append("Shift")
        if mods & Qt.MetaModifier:
            parts.append("Win")
        if key in (_kv(Qt.Key_Control), _kv(Qt.Key_Alt), _kv(Qt.Key_Shift), _kv(Qt.Key_Meta), _kv(Qt.Key_AltGr)):
            self.setText("+".join(parts) + "+…")
            return
        if not parts and key == _kv(Qt.Key_Escape):
            self.setText(self._value)
            self.clearFocus()
            return
        if not parts and key in (_kv(Qt.Key_Backspace), _kv(Qt.Key_Delete)):
            self.setText(self._value)
            return
        if _kv(Qt.Key_A) <= key <= _kv(Qt.Key_Z) or _kv(Qt.Key_0) <= key <= _kv(Qt.Key_9):
            name = chr(key)
        elif _kv(Qt.Key_F1) <= key <= _kv(Qt.Key_F12):
            name = f"F{key - _kv(Qt.Key_F1) + 1}"
        else:
            name = _KEY_NAMES_INT.get(key, "")
        if not name:
            self.invalid.emit("这个键不能当老板键，换一个试试")
            self.setText(self._value)
            return
        combo = "+".join(parts + [name])
        try:
            parse_hotkey(combo)
        except ValueError:
            self.invalid.emit(f"{combo} 不行：字母和数字键要配合 Ctrl / Alt / Shift 一起按")
            self.setText(self._value)
            return
        self._value = combo
        self.setText(combo)
        self.captured.emit(combo)

    def keyReleaseEvent(self, e) -> None:  # type: ignore[override]
        if self.text().endswith("+…"):
            self.setText(self._value)


# ====================================================================== 排版


class _Form:
    """按效果图的间距往竖排布局里放控件。带光晕边距的输入框（ring=True）上下各多出 RING 像素，这里自动扣掉。
    每个控件包在一个容器里，间距放在容器的上边距里，所以隐藏一个控件时它上面的间距也一起没了。"""

    def __init__(self, layout: QVBoxLayout, side: int = PADX - RING) -> None:
        self.lay = layout
        self.side = side  # 布局本身已有的左右边距
        self.prev_ring: Optional[bool] = None

    def add(self, w: QWidget, gap: int = 10, ring: bool = False, indent: int = 0) -> QWidget:
        top = gap
        if self.prev_ring:
            top -= RING
        if ring:
            top -= RING
        wrap = QWidget()
        h = QHBoxLayout(wrap)
        if indent:
            left = indent - self.side
        else:
            left = 0 if ring else RING
        h.setContentsMargins(left, max(0, top), 0 if ring else RING, 0)
        h.setSpacing(0)
        h.addWidget(w)
        self.lay.addWidget(wrap)
        self.prev_ring = ring
        return wrap


def _labeled(text: str, field: QWidget, label_w: int = LABEL_W, name: str = "field") -> QWidget:
    """左边字段名 + 右边输入框（输入框带光晕边距）。"""
    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(GAP - RING)
    lbl = _label(text, name)
    lbl.setFixedWidth(label_w + RING)
    lbl.setContentsMargins(RING, 0, 0, 0)
    h.addWidget(lbl)
    h.addWidget(field, 1)
    row.label = lbl  # type: ignore[attr-defined]
    return row


class _Dialog(CardDialog):
    """本模块弹窗的共同底子：样式、紧凑的边距、跟着内容自动变高、底部按钮、换主题。"""

    def __init__(self, palette: Palette, title: str, parent: Optional[QWidget] = None, width: int = CARD_W) -> None:
        super().__init__(palette, title, parent, width=width)
        # 样式表放在卡片上而不是弹窗本身：弹窗已经设过一次样式表（CardDialog），再设一次的话，
        # 之后加进来的控件字体规则会失效（Qt 的怪脾气，冒烟截图里实测过）。
        self.setStyleSheet("")
        self.card.setStyleSheet(form_qss(palette) + _extra_qss(palette))
        self.card.setFixedWidth(width)
        self.layout().setSizeConstraint(QLayout.SetFixedSize)
        self.body.setContentsMargins(PADX - RING, 4, PADX - RING, 14)
        self.body.setSpacing(0)
        self.form = _Form(self.body)
        self.message = ""

    def _footer(self, ok_text: str, ok_name: str = "primary") -> Tuple[QWidget, QPushButton, QPushButton]:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        cancel = QPushButton("取消")
        cancel.setProperty("big", True)
        cancel.setAutoDefault(False)
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(self.reject)
        ok = QPushButton(ok_text)
        ok.setObjectName(ok_name)
        ok.setProperty("big", True)
        ok.setDefault(True)
        ok.setCursor(Qt.PointingHandCursor)
        h.addWidget(cancel, 5)
        h.addWidget(ok, 8)
        return w, cancel, ok

    def apply_palette(self, pal: Palette) -> None:
        """整个弹窗换一套配色（设置里切换主题时用）。"""
        self.pal = pal
        self.card.setStyleSheet(form_qss(pal) + _extra_qss(pal))
        self.title_label.setStyleSheet(f"color: {pal.t1};")
        for w in self.findChildren(QWidget):
            fn = getattr(w, "set_palette", None)
            if callable(fn) and not isinstance(w, QLineEdit):
                try:
                    fn(pal)
                except TypeError:
                    pass
        self.update()

    def _privacy(self) -> bool:
        store = getattr(self, "store", None)
        return bool(store and store.config.settings.privacy_mode)

    def _m(self, text: str) -> str:
        return fmt.mask(text, self._privacy())


# ====================================================================== 记一笔


class TradeDialog(_Dialog):
    """记一笔：买入 / 卖出。数量可以按仓位点选，费用自动估算、能改，下面实时算出成交后的现金和持仓。
    确认后 .message 是 store.trade 返回的说明文字。"""

    def __init__(
        self,
        store: Store,
        quotes: Dict[str, Quote],
        palette: Palette,
        code: str = "",
        side: str = "buy",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(palette, "记一笔", parent)
        self.store = store
        self._quotes: Dict[str, Quote] = dict(quotes or {})
        self._side = side if side in ("buy", "sell") else "buy"
        self._price_touched = False
        self._fee_touched = False
        self._fee_auto: Optional[float] = None
        self._chip_pick: Optional[str] = None
        self._busy = False

        self.title_extra.addStretch(1)
        self.btn_time = _link("改时间", tip="补记以前的交易时，改一下成交时间")
        self.btn_time.clicked.connect(lambda: self._show_time(True))
        self.title_extra.addWidget(self.btn_time)

        f = self.form
        self.seg = SegBar([("buy", "买入"), ("sell", "卖出")], palette, big=True, colors={"buy": palette.up, "sell": palette.down})
        self.seg.set_current(self._side)
        self.seg.changed.connect(self._on_side)
        f.add(self.seg, 0)

        self.stock = StockField(palette, store, self._quotes, _stock_items(store, self._quotes))
        self.stock.code_changed.connect(self._on_code)
        self.stock.status_changed.connect(self._on_quote_status)
        self.stock.committed.connect(self._focus_next_after_stock)
        f.add(_labeled("股票", self.stock), 14, ring=True)
        self.lbl_stock = _label("", "hint")
        f.add(self.lbl_stock, 5, indent=INDENT)

        self.price_field = Field(palette)
        self.ed_price = _bare_edit("成交价")
        self.ed_price.setValidator(QDoubleValidator(0.0, 1e6, 3, self))
        self.price_field.add(self.ed_price, 1)
        self.btn_fill = _link("填现价", tip="填入最新价")
        self.btn_fill.clicked.connect(self._fill_price)
        self.price_field.add(self.btn_fill)
        self.ed_price.textEdited.connect(self._on_price_edited)
        self.ed_price.textChanged.connect(self._refresh)
        f.add(_labeled("价格", self.price_field), 10, ring=True)

        self.shares_field = Field(palette)
        self.ed_shares = _bare_edit("股数")
        self.ed_shares.setValidator(QDoubleValidator(0.0, 1e10, 2, self))
        self.shares_field.add(self.ed_shares, 1)
        self.lbl_max = _label("", "em", rich=True)
        self.shares_field.add(self.lbl_max)
        self.ed_shares.textEdited.connect(self._on_shares_edited)
        self.ed_shares.textChanged.connect(self._refresh)
        f.add(_labeled("数量", self.shares_field), 10, ring=True)
        self.chips = ChipRow(5)
        self.chips.picked.connect(self._on_chip)
        f.add(self.chips, 7, indent=INDENT)

        self.fee_field = Field(palette)
        self.ed_fee = _bare_edit("0.00")
        self.ed_fee.setValidator(QDoubleValidator(0.0, 1e6, 2, self))
        self.fee_field.add(self.ed_fee, 1)
        self.lbl_fee_state = _label("自动估算 · 可改", "em")
        self.fee_field.add(self.lbl_fee_state)
        self.btn_fee_reset = _link("恢复估算", tip="按费率重新估算费用")
        self.btn_fee_reset.clicked.connect(self._reset_fee)
        self.fee_field.add(self.btn_fee_reset)
        self.ed_fee.textEdited.connect(self._on_fee_edited)
        f.add(_labeled("费用", self.fee_field), 10, ring=True)
        self.lbl_fee = _label("", "hint", wrap=True)
        f.add(self.lbl_fee, 5, indent=INDENT)

        self.time_field = Field(palette)
        self.ed_time = _bare_edit("")
        self.ed_time.setInputMask("0000-00-00 00:00")
        self.ed_time.textChanged.connect(self._refresh)
        self.time_field.add(self.ed_time, 1)
        self.time_field.add(_label("可以往前补记", "em"))
        btn_now = _link("用现在", tip="不改时间，按记账的时刻算")
        btn_now.clicked.connect(lambda: self._show_time(False))
        self.time_field.add(btn_now)
        self.time_row = f.add(_labeled("时间", self.time_field), 10, ring=True)
        self.time_row.hide()

        self.summary = SummaryBox()
        f.add(self.summary, 13)
        self.lbl_status = _label("", "hint", wrap=True)
        self.status_row = f.add(self.lbl_status, 8)

        footer, _cancel, self.btn_ok = self._footer("确认买入", "buy")
        self.btn_ok.clicked.connect(self._confirm)
        f.add(footer, 13)

        if code:
            self.stock.set_code(code)
        self._apply_side_look()
        self._prefill_price()
        self._refresh()
        if code:
            self.ed_shares.setFocus()
        else:
            self.stock.start_edit()

    # ---------- 状态切换 ----------

    def _on_side(self, side: str) -> None:
        self._side = side
        self._fee_touched = False
        self._chip_pick = None
        self._apply_side_look()
        self._refresh()

    def _apply_side_look(self) -> None:
        buy = self._side == "buy"
        self.btn_ok.setText("确认买入" if buy else "确认卖出")
        name = "buy" if buy else "sell"
        if self.btn_ok.objectName() != name:
            self.btn_ok.setObjectName(name)
            _repolish(self.btn_ok)

    def _on_code(self, _code: str) -> None:
        self._price_touched = False
        self._fee_touched = False
        self._chip_pick = None
        self._prefill_price()
        self._refresh()

    def _on_quote_status(self) -> None:
        self._prefill_price()
        self._refresh()

    def _focus_next_after_stock(self) -> None:
        target = self.ed_shares if self.ed_price.text().strip() else self.ed_price
        QTimer.singleShot(0, target.setFocus)

    def _prefill_price(self) -> None:
        if self._price_touched:
            return
        q = self.stock.quote()
        self.ed_price.setText(f"{q.price:.{q.precision}f}" if q else "")

    def _fill_price(self) -> None:
        self._price_touched = False
        self._prefill_price()

    def _on_price_edited(self, _t: str) -> None:
        self._price_touched = True

    def _on_shares_edited(self, _t: str) -> None:
        self._chip_pick = None

    def _on_chip(self, label: str, value: float) -> None:
        self._chip_pick = label
        self.ed_shares.setText(fmt.shares_text(value))

    def _on_fee_edited(self, _t: str) -> None:
        self._fee_touched = True
        self._refresh()

    def _reset_fee(self) -> None:
        self._fee_touched = False
        self._refresh()

    def _show_time(self, on: bool) -> None:
        if on:
            self.ed_time.setText(datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M"))
        self.time_row.setVisible(on)
        self.btn_time.setVisible(not on)
        if on:
            self.ed_time.setFocus()
            self.ed_time.setCursorPosition(0)
        self._refresh()

    def _time_value(self) -> Tuple[str, str]:
        """(给 store.trade 的时间, 问题说明)。没改时间时是 ("", "")。"""
        if not self.time_row.isVisibleTo(self):
            return "", ""
        try:
            dt = datetime.strptime(self.ed_time.text().strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            return "", "时间要写成 2026-11-27 10:30 这样"
        if dt > datetime.now(BEIJING_TZ).replace(tzinfo=None):
            return "", "时间不能晚于现在"
        return dt.strftime("%Y-%m-%d %H:%M:00"), ""

    def _when(self) -> str:
        return self._time_value()[0]

    # ---------- 重新计算 ----------

    def _refresh(self, *_a: object) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            self._refresh_inner()
        finally:
            self._busy = False

    def _refresh_inner(self) -> None:
        pal, st = self.pal, self.store.state
        m = self._m
        code = self.stock.code
        q = self.stock.quote()
        h = self.store.find(code) if code else None
        side = self._side
        lot = _lot(code) if code else 100
        rates = self.store.config.settings.fee_rates
        price_txt, shares_txt = self.ed_price.text().strip(), self.ed_shares.text().strip()
        price, shares = _num(price_txt), _num(shares_txt)
        cash_known, cash = st.cash_known, st.cash

        # 股票下面一行：现价 · 持仓 · 可用现金 / 成本
        if code and self.stock.status == "failed":
            _set_hint(self.lbl_stock, f"{self.stock.fail_text}，也可以直接填价格", "hintWarn")
        elif code:
            parts = []
            if q is not None:
                parts.append(f"现价 {q.price:.{q.precision}f}")
            elif self.stock.status == "pending":
                parts.append("正在查现价…")
            parts.append(f"持仓 {m(fmt.shares_text(h.shares))} 股" if h else "还没持有")
            if side == "buy" and cash_known:
                parts.append(f"可用现金 {m(fmt.money(cash))}")
            if side == "sell" and h:
                parts.append(f"成本 {_cost(h.cost)}")
            _set_hint(self.lbl_stock, " · ".join(parts))
        else:
            _set_hint(self.lbl_stock, "可以输代码或名称，也可以点右边从持仓和自选里选")
        self.btn_fill.setEnabled(q is not None)

        # 数量：最多可买 / 可卖 + 快捷按钮
        valid_price = price is not None and price > 0
        chips: List[Tuple[str, Optional[float], bool]] = []
        if side == "buy":
            mx = _max_buy(cash, price, code, rates, lot) if (cash_known and code and valid_price) else None
            self.lbl_max.setText(f"最多可买 {_span(m(str(mx)))} 股" if mx is not None else "")
            chips = [(str(lot), float(lot), True), (str(lot * 5), float(lot * 5), True)]
            for label, frac in (("1/4 仓", 0.25), ("半仓", 0.5), ("全仓", 1.0)):
                v = _max_buy(cash * frac, price, code, rates, lot) if mx is not None else None
                chips.append((label, float(v) if v else None, cash_known))
        else:
            self.lbl_max.setText(f"可卖 {_span(m(fmt.shares_text(h.shares)))} 股" if h else "")
            for label, frac in (("全部", 1.0), ("1/2", 0.5), ("1/3", 1 / 3), ("1/4", 0.25)):
                chips.append((label, _sell_part(h.shares, frac, lot) if h else None, True))
        self.chips.set_chips(chips, shares, self._chip_pick)

        # 费用：自动估算，手动改过就不再跟着变
        est, detail = 0.0, ""
        if code and valid_price and shares is not None and shares > 0:
            est, detail = estimate_trade_fee(code, side, price, shares, rates)
        self._fee_auto = est if detail else None
        if not self._fee_touched:
            self.ed_fee.setText(f"{est:.2f}" if detail else "")
        self.lbl_fee_state.setVisible(not self._fee_touched)
        self.btn_fee_reset.setVisible(self._fee_touched)
        tail = "和交割单对不上，之后可以在账本里改成实际数。"
        if self._fee_touched:
            _set_hint(self.lbl_fee, f"按你填的费用记账。估算是 {est:.2f}（{_fee_breakdown(detail)}）。" if detail else "按你填的费用记账。")
        elif detail:
            _set_hint(self.lbl_fee, f"{_fee_breakdown(detail)}。{tail}")
        else:
            _set_hint(self.lbl_fee, f"填好价格和数量后自动估算。{tail}")
        fee_txt = self.ed_fee.text().strip()
        fee = _num(fee_txt) if fee_txt else 0.0
        _when, time_msg = self._time_value()

        # 校验 + 预览
        warn_field: Optional[Field] = None
        msg, kind = "", "hint"
        pv = None
        if not code:
            typed = self.stock.edit.text().strip()
            if typed:
                msg, kind, warn_field = "认不出这个代码，请输入 6 位数字代码", "hintWarn", self.stock
            else:
                msg = "先选股票，再填价格和数量，这里会算出记账后的现金和持仓。"
        elif side == "sell" and h is None:
            msg, kind = "没有这只股票的持仓，不能卖出。", "hintWarn"
        elif price is None:
            msg, kind = ("价格要填数字", "hintWarn") if price_txt else ("填上成交价格。", "hint")
            warn_field = self.price_field if price_txt else None
        elif price <= 0:
            msg, kind, warn_field = "价格要大于 0", "hintWarn", self.price_field
        elif shares is None:
            msg, kind = ("数量要填数字", "hintWarn") if shares_txt else ("填上成交数量，或者点下面的按钮。", "hint")
            warn_field = self.shares_field if shares_txt else None
        elif shares <= 0:
            msg, kind, warn_field = "数量要大于 0", "hintWarn", self.shares_field
        elif side == "sell" and h is not None and shares > h.shares + 1e-6:
            msg, kind, warn_field = f"卖出数量超过持仓，最多可卖 {m(fmt.shares_text(h.shares))} 股。", "hintWarn", self.shares_field
        elif fee is None or fee < 0:
            msg, kind, warn_field = "费用要填不小于 0 的数字", "hintWarn", self.fee_field
        elif time_msg:
            msg, kind, warn_field = time_msg, "hintWarn", self.time_field
        else:
            try:
                pv = self.store.preview_trade(code, side, price, shares, fee)
            except ValueError as exc:
                msg, kind = str(exc), "hintWarn"
        if pv is not None:
            if side == "buy" and pv.cash_known and pv.cash_after < -0.005:
                msg, kind = "可用现金不够这笔，记账后现金会是负数。可能有转入还没记，之后在账本里补上就行。", "hintWarn"
            elif side == "buy" and abs(shares / lot - round(shares / lot)) > 1e-9:
                msg = f"买入一般是 {lot} 股的整数倍，确认一下数量没填错。"
        for fld in (self.stock, self.price_field, self.shares_field, self.fee_field, self.time_field):
            fld.set_warn(fld is warn_field)

        # 摘要
        rows: List[Tuple[str, str, Optional[str]]] = []
        amount = price * shares if (valid_price and shares is not None and shares > 0) else None
        rows.append(("成交金额", m(fmt.money(amount)) if amount else "--", None))
        if cash_known:
            after = m(fmt.money(pv.cash_after)) if pv else "--"
            color = pal.warn if (pv and pv.cash_after < -0.005) else None
            rows.append(("现金", f"{m(fmt.money(cash))}{ARROW}{after}", color))
        before = fmt.shares_text(h.shares) if h else "0"
        if pv:
            after_sh = fmt.shares_text(pv.shares_after)
            tag = "（清仓）" if side == "sell" and pv.shares_after <= 1e-6 else ""
            rows.append(("持仓", f"{m(before)}{ARROW}{m(after_sh)} 股{tag}", None))
        else:
            rows.append(("持仓", f"{m(before)}{ARROW}-- 股", None))
        if side == "buy":
            if pv:
                value = f"{_cost(h.cost)}{ARROW}{_cost(pv.cost_after)}" if h else _cost(pv.cost_after)
            else:
                value = f"{_cost(h.cost)}{ARROW}--" if h else "--"
            rows.append(("成本价", value, None))
        else:
            if pv and pv.realized is not None:
                rows.append(("这笔实现盈亏", m(fmt.signed_money(pv.realized)), pnl_color(pv.realized, pal)))
            else:
                rows.append(("这笔实现盈亏", "--", None))
        self.summary.set_rows(rows)

        self.btn_ok.setEnabled(pv is not None)
        _set_hint(self.lbl_status, msg, kind)
        self.status_row.setVisible(bool(msg))

    # ---------- 提交 ----------

    def _confirm(self) -> None:
        self._refresh()
        if not self.btn_ok.isEnabled():
            return
        code = self.stock.code
        price = _num(self.ed_price.text()) or 0.0
        shares = _num(self.ed_shares.text()) or 0.0
        fee = _num(self.ed_fee.text()) or 0.0
        try:
            self.message = self.store.trade(
                code, self._side, price, shares, fee, name=self.stock.name(), fee_auto=self._fee_auto, when=self._when()
            )
        except ValueError as exc:
            _set_hint(self.lbl_status, str(exc), "hintWarn")
            self.status_row.show()
            return
        self.accept()


# ====================================================================== 录入 / 修改持仓


class HoldingDialog(_Dialog):
    """录入一只已有的持仓，或直接改股数和成本（不动现金、不算买卖盈亏）。.message 是结果说明。"""

    def __init__(self, store: Store, quotes: Dict[str, Quote], palette: Palette, code: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(palette, "录入已有持仓", parent)
        self.store = store
        self._quotes: Dict[str, Quote] = dict(quotes or {})
        self._prefilled_for = ""
        self._confirming = False
        self._busy = False

        self.title_extra.addStretch(1)
        self.btn_delete = _link("删除这只持仓", danger=True, tip="把这只从持仓里删掉，不按卖出算")
        self.btn_delete.clicked.connect(lambda: self._ask_delete(True))
        self.title_extra.addWidget(self.btn_delete)

        f = self.form
        self.stock = StockField(palette, store, self._quotes, _stock_items(store, self._quotes))
        self.stock.code_changed.connect(self._on_code)
        self.stock.status_changed.connect(self._refresh)
        self.stock.committed.connect(lambda: QTimer.singleShot(0, self.ed_shares.setFocus))
        f.add(_labeled("股票", self.stock), 2, ring=True)
        self.lbl_stock = _label("", "hint")
        f.add(self.lbl_stock, 5, indent=INDENT)

        self.shares_field = Field(palette)
        self.ed_shares = _bare_edit("持有多少股")
        self.ed_shares.setValidator(QDoubleValidator(0.0, 1e10, 2, self))
        self.shares_field.add(self.ed_shares, 1)
        self.shares_field.add(_label("股", "em"))
        self.ed_shares.textChanged.connect(self._refresh)
        f.add(_labeled("股数", self.shares_field), 10, ring=True)

        self.cost_field = Field(palette)
        self.ed_cost = _bare_edit("每股成本")
        self.ed_cost.setValidator(QDoubleValidator(-1e6, 1e6, 4, self))
        self.cost_field.add(self.ed_cost, 1)
        self.cost_field.add(_label("券商 App 上的成本价", "em"))
        self.ed_cost.textChanged.connect(self._refresh)
        f.add(_labeled("成本价", self.cost_field), 10, ring=True)

        self.chk_today = Toggle("这是今天买的（今日盈亏按成本算）", palette, switch_left=True)
        self.chk_today.toggled.connect(self._refresh)
        f.add(self.chk_today, 7, indent=INDENT)
        self.lbl_info = _label("只改持仓的股数和成本，不动现金，也不算买卖盈亏。真实的买卖请用「记一笔」，现金才对得上。", "hint", wrap=True)
        f.add(self.lbl_info, 4, indent=INDENT)

        self.summary = SummaryBox()
        f.add(self.summary, 12)
        self.lbl_status = _label("", "hint", wrap=True)
        self.status_row = f.add(self.lbl_status, 8)

        footer, self.btn_cancel, self.btn_ok = self._footer("保存", "primary")
        self.btn_ok.clicked.connect(self._confirm)
        f.add(footer, 13)

        if code:
            self.stock.set_code(code)
        self._on_code(self.stock.code)
        if code:
            self.ed_shares.setFocus()
            self.ed_shares.selectAll()
        else:
            self.stock.start_edit()

    def _held(self):
        return self.store.find(self.stock.code) if self.stock.code else None

    def _on_code(self, _code: str) -> None:
        self._ask_delete(False)
        h = self._held()
        self.set_title("修改持仓" if h else "录入已有持仓")
        self.btn_delete.setVisible(h is not None)
        if h is not None:
            self.ed_shares.setText(fmt.shares_text(h.shares))
            self.ed_cost.setText(f"{h.cost:.4f}".rstrip("0").rstrip("."))
            self._prefilled_for = h.code
        elif self._prefilled_for:
            self.ed_shares.clear()
            self.ed_cost.clear()
            self._prefilled_for = ""
        self._refresh()

    def _refresh(self, *_a: object) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            self._refresh_inner()
        finally:
            self._busy = False

    def _refresh_inner(self) -> None:
        pal, m = self.pal, self._m
        code = self.stock.code
        q = self.stock.quote()
        h = self._held()
        if code and self.stock.status == "failed":
            _set_hint(self.lbl_stock, f"{self.stock.fail_text}，不影响录入", "hintWarn")
        elif code:
            parts = []
            if q is not None:
                parts.append(f"现价 {q.price:.{q.precision}f}")
            elif self.stock.status == "pending":
                parts.append("正在查现价…")
            parts.append(f"现在持有 {m(fmt.shares_text(h.shares))} 股 · 成本 {_cost(h.cost)}" if h else "还没持有")
            _set_hint(self.lbl_stock, " · ".join(parts))
        else:
            _set_hint(self.lbl_stock, "可以输代码或名称，也可以点右边从持仓和自选里选")
        self.ed_cost.setPlaceholderText(f"现价 {q.price:.{q.precision}f}" if q else "每股成本")

        if self._confirming:
            return

        s_txt, c_txt = self.ed_shares.text().strip(), self.ed_cost.text().strip()
        shares, cost = _num(s_txt), _num(c_txt)
        msg, kind, ok = "", "hint", False
        warn_field: Optional[Field] = None
        if not code:
            if self.stock.edit.text().strip():
                msg, kind, warn_field = "认不出这个代码，请输入 6 位数字代码", "hintWarn", self.stock
            else:
                msg = "先选一只股票。"
        elif shares is None:
            msg, kind = ("股数要填数字", "hintWarn") if s_txt else ("填上持有的股数。", "hint")
            warn_field = self.shares_field if s_txt else None
        elif shares <= 0:
            msg, kind, warn_field = ("股数要大于 0。要清掉这只，点右上角的“删除这只持仓”。" if h else "股数要大于 0"), "hintWarn", self.shares_field
        elif cost is None:
            msg, kind = ("成本价要填数字", "hintWarn") if c_txt else ("填上成本价（券商 App 里的“成本”或“摊薄成本”）。", "hint")
            warn_field = self.cost_field if c_txt else None
        else:
            ok = True
            if h and abs(h.shares - shares) < 1e-6 and abs(h.cost - cost) < 1e-6 and not self.chk_today.isChecked():
                msg = "和现在的一样，没有要改的。"
        for fld in (self.stock, self.shares_field, self.cost_field):
            fld.set_warn(fld is warn_field)

        rows: List[Tuple[str, str, Optional[str]]] = []
        sh_after = m(fmt.shares_text(shares)) if ok else "--"
        cost_after = _cost(cost) if ok else "--"
        if h:
            rows.append(("持仓", f"{m(fmt.shares_text(h.shares))}{ARROW}{sh_after} 股", None))
            rows.append(("成本价", f"{_cost(h.cost)}{ARROW}{cost_after}", None))
        else:
            rows.append(("持仓", f"{sh_after} 股", None))
            rows.append(("成本价", cost_after, None))
        rows.append(("现金", "不变", pal.t2))
        if ok and q is not None and shares and cost is not None:
            pnl = (q.price - cost) * shares
            pct = f"  {fmt.signed_pct((q.price / cost - 1) * 100)}" if cost > 0 else ""
            rows.append(("按现价算持仓盈亏", f"{m(fmt.signed_money(pnl))}{pct}", pnl_color(pnl, pal)))
        self.summary.set_rows(rows)
        self.btn_ok.setEnabled(ok)
        _set_hint(self.lbl_status, msg, kind)
        self.status_row.setVisible(bool(msg))

    def _ask_delete(self, on: bool) -> None:
        """删除要再确认一次：底部按钮换成“先不删 / 确认删除”。"""
        if on == self._confirming:
            return
        self._confirming = on
        try:
            self.btn_ok.clicked.disconnect()
            self.btn_cancel.clicked.disconnect()
        except (RuntimeError, TypeError):
            pass
        if on:
            name = _disp_name(self.pal, self.stock.code, self.stock.name())
            _set_hint(self.lbl_status, f"确定删除 {name} 吗？删除后它不再算在持仓里，现金不变，也不按卖出算盈亏。删错了可以在账本里撤销。", "hintWarn")
            self.status_row.show()
            self.btn_cancel.setText("先不删")
            self.btn_cancel.clicked.connect(lambda: self._ask_delete(False))
            self.btn_ok.setText("确认删除")
            self.btn_ok.setObjectName("dangerFill")
            self.btn_ok.setEnabled(True)
            self.btn_ok.clicked.connect(self._delete)
            self.btn_delete.hide()
        else:
            self.btn_cancel.setText("取消")
            self.btn_cancel.clicked.connect(self.reject)
            self.btn_ok.setText("保存")
            self.btn_ok.setObjectName("primary")
            self.btn_ok.clicked.connect(self._confirm)
            self.btn_delete.setVisible(self._held() is not None)
            self._refresh()
        _repolish(self.btn_ok)

    def _delete(self) -> None:
        code = self.stock.code
        name = self.stock.name()
        try:
            removed = self.store.remove_position(code, name)
        except ValueError as exc:
            _set_hint(self.lbl_status, str(exc), "hintWarn")
            return
        self.message = f"已删除{name or code[2:]}（没有按卖出算）" if removed else "这只已经不在持仓里了"
        self.accept()

    def _confirm(self) -> None:
        self._refresh()
        if not self.btn_ok.isEnabled():
            return
        code = self.stock.code
        shares = _num(self.ed_shares.text()) or 0.0
        cost = _num(self.ed_cost.text()) or 0.0
        try:
            self.message = self.store.set_position(code, shares, cost, name=self.stock.name(), today_flag=self.chk_today.isChecked())
        except ValueError as exc:
            _set_hint(self.lbl_status, str(exc), "hintWarn")
            self.status_row.show()
            return
        self.accept()


# ====================================================================== 预警


class AlertDialog(_Dialog):
    """一只股票的预警：涨到 / 跌到某个价，或者涨跌幅超过多少。.message 是结果说明。

    保存时把 store.config.alerts 里这只股票的规则换成新的（每种条件一条 PriceAlert，关掉的那条 enabled=False，
    保留数值方便下次打开），然后 store.save_config()。"""

    KINDS = (("high", "价格涨到", "元"), ("low", "价格跌到", "元"), ("pct", "涨跌幅超过", "%"))

    def __init__(self, store: Store, quotes: Dict[str, Quote], palette: Palette, code: str, parent: Optional[QWidget] = None, brief: Optional[dict] = None) -> None:
        super().__init__(palette, "预警", parent)
        self.store = store
        self.code = code
        self._quotes: Dict[str, Quote] = dict(quotes or {})
        existing = [a for a in rules_now(store.config.alerts, {}) if a.code == code and (a.high_price or a.low_price or a.pct_limit)]
        live = next((a for a in rules_now([], brief or {}) if a.code == code and a.high_price and a.low_price), None)

        self.title_extra.addStretch(1)
        self.btn_clear = _link("全部关掉", danger=True, tip="删掉这只股票的所有预警")
        self.btn_clear.clicked.connect(self._clear)
        self.btn_clear.setVisible(bool(existing))
        self.title_extra.addWidget(self.btn_clear)

        f = self.form
        self.qcard = QuoteCard(palette)
        f.add(self.qcard, 2)

        self.rows: Dict[str, Tuple[Toggle, Field, QLineEdit, QLabel]] = {}
        for i, (kind, text, _unit) in enumerate(self.KINDS):
            tog = Toggle(text, palette, switch_left=True)
            tog.setFixedWidth(108)
            fld = Field(palette)
            ed = _bare_edit("")
            ed.setValidator(QDoubleValidator(0.0, 1e6, 3, self))
            fld.add(ed, 1)
            em = _label("", "em")
            fld.add(em)
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(RING, 0, 0, 0)
            h.setSpacing(GAP - RING)
            h.addWidget(tog)
            h.addWidget(fld, 1)
            f.add(row, 12 if i == 0 else 8, ring=True)
            self.rows[kind] = (tog, fld, ed, em)

        for a in existing:
            for kind, val in (("high", a.high_price), ("low", a.low_price), ("pct", a.pct_limit)):
                if val is not None:
                    tog, _fld, ed, _em = self.rows[kind]
                    ed.setText(f"{val:g}")
                    tog.setChecked(bool(a.enabled) or tog.isChecked())

        info = "交易时间里跟着行情检查，同一个条件一天只提醒一次。提醒条的标题可以在设置里改成不显眼的字。"
        if live is not None:
            d = price_digits(code)
            info += f"涨到和跌到不填的话，用云端跟着行情算的箱体，现在是 {live.low_price:.{d}f} 到 {live.high_price:.{d}f}。"
        self.lbl_info = _label(info, "hint", wrap=True)
        f.add(self.lbl_info, 10)
        self.lbl_status = _label("", "hint", wrap=True)
        self.status_row = f.add(self.lbl_status, 6)
        footer, _c, self.btn_ok = self._footer("保存", "primary")
        self.btn_ok.clicked.connect(self._confirm)
        f.add(footer, 13)

        for kind, (tog, _fld, ed, _em) in self.rows.items():
            tog.toggled.connect(lambda on, k=kind: self._on_toggle(k, on))
            ed.textEdited.connect(lambda _t, k=kind: self._on_edit(k))
            ed.textChanged.connect(self._refresh)

        self._lookup_failed = False
        self.lookup = QuoteLookup(parent=self)
        self.lookup.found.connect(self._on_found)
        self.lookup.failed.connect(self._on_lookup_failed)
        if code not in self._quotes:
            self.lookup.lookup(code)
        self._refresh()

    def _name(self) -> str:
        return _known_name(self.store, self._quotes, self.code)

    def _on_found(self, code: str, quote: object) -> None:
        if isinstance(quote, Quote):
            self._quotes[code] = quote
        self._refresh()

    def _on_lookup_failed(self, _msg: str) -> None:
        self._lookup_failed = True
        self._refresh()

    def _quote(self) -> Optional[Quote]:
        return self._quotes.get(self.code)

    def _suggest(self, kind: str) -> str:
        q = self._quote()
        if kind == "pct":
            return "3"
        if q is None or q.price <= 0:
            return ""
        v = q.price * (1.05 if kind == "high" else 0.95)
        return f"{v:.{q.precision}f}"

    def _on_toggle(self, kind: str, on: bool) -> None:
        _tog, _fld, ed, _em = self.rows[kind]
        if on and not ed.text().strip():
            ed.setText(self._suggest(kind))
            ed.setFocus()
            ed.selectAll()
        self._refresh()

    def _on_edit(self, kind: str) -> None:
        tog, _fld, ed, _em = self.rows[kind]
        if ed.text().strip() and not tog.isChecked():
            tog.blockSignals(True)
            tog.setChecked(True)
            tog.blockSignals(False)
            tog.update()

    def _collect(self) -> Tuple[List[PriceAlert], str, Optional[str]]:
        """返回 (规则, 问题说明, 有问题的条件)。"""
        out: List[PriceAlert] = []
        vals: Dict[str, Optional[float]] = {}
        for kind, text, _unit in self.KINDS:
            tog, _fld, ed, _em = self.rows[kind]
            txt = ed.text().strip()
            v = _num(txt)
            if tog.isChecked():
                if v is None:
                    return [], f"“{text}”要填一个数", kind
                if v <= 0:
                    return [], f"“{text}”要大于 0", kind
                if kind == "pct" and v >= 100:
                    return [], "涨跌幅要小于 100%", kind
            vals[kind] = v if (v is not None and v > 0) else None
            if vals[kind] is not None:
                out.append(
                    PriceAlert(
                        code=self.code,
                        enabled=tog.isChecked(),
                        high_price=vals[kind] if kind == "high" else None,
                        low_price=vals[kind] if kind == "low" else None,
                        pct_limit=vals[kind] if kind == "pct" else None,
                    )
                )
        hi_on = self.rows["high"][0].isChecked()
        lo_on = self.rows["low"][0].isChecked()
        if hi_on and lo_on and vals["high"] is not None and vals["low"] is not None and vals["low"] >= vals["high"]:
            return [], "“跌到”的价格要比“涨到”的低", "low"
        return out, "", None

    def _refresh(self, *_a: object) -> None:
        pal = self.pal
        q = self._quote()
        tags = ["持仓"] if self.store.find(self.code) else (["自选"] if self.code in self.store.config.watchlist else [])
        note = "" if q else ("查不到行情" if self._lookup_failed else "正在查现价…")
        self.qcard.set_quote(self.code, self._name(), q, tags, note=note)
        for kind, _text, unit in self.KINDS:
            tog, fld, ed, em = self.rows[kind]
            v = _num(ed.text())
            extra = ""
            if q is not None and q.price > 0 and v is not None and v > 0 and kind != "pct":
                diff = (v / q.price - 1) * 100
                extra = f" · 比现价{'高' if diff >= 0 else '低'} {abs(diff):.1f}%"
            elif kind == "pct" and q is not None:
                extra = f" · 今天 {fmt.signed_pct(q.change_pct)}"
            em.setText(unit + extra)
            ed.setPlaceholderText(self._suggest(kind) or "")
            style = "" if tog.isChecked() else f"color: {pal.t3};"
            if ed.styleSheet() != style:
                ed.setStyleSheet(style)
        _alerts, msg, bad = self._collect()
        for kind, (_t, fld, _e, _m) in self.rows.items():
            fld.set_warn(kind == bad)
        self.btn_ok.setEnabled(not msg)
        _set_hint(self.lbl_status, msg, "hintWarn")
        self.status_row.setVisible(bool(msg))

    def _save(self, alerts: List[PriceAlert]) -> None:
        cfg = self.store.config
        cfg.alerts = [a for a in cfg.alerts if a.code != self.code] + alerts
        self.store.save_config()

    def _clear(self) -> None:
        self._save([])
        name = _disp_name(self.pal, self.code, self._name())
        self.message = f"已删掉{name}的预警"
        self.accept()

    def _confirm(self) -> None:
        alerts, msg, _bad = self._collect()
        if msg:
            self._refresh()
            return
        self._save(alerts)
        on = sum(1 for a in alerts if a.enabled)
        name = _disp_name(self.pal, self.code, self._name())
        self.message = f"{name}设了 {on} 个预警" if on else f"{name}的预警都关了"
        self.accept()


# ====================================================================== 加自选


class WatchDialog(_Dialog):
    """加自选：输代码，自动查出名称和价格，点“加入自选”。.added_code 是加进去的规范代码（没加为 ""）。"""

    def __init__(self, store: Store, quotes: Dict[str, Quote], palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(palette, "加自选", parent)
        self.store = store
        self.added_code = ""
        self._quotes: Dict[str, Quote] = dict(quotes or {})

        f = self.form
        self.stock = StockField(palette, store, self._quotes, [], placeholder="输入 6 位代码，如 600519")
        self.stock.code_changed.connect(self._refresh)
        self.stock.status_changed.connect(self._refresh)
        self.stock.committed.connect(self._confirm)
        f.add(_labeled("股票", self.stock), 2, ring=True)
        self.qcard = QuoteCard(palette)
        f.add(self.qcard, 10)
        self.lbl_status = _label("", "hint", wrap=True)
        self.status_row = f.add(self.lbl_status, 8)
        footer, _c, self.btn_ok = self._footer("加入自选", "primary")
        self.btn_ok.clicked.connect(self._confirm)
        f.add(footer, 13)
        self._refresh()
        self.stock.start_edit()

    def _refresh(self, *_a: object) -> None:
        code = self.stock.code
        q = self.stock.quote()
        msg, kind, ok = "", "hint", False
        if not code:
            typed = self.stock.edit.text().strip()
            self.qcard.set_message("认不出这个代码，请输入 6 位数字代码" if typed else "输入代码后自动查名称和价格", warn=bool(typed))
        else:
            tags = []
            held = self.store.find(code) is not None
            watched = code in self.store.config.watchlist
            if held:
                tags.append("持仓里有")
            if watched:
                tags.append("已在自选")
            if self.stock.status == "failed":
                if self.stock.network_error:
                    self.qcard.set_quote(code, self.stock.name(), None, tags, note="暂时查不到行情")
                    msg, kind, ok = "连不上行情服务器，确认代码没错的话也可以先加进去。", "hintWarn", not watched
                else:
                    self.qcard.set_message(self.stock.fail_text, warn=True)
            elif q is None:
                self.qcard.set_quote(code, self.stock.name(), None, tags, note="正在查…")
            else:
                self.qcard.set_quote(code, self.stock.name(), q, tags)
                ok = not watched
            if watched:
                msg, kind = "这只已经在自选里了。", "hint"
            elif held and ok:
                msg = "你持有这只，持仓列表里已经能看到；加进自选后两边都有。"
        self.btn_ok.setEnabled(ok)
        _set_hint(self.lbl_status, msg, kind)
        self.status_row.setVisible(bool(msg))

    def _confirm(self) -> None:
        self._refresh()
        if not self.btn_ok.isEnabled():
            return
        code = self.stock.code
        self.store.add_watch(code)
        self.added_code = code
        name = _disp_name(self.pal, code, self.stock.name())
        self.message = f"已把{name}加进自选"
        self.accept()


# ====================================================================== 批量改成本


class BatchEditDialog(_Dialog):
    """对着手机同花顺的「持仓」页，一次改好所有持仓的股数、成本价，以及现金（可用资金）。
    只记真正改了的：每只改一条“改持仓”，现金改一条“对账”，都不按买卖算。"""

    def __init__(self, store: Store, quotes: Dict[str, Quote], palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(palette, "批量改成本", parent)
        self.store = store
        self.quotes = quotes
        f = self.form
        f.add(_label("打开手机同花顺「交易 → 持仓」，把每只的成本价（股数有变化也一起）照着填，再填上可用资金。没改的不会记。", "hint", wrap=True), 2)

        box = QFrame()
        box.setObjectName("group")
        grid = QGridLayout(box)
        grid.setContentsMargins(12, 8, 12, 10)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(0)
        for col, text in ((1, "股数"), (2, "成本价")):
            h = _label(text, "hint")
            h.setContentsMargins(RING + 2, 0, 0, 2)
            grid.addWidget(h, 0, col)
        self.rows: List[Tuple[str, str, QLineEdit, QLineEdit, Field, Field, float, float]] = []
        for i, h in enumerate(self.store.holdings, start=1):
            name = _disp_name(palette, h.code, self.store.name_of(h.code))
            lbl = _label(f"{name}  <span style='color:{palette.t3}; font-size:11px'>{h.code[2:]}</span>", "plain", rich=True)
            lbl.setTextFormat(Qt.RichText)
            sh_f = Field(palette, height=30, on_group=True)
            sh_e = _bare_edit("", "small")
            sh_e.setValidator(QDoubleValidator(0.0, 1e9, 0, self))
            sh_e.setText(fmt.shares_text(h.shares))
            sh_f.add(sh_e, 1)
            sh_f.setFixedWidth(82)
            co_f = Field(palette, height=30, on_group=True)
            co_e = _bare_edit("", "small")
            co_e.setValidator(QDoubleValidator(-1e6, 1e6, 4, self))
            co_e.setText(f"{h.cost:.3f}")
            co_f.add(co_e, 1)
            co_f.setFixedWidth(96)
            for e in (sh_e, co_e):
                e.textChanged.connect(lambda _t: self._update())
            grid.addWidget(lbl, i, 0)
            grid.addWidget(sh_f, i, 1)
            grid.addWidget(co_f, i, 2)
            self.rows.append((h.code, name, sh_e, co_e, sh_f, co_f, h.shares, h.cost))
        grid.setColumnStretch(0, 1)
        if not self.rows:
            grid.addWidget(_label("还没有持仓。", "hint"), 1, 0, 1, 3)
        if len(self.rows) > 8:  # 持仓多就滚动
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setFrameShape(QFrame.NoFrame)
            area.setWidget(box)
            area.setFixedHeight(8 * 36 + 30)
            f.add(area, 10)
        else:
            f.add(box, 10)

        st = self.store.state
        self.cash_before = st.cash if st.cash_known else None
        cash_f = Field(palette, height=34)
        self.cash_edit = _bare_edit("不填就不改", "")
        self.cash_edit.setValidator(QDoubleValidator(-1e12, 1e12, 2, self))
        if self.cash_before is not None:
            self.cash_edit.setText(f"{self.cash_before:.2f}")
        self.cash_edit.textChanged.connect(lambda _t: self._update())
        cash_f.add(self.cash_edit, 1)
        cash_f.add(_label("元", "unit"))
        f.add(_labeled("现金", cash_f), 12, ring=True)
        f.add(_label("手机上「持仓」页顶部的「可用」或「可用资金」。", "hint", wrap=True), 4)

        self.lbl_status = _label("", "hint", wrap=True)
        f.add(self.lbl_status, 8)
        footer, _c, self.btn_ok = self._footer("保存", "primary")
        self.btn_ok.clicked.connect(self._save)
        f.add(footer, 12)
        self._update()

    @staticmethod
    def _val(e: QLineEdit) -> Optional[float]:
        t = e.text().replace(",", "").strip()
        try:
            return float(t) if t else None
        except ValueError:
            return None

    def _changes(self) -> Tuple[List[Tuple[str, str, float, float]], Optional[float], str]:
        """（要改的持仓, 新现金或 None, 出错说明）"""
        out, err = [], ""
        for code, name, sh_e, co_e, sh_f, co_f, old_sh, old_cost in self.rows:
            sh, co = self._val(sh_e), self._val(co_e)
            sh_f.set_warn(sh is None or sh < 0)
            co_f.set_warn(co is None)
            if sh is None or sh < 0 or co is None:
                err = err or f"{name} 的股数或成本价没填对"
                continue
            if abs(sh - old_sh) > 1e-6 or abs(co - old_cost) > 0.0005:
                out.append((code, name, sh, co))
        cash = self._val(self.cash_edit)
        if cash is not None and self.cash_before is not None and abs(cash - self.cash_before) < 0.005:
            cash = None
        return out, cash, err

    def _update(self) -> None:
        changes, cash, err = self._changes()
        if err:
            _set_hint(self.lbl_status, err, "hintWarn")
        elif not changes and cash is None:
            _set_hint(self.lbl_status, "还没改动。", "hint")
        else:
            parts = []
            if changes:
                parts.append(f"改 {len(changes)} 只")
                if any(sh <= 0 for _c, _n, sh, _co in changes):
                    parts.append("股数填 0 的会从持仓删掉")
            if cash is not None:
                parts.append(f"现金改成 {fmt.money(cash)}")
            _set_hint(self.lbl_status, "保存后" + "，".join(parts) + "。不算买卖，操作记录里会留下记录。", "hint")
        self.btn_ok.setEnabled(not err and (bool(changes) or cash is not None))

    def _save(self) -> None:
        changes, cash, err = self._changes()
        if err:
            return
        failed = []
        for code, name, sh, co in changes:
            try:
                if sh <= 0:
                    self.store.remove_position(code, name=name)
                else:
                    self.store.set_position(code, sh, co, name=name, note="批量改成本")
            except ValueError as exc:
                failed.append(f"{name}：{exc}")
        if cash is not None:
            try:
                self.store.set_account(cash=round(cash, 2), note="按手机同花顺对账")
            except ValueError as exc:
                failed.append(f"现金：{exc}")
        if failed:
            _set_hint(self.lbl_status, "有几项没改成：" + "；".join(failed[:3]), "hintWarn")
            return
        bits = []
        if changes:
            bits.append(f"改了 {len(changes)} 只的持仓")
        if cash is not None:
            bits.append("现金已更新")
        self.message = "，".join(bits)
        self.accept()


# ====================================================================== 从同花顺同步持仓


class SyncDialog(_Dialog):
    """把同花顺持仓页复制过来的表格粘进来，按里面的股数和成本价一次性改好本地持仓（不动现金）。"""

    ACTION_LABEL = {"add": "新增", "change": "改", "same": "不变", "remove": "同花顺里没有"}

    def __init__(self, store: Store, quotes: Dict[str, Quote], palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(palette, "从同花顺同步持仓", parent)
        self.store = store
        self.quotes = quotes
        self.changes: List = []
        f = self.form
        f.add(_label("在同花顺的持仓页按 Ctrl+A 全选、Ctrl+C 复制，粘到下面。只认代码、股数和成本价，其他列不用管。", "hint", wrap=True), 2)
        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText("证券代码  证券名称  股票余额  可用余额  成本价 …\n600900  长江电力  1500  1500  27.554 …")
        self.edit.setFixedHeight(104)
        self.edit.setLineWrapMode(QPlainTextEdit.NoWrap)  # 一行一只，横着滚，表格不会被折乱
        self.edit.setTabStopDistance(64)
        self.edit.textChanged.connect(self._refresh)
        f.add(self.edit, 8)
        self.lbl_preview = _label("", "plain", wrap=True, rich=True)
        self.lbl_preview.setTextFormat(Qt.RichText)
        f.add(self.lbl_preview, 10)
        self.tog_remove = Toggle("同花顺里没有的，从持仓删掉", palette, switch_left=True, tip="粘的是完整持仓时打开：已经卖光的会从这里删掉（不按卖出算）")
        self.tog_remove.setChecked(True)
        self.tog_remove.toggled.connect(lambda _on: self._refresh())
        f.add(self.tog_remove, 6)
        self.lbl_status = _label("", "hint", wrap=True)
        f.add(self.lbl_status, 6)
        footer, _c, self.btn_ok = self._footer("同步", "primary")
        self.btn_ok.clicked.connect(self._apply)
        f.add(footer, 12)
        self._style_edit()
        self._refresh()

    def _style_edit(self) -> None:
        p = self.pal
        self.edit.setStyleSheet(
            f"QPlainTextEdit {{ background: {p.bg2}; border: 1px solid {p.line}; border-radius: 10px; padding: 6px 8px;"
            f" color: {p.t1}; font-family: {UI_FONT_CSS}; font-size: 12px; }}"
            f"QPlainTextEdit:focus {{ border: 1px solid {p.accent}; }}"
        )

    def set_palette(self, pal: Palette) -> None:  # 换主题时由 _Dialog.apply_palette 调用
        self._style_edit()

    def _refresh(self) -> None:
        from app.sync import diff_holdings, parse_holdings_text

        p = self.pal
        rows, problems = parse_holdings_text(self.edit.toPlainText())
        names = {h.code: self.store.name_of(h.code) for h in self.store.holdings}
        for code, q in self.quotes.items():
            names.setdefault(code, q.name)
        self.changes = diff_holdings(rows, self.store.holdings, names)
        remove = self.tog_remove.isChecked()
        todo = [c for c in self.changes if c.action in ("add", "change") or (c.action == "remove" and remove)]
        lines = []
        colors = {"add": p.accent, "change": p.warn, "same": p.t3, "remove": p.down if remove else p.t3}
        for c in self.changes[:10]:
            name = _disp_name(p, c.code, c.name or c.code[2:])
            if c.action == "remove":
                what = "删掉" if remove else "保留"
                detail = f"{fmt.shares_text(c.old_shares)} 股 → {what}"
            elif c.action == "change":
                parts = []
                if abs(c.old_shares - c.shares) > 1e-6:
                    parts.append(f"{fmt.shares_text(c.old_shares)}→{fmt.shares_text(c.shares)} 股")
                if abs(c.old_cost - c.cost) > 0.0005:
                    parts.append(f"成本 {c.old_cost:.3f}→{c.cost:.3f}")
                detail = " · ".join(parts)
            else:
                detail = f"{fmt.shares_text(c.shares)} 股 / {c.cost:.3f}"
            lines.append(
                f"<tr><td style='color:{colors[c.action]}; padding-right:8px'>{self.ACTION_LABEL[c.action]}</td>"
                f"<td style='color:{p.t1}; padding-right:8px'>{name}</td>"
                f"<td style='color:{p.t2}; font-family:Bahnschrift'>{detail}</td></tr>"
            )
        more = len(self.changes) - 10
        html = f"<table cellspacing='0' cellpadding='2'>{''.join(lines)}</table>" if lines else ""
        if more > 0:
            html += f"<div style='color:{p.t3}'>还有 {more} 只…</div>"
        self.lbl_preview.setText(html)
        self.lbl_preview.setVisible(bool(lines))
        self.tog_remove.setVisible(any(c.action == "remove" for c in self.changes) and bool(rows))
        if not self.edit.toPlainText().strip():
            _set_hint(self.lbl_status, "", "hint")
        elif not rows:
            _set_hint(self.lbl_status, "没认出持仓：要连表头一起复制（有“证券代码”“股票余额”“成本价”这些列）。", "hintWarn")
        elif problems:
            _set_hint(self.lbl_status, "；".join(problems[:3]), "hintWarn")
        elif not todo:
            _set_hint(self.lbl_status, "和现在的持仓一样，不用改。", "hint")
        else:
            _set_hint(self.lbl_status, f"同步后改 {len(todo)} 只。只改股数和成本价，不动现金；操作记录里会留下“改持仓”。", "hint")
        self.btn_ok.setEnabled(bool(todo))

    def _apply(self) -> None:
        remove = self.tog_remove.isChecked()
        done, failed = 0, []
        for c in self.changes:
            try:
                if c.action in ("add", "change"):
                    self.store.set_position(c.code, c.shares, c.cost, name=c.name, note="从同花顺同步")
                    done += 1
                elif c.action == "remove" and remove:
                    self.store.remove_position(c.code, name=c.name)
                    done += 1
            except ValueError as exc:
                failed.append(f"{c.name or c.code[2:]}：{exc}")
        if failed:
            _set_hint(self.lbl_status, "有几只没改成：" + "；".join(failed[:3]), "hintWarn")
            self._refresh()
            return
        self.message = f"已按同花顺同步 {done} 只持仓"
        self.accept()


# ====================================================================== 设置


class SettingsDialog(_Dialog):
    """设置：外观 / 习惯 / 费率 / 数据 四页，一次只显示一页。

    在 store.config 的副本上改。主题、球的样式、透明度一改就发 preview(AppSettings)，方便界面马上预览；
    点“取消”或关掉时再发一次 preview(原来的设置) 让界面恢复。
    点“保存”后 .result_config 是改好的 AppConfig（控制器自己 store.replace_config 并处理开机自启、老板键）；
    取消时 .result_config 为 None。
    在“数据”页导入了备份时，弹窗直接关闭：.imported = True，.result_config = None，数据已经在 store 里换好了。"""

    preview = Signal(object)

    PAGES = (("look", "外观"), ("habit", "习惯"), ("cloud", "云端"), ("data", "数据"))  # 费率平时不用改，收在“数据”页里
    REFRESH = (0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0)
    TOGGLES = (
        ("hover_expand", "鼠标移上去就展开", "鼠标停在球上就弹出面板，不用点"),
        ("click_outside_collapse", "点外面自动收起", "点面板以外的地方，面板自动收起来"),
        ("edge_hide", "靠边自动半隐藏", "把球拖到屏幕左、右或上边，只露出一小半，鼠标碰到再滑出来"),
        ("always_on_top", "总在最前", "悬浮窗总是盖在别的窗口上面"),
        ("lock_position", "锁定位置", "防止误拖动球"),
        ("auto_hide_closed", "休市自动隐藏", "不在交易时间就自动藏起来，按老板键叫出"),
        ("auto_start", "开机自动启动", "开机后自动打开悬浮窗"),
        ("hide_from_capture", "截图共享时隐身", "截图、录屏、开会共享屏幕时悬浮窗不出现；自己屏幕上照常显示（你自己也截不到它）"),
        ("move_alert", "异动提醒", "持仓和自选里几分钟内急涨急跌、碰到涨跌停，就弹一条提醒"),
        ("alert_sound", "提醒声音", "预警弹出时响一声"),
        ("show_indices", "显示指数", "面板上显示大盘指数"),
        ("show_market_volume", "显示两市量能", "在指数下方显示沪深两市成交额、较昨日同期放缩量与全天预估"),
    )
    FEE_GROUPS = (
        ("股票", "印花税只在卖出时收", (
            ("stock_commission_rate", "佣金", True),
            ("stock_min_commission", "最低", False),
            ("stock_transfer_rate", "过户费", True),
            ("stock_stamp_tax_rate", "印花税", True),
        )),
        ("场内基金", "ETF、LOF", (
            ("etf_commission_rate", "佣金", True),
            ("etf_min_commission", "最低", False),
        )),
        ("可转债", "", (
            ("sh_bond_commission_rate", "沪市", True),
            ("sz_bond_commission_rate", "深市", True),
            ("bond_min_commission", "最低", False),
        )),
    )
    INDEX_LABELS = {"300": "沪深300", "1000": "中证1000"}

    def __init__(self, store: Store, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(palette, "设置", parent)
        self.store = store
        self.result_config: Optional[AppConfig] = None
        self.imported = False
        self._orig = copy.deepcopy(store.config.settings)
        self._cfg: AppConfig = copy.deepcopy(store.config)
        self._previewed = False
        self._import_path: Optional[Path] = None

        self.tabs = SegBar(self.PAGES, palette)
        self.tabs.changed.connect(self._show_page)
        self.title_extra.addSpacing(6)
        self.title_extra.addWidget(self.tabs)
        self.title_extra.addStretch(1)
        self.body.setContentsMargins(PADX - RING, 8, PADX - RING, 14)

        self.pages: Dict[str, QWidget] = {}
        for key, _label_text in self.PAGES:
            page = QWidget()
            v = QVBoxLayout(page)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(0)
            self.body.addWidget(page)
            self.pages[key] = page
            getattr(self, f"_build_{key}")(_Form(v))

        # 手续费率：平时不用改，在“数据”页底下点开
        data_lay = self.pages["data"].layout()
        self.fee_toggle = QPushButton("手续费率（一般不用改）  ▸")
        self.fee_toggle.setObjectName("link")
        self.fee_toggle.setCursor(Qt.PointingHandCursor)
        self.fee_toggle.setAutoDefault(False)
        self.fee_toggle.clicked.connect(lambda: self._show_fees(not self.fee_box.isVisible()))
        self.fee_box = QWidget()
        fv = QVBoxLayout(self.fee_box)
        fv.setContentsMargins(0, 0, 0, 0)
        fv.setSpacing(0)
        self._build_fee(_Form(fv))
        self.fee_box.hide()
        data_lay.addSpacing(10)
        data_lay.addWidget(self.fee_toggle, 0, Qt.AlignLeft)
        data_lay.addSpacing(4)
        data_lay.addWidget(self.fee_box)

        self.form = _Form(self.body)
        self.form.prev_ring = False
        self.lbl_status = _label("", "hint", wrap=True)
        self.status_row = self.form.add(self.lbl_status, 10)
        self.status_row.hide()
        footer, _c, self.btn_ok = self._footer("保存", "primary")
        self.btn_ok.clicked.connect(self._save)
        self.form.add(footer, 14)
        self._show_page("look")

    @property
    def s(self):
        return self._cfg.settings

    # ---------- 页 ----------

    def _show_fees(self, show: bool) -> None:
        self.fee_box.setVisible(show)
        self.fee_toggle.setText(f"手续费率（一般不用改）  {'▾' if show else '▸'}")
        self.adjustSize()

    def _show_page(self, key: str) -> None:
        for k, page in self.pages.items():
            page.setVisible(k == key)
        self.tabs.set_current(key)
        self._status("")

    def _status(self, text: str, kind: str = "hint") -> None:
        _set_hint(self.lbl_status, text, kind)
        self.status_row.setVisible(bool(text))

    def _section(self, text: str, note: str = "") -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        h.addWidget(_label(text, "section"))
        h.addStretch(1)
        if note:
            h.addWidget(_label(note, "em"))
        return w

    def _group(self, margins=(12, 8, 12, 8)) -> Tuple[QFrame, QVBoxLayout]:
        g = QFrame()
        g.setObjectName("group")
        v = QVBoxLayout(g)
        v.setContentsMargins(*margins)
        v.setSpacing(0)
        return g, v

    # 外观
    def _build_look(self, f: _Form) -> None:
        f.add(self._section("主题"), 0)
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        self.theme_group = QButtonGroup(self)
        self.theme_cards: Dict[str, ThemeCard] = {}
        for key in ("dark", "light", "stealth"):
            card = ThemeCard(key, self.pal)
            card.setChecked(key == self.s.theme)
            self.theme_group.addButton(card)
            card.clicked.connect(lambda _c=False, k=key: self._set_theme(k))
            h.addWidget(card, 1)
            self.theme_cards[key] = card
        f.add(row, 8)

        f.add(self._section("球的样式", "红涨绿跌，越满涨跌越多"), 16)
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        self.orb_group = QButtonGroup(self)
        self.orb_cards: List[OrbCard] = []
        for style in ORB_STYLES:
            card = OrbCard(style, self.pal)
            card.quiet = self.s.orb_quiet
            card.setChecked(style == self.s.orb_style)
            self.orb_group.addButton(card)
            card.clicked.connect(lambda _c=False, st=style: self._set_orb(st))
            h.addWidget(card, 1)
            self.orb_cards.append(card)
        f.add(row, 8)

        # 上班看盘不扎眼的几个开关
        g, v = self._group((12, 4, 12, 6))
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(0)
        self.look_toggles: Dict[str, Toggle] = {}
        looks = (
            ("orb_small", "小号球", "46 像素；关掉是原来的 60 像素"),
            ("orb_quiet", "低调配色", "球上只有数字带淡淡的红绿，不铺色块"),
            ("orb_idle_fade", "平时半透明", "鼠标不在球上时淡一半，靠近才变实"),
            ("panel_quiet", "点开是精简清单", "一行一只、颜色很淡，适合上班看；清单底部能切到完整面板"),
        )
        for i, (attr, text, tip) in enumerate(looks):
            t = Toggle(text, self.pal, tip=tip)
            checked = {"orb_small": self.s.orb_size < 53, "panel_quiet": self.s.panel_mode != "full"}.get(attr)
            t.setChecked(bool(getattr(self.s, attr) if checked is None else checked))
            t.toggled.connect(lambda _on=False: self._on_look_toggle())
            grid.addWidget(t, i // 2, i % 2)
            self.look_toggles[attr] = t
        v.addLayout(grid)
        f.add(g, 10)

        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(10)
        h.addWidget(_label("透明度", "section"))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(60, 100)
        self.slider.setValue(int(round(max(0.6, min(1.0, self.s.opacity)) * 100)))
        self.slider.setCursor(Qt.PointingHandCursor)
        self.slider.valueChanged.connect(self._on_opacity)
        h.addWidget(self.slider, 1)
        self.lbl_opacity = _label(f"{self.slider.value()}%", "numValue")
        self.lbl_opacity.setFixedWidth(38)
        self.lbl_opacity.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h.addWidget(self.lbl_opacity)
        f.add(row, 18)
        f.add(_label("改了马上就能看到效果，点保存才会记住。", "hint", wrap=True), 12)

    def _emit_preview(self) -> None:
        self._previewed = True
        self.preview.emit(copy.deepcopy(self.s))

    def _set_theme(self, key: str) -> None:
        card = self.theme_cards.get(key)
        if card is not None and not card.isChecked():
            card.setChecked(True)
        if key == self.s.theme:
            return
        self.s.theme = key
        self.apply_palette(get_palette(key))
        self._emit_preview()

    def _set_orb(self, style: str) -> None:
        if style == self.s.orb_style:
            return
        self.s.orb_style = style
        self._emit_preview()

    def _on_look_toggle(self) -> None:
        t = self.look_toggles
        self.s.orb_size = 46 if t["orb_small"].isChecked() else 60
        self.s.orb_quiet = t["orb_quiet"].isChecked()
        self.s.orb_idle_fade = t["orb_idle_fade"].isChecked()
        self.s.panel_mode = "quiet" if t["panel_quiet"].isChecked() else "full"
        for card in self.orb_cards:
            card.quiet = self.s.orb_quiet
            card.update()
        self._emit_preview()

    def _on_opacity(self, v: int) -> None:
        self.lbl_opacity.setText(f"{v}%")
        self.s.opacity = v / 100.0
        self._emit_preview()

    def apply_palette(self, pal: Palette) -> None:
        super().apply_palette(pal)
        self.tabs.set_palette(pal)

    # 习惯
    def _small_field(self, w: QWidget, em: str = "") -> Field:
        fld = Field(self.pal, height=30, on_group=True)
        fld.add(w, 1)
        if em:
            fld.add(_label(em, "em"))
        return fld

    def _build_habit(self, f: _Form) -> None:
        g, v = self._group((12, 6, 12, 6))
        self.cmb_refresh = QComboBox()
        self.cmb_refresh.setObjectName("smallText")
        for sec in self.REFRESH:
            self.cmb_refresh.addItem(f"每 {sec:g} 秒", sec)
        cur = min(self.REFRESH, key=lambda x: abs(x - self.s.refresh_seconds))
        self.cmb_refresh.setCurrentIndex(self.REFRESH.index(cur))
        fld = self._small_field(self.cmb_refresh, "交易时间里")
        btn = IconButton("down", self.pal, "", QSize(20, 20))
        btn.clicked.connect(self.cmb_refresh.showPopup)
        fld.add(btn)
        v.addWidget(_labeled("刷新间隔", fld, label_w=70, name="cellLabel"))

        self.ed_hotkey = HotkeyEdit(self.s.boss_key or "Alt+Q")
        self.ed_hotkey.invalid.connect(lambda msg: self._status(msg, "hintWarn"))
        self.ed_hotkey.captured.connect(lambda key: self._status(f"老板键改成 {key}，保存后生效。", "hintOk"))
        v.addWidget(_labeled("老板键", self._small_field(self.ed_hotkey, "点一下，再按新组合键"), label_w=70, name="cellLabel"))

        self.ed_disguise = _bare_edit("留空就显示真实内容", "smallText")
        self.ed_disguise.setText(self.s.alert_disguise_title)
        v.addWidget(_labeled("提醒条标题", self._small_field(self.ed_disguise), label_w=70, name="cellLabel"))
        f.add(g, 0)

        g, v = self._group((12, 6, 12, 10))
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(2)
        self.toggles: Dict[str, Toggle] = {}
        for i, (attr, text, tip) in enumerate(self.TOGGLES):
            t = Toggle(text, self.pal, tip=tip)
            t.setChecked(bool(getattr(self.s, attr)))
            grid.addWidget(t, i // 2, i % 2)
            self.toggles[attr] = t
        v.addLayout(grid)
        self.index_chips = QWidget()
        ih = QGridLayout(self.index_chips)
        ih.setContentsMargins(0, 6, 0, 0)
        ih.setHorizontalSpacing(5)
        ih.setVerticalSpacing(5)
        self.index_btns: Dict[str, QPushButton] = {}
        for idx_i, (code, name, _st) in enumerate(AVAILABLE_INDICES):
            b = QPushButton(self.INDEX_LABELS.get(name, name))
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setChecked(code in self.s.indices)
            b.setCursor(Qt.PointingHandCursor)
            b.setFocusPolicy(Qt.NoFocus)
            b.setAutoDefault(False)
            b.setToolTip("面板上显示哪几个指数")
            ih.addWidget(b, idx_i // 4, idx_i % 4)
            self.index_btns[code] = b
        v.addWidget(self.index_chips)
        self.toggles["show_indices"].toggled.connect(self.index_chips.setEnabled)
        self.index_chips.setEnabled(self.s.show_indices)
        f.add(g, 10)
        f.add(_label("老板键随时按一下就藏起或叫出悬浮窗。提醒条标题是预警弹出时显示的标题，可以写成“日程提醒”这类不起眼的字。", "hint", wrap=True), 8)

    # 费率
    def _build_fee(self, f: _Form) -> None:
        f.add(_label("记一笔时按这些估算费用。和交割单对不上时，在账本里把那笔改成实际费用，可以顺手按它校准这里的数。", "hint", wrap=True), 0)
        self.fee_edits: Dict[str, Tuple[QLineEdit, bool, Field]] = {}
        rates = self.s.fee_rates
        for i, (title, note, fields) in enumerate(self.FEE_GROUPS):
            g, v = self._group((12, 8, 12, 9))
            v.addWidget(self._section(title, note))
            v.addSpacing(3)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(10)
            grid.setVerticalSpacing(0)
            for j, (attr, text, is_rate) in enumerate(fields):
                fld = Field(self.pal, height=30, on_group=True)
                ed = _bare_edit("", "small")
                ed.setValidator(QDoubleValidator(0.0, 10000.0, 4, self))
                val = getattr(rates, attr)
                ed.setText(self._rate_text(val * 10000 if is_rate else val))
                if is_rate:
                    fld.add(_label("万", "unit"))
                fld.add(ed, 1)
                if not is_rate:
                    fld.add(_label("元", "unit"))
                ed.textChanged.connect(lambda _t: self._status(""))
                cell = _labeled(text, fld, label_w=38, name="cellLabel")
                grid.addWidget(cell, j // 2, j % 2)
                self.fee_edits[attr] = (ed, is_rate, fld)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            v.addLayout(grid)
            f.add(g, 10 if i else 10)

    @staticmethod
    def _rate_text(v: float) -> str:
        return f"{v:.4f}".rstrip("0").rstrip(".") or "0"

    # 云端大脑协同
    def _build_cloud(self, f: _Form) -> None:
        self._cloud_token = str(getattr(self.s, "cloud_token", "") or "").strip()
        g, v = self._group((12, 8, 12, 8))
        self.t_cloud_en = Toggle("启用云端大脑协同（bocchi VPS）", self.pal, tip="开启后桌面端与手机 Bark 共用同一套决策推送与双向持仓")
        self.t_cloud_en.setChecked(bool(getattr(self.s, "cloud_enabled", True)))
        v.addWidget(self.t_cloud_en)

        self.ed_cloud_url = _bare_edit("https://你的VPS地址:8765", "smallText")
        self.ed_cloud_url.setText(str(getattr(self.s, "cloud_url", "") or ""))
        v.addWidget(_labeled("服务地址", self._small_field(self.ed_cloud_url), label_w=70, name="cellLabel"))

        self.ed_cloud_pw = _bare_edit("输入网页后台密码以换取授权 Token", "smallText")
        self.ed_cloud_pw.setEchoMode(QLineEdit.Password)
        pw_row = QHBoxLayout()
        pw_row.setContentsMargins(0, 0, 0, 0)
        pw_row.setSpacing(6)
        pw_row.addWidget(self._small_field(self.ed_cloud_pw), 1)
        self.btn_cloud_auth = QPushButton("连接授权")
        self.btn_cloud_auth.setAutoDefault(False)
        self.btn_cloud_auth.setCursor(Qt.PointingHandCursor)
        self.btn_cloud_auth.clicked.connect(self._auth_cloud)
        pw_row.addWidget(self.btn_cloud_auth)
        pw_w = QWidget()
        pw_w.setLayout(pw_row)
        v.addWidget(_labeled("授权认证", pw_w, label_w=70, name="cellLabel"))

        self.lbl_cloud_tok = _label(
            "状态：已绑定云端长效 Token" if self._cloud_token else "状态：未绑定 Token（填后台密码点“连接授权”）",
            "hintOk" if self._cloud_token else "hint",
        )
        v.addWidget(self.lbl_cloud_tok)
        f.add(g, 0)

        g2, v2 = self._group((12, 8, 12, 8))
        v2.addWidget(self._section("桌面同步提醒类别"))
        v2.addSpacing(4)
        cat_row = QHBoxLayout()
        cat_row.setSpacing(6)
        cur_cats = set(getattr(self.s, "cloud_toast_categories", ["sentinel", "volume", "alang", "screener", "nightly"]) or [])
        self.cloud_cat_btns: Dict[str, QPushButton] = {}
        for ck, clbl in (("sentinel", "哨兵"), ("volume", "两市量能"), ("alang", "阿狼"), ("crowd", "全楼"), ("screener", "双跌停"), ("nightly", "复盘")):
            b = QPushButton(clbl)
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setChecked(ck in cur_cats)
            b.setCursor(Qt.PointingHandCursor)
            b.setFocusPolicy(Qt.NoFocus)
            b.setAutoDefault(False)
            cat_row.addWidget(b)
            self.cloud_cat_btns[ck] = b
        cat_row.addStretch(1)
        v2.addLayout(cat_row)
        self.t_cloud_alang_bar = Toggle("主悬浮窗常驻最新阿狼发言条", self.pal, tip="在精简清单与完整面板底部显示阿狼最新发言摘要，点击直达阿狼发言页")
        self.t_cloud_alang_bar.setChecked(bool(getattr(self.s, "cloud_show_alang_bar", True)))
        v2.addSpacing(4)
        v2.addWidget(self.t_cloud_alang_bar)
        self.t_local_dup = Toggle("云端在线时仍保留本地重复弹窗", self.pal, tip="默认关闭，避免电脑与手机重复弹出两套不同提醒")
        self.t_local_dup.setChecked(bool(getattr(self.s, "local_alerts_when_cloud_online", False)))
        v2.addSpacing(4)
        v2.addWidget(self.t_local_dup)
        f.add(g2, 10)
        f.add(_label("推荐保持默认：桌面静默本地重复弹窗，100% 同步接收云端大脑发出的哨兵、阿狼、选股与复盘。", "hint", wrap=True), 8)

    _cloud_auth_done = Signal(bool, str)

    def _auth_cloud(self) -> None:
        from app.cloud_client import CloudClient

        url = self.ed_cloud_url.text().strip()
        pw = self.ed_cloud_pw.text()
        if not url or not pw:
            self._status("请填写服务地址和网页后台密码", "hintWarn")
            return
        if not getattr(self, "_cloud_auth_bound", False):
            self._cloud_auth_done.connect(self._on_cloud_auth_done)
            self._cloud_auth_bound = True
        self.btn_cloud_auth.setEnabled(False)
        self._status("正在连接云端授权…", "hint")

        def _worker() -> None:
            try:
                tok = CloudClient(url).login_for_token(pw, timeout=8.0)
                self._cloud_auth_done.emit(True, tok)
            except Exception as exc:
                try:
                    self._cloud_auth_done.emit(False, str(exc))
                except RuntimeError:
                    pass

        _LOOKUP_POOL.submit(_worker)

    def _on_cloud_auth_done(self, ok: bool, val: str) -> None:
        self.btn_cloud_auth.setEnabled(True)
        if ok:
            self._cloud_token = val
            self.ed_cloud_pw.clear()
            _set_hint(self.lbl_cloud_tok, "状态：授权成功，已获取长效 Token（保存设置生效）", "hintOk")
            self._status("云端连接授权成功，点下方“保存”生效", "hintOk")
        else:
            self._status(f"云端授权失败：{val}", "hintWarn")

    # 数据
    def _build_data(self, f: _Form) -> None:
        g, v = self._group((4, 4, 4, 4))
        self.row_folder = ActionRow("folder", "打开数据文件夹", str(self.store.dir), self.pal)
        self.row_folder.clicked.connect(self._open_folder)
        self.row_export = ActionRow("download", "导出备份", "把设置、账本和每日记录存成一个文件", self.pal)
        self.row_export.clicked.connect(self._export)
        self.row_import = ActionRow("upload", "导入备份", "用备份文件换掉现在的数据，导入前会自动另存一份", self.pal)
        self.row_import.clicked.connect(self._pick_import)
        for i, row in enumerate((self.row_folder, self.row_export, self.row_import)):
            if i:
                sep = QFrame()
                sep.setObjectName("sep")
                wrap = QWidget()
                wl = QHBoxLayout(wrap)
                wl.setContentsMargins(48, 0, 8, 0)
                wl.addWidget(sep)
                v.addWidget(wrap)
            v.addWidget(row)
        f.add(g, 0)
        try:
            portable = self.store.dir.resolve() == (paths.app_dir() / paths.DATA_DIR_NAME).resolve()
        except OSError:
            portable = False
        if portable:
            note = "数据就在程序旁边的 StockFloater_data 文件夹里，整个文件夹连同程序拷走，换台电脑也能接着用。"
        else:
            note = "持仓、账本和设置都在这个文件夹里。定期导出一份备份，换电脑时导入就行。"
        f.add(_label(note, "hint", wrap=True), 8)

        self.confirm_box = QFrame()
        self.confirm_box.setObjectName("confirm")
        cv = QVBoxLayout(self.confirm_box)
        cv.setContentsMargins(12, 10, 12, 10)
        cv.setSpacing(8)
        self.lbl_confirm = _label("", "plain", wrap=True)
        cv.addWidget(self.lbl_confirm)
        bh = QHBoxLayout()
        bh.setSpacing(8)
        b_no = QPushButton("先不导入")
        b_no.setAutoDefault(False)
        b_no.clicked.connect(lambda: self._set_import(None))
        b_yes = QPushButton("确认导入")
        b_yes.setObjectName("dangerFill")
        b_yes.setAutoDefault(False)
        b_yes.clicked.connect(self._do_import)
        bh.addStretch(1)
        bh.addWidget(b_no)
        bh.addWidget(b_yes)
        cv.addLayout(bh)
        self.confirm_row = f.add(self.confirm_box, 10)
        self.confirm_row.hide()

    def _open_folder(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.dir)))

    def _default_dir(self) -> Path:
        desk = Path.home() / "Desktop"
        return desk if desk.exists() else Path.home()

    def _export(self) -> None:
        name = f"StockFloater备份_{datetime.now(BEIJING_TZ):%Y%m%d}.json"
        path, _ = QFileDialog.getSaveFileName(self, "导出备份", str(self._default_dir() / name), "备份文件 (*.json)")
        if not path:
            return
        try:
            self.store.export_backup(Path(path))
        except OSError as exc:
            self._status(f"没导出去：{exc}", "hintWarn")
            return
        self._status(f"已导出到 {path}", "hintOk")

    def _pick_import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入备份", str(self._default_dir()), "备份文件 (*.json)")
        if path:
            self._set_import(Path(path))

    def _set_import(self, path: Optional[Path]) -> None:
        self._import_path = path
        if path is not None:
            self.lbl_confirm.setText(
                f"要用「{path.name}」换掉现在的数据吗？持仓、账本和设置都会换成备份里的。"
                "现在的数据会先自动存一份「导入前自动备份.json」，放在数据文件夹里。"
            )
        self.confirm_row.setVisible(path is not None)
        self._status("")

    def _do_import(self) -> None:
        if self._import_path is None:
            return
        try:
            msg = self.store.import_backup(self._import_path)
        except (ValueError, OSError) as exc:
            self._status(str(exc), "hintWarn")
            return
        self.message = msg
        self.imported = True
        self.result_config = None
        if self._previewed:  # 导入后控制器会按 store 里新的设置重画，先把预览撤掉
            self.preview.emit(copy.deepcopy(self.store.config.settings))
            self._previewed = False
        super().accept()

    # ---------- 保存 / 取消 ----------

    def _save(self) -> None:
        s = self.s
        key = self.ed_hotkey.value().strip() or "Alt+Q"
        try:
            parse_hotkey(key)
        except ValueError as exc:
            self._show_page("habit")
            self._status(f"老板键不行：{exc}", "hintWarn")
            return
        values: Dict[str, float] = {}
        for attr, (ed, is_rate, fld) in self.fee_edits.items():
            v = _num(ed.text())
            fld.set_warn(v is None or v < 0)
            if v is None or v < 0:
                self._show_page("data")
                self._show_fees(True)
                self._status("费率要填不小于 0 的数字", "hintWarn")
                return
            values[attr] = v / 10000.0 if is_rate else v
        s.fee_rates = FeeRates(**values)
        s.boss_key = key
        s.refresh_seconds = float(self.cmb_refresh.currentData())
        for attr, t in self.toggles.items():
            setattr(s, attr, t.isChecked())
        s.alert_disguise_title = self.ed_disguise.text().strip()
        chosen = [c for c in self.s.indices if self.index_btns.get(c) is not None and self.index_btns[c].isChecked()]
        chosen += [c for c, b in self.index_btns.items() if b.isChecked() and c not in chosen]
        s.indices = chosen or list(self._orig.indices) or [AVAILABLE_INDICES[0][0]]
        s.opacity = self.slider.value() / 100.0
        s.cloud_enabled = self.t_cloud_en.isChecked()
        new_cloud_url = self.ed_cloud_url.text().strip()
        old_cloud_url = str(getattr(self.store.config.settings, "cloud_url", "") or "").strip()
        s.cloud_url = new_cloud_url
        s.cloud_token = self._cloud_token
        s.cloud_show_alang_bar = self.t_cloud_alang_bar.isChecked()
        s.local_alerts_when_cloud_online = self.t_local_dup.isChecked()
        s.cloud_toast_categories = [k for k, b in self.cloud_cat_btns.items() if b.isChecked()]
        # 弹窗开着的时候球可能被拖过、排序和自选可能在面板上改过：这些以现在的为准
        cur = self.store.config
        cs = cur.settings
        s.window_x, s.window_y, s.dock_edge = cs.window_x, cs.window_y, cs.dock_edge
        s.sort_mode = cs.sort_mode
        if new_cloud_url.rstrip("/") != old_cloud_url.rstrip("/"):
            # 切换云端服务器地址时重置事件游标与同步版本，避免沿用旧服务器游标导致永久黑洞
            s.cloud_last_event_id = 0
            s.cloud_state_revision = 0
            s.cloud_box_low = None
            s.cloud_box_high = None
            s.cloud_stop_loss = None
        else:
            s.cloud_last_event_id = cs.cloud_last_event_id
            s.cloud_state_revision = cs.cloud_state_revision
            s.cloud_box_low = cs.cloud_box_low
            s.cloud_box_high = cs.cloud_box_high
            s.cloud_stop_loss = cs.cloud_stop_loss
        s.today_closed_pnl, s.today_closed_pnl_date = cs.today_closed_pnl, cs.today_closed_pnl_date
        cfg = self._cfg
        cfg.alerts = copy.deepcopy(cur.alerts)
        cfg.watchlist = list(cur.watchlist)
        cfg.aliases = dict(cur.aliases)
        cfg.holdings = []
        self.result_config = cfg
        self._previewed = False
        self.accept()

    def reject(self) -> None:  # type: ignore[override]
        self.result_config = None
        if self._previewed:
            self._previewed = False
            self.preview.emit(copy.deepcopy(self._orig))
        super().reject()
