"""主控：把球、面板、托盘、老板键、行情轮询、提醒和各个窗口串起来。

面板（app.ui.panel）只管画，数据和操作都找这里要。弹窗在用到时才导入（app.ui.dialogs、app.ui.ledger_window）。
live=False 时不联网、不建托盘、不注册老板键、不开定时器，冒烟截图脚本用它。
"""

from __future__ import annotations

import bisect
import sys
import time
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Set, Tuple

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QCursor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QMenu, QPushButton, QSystemTrayIcon, QWidget

from core.sync_schema import canonical_digest
from app.account import AccountView, build_view
from app.alerts import AlertEngine, Ma55Watcher, MoveWatcher, VolumeInflectionWatcher, rules_now
from app.cloud_client import CloudApiError, CloudClient
from app.hotkey import GlobalHotkeyManager, HotkeySignalBridge, set_windows_autostart
from app.portfolio import ORB_STYLES, SORT_MODES, PositionMetrics, PriceAlert, get_today_str
from app.sync_bridge import apply_remote_sync_state, build_local_sync_state, holding_differences
from concurrent.futures import ThreadPoolExecutor
from app.quote_service import (
    BEIJING_TZ,
    INDEX_LABEL_MAP,
    IntradayData,
    KBar,
    Ma55Snapshot,
    MarketVolumeBaseline,
    MarketVolumeSnapshot,
    MinBar,
    Quote,
    VolumeTrend,
    compute_ma55_snapshot,
    compute_market_volume_snapshot,
    compute_moving_averages,
    compute_stock_volume_trend,
    fetch_intraday_minute,
    fetch_kline_daily,
    fetch_kline_minutes,
    fetch_market_volume_baseline,
    fetch_quotes,
    get_market_status,
    hhmm_to_slot,
    is_continuous_trading,
    should_poll_quotes_fast,
)
from app.store import Store
from app.ui import fmt
from app.ui.base import CardDialog
from app.ui.charts import PriceLevel, Series, TradeMark, build_series, minute_slot
from app.ui.orb import OrbState, OrbWindow
from app.ui.panel import HeaderData, IndexItem, PanelWindow, RowData
from app.ui.quiet_panel import QuietPanel
from app.ui.theme import Palette, build_app_icon, get_palette, menu_qss
from app.ui import capture
from app.ui.toast import ToastHost

SH_INDEX = "sh000001"
SZ_INDEX = "sz399001"
HS300_INDEX = "sh000300"
CSI1000_INDEX = "sh000852"
SORT_LABELS = {"default": "默认顺序", "daily": "按今日盈亏", "pct": "按涨跌幅", "value": "按市值"}
SLOW_POLL_MS = 15_000  # 非交易时段多久看一次状态
STALE_SECONDS = 300  # 非交易时段行情最多多久补抓一次
INTRADAY_STALE = 55  # 交易中分时多久刷新一次
MKLINE_STALE = 180  # 交易中 15m/60m 分钟 K 线多久刷新一次


class _Worker(QObject):
    """常驻后台行情工作器：1 秒实时报价独享主槽，慢速分时/K线走并发子线程池，杜绝队头阻塞。"""

    quotes_ready = Signal(dict, str)
    intraday_ready = Signal(str, object)
    kline_ready = Signal(str, object)
    mkline_ready = Signal(str, object)
    market_vol_ready = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self._slow_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="sf-slow")
        self._closing = False

    def shutdown(self) -> None:
        self._closing = True
        self._slow_pool.shutdown(wait=False, cancel_futures=True)

    @Slot(list)
    def fetch_quotes(self, codes: List[str]) -> None:
        if self._closing:
            return
        try:
            quotes, err = fetch_quotes(codes, timeout=3.5)
        except Exception as exc:  # 网络层出什么错都不能打断轮询
            quotes, err = {}, str(exc)
        if not self._closing:
            self.quotes_ready.emit(quotes, err or "")

    @Slot(list)
    def fetch_intraday(self, codes: List[str]) -> None:
        def _one(code: str) -> None:
            if self._closing:
                return
            try:
                data = fetch_intraday_minute(code, timeout=4.0)
            except Exception:
                data = None
            if not self._closing:
                self.intraday_ready.emit(code, data)

        for code in codes:
            if self._closing:
                break
            self._slow_pool.submit(_one, code)

    @Slot(str)
    def fetch_kline(self, code: str) -> None:
        def _run() -> None:
            if self._closing:
                return
            try:
                bars = fetch_kline_daily(code, count=60, timeout=4.0)
            except Exception:
                bars = []
            if not self._closing:
                self.kline_ready.emit(code, bars)

        if not self._closing:
            self._slow_pool.submit(_run)

    @Slot(list)
    def fetch_mkline(self, codes: List[str]) -> None:
        def _one(code: str) -> None:
            if self._closing:
                return
            out: Dict[str, List[MinBar]] = {}
            for period in ("m15", "m60"):
                if self._closing:
                    return
                try:
                    cnt = 240 if period == "m15" else 80
                    out[period] = fetch_kline_minutes(code, period=period, count=cnt, timeout=4.0)
                except Exception:
                    out[period] = []
            if not self._closing:
                self.mkline_ready.emit(code, out)

        for code in codes:
            if self._closing:
                break
            self._slow_pool.submit(_one, code)

    @Slot()
    def fetch_market_vol(self) -> None:
        def _run() -> None:
            if self._closing:
                return
            try:
                baseline = fetch_market_volume_baseline(timeout=4.5)
            except Exception:
                baseline = None
            if not self._closing:
                self.market_vol_ready.emit(baseline)

        if not self._closing:
            self._slow_pool.submit(_run)


class _CloudWorker(QObject):
    """独立云端协同后台：15 秒轮询/同步走快通道，耗时 AI 问答/选股/复盘走独立线程池避免阻塞。"""

    poll_ready = Signal(bool, int, str, dict)
    hub_ready = Signal(bool, str, dict)
    push_ready = Signal(bool, int, str, dict)
    action_ready = Signal(str, bool, str, dict)

    def __init__(self) -> None:
        super().__init__()
        self._action_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sf-cloud-act")
        self._closing = False

    def shutdown(self) -> None:
        self._closing = True
        self._action_pool.shutdown(wait=False, cancel_futures=True)

    @Slot(str, str, int, int)
    def poll(self, base_url: str, token: str, since_id: int, state_rev: int) -> None:
        if self._closing:
            return
        cli = CloudClient(base_url, token)
        try:
            res = cli.poll(since_id=since_id, state_rev=state_rev, timeout=8.0)
            if not self._closing:
                self.poll_ready.emit(True, 200, "", res)
        except CloudApiError as exc:
            if not self._closing:
                self.poll_ready.emit(False, exc.status, str(exc), exc.payload)
        except Exception as exc:
            if not self._closing:
                self.poll_ready.emit(False, 0, str(exc), {})

    @Slot(str, str)
    def fetch_hub(self, base_url: str, token: str) -> None:
        if self._closing:
            return
        cli = CloudClient(base_url, token)
        try:
            res = cli.fetch_hub(timeout=10.0)
            if not self._closing:
                self.hub_ready.emit(True, "", res)
        except Exception as exc:
            if not self._closing:
                self.hub_ready.emit(False, str(exc), {})

    @Slot(str, str, dict, int, bool)
    def push_state(self, base_url: str, token: str, state: dict, base_rev: int, force: bool) -> None:
        if self._closing:
            return
        cli = CloudClient(base_url, token)
        try:
            res = cli.push_state(state, base_revision=base_rev, force=force, timeout=10.0)
            if not self._closing:
                self.push_ready.emit(True, 200, str(res.get("message") or ""), res)
        except CloudApiError as exc:
            if not self._closing:
                self.push_ready.emit(False, exc.status, str(exc), exc.payload)
        except Exception as exc:
            if not self._closing:
                self.push_ready.emit(False, 0, str(exc), {})

    @Slot(str, str, str, str, dict)
    def run_action(self, req_id: str, base_url: str, token: str, kind: str, payload: dict) -> None:
        def _run() -> None:
            if self._closing:
                return
            cli = CloudClient(base_url, token)
            try:
                if kind == "ask":
                    res = cli.ask_ai(str((payload or {}).get("question") or ""), timeout=60.0)
                elif kind == "screener":
                    res = cli.trigger_screener(push=bool((payload or {}).get("push", False)), timeout=90.0)
                elif kind == "nightly":
                    res = cli.trigger_nightly_review(push=bool((payload or {}).get("push", False)), timeout=210.0)
                elif kind == "crowd_refresh":
                    res = cli.refresh_crowd(timeout=25.0)
                else:
                    res = {}
                if not self._closing:
                    self.action_ready.emit(req_id, bool(res.get("ok", True)), str(res.get("message") or ""), res)
            except Exception as exc:
                if not self._closing:
                    self.action_ready.emit(req_id, False, str(exc), {})

        if not self._closing:
            self._action_pool.submit(_run)


def _orb_money(v: float) -> str:
    """球心的大数字：+775、-1,234、+1.2万、+123万。"""
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    a = abs(v)
    if a >= 1_000_000:
        return f"{sign}{a / 10000:.0f}万"
    if a >= 10_000:
        return f"{sign}{a / 10000:.1f}万"
    if a >= 100:
        return f"{sign}{a:,.0f}"
    return f"{sign}{a:.1f}" if a else "0"


def _b(text: str, color: str = "", num: bool = True) -> str:
    style = "font-family:Bahnschrift; font-weight:600;" if num else "font-weight:600;"
    if color:
        style += f" color:{color};"
    return f"<span style='{style}'>{text}</span>"


class FloaterApp(QObject):
    _sig_quotes = Signal(list)
    _sig_intraday = Signal(list)
    _sig_kline = Signal(str)
    _sig_mkline = Signal(list)
    _sig_market_vol = Signal()
    _sig_cloud_poll = Signal(str, str, int, int)
    _sig_cloud_hub = Signal(str, str)
    _sig_cloud_push = Signal(str, str, dict, int, bool)
    _sig_cloud_action = Signal(str, str, str, str, dict)

    def __init__(self, app: QApplication, store: Optional[Store] = None, live: bool = True) -> None:
        super().__init__()
        self.app = app
        self.live = live
        self.store = store or Store()
        self.palette: Palette = get_palette(self.settings.theme)

        # 行情
        self.quotes: Dict[str, Quote] = {}
        self.intraday: Dict[str, IntradayData] = {}
        self.intraday_failed: Set[str] = set()
        self._intraday_at: Dict[str, float] = {}
        self._intraday_pending: Set[str] = set()
        self._kline: Dict[Tuple[str, str], List[KBar]] = {}
        self._kline_pending: Set[str] = set()
        self._mkline: Dict[str, Dict[str, List[MinBar]]] = {}
        self._mkline_at: Dict[str, float] = {}
        self._mkline_pending: Set[str] = set()
        self.market_vol_baseline: Optional[MarketVolumeBaseline] = None
        self._market_vol_pending = False
        self._market_vol_at = -1e9
        self._market_vol_day = ""
        self._mkt_vol_slots: Dict[int, float] = {}
        self._mkt_vol_slots_date = ""
        self._quote_busy = False
        self._quote_sent = 0.0
        self._last_ok = 0.0
        self._last_update = ""
        self._error = ""
        self._today = get_today_str()
        self._last_active: Optional[bool] = None
        self.view: AccountView = build_view(self.store.state, self.quotes)

        # 面板状态：默认合并显示全部（持仓 + 自选观察），无需来回切换
        self.tab = "all"
        self.selected = ""
        self.index_selected = ""
        self.chart_mode = "t"
        self.index_mode = "t"
        self._dialog_depth = 0
        self._menu_depth = 0
        self._hover_in = {"orb": False, "panel": False}
        self._hover_opened = False
        self._ledger = None
        self._hidden_ledger = False
        self._cloud_hub = None
        self._hidden_cloud_hub = False
        self.cloud_online = False
        self._cloud_brief: Dict[str, object] = {}
        self._cloud_hub_cache: Dict[str, object] = {}
        self._cloud_hub_at = 0.0  # 上次取到完整数据的时刻（monotonic）
        self._cloud_action_cbs: Dict[str, object] = {}
        self._cloud_action_seq = 0
        self._cloud_poll_busy = False
        self._cloud_push_busy = False
        self._cloud_dirty = False
        self._cloud_pending_push_after_poll = False
        self._cloud_auth_failed = False
        self._cloud_checked = False  # 本次启动后是否核对过两边持仓
        self._cloud_conflict: Optional[dict] = None  # 两边持仓对不上时云端那一份；处理完之前不上传
        self._cloud_last_digest = ""
        self._cloud_push_timer = self._single_shot(800, self._flush_cloud_push)
        self._orb_save_timer = self._single_shot(400, self.store.save_config)
        self._cleaned_up = False
        self._hotkey_tried = ""
        self._started = False
        self._peek_mode = ""  # 临时切到的面板（full / quiet），收起后清空

        s = self.settings
        self.orb = OrbWindow(self.palette, s.orb_style, s.always_on_top, size=s.orb_size, quiet=s.orb_quiet)
        self.orb.clicked.connect(self.on_orb_clicked)
        self.orb.context_requested.connect(self.show_orb_menu)
        self.orb.position_changed.connect(self._on_orb_moved)
        self.orb.hovered.connect(lambda inside: self.on_hover("orb", inside))
        self.full = PanelWindow(self)  # 完整面板
        self.quiet = QuietPanel(self)  # 精简清单（摸鱼用）
        for w in (self.full, self.quiet):
            w.installEventFilter(self)
        self.toasts = ToastHost(self)
        self.alerts = AlertEngine()
        self.moves = MoveWatcher()
        self.vol_watcher = VolumeInflectionWatcher()
        self.ma55_watcher = Ma55Watcher()

        self._render_timer = self._single_shot(60, self._render)
        self._expand_timer = self._single_shot(220, self._expand_from_hover)
        self._collapse_timer = self._single_shot(480, self._collapse_from_hover)

        self.tray: Optional[QSystemTrayIcon] = None
        self._hotkey_mgr: Optional[GlobalHotkeyManager] = None
        if live:
            self._thread = QThread()
            self._worker = _Worker()
            self._worker.moveToThread(self._thread)
            self._thread.finished.connect(self._worker.deleteLater)
            self._sig_quotes.connect(self._worker.fetch_quotes, Qt.QueuedConnection)
            self._sig_intraday.connect(self._worker.fetch_intraday, Qt.QueuedConnection)
            self._sig_kline.connect(self._worker.fetch_kline, Qt.QueuedConnection)
            self._sig_mkline.connect(self._worker.fetch_mkline, Qt.QueuedConnection)
            self._sig_market_vol.connect(self._worker.fetch_market_vol, Qt.QueuedConnection)
            self._worker.quotes_ready.connect(self._on_quotes)
            self._worker.intraday_ready.connect(self._on_intraday)
            self._worker.kline_ready.connect(self._on_kline)
            self._worker.mkline_ready.connect(self._on_mkline)
            self._worker.market_vol_ready.connect(self._on_market_vol)
            self._thread.start()

            self.tray = QSystemTrayIcon(self)
            self.tray.activated.connect(self._on_tray_activated)
            self._tray_menu = QMenu()
            self._tray_menu.aboutToShow.connect(lambda: self._fill_menu(self._tray_menu, tray=True))
            self.tray.setContextMenu(self._tray_menu)

            self._hotkey_bridge = HotkeySignalBridge()
            self._hotkey_bridge.triggered.connect(self.toggle_visible)
            self._hotkey_mgr = GlobalHotkeyManager()
            app.installNativeEventFilter(self._hotkey_mgr)
            app.screenRemoved.connect(lambda _s: self.orb.ensure_on_screen())
            app.screenAdded.connect(lambda _s: self.orb.ensure_on_screen())

            self._poll_timer = QTimer(self)
            self._poll_timer.timeout.connect(self._on_poll)
            self._intraday_timer = QTimer(self)
            self._intraday_timer.setInterval(30_000)
            self._intraday_timer.timeout.connect(lambda: (self.refresh_intraday(), self.refresh_mkline()))
            self._minute_timer = QTimer(self)
            self._minute_timer.setInterval(60_000)
            self._minute_timer.timeout.connect(self._on_minute)

            self._cloud_thread = QThread()
            self._cloud_worker = _CloudWorker()
            self._cloud_worker.moveToThread(self._cloud_thread)
            self._cloud_thread.finished.connect(self._cloud_worker.deleteLater)
            self._sig_cloud_poll.connect(self._cloud_worker.poll, Qt.QueuedConnection)
            self._sig_cloud_hub.connect(self._cloud_worker.fetch_hub, Qt.QueuedConnection)
            self._sig_cloud_push.connect(self._cloud_worker.push_state, Qt.QueuedConnection)
            self._sig_cloud_action.connect(self._cloud_worker.run_action, Qt.QueuedConnection)
            self._cloud_worker.poll_ready.connect(self._on_cloud_poll)
            self._cloud_worker.hub_ready.connect(self._on_cloud_hub)
            self._cloud_worker.push_ready.connect(self._on_cloud_push)
            self._cloud_worker.action_ready.connect(self._on_cloud_action)
            self._cloud_thread.start()

            self._cloud_timer = QTimer(self)
            self._cloud_timer.timeout.connect(self._poll_cloud)

        self._apply_settings(initial=True)

    # ================================================================ 基础

    @property
    def settings(self):
        return self.store.config.settings

    @property
    def panel(self):
        """当前看到的面板：精简清单或完整面板。临时切过去的（_peek_mode）优先，面板一收起就回到设置里的默认。"""
        mode = self._peek_mode or self.settings.panel_mode
        return self.full if mode == "full" else self.quiet

    def _single_shot(self, ms: int, slot) -> QTimer:
        t = QTimer(self)
        t.setSingleShot(True)
        t.setInterval(ms)
        t.timeout.connect(slot)
        return t

    def start(self) -> None:
        """显示球并开始拉行情（main.py 调用）。"""
        s = self.settings
        self.orb.restore(s.window_x, s.window_y, s.dock_edge)
        self.orb.show()
        if self.tray is not None:
            self.tray.show()
        self._started = True
        self._render()
        if self.live:
            if s.auto_start and getattr(sys, "frozen", False):
                set_windows_autostart(True)  # exe 挪过位置后刷新开机启动路径
            self.refresh_quotes(force=True)
            self.refresh_market_vol()
            self.refresh_mkline(force=True)
            self._schedule_poll()
            self._intraday_timer.start()
            self._minute_timer.start()
            self._schedule_cloud_poll()
            QTimer.singleShot(900, self._poll_cloud)

    def eventFilter(self, obj, e) -> bool:  # type: ignore[override]
        if obj in (self.full, self.quiet) and e.type() == QEvent.WindowActivate:
            self._hover_opened = False  # 点进了面板：不再随鼠标移开而收起
        return False

    def name_of(self, code: str) -> str:
        if self.palette.stealth:
            if code in INDEX_LABEL_MAP:
                return INDEX_LABEL_MAP[code][1]
            return f"#{code[2:][-4:]}"
        if code in INDEX_LABEL_MAP:
            return INDEX_LABEL_MAP[code][0]
        q = self.quotes.get(code)
        return self.store.name_of(code, q.name if q else "")

    def toast(self, title: str, body: str = "", ms: int = 4000, on_click=None) -> None:
        if self.orb.isVisible():
            anchor = self.orb.orb_rect_global()
        else:
            screen = QGuiApplication.primaryScreen()
            avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
            anchor = QRect(avail.right() - 80, avail.bottom() - 80, 60, 60)
        self.toasts.show(title, body, self.palette, anchor, ms, on_click=on_click)

    # ================================================================ 设置生效

    def _apply_settings(self, initial: bool = False) -> None:
        s = self.settings
        capture.set_enabled(s.hide_from_capture)
        old_key = self.palette.key
        self.palette = get_palette(s.theme)
        pal = self.palette
        self.orb.locked = s.lock_position
        self.orb.set_edge_hide(s.edge_hide)
        self.orb.set_palette(pal)
        self.orb.set_style(s.orb_style if s.orb_style in ORB_STYLES else "liquid")
        self.orb.set_on_top(s.always_on_top)
        self.orb.set_look(s.orb_size, s.orb_quiet)
        self.orb.set_opacity(s.opacity, s.orb_idle_fade)
        for w in (self.full, self.quiet):
            w.set_on_top(s.always_on_top)
            w.apply_palette()
        other = self.quiet if self.panel is self.full else self.full
        if not initial and other.isVisible():  # 设置里换了“点开是精简清单”，开着的面板跟着换
            other.hide_panel()
            self.panel.show_panel(activate=False)
        if self.panel.isVisible():
            self.panel.setWindowOpacity(max(0.3, min(1.0, s.opacity)))
        if not s.show_indices or self.index_selected not in s.indices:
            self.index_selected = ""

        if self.tray is not None:
            self.tray.setIcon(build_app_icon(s.theme))
            self.tray.setToolTip("系统状态" if pal.stealth else f"StockFloater（{s.boss_key} 隐藏 / 显示）")
        if self.live and self._hotkey_mgr is not None and s.boss_key != self._hotkey_tried:
            # 只在老板键变了时重新注册，失败只提示一次
            self._hotkey_tried = s.boss_key
            ok, msg = self._hotkey_mgr.register(s.boss_key, self._hotkey_bridge.triggered.emit)
            if not ok:
                QTimer.singleShot(1200, lambda m=msg: self.toast("老板键没生效", f"{m}。可以在设置里换一个。", 6000))

        if not initial and old_key != pal.key and self._ledger is not None:
            self._ledger.set_palette(pal)
        if not initial and old_key != pal.key and self._cloud_hub is not None:
            self._cloud_hub.apply_palette(pal)
        if not initial:
            self._render()

    def _preview_settings(self, s) -> None:
        """设置窗口里改主题、球样式、透明度时先预览，不保存。"""
        self.palette = get_palette(s.theme)
        self.orb.set_palette(self.palette)
        self.orb.set_style(s.orb_style)
        self.orb.set_look(getattr(s, "orb_size", 46), getattr(s, "orb_quiet", True))
        self.orb.set_opacity(s.opacity, getattr(s, "orb_idle_fade", True))
        self.full.apply_palette()
        self.quiet.apply_palette()
        if self.panel.isVisible():
            self.panel.setWindowOpacity(max(0.3, min(1.0, s.opacity)))
            self.panel.refresh()
        self.orb.set_state(self._orb_state())

    def toggle_privacy(self) -> None:
        self.settings.privacy_mode = not self.settings.privacy_mode
        self.store.save_config()
        self._render()
        if self._ledger is not None and self._ledger.isVisible():
            self._ledger.refresh()

    # ================================================================ 行情刷新

    def _batch_codes(self) -> List[str]:
        s = self.settings
        cfg = self.store.config
        codes: List[str] = [h.code for h in self.store.holdings] + list(cfg.watchlist)
        if s.show_indices:
            codes += s.indices
        if s.show_market_volume:
            codes += [SH_INDEX, SZ_INDEX, HS300_INDEX, CSI1000_INDEX]
        if not self.store.holdings:
            codes.append(SH_INDEX)  # 没有持仓时球上显示上证涨跌
        codes += [a.code for a in cfg.alerts if a.enabled]
        codes += [c.code for c in self.store.state.closed_today]
        out: List[str] = []
        for c in codes:
            if c and c not in out:
                out.append(c)
        return out

    def _schedule_poll(self) -> None:
        s = self.settings
        _status, active = get_market_status()
        if self._last_active is None:
            self._last_active = active
        elif active != self._last_active:
            self._last_active = active
            if s.auto_hide_closed:
                if not active and self.orb.isVisible():
                    self.hide_all()
                elif active and not self.orb.isVisible():
                    self.show_all()
        fast = should_poll_quotes_fast()
        interval = max(1000, int(s.refresh_seconds * 1000)) if fast else SLOW_POLL_MS
        if self._poll_timer.interval() != interval or not self._poll_timer.isActive():
            self._poll_timer.start(interval)

    def _on_poll(self) -> None:
        self._check_day()
        self._schedule_poll()
        self.refresh_quotes(force=False)

    def refresh_quotes(self, force: bool = False) -> None:
        if not self.live:
            self._recompute()
            self._render()
            return
        codes = self._batch_codes()
        if not codes:
            self._recompute()
            self._render()
            return
        if self._quote_busy and time.monotonic() - self._quote_sent < 12:
            return
        if not force and not should_poll_quotes_fast():
            have_all = all(c in self.quotes for c in codes)
            if have_all and time.monotonic() - self._last_ok < STALE_SECONDS:
                self._render()  # 只更新状态文字
                return
        self._quote_busy = True
        self._quote_sent = time.monotonic()
        self._sig_quotes.emit(codes)

    def _record_market_vol_slot(self) -> None:
        """按报价日期记录当日两市分钟累计成交额，避免跨日/盘前旧价污染今日量能槽位。"""
        sh = self.quotes.get(SH_INDEX)
        sz = self.quotes.get(SZ_INDEX)
        if sh is None or sz is None:
            return
        total = max(0.0, sh.amount) + max(0.0, sz.amount)
        if total <= 0:
            return
        qdate = sh.date or sz.date or self._today
        if qdate != self._mkt_vol_slots_date:
            self._mkt_vol_slots.clear()
            self._mkt_vol_slots_date = qdate
        slot = hhmm_to_slot(sh.updated_at or sz.updated_at or "")
        if slot is not None and total > self._mkt_vol_slots.get(slot, 0.0):
            self._mkt_vol_slots[slot] = total

    def _on_quotes(self, quotes: Dict[str, Quote], err: str) -> None:
        self._quote_busy = False
        if quotes:
            self.quotes.update(quotes)
            self._last_ok = time.monotonic()
            self._error = ""
            for q in quotes.values():
                if q.updated_at:
                    self._last_update = q.updated_at
                    break
            self._record_market_vol_slot()
            self._check_alerts()
        elif err:
            self._error = err
        self._recompute()
        self._render()
        if self._ledger is not None and self._ledger.isVisible() and hasattr(self._ledger, "set_quotes"):
            self._ledger.set_quotes(self.quotes)

    def _check_ma55_alerts(self, codes: Iterable[str]) -> List[Tuple[str, str]]:
        """检查上证及持仓的 15m/60m MA55 × 量能共振提醒。"""
        out: List[Tuple[str, str]] = []
        stealth = self.palette.stealth
        for code in codes:
            q = self.quotes.get(code)
            prec = q.precision if q is not None else 2
            name = self.name_of(code)
            for period in ("m15", "m60"):
                snap = self.ma55_for(code, period=period)
                if snap is not None:
                    out += self.ma55_watcher.check(code, snap, name, precision=prec, stealth=stealth)
        return out

    def is_cloud_authoritative(self) -> bool:
        """云端大脑已配置且在线时，由云端统一发出策略与盘面通知，静默桌面本地重复弹窗。"""
        s = self.settings
        return bool(
            getattr(s, "cloud_enabled", True)
            and str(getattr(s, "cloud_token", "") or "").strip()
            and self.cloud_online
            and not getattr(s, "local_alerts_when_cloud_online", False)
        )

    def _check_alerts(self) -> None:
        s = self.settings
        cloud_auth = self.is_cloud_authoritative()
        fired: List[Tuple[str, str]] = []
        trading_now = is_continuous_trading()

        # 仅在连续竞价交易时段评估价格与异动预警（避免非交易时段昨日收盘价或 09:15 虚拟竞价烧掉当日冷却）
        if trading_now:
            if cloud_auth:
                # 主标的的「涨到 / 跌到」由云端提醒（server/sentinel.py 的 own_prices），其余标的的价格预警及全部涨跌幅预警仍由桌面端本地兜底
                primary = str(getattr(s, "cloud_primary_symbol", "sh588170") or "sh588170").strip().lower()
                local_rules = []
                for rule in self.price_rules():
                    if not rule.enabled:
                        continue
                    if rule.code == primary:
                        if rule.pct_limit is not None:
                            local_rules.append(PriceAlert(code=rule.code, enabled=True, pct_limit=rule.pct_limit))
                    else:
                        local_rules.append(rule)
            else:
                local_rules = self.price_rules()

            fired += self.alerts.evaluate(
                self.quotes,
                local_rules,
                disguise_title=s.alert_disguise_title,
                stealth=self.palette.stealth,
            )
            if s.move_alert:
                # 服务端不监测多股急涨急跌/涨跌停，云端在线时仍保留 MoveWatcher
                fired += self.moves.check(self.quotes, self._move_codes(), self.name_of, stealth=self.palette.stealth)
                if not cloud_auth and not self._session_dim():
                    fired += self.vol_watcher.check_market(self.market_volume(), stealth=self.palette.stealth)
                    watch_ma55 = [SH_INDEX] + [h.code for h in self.store.holdings if h.code != SH_INDEX]
                    fired += self._check_ma55_alerts(watch_ma55)
        for title, body in fired:
            self.toast(s.alert_disguise_title or title, body, 8000)
        if fired and s.alert_sound:
            QApplication.beep()

    def _move_codes(self) -> List[str]:
        """异动提醒盯哪些：持仓和自选。"""
        codes = [h.code for h in self.store.holdings]
        return codes + [c for c in self.store.config.watchlist if c not in codes]

    def _recompute(self) -> None:
        self.view = build_view(self.store.state, self.quotes)

    # ---------------------------------------------------------------- 分时、日 K

    def _intraday_codes(self) -> List[str]:
        """面板开着时需要分时的代码：全部持仓 + 自选（行内走势线与顶部账户走势）+ 展开的指数。"""
        if not self.panel.isVisible():
            return []
        codes = [h.code for h in self.store.holdings]
        codes += list(self.store.config.watchlist)
        if self.selected:
            codes.append(self.selected)
        if self.index_selected:
            codes.append(self.index_selected)
        out: List[str] = []
        for c in codes:
            if c and c not in out:
                out.append(c)
        return out

    def refresh_intraday(self, force: bool = False, codes: Optional[List[str]] = None) -> None:
        if not self.live:
            return
        fast = should_poll_quotes_fast()
        now = time.monotonic()
        want = []
        for c in codes if codes is not None else self._intraday_codes():
            if c in self._intraday_pending:
                continue
            age = now - self._intraday_at.get(c, -1e9)
            missing = c not in self.intraday and c not in self.intraday_failed
            if force or missing or (fast and age > INTRADAY_STALE) or (c in self.intraday_failed and age > 120):
                want.append(c)
        if want:
            self._intraday_pending.update(want)
            self._sig_intraday.emit(want)

    @Slot(str, object)
    def _on_intraday(self, code: str, data: object) -> None:
        self._intraday_pending.discard(code)
        self._intraday_at[code] = time.monotonic()
        if isinstance(data, IntradayData) and data.points:
            self.intraday[code] = data
            self.intraday_failed.discard(code)
            s = self.settings
            if (
                s.move_alert
                and not self.is_cloud_authoritative()
                and should_poll_quotes_fast()
                and not self._session_dim()
                and self.store.find(code) is not None
            ):
                trend = self.stock_volume_trend(code)
                fired = self.vol_watcher.check_stock(
                    code,
                    trend,
                    self.quotes.get(code),
                    self.name_of(code),
                    stealth=self.palette.stealth,
                )
                for title, body in fired:
                    self.toast(s.alert_disguise_title or title, body, 8000)
                if fired and s.alert_sound:
                    QApplication.beep()
        elif code not in self.intraday:
            self.intraday_failed.add(code)
        self._render_timer.start()

    def trade_marks(self, code: str) -> List[TradeMark]:
        """今天这只股票记过的买卖，画在走势线上（B 买 / S 卖）。时间用记账时的时间（记一笔里可以改时间）。"""
        from app.ledger import BUY, SELL

        marks: List[TradeMark] = []
        for e in self.store.ledger.entries:
            if e.code != code or e.kind not in (BUY, SELL) or e.date != self._today or e.price <= 0:
                continue
            slot = minute_slot(e.time[11:16])
            if slot is None:
                continue
            marks.append(TradeMark(slot=slot, price=e.price, buy=e.kind == BUY, shares=e.shares, time=e.time[11:16]))
        return marks

    def kline_for(self, code: str) -> Optional[List[KBar]]:
        key = (code, self._today)
        if key in self._kline:
            return self._kline[key]
        if not self.live:
            return []
        if code not in self._kline_pending:
            self._kline_pending.add(code)
            self._sig_kline.emit(code)
        return None

    @Slot(str, object)
    def _on_kline(self, code: str, bars: object) -> None:
        self._kline_pending.discard(code)
        self._kline[(code, self._today)] = list(bars) if isinstance(bars, list) else []
        self._render_timer.start()

    def _mkline_codes(self) -> List[str]:
        """需要拉取 15m/60m 分钟 K 线的标的：上证 + 全部持仓 + 当前展开观察的标的。"""
        codes = [SH_INDEX] + [h.code for h in self.store.holdings]
        if self.panel.isVisible():
            if self.selected:
                codes.append(self.selected)
            if self.index_selected:
                codes.append(self.index_selected)
        out: List[str] = []
        for c in codes:
            if c and c not in out:
                out.append(c)
        return out

    def refresh_mkline(self, force: bool = False, codes: Optional[List[str]] = None) -> None:
        if not self.live:
            return
        fast = should_poll_quotes_fast()
        now = time.monotonic()
        want: List[str] = []
        for c in codes if codes is not None else self._mkline_codes():
            if c in self._mkline_pending:
                continue
            age = now - self._mkline_at.get(c, -1e9)
            cached = self._mkline.get(c)
            missing = not cached or not cached.get("m15")
            if force or missing or (fast and age > MKLINE_STALE):
                want.append(c)
        if want:
            self._mkline_pending.update(want)
            self._sig_mkline.emit(want)

    @Slot(str, object)
    def _on_mkline(self, code: str, payload: object) -> None:
        self._mkline_pending.discard(code)
        self._mkline_at[code] = time.monotonic()
        if isinstance(payload, dict):
            prev = self._mkline.setdefault(code, {})
            for period in ("m15", "m60"):
                bars = payload.get(period)
                if isinstance(bars, list) and bars:
                    prev[period] = bars
            s = self.settings
            if (
                s.move_alert
                and not self.is_cloud_authoritative()
                and should_poll_quotes_fast()
                and not self._session_dim()
                and (code == SH_INDEX or self.store.find(code) is not None)
            ):
                fired = self._check_ma55_alerts([code])
                for title, body in fired:
                    self.toast(s.alert_disguise_title or title, body, 8000)
                if fired and s.alert_sound:
                    QApplication.beep()
        self._render_timer.start()

    def ma55_for(self, code: str, period: str = "m15") -> Optional[Ma55Snapshot]:
        """返回指定标的的 15m 或 60m MA55 × 量能共振实时快照。"""
        bars = (self._mkline.get(code) or {}).get(period)
        if not bars:
            return None
        q = self.quotes.get(code)
        live_p = q.price if q is not None else 0.0
        vt_kind = ""
        if code in (SH_INDEX, SZ_INDEX):
            mv = self.market_volume()
            vt_kind = mv.vol_trend if mv is not None else ""
        else:
            vt_kind = self.stock_volume_trend(code).kind
        return compute_ma55_snapshot(
            bars,
            period=period,
            live_price=live_p,
            now_bj=datetime.now(BEIJING_TZ),
            vol_trend_kind=vt_kind,
        )

    def refresh_market_vol(self, force: bool = False) -> None:
        """抓一次沪深两市昨日逐分钟成交额基准（每日仅抓一次，失败 2 分钟后重试）。"""
        if not self.live or not self.settings.show_market_volume:
            return
        if self._market_vol_pending:
            return
        now = time.monotonic()
        if not force and self.market_vol_baseline is not None and self._market_vol_day == self._today:
            return
        if not force and now - self._market_vol_at < 120:
            return
        self._market_vol_pending = True
        self._market_vol_at = now
        self._sig_market_vol.emit()

    @Slot(object)
    def _on_market_vol(self, baseline: object) -> None:
        self._market_vol_pending = False
        if isinstance(baseline, MarketVolumeBaseline) and baseline.days:
            self.market_vol_baseline = baseline
            self._market_vol_day = self._today
            self._render_timer.start()

    def market_volume(self) -> Optional[MarketVolumeSnapshot]:
        """实时沪深两市量能、较昨日同期放缩量、全天预估、风格差与盘中量能拐点。"""
        if not self.settings.show_market_volume:
            return None
        sh = self.quotes.get(SH_INDEX)
        sz = self.quotes.get(SZ_INDEX)
        qdate = (sh.date if sh is not None else "") or (sz.date if sz is not None else "")
        slots = self._mkt_vol_slots if (qdate and qdate == self._mkt_vol_slots_date) else None
        return compute_market_volume_snapshot(
            sh,
            sz,
            self.market_vol_baseline,
            self.quotes.get(HS300_INDEX),
            self.quotes.get(CSI1000_INDEX),
            today_slots=slots,
        )

    def stock_volume_trend(self, code: str) -> VolumeTrend:
        """返回单只标的或指数当日分时量能拐点（缩量转放量 / 放量转缩量）。"""
        data = self.intraday.get(code)
        if data is None:
            return VolumeTrend()
        if data.date and data.date != self._today and not self._session_dim():
            return VolumeTrend()
        return compute_stock_volume_trend(data)

    def price_rules(self) -> List[PriceAlert]:
        """现在生效的价格预警：自己设的，加上云端跟着行情算的箱体。"""
        return rules_now(self.store.config.alerts, self._cloud_brief)

    def cloud_stop(self, code: str) -> float:
        """云端跟着行情算的止损线；不是主标的，或者云端还没给，就是 0。"""
        b = self._cloud_brief
        return float(b.get("stop_loss") or 0) if "levels_auto" in b and b.get("symbol_code") == code else 0.0

    def alert_levels_for(self, code: str) -> List[PriceLevel]:
        """返回该标的已启用的涨破（压力）/ 跌破（防守）预警、止损线及 15m/60m MA55 参考线，叠加到图表上。"""
        pal = self.palette
        q = self.quotes.get(code)
        prec = q.precision if q is not None else 2
        levels: List[PriceLevel] = []
        seen: Set[Tuple[str, float]] = set()
        stop = self.cloud_stop(code)
        if stop > 0:
            levels.append(PriceLevel(price=stop, label=f"S {stop:.{prec}f}" if pal.stealth else f"止损 {stop:.{prec}f}", color=pal.t2 if pal.stealth else pal.warn))
        for a in self.price_rules():
            if not a.enabled or a.code != code:
                continue
            if a.low_price is not None and a.low_price > 0 and ("low", a.low_price) not in seen:
                seen.add(("low", a.low_price))
                lbl = f"L {a.low_price:.{prec}f}" if pal.stealth else f"防 {a.low_price:.{prec}f}"
                levels.append(PriceLevel(price=a.low_price, label=lbl, color=pal.t2 if pal.stealth else pal.down))
            if a.high_price is not None and a.high_price > 0 and ("high", a.high_price) not in seen:
                seen.add(("high", a.high_price))
                lbl = f"H {a.high_price:.{prec}f}" if pal.stealth else f"压 {a.high_price:.{prec}f}"
                levels.append(PriceLevel(price=a.high_price, label=lbl, color=pal.t2 if pal.stealth else pal.up))
        m15 = self.ma55_for(code, "m15")
        if m15 is not None and m15.ma55 > 0 and ("m15_55", round(m15.ma55, prec)) not in seen:
            seen.add(("m15_55", round(m15.ma55, prec)))
            lbl = f"55 {m15.ma55:.{prec}f}" if pal.stealth else f"15m55 {m15.ma55:.{prec}f}"
            levels.append(PriceLevel(price=m15.ma55, label=lbl, color=pal.t3 if pal.stealth else pal.warn))
        if (
            m15 is not None
            and m15.ma233 is not None
            and m15.ma233 > 0
            and q is not None
            and q.price > 0
            and abs(m15.ma233 / q.price - 1.0) <= 0.08
            and ("m15_233", round(m15.ma233, prec)) not in seen
        ):
            seen.add(("m15_233", round(m15.ma233, prec)))
            lbl = f"233 {m15.ma233:.{prec}f}" if pal.stealth else f"15m233 {m15.ma233:.{prec}f}"
            levels.append(PriceLevel(price=m15.ma233, label=lbl, color=pal.t3 if pal.stealth else pal.up))
        m60 = self.ma55_for(code, "m60")
        if m60 is not None and m60.ma55 > 0 and ("m60_55", round(m60.ma55, prec)) not in seen:
            seen.add(("m60_55", round(m60.ma55, prec)))
            lbl = f"60-55 {m60.ma55:.{prec}f}" if pal.stealth else f"60m55 {m60.ma55:.{prec}f}"
            levels.append(PriceLevel(price=m60.ma55, label=lbl, color=pal.t3 if pal.stealth else pal.accent))
        return levels

    def ma_for(self, code: str, trigger_fetch: bool = False) -> Dict[int, Optional[float]]:
        """返回该标的 MA5 / MA13 / MA20（含今日最新价动态计算）。"""
        bars = self.kline_for(code) if trigger_fetch else self._kline.get((code, self._today))
        if not bars:
            return {5: None, 13: None, 20: None}
        q = self.quotes.get(code)
        return compute_moving_averages(
            bars,
            periods=(5, 13, 20),
            live_price=q.price if q is not None else 0.0,
            live_date=(q.date if q is not None and q.date else self._today),
        )

    # ---------------------------------------------------------------- 跨天、每日快照

    def _check_day(self) -> None:
        today = get_today_str()
        if today == self._today:
            return
        self._today = today
        self.store.refresh()
        self.intraday.clear()
        self.intraday_failed.clear()
        self._intraday_at.clear()
        self._kline = {k: v for k, v in self._kline.items() if k[1] == today}
        self._mkline.clear()
        self._mkline_at.clear()
        self._mkline_pending.clear()
        self.market_vol_baseline = None
        self._market_vol_day = ""
        self._market_vol_at = -1e9
        self._mkt_vol_slots.clear()
        self._mkt_vol_slots_date = ""
        self.alerts.reset()
        self.moves.reset()
        self.vol_watcher.reset()
        self.ma55_watcher.reset()
        self._recompute()
        self._render()
        self.refresh_market_vol(force=True)

    def _on_minute(self) -> None:
        self._check_day()

    # ================================================================ 给球和面板的数据

    def _session_dim(self) -> bool:
        status, _active = get_market_status()
        if status in ("休市", "未开盘"):
            return True
        dates = {q.date for q in self.quotes.values() if q.date}
        return bool(dates) and self._today not in dates  # 工作日但不开市（节假日）

    def _orb_state(self) -> OrbState:
        _status, active = get_market_status()
        dim = self._session_dim()
        privacy = self.settings.privacy_mode
        v = self.view
        if self.store.holdings and v.summary.quoted_count:
            pnl, pct = v.daily_pnl, v.daily_pct
            if privacy:
                return OrbState(main=fmt.signed_pct(pct), sub="今日", value=pnl, pct=pct, dim=dim, animate=active and not dim)
            return OrbState(main=_orb_money(pnl), sub=fmt.signed_pct(pct), value=pnl, pct=pct, dim=dim, animate=active and not dim)
        q = self.quotes.get(SH_INDEX)
        if q is not None and not self.store.holdings:
            label = INDEX_LABEL_MAP[SH_INDEX][1 if self.palette.stealth else 0]
            return OrbState(main=fmt.signed_pct(q.change_pct), sub=label, value=q.change_pct, pct=q.change_pct, dim=dim, animate=active and not dim)
        return OrbState(main="--", sub="", dim=True)

    def header_data(self) -> HeaderData:
        v, s, st = self.view, self.settings, self.store.state
        status, active = get_market_status()
        warn = bool(self._error) and (not self.quotes or time.monotonic() - self._last_ok > 30)
        if warn:
            text = "行情连不上，正在重试"
        elif self._last_update and self.quotes:
            text = f"{status} · {self._last_update} 更新"
        else:
            text = status if self.quotes or not self.live else f"{status} · 正在取行情"
        has = bool(self.store.holdings)
        d = HeaderData(status=text, live=active and not warn, warn=warn, privacy=s.privacy_mode, ready=st.ready, has_holdings=has)
        d.market_value = v.market_value
        d.cash = v.cash
        quoted = v.summary.quoted_count > 0 or not has
        if v.total_assets is not None:
            d.big_label, d.big_value = "总资产", v.total_assets
            d.second_label, d.second, d.second_pct = "累计盈亏", v.total_pnl, v.total_pnl_pct
            d.ratio = v.position_ratio
        else:
            d.big_label = "持仓市值"
            d.big_value = v.market_value if quoted else None
            d.second_label = "持仓盈亏"
            d.second = v.summary.total_pnl if (has and quoted) else None
            d.second_pct = v.summary.total_pnl_pct if has else None
        if has and quoted:
            d.daily, d.daily_pct = v.daily_pnl, v.daily_pct
        elif not has and st.ready:
            d.daily, d.daily_pct = v.daily_pnl, 0.0
        d.spark = self._hero_spark()
        return d

    def _hero_spark(self) -> Series:
        """今天账户盈亏的走势：各持仓 股数 ×（分时价 − 昨收）加总，末尾对齐到实际的今日盈亏。"""
        parts = []
        dim = self._session_dim()
        for h in self.store.holdings:
            data, q = self.intraday.get(h.code), self.quotes.get(h.code)
            if data is None or q is None or q.prev_close <= 0:
                continue
            if data.date and data.date != self._today and not dim:
                continue  # 今天在交易，但手上的分时还是上一个交易日的
            prices, _avg = build_series(data, q.price)
            if len(prices) >= 2:
                parts.append((h.shares, q.prev_close, [x for x, _ in prices], [y for _, y in prices]))
        if not parts:
            return []
        last = max(xs[-1] for _s, _p, xs, _ys in parts)
        step = max(1.0, last / 90.0)
        slots: List[float] = []
        x = 0.0
        while x < last:
            slots.append(x)
            x += step
        slots.append(last)
        values = []
        for slot in slots:
            total = 0.0
            for shares, prev, xs, ys in parts:
                i = bisect.bisect_right(xs, slot) - 1
                price = ys[i] if i >= 0 else prev
                total += shares * (price - prev)
            values.append(total)
        if len(values) >= 2:
            offset = self.view.daily_pnl - values[-1]
            n = len(values) - 1
            values = [v + offset * i / n for i, v in enumerate(values)]
        return list(zip(slots, values))

    def index_items(self) -> List[IndexItem]:
        s = self.settings
        if not s.show_indices:
            return []
        items = []
        for code in s.indices:
            q = self.quotes.get(code)
            items.append(IndexItem(code=code, name=self.name_of(code), price=q.price if q and q.price > 0 else None, pct=q.change_pct if q else 0.0))
        return items

    def sort_label(self) -> str:
        return SORT_LABELS.get(self.settings.sort_mode, "默认顺序")

    def _sorted_positions(self) -> List[PositionMetrics]:
        pos = list(self.view.summary.positions)
        mode = self.settings.sort_mode
        if mode == "daily":
            pos.sort(key=lambda p: p.daily_pnl, reverse=True)
        elif mode == "pct":
            pos.sort(key=lambda p: p.change_pct if p.has_quote else -1e9, reverse=True)
        elif mode == "value":
            pos.sort(key=lambda p: p.market_value, reverse=True)
        return pos

    def _series(self, code: str, q: Optional[Quote]) -> Tuple[Series, float]:
        data = self.intraday.get(code)
        if data is None or q is None:
            return [], 0.0
        prices, _ = build_series(data, q.price)
        return prices, (q.prev_close or data.prev_close)

    def _holding_rows(self) -> List[RowData]:
        pal, s = self.palette, self.settings
        privacy, stealth = s.privacy_mode, pal.stealth
        rows: List[RowData] = []
        for p in self._sorted_positions():
            h, q = p.holding, p.quote
            code6 = h.code[2:]
            name = p.stealth_name if stealth else (p.display_name if p.has_quote else self.store.name_of(h.code))
            shares = fmt.MASK if privacy else fmt.shares_text(h.shares)
            sub = [(shares, True)] if stealth else [(code6, True), (" · ", False), (shares, True), (" 股", False)]
            r = RowData(code=h.code, name=name, sub=sub, held=True)
            if p.has_quote and q is not None:
                r.price = f"{q.price:.{q.precision}f}"
                r.raw_price = q.price
                r.pct = q.change_pct
                r.top = fmt.mask(fmt.signed_money(p.daily_pnl), privacy)
                r.top_value = p.daily_pnl
                label = [] if stealth else [("持仓 ", False)]
                r.bottom = label + [(fmt.signed_pct(p.total_pnl_pct) if p.total_pnl_pct is not None else "--", True)]
                r.bottom_value = p.total_pnl
                r.series, r.base = self._series(h.code, q)
            else:
                r.top = "--"
            rows.append(r)
        return rows

    def _watch_rows(self, exclude: Optional[Set[str]] = None) -> List[RowData]:
        stealth = self.palette.stealth
        rows: List[RowData] = []
        for code in self.store.config.watchlist:
            if exclude and code in exclude:
                continue
            q = self.quotes.get(code)
            r = RowData(code=code, name=self.name_of(code), sub=[] if stealth else [(code[2:], True)], held=False)
            if q is not None and q.price > 0:
                r.price = f"{q.price:.{q.precision}f}"
                r.raw_price = q.price
                r.pct = q.change_pct
                r.top = fmt.amount_cn(q.amount) if q.amount > 0 else "--"
                r.bottom = [("换手 ", False), (f"{q.turnover:.2f}%", True)] if q.turnover > 0 else []
                r.series, r.base = self._series(code, q)
            else:
                r.top = "--"
            rows.append(r)
        return rows

    def unified_rows(self) -> Tuple[List[RowData], List[RowData]]:
        """返回 (持仓行列表, 去重后的自选行列表)，供合并单列表视图直接分段展示。"""
        held = self._holding_rows()
        held_codes = {r.code for r in held}
        watch = self._watch_rows(exclude=held_codes)
        return held, watch

    def row_data(self) -> List[RowData]:
        if self.tab == "h":
            return self._holding_rows()
        if self.tab == "w":
            return self._watch_rows()
        held, watch = self.unified_rows()
        return held + watch

    def position_html(self, code: str) -> str:
        pal, privacy = self.palette, self.settings.privacy_mode
        m = lambda text: fmt.mask(text, privacy)  # noqa: E731
        pos = next((p for p in self.view.summary.positions if p.holding.code == code), None)
        stat = self.store.state.stats.get(code)
        if pos is None:
            text = "还没持有这只股票"
            if stat is not None and stat.realized:
                color = pal.up if stat.realized > 0 else pal.down
                text += f"。以前做过，已实现盈亏 {_b(m(fmt.signed_money(stat.realized)), color)}"
            extra = self._defense_and_ma_html(code)
            if extra:
                text += f"<br>{extra}"
            return text
        h = pos.holding
        parts = [f"成本 {_b(f'{h.cost:.3f}')}", f"{_b(m(fmt.shares_text(h.shares)))} 股"]
        if pos.has_quote:
            parts.append(f"市值 {_b(m(fmt.money(pos.market_value)))}")
            w = self.view.weights.get(code)
            if w is not None and self.view.total_assets:
                parts.append(f"占总资产 {_b(f'{w * 100:.0f}%')}")
        html = " · ".join(parts)
        if pos.has_quote:
            color = pal.up if pos.total_pnl > 0 else (pal.down if pos.total_pnl < 0 else pal.t2)
            pct = f" {_b(fmt.signed_pct(pos.total_pnl_pct), color)}" if pos.total_pnl_pct is not None else ""
            html += f"<br>持仓盈亏 {_b(m(fmt.signed_money(pos.total_pnl)), color)}{pct}"
            if pos.is_bought_today:
                html += f" <span style='color:{pal.t3}'>· 今天有买卖，当日盈亏按成交价算</span>"
        if stat is not None and stat.realized:
            color = pal.up if stat.realized > 0 else pal.down
            html += f"<br>以前几轮已实现 {_b(m(fmt.signed_money(stat.realized)), color)}"
        extra = self._defense_and_ma_html(code)
        if extra:
            html += f"<br>{extra}"
        return html

    def _defense_and_ma_html(self, code: str) -> str:
        """均线（MA5/13/20）与防守/压力位距离摘要（两行独立排版，不产生孤立圆点）。"""
        pal = self.palette
        q = self.quotes.get(code)
        if q is None or q.price <= 0:
            return ""
        pr = q.precision
        ma_bits: List[str] = []
        mas = self.ma_for(code, trigger_fetch=False)
        for n in (5, 13, 20):
            v = mas.get(n)
            if v is not None and v > 0:
                diff = (q.price / v - 1.0) * 100.0
                c = pal.up if diff >= 0 else pal.down
                ma_bits.append(f"MA{n} {_b(f'{v:.{pr}f}', c)}<span style='color:{pal.t3}'>({fmt.signed_pct(diff, 1)})</span>")
        alert_bits: List[str] = []
        stop = self.cloud_stop(code)
        if stop > 0:
            buf = (q.price / stop - 1.0) * 100.0
            alert_bits.append(f"止损 {_b(f'{stop:.{pr}f}', pal.down if buf <= 1.5 else pal.t2)}<span style='color:{pal.t3}'>({fmt.signed_pct(buf, 1)})</span>")
        for a in self.price_rules():
            if not a.enabled or a.code != code:
                continue
            if a.low_price is not None and a.low_price > 0:
                buf = (q.price / a.low_price - 1.0) * 100.0
                c = pal.down if buf <= 1.5 else pal.t2
                alert_bits.append(f"防守 {_b(f'{a.low_price:.{pr}f}', c)}<span style='color:{pal.t3}'>({fmt.signed_pct(buf, 1)})</span>")
            if a.high_price is not None and a.high_price > 0:
                buf = (a.high_price / q.price - 1.0) * 100.0
                c = pal.up if buf <= 1.5 else pal.t2
                alert_bits.append(f"压力 {_b(f'{a.high_price:.{pr}f}', c)}<span style='color:{pal.t3}'>({fmt.signed_pct(buf, 1)})</span>")
        lines: List[str] = []
        if ma_bits:
            lines.append(" · ".join(ma_bits))
        if alert_bits:
            lines.append(" · ".join(alert_bits))
        return "<br>".join(lines)

    # ================================================================ 渲染

    def _render(self) -> None:
        self._render_timer.stop()
        self.orb.set_state(self._orb_state())
        if self.panel.isVisible():
            self.panel.refresh()
        if self._cloud_hub is not None and self._cloud_hub.isVisible():
            self._cloud_hub.refresh_live()

    # ================================================================ 球、面板的显示与收起

    def _update_hold(self) -> None:
        self.orb.set_hold(self.panel.isVisible() or self._dialog_depth > 0 or self._menu_depth > 0)

    def show_panel(self, activate: bool = True) -> None:
        if not self.orb.isVisible():
            self.orb.show()
        self.orb.reveal()
        other = self.quiet if self.panel is self.full else self.full
        if other.isVisible():
            other.hide_panel()
        self.panel.setAttribute(Qt.WA_ShowWithoutActivating, not activate)
        self.panel.show_panel(activate)
        self._update_hold()
        self.refresh_intraday()
        self.refresh_market_vol()

    def hide_panel(self) -> None:
        self._expand_timer.stop()
        self._collapse_timer.stop()
        self._hover_opened = False
        self.full.hide_panel()
        self.quiet.hide_panel()
        self._peek_mode = ""
        self._update_hold()

    def on_orb_clicked(self) -> None:
        self._expand_timer.stop()
        if self.panel.isVisible() and not self._hover_opened:
            self.hide_panel()
        else:
            self._hover_opened = False
            self.show_panel(activate=True)

    def on_panel_deactivated(self) -> None:
        if self._dialog_depth or self._menu_depth or not self.settings.click_outside_collapse:
            return
        if self.orb.frameGeometry().contains(QCursor.pos()):
            return  # 点的是球，交给球的点击处理
        self.hide_panel()

    def on_hover(self, which: str, inside: bool) -> None:
        self._hover_in[which] = inside
        if not self.settings.hover_expand:
            return
        if inside:
            self._collapse_timer.stop()
            if which == "orb" and not self.panel.isVisible() and not self._dialog_depth:
                self._expand_timer.start()
        else:
            if which == "orb":
                self._expand_timer.stop()
            if self.panel.isVisible() and self._hover_opened:
                self._collapse_timer.start()

    def _expand_from_hover(self) -> None:
        if self._hover_in["orb"] and not self.panel.isVisible() and not self._dialog_depth:
            self._hover_opened = True
            self.show_panel(activate=False)

    def _collapse_from_hover(self) -> None:
        if self._hover_opened and not any(self._hover_in.values()) and not self._dialog_depth and not self._menu_depth:
            self.hide_panel()

    def _on_orb_moved(self) -> None:
        s = self.settings
        a = self.orb.anchor()
        s.window_x, s.window_y, s.dock_edge = a.x(), a.y(), self.orb.dock()
        self._orb_save_timer.start()
        if self.panel.isVisible():
            self.panel.reposition()

    def toggle_visible(self) -> None:
        """老板键 / 托盘单击：全部藏起来，或者再叫出来。"""
        if self.orb.isVisible():
            self.hide_all()
        else:
            self.show_all()

    def hide_all(self) -> None:
        for w in QApplication.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible() and w not in (self._ledger, self._cloud_hub):
                w.reject()
        self.hide_panel()
        self.toasts.close_all()
        self._hidden_ledger = self._ledger is not None and self._ledger.isVisible()
        if self._hidden_ledger:
            self._ledger.hide()
        self._hidden_cloud_hub = self._cloud_hub is not None and self._cloud_hub.isVisible()
        if self._hidden_cloud_hub:
            self._cloud_hub.hide()
        self.orb.hide()

    def show_all(self) -> None:
        self.orb.show()
        self.orb.reveal()
        if self._hidden_ledger and self._ledger is not None:
            self._ledger.show()
        if self._hidden_cloud_hub and self._cloud_hub is not None:
            self._cloud_hub.show()
            self.refresh_cloud_hub(force=True)  # 藏起来的这段时间不会自动更新，补一次
        self._hidden_ledger = False
        self._hidden_cloud_hub = False
        self._render()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.toggle_visible()

    # ================================================================ 面板里的操作

    def set_tab(self, tab: str) -> None:
        if tab != self.tab:
            self.tab = tab
            self.selected = ""
            self.panel.refresh()
            self.refresh_intraday()

    def toggle_detail(self, code: str) -> None:
        self.selected = "" if self.selected == code else code
        if self.selected:
            if self.chart_mode == "t":
                self.refresh_intraday(codes=[code])
            self.kline_for(code)  # 顺手静默拉一次日 K 缓存，用于展示 MA5/13/20 与防守参考
            self.refresh_mkline(codes=[code])
        self.panel.refresh()

    def toggle_index(self, code: str) -> None:
        self.index_selected = "" if self.index_selected == code else code
        if self.index_selected:
            if self.index_mode == "t":
                self.refresh_intraday(codes=[code])
            self.kline_for(code)
            self.refresh_mkline(codes=[code])
        self.panel.refresh()

    def set_chart_mode(self, mode: str) -> None:
        self.chart_mode = mode
        if mode == "t" and self.selected:
            self.refresh_intraday(codes=[self.selected])
        self.panel.refresh()

    def set_index_mode(self, mode: str) -> None:
        self.index_mode = mode
        if mode == "t" and self.index_selected:
            self.refresh_intraday(codes=[self.index_selected])
        self.panel.refresh()

    def on_detail_action(self, kind: str, code: str) -> None:
        if kind in ("buy", "sell"):
            self.open_trade(code, kind)
        elif kind == "alert":
            self.open_alert(code)
        elif kind == "hold":
            self.open_holding(code)
        elif kind == "unwatch":
            self.remove_watch(code)

    def set_panel_mode(self, mode: str, code: str = "") -> None:
        """临时在精简清单和完整面板之间切换（不保存）：面板一收起，下次点球还是设置里的默认（精简清单）。
        code 非空时切过去顺便展开这只。"""
        was_visible = self.panel.isVisible()
        self._peek_mode = "full" if mode == "full" else "quiet"
        if code:
            self.selected = code
            self.kline_for(code)
        if was_visible or code:
            self.show_panel(activate=True)
        self.refresh_intraday()

    def toggle_quiet_curve(self) -> None:
        """精简清单顶部的今日收益曲线：展开 / 收起（会记住）。"""
        s = self.settings
        s.quiet_curve = not s.quiet_curve
        self.store.save_config()
        self.panel.refresh()
        self.refresh_intraday()

    def remove_watch(self, code: str) -> None:
        self.store.remove_watch(code)
        if self.selected == code:
            self.selected = ""
        self._render()
        self.schedule_cloud_push()

    # ================================================================ 菜单

    def _menu(self) -> QMenu:
        m = QMenu()
        m.setStyleSheet(menu_qss(self.palette))
        m.aboutToShow.connect(self._on_menu_show)
        m.aboutToHide.connect(self._on_menu_hide)
        return m

    def _on_menu_show(self) -> None:
        self._menu_depth += 1
        self._update_hold()

    def _on_menu_hide(self) -> None:
        self._menu_depth = max(0, self._menu_depth - 1)
        QTimer.singleShot(0, self._after_menu)

    def _after_menu(self) -> None:
        self._update_hold()
        if self.panel.isVisible() and self._dialog_depth == 0 and self._menu_depth == 0:
            self.panel.activateWindow()

    @staticmethod
    def _add(menu: QMenu, text: str, slot, checked: Optional[bool] = None, enabled: bool = True) -> QAction:
        act = QAction(text, menu)
        if checked is not None:
            act.setCheckable(True)
            act.setChecked(checked)
        act.setEnabled(enabled)
        act.triggered.connect(lambda _=False: slot())
        menu.addAction(act)
        return act

    def _fill_menu(self, m: QMenu, tray: bool = False) -> None:
        s, pal = self.settings, self.palette
        m.clear()
        m.setStyleSheet(menu_qss(pal))
        if tray:
            self._add(m, f"{'隐藏' if self.orb.isVisible() else '显示'}（{s.boss_key}）", self.toggle_visible)
            m.addSeparator()
        self._add(m, "记一笔…", lambda: self.open_trade(""))
        self._add(m, "录入已有持仓…", lambda: self.open_holding(""))
        self._add(m, "加自选…", self.open_watch_add)
        self._add(m, "操作记录…", lambda: self.open_ledger("flow"))
        self._add(m, "批量改成本…", self.open_batch)
        self._add(m, "从同花顺同步持仓…", self.open_sync)
        m.addSeparator()
        self._add(m, "云端大脑（盘面/阿狼/复盘）…", self.open_cloud_hub)
        self._add(m, "立即双向同步", self.sync_cloud_now, enabled=bool(s.cloud_enabled and s.cloud_token))
        self._add(m, "打开网页后台", self.open_cloud_web, enabled=bool(s.cloud_url))
        m.addSeparator()
        self._add(m, "隐私模式（隐藏金额）", self.toggle_privacy, checked=s.privacy_mode)
        self._add(m, "设置…", self.open_settings)
        m.addSeparator()
        if not tray:
            self._add(m, f"隐藏（{s.boss_key}）", self.hide_all)
        self._add(m, "退出", self.quit)

    def show_orb_menu(self, pos: QPoint) -> None:
        m = self._menu()
        self._fill_menu(m)
        m.exec(pos)

    def show_sort_menu(self, pos: QPoint) -> None:
        m = self._menu()
        group = QActionGroup(m)
        for key in SORT_MODES:
            group.addAction(self._add(m, SORT_LABELS[key], lambda k=key: self._set_sort(k), checked=(self.settings.sort_mode == key)))
        m.exec(pos)

    def _set_sort(self, mode: str) -> None:
        self.settings.sort_mode = mode
        self.store.save_config()
        self.panel.refresh()

    def show_row_menu(self, code: str, pos: QPoint) -> None:
        m = self._menu()
        title = QAction(self.name_of(code), m)
        title.setEnabled(False)
        m.addAction(title)
        if self.store.find(code) is not None:
            self._add(m, "买入…", lambda: self.open_trade(code, "buy"))
            self._add(m, "卖出…", lambda: self.open_trade(code, "sell"))
            self._add(m, "改持仓…", lambda: self.open_holding(code))
            self._add(m, "设预警…", lambda: self.open_alert(code))
            m.addSeparator()
            self._add(m, "删除持仓…", lambda: self._delete_holding(code))
        else:
            self._add(m, "买入…", lambda: self.open_trade(code, "buy"))
            self._add(m, "设预警…", lambda: self.open_alert(code))
            m.addSeparator()
            self._add(m, "移出自选", lambda: self.remove_watch(code))
        m.exec(pos)

    # ================================================================ 弹窗

    def _place(self, w: QWidget) -> None:
        """弹窗放在面板（或球）旁边、朝屏幕中间的一侧。"""
        w.adjustSize()
        size = w.size()
        ref = self.panel.frameGeometry() if self.panel.isVisible() else self.orb.frameGeometry()
        screen = QGuiApplication.screenAt(ref.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        if ref.center().x() > avail.center().x():
            x = ref.left() - size.width() + 12
        else:
            x = ref.right() - 12
        y = ref.top()
        x = max(avail.left(), min(x, avail.right() + 1 - size.width()))
        y = max(avail.top(), min(y, avail.bottom() + 1 - size.height()))
        w.move(x, y)

    def _exec(self, dlg: QDialog) -> int:
        self._dialog_depth += 1
        self._update_hold()
        self._collapse_timer.stop()
        self._place(dlg)
        try:
            return dlg.exec()
        finally:
            self._dialog_depth -= 1
            self._update_hold()
            if self.panel.isVisible() and self._dialog_depth == 0:
                self.panel.raise_()
                self.panel.activateWindow()

    def _choose(self, title: str, text: str, buttons: Tuple[str, ...], main: int = -1, main_style: str = "", width: int = 420) -> int:
        """一段说明加几个按钮，返回点了第几个；直接关掉算第 0 个。main 是默认按钮，main_style 是它的样式名。"""
        dlg = CardDialog(self.palette, title, width=width)
        lbl = QLabel(text)
        lbl.setTextFormat(Qt.PlainText)
        lbl.setWordWrap(True)
        lbl.setObjectName("field")
        dlg.body.addWidget(lbl)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        for i, label in enumerate(buttons):
            b = QPushButton(label)
            b.setCursor(Qt.PointingHandCursor)
            b.setMinimumWidth(84)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _=False, n=i: dlg.done(n))
            if i == main:
                b.setObjectName(main_style)
                b.setDefault(True)
            row.addWidget(b)
        dlg.body.addSpacing(4)
        dlg.body.addLayout(row)
        return self._exec(dlg)

    def _confirm(self, title: str, text: str, ok_text: str = "确定", danger: bool = False) -> bool:
        return self._choose(title, text, ("取消", ok_text), main=1, main_style="buy" if danger else "primary", width=320) == 1

    def _after_change(self, message: str = "", title: str = "已记下", *, push_cloud: bool = True) -> None:
        """账变了之后：重算、刷新、补抓新代码的行情、提示一下，并防抖同步给云端大脑。"""
        self._recompute()
        self._render()
        self.refresh_quotes(force=True)
        if self._ledger is not None and self._ledger.isVisible() and hasattr(self._ledger, "refresh"):
            self._ledger.refresh()
        if message:
            self.toast(title, message)
        if push_cloud:
            self.schedule_cloud_push()

    def open_trade(self, code: str = "", side: str = "buy") -> None:
        from app.ui.dialogs import TradeDialog

        if side == "sell" and self.store.find(code) is None:
            side = "buy"
        dlg = TradeDialog(self.store, self.quotes, self.palette, code=code, side=side)
        if self._exec(dlg) == QDialog.Accepted:
            self._after_change(getattr(dlg, "message", ""), "已记一笔")

    def open_holding(self, code: str = "") -> None:
        from app.ui.dialogs import HoldingDialog

        dlg = HoldingDialog(self.store, self.quotes, self.palette, code=code)
        if self._exec(dlg) == QDialog.Accepted:
            if self.store.find(code) is None and self.selected == code:
                self.selected = ""
            self._after_change(getattr(dlg, "message", ""), "持仓已更新")

    def open_alert(self, code: str) -> None:
        from app.ui.dialogs import AlertDialog

        dlg = AlertDialog(self.store, self.quotes, self.palette, code, brief=self._cloud_brief)
        if self._exec(dlg) == QDialog.Accepted:
            self.alerts.reset()
            self._after_change(getattr(dlg, "message", ""), "预警已保存")

    def open_watch_add(self) -> None:
        from app.ui.dialogs import WatchDialog

        dlg = WatchDialog(self.store, self.quotes, self.palette)
        if self._exec(dlg) == QDialog.Accepted:
            code = getattr(dlg, "added_code", "")
            if code:
                if self.tab == "h":
                    self.tab = "all"
                self.selected = ""
            self._after_change()
            if code:
                self.refresh_intraday(codes=[code])

    def _delete_holding(self, code: str) -> None:
        name = self.name_of(code)
        if self._confirm("删除持仓", f"删除后不按卖出算，现金不变，账本里会留一条记录。确定删除{name}的持仓吗？", "删除", danger=True):
            try:
                self.store.remove_position(code)
            except ValueError as exc:
                self.toast("没删成", str(exc))
                return
            if self.selected == code:
                self.selected = ""
            self._after_change(f"{name} 已从持仓里删除", "已删除")

    def open_batch(self) -> None:
        """对着手机同花顺，一次改好全部持仓的股数、成本价和现金。"""
        from app.ui.dialogs import BatchEditDialog

        dlg = BatchEditDialog(self.store, self.quotes, self.palette)
        if self._exec(dlg) == QDialog.Accepted:
            if self.selected and self.store.find(self.selected) is None:
                self.selected = ""
            self._after_change(getattr(dlg, "message", ""), "已更新")

    def open_sync(self) -> None:
        """粘贴同花顺的持仓，一次性把股数和成本对齐。"""
        from app.ui.dialogs import SyncDialog

        dlg = SyncDialog(self.store, self.quotes, self.palette)
        if self._exec(dlg) == QDialog.Accepted:
            self.selected = ""
            self._after_change(getattr(dlg, "message", ""), "持仓已同步")

    def open_ledger(self, tab: str = "flow") -> None:
        from app.ui.ledger_window import LedgerWindow

        # 账本窗口只建一个；关掉只是藏起来，再打开时接着用（第一次显示时它自己居中到鼠标所在的屏幕）
        if self._ledger is None:
            self._ledger = LedgerWindow(self.store, self.quotes, self.palette, tab=tab)
            self._ledger.changed.connect(self._on_ledger_changed)
            if hasattr(self._ledger, "notify"):
                self._ledger.notify.connect(lambda msg: self.toast("账本", msg))
        else:
            self._ledger.set_quotes(self.quotes)
            self._ledger.refresh()
            self._ledger.set_tab(tab)
        self._ledger.show()
        self._ledger.raise_()
        self._ledger.activateWindow()

    def _on_ledger_changed(self) -> None:
        if self.selected and self.store.find(self.selected) is None and self.selected not in self.store.config.watchlist:
            self.selected = ""
        self._recompute()
        self._render()
        self.refresh_quotes(force=True)
        self.schedule_cloud_push()

    # ================================================================ 云端大脑协同

    def _schedule_cloud_poll(self) -> None:
        if not self.live:
            return
        s = self.settings
        if not s.cloud_enabled or not s.cloud_token:
            self._cloud_timer.stop()
            return
        ms = max(5, int(s.cloud_poll_seconds or 15)) * 1000
        if self._cloud_timer.interval() != ms or not self._cloud_timer.isActive():
            self._cloud_timer.start(ms)

    def _poll_cloud(self) -> None:
        if not self.live or self._cloud_poll_busy:
            return
        s = self.settings
        if not s.cloud_enabled or not s.cloud_url or not s.cloud_token:
            return
        self._cloud_poll_busy = True
        self._sig_cloud_poll.emit(
            s.cloud_url,
            s.cloud_token,
            int(s.cloud_last_event_id or 0),
            int(s.cloud_state_revision or 0) if self._cloud_checked else 0,  # 传 0 会带回完整持仓
        )

    @Slot(bool, int, str, dict)
    def _on_cloud_poll(self, ok: bool, status: int, err: str, data: dict) -> None:
        self._cloud_poll_busy = False
        was_online = self.cloud_online
        self.cloud_online = bool(ok)
        s = self.settings
        if not ok:
            if status == 401:
                # Token 已失效或轮换：暂停 15 秒轮询风暴并提醒用户重新授权
                if self.live and hasattr(self, "_cloud_timer"):
                    self._cloud_timer.stop()
                if not self._cloud_auth_failed:
                    self._cloud_auth_failed = True
                    self.toast("云端认证失效", "Token 已失效或密码已修改，请在「设置 → 云端」重新连接授权。", 8000)
            if self._cloud_hub is not None:
                self._cloud_hub.set_connection_state(False, int(s.cloud_state_revision or 0), text="登录已失效" if status == 401 else (err or "连接失败"))
            if was_online:
                self._render()
            self._cloud_pending_push_after_poll = False
            return

        self._cloud_auth_failed = False
        cfg_dirty = False
        latest_id = int(data.get("latest_event_id") or 0)
        prev_last_id = int(s.cloud_last_event_id or 0)
        if prev_last_id <= 0 and latest_id > 0:
            # 首次连上只建立游标，不轰炸历史事件
            s.cloud_last_event_id = latest_id
            cfg_dirty = True
        elif 0 < latest_id < prev_last_id:
            # 服务端 events.jsonl 重置（如重装或清空）导致 ID 回退：自动重建游标防止永久失联
            s.cloud_last_event_id = latest_id
            cfg_dirty = True
        else:
            cats = {str(x).strip().lower() for x in (s.cloud_toast_categories or []) if str(x).strip()}
            new_toasts: List[Tuple[str, str, str]] = []
            for ev in data.get("events") or []:
                eid = int(ev.get("id") or 0)
                if eid <= prev_last_id:
                    continue
                if eid > int(s.cloud_last_event_id or 0):
                    s.cloud_last_event_id = eid
                    cfg_dirty = True
                cat = str(ev.get("category") or "system").lower()
                # 空列表 [] 表示全部静音，严格判定成员关系
                if cat not in cats:
                    continue
                tab_map = {"alang": "alang", "crowd": "crowd", "screener": "screener", "nightly": "nightly"}
                target_tab = tab_map.get(cat, "events")
                title = (s.alert_disguise_title or str(ev.get("title") or "云端提醒")) if self.palette.stealth else str(ev.get("title") or "云端提醒")
                raw_body = str(ev.get("body") or "").strip()
                ai_b = str(ev.get("ai_brief") or "").strip()
                body = raw_body[:140] + ("…" if len(raw_body) > 140 else "")
                if ai_b and ai_b not in body:
                    body = (body + f"\n🤖 {ai_b[:90]}") if body else ai_b[:140]
                new_toasts.append((title, body, target_tab))
            if len(new_toasts) > 3:
                head_t = new_toasts[-1][0]
                self.toast(
                    f"云端新增 {len(new_toasts)} 条提醒",
                    f"最新：{head_t}\n点击打开云端大脑查看完整事件流",
                    8000,
                    on_click=lambda: self.open_cloud_hub("events"),
                )
                if s.alert_sound:
                    QApplication.beep()
            elif new_toasts:
                for title, body, target_tab in new_toasts:
                    self.toast(title, body, 8000, on_click=lambda t=target_tab: self.open_cloud_hub(t))
                if s.alert_sound:
                    QApplication.beep()

        remote_state = data.get("state")
        local_rev = int(s.cloud_state_revision or 0)
        remote_rev = int(data.get("state_revision") or (remote_state.get("revision") if isinstance(remote_state, dict) else 0) or 0)
        # 严格用 > 判断远端领先（防止首次连上空 VPS 时 remote_rev==0 >= local_rev==0 清空本地持仓！）
        # 仅当本地完全空仓而云端已有持仓时，允许在 rev==0 时拉取初始化
        can_bootstrap_from_remote = (
            remote_rev == 0
            and local_rev == 0
            and not self.store.holdings
            and isinstance(remote_state, dict)
            and bool(remote_state.get("holdings"))
        )
        if isinstance(remote_state, dict) and (remote_rev > local_rev or can_bootstrap_from_remote):
            self._cloud_conflict = None
            changed, sync_msg = apply_remote_sync_state(self.store, remote_state)
            self._cloud_last_digest = canonical_digest(build_local_sync_state(self.store, s.cloud_primary_symbol))
            if remote_rev != local_rev:
                self.settings.cloud_state_revision = remote_rev
                cfg_dirty = True
            if changed:
                self._recompute()
                self._render()
                self.refresh_quotes(force=True)
                if self._ledger is not None and self._ledger.isVisible() and hasattr(self._ledger, "refresh"):
                    self._ledger.refresh()
                if sync_msg:
                    self.toast("云端同步", sync_msg, 4500)
        elif isinstance(remote_state, dict) and not self._cloud_checked and 0 < remote_rev <= local_rev:
            # 云端版本号不比本机新，内容却不同：1.0.0 会把冲突误当成功，留下这种情况。不猜哪边对，交给用户选
            if holding_differences(self.store, remote_state):
                self._cloud_conflict = remote_state
                self.toast(
                    "电脑和云端的数据不一致",
                    "点这里选择以哪边为准，选好之前不会上传。",
                    12000,
                    on_click=self.resolve_cloud_conflict,
                )
        if isinstance(remote_state, dict):
            self._cloud_checked = True

        prev_alang_fp = self._alang_post_fingerprint(self.latest_alang_post())
        prev_snapshot = str(self._cloud_brief.get("snapshot_at") or "")
        if isinstance(data.get("brief"), dict):
            self._cloud_brief = data["brief"]
        new_alang_fp = self._alang_post_fingerprint(self.latest_alang_post())
        alang_changed = new_alang_fp != prev_alang_fp

        if cfg_dirty:
            self.store.save_config()

        if self._cloud_hub is not None:
            self._cloud_hub.set_connection_state(True, int(self.settings.cloud_state_revision or 0))
            if self._cloud_hub.isVisible():
                self._cloud_hub.update_brief(self._cloud_brief)
                # 均线等价位只在完整数据里，看着盘面页时跟着服务器快照更新，但不超过一分钟一次
                levels_stale = (
                    self._cloud_hub.current_tab() == "market"
                    and str(self._cloud_brief.get("snapshot_at") or "") != prev_snapshot
                    and time.monotonic() - self._cloud_hub_at >= 60
                )
                if data.get("events") or alang_changed or levels_stale:
                    self.refresh_cloud_hub(force=True)

        should_push = False
        if self._cloud_pending_push_after_poll:
            self._cloud_pending_push_after_poll = False
            should_push = True
        if self._cloud_dirty:
            should_push = True
        if not was_online or alang_changed:
            self._render()
            if not was_online and remote_rev == 0 and (self.store.holdings or self.store.config.watchlist):
                should_push = True
        if should_push:
            self.schedule_cloud_push()

    def schedule_cloud_push(self) -> None:
        if not self.live:
            return
        s = self.settings
        if not s.cloud_enabled or not s.cloud_url or not s.cloud_token:
            return
        self._cloud_dirty = True
        self._cloud_push_timer.start()

    def _flush_cloud_push(self, force: bool = False) -> None:
        if not self.live or self._cloud_push_busy:
            return
        s = self.settings
        if not s.cloud_enabled or not s.cloud_url or not s.cloud_token:
            return
        if self._cloud_conflict is not None and not force:
            self._cloud_dirty = False  # 先等用户选好以哪边为准，免得随手加个自选就把云端持仓盖掉
            return
        if not self._cloud_checked and not force:
            self._poll_cloud()  # 还没核对过两边持仓，先核对；_cloud_dirty 留着，核对完会接着上传
            return
        local_st = build_local_sync_state(self.store, s.cloud_primary_symbol)
        dig = canonical_digest(local_st)
        if not force and dig == self._cloud_last_digest and int(s.cloud_state_revision or 0) > 0:
            self._cloud_dirty = False
            return
        self._cloud_push_busy = True
        self._cloud_dirty = False
        self._sig_cloud_push.emit(s.cloud_url, s.cloud_token, local_st, int(s.cloud_state_revision or 0), force)

    @Slot(bool, int, str, dict)
    def _on_cloud_push(self, ok: bool, status: int, err: str, data: dict) -> None:
        self._cloud_push_busy = False
        if ok:
            self.cloud_online = True
            new_rev = int(data.get("revision") or self.settings.cloud_state_revision or 0)
            self.settings.cloud_state_revision = new_rev
            self._cloud_last_digest = canonical_digest(build_local_sync_state(self.store, self.settings.cloud_primary_symbol))
            self.store.save_config()
            if self._cloud_hub is not None:
                self._cloud_hub.set_connection_state(True, new_rev)
            # 若推送期间本地又有新修改，立即补推一次
            if self._cloud_dirty:
                self._cloud_push_timer.start()
            return
        if status == 409 and isinstance(data.get("state"), dict):
            # 云端更新版本领先：同步云端最新持仓并刷新行情/账本界面
            self._cloud_conflict = None
            remote = data["state"]
            changed, sync_msg = apply_remote_sync_state(self.store, remote)
            self.settings.cloud_state_revision = int(data.get("revision") or remote.get("revision") or 0)
            self._cloud_last_digest = canonical_digest(build_local_sync_state(self.store, self.settings.cloud_primary_symbol))
            self.store.save_config()
            if changed:
                self._recompute()
                self._render()
                self.refresh_quotes(force=True)
                if self._ledger is not None and self._ledger.isVisible() and hasattr(self._ledger, "refresh"):
                    self._ledger.refresh()
                self.toast("云端有更新的改动", f"手机或网页先改过，电脑刚才的改动没有同步。{sync_msg or '已换成云端的持仓'}，请核对一下。", 9000)
            return
        # 临时断网/5xx 失败保留脏标记，下次轮询上线自动重推；401 提示重新授权
        if status == 401:
            self._cloud_auth_failed = True
            self.toast("云端同步失败", "认证已失效，请在「设置 → 云端」重新连接授权。", 6000)
        else:
            self._cloud_dirty = True

    def resolve_cloud_conflict(self) -> None:
        """两边持仓对不上时，让用户选以哪边为准。"""
        remote, choice = self._cloud_conflict, 0
        diff = holding_differences(self.store, remote) if remote is not None else []
        if diff:
            text = "\n\n".join(diff) + "\n\n选一边为准，另一边会改成一样的。账本里的历史记录都会保留。"
            choice = self._choose("电脑和云端的持仓不一致", text, ("以后再说", "用电脑的", "用云端的"))
            if self._cloud_conflict is not remote:  # 对话框开着时云端又有了新版本，已经照新版本对齐
                choice = 0
        if choice or not diff:
            self._cloud_conflict = None
        if choice == 1:
            self._cloud_dirty = True  # 万一正有一次上传没结束，等它结束会接着传
            self._flush_cloud_push(force=True)
            self.toast("云端协同", "正在把电脑的持仓传到云端", 3000)
        elif choice == 2:
            _changed, msg = apply_remote_sync_state(self.store, remote)
            self.settings.cloud_state_revision = int(remote.get("revision") or 0)
            self._cloud_last_digest = canonical_digest(build_local_sync_state(self.store, self.settings.cloud_primary_symbol))
            self.store.save_config()
            self._after_change(msg, "已换成云端的持仓", push_cloud=False)
        if self._cloud_hub is not None:
            self._cloud_hub.set_connection_state(self.cloud_online, int(self.settings.cloud_state_revision or 0))

    def sync_cloud_now(self) -> None:
        if self._cloud_conflict is not None:
            self.resolve_cloud_conflict()
            return
        # 先 poll 拉取云端最新版本号，再在 _on_cloud_poll 完成后串联 push，彻底消除竞态 409
        self._cloud_auth_failed = False
        self._cloud_pending_push_after_poll = True
        self._poll_cloud()
        self.toast("云端协同", "已触发双向同步", 2500)

    def open_cloud_web(self) -> None:
        url = str(self.settings.cloud_url or "").strip()
        if url:
            QDesktopServices.openUrl(QUrl(url))
        else:
            self.toast("云端地址未配置", "请先在「设置 → 云端」填写服务地址。", 3500)

    @staticmethod
    def _alang_post_fingerprint(post: Optional[dict]) -> tuple:
        if not isinstance(post, dict):
            return ()
        return (
            int(post.get("pid") or 0),
            int(post.get("lou") or 0),
            bool(post.get("is_edited", False)),
            str(post.get("preview") or post.get("body_text") or "")[:80],
        )

    def latest_alang_post(self) -> Optional[dict]:
        """返回供主悬浮窗常驻条展示的最新阿狼发言摘要（优先取 15s 轮询的 brief，回退 hub 缓存）。"""
        s = self.settings
        if not getattr(s, "cloud_enabled", True) or not getattr(s, "cloud_show_alang_bar", True):
            return None
        brief = self._cloud_brief if isinstance(self._cloud_brief, dict) else {}
        lp = brief.get("latest_alang_post")
        if not isinstance(lp, dict):
            hub = self._cloud_hub_cache if isinstance(self._cloud_hub_cache, dict) else {}
            posts = hub.get("alang_posts") or []
            lp = posts[0] if posts and isinstance(posts[0], dict) else None
        if not isinstance(lp, dict):
            return None
        body = str(lp.get("body_text") or "").strip()
        preview = str(lp.get("preview") or "").strip() or " ".join(body.split())[:140]
        if not preview:
            return None
        return {
            "pid": int(lp.get("pid") or 0),
            "lou": int(lp.get("lou") or 0),
            "post_date": str(lp.get("post_date") or ""),
            "category": str(lp.get("category") or "盘面"),
            "is_edited": bool(lp.get("is_edited", False)),
            "quote_author": str(lp.get("quote_author") or ""),
            "quote_text": str(lp.get("quote_text") or ""),
            "preview": preview,
            "body_text": body or preview,
            "url": str(lp.get("url") or ""),
        }

    def open_cloud_hub(self, tab: str = "market") -> None:
        from app.ui.cloud_hub import CloudHubDialog

        if self._cloud_hub is None:
            self._cloud_hub = CloudHubDialog(self)
        self._cloud_hub.apply_palette(self.palette)
        self._cloud_hub.set_connection_state(self.cloud_online, int(self.settings.cloud_state_revision or 0))
        if self._cloud_hub_cache:
            self._cloud_hub.update_hub_data(self._cloud_hub_cache)
        self._cloud_hub.set_tab(tab)
        self._cloud_hub.show()
        self._cloud_hub.raise_()
        self._cloud_hub.activateWindow()
        self.refresh_cloud_hub(force=True)

    def refresh_cloud_hub(self, force: bool = False) -> None:
        if not self.live:
            return
        s = self.settings
        if not s.cloud_enabled or not s.cloud_url or not s.cloud_token:
            if self._cloud_hub is not None:
                self._cloud_hub.set_connection_state(False, 0, text="未连接云端")
            return
        self._sig_cloud_hub.emit(s.cloud_url, s.cloud_token)

    @Slot(bool, str, dict)
    def _on_cloud_hub(self, ok: bool, err: str, hub: dict) -> None:
        if ok and isinstance(hub, dict):
            self.cloud_online = True
            self._cloud_hub_at = time.monotonic()
            prev_fp = self._alang_post_fingerprint(self.latest_alang_post())
            self._cloud_hub_cache = hub
            if isinstance(hub.get("brief"), dict):
                self._cloud_brief = hub["brief"]
            if self._cloud_hub is not None:
                self._cloud_hub.set_connection_state(True, int(hub.get("state_revision") or self.settings.cloud_state_revision or 0))
                self._cloud_hub.update_hub_data(hub)
            if self._alang_post_fingerprint(self.latest_alang_post()) != prev_fp:
                self._render()
        elif self._cloud_hub is not None:
            self._cloud_hub.set_connection_state(False, int(self.settings.cloud_state_revision or 0), text=err or "连接失败")

    def run_cloud_action(self, kind: str, payload: Optional[dict] = None, done=None) -> None:
        s = self.settings
        if not self.live or not s.cloud_enabled or not s.cloud_url or not s.cloud_token:
            if done is not None:
                done(False, "请先在「设置 → 云端」绑定云端服务与 Token", {})
            return
        self._cloud_action_seq += 1
        req_id = f"act_{self._cloud_action_seq}"
        if done is not None:
            self._cloud_action_cbs[req_id] = done
        self._sig_cloud_action.emit(req_id, s.cloud_url, s.cloud_token, kind, payload or {})

    @Slot(str, bool, str, dict)
    def _on_cloud_action(self, req_id: str, ok: bool, msg: str, res: dict) -> None:
        cb = self._cloud_action_cbs.pop(req_id, None)
        if cb is not None:
            cb(ok, msg, res)
        if ok and isinstance(res, dict) and not res.get("reply"):
            self.refresh_cloud_hub(force=True)

    def open_settings(self, page: str = "") -> None:
        """page 指定先打开哪一页（look / habit / cloud / data），默认外观页。"""
        from app.ui.dialogs import SettingsDialog

        dlg = SettingsDialog(self.store, self.palette)
        if page in dlg.pages:
            dlg._show_page(page)
        if hasattr(dlg, "preview"):
            dlg.preview.connect(self._preview_settings)
        old_autostart = self.settings.auto_start
        accepted = self._exec(dlg) == QDialog.Accepted
        if getattr(dlg, "imported", False):
            # 导入备份已经整体替换了数据，设置窗口里的旧副本作废
            self.selected = self.index_selected = ""
            self.tab = "all"
            self.alerts.reset()
            self._apply_settings()
            self._after_change("备份已导入", "导入完成")
            return
        cfg = getattr(dlg, "result_config", None)
        if accepted and cfg is not None:
            self.store.replace_config(cfg)
            self.alerts.reset()
            self._cloud_auth_failed = False
            self._cloud_checked, self._cloud_conflict = False, None  # 可能换了服务器，重新核对
            if self.live and self.settings.auto_start != old_autostart:
                ok, msg = set_windows_autostart(self.settings.auto_start)
                if not ok:
                    self.toast("开机自启没设成", msg, 6000)
        self._apply_settings()  # 取消时也要调：把预览的主题、透明度撤回来
        self._recompute()
        self._render()
        if accepted and cfg is not None:
            self.refresh_quotes(force=True)
            self.refresh_market_vol()
            if self.live:
                self._schedule_poll()
                self._schedule_cloud_poll()
                self._poll_cloud()
                self.schedule_cloud_push()

    # ================================================================ 退出

    def cleanup(self) -> None:
        """幂等资源清理（供 quit() 与 QApplication.aboutToQuit 共同调用，避免 QThread 析构崩溃）。"""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        orb_save_pending = False
        try:
            orb_save_pending = self._orb_save_timer.isActive()
        except Exception:
            orb_save_pending = False
        for timer in (
            self._render_timer,
            self._expand_timer,
            self._collapse_timer,
            self._cloud_push_timer,
            self._orb_save_timer,
        ):
            try:
                timer.stop()
            except Exception:
                pass
        if orb_save_pending:
            try:
                self.store.save_config()
            except Exception:
                pass
        if self.live:
            for attr in ("_poll_timer", "_intraday_timer", "_minute_timer", "_cloud_timer"):
                t = getattr(self, attr, None)
                if t is not None:
                    try:
                        t.stop()
                    except Exception:
                        pass
            if self._hotkey_mgr is not None:
                self._hotkey_mgr.unregister()
                try:
                    self.app.removeNativeEventFilter(self._hotkey_mgr)
                except Exception:
                    pass
        self.toasts.close_all()
        for win in (self._ledger, self._cloud_hub, self.full, self.quiet, self.orb):
            if win is not None:
                try:
                    win.close()
                except Exception:
                    pass
        if self.tray is not None:
            self.tray.hide()
        if self.live:
            for worker in (getattr(self, "_worker", None), getattr(self, "_cloud_worker", None)):
                if worker is not None and hasattr(worker, "shutdown"):
                    try:
                        worker.shutdown()
                    except Exception:
                        pass
            for th in (getattr(self, "_thread", None), getattr(self, "_cloud_thread", None)):
                if th is not None and th.isRunning():
                    th.quit()
                    th.wait(1500)

    def quit(self) -> None:
        self.cleanup()
        self.app.quit()
