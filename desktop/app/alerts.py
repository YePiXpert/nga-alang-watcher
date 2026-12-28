"""盘中价格与涨跌幅预警检测引擎（支持低调伪装标题与当日防刷屏冷却）。"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import replace
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

from app.portfolio import PriceAlert, get_today_str
from app.quote_service import INDEX_LABEL_MAP, Ma55Snapshot, MarketVolumeSnapshot, Quote, VolumeTrend, is_etf_or_fund


def _fmt_amount_brief(amount: float) -> str:
    """纯逻辑层轻量格式化两市成交额，避免导入 PySide6 UI 模块。"""
    a = abs(amount)
    if a >= 1e12:
        return f"{a / 1e12:.2f}万亿"
    if a >= 1e8:
        return f"{a / 1e8:.0f}亿"
    if a >= 1e4:
        return f"{a / 1e4:.1f}万"
    return f"{a:.0f}"


class VolumeInflectionWatcher:
    """盘中量能拐点提醒：监测两市或持仓标的出现「缩量转放量 / 放量转缩量」时低打扰提示一次。

    首次观察只记录当前状态不弹窗（避免启动或盘中重启刷屏）；仅在状态发生切换且同一方向冷却
    满 30 分钟后才提醒。由调用方控制仅在交易时段调用。
    """

    COOLDOWN = 1800.0

    def __init__(self) -> None:
        self._last_state: Dict[str, str] = {}
        self._last_fire: Dict[Tuple[str, str], float] = {}

    def reset(self) -> None:
        self._last_state.clear()
        self._last_fire.clear()

    @staticmethod
    def _dir_group(state: str) -> str:
        if state.startswith("expand"):
            return "expand"
        return state

    def check_market(
        self,
        snap: Optional[MarketVolumeSnapshot],
        stealth: bool = False,
        now: Optional[float] = None,
    ) -> List[Tuple[str, str]]:
        if snap is None or snap.is_closed:
            return []
        now = time.monotonic() if now is None else now
        key = "__market__"
        state = snap.vol_trend
        if key not in self._last_state:
            self._last_state[key] = state
            return []
        prev = self._last_state[key]
        self._last_state[key] = state
        if not state or state == prev:
            return []

        prev_group = self._dir_group(prev)
        dgroup = self._dir_group(state)
        if prev_group and prev_group == dgroup:
            return []
        if now - self._last_fire.get((key, dgroup), -1e9) < self.COOLDOWN:
            return []
        self._last_fire[(key, dgroup)] = now

        ratio_s = f"{snap.vol_trend_ratio:.2f}x" if snap.vol_trend_ratio is not None else ""
        tot_s = _fmt_amount_brief(snap.total_amount) if snap.total_amount > 0 else ""
        if stealth:
            tag = "+V" if dgroup == "expand" else "-V"
            detail = " ".join(p for p in (ratio_s, tot_s) if p)
            return [("异动提醒", f"VOL {tag}" + (f"（{detail}）" if detail else ""))]
        parts = [f"近5分增速 {ratio_s}" if ratio_s else "", f"当前 {tot_s}" if tot_s else ""]
        detail = "，".join(p for p in parts if p)
        return [("量能提醒", f"两市 {snap.vol_trend_label}" + (f"（{detail}）" if detail else ""))]

    def check_stock(
        self,
        code: str,
        trend: VolumeTrend,
        quote: Optional[Quote],
        name: str,
        stealth: bool = False,
        now: Optional[float] = None,
    ) -> List[Tuple[str, str]]:
        now = time.monotonic() if now is None else now
        state = trend.kind
        if code not in self._last_state:
            self._last_state[code] = state
            return []
        prev = self._last_state[code]
        self._last_state[code] = state
        if not state or not trend.label:
            return []
        prev_group = self._dir_group(prev)
        dgroup = self._dir_group(state)
        if state == prev or (prev_group and prev_group == dgroup):
            return []
        if now - self._last_fire.get((code, dgroup), -1e9) < self.COOLDOWN:
            return []
        self._last_fire[(code, dgroup)] = now

        ratio_s = f"量比区间 {trend.ratio:.1f}x" if trend.ratio is not None else ""
        px_part = ""
        if quote is not None and quote.price > 0:
            px = f"{quote.price:.{quote.precision}f}"
            day = f"{'+' if quote.change_pct > 0 else ''}{quote.change_pct:.2f}%"
            px_part = f"{px}（{day}）" if stealth else f"现价 {px}（{day}）"

        if stealth:
            r_s = f"{trend.ratio:.1f}x" if trend.ratio is not None else ""
            head = f"{name} {trend.stealth_label}" + (f"（{r_s}）" if r_s else "")
            return [("异动提醒", f"{head}，{px_part}" if px_part else head)]
        head = f"{name} {trend.label}" + (f"（{ratio_s}）" if ratio_s else "")
        return [("量能提醒", f"{head}，{px_part}" if px_part else head)]


class Ma55Watcher:
    """15m / 60m MA55 × 量能共振提醒：仅在状态切换且同信号冷却满 30 分钟时触发。"""

    COOLDOWN = 1800.0
    _STEALTH_TAGS = {
        "breakout_up": "55↑",
        "pullback_hold": "55回踩",
        "resist_stall": "55压",
        "break_down": "55↓",
    }

    def __init__(self) -> None:
        self._last_state: Dict[Tuple[str, str], str] = {}
        self._last_fire: Dict[Tuple[str, str, str], float] = {}

    def reset(self) -> None:
        self._last_state.clear()
        self._last_fire.clear()

    def check(
        self,
        code: str,
        snap: Optional[Ma55Snapshot],
        name: str,
        precision: int = 2,
        stealth: bool = False,
        now: Optional[float] = None,
    ) -> List[Tuple[str, str]]:
        if snap is None:
            return []
        now = time.monotonic() if now is None else now
        state_key = (code, snap.period)
        sig = snap.signal
        if state_key not in self._last_state:
            self._last_state[state_key] = sig
            return []
        prev = self._last_state[state_key]
        self._last_state[state_key] = sig
        if not sig or sig == prev:
            return []

        fire_key = (code, snap.period, sig)
        if now - self._last_fire.get(fire_key, -1e9) < self.COOLDOWN:
            return []
        self._last_fire[fire_key] = now

        vr_s = f"{snap.vol_ratio:.2f}x" if snap.vol_ratio is not None else "--"
        if stealth:
            ptag = "M60" if snap.period == "m60" else "M15"
            tag = f"{ptag}-{self._STEALTH_TAGS.get(sig, sig)}"
            return [("异动提醒", f"{name} {tag} {snap.cur_price:.{precision}f} ({vr_s})")]
        return [
            (
                "均线提醒",
                f"{name} {snap.signal_label}（55线 {snap.ma55:.{precision}f}，现价 {snap.cur_price:.{precision}f}，量比 {vr_s}）",
            )
        ]


class MoveWatcher:
    """异动提醒：持仓和自选里，几分钟内急涨急跌，或者碰到涨停 / 跌停，就提醒一声。

    不用一只只设价格。急涨急跌按“窗口内涨跌了多少个百分点（相对昨收）”算：股票 2 个点，场内基金 1 个点；
    同一只 20 分钟内只提醒一次；涨停、跌停每天各提醒一次。只在交易时间调用（调用方负责）。
    """

    WINDOW = 300.0  # 看最近 5 分钟
    MIN_SPAN = 60.0  # 至少攒够 1 分钟的数据才判断
    COOLDOWN = 1200.0

    def __init__(self) -> None:
        self._samples: Dict[str, Deque[Tuple[float, float]]] = {}
        self._last_fire: Dict[str, float] = {}
        self._limits: Set[Tuple[str, str, str]] = set()  # (日期, 代码, up/down)

    def reset(self) -> None:
        self._samples.clear()
        self._last_fire.clear()
        self._limits.clear()

    def check(
        self,
        quotes: Dict[str, Quote],
        codes: Iterable[str],
        name_of: Callable[[str], str],
        stealth: bool = False,
        now: Optional[float] = None,
        today: Optional[str] = None,
    ) -> List[Tuple[str, str]]:
        now = time.monotonic() if now is None else now
        today = today or get_today_str()
        out: List[Tuple[str, str]] = []
        for code in codes:
            q = quotes.get(code)
            if q is None or q.price <= 0 or q.prev_close <= 0 or q.is_suspended:
                continue
            name = name_of(code)
            px = f"{q.price:.{q.precision}f}"
            day = f"{'+' if q.change_pct > 0 else ''}{q.change_pct:.2f}%"

            # 涨停 / 跌停
            for side, limit, word in (("up", q.limit_up, "涨停"), ("down", q.limit_down, "跌停")):
                if limit > 0 and ((side == "up" and q.price >= limit - 1e-6) or (side == "down" and q.price <= limit + 1e-6)):
                    key = (today, code, side)
                    if key not in self._limits:
                        self._limits.add(key)
                        out.append(("异动提醒", f"{name} 触及{'上限' if stealth else word}，现价 {px}（{day}）"))

            # 急涨急跌
            buf = self._samples.setdefault(code, deque())
            buf.append((now, q.price))
            while buf and now - buf[0][0] > self.WINDOW:
                buf.popleft()
            if now - buf[0][0] < self.MIN_SPAN:
                continue
            if now - self._last_fire.get(code, -1e9) < self.COOLDOWN:
                continue
            threshold = 1.0 if is_etf_or_fund(code) else 2.0
            lo = min(p for _t, p in buf)
            hi = max(p for _t, p in buf)
            rise = (q.price - lo) / q.prev_close * 100
            fall = (hi - q.price) / q.prev_close * 100
            if rise >= threshold or fall >= threshold:
                up = rise >= fall
                move = rise if up else fall
                minutes = max(1, round((now - buf[0][0]) / 60))
                verb = ("上行" if up else "下行") if stealth else ("急涨" if up else "急跌")
                out.append(("异动提醒", f"{name} {minutes} 分钟内{verb} {move:.1f}%，现价 {px}（今日 {day}）"))
                self._last_fire[code] = now
                buf.clear()
                buf.append((now, q.price))
        return out


# 云端 2026-12-11 写死在默认配置里的箱体（代码、上沿、下沿），同步下来成了一条预警，没人设过，也一直没变
OLD_BOX = ("sh588170", 0.831, 0.766)


def rules_now(alerts: List[PriceAlert], brief: Dict[str, Any]) -> List[PriceAlert]:
    """现在用哪些预警规则：自己设的照旧，关掉的还是关着；云端写死的旧箱体不用了，主标的没设过的那一边，用云端现在的箱体。"""
    code, high, low = OLD_BOX
    mine = [a for a in alerts if a.code == code]
    out = list(alerts)
    if any(a.high_price == high for a in mine) and any(a.low_price == low for a in mine):
        out = [
            replace(a, high_price=None if a.high_price == high else a.high_price, low_price=None if a.low_price == low else a.low_price) if a.code == code and a.enabled else a
            for a in alerts
        ]
    if "levels_auto" in brief:  # 老服务器给的还是写死的数
        code = str(brief.get("symbol_code") or "")
        own = [a for a in out if a.code == code]
        top, bottom = (float(brief.get(k) or 0) or None for k in ("box_high", "box_low"))
        out.append(PriceAlert(code=code, high_price=None if any(a.high_price for a in own) else top, low_price=None if any(a.low_price for a in own) else bottom))
    return out


def rules_aloud(alerts: List[PriceAlert], cloud_code: str = "") -> List[PriceAlert]:
    """盘中到了要弹提醒的规则：只有自己设的，云端算的箱体只画出来，碰到边不弹。

    连着云端时，cloud_code 是云端盯的主标的：它的涨到、跌到由云端来说（server/sentinel.py 的 own_prices），这里只管它的涨跌幅。
    """
    return [replace(a, high_price=None, low_price=None) if a.code == cloud_code else a for a in rules_now(alerts, {})]


class AlertEngine:
    """有状态的盘中预警评估器，每条规则在同日同阈值仅触发一次。"""

    def __init__(self) -> None:
        # 记录键: (日期, 代码, 规则类型, 阈值字符串)
        self._triggered: Set[Tuple[str, str, str, str]] = set()

    def reset(self) -> None:
        """重置已触发冷却状态（修改预警规则后调用）。"""
        self._triggered.clear()

    def evaluate(
        self,
        quotes: Dict[str, Quote],
        alerts: List[PriceAlert],
        disguise_title: str = "日程提醒",
        stealth: bool = False,
        today: Optional[str] = None,
    ) -> List[Tuple[str, str]]:
        """检测全部预警规则，返回本次新触发的 (标题, 内容) 列表。"""
        today_str = today or get_today_str()
        notifications: List[Tuple[str, str]] = []

        for rule in alerts:
            if not rule.enabled:
                continue
            q = quotes.get(rule.code)
            if q is None or q.price <= 0 or q.is_suspended:
                continue
            # 忽略昨日/历史日期陈旧行情，防止盘前或周末启动误触发并烧掉当日冷却名额
            if q.date and q.date != today_str:
                continue

            label = self._format_label(q, stealth)
            px_str = f"{q.price:.{q.precision}f}"
            pct_sign = "+" if q.change_pct > 0 else ""
            pct_str = f"{pct_sign}{q.change_pct:.2f}%"

            # 1. 高价突破预警
            if rule.high_price is not None and q.price >= rule.high_price:
                key = (today_str, rule.code, "high", f"{rule.high_price:g}")
                if key not in self._triggered:
                    self._triggered.add(key)
                    title = disguise_title or "价格提醒"
                    if stealth:
                        body = f"{label} 达到高阈值 {px_str} ({pct_str}) [≥{rule.high_price:g}]"
                    else:
                        body = f"{label} 涨破目标价 {rule.high_price:g}，现价 {px_str} ({pct_str})"
                    notifications.append((title, body))

            # 2. 低价跌破预警
            if rule.low_price is not None and q.price <= rule.low_price:
                key = (today_str, rule.code, "low", f"{rule.low_price:g}")
                if key not in self._triggered:
                    self._triggered.add(key)
                    title = disguise_title or "价格提醒"
                    if stealth:
                        body = f"{label} 达到低阈值 {px_str} ({pct_str}) [≤{rule.low_price:g}]"
                    else:
                        body = f"{label} 跌破目标价 {rule.low_price:g}，现价 {px_str} ({pct_str})"
                    notifications.append((title, body))

            # 3. 涨跌幅异动预警
            if rule.pct_limit is not None and rule.pct_limit > 0 and abs(q.change_pct) >= rule.pct_limit:
                direction = "up" if q.change_pct >= 0 else "down"
                key = (today_str, rule.code, f"pct_{direction}", f"{rule.pct_limit:g}")
                if key not in self._triggered:
                    self._triggered.add(key)
                    title = disguise_title or "波动提醒"
                    if stealth:
                        body = f"{label} 波动触发 {px_str} ({pct_str}) [±{rule.pct_limit:g}%]"
                    else:
                        verb = "涨幅" if q.change_pct >= 0 else "跌幅"
                        body = f"{label} 今日{verb}达到 {pct_str}，现价 {px_str}"
                    notifications.append((title, body))

        return notifications

    @staticmethod
    def _format_label(q: Quote, stealth: bool) -> str:
        if stealth:
            if q.code in INDEX_LABEL_MAP:
                return INDEX_LABEL_MAP[q.code][1]
            return f"#{q.raw_code[-4:]}"
        return f"{q.name}({q.raw_code})"
