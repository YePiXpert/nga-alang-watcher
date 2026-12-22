"""极简「摸鱼云端面板」弹窗：低调查看统一消息流、阿狼发言、双跌停筛选、晚间复盘与 AI 参谋。"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from app.ui.base import CardDialog, IconButton, SegBar
from app.ui.theme import Palette, form_qss, mix, num_font, ui_font

if TYPE_CHECKING:
    from app.ui.floater import FloaterApp


def _esc(s: Any) -> str:
    return html.escape(str(s or ""))


def _cat_label(cat: str, stealth: bool) -> str:
    if stealth:
        return {
            "sentinel": "SIG",
            "volume": "VOL",
            "alang": "LOG",
            "crowd": "BRD",
            "screener": "SCR",
            "nightly": "REV",
        }.get(cat, "SYS")
    return {
        "sentinel": "哨兵",
        "volume": "量能",
        "alang": "阿狼",
        "crowd": "全楼",
        "screener": "双跌停",
        "nightly": "复盘",
    }.get(cat, "系统")


class CloudHubDialog(CardDialog):
    """低打扰「摸鱼云端工作台」：三主题自适应 + 截屏隐身 + 老板键联动。"""

    TAB_OPTIONS = (
        ("events", "消息流"),
        ("alang", "阿狼"),
        ("crowd", "全楼"),
        ("screener", "双跌停"),
        ("nightly", "复盘"),
        ("ask", "问AI"),
    )

    def __init__(self, ctl: "FloaterApp", parent: Optional[QWidget] = None) -> None:
        super().__init__(ctl.palette, "云端大脑", parent=parent, width=520, on_top=ctl.settings.always_on_top)
        self.ctl = ctl
        self._hub: Dict[str, Any] = {}
        self._qa_history: List[Dict[str, str]] = []
        self._ask_busy = False

        # 标题栏右侧：状态指示 + 手动刷新
        self.lbl_conn = QLabel("待连接")
        self.lbl_conn.setFont(num_font(10.5, QFont.Medium))
        self.lbl_conn.setStyleSheet(f"color: {self.pal.t3};")
        self.title_extra.addWidget(self.lbl_conn)

        self.btn_refresh = IconButton("refresh", self.pal, "立即从云端刷新")
        self.btn_refresh.clicked.connect(lambda: self.ctl.refresh_cloud_hub(force=True))
        self.title_extra.addWidget(self.btn_refresh)

        # 顶部一句话决策微条（借鉴 daily_stock_analysis + leek-fund）
        self.brief_box = QWidget(self.card)
        bl = QHBoxLayout(self.brief_box)
        bl.setContentsMargins(10, 6, 10, 6)
        bl.setSpacing(8)
        self.lbl_brief_left = QLabel("主标的 · 箱体观察")
        self.lbl_brief_left.setFont(ui_font(10.8))
        self.lbl_brief_right = QLabel("情绪 -- | 量能 --")
        self.lbl_brief_right.setFont(num_font(10.5, QFont.Medium))
        self.lbl_brief_right.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bl.addWidget(self.lbl_brief_left, 1)
        bl.addWidget(self.lbl_brief_right, 0)
        self.body.addWidget(self.brief_box)

        # 5 标签切换栏
        self.seg = SegBar(self.TAB_OPTIONS, self.pal, big=True)
        self.seg.changed.connect(self._on_tab_changed)
        self.body.addWidget(self.seg)

        self.stack = QStackedWidget(self.card)
        self.stack.setMinimumHeight(370)
        self.body.addWidget(self.stack, 1)

        # Tab 0: 消息流
        self.txt_events = self._make_browser()
        self.stack.addWidget(self.txt_events)

        # Tab 1: 阿狼
        self.txt_alang = self._make_browser()
        self.stack.addWidget(self.txt_alang)

        # Tab 2: 全楼热议
        w_crowd = QWidget()
        lc = QVBoxLayout(w_crowd)
        lc.setContentsMargins(0, 0, 0, 0)
        lc.setSpacing(6)
        crowd_bar = QHBoxLayout()
        self.lbl_crowd_meta = QLabel("全楼热议同步中...")
        self.lbl_crowd_meta.setFont(ui_font(11))
        self.lbl_crowd_meta.setStyleSheet(f"color: {self.pal.t3};")
        self.btn_run_crowd = QPushButton("刷新全楼")
        self.btn_run_crowd.setCursor(Qt.PointingHandCursor)
        self.btn_run_crowd.setFixedHeight(26)
        self.btn_run_crowd.clicked.connect(self._on_trigger_crowd_refresh)
        crowd_bar.addWidget(self.lbl_crowd_meta, 1)
        crowd_bar.addWidget(self.btn_run_crowd)
        lc.addLayout(crowd_bar)
        self.txt_crowd = self._make_browser()
        lc.addWidget(self.txt_crowd, 1)
        self.stack.addWidget(w_crowd)

        # Tab 2: 双跌停
        w_scr = QWidget()
        ls = QVBoxLayout(w_scr)
        ls.setContentsMargins(0, 0, 0, 0)
        ls.setSpacing(6)
        scr_bar = QHBoxLayout()
        self.lbl_scr_meta = QLabel("每交易日 20:05 自动筛选")
        self.lbl_scr_meta.setFont(ui_font(11))
        self.lbl_scr_meta.setStyleSheet(f"color: {self.pal.t3};")
        self.btn_run_scr = QPushButton("立即重跑")
        self.btn_run_scr.setCursor(Qt.PointingHandCursor)
        self.btn_run_scr.setFixedHeight(26)
        self.btn_run_scr.clicked.connect(self._on_trigger_screener)
        scr_bar.addWidget(self.lbl_scr_meta, 1)
        scr_bar.addWidget(self.btn_run_scr)
        ls.addLayout(scr_bar)
        self.txt_screener = self._make_browser()
        ls.addWidget(self.txt_screener, 1)
        self.stack.addWidget(w_scr)

        # Tab 3: 复盘
        w_ng = QWidget()
        ln = QVBoxLayout(w_ng)
        ln.setContentsMargins(0, 0, 0, 0)
        ln.setSpacing(6)
        ng_bar = QHBoxLayout()
        self.lbl_ng_meta = QLabel("每交易日 20:30 自动生成剧本")
        self.lbl_ng_meta.setFont(ui_font(11))
        self.lbl_ng_meta.setStyleSheet(f"color: {self.pal.t3};")
        self.btn_run_ng = QPushButton("生成复盘")
        self.btn_run_ng.setCursor(Qt.PointingHandCursor)
        self.btn_run_ng.setFixedHeight(26)
        self.btn_run_ng.clicked.connect(self._on_trigger_nightly)
        ng_bar.addWidget(self.lbl_ng_meta, 1)
        ng_bar.addWidget(self.btn_run_ng)
        ln.addLayout(ng_bar)
        self.txt_nightly = self._make_browser()
        ln.addWidget(self.txt_nightly, 1)
        self.stack.addWidget(w_ng)

        # Tab 4: 问 AI
        w_ask = QWidget()
        la = QVBoxLayout(w_ask)
        la.setContentsMargins(0, 0, 0, 0)
        la.setSpacing(6)
        quick_row = QHBoxLayout()
        quick_row.setSpacing(6)
        for q_lbl, q_txt in (
            ("真突破/洗盘？", "现在算真突破还是圣诞树？"),
            ("持仓怎么动？", "结合当前仓位与55线，接下来怎么操作？"),
            ("阿狼主线", "结合阿狼近几天发言点评当前盘面与风向标"),
        ):
            qb = QPushButton(q_lbl)
            qb.setCursor(Qt.PointingHandCursor)
            qb.setFixedHeight(24)
            qb.clicked.connect(lambda _=False, q=q_txt: self._send_question(q))
            quick_row.addWidget(qb)
        quick_row.addStretch(1)
        la.addLayout(quick_row)

        self.txt_ask = self._make_browser()
        la.addWidget(self.txt_ask, 1)

        in_row = QHBoxLayout()
        in_row.setSpacing(6)
        self.ed_ask = QLineEdit()
        self.ed_ask.setPlaceholderText("问云端 AI 参谋（实时行情 + 持仓 + 5日阿狼）...")
        self.ed_ask.returnPressed.connect(lambda: self._send_question(self.ed_ask.text()))
        self.btn_send_ask = QPushButton("发送")
        self.btn_send_ask.setObjectName("primary")
        self.btn_send_ask.setCursor(Qt.PointingHandCursor)
        self.btn_send_ask.setFixedWidth(68)
        self.btn_send_ask.clicked.connect(lambda: self._send_question(self.ed_ask.text()))
        in_row.addWidget(self.ed_ask, 1)
        in_row.addWidget(self.btn_send_ask)
        la.addLayout(in_row)
        self.stack.addWidget(w_ask)

        # 底部轻量栏：直达 Web 后台 / 设置
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.lbl_foot_hint = QLabel("云端 15s 自动同步，电脑手机一致")
        self.lbl_foot_hint.setFont(ui_font(10.5))
        self.btn_web = QPushButton("网页后台")
        self.btn_web.setCursor(Qt.PointingHandCursor)
        self.btn_web.setFixedHeight(24)
        self.btn_web.clicked.connect(self.ctl.open_cloud_web)
        foot.addWidget(self.lbl_foot_hint, 1)
        foot.addWidget(self.btn_web)
        self.body.addLayout(foot)

        self.resize(520 + 44, 550)
        self.apply_palette(self.pal)
        self._render_ask()

    def _make_browser(self) -> QTextBrowser:
        b = QTextBrowser(self.card)
        b.setOpenExternalLinks(True)
        b.setFrameShape(QTextBrowser.NoFrame)
        b.setFont(ui_font(12))
        return b

    def apply_palette(self, palette: Palette) -> None:
        self.pal = palette
        self.setStyleSheet(form_qss(palette))
        self.title_label.setStyleSheet(f"color: {palette.t1};")
        self.btn_close.set_palette(palette)
        self.btn_refresh.set_palette(palette)
        self.seg.set_palette(palette)
        self.brief_box.setStyleSheet(
            f"background:{palette.bg2}; border:1px solid {palette.line}; border-radius:9px;"
        )
        self.lbl_brief_left.setStyleSheet(f"color:{palette.t1}; border:none; background:transparent;")
        self.lbl_brief_right.setStyleSheet(f"color:{palette.t2}; border:none; background:transparent;")
        self.lbl_crowd_meta.setStyleSheet(f"color:{palette.t3};")
        self.lbl_scr_meta.setStyleSheet(f"color:{palette.t3};")
        self.lbl_ng_meta.setStyleSheet(f"color:{palette.t3};")
        self.lbl_foot_hint.setStyleSheet(f"color:{palette.t3};")
        browser_qss = (
            f"QTextBrowser{{background:{palette.bg2}; color:{palette.t1}; border:1px solid {palette.line}; "
            f"border-radius:9px; padding:6px;}}"
        )
        for tb in (self.txt_events, self.txt_alang, self.txt_crowd, self.txt_screener, self.txt_nightly, self.txt_ask):
            tb.setStyleSheet(browser_qss)
        self._render_all()

    def set_tab(self, tab_key: str) -> None:
        keys = [k for k, _ in self.TAB_OPTIONS]
        if tab_key in keys:
            self.seg.set_current(tab_key, emit=False)
            self.stack.setCurrentIndex(keys.index(tab_key))

    def _on_tab_changed(self, key: str) -> None:
        keys = [k for k, _ in self.TAB_OPTIONS]
        if key in keys:
            self.stack.setCurrentIndex(keys.index(key))

    def set_connection_state(self, online: bool, rev: int, text: str = "") -> None:
        pal = self.pal
        if online:
            dot = pal.live if not pal.stealth else pal.t2
            msg = f"● 在线 · v{rev}"
        else:
            dot = pal.t3
            msg = text or "○ 离线"
        self.lbl_conn.setStyleSheet(f"color: {dot};")
        self.lbl_conn.setText(msg)

    def update_hub_data(self, hub: Dict[str, Any]) -> None:
        if isinstance(hub, dict):
            self._hub = hub
        self._render_all()

    def _render_all(self) -> None:
        pal = self.pal
        hub = self._hub or {}
        brief = hub.get("brief") or {}
        if brief:
            sym_p = float(brief.get("symbol_price") or 0)
            sym_chg = float(brief.get("symbol_chg") or 0)
            light = str(brief.get("signal_light") or "neutral")
            dot = {
                "bull": pal.live if not pal.stealth else pal.t1,
                "caution": pal.warn if not pal.stealth else pal.t2,
                "danger": pal.up if not pal.stealth else pal.t1,
            }.get(light, pal.t3)
            sig_t = str(brief.get("signal_text") or "箱体观察")
            reg = brief.get("regime") or {}
            reg_tag = f" [{reg['effective_state']}]" if isinstance(reg, dict) and reg.get("effective_state") else ""
            px_s = f"{sym_p:.3f} ({sym_chg:+.2f}%)" if sym_p > 0 else "--"
            self.lbl_brief_left.setText(f"<span style='color:{dot};'>●</span> {_esc(sig_t)}{_esc(reg_tag)} · {px_s}")
            mv = brief.get("market_volume") or {}
            sent = brief.get("sentiment") or {}
            r_parts = []
            if sent.get("score") is not None:
                r_parts.append(f"情绪{sent['score']}({sent.get('label', '')})")
            if mv.get("total_amount_yi"):
                amt_yi = float(mv["total_amount_yi"])
                amt_s = f"{amt_yi / 10000:.2f}万亿" if amt_yi >= 10000 else f"{amt_yi:.0f}亿"
                vt = f" {mv['vol_trend_label']}" if mv.get("vol_trend_label") else ""
                r_parts.append(f"{amt_s}{vt}")
            self.lbl_brief_right.setText(" · ".join(r_parts) if r_parts else "已同步")

        self._render_events(hub.get("events") or [])
        self._render_alang(hub.get("alang_posts") or [])
        self._render_crowd(
            hub.get("crowd_posts") or [],
            hub.get("crowd_summary") or {},
            hub.get("crowd_ai_summary") or {},
        )
        self._render_screener(hub.get("screener") or {})
        self._render_nightly(hub.get("nightly_review") or {})
        self._render_ask()

    def _card_css(self) -> str:
        pal = self.pal
        return (
            f"<style>"
            f"body{{font-family:'Microsoft YaHei UI'; font-size:12px; color:{pal.t1}; margin:0;}}"
            f".card{{border-bottom:1px solid {pal.line}; padding:7px 2px;}}"
            f".meta{{font-size:11px; color:{pal.t3}; font-family:Bahnschrift,'Microsoft YaHei UI';}}"
            f".tag{{color:{pal.accent if not pal.stealth else pal.t2}; font-weight:600;}}"
            f".body{{color:{pal.t2}; margin-top:3px; line-height:1.45;}}"
            f".ai{{color:{pal.warn if not pal.stealth else pal.t2}; margin-top:4px; line-height:1.4;}}"
            f"pre{{white-space:pre-wrap; font-family:'Microsoft YaHei UI'; font-size:12px; color:{pal.t2}; line-height:1.5; margin:4px 0;}}"
            f"</style>"
        )

    @staticmethod
    def _set_html_keep_scroll(widget: Any, html_text: str) -> None:
        sb = widget.verticalScrollBar()
        old_val = sb.value() if sb is not None else 0
        widget.setHtml(html_text)
        if sb is not None and old_val > 0:
            sb.setValue(min(old_val, sb.maximum()))

    def _render_strategy_card(self, brief: Dict[str, Any]) -> str:
        """在事件流顶部渲染阿狼主体系权限/做T/斐波那契与兰斯洛t均线概览卡。"""
        reg = brief.get("regime") or {}
        t_sig = brief.get("intraday_t") or {}
        swp = brief.get("swing_protection") or {}
        m15 = ((brief.get("ma55_symbol") or {}).get("m15") or {}) if isinstance(brief.get("ma55_symbol"), dict) else {}
        lines: list[str] = []
        if isinstance(reg, dict) and reg.get("effective_state"):
            m144 = f" · MA144={float(reg['ma144']):.1f}" if reg.get("ma144") else ""
            lines.append(
                f"<b>阿狼权限：</b>{_esc(reg['effective_state'])}（{_esc(reg.get('state_label') or '')}）· "
                f"{_esc(reg.get('position_cap') or '')}{m144}"
            )
        if isinstance(t_sig, dict) and t_sig.get("window_label"):
            rls = "、".join(str(r.get("label") or "") for r in (t_sig.get("forbid_redlines") or []) if isinstance(r, dict))
            warn = f" · <span class='ai'>禁买：{rls}</span>" if rls else ""
            if t_sig.get("low_open_gap_fail_sell"):
                warn += " · <span class='ai'>⚠️低开3×15m缺口卖点</span>"
            lines.append(
                f"<b>15m做T：</b>{_esc(t_sig.get('t_permission') or '')} · {_esc(t_sig.get('yellow_white_label') or '')}{warn}"
            )
        if isinstance(swp, dict) and swp.get("f382"):
            rub = swp.get("rubbing_line") or {}
            rub_s = f" · 揉搓:{_esc(rub.get('label') or '')}" if rub.get("triggered") else ""
            lines.append(
                f"<b>斐波/止损：</b>0.382={float(swp['f382']):.3f} / 0.618={float(swp.get('f618') or 0):.3f} · "
                f"13日止损={float(swp.get('stop_13d_price') or 0):.3f}{rub_s}"
            )
        if isinstance(m15, dict) and m15.get("ma55"):
            m20_s = f"20={float(m15['ma20']):.3f} / " if m15.get("ma20") else ""
            m233_s = f" / 233={float(m15['ma233']):.3f}" if m15.get("ma233") else ""
            lines.append(f"<b>兰斯洛t 15m：</b>{m20_s}55={float(m15['ma55']):.3f}{m233_s}")
        if not lines:
            return ""
        return "<div class='card'>" + "<div class='body'>" + "<br/>".join(lines) + "</div></div>"

    def _render_events(self, events: List[Dict[str, Any]]) -> None:
        brief = (self._hub or {}).get("brief") or {}
        strat_card = self._render_strategy_card(brief)
        if not events:
            self._set_html_keep_scroll(
                self.txt_events,
                self._card_css() + strat_card + "<p class='meta'>暂无云端事件，等待盘中信号或点击右上角刷新。</p>",
            )
            return
        blocks: list[str] = [self._card_css(), strat_card]
        for ev in events[:40]:
            t_s = _esc(str(ev.get("time_str") or "")[5:16])
            cat = _cat_label(str(ev.get("category") or ""), self.pal.stealth)
            title = _esc(ev.get("title") or "")
            body = _esc(ev.get("body") or "").replace("\n", "<br/>")
            ai_b = _esc(ev.get("ai_brief") or "").replace("\n", "<br/>")
            ai_html = f"<div class='ai'>🤖 AI：{ai_b}</div>" if ai_b else ""
            blocks.append(
                f"<div class='card'><div class='meta'>{t_s} · <span class='tag'>[{_esc(cat)}]</span></div>"
                f"<div><b>{title}</b></div>"
                + (f"<div class='body'>{body}</div>" if body else "")
                + ai_html
                + "</div>"
            )
        self._set_html_keep_scroll(self.txt_events, "".join(blocks))

    @staticmethod
    def _safe_nga_link(url: Any) -> str:
        u = str(url or "").strip()
        if u.startswith(("https://bbs.nga.cn/", "https://ngabbs.com/", "https://nga.178.com/")):
            return f" · <a href='{_esc(u)}' style='color:inherit;text-decoration:none;'>原帖↗</a>"
        return ""

    def _render_alang(self, posts: List[Dict[str, Any]]) -> None:
        if not posts:
            self._set_html_keep_scroll(self.txt_alang, self._card_css() + "<p class='meta'>暂无阿狼发言缓存。</p>")
            return
        blocks = [self._card_css()]
        for p in posts[:25]:
            lou = _esc(p.get("lou", ""))
            pdate = _esc(str(p.get("post_date") or "")[5:16])
            cat = _esc(p.get("category") or "盘面")
            edit_tag = " · <span class='ai'>[编辑]</span>" if p.get("is_edited") else ""
            link_html = self._safe_nga_link(p.get("url"))
            qt = ""
            if p.get("quote_text"):
                qa = _esc(p.get("quote_author") or "楼友")
                qt = f"<div class='meta'>回复 {qa}：{_esc(str(p.get('quote_text'))[:80])}</div>"
            snap_s = str(p.get("market_snapshot") or "").strip()
            snap_html = f"<div class='meta'>{_esc(snap_s)}</div>" if snap_s else ""
            body = _esc(p.get("body_text") or "").replace("\n", "<br/>")
            blocks.append(
                f"<div class='card'><div class='meta'>#{lou} · {pdate} · <span class='tag'>[{cat}]</span>{edit_tag}{link_html}</div>"
                f"{qt}<div class='body'>{body}</div>{snap_html}</div>"
            )
        self._set_html_keep_scroll(self.txt_alang, "".join(blocks))

    def _render_crowd(
        self,
        posts: List[Dict[str, Any]],
        summary: Dict[str, Any],
        ai_summary: Dict[str, Any],
    ) -> None:
        meta_parts: list[str] = [f"全楼 {len(posts)} 条"]
        if isinstance(summary, dict):
            sent_lbl = str(summary.get("sentiment_label") or summary.get("mood_label") or "").strip()
            if sent_lbl:
                meta_parts.append(sent_lbl)
            hi_cnt = int(summary.get("high_score_count") or 0)
            if hi_cnt > 0:
                meta_parts.append(f"高赞{hi_cnt}")
            hot_kw = summary.get("top_keywords") or summary.get("hot_tickers") or []
            if isinstance(hot_kw, list) and hot_kw:
                kw_strs = []
                for item in hot_kw[:3]:
                    if isinstance(item, (list, tuple)) and item:
                        kw_strs.append(str(item[0]))
                    elif isinstance(item, dict) and item.get("word"):
                        kw_strs.append(str(item["word"]))
                    elif isinstance(item, str):
                        kw_strs.append(item)
                if kw_strs:
                    meta_parts.append("热词:" + "/".join(kw_strs))
        self.lbl_crowd_meta.setText(" · ".join(meta_parts) if posts else "暂无全楼缓存，可点右侧刷新全楼")

        blocks = [self._card_css()]
        if isinstance(ai_summary, dict) and str(ai_summary.get("content") or "").strip():
            gen_at = _esc(str(ai_summary.get("generated_at") or "")[5:16])
            model = _esc(ai_summary.get("model") or "")
            content = _esc(str(ai_summary.get("content") or "").strip()).replace("\n", "<br/>")
            blocks.append(
                f"<div class='card'><div class='meta'><span class='tag'>[AI全楼解读]</span> {gen_at} {model}</div>"
                f"<div class='ai'>{content}</div></div>"
            )

        if not posts:
            blocks.append("<p class='meta'>暂无全楼楼友发言缓存，点击右上角「刷新全楼」即可从 VPS 拉取。</p>")
            self._set_html_keep_scroll(self.txt_crowd, "".join(blocks))
            return

        role_map = (
            {"primary": "A", "watch": "W", "crowd": "C"}
            if self.pal.stealth
            else {"primary": "主讲", "watch": "关注", "crowd": "楼友"}
        )
        for p in posts[:40]:
            lou = _esc(p.get("lou", ""))
            pdate = _esc(str(p.get("post_date") or "")[5:16])
            role = str(p.get("role") or "crowd")
            role_lbl = role_map.get(role, "楼友")
            author = _esc(p.get("author_name") or f"UID{p.get('author_id', '')}")
            score = int(p.get("score") or 0)
            score_s = f" · 👍{score}" if score > 0 else ""
            link_html = self._safe_nga_link(p.get("url"))
            qt = ""
            if p.get("quote_text"):
                qa = _esc(p.get("quote_author") or "楼友")
                qt = f"<div class='meta'>回复 {qa}：{_esc(str(p.get('quote_text'))[:70])}</div>"
            body = _esc(p.get("body_text") or "").replace("\n", "<br/>")
            blocks.append(
                f"<div class='card'><div class='meta'><span class='tag'>[{_esc(role_lbl)}]</span> "
                f"{author} · #{lou} · {pdate}{score_s}{link_html}</div>"
                f"{qt}<div class='body'>{body}</div></div>"
            )
        self._set_html_keep_scroll(self.txt_crowd, "".join(blocks))

    def _render_screener(self, scr: Dict[str, Any]) -> None:
        if not scr or not scr.get("report_text"):
            self.lbl_scr_meta.setText("暂无筛选数据，可点右侧立即扫描")
            self._set_html_keep_scroll(self.txt_screener, self._card_css() + "<p class='meta'>暂无双跌停筛选结果。</p>")
            return
        cands = scr.get("candidates") or []
        sent = scr.get("sentiment") or {}
        s_txt = f" | {sent['summary']}" if sent.get("summary") else ""
        self.lbl_scr_meta.setText(f"【边缘打野·固定小仓】{scr.get('date', '')} · 跌停{scr.get('pool_total', 0)} · 入围{len(cands)}{s_txt}")
        self._set_html_keep_scroll(self.txt_screener, self._card_css() + f"<pre>{_esc(scr.get('report_text') or '')}</pre>")

    def _render_nightly(self, rev: Dict[str, Any]) -> None:
        if not rev or not rev.get("content"):
            self.lbl_ng_meta.setText("暂无复盘剧本（交易日 20:30 生成）")
            self._set_html_keep_scroll(self.txt_nightly, self._card_css() + "<p class='meta'>暂无晚间复盘剧本。</p>")
            return
        self.lbl_ng_meta.setText(
            f"{rev.get('date', '')} · {rev.get('model', '')} · 阿狼{rev.get('alang_count', 0)}条"
        )
        self._set_html_keep_scroll(self.txt_nightly, self._card_css() + f"<pre>{_esc(rev.get('content') or '')}</pre>")

    def _render_ask(self) -> None:
        if not self._qa_history:
            self.txt_ask.setHtml(
                self._card_css()
                + "<p class='meta'>直接提问即可实时结合你当前的持仓、15m55、大盘与阿狼近 5 日发言作答。</p>"
            )
            return
        blocks = [self._card_css()]
        for item in self._qa_history[-10:]:
            q = _esc(item.get("q") or "")
            a = _esc(item.get("a") or "").replace("\n", "<br/>")
            m = _esc(item.get("model") or "")
            blocks.append(
                f"<div class='card'><div><b>问：</b>{q}</div>"
                f"<div class='meta'>{m}</div>"
                f"<div class='body'>{a}</div></div>"
            )
        self.txt_ask.setHtml("".join(blocks))

    def _on_trigger_crowd_refresh(self) -> None:
        self.btn_run_crowd.setEnabled(False)
        self.lbl_crowd_meta.setText("正在从 NGA 拉取最新全楼发言...")

        def _done(ok: bool, msg: str, _res: dict) -> None:
            self.btn_run_crowd.setEnabled(True)
            if not ok:
                self.lbl_crowd_meta.setText(msg or "刷新全楼失败")

        self.ctl.run_cloud_action("crowd_refresh", done=_done)

    def _on_trigger_screener(self) -> None:
        self.btn_run_scr.setEnabled(False)
        self.lbl_scr_meta.setText("正在全市场扫描跌停池...")

        def _done(ok: bool, msg: str, _res: dict) -> None:
            self.btn_run_scr.setEnabled(True)
            if not ok:
                self.lbl_scr_meta.setText(msg or "筛选失败")

        self.ctl.run_cloud_action("screener", done=_done)

    def _on_trigger_nightly(self) -> None:
        self.btn_run_ng.setEnabled(False)
        self.lbl_ng_meta.setText("正在生成晚间复盘剧本...")

        def _done(ok: bool, msg: str, _res: dict) -> None:
            self.btn_run_ng.setEnabled(True)
            if not ok:
                self.lbl_ng_meta.setText(msg or "生成失败")

        self.ctl.run_cloud_action("nightly", done=_done)

    def _send_question(self, raw_q: str) -> None:
        q = str(raw_q or "").strip()
        if not q or self._ask_busy:
            return
        self._ask_busy = True
        self.btn_send_ask.setEnabled(False)
        self.ed_ask.clear()
        self._qa_history.append({"q": q, "a": "思考中（正在汇总盘面与阿狼近5日发言）...", "model": ""})
        self._render_ask()

        def _done(ok: bool, msg: str, res: dict) -> None:
            self._ask_busy = False
            self.btn_send_ask.setEnabled(True)
            reply = res.get("reply") if isinstance(res, dict) else None
            if ok and isinstance(reply, dict) and reply.get("answer"):
                self._qa_history[-1] = {
                    "q": q,
                    "a": str(reply["answer"]),
                    "model": str(reply.get("model") or ""),
                }
            else:
                self._qa_history[-1] = {"q": q, "a": f"失败：{msg or '未响应'}", "model": ""}
            self._render_ask()

        self.ctl.run_cloud_action("ask", payload={"question": q}, done=_done)
