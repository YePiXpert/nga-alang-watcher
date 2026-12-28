"""盘面视图模型（零第三方依赖、零 UI 依赖）：网页后台与桌面悬浮窗共用同一份口径。

哨兵快照里的均线、BOLL、黄金分割、止损线与成本散落在五六个子结构里，两端以前各拼各的
字符串。这里统一整理成：

- ``build_key_levels``：按价格从高到低排好、同价合并的关键价位表；
- ``reprice_levels``：换一个更新的现价重算这张表（桌面端行情比服务器快照新）；
- ``build_level_alert``：其中最值得放到顶栏的一条提醒；
- ``explain_lines``：箱体、止损、止盈这几条线是怎么来的，和最近哪天买的止损在哪；
- ``build_position_gauge``：当前总仓位与权限上限的对照。
"""

from __future__ import annotations

import math
from typing import Any, Iterator, Optional

from core import strategy
from core.market_data import is_etf_or_fund

# 距现价不超过该百分比视为「贴近」
NEAR_PCT = 1.0
# 默认视图里现价上下各展示多少档（止损、成本、箱体始终展示）
DEFAULT_SPAN = 5
# 做 T 一天最多就看 3%，他的原话（#2858）：「不管上去还是下来都是对于ETF来说3%就是极限了」
T_SPAN = 0.03

# 同价合并后由谁决定这一档的类别：越靠前越优先
_KIND_ORDER = ("stop", "cost", "box", "day", "swing", "ma", "fib", "guard", "boll", "intraday")
_KIND_RANK = {k: i for i, k in enumerate(_KIND_ORDER)}
_ALWAYS_SHOWN = frozenset({"stop", "cost", "box"})


def _pos(value: Any) -> float:
    """转成有限正数；缺失、非法、非正数一律返回 0.0。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def _num(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _stops(snapshot: dict[str, Any]) -> list[tuple[str, float]]:
    """(名字, 价格)：止损，和赚着的时候才有的止盈。止损是自己填的，旁边再摆一条按行情算的作对照。"""
    tgt, swp, pos = (_dict(snapshot.get(k)) for k in ("targets", "swing_protection", "position"))
    price, cost = _pos(_dict(snapshot.get("symbol")).get("price")), _pos(pos.get("cost_price"))
    rows = [("止损线", _pos(tgt.get("stop_loss")))] if tgt.get("auto") else [("止损价", _pos(tgt.get("stop_loss"))), ("13 日破位止损", _pos(swp.get("stop_13d_price")))]
    if _pos(pos.get("shares")) and 0 < cost * 1.005 < price:
        rows.append(("止盈线", _pos(swp.get("ma5_profit_guard"))))
    return rows


def _iter_sources(snapshot: dict[str, Any]) -> Iterator[tuple[str, str, float]]:
    """依次产出 (类别, 标签, 价格)。"""
    sym = _dict(snapshot.get("symbol"))
    tgt = _dict(snapshot.get("targets"))
    tech = _dict(snapshot.get("technicals"))
    swp = _dict(snapshot.get("swing_protection"))
    pos = _dict(snapshot.get("position"))
    ma_sym = _dict(_dict(snapshot.get("ma55")).get("symbol"))

    for label, raw in _stops(snapshot):
        yield "stop", label, raw
    if _pos(pos.get("shares")):
        yield "cost", "成本价", _pos(pos.get("cost_price"))
    yield "box", "箱体下沿", _pos(tgt.get("box_low"))
    yield "box", "箱体上沿", _pos(tgt.get("box_high"))

    high, low = _pos(sym.get("high")), _pos(sym.get("low"))
    yield "day", "当天最高", high
    yield "day", "当天最低", low
    if is_etf_or_fund(str(sym.get("code") or "")):
        yield "day", "当天最高 −3%", high * (1 - T_SPAN)
        yield "day", "当天最低 +3%", low * (1 + T_SPAN)
    yield "day", "前一天最高", _pos(tech.get("prev_high"))
    yield "day", "前一天最低", _pos(tech.get("prev_low"))

    yield "swing", "13 日低点", _pos(swp.get("low_13d")) or _pos(tech.get("low_13d"))
    yield "swing", "13 日高点", _pos(swp.get("high_13d")) or _pos(tech.get("high_13d"))
    yield "swing", "波段低点", _pos(swp.get("swing_low"))
    yield "swing", "波段高点", _pos(swp.get("swing_high"))

    for n in (5, 10, 13, 20, 34, 60, 144):
        yield "ma", f"MA{n}", _pos(tech.get(f"ma{n}"))

    for key, ratio in (("f382", "0.382"), ("f500", "0.5"), ("f618", "0.618"), ("f786", "0.786")):
        yield "fib", f"黄金分割 {ratio}", _pos(swp.get(key))

    yield "guard", "日通道线", _pos(swp.get("day_channel_stop"))
    yield "guard", "周通道线", _pos(swp.get("week_channel_stop"))

    yield "boll", "BOLL 上轨", _pos(tech.get("boll_upper"))
    yield "boll", "BOLL 中轨", _pos(tech.get("boll_mid"))
    yield "boll", "BOLL 下轨", _pos(tech.get("boll_lower"))

    m15 = _dict(ma_sym.get("m15"))
    for key in ("ma20", "ma55", "ma233"):
        yield "intraday", f"15 分 {key.upper()}", _pos(m15.get(key))
    yield "intraday", "60 分 MA55", _pos(_dict(ma_sym.get("m60")).get("ma55"))


def price_digits(code: Any) -> int:
    """ETF / LOF 报价 3 位小数，股票 2 位。"""
    return 3 if is_etf_or_fund(str(code or "")) else 2


def distance_pct(level_price: float, price: float) -> Optional[float]:
    """价位相对现价的距离（%）：正数在上方，负数在下方。"""
    if price <= 0 or level_price <= 0:
        return None
    return round((level_price / price - 1.0) * 100.0, 2)


def _judge(levels: list[dict[str, Any]], price: float, holding: bool) -> None:
    """就地填好每一档与现价有关的字段：距离、贴近、跌破、默认是否展示。"""
    for lv in levels:
        dist = distance_pct(lv["price"], price)
        lv["dist_pct"] = dist
        lv["near"] = dist is not None and abs(dist) <= NEAR_PCT
        lv["broken"] = holding and lv["kind"] == "stop" and price <= lv["raw"]
        lv["primary"] = lv["kind"] in _ALWAYS_SHOWN
    above = [lv for lv in levels if lv["price"] > price]
    below = [lv for lv in levels if lv["price"] <= price]
    for lv in above[-DEFAULT_SPAN:] + below[:DEFAULT_SPAN]:
        lv["primary"] = True


def reprice_levels(table: Any, price: Any) -> dict[str, Any]:
    """用更新的现价重算 ``build_key_levels`` 的结果，返回新表；现价无效时原样返回。"""
    src = _dict(table)
    live = _pos(price)
    levels = [dict(lv) for lv in src.get("levels") or [] if isinstance(lv, dict) and _pos(lv.get("price"))]
    if live <= 0 or not levels:
        return src
    for lv in levels:
        lv.setdefault("raw", lv["price"])
    _judge(levels, live, bool(src.get("holding")))
    return {**src, "price": live, "levels": levels}


def build_key_levels(snapshot: Any) -> dict[str, Any]:
    """把哨兵快照整理成从高到低的关键价位表。

    返回 ``{"code", "price", "digits", "holding", "levels"}``；每一档含 ``price``、``raw``
    （取整前的原值）、``text``（已按精度格式化）、``labels``、``kind``、``dist_pct``、``near``、
    ``broken``（持仓时止损线已跌破）与 ``primary``（默认视图是否展示）。现价缺失时 ``levels`` 为空。
    """
    snap = _dict(snapshot)
    sym = _dict(snap.get("symbol"))
    price = _pos(sym.get("price"))
    code = str(sym.get("code") or "")
    digits = price_digits(code)
    holding = _pos(_dict(snap.get("position")).get("shares")) > 0
    out: dict[str, Any] = {"code": code, "price": price, "digits": digits, "holding": holding, "levels": []}
    if price <= 0:
        return out

    merged: dict[float, dict[str, Any]] = {}
    for kind, label, raw in _iter_sources(snap):
        if raw <= 0:
            continue
        # 加极小量抵消二进制误差，让 0.8105 稳定进位到 0.811
        key = round(raw + 1e-9, digits)
        if key <= 0:
            continue
        row = merged.get(key)
        if row is None:
            merged[key] = {"price": key, "raw": raw, "labels": [label], "kind": kind}
            continue
        if label not in row["labels"]:
            row["labels"].append(label)
        if _KIND_RANK[kind] < _KIND_RANK[row["kind"]]:
            row["kind"] = kind

    levels: list[dict[str, Any]] = []
    for key in sorted(merged, reverse=True):
        row = merged[key]
        text = f"{key:.{digits}f}"
        if row["kind"] == "cost" and len(row["labels"]) == 1:
            # 摊薄成本通常比报价多一位小数，单独成档时保留原精度
            exact = f"{row['raw']:.4f}".rstrip("0")
            text = exact if len(exact.split(".")[-1]) > digits else text
        levels.append({"price": key, "raw": row["raw"], "text": text, "labels": row["labels"], "kind": row["kind"]})
    _judge(levels, price, holding)
    out["levels"] = levels
    return out


def build_level_alert(snapshot: Any) -> Optional[dict[str, Any]]:
    """最值得放在顶栏的一条价位提醒，没有则返回 ``None``。

    只看这几条线：持仓时先看止损、止盈（跌破后一直提示，不受贴近范围限制），再看箱体上下沿。
    返回 ``{"label", "text", "dist_pct", "broken", "message"}``。
    """
    snap = _dict(snapshot)
    sym = _dict(snap.get("symbol"))
    price = _pos(sym.get("price"))
    if price <= 0:
        return None
    digits = price_digits(sym.get("code"))
    tgt = _dict(snap.get("targets"))

    def _row(label: str, raw: float, broken: bool, verb: str) -> dict[str, Any]:
        text = f"{raw:.{digits}f}"
        dist = distance_pct(raw, price)
        gap = " " if label[0].isdigit() else ""
        message = f"{verb}{gap}{label} {text}" if broken else f"距{gap}{label} {text} 仅 {abs(dist or 0.0):.2f}%"
        return {"label": label, "text": text, "dist_pct": dist, "broken": broken, "message": message}

    def _near(raw: float) -> bool:
        dist = distance_pct(raw, price)
        return dist is not None and abs(dist) <= NEAR_PCT

    if _pos(_dict(snap.get("position")).get("shares")) > 0:
        stops = _stops(snap)
        for label, raw in stops:
            if raw > 0 and price <= raw:
                return _row(label, raw, True, "已跌破")
        for label, raw in stops:
            if _near(raw):
                return _row(label, raw, False, "")

    box = []
    low, high = _pos(tgt.get("box_low")), _pos(tgt.get("box_high"))
    if _near(low):
        box.append(_row("箱体下沿", low, price <= low, "已跌破"))
    if _near(high):
        box.append(_row("箱体上沿", high, price >= high, "已站上"))
    return min(box, key=lambda r: abs(r["dist_pct"])) if box else None


# 几条线的出处。最后一条说的是 170 的底仓，只给 170 用
_WORDS = (
    {"q": "13日内跌破波段低点的-3%没有收回 直接止损", "at": "2026-03-05 21:25", "src": "旧1104"},
    {"q": "已经成为趋势后 要不断调整每一波高低点", "at": "2026-03-06 09:05", "src": "旧1113"},
    {"q": "放量收破5日线就谨慎减仓", "at": "2026-04-22 21:29", "src": "旧2193"},
    {"q": "不管上去还是下来都是对于ETF来说3%就是极限了", "at": "2026-12-23 15:34", "src": "#2858"},
    {"q": "只要没有看见份额退出 那有什么可以担心的", "at": "2026-12-22 11:07", "src": "#2790"},
)


def _md(date: Any) -> str:
    text = str(date or "")
    return f"{int(text[5:7])}月{int(text[8:10])}日" if len(text) >= 10 else "--"


def explain_lines(snapshot: Any) -> Optional[dict[str, Any]]:
    """箱体、止损、止盈是怎么来的，写成给人看的话；还没扫描过就是 ``None``。

    返回 ``{"auto", "note", "entries", "how", "words"}``：``entries`` 是最近 13 个交易日里哪天买的、止损在哪、破了没有。
    """
    snap = _dict(snapshot)
    tgt, swp, pos, sym = (_dict(snap.get(k)) for k in ("targets", "swing_protection", "position", "symbol"))
    price, digits, code = _pos(sym.get("price")), price_digits(sym.get("code")), str(sym.get("code") or "")
    if not price or "auto" not in tgt:
        return None
    if not tgt["auto"]:
        return {"auto": False, "note": "箱体和止损价是你自己填的，不会跟着行情变。", "entries": [], "how": "", "words": []}
    if not swp.get("range_to"):
        return None
    note = f"箱体是最近 5 个交易日的最高价和最低价，止损线在箱体下沿再往下 3%。每天收盘后重算，现在这两条是{_md(swp['range_to'])}收盘算的。"
    if _pos(pos.get("shares")):
        note += "止盈线是 5 日线，跟着现价动。" if any(name == "止盈线" for name, _ in _stops(snap)) else "止盈线是 5 日线，等赚钱了才有。"
    entries = [
        {
            "when": _md(e["to"]) if e["from"] == e["to"] else f"{_md(e['from'])}到{_md(e['to'])}",
            "stop": f"{round(_pos(e['stop']) + 1e-9, digits):.{digits}f}",
            "dist_pct": distance_pct(_pos(e["stop"]), price),
            "broken": bool(e["broken"]),
        }
        for e in swp.get("entry_stops") or []
    ]
    ours = code.endswith("588170")
    how = "买进还不到 13 个交易日的看这张表：买进那天往前 5 个交易日的最低价，再往下 3%。往前找 5 天是程序定的，他没说过几天。"
    if entries and swp["entry_stops"][0]["to"] > swp["range_to"]:
        how += "今天买的，收盘前还会跟着今天的最低价变。"
    return {
        "auto": True,
        "note": note,
        "entries": entries,
        "how": how + ("底仓他不看价格，看份额。" if ours else ""),
        "words": [dict(w) for w in _WORDS if ours or w["src"] != "#2790"],
    }


def build_position_gauge(snapshot: Any) -> dict[str, Any]:
    """当前总仓位与权限上限的对照。

    返回 ``{"pos_pct", "cap_pct", "over_pct", "over_value"}``；没有持仓数据或还没有权限
    判定时，对应字段为 ``None``。
    """
    snap = _dict(snapshot)
    pos = _dict(snap.get("position"))
    reg = _dict(snap.get("regime"))
    pos_pct = _num(pos.get("pos_pct"))
    cap_pct = strategy.position_cap_pct(reg.get("effective_state"))
    out: dict[str, Any] = {"pos_pct": pos_pct, "cap_pct": cap_pct, "over_pct": None, "over_value": None}
    if pos_pct is None or cap_pct is None:
        return out
    over = round(max(0.0, pos_pct - cap_pct), 1)
    out["over_pct"] = over
    total_assets = _pos(pos.get("total_assets"))
    if total_assets > 0:
        market_value = _pos(pos.get("total_market_value")) or _pos(pos.get("market_value"))
        out["over_value"] = round(max(0.0, market_value - total_assets * cap_pct / 100.0), 2)
    return out
