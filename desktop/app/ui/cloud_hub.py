"""云端大脑窗口：盘面、消息、阿狼、全楼、双跌停、复盘、问 AI，一个可以拉大小的非模态窗口。

内容分别由 app.hub_model（数据整理）和 app.ui.hub_html（富文本）给出，这里只管窗口、控件和交互。
只排版正在看的那一页，而且内容没变就不重排，所以后台每次同步都不会打断阅读。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCursor, QDesktopServices, QFont, QFontMetricsF, QGuiApplication, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from app import hub_model as model
from app.portfolio import get_today_str
from app.ui import hub_html
from app.ui.base import SHADOW_BOTTOM, SHADOW_SIDE, SHADOW_TOP, CardDialog, IconButton, LinkButton, SegBar, SizeGrip
from app.ui.hub_market import MarketPage
from app.ui.theme import Palette, form_qss, menu_qss, mix, num_font, pnl_color, qc, ui_font, warn_text

if TYPE_CHECKING:
    from app.ui.floater import FloaterApp

CARD_W, CARD_H = 640, 740  # 默认卡片大小（不含投影边距），屏幕放不下时自动缩小
MIN_W, MIN_H = 560, 440
ASK_KEEP = 10  # 保留最近几条问答

QUICK_QUESTIONS = (
    ("真突破还是圣诞树？", "现在是真突破还是圣诞树？"),
    ("持仓现在怎么动？", "结合当前仓位与 55 线，接下来怎么操作？"),
    ("结合阿狼发言点评", "结合阿狼最近几天的发言，点评当前盘面与风向标"),
)


def _ink(pal: Palette) -> hub_html.Ink:
    """富文本只认不透明颜色，把主题里的半透明线条和底色先混好。"""
    return hub_html.Ink(
        t1=pal.t1,
        t2=pal.t2,
        t3=pal.t3,
        line=mix(pal.t1, pal.bg2, 0.12).name(),
        accent=pal.t2 if pal.stealth else pal.accent,
        warn=warn_text(pal),
        up=pal.up,
        down=pal.down,
        block=mix(pal.t1, pal.bg2, 0.06).name(),
    )


class StatusText(QWidget):
    """标题旁的小圆点 + 一句状态，放不下时省略，完整内容在提示里。"""

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._text, self._online = "连接中", False
        self._font = ui_font(12)
        self.setFixedHeight(22)
        self.setMinimumWidth(60)

    def set_state(self, text: str, online: bool, tip: str = "") -> None:
        self._text, self._online = text, online
        self.setToolTip(tip or text)
        self.updateGeometry()
        self.update()

    def text(self) -> str:
        return self._text

    def sizeHint(self) -> QSize:  # type: ignore[override]
        return QSize(int(QFontMetricsF(self._font).horizontalAdvance(self._text)) + 16, 22)

    def paintEvent(self, e) -> None:  # type: ignore[override]
        pal = self.pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(qc((pal.t2 if pal.stealth else pal.live) if self._online else pal.t3))
        p.drawEllipse(QRectF(0, self.height() / 2 - 3, 6, 6))
        room = self.width() - 13
        p.setFont(self._font)
        p.setPen(qc(pal.t2))
        text = QFontMetricsF(self._font).elidedText(self._text, Qt.ElideRight, room)
        p.drawText(QRectF(13, 0, room, self.height()), Qt.AlignVCenter | Qt.AlignLeft, text)
        p.end()


class BriefStrip(QWidget):
    """标题下的一行：权限状态、最要紧的一句话、主标的现价与涨跌幅。点一下回到盘面页。"""

    clicked = Signal()

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._m = model.MarketModel()
        self._show_state = True
        self.setFixedHeight(26)
        self.setCursor(Qt.PointingHandCursor)

    def set_model(self, m: model.MarketModel, show_state: bool = True) -> None:
        """show_state=False：盘面页自己有权限标题，这里就不重复写。"""
        self._m, self._show_state = m, show_state
        tip = [f"{m.name} {m.code}".strip()]
        if m.state_label:
            tip.append(f"{m.state_label}，仓位 {m.cap_text}" if m.cap_text else m.state_label)
        if m.headline:
            tip.append(m.headline)
        self.setToolTip("\n".join(t for t in tip if t))
        self.setVisible(bool(m.price > 0 or m.state))
        self.update()

    def mousePressEvent(self, e) -> None:  # type: ignore[override]
        e.accept()

    def mouseReleaseEvent(self, e) -> None:  # type: ignore[override]
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()
        e.accept()

    def paintEvent(self, e) -> None:  # type: ignore[override]
        m, pal = self._m, self.pal
        p = QPainter(self)
        h = float(self.height())
        both = Qt.AlignVCenter | Qt.AlignLeft

        def width(text: str, font: QFont) -> float:
            return QFontMetricsF(font).horizontalAdvance(text)

        nb, nf, uf, ub = num_font(15, QFont.DemiBold), num_font(13, QFont.Medium), ui_font(12.5), ui_font(12.5, QFont.DemiBold)
        right = float(self.width())
        if m.price > 0:
            chg, price = model.pct(m.chg), f"{m.price:.{m.digits}f}"
            color = pnl_color(m.chg or 0.0, pal)
            for text, font, gap in ((chg, nf, 8.0), (price, nb, 10.0)):
                w = width(text, font)
                right -= w
                p.setFont(font)
                p.setPen(qc(color))
                p.drawText(QRectF(right, 0, w + 2, h), both, text)
                right -= gap
            w = width(m.code, nf)
            right -= w
            p.setFont(nf)
            p.setPen(qc(pal.t2))
            p.drawText(QRectF(right, 0, w + 2, h), both, m.code)
            right -= 14
        x = 0.0
        if m.state_label and self._show_state:
            p.setFont(ub)
            p.setPen(qc(warn_text(pal) if m.state == "RISK" else pal.t1))
            w = width(m.state_label, ub)
            p.drawText(QRectF(x, 0, w + 2, h), both, m.state_label)
            x += w + 10
        if m.headline and right - x > 30:
            p.setFont(uf)
            p.setPen(qc(warn_text(pal) if m.alert else pal.t2))
            p.drawText(QRectF(x, 0, right - x, h), both, QFontMetricsF(uf).elidedText(m.headline, Qt.ElideRight, right - x))
        p.end()


class TextPage(QTextBrowser):
    """一页富文本。内容不变不重排；上面插进新内容时，正在看的那条留在原地。"""

    action = Signal(str)

    def __init__(self, palette: Palette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.pal = palette
        self._html, self._css = "", ""
        self.setOpenLinks(False)
        self.setFrameShape(QFrame.NoFrame)
        self.document().setDocumentMargin(0)
        self.document().setDefaultFont(ui_font(14))
        self.anchorClicked.connect(self._on_link)

    def set_style(self, palette: Palette, css: str) -> None:
        self.pal = palette
        if css != self._css:
            self._css = css
            self.document().setDefaultStyleSheet(css)
            self._apply(self._html)

    def set_page(self, body: str) -> None:
        if body != self._html:
            self._apply(body)

    def _anchors(self) -> List[Tuple[str, float]]:
        """文档里各锚点的纵向位置，从上到下。"""
        out: List[Tuple[str, float]] = []
        doc = self.document()
        layout = doc.documentLayout()
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                names = it.fragment().charFormat().anchorNames()
                if names:
                    out.append((names[0], layout.blockBoundingRect(block).top()))
                it += 1
            block = block.next()
        return out

    def _apply(self, body: str) -> None:
        bar = self.verticalScrollBar()
        at = bar.value()
        keep: Optional[Tuple[str, float]] = None
        if at > 0:
            above = [(n, y) for n, y in self._anchors() if y <= at + 4]
            keep = above[-1] if above else None
        self._html = body
        self.setHtml(body)
        if at <= 0:
            return
        if keep is not None:
            now = dict(self._anchors()).get(keep[0])
            if now is not None:
                bar.setValue(int(round(now + at - keep[1])))
                return
        bar.setValue(min(at, bar.maximum()))

    def _on_link(self, url: QUrl) -> None:
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)
        else:
            self.action.emit(url.toString())

    def contextMenuEvent(self, e) -> None:  # type: ignore[override]
        menu = QMenu(self)
        menu.setStyleSheet(menu_qss(self.pal))
        copy = menu.addAction("复制", self.copy)
        copy.setEnabled(self.textCursor().hasSelection())
        link = self.anchorAt(e.pos())
        if link.startswith(("http://", "https://")):
            menu.addAction("复制链接", lambda: QGuiApplication.clipboard().setText(link))
        menu.addAction("全选", self.selectAll)
        menu.exec(e.globalPos())


class CloudHubDialog(CardDialog):
    """云端大脑窗口。控制器用到的接口：apply_palette、set_connection_state、update_hub_data、refresh_live、set_tab。"""

    TAB_OPTIONS = (
        ("market", "盘面"),
        ("events", "消息"),
        ("alang", "阿狼"),
        ("crowd", "全楼"),
        ("screener", "双跌停"),
        ("nightly", "复盘"),
        ("ask", "问 AI"),
    )

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(ctl.palette, "云端大脑", parent=parent, width=0, on_top=ctl.settings.always_on_top)
        self.ctl = ctl
        self._hub: Dict[str, Any] = {}
        self._qa: List[Dict[str, Any]] = []
        self._ask_busy = False
        self._digest_open = False
        self._placed = False
        self._notes: Dict[str, str] = {}  # 页面顶部一行被临时占用时的文字（进行中、失败原因）

        # 标题栏：状态、刷新、网页后台
        self.status = StatusText(self.pal)
        self.title_extra.addWidget(self.status)
        self.title_extra.addStretch(1)
        self.btn_refresh = IconButton("refresh", self.pal, "立即刷新（F5）")
        self.btn_refresh.clicked.connect(lambda: self.ctl.refresh_cloud_hub(force=True))
        self.title_extra.addWidget(self.btn_refresh)
        self.btn_web = LinkButton(self, "", "网页后台", "用浏览器打开网页后台")
        self.btn_web.clicked.connect(self.ctl.open_cloud_web)
        self.title_extra.addWidget(self.btn_web)

        self.body.setContentsMargins(16, 0, 16, 16)
        self.body.setSpacing(8)

        # 没连上或登录失效时，直接告诉用户怎么办
        self.notice = QWidget(self.card)
        self.notice.setObjectName("hubNotice")
        nl = QHBoxLayout(self.notice)
        nl.setContentsMargins(12, 8, 8, 8)
        self.lbl_notice = QLabel()
        self.lbl_notice.setWordWrap(True)
        self.btn_notice = QPushButton("去设置")
        self.btn_notice.setAutoDefault(False)
        self.btn_notice.setCursor(Qt.PointingHandCursor)
        self.btn_notice.clicked.connect(self._on_notice)
        nl.addWidget(self.lbl_notice, 1)
        nl.addWidget(self.btn_notice)
        self.notice.hide()
        self.body.addWidget(self.notice)

        self.strip = BriefStrip(self.pal)
        self.strip.clicked.connect(lambda: self.set_tab("market"))
        self.strip.hide()
        self.body.addWidget(self.strip)

        self.seg = SegBar(self.TAB_OPTIONS, self.pal, big=True)
        self.seg.changed.connect(self.set_tab)
        self.body.addWidget(self.seg)

        self.stack = QStackedWidget(self.card)
        self.body.addWidget(self.stack, 1)
        self.views: Dict[str, TextPage] = {}
        self.bars: Dict[str, Tuple[QLabel, QPushButton]] = {}
        self.market = MarketPage(self.pal)
        self.stack.addWidget(self.market)
        self._add_page("events")
        self._add_page("alang")
        self._add_page("crowd", "刷新", lambda: self._run("crowd", "crowd_refresh", "正在抓取最新发言…"))
        self._add_page("screener", "立即筛选", lambda: self._run("screener", "screener", "正在扫描全市场…"))
        self._add_page("nightly", "立即生成", lambda: self._run("nightly", "nightly", "正在生成，约需一两分钟…"))
        self._add_ask_page()

        QShortcut(QKeySequence("F5"), self, self.btn_refresh.click)
        for i, (key, _label) in enumerate(self.TAB_OPTIONS):
            QShortcut(QKeySequence(f"Ctrl+{i + 1}"), self, lambda k=key: self.set_tab(k))
        QShortcut(QKeySequence("Ctrl+Tab"), self, lambda: self._step(1))
        QShortcut(QKeySequence("Ctrl+Shift+Tab"), self, lambda: self._step(-1))

        self.grip = SizeGrip(self)
        self.setMinimumSize(MIN_W + SHADOW_SIDE * 2, MIN_H + SHADOW_TOP + SHADOW_BOTTOM)
        self.resize(CARD_W + SHADOW_SIDE * 2, CARD_H + SHADOW_TOP + SHADOW_BOTTOM)
        self.apply_palette(self.pal)

    # ------------------------------------------------------------ 搭建

    def _add_page(self, key: str, button: str = "", run: Optional[Callable[[], None]] = None) -> None:
        view = TextPage(self.pal)
        view.action.connect(self._on_action)
        self.views[key] = view
        if not button:
            self.stack.addWidget(view)
            return
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        row = QHBoxLayout()
        row.setContentsMargins(2, 0, 0, 0)
        row.setSpacing(10)
        note = QLabel()
        note.setObjectName("hintOk")
        btn = QPushButton(button)
        btn.setAutoDefault(False)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setObjectName("hubAct")
        btn.clicked.connect(run)
        row.addWidget(note, 1)
        row.addWidget(btn)
        v.addLayout(row)
        v.addWidget(view, 1)
        self.bars[key] = (note, btn)
        self.stack.addWidget(page)

    def _add_ask_page(self) -> None:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)
        quick = QHBoxLayout()
        quick.setSpacing(6)
        self.quick_buttons: List[QPushButton] = []
        for label, question in QUICK_QUESTIONS:
            b = QPushButton(label)
            b.setObjectName("hubAct")
            b.setAutoDefault(False)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(question)
            b.clicked.connect(lambda _=False, q=question: self._send_question(q))
            quick.addWidget(b)
            self.quick_buttons.append(b)
        quick.addStretch(1)
        v.addLayout(quick)
        view = TextPage(self.pal)
        self.views["ask"] = view
        v.addWidget(view, 1)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.ed_ask = QLineEdit()
        self.ed_ask.setPlaceholderText("问盘面、持仓或阿狼的观点，回车发送")
        self.ed_ask.returnPressed.connect(lambda: self._send_question(self.ed_ask.text()))
        self.btn_send_ask = QPushButton("发送")
        self.btn_send_ask.setObjectName("primary")
        self.btn_send_ask.setAutoDefault(False)
        self.btn_send_ask.setCursor(Qt.PointingHandCursor)
        self.btn_send_ask.setFixedWidth(72)
        self.btn_send_ask.clicked.connect(lambda: self._send_question(self.ed_ask.text()))
        row.addWidget(self.ed_ask, 1)
        row.addWidget(self.btn_send_ask)
        v.addLayout(row)
        self.stack.addWidget(page)

    # ------------------------------------------------------------ 窗口

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        if self._placed:
            return
        self._placed = True
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is not None and self.parent() is None:
            g = screen.availableGeometry()
            # 投影可以超出屏幕一点，卡片本身要完整放得下
            self.resize(min(self.width(), g.width() + SHADOW_SIDE), min(self.height(), g.height() + SHADOW_TOP))
            self.move(g.center().x() - self.width() // 2, max(g.top() - SHADOW_TOP, g.center().y() - self.height() // 2))

    def resizeEvent(self, e) -> None:  # type: ignore[override]
        super().resizeEvent(e)
        card = self.card.geometry()
        self.grip.move(card.right() - 17, card.bottom() - 17)
        self.grip.raise_()

    def apply_palette(self, palette: Palette) -> None:
        self.pal = palette
        ink = _ink(palette)
        css = hub_html.style_sheet(ink)
        pane = f"background: {palette.bg2}; border: none; border-radius: 10px;"
        self.setStyleSheet(
            form_qss(palette)
            + f"QTextBrowser {{ {pane} color: {palette.t1}; padding: 6px 14px 10px 14px; selection-background-color: {palette.accent}; selection-color: #FFFFFF; }}"
            + f"QScrollArea#hubPage {{ {pane} }}"
            + "QWidget#hubInner { background: transparent; }"
            + f"QWidget#hubNotice {{ {pane} }}"
            + f"QPushButton#hubAct {{ min-height: 27px; padding: 0 12px; font-size: 12px; font-weight: 500; }}"
        )
        self.title_label.setStyleSheet(f"color: {palette.t1};")
        for w in (self.btn_close, self.btn_refresh, self.seg):
            w.set_palette(palette)
        for w in (self.status, self.strip):
            w.pal = palette
            w.update()
        self.market.set_palette(palette, css)
        for view in self.views.values():
            view.set_style(palette, css)
        self.update()
        self._render()

    # ------------------------------------------------------------ 控制器接口

    def set_connection_state(self, online: bool, rev: int, text: str = "") -> None:
        if online:
            self.status.set_state("已连接", True, f"已连接云端，持仓版本 {rev}")
        else:
            self.status.set_state(text or "未连接", False)
        self._update_notice(online)

    def update_hub_data(self, hub: Dict[str, Any]) -> None:
        if isinstance(hub, dict):
            self._hub = hub
        self._render()

    def update_brief(self, brief: Dict[str, Any]) -> None:
        """轮询带回来的摘要比上次的完整数据新，先用它更新权限、做 T 和顶部一行。"""
        if self._hub and isinstance(brief, dict) and brief != self._hub.get("brief"):
            self._hub = {**self._hub, "brief": brief}
            self.refresh_live()

    def refresh_live(self) -> None:
        """行情或摘要更新后刷新顶部一行；正在看盘面页时连同价位表一起更新。"""
        brief = model.as_dict(self._hub.get("brief"))
        code = str(brief.get("symbol_code") or "")
        q = self.ctl.quotes.get(code) if code else None
        live = (q.price, q.change_pct) if q is not None and q.price > 0 else None
        m = model.market_model(
            self._hub,
            live=live,
            holding=bool(code) and self.ctl.store.find(code) is not None,
            privacy=bool(self.ctl.settings.privacy_mode),
        )
        on_market = self.current_tab() == "market"
        self.strip.set_model(m, show_state=not on_market)
        if on_market:
            self.market.set_model(m)

    def current_tab(self) -> str:
        return self.seg.current()

    def set_tab(self, tab_key: str) -> None:
        keys = [k for k, _ in self.TAB_OPTIONS]
        if tab_key not in keys:
            return
        self.seg.set_current(tab_key, emit=False)
        self._render()
        self.stack.setCurrentIndex(keys.index(tab_key))
        if tab_key == "ask":
            self.ed_ask.setFocus()

    def _step(self, by: int) -> None:
        keys = [k for k, _ in self.TAB_OPTIONS]
        self.set_tab(keys[(keys.index(self.current_tab()) + by) % len(keys)])

    # ------------------------------------------------------------ 内容

    def _on_notice(self) -> None:
        if self.ctl.cloud_online and self.ctl._cloud_conflict is not None:
            self.ctl.resolve_cloud_conflict()
        else:
            self.ctl.open_settings("cloud")

    def _update_notice(self, online: bool) -> None:
        s = self.ctl.settings
        text, button = "", "去设置"
        if online:
            if self.ctl._cloud_conflict is not None:
                text, button = "电脑和云端的持仓不一致，选好以哪边为准之前不会上传。", "去处理"
        else:
            if not s.cloud_enabled:
                text = "云端协同已关闭，打开后这里会显示盘面、发言和复盘。"
            elif not s.cloud_url or not s.cloud_token:
                text = "还没有连接云端。填好服务地址和网页后台密码，这里就会显示盘面、发言和复盘。"
            elif self.ctl._cloud_auth_failed:
                text = "登录已失效，多半是改过网页后台的密码。重新连接后会恢复同步。"
        self.lbl_notice.setText(text)
        self.btn_notice.setText(button)
        self.notice.setVisible(bool(text))

    def _render(self) -> None:
        self.refresh_live()
        key = self.current_tab()
        if key != "market":
            self.views[key].set_page(self._page(key))
        if key in self.bars:
            self.bars[key][0].setText(self._notes.get(key) or self._bar_text(key))

    def _page(self, key: str) -> str:
        hub, today = self._hub, get_today_str()
        if key == "events":
            return hub_html.events_page(hub.get("events"), today, stealth=self.pal.stealth)
        if key == "alang":
            return hub_html.alang_page(hub.get("alang_posts"), today)
        if key == "crowd":
            return hub_html.crowd_page(
                hub.get("crowd_posts"), hub.get("crowd_summary"), hub.get("crowd_ai_summary"), today, expanded=self._digest_open
            )
        if key == "screener":
            return hub_html.screener_page(hub.get("screener"))
        if key == "nightly":
            return hub_html.nightly_page(hub.get("nightly_review"))
        return hub_html.ask_page(self._qa)

    def _bar_text(self, key: str) -> str:
        today = get_today_str()
        if key == "crowd":
            return model.crowd_line(self._hub.get("crowd_summary"))
        d = model.as_dict(self._hub.get("screener" if key == "screener" else "nightly_review"))
        if not d.get("date"):
            return ""
        at = model.when(d.get("generated_at"), today)
        if key == "screener":
            return f"{model.day_name(str(d['date']), today)}　{at} 筛选" if at else model.day_name(str(d["date"]), today)
        parts = [f"{model.day_name(str(d['date']), today)}复盘", f"参考阿狼近 {d.get('days') or 5} 日 {d.get('alang_count') or 0} 条发言", str(d.get("model") or "")]
        return "　".join(p for p in parts if p)

    def _on_action(self, link: str) -> None:
        kind, _, rest = link.partition(":")
        if kind == "fold" and rest == "digest":
            self._digest_open = not self._digest_open
            self._render()
        elif kind == "tab":
            tab, _, anchor = rest.partition("#")
            self.set_tab(tab)
            if anchor and tab in self.views:
                self.views[tab].scrollToAnchor(anchor)

    # ------------------------------------------------------------ 动作

    def _run(self, key: str, kind: str, busy: str) -> None:
        note, btn = self.bars[key]
        btn.setEnabled(False)
        self._notes[key] = busy
        note.setText(busy)

        def _done(ok: bool, msg: str, _res: dict) -> None:
            btn.setEnabled(True)
            self._notes[key] = msg or ("已完成" if ok else "没有成功，请稍后再试")
            note.setText(self._notes[key])
            QTimer.singleShot(5000 if ok else 12000, lambda shown=self._notes[key]: self._clear_note(key, shown))

        self.ctl.run_cloud_action(kind, done=_done)

    def _clear_note(self, key: str, shown: str) -> None:
        if self._notes.get(key) == shown:
            self._notes.pop(key)
            self.bars[key][0].setText(self._bar_text(key))

    def _send_question(self, raw: str) -> None:
        q = str(raw or "").strip()
        if not q or self._ask_busy:
            return
        self._ask_busy = True
        for b in (self.btn_send_ask, *self.quick_buttons):
            b.setEnabled(False)
        item: Dict[str, Any] = {"q": q}
        self._qa = (self._qa + [item])[-ASK_KEEP:]
        self.ed_ask.clear()
        self._show_answer(item)

        def _done(ok: bool, msg: str, res: dict) -> None:
            self._ask_busy = False
            for b in (self.btn_send_ask, *self.quick_buttons):
                b.setEnabled(True)
            reply = model.as_dict(model.as_dict(res).get("reply"))
            if ok and reply.get("answer"):
                item.update(a=str(reply["answer"]), model=str(reply.get("model") or ""))
            else:
                item["error"] = msg or "没有收到回答，请稍后再试。"
                if not self.ed_ask.text():
                    self.ed_ask.setText(q)  # 失败了把问题放回去，不用重打
            self._show_answer(item)

        self.ctl.run_cloud_action("ask", payload={"question": q}, done=_done)

    def _show_answer(self, item: Dict[str, Any]) -> None:
        """刷新问答页，并把这一问滚到顶上，从头开始看。"""
        view = self.views["ask"]
        view.set_page(hub_html.ask_page(self._qa))
        view.scrollToAnchor(f"q{next(i for i, x in enumerate(self._qa) if x is item)}")
