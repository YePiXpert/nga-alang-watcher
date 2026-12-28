"""阿狼主体系核心量化规则引擎（零第三方依赖，服务端与桌面端共享）。

清晰分离「阿狼原话硬规则」与「工程化代理参数（MODEL_PROXY）」，并明确与
「兰斯洛t 15m/60m MA20·MA55·MA233 趋势承接」及「双跌停六条焚决边缘模块」的权限边界。
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time
import math
from typing import Any, Optional

from core import market_data


def _f(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _parse_ohlcv_rows(rows: list[list[Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 5:
            continue
        d = str(r[0]).strip()[:10]
        o = _f(r[1])
        c = _f(r[2])
        h = _f(r[3])
        lo = _f(r[4])
        v = max(0.0, _f(r[5])) if len(r) > 5 else 0.0
        if not d or min(o, c, h, lo) <= 0:
            continue
        out.append({"date": d, "open": o, "close": c, "high": h, "low": lo, "volume": v})
    return out


def _calc_ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    res = [values[0]]
    for v in values[1:]:
        res.append(v * k + res[-1] * (1.0 - k))
    return res


def find_macd_swing_high_low(
    rows: list[list[Any]] | None,
    *,
    window_size: int = 30,
    exclude_date: str = "",
) -> dict[str, Any]:
    """基于日线 MACD 金叉/死叉波段自动识别最近一次顶底高低点（供 0.382 / 0.618 黄金分割测算）。"""
    bars = _parse_ohlcv_rows(rows)
    if exclude_date:
        bars = [b for b in bars if b["date"] != exclude_date[:10]]
    if not bars:
        return {"high": 0.0, "low": 0.0, "high_source": "none", "low_source": "none"}

    recent = bars[-max(5, window_size) :]
    fb_high = max(b["high"] for b in recent)
    fb_low = min(b["low"] for b in recent)

    closes = [b["close"] for b in bars]
    ema12 = _calc_ema(closes, 12)
    ema26 = _calc_ema(closes, 26)
    diff = [a - b for a, b in zip(ema12, ema26)]
    dea = _calc_ema(diff, 9)

    def _seg_high(s: int, e: int) -> float:
        s0, e0 = max(0, s), min(len(bars) - 1, e)
        return max((bars[i]["high"] for i in range(s0, e0 + 1)), default=0.0)

    def _seg_low(s: int, e: int) -> float:
        s0, e0 = max(0, s), min(len(bars) - 1, e)
        vals = [bars[i]["low"] for i in range(s0, e0 + 1) if bars[i]["low"] > 0]
        return min(vals) if vals else 0.0

    high = 0.0
    low = 0.0
    high_src = "range"
    low_src = "range"
    last_gold = -1
    last_death = -1

    for i in range(1, len(bars)):
        if diff[i - 1] <= dea[i - 1] and diff[i] > dea[i]:
            start = last_death - 1 if last_death > -1 else 0
            low = _seg_low(start, i - 1)
            low_src = "down_leg_low"
            last_gold = i
        elif diff[i - 1] >= dea[i - 1] and diff[i] < dea[i]:
            start = last_gold - 1 if last_gold > -1 else 0
            high = _seg_high(start, i - 1)
            high_src = "up_leg_high"
            last_death = i

    last_cross = max(last_gold, last_death)
    if last_cross > -1:
        tail_h = _seg_high(last_cross - 1, len(bars) - 1)
        if tail_h > high:
            high = tail_h
            high_src = "running_tail_high"
        if low > 0:
            tail_l = _seg_low(last_cross - 1, len(bars) - 1)
            if 0 < tail_l < low:
                low = tail_l
                low_src = "running_tail_low"

    return {
        "high": round(high or fb_high, 4),
        "low": round(low or fb_low, 4),
        "high_source": high_src,
        "low_source": low_src,
    }


def _classify_candle_shadow(bar: dict[str, Any]) -> str:
    """判定单根 K 线是否具备显著上影线或下影线（MODEL_PROXY：影线 ≥ 实体 1.5 倍且 ≥ 全振幅 40%）。"""
    o = _f(bar.get("open"))
    h = _f(bar.get("high"))
    lo = _f(bar.get("low"))
    c = _f(bar.get("close"))
    rng = h - lo
    if rng <= 0:
        return "none"
    body = max(abs(c - o), rng * 0.03)
    upper = h - max(o, c)
    lower = min(o, c) - lo
    min_body = body * 1.5
    min_rng = rng * 0.40
    up_ok = upper >= min_body and upper >= min_rng
    lo_ok = lower >= min_body and lower >= min_rng
    if up_ok and not lo_ok:
        return "upper"
    if lo_ok and not up_ok:
        return "lower"
    if up_ok and lo_ok:
        return "upper" if upper >= lower else "lower"
    return "none"


def _calc_short_trend(bars: list[dict[str, Any]], cur_price: float) -> str:
    """基于 MA5/MA20/MA20斜率三票表决判定短中期趋势（up / down / side，MODEL_PROXY）。"""
    closes = [b["close"] for b in bars if b["close"] > 0]
    if cur_price > 0 and (not closes or abs(closes[-1] - cur_price) > 1e-6):
        closes.append(cur_price)
    if len(closes) < 21:
        return "side"
    ma5 = sum(closes[-5:]) / 5.0
    ma20 = sum(closes[-20:]) / 20.0
    prev_ma20 = sum(closes[-21:-1]) / 20.0
    price = cur_price if cur_price > 0 else closes[-1]
    up_v = 0
    dn_v = 0
    for a, b in ((price, ma20), (ma5, ma20), (ma20, prev_ma20)):
        margin = (abs(b) or 1.0) * 0.0005
        if a - b > margin:
            up_v += 1
        elif b - a > margin:
            dn_v += 1
    if up_v >= 2:
        return "up"
    if dn_v >= 2:
        return "down"
    return "side"


_RUBBING_LINE_RULES: dict[str, tuple[str, str]] = {
    "down|black|lower-upper": ("中继下跌", "risk"),
    "down|red|lower-upper": ("支撑位震荡选方向", "warn"),
    "down|red|upper-lower": ("支撑位资金抢反弹", "positive"),
    "down|black|upper-lower": ("短期止跌观察", "neutral"),
    "up|black|lower-upper": ("开始有分歧", "warn"),
    "up|red|lower-upper": ("分歧但强势继续看新高", "positive"),
    "up|red|upper-lower": ("承接力度大但只承接不追高", "neutral"),
    "up|black|upper-lower": ("承接低警惕短期顶", "risk"),
}


def classify_rubbing_line(
    rows: list[list[Any]] | None,
    *,
    live_open: float = 0.0,
    live_high: float = 0.0,
    live_low: float = 0.0,
    live_close: float = 0.0,
    today_str: str = "",
) -> dict[str, Any]:
    """阿狼 6 月 2 日揉搓线 8 态概率标注（仅作情境观察标签，必须结合量能与次日确认）。"""
    bars = _parse_ohlcv_rows(rows)
    if len(bars) < 2:
        return {"triggered": False, "label": "未触发", "bias": "none", "trend": "side", "sequence": ""}

    if today_str and live_open > 0 and live_high > 0 and live_low > 0 and live_close > 0:
        completed = [b for b in bars if b["date"] != today_str[:10]]
        if not completed:
            return {"triggered": False, "label": "未触发", "bias": "none", "trend": "side", "sequence": ""}
        yesterday = completed[-1]
        today_bar = {"date": today_str[:10], "open": live_open, "high": live_high, "low": live_low, "close": live_close}
        trend_bars = completed
    else:
        yesterday = bars[-2]
        today_bar = bars[-1]
        trend_bars = bars[:-1]

    trend = _calc_short_trend(trend_bars, today_bar["close"])
    if trend not in ("up", "down"):
        return {"triggered": False, "label": "趋势不明", "bias": "none", "trend": trend, "sequence": ""}

    y_sh = _classify_candle_shadow(yesterday)
    t_sh = _classify_candle_shadow(today_bar)
    if today_bar["close"] > today_bar["open"]:
        color = "red"
    elif today_bar["close"] < today_bar["open"]:
        color = "black"
    else:
        return {"triggered": False, "label": "未触发", "bias": "none", "trend": trend, "sequence": ""}

    seq = ""
    if y_sh == "lower" and t_sh == "upper":
        seq = "lower-upper"
    elif y_sh == "upper" and t_sh == "lower":
        seq = "upper-lower"
    if not seq:
        return {"triggered": False, "label": "未触发", "bias": "none", "trend": trend, "sequence": ""}

    label, bias = _RUBBING_LINE_RULES.get(f"{trend}|{color}|{seq}", ("未触发", "none"))
    seq_zh = "下影接上影" if seq == "lower-upper" else "上影接下影"
    trend_zh = "上涨趋势" if trend == "up" else "下跌趋势"
    color_zh = "红K" if color == "red" else "黑K"
    return {
        "triggered": label != "未触发",
        "label": label,
        "bias": bias,
        "trend": trend,
        "color": color,
        "sequence": seq,
        "detail": f"{trend_zh}·{color_zh}·{seq_zh} → {label}（需配合量能与次日确认）",
    }


def _count_weekdays(start_iso: str, end_iso: str) -> int:
    """估算两个 YYYY-MM-DD 之间的交易日（工作日）天数。"""
    try:
        s = date.fromisoformat(start_iso[:10])
        e = date.fromisoformat(end_iso[:10])
    except ValueError:
        return 0
    if s > e:
        return 1
    days = 0
    cur = s
    while cur <= e:
        if cur.weekday() < 5:
            days += 1
        cur = date.fromordinal(cur.toordinal() + 1)
    return days


# 他的原话（2026-03-05 21:25）：「13日内跌破波段低点的-3%没有收回 直接止损 …… 按我0.618买入的情况下 这样止损就是-6%左右」。
# 13 天是买进以后盯多久；波段低点往回找几天他没说，取 5 天是程序定的：这样止损大约在买价下面 7%，取 13 天就到 10% 了。
STOP_DROP = 0.03


def entry_stops(lows: list[tuple[str, float]], price: float) -> list[dict[str, Any]]:
    """最近 13 个交易日里，哪天买的止损在哪：那天往前 5 个交易日的最低价，再往下 3%。

    ``lows`` 是每一天和那天的最低价，旧的在前，今天的只到现在为止。新的排前面，挨着又同价的并成一段。
    """
    out: list[dict[str, Any]] = []
    for i in range(len(lows) - 1, max(-1, len(lows) - 1 - market_data.RANGE_DAYS), -1):
        day, near = lows[i][0], lows[max(0, i + 1 - market_data.BOX_DAYS) : i + 1]
        stop = round(min(low for _, low in near) * (1 - STOP_DROP), 4)
        if out and out[-1]["stop"] == stop:
            out[-1]["from"] = day
        else:
            out.append({"from": day, "to": day, "stop": stop, "broken": 0 < price <= stop})
    return out


def compute_swing_and_protection(
    rows: list[list[Any]] | None,
    live_price: float,
    *,
    cost_price: float = 0.0,
    today_str: str = "",
    buy_date: str = "",
    high_since_entry: float = 0.0,
    live_open: float = 0.0,
    live_high: float = 0.0,
    live_low: float = 0.0,
    day_done: bool = False,
) -> dict[str, Any]:
    """计算阿狼体系的黄金分割回调位、13 日止损线、记忆点日/周通道线、5 日线被动止盈与揉搓线。

    波段高低点、止损线都按走完的日子算；``day_done`` 表示今天已经收盘，可以算进来了。
    """
    tech = market_data.compute_daily_technicals_from_rows(
        rows or [], live_price=live_price, today_str=today_str, live_high=live_high, live_low=live_low, day_done=day_done
    )
    swing = find_macd_swing_high_low(rows, window_size=30, exclude_date="" if day_done else today_str)
    sw_high = float(swing["high"] or 0.0)
    sw_low = float(swing["low"] or 0.0)
    if live_high > sw_high > 0:
        sw_high = round(live_high, 4)
    elif live_price > sw_high > 0:
        sw_high = round(live_price, 4)

    diff = max(0.0, sw_high - sw_low)
    f382 = round(sw_high - diff * 0.382, 4) if diff > 0 else 0.0
    f500 = round(sw_high - diff * 0.500, 4) if diff > 0 else 0.0
    f618 = round(sw_high - diff * 0.618, 4) if diff > 0 else 0.0
    f786 = round(sw_high - diff * 0.786, 4) if diff > 0 else 0.0

    # 阿狼斐波那契位置定性（对照未持仓观察/低吸区）
    fib_zone = "观望"
    if live_price > 0 and sw_low > 0 and diff > 0:
        if live_price < sw_low:
            fib_zone = "破波段前低（严禁抄底）"
        elif live_price < f786:
            fib_zone = "跌破0.786（极弱放弃）"
        elif live_price < f618 * 0.99:
            fib_zone = "跌破0.618（偏弱谨慎）"
        elif live_price <= f500 * 1.02:
            fib_zone = "0.500~0.618 强防生死区"
        elif live_price <= f382 * 1.03:
            fib_zone = "0.382 常规趋势回调买区"
        else:
            fib_zone = "0.382 上方高位观望"

    low_13d = float(tech.get("low_13d") or 0.0)
    high_13d = float(tech.get("high_13d") or 0.0)
    low_5d = float(tech.get("low_5d") or 0.0)
    stop_13d_price = round(low_5d * (1 - STOP_DROP), 4)
    today = today_str[:10]
    lows = {b["date"]: b["low"] for b in _parse_ohlcv_rows(rows)}
    if today and live_low > 0:  # 今天买的，先按今天到现在的最低价算，收盘才定下来
        lows[today] = min(live_low, lows.get(today, live_low))

    mem_high = max(float(high_since_entry or 0.0), *((high_13d, live_high) if cost_price > 0 else ()), live_price)
    day_channel_stop = round(mem_high * 0.97, 4) if mem_high > 0 else 0.0
    week_channel_stop = round(mem_high * 0.95, 4) if mem_high > 0 else 0.0

    ma5 = float(tech.get("ma5") or 0.0)
    ma13 = float(tech.get("ma13") or 0.0)
    ma20 = float(tech.get("ma20") or 0.0)
    ma60 = float(tech.get("ma60") or 0.0)
    in_uptrend = bool(ma20 > 0 and ma60 > 0 and live_price > ma20 > ma60)

    # 盈利单 5 日线被动止盈保护（阿狼第一铁律：绝不让大赚的票回到亏损）
    is_profitable = bool(cost_price > 0 and live_price > cost_price * 1.005)
    ma5_profit_guard = round(ma5, 4) if (ma5 > 0 and cost_price > 0 and ma5 >= cost_price) else 0.0
    ma5_profit_breached = bool(is_profitable and ma5 > 0 and live_price < ma5)

    # 13 日时间证伪（仅适用于尚未走出趋势的新开转折仓，形成趋势后停用）
    hold_days = _count_weekdays(buy_date, today_str) if (buy_date and today_str) else 0
    time_falsified_13d = bool(
        hold_days >= 13
        and not in_uptrend
        and sw_high > 0
        and live_price < sw_high * 0.995
        and (cost_price <= 0 or live_price <= cost_price * 1.03)
    )
    stop_13d_breached = bool(stop_13d_price > 0 and live_price > 0 and live_price <= stop_13d_price)

    rubbing = classify_rubbing_line(
        rows,
        live_open=live_open,
        live_high=live_high,
        live_low=live_low,
        live_close=live_price,
        today_str=today_str,
    )

    return {
        "swing_high": sw_high,
        "swing_low": sw_low,
        "swing_high_source": swing["high_source"],
        "swing_low_source": swing["low_source"],
        "f382": f382,
        "f500": f500,
        "f618": f618,
        "f786": f786,
        "fib_zone": fib_zone,
        "low_13d": low_13d,
        "high_13d": high_13d,
        "low_5d": low_5d,
        "high_5d": float(tech.get("high_5d") or 0.0),
        "low_5d_date": tech["low_5d_date"],
        "range_to": tech["range_to"],
        "entry_stops": entry_stops(sorted(lows.items()), live_price),
        "stop_13d_price": stop_13d_price,
        "stop_13d_breached": stop_13d_breached,
        "day_channel_stop": day_channel_stop,
        "week_channel_stop": week_channel_stop,
        "trend_ma13_line": round(ma13, 4) if ma13 > 0 else 0.0,
        "ma5_profit_guard": ma5_profit_guard,
        "ma5_profit_breached": ma5_profit_breached,
        "hold_days": hold_days,
        "time_falsified_13d": time_falsified_13d,
        "in_established_uptrend": in_uptrend,
        "rubbing_line": rubbing,
    }


_STATE_RANK = {"RISK": 0, "ADJUST": 1, "UPTREND": 2}
_STATE_META = {
    "UPTREND": ("主升趋势", "75%+（主线重仓，BASE为主+T仓滚动）"),
    "ADJUST": ("震荡调整", "50%~60%（控仓减少操作，不左右横跳）"),
    "RISK": ("高危防守", "≤30%或空仓（停止新开BASE，不做下跌浪）"),
}
# 与上方文字口径一致的数值上限，供界面画仓位对照；主升趋势不设上限
_STATE_CAP_PCT = {"UPTREND": 100, "ADJUST": 60, "RISK": 30}


def position_cap_pct(state: Any) -> Optional[int]:
    """权限状态对应的总仓位上限（%）；未知状态返回 None。"""
    return _STATE_CAP_PCT.get(str(state or ""))


def _classify_layer_state(
    rows: list[list[Any]] | None,
    live_price: float,
    *,
    today_str: str = "",
    intraday_delta_pct: Optional[float] = None,
) -> dict[str, Any]:
    tech = market_data.compute_daily_technicals_from_rows(rows or [], live_price=live_price, today_str=today_str)
    bars = _parse_ohlcv_rows(rows)
    ma5 = tech.get("ma5")
    ma20 = tech.get("ma20")
    ma60 = tech.get("ma60")
    ma144 = tech.get("ma144")
    low_13d = tech.get("low_13d")
    vol_ratio_20d = tech.get("vol_ratio_20d")

    done = [b for b in bars if b["date"] != today_str[:10]] if today_str else bars[:-1]
    prev_ma20, prev_ma144 = (sum(b["close"] for b in done[-n:]) / n if len(done) >= n else None for n in (20, 144))

    is_vol_expand = (vol_ratio_20d is not None and vol_ratio_20d >= 1.20) or (
        intraday_delta_pct is not None and intraday_delta_pct >= 15.0
    )
    is_vol_shrink = (vol_ratio_20d is not None and vol_ratio_20d <= 0.85) or (
        intraday_delta_pct is not None and intraday_delta_pct <= -10.0
    )

    below_ma144 = bool(ma144 is not None and live_price > 0 and live_price < ma144)
    ma144_dist_pct = round((live_price / ma144 - 1.0) * 100.0, 2) if (ma144 and live_price > 0) else None

    # 区分「放量破位（直接 RISK）」与「缩量跌破（待反抽验证颈线）」
    break_kind = ""
    if below_ma144:
        break_kind = "放量跌破144线" if is_vol_expand else "缩量跌破144线（观察放量收回）"
    elif ma60 is not None and live_price > 0 and live_price < ma60:
        break_kind = "放量跌破60线" if is_vol_expand else "缩量回踩60线下方"

    if live_price <= 0 or tech.get("count", 0) < 20:
        state = "ADJUST"
        stage = "数据不足（默认保守观察）"
    elif below_ma144:
        state = "RISK"
        stage = "破MA144牛熊底线·防守期" if is_vol_expand else "MA144下方缩量观察（非放量拉回不入）"
    elif ma60 is not None and live_price < ma60 and is_vol_expand:
        state = "RISK"
        stage = "放量破位·下跌通道"
    elif low_13d is not None and live_price < low_13d * 0.995 and is_vol_expand:
        state = "RISK"
        stage = "放量破前低·风险期"
    elif (
        ma20 is not None
        and ma60 is not None
        and live_price > ma20 > ma60
        and (prev_ma20 is None or ma20 >= prev_ma20 * 0.999)
    ):
        state = "UPTREND"
        if ma5 is not None and live_price >= ma5 and is_vol_expand:
            stage = "过颈线加强/主升趋势"
        elif is_vol_shrink:
            stage = "主升趋势·缩量良性回踩"
        else:
            stage = "主升趋势运行"
    else:
        state = "ADJUST"
        if ma20 is not None and live_price >= ma20 and is_vol_expand:
            stage = "压力位补量·反弹确认中"
        elif ma20 is not None and live_price >= ma20:
            stage = "缩量反抽试压（补量前不追回减仓）"
        elif is_vol_shrink:
            stage = "缩量止跌·磨底观察"
        else:
            stage = "震荡调整·控制仓位"

    return {
        "state": state,
        "stage": stage,
        "ma144": ma144,
        "ma144_dist_pct": ma144_dist_pct,
        "below_ma144": below_ma144,
        "break_kind": break_kind,
        "vol_ratio_20d": vol_ratio_20d,
        "is_vol_expand": is_vol_expand,
        "is_vol_shrink": is_vol_shrink,
        "ma20": ma20,
        "prev_ma20": prev_ma20,
        "prev_ma144": prev_ma144,
        "ma60": ma60,
        "prev_high": tech.get("prev_high"),
        "prev_close": tech.get("prev_close"),
        "boll_upper": tech.get("boll_upper"),
    }


def evaluate_market_regime(
    index_rows: list[list[Any]] | None,
    index_quote: dict[str, Any] | None,
    *,
    symbol_rows: list[list[Any]] | None = None,
    symbol_quote: dict[str, Any] | None = None,
    gauge_quote: dict[str, Any] | None = None,
    market_vol_delta_pct: Optional[float] = None,
    today_str: str = "",
) -> dict[str, Any]:
    """阿狼三层权限链市场状态评估（指数 × 风向标/板块 × 主标的，取最弱级别作为执行权限）。"""
    idx_p = _f((index_quote or {}).get("price"))
    sym_p = _f((symbol_quote or {}).get("price"))
    idx_layer = _classify_layer_state(
        index_rows, idx_p, today_str=today_str, intraday_delta_pct=market_vol_delta_pct
    )
    sym_layer = (
        _classify_layer_state(symbol_rows, sym_p, today_str=today_str)
        if (symbol_rows and sym_p > 0)
        else {"state": idx_layer["state"], "stage": idx_layer["stage"]}
    )

    # 风向标/板块层（基于海外链风向标日内回撤或暴跌作短期风控降级代理，MODEL_PROXY）
    gauge_state = "UPTREND"
    gauge_note = "风向标正常"
    if isinstance(gauge_quote, dict) and _f(gauge_quote.get("price")) > 0:
        g_chg = _f(gauge_quote.get("chg_pct"))
        g_pb = _f(gauge_quote.get("pullback_from_high_pct"))
        if g_chg <= -5.0:
            gauge_state = "RISK"
            gauge_note = f"风向标大跌 {g_chg:+.2f}%（警惕板块抽血破位）"
        elif g_chg <= -2.5 or g_pb >= 3.5:
            gauge_state = "ADJUST"
            gauge_note = f"风向标走弱/回撤（{g_chg:+.2f}%，回撤 {g_pb:.1f}%）"

    # 跨主题统一权限链：三层取最弱级别（指数未通过时个股不得扩大仓位）
    layers = [idx_layer["state"], sym_layer["state"], gauge_state]
    effective_state = min(layers, key=lambda s: _STATE_RANK.get(s, 1))
    state_label, position_cap = _STATE_META[effective_state]

    return {
        "index_state": idx_layer["state"],
        "symbol_state": sym_layer["state"],
        "gauge_state": gauge_state,
        "gauge_note": gauge_note,
        "effective_state": effective_state,
        "state_label": state_label,
        "position_cap": position_cap,
        "position_cap_pct": position_cap_pct(effective_state),
        "stage": idx_layer["stage"],
        "symbol_stage": sym_layer.get("stage", ""),
        "ma144": idx_layer["ma144"],
        "ma144_dist_pct": idx_layer["ma144_dist_pct"],
        "below_ma144": idx_layer["below_ma144"],
        "break_kind": idx_layer["break_kind"],
        "index_ma20": idx_layer["ma20"],
        "index_prev_ma20": idx_layer["prev_ma20"],
        "index_prev_ma144": idx_layer["prev_ma144"],
        "index_ma60": idx_layer["ma60"],
        "index_prev_high": idx_layer["prev_high"],
        "index_prev_close": idx_layer["prev_close"],
        "index_boll_upper": idx_layer["boll_upper"],
        "proxy_note": "MA144为阿狼明确牛熊底线；MA20/MA60与量比阈值为工程代理(MODEL_PROXY)",
    }


def _check_low_open_3x15m_gap_fail(
    m15_rows: list[list[Any]] | None,
    *,
    today_yyyymmdd: str,
    prev_close: float,
    day_open: float,
) -> bool:
    """检测阿狼低开日内唯一标准卖点：低开后反抽不过缺口（昨收），横盘 3 根 15m K 线后仍弱。"""
    if prev_close <= 0 or day_open <= 0 or day_open >= prev_close * 0.998:
        return False
    today_bars: list[tuple[str, float, float, float]] = []
    for r in m15_rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 5:
            continue
        ts = str(r[0]).strip()
        if not ts.startswith(today_yyyymmdd):
            continue
        c = _f(r[2])
        h = _f(r[3])
        o = _f(r[1])
        if c > 0 and h > 0:
            today_bars.append((ts, o, c, h))
    if len(today_bars) < 3:
        return False
    first3 = today_bars[:3]
    # 前 3 根 15m K 线（09:45 / 10:00 / 10:15）均未有效站回昨收缺口上沿，且第 3 根收在昨收下方
    max_close_3 = max(b[2] for b in first3)
    last_close = first3[-1][2]
    return max_close_3 < prev_close * 0.9995 and last_close < prev_close * 0.998


def evaluate_intraday_t_signals(
    now_bj: datetime,
    *,
    index_quote: dict[str, Any] | None,
    symbol_quote: dict[str, Any] | None,
    regime: dict[str, Any] | None = None,
    style_diff: Optional[float] = None,
    prev_style_diff: Optional[float] = None,
    market_vol_delta_pct: Optional[float] = None,
    market_vol_trend: str = "",
    index_m15_rows: list[list[Any]] | None = None,
    symbol_m15_rows: list[list[Any]] | None = None,
    index_support: float = 0.0,
    b_confirm_level: float = 0.0,
) -> dict[str, Any]:
    """阿狼 15 分钟做 T 盘口评估：黄金窗口 + 黄白线代理 + 缺口得失 + 四大禁买红线 + 止损避开段。"""
    t = now_bj.time()
    in_am_window = dt_time(9, 45) <= t <= dt_time(10, 0)
    in_pm_window = dt_time(14, 0) <= t <= dt_time(14, 30)
    stop_loss_avoid_window = dt_time(13, 0) <= t <= dt_time(14, 30)
    if in_am_window:
        window_label = "早盘做T黄金窗(09:45-10:00)"
    elif in_pm_window:
        window_label = "尾盘回补黄金窗(14:00-14:30)"
    elif stop_loss_avoid_window:
        window_label = "午后噪声段(止损避开13:00-14:30)"
    else:
        window_label = "常规盯盘段"

    # 黄白线代理（CSI1000 - HS300 涨跌幅差，MODEL_PROXY）
    yw_state = "unknown"
    yw_label = "黄白线数据待就绪"
    if style_diff is not None:
        if style_diff >= 0.15:
            yw_state = "yellow_above"
            yw_label = f"黄线在上（小盘/科技强 {style_diff:+.2f}%，做T胜率高）"
        elif style_diff <= -0.15:
            yw_state = "white_above"
            yw_label = f"白线在上（权重护盘 {style_diff:+.2f}%，减少做T）"
        else:
            yw_state = "intertwined"
            yw_label = f"黄白线交织（风格差 {style_diff:+.2f}%）"

    is_expand = (market_vol_delta_pct is not None and market_vol_delta_pct >= 5.0) or market_vol_trend in (
        "expand",
        "expand_up",
        "expand_down",
        "expand_strong",
    )
    is_shrink = (market_vol_delta_pct is not None and market_vol_delta_pct <= -5.0) or market_vol_trend == "shrink"
    is_heavy_shrink = market_vol_delta_pct is not None and market_vol_delta_pct <= -15.0

    idx_q = index_quote or {}
    sym_q = symbol_quote or {}
    reg = regime or {}
    idx_price = _f(idx_q.get("price"))
    idx_open = _f(idx_q.get("open"))
    idx_prev_close = _f(idx_q.get("prev_close") or reg.get("index_prev_close"))
    idx_prev_high = _f(reg.get("index_prev_high"))
    idx_boll_up = _f(reg.get("index_boll_upper"))
    sym_open = _f(sym_q.get("open"))
    sym_prev_close = _f(sym_q.get("prev_close"))
    sym_chg = _f(sym_q.get("chg_pct"))

    # 缺口状态判定
    gap_state = "flat"
    gap_note = "平开/正常波动"
    gap_up_held = False
    if idx_open > 0 and idx_prev_close > 0:
        if idx_prev_high > 0 and idx_open > idx_prev_high:
            gap_state = "gap_up"
            gap_up_held = idx_price >= idx_prev_high * 0.9995
            gap_note = (
                f"高开缺口守住（前高 {idx_prev_high:.2f} 上方）"
                if gap_up_held
                else f"高开回补跌破缺口下沿（前高 {idx_prev_high:.2f}）"
            )
        elif idx_open < idx_prev_close * 0.998:
            gap_state = "gap_down"
            reclaimed = idx_price >= idx_prev_close
            gap_note = (
                f"低开已回补昨收缺口（{idx_prev_close:.2f}）"
                if reclaimed
                else f"低开仍在昨收缺口（{idx_prev_close:.2f}）下方"
            )

    today_yyyymmdd = now_bj.strftime("%Y%m%d")
    idx_gap_fail = _check_low_open_3x15m_gap_fail(
        index_m15_rows, today_yyyymmdd=today_yyyymmdd, prev_close=idx_prev_close, day_open=idx_open
    )
    sym_gap_fail = _check_low_open_3x15m_gap_fail(
        symbol_m15_rows, today_yyyymmdd=today_yyyymmdd, prev_close=sym_prev_close, day_open=sym_open
    )
    low_open_gap_fail_sell = bool(t >= dt_time(10, 15) and (idx_gap_fail or sym_gap_fail))

    # 四大禁买红线（阿狼 PDF p.22 / p.43 原话）
    forbid_redlines: list[dict[str, str]] = []
    # 1) 黄线迅速下穿白线 + 放量
    yellow_cross_down = (
        style_diff is not None
        and prev_style_diff is not None
        and ((prev_style_diff >= 0.05 and style_diff <= -0.15) or (style_diff - prev_style_diff <= -0.45 and style_diff < 0))
        and is_expand
    )
    if yellow_cross_down:
        forbid_redlines.append({
            "code": "yellow_cross_down_expand",
            "label": "黄线放量下穿白线",
            "advice": "停止一切加仓，逢高减T防守",
        })
    # 2) 黄白线交织 + 缩大量
    if yw_state == "intertwined" and is_heavy_shrink:
        forbid_redlines.append({
            "code": "intertwined_heavy_shrink",
            "label": "黄白线交织且大幅缩量",
            "advice": "观望不做T，谨防缩量无承接",
        })
    # 3) 白线迅速上穿/主导黄线 + 缩量
    white_up_shrink = (
        yw_state == "white_above"
        and is_shrink
        and (prev_style_diff is None or style_diff is None or style_diff <= prev_style_diff - 0.15 or (market_vol_delta_pct or 0) <= -8.0)
    )
    if white_up_shrink:
        forbid_redlines.append({
            "code": "white_cross_up_shrink",
            "label": "白线占优且缩量",
            "advice": "权重护盘个股无赚钱效应，减少做T不加仓",
        })
    # 4) 接近指数大级别压力位
    near_res = False
    res_reason = ""
    if idx_price > 0:
        if idx_boll_up > 0 and idx_price >= idx_boll_up * 0.996:
            near_res = True
            res_reason = f"指数逼近BOLL上轨({idx_boll_up:.1f})"
        elif b_confirm_level > 0 and b_confirm_level * 0.996 <= idx_price <= b_confirm_level * 1.003 and not is_expand:
            near_res = True
            res_reason = f"指数逼近{b_confirm_level:.0f}压力且未放量"
    if near_res:
        forbid_redlines.append({
            "code": "near_major_resistance",
            "label": res_reason,
            "advice": "接近大级别压力不追买，防冲高回落",
        })

    # 权限链约束：市场处于 RISK 时覆盖所有 T 买入权限
    effective_state = str(reg.get("effective_state") or "ADJUST")
    allow_signals: list[dict[str, str]] = []
    if effective_state != "RISK" and not forbid_redlines:
        above_support = index_support <= 0 or idx_price <= 0 or idx_price >= index_support
        # 现象 1：低开 + 缩量 + 黄线在上 + 不破支撑
        if gap_state == "gap_down" and is_shrink and yw_state == "yellow_above" and above_support:
            allow_signals.append({
                "code": "low_open_shrink_yellow",
                "label": "低开缩量+黄线在上+未破支撑",
                "advice": "阿狼做T现象1：可观察支撑位缩转放先买半仓，下根15m不破低再补",
            })
        # 现象 2：高开 + 放量 + 黄线在上 + 09:45后守住高开缺口下沿
        if gap_state == "gap_up" and is_expand and yw_state == "yellow_above" and gap_up_held and t >= dt_time(9, 45):
            allow_signals.append({
                "code": "high_open_expand_yellow",
                "label": "高开放量+黄线在上+守住缺口",
                "advice": "阿狼做T现象2：开盘15m守住前高缺口下沿，进攻方向回踩可做T",
            })
        # 条件 6：尾盘黄金窗（14:00-14:30）回补观察
        if in_pm_window and yw_state == "yellow_above" and market_vol_trend in ("shrink", "expand_up", "expand"):
            allow_signals.append({
                "code": "afternoon_pullback_t",
                "label": "14:00-14:30尾盘做T窗",
                "advice": "确认上涨放量、回调缩量时，可补进攻方向未涨多的标的",
            })

    chase_5pct_redline = sym_chg >= 5.0

    return {
        "window_label": window_label,
        "in_gold_window": bool(in_am_window or in_pm_window),
        "stop_loss_avoid_window": stop_loss_avoid_window,
        "yellow_white_state": yw_state,
        "yellow_white_label": yw_label,
        "style_diff": round(style_diff, 2) if style_diff is not None else None,
        "gap_state": gap_state,
        "gap_note": gap_note,
        "gap_up_held": gap_up_held,
        "low_open_gap_fail_sell": low_open_gap_fail_sell,
        "low_open_gap_fail_target": (
            "指数+主标的" if (idx_gap_fail and sym_gap_fail) else ("主标的" if sym_gap_fail else ("指数" if idx_gap_fail else ""))
        ),
        "allow_signals": allow_signals,
        "forbid_redlines": forbid_redlines,
        "chase_5pct_redline": chase_5pct_redline,
        "t_permission": "禁止买T(RISK)" if effective_state == "RISK" else ("红线禁买" if forbid_redlines else "允许按预案做T"),
    }
