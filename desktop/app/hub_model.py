"""云端大脑窗口的数据整理（不依赖 Qt）：把服务器返回的 hub 数据整理成界面直接能画的样子。

措辞与网页后台「盘面」页保持一致。服务器版本较旧、缺字段时只是少显示几项，不报错。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from core import market_view

STATE_NAME = {"UPTREND": "主升", "ADJUST": "震荡", "RISK": "防守"}
_WEEKDAY = "一二三四五六日"

# 与 web 端一致：这三类是用户自己设定的线，贴近时才值得用提醒色
OWN_KINDS = frozenset({"stop", "cost", "box"})


def as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def dict_list(value: Any) -> List[Dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, (list, tuple)) else []


def number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def pct(value: Any, digits: int = 2) -> str:
    v = number(value)
    if v is None:
        return "--"
    return f"{'+' if v > 0 else ''}{v:.{digits}f}%"


def amount_yi(value: Any) -> str:
    """单位为亿元的成交额：14340 → 1.43 万亿；876 → 876 亿。"""
    v = number(value)
    if v is None:
        return "--"
    return f"{v / 10000:.2f} 万亿" if v >= 10000 else f"{v:.0f} 亿"


# ---------------------------------------------------------------- 日期


def day_name(day: str, today: str) -> str:
    """2026-12-22 → 今天 / 昨天 / 12 月 20 日 周日；认不出的原样返回。"""
    try:
        d, t = date.fromisoformat(day[:10]), date.fromisoformat(today[:10])
    except ValueError:
        return day
    gap = (t - d).days
    if gap == 0:
        return "今天"
    if gap == 1:
        return "昨天"
    head = f"{d.year} 年 " if d.year != t.year else ""
    return f"{head}{d.month} 月 {d.day} 日 周{_WEEKDAY[d.weekday()]}"


def when(ts: Any, today: str) -> str:
    """完整时间戳 → 今天只写 20:31，其他日期写 12-21 20:31。"""
    s = str(ts or "")
    if len(s) < 16:
        return s
    return s[11:16] if s[:10] == today[:10] else s[5:16]


# ---------------------------------------------------------------- 盘面


@dataclass
class MarketModel:
    code: str = ""
    name: str = ""
    digits: int = 3
    price: float = 0.0
    chg: Optional[float] = None
    state: str = ""
    state_label: str = ""
    cap_text: str = ""
    headline: str = ""  # 顶部一行：有价位提醒时写提醒，否则写权限判定的理由
    alert: bool = False
    pos_pct: Optional[float] = None
    cap_pct: Optional[float] = None
    gauge_text: str = ""
    reasons: List[Tuple[str, str]] = field(default_factory=list)
    levels: List[Dict[str, Any]] = field(default_factory=list)
    has_levels: bool = False  # 服务器是否提供了价位表（旧版本没有）
    intraday: List[Tuple[str, str, bool]] = field(default_factory=list)  # 标签、内容、是否提醒色
    window: str = ""
    mood: str = ""
    quotes: List[Tuple[str, float, Optional[float]]] = field(default_factory=list)
    snapshot_at: str = ""

    @property
    def over(self) -> bool:
        return self.pos_pct is not None and self.cap_pct is not None and self.pos_pct > self.cap_pct


def _gauge_text(gauge: Dict[str, Any], privacy: bool) -> str:
    pos, cap = number(gauge.get("pos_pct")), number(gauge.get("cap_pct"))
    if pos is None:
        return ""
    head = f"当前仓位 {round(pos, 1):g}%"
    if cap is None:
        return head
    if pos > cap:
        value = number(gauge.get("over_value")) or 0.0
        money = ""
        if value > 0 and not privacy:
            money = f"，约 {value / 10000:.1f} 万元" if value >= 10000 else f"，约 {value:,.0f} 元"
        return f"{head}，超出 {round(pos - cap, 1):g} 个百分点{money}"
    return f"{head}，在上限以内" if cap < 100 else f"{head}，当前权限不限制仓位"


def _reasons(reg: Dict[str, Any]) -> List[Tuple[str, str]]:
    def named(layer: Any, text: Any) -> str:
        t = str(text or "").strip()
        return f"{STATE_NAME.get(str(layer or ''), str(layer or ''))}，{t}" if t and layer else t

    stage, sym_stage = str(reg.get("stage") or ""), str(reg.get("symbol_stage") or "")
    same = bool(stage) and stage == sym_stage and reg.get("index_state") == reg.get("symbol_state")
    rows = [("指数与标的" if same else "指数", named(reg.get("index_state"), stage))]
    if not same:
        rows.append(("标的", named(reg.get("symbol_state"), sym_stage)))
    rows.append(("风向标", named(reg.get("gauge_state"), reg.get("gauge_note"))))
    ma144 = number(reg.get("ma144")) or 0.0
    if ma144 > 0:
        rows.append(("牛熊线", f"上证距 MA144（{ma144:.1f}）{pct(reg.get('ma144_dist_pct'))}"))
    return [(k, v) for k, v in rows if v]


def _intraday(t: Dict[str, Any], swing: Dict[str, Any]) -> List[Tuple[str, str, bool]]:
    def text(key: str) -> str:
        return str(t.get(key) or "").strip()

    def advice(items: Any) -> List[str]:
        return ["，".join(x for x in (str(r.get("label") or ""), str(r.get("advice") or "")) if x) for r in dict_list(items)]

    permission = text("t_permission")
    rows: List[Tuple[str, str, bool]] = [
        ("权限", permission, "禁" in permission or "不" in permission),
        ("黄白线", text("yellow_white_label"), False),
        ("缺口", text("gap_note"), False),
    ]
    rows += [("禁买", s, True) for s in advice(t.get("forbid_redlines"))]
    rows += [("机会", s, False) for s in advice(t.get("allow_signals"))]
    if t.get("low_open_gap_fail_sell"):
        target = str(t.get("low_open_gap_fail_target") or "标的")
        rows.append(("卖点", f"低开后 3 根 15 分钟线仍未回补缺口（{target}）", True))
    if t.get("chase_5pct_redline"):
        rows.append(("追高", "当日涨幅已超 5%，禁止追买", True))
    rows.append(("黄金分割", str(swing.get("fib_zone") or ""), False))
    if swing.get("ma5_profit_breached"):
        rows.append(("利润保护", "盈利单已跌破 5 日线", True))
    rub = as_dict(swing.get("rubbing_line"))
    if rub.get("triggered"):
        rows.append(("揉搓线", str(rub.get("detail") or rub.get("label") or ""), False))
    return [r for r in rows if r[1]]


def _mood(brief: Dict[str, Any]) -> str:
    sent, vol = as_dict(brief.get("sentiment")), as_dict(brief.get("market_volume"))
    parts = []
    score = number(sent.get("score"))
    if score is not None:
        parts.append(f"情绪 {score:.0f}{' ' + str(sent['label']) if sent.get('label') else ''}")
    if (number(vol.get("total_amount_yi")) or 0) > 0:
        s = f"两市 {amount_yi(vol['total_amount_yi'])}"
        if number(vol.get("delta_pct")) is not None:
            s += f"，较昨 {pct(vol['delta_pct'], 1)}"
        trend = str(vol.get("vol_trend_label") or "").lstrip("↗↘→").strip()
        parts.append(f"{s}，{trend}" if trend else s)
    return "　".join(parts)


def market_model(
    hub: Any,
    live: Optional[Tuple[float, Optional[float]]] = None,
    holding: bool = False,
    privacy: bool = False,
) -> MarketModel:
    """整理顶部一行与「盘面」页。

    ``live`` 是本机行情的（现价，涨跌幅），比服务器快照新，有就用它重算价位；``holding`` 是本机
    是否持有主标的，只在服务器没给持仓时使用。
    """
    h = as_dict(hub)
    brief, market = as_dict(h.get("brief")), as_dict(h.get("market"))
    reg, swing = as_dict(brief.get("regime")), as_dict(brief.get("swing_protection"))
    code = str(brief.get("symbol_code") or "")
    m = MarketModel(
        code=code[-6:],
        name=str(brief.get("symbol_name") or ""),
        digits=market_view.price_digits(code),
        price=number(brief.get("symbol_price")) or 0.0,
        chg=number(brief.get("symbol_chg")),
        state=str(reg.get("effective_state") or ""),
        cap_text=str(reg.get("position_cap") or ""),
        reasons=_reasons(reg),
        intraday=_intraday(as_dict(brief.get("intraday_t")), swing),
        window=str(as_dict(brief.get("intraday_t")).get("window_label") or ""),
        mood=_mood(brief),
        snapshot_at=str(brief.get("snapshot_at") or ""),
    )
    if live and live[0] > 0:
        m.price, m.chg = live
    if m.state:
        m.state_label = str(reg.get("state_label") or STATE_NAME.get(m.state, m.state))

    table = as_dict(market.get("key_levels"))
    m.has_levels = bool(dict_list(table.get("levels")))
    if m.has_levels:
        m.levels = dict_list(market_view.reprice_levels(table, m.price).get("levels"))

    gauge = as_dict(market.get("position_gauge"))
    m.pos_pct, m.cap_pct = number(gauge.get("pos_pct")), number(gauge.get("cap_pct"))
    m.gauge_text = _gauge_text(gauge, privacy)
    m.quotes = [
        (str(q.get("name") or q.get("short_code") or ""), number(q.get("price")) or 0.0, number(q.get("chg_pct")))
        for q in dict_list(market.get("quotes"))
        if (number(q.get("price")) or 0) > 0
    ]

    position = as_dict(market.get("position"))
    shares = number(position.get("shares")) or 0.0 if position else float(holding)
    hit = market_view.build_level_alert(
        {
            "symbol": {"code": code, "price": m.price},
            "position": {"shares": shares, "cost_price": position.get("cost_price")},
            "targets": {**{k: brief.get(k) for k in ("stop_loss", "box_low", "box_high")}, "auto": bool(brief.get("levels_auto"))},
            "swing_protection": swing,
        }
    )
    m.alert = hit is not None
    m.headline = hit["message"] if hit else str(reg.get("break_kind") or reg.get("stage") or "")
    return m


# ---------------------------------------------------------------- 消息流


@dataclass(frozen=True)
class EventItem:
    day: str
    time: str
    kind: str
    title: str
    body: str
    ai: str
    tab: str  # 全文所在的页；空串表示这里已经是全文
    pid: int
    strong: bool


_EVENT_TABS = {"alang": "alang", "crowd": "crowd", "screener": "screener", "nightly": "nightly"}
_STEALTH_KIND = {"sentinel": "SIG", "volume": "VOL", "alang": "LOG", "crowd": "BRD", "screener": "SCR", "nightly": "REV"}
_KIND = {"sentinel": "哨兵", "volume": "量能", "alang": "阿狼", "crowd": "全楼", "screener": "双跌停", "nightly": "复盘"}
# 正文里的来源、时间、模型说明，以及早期版本误抓进来的页面源码
_EVENT_NOISE = re.compile(r"^(?:直达|时间|行情|点赞|模型)[：:]")
_PAGE_SOURCE = re.compile(r"</span>|<div[\s>]|<script", re.IGNORECASE)
_REPLY_NOISE = re.compile(r"Reply to\s+Post by\s+\S+\s*\(\d{4}-\d\d-\d\d \d\d:\d\d\)\s*")
_LIKES = re.compile(r"👍\s*(\d+)")
PREVIEW_CHARS = 110


def _event_body(raw: Any, full: bool) -> str:
    text = _PAGE_SOURCE.split(str(raw or ""), maxsplit=1)[0]
    text = _REPLY_NOISE.sub("", text.split("🤖", 1)[0])
    lines = [ln.strip() for ln in text.replace("\r", "").split("\n")]
    lines = [ln for ln in lines if ln and not _EVENT_NOISE.match(ln)]
    if full:
        return "\n".join(lines)
    one = " ".join(re.sub(r"^>\s*回复\s*\[([^\]]*)\]：", r"回复 \1：", ln) for ln in lines)
    return one if len(one) <= PREVIEW_CHARS else one[:PREVIEW_CHARS].rstrip() + "…"


def event_items(events: Any, stealth: bool = False, limit: int = 40) -> List[EventItem]:
    """整理消息流：去掉尾注与重复的 AI 段；同一楼多次编辑只留最新一条；长文只给摘要。"""
    out: List[EventItem] = []
    seen: set = set()
    for ev in dict_list(events):
        cat = str(ev.get("category") or "").strip().lower()
        tab = _EVENT_TABS.get(cat, "")
        m = re.search(r"[?&]pid=(\d+)", str(ev.get("url") or ""))
        pid = int(m.group(1)) if m else 0
        if cat == "alang" and pid:
            if pid in seen:
                continue
            seen.add(pid)
        raw_title = _LIKES.sub(r"\1 赞", str(ev.get("title") or "")).strip()
        tm = re.match(r"^\[([^\]]+)\]\s*(.*)$", raw_title)
        kind, title = (tm.group(1).strip(), tm.group(2).strip()) if tm else (_KIND.get(cat, "系统"), raw_title)
        ts = str(ev.get("time_str") or "")
        out.append(
            EventItem(
                day=ts[:10],
                time=ts[11:16],
                kind=_STEALTH_KIND.get(cat, "SYS") if stealth else kind,
                title=title or kind,
                body=_event_body(ev.get("body"), full=not tab),
                ai=str(ev.get("ai_brief") or "").strip(),
                tab=tab,
                pid=pid,
                strong=str(ev.get("level") or "") == "timeSensitive" and cat in ("sentinel", "volume"),
            )
        )
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- 全楼


def crowd_line(summary: Any) -> str:
    """全楼页顶部一行：情绪、多空比例与样本量。"""
    s = as_dict(summary)
    total = int(number(s.get("total_count")) or 0)
    if total <= 0:
        return ""
    mood = as_dict(s.get("sentiment"))
    parts = [str(mood.get("label") or "观望")]
    bull = number(mood.get("bull_pct"))
    if bull is not None:
        parts.append(f"乐观 {bull:.0f}%，谨慎 {100 - bull:.0f}%")
    people = int(number(s.get("unique_authors")) or 0)
    parts.append(f"{people} 人的 {total} 条发言" if people else f"{total} 条发言")
    return "　".join(parts)


def hot_topics(summary: Any, limit: int = 6) -> List[Tuple[str, int]]:
    rows = dict_list(as_dict(summary).get("hot_topics"))
    return [(str(t["topic"]), int(number(t.get("count")) or 0)) for t in rows if t.get("topic")][:limit]
