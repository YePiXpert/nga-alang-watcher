"""盘面视图模型（零第三方依赖、零 UI 依赖）：网页后台与桌面悬浮窗共用同一份口径。

哨兵快照里的均线、BOLL、黄金分割、止损线与成本散落在五六个子结构里，两端以前各拼各的
字符串。这里统一整理成：

- ``build_key_levels``：按价格从高到低排好、同价合并的关键价位表；
- ``reprice_levels``：换一个更新的现价重算这张表（桌面端行情比服务器快照新）；
- ``build_level_alert``：其中最值得放到顶栏的一条提醒；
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

# 同价合并后由谁决定这一档的类别：越靠前越优先
_KIND_ORDER = ("stop", "cost", "box", "swing", "ma", "fib", "guard", "boll", "intraday")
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


def _iter_sources(snapshot: dict[str, Any]) -> Iterator[tuple[str, str, float]]:
    """依次产出 (类别, 标签, 价格)。"""
    tgt = _dict(snapshot.get("targets"))
    tech = _dict(snapshot.get("technicals"))
    swp = _dict(snapshot.get("swing_protection"))
    pos = _dict(snapshot.get("position"))
    ma_sym = _dict(_dict(snapshot.get("ma55")).get("symbol"))

    yield "stop", "止损价", _pos(tgt.get("stop_loss"))
    yield "stop", "13 日破位止损", _pos(swp.get("stop_13d_price"))
    if _pos(pos.get("shares")):
        yield "cost", "成本价", _pos(pos.get("cost_price"))
    yield "box", "箱体下沿", _pos(tgt.get("box_low"))
    yield "box", "箱体上沿", _pos(tgt.get("box_high"))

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

    只看自己设定的线：持仓时先看止损（跌破后一直提示，不受贴近范围限制），再看箱体上下沿。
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
        stops = [
            ("止损价", _pos(tgt.get("stop_loss"))),
            ("13 日破位止损", _pos(_dict(snap.get("swing_protection")).get("stop_13d_price"))),
        ]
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
