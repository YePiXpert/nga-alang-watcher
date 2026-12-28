"""AI 阿狼要看的盘面：把他发言里反复提到的看点算成数。

- 每只标的一条分钟线（价格、累计成交额），今天的由行情一直续上，前几天的开盘前读一次；回放时把分钟线截到某一刻，
  算法完全相同；
- 他给过数字的（11 点 500 亿、大光 130 亿、3 个 15 分钟、ETF 上下 3%）照用；他没给数字的，本文件里自定的门槛都写在
  下面的常量里，显示时标明是程序定的；
- 只算数，不下结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
import json
import math
import statistics
from typing import Any, Iterable
from urllib import request as urllib_request

from core import market_data, strategy

DAGUANG = "sz300308"
T170 = "sh588170"
BANK, ROBOT = "sh512800", "sh562500"
SH, SZ = "sh000001", "sz399001"
KC50, KC50_ETF = "sh000688", "sh588080"
HS300, ZZ1000 = "sh000300", "sh000852"

INDICES = {SH: "上证指数", SZ: "深证成指", KC50: "科创50", HS300: "沪深300", ZZ1000: "中证1000", "sz399006": "创业板指"}
# 海外链取这几只大票，是本项目选的
OVERSEAS = {
    DAGUANG: "中际旭创", "sz300502": "新易盛", "sz300394": "天孚通信", "sz300476": "胜宏科技",
    "sh601138": "工业富联", "sh688498": "源杰科技", "sz002281": "光迅科技", "sz300570": "太辰光",
}
# 题材和板块用 ETF 代表
SECTORS = {
    ROBOT: "机器人", BANK: "银行", "sz159928": "消费", "sh512880": "证券", "sh512660": "军工", "sh512010": "医药",
    "sh516160": "新能源", "sh515790": "光伏", "sz159819": "人工智能", "sh515880": "通信设备", "sh512480": "半导体",
}
CHIPS = {"sh688256": "寒武纪", "sh688981": "中芯国际", "sz002371": "北方华创", "sh688012": "中微公司"}
CODES: tuple[str, ...] = tuple(dict.fromkeys([*INDICES, *OVERSEAS, T170, KC50_ETF, *SECTORS, *CHIPS]))

BAR_MIN = 15
LEAD_WINDOW, LEAD_SPAN = 30, 10
LEAD_STEP = {DAGUANG: 1.0, T170: 0.6}  # 10 分钟里涨这么多个百分点才算「主动拉」，按两者平时的波动定
PUSH_RISE = 1.0  # 第一次从低处冲上来这么多个百分点，才叫「冲高」
PUSH_BACK = 0.4  # 第一次冲高后回落这么多个百分点，再上去才算「第二次」
PUSH_SPAN = 30  # 他说的「半小时」
PUSH_TURN = 0.2  # 从第二个高点回落这么多个百分点才算「已经转头」；170 一个价位就是 0.13，跳一下不算
OPEN_SKIP = 5  # 开盘头几分钟不算
RATIO_SPAN = 5  # 看缩量、放量用的时间段（分钟）
CROSS_SPAN = 5  # 穿过日均线之后这么多分钟里，都算「刚」站上或跌破
TURN_STEP = 0.1  # 前后两段至少差 0.1 倍才算量能拐点，免得在昨天的水平上下来回跳
NEW_LOW_DAYS = 20
LEVEL_DAYS = (20, 5)  # 关键价位里列哪几条日线，都是他提过的
WATER_EDGE, WATER_SPAN = 0.1, 5  # 上水面：先跌到昨收下方 0.1%，再涨到上方 0.1%；比的是上去之前那 5 分钟的成交

FORECAST_LEAN = 0.12  # 推全天成交时往平常水平靠的力度，照 ashare-volpulse 的默认值

CLOSE_LOOK = "14:50"  # 收盘才算数的指标，从这时候开始看

DAY_END = market_data.SLOT_CLOSE

HOLDING = ("上午的", "下午的", "前几天的")  # 提醒过做T买入、还没提醒卖
SOLD, DONE = "卖了没接回", "买卖都做完了"
T_STEPS = {  # 写给模型看的，免得它把「卖了」当成「做完了」
    "没有": "今天还没提醒过买，也没提醒过卖。",
    SOLD: "今天只提醒过卖，这一次T才做了一半：到了买点照样叫买，接回来才算做完。",
    DONE: "今天买和卖都提醒过了，这一次T做完了，今天不再叫买，也不再叫卖。",
}


@dataclass
class Bar:
    at: str  # 日K：YYYY-MM-DD；15 分钟：YYYYMMDDHHMM
    open: float
    close: float
    high: float
    low: float
    volume: float = 0.0


@dataclass
class Day:
    """一天的分钟线：第几分钟 → (价格, 累计成交额)。"""

    date: str
    prev_close: float
    minutes: dict[int, tuple[float, float]] = field(default_factory=dict)
    volumes: dict[int, float] = field(default_factory=dict)  # 累计成交量（手），只有它能算均价

    def amount_at(self, slot: int) -> float:
        known = [s for s in self.minutes if s <= slot]
        return self.minutes[max(known)][1] if known else 0.0

    def pct(self, slot: int) -> float | None:
        point = self.minutes.get(slot)
        return (point[0] / self.prev_close - 1) * 100 if point and self.prev_close else None


@dataclass
class Tape:
    """某一刻能看到的全部行情。"""

    now: datetime
    today: dict[str, Day] = field(default_factory=dict)
    before: dict[str, list[Day]] = field(default_factory=dict)  # 最近的在前
    bars: dict[str, list[Bar]] = field(default_factory=dict)  # 已经收完的 15 分钟线，旧的在前
    daily: dict[str, list[Bar]] = field(default_factory=dict)  # 不含今天，旧的在前
    lows: dict[str, float] = field(default_factory=dict)  # 行情给的当日最低、最高，比分钟线准
    highs: dict[str, float] = field(default_factory=dict)
    last: dict[str, float] = field(default_factory=dict)  # 此刻的价格；没有就用最近一分钟的
    bursts: list[dict[str, Any]] = field(default_factory=list)
    shares: list[tuple[str, dict[str, float]]] = field(default_factory=list)  # 每天的基金份额（亿份），最近的在前
    night: list[tuple[str, float]] = field(default_factory=list)  # 隔夜美股：名字、涨跌幅
    fell: dict[str, int] = field(default_factory=dict)  # 盘中看着它创新低的，最后一次是第几分钟
    bought: int = -1  # 今天提醒做T买入是第几分钟；之前的冲高和这一笔无关

    @cached_property
    def slot(self) -> int:
        return market_data.hhmm_to_slot(f"{self.now:%H:%M}") or 0

    @cached_property
    def known(self) -> int:
        """两市都记上了成交额的最近一分钟。这一分钟还没记上时，拿它去和昨天同一分钟比，不会少算一截。"""
        both = [set(self.today[c].minutes) for c in (SH, SZ) if c in self.today]
        return max((s for s in set.intersection(*both) if s <= self.slot), default=self.slot) if len(both) == 2 else self.slot


def clock_of(slot: int) -> str:
    minute = 570 + slot if slot <= market_data.SLOT_LUNCH else 780 + slot - market_data.SLOT_LUNCH - 1
    return f"{minute // 60:02d}:{minute % 60:02d}"


# ---------------------------------------------------------------- 取数


def _json(url: str, timeout: float) -> dict[str, Any]:
    req = urllib_request.Request(url, headers={"User-Agent": market_data._DEFAULT_UA, "Referer": "https://gu.qq.com/"})
    with urllib_request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def fetch_days(code: str, timeout: float = 6.0) -> list[Day]:
    url = f"https://ifzq.gtimg.cn/appstock/app/day/query?_var=&code={code}"
    return parse_days(_json(url, timeout)["data"][code]["data"])


def parse_days(raw: Iterable[dict[str, Any]]) -> list[Day]:
    """腾讯近五日分时，最近一天在前。``HHMM 价格 累计手数 累计金额``。"""
    out = []
    for item in raw:
        day = Day(f"{item['date'][:4]}-{item['date'][4:6]}-{item['date'][6:]}", float(item.get("prec") or 0))
        for row in item["data"]:
            clock, price, lots, amount = row.split(" ")[:4]
            slot = market_data.hhmm_to_slot(clock)
            if slot is not None:
                day.minutes[slot] = (float(price), float(amount))
                day.volumes[slot] = float(lots)
        if day.minutes:
            out.append(day)
    return sorted(out, key=lambda d: d.date, reverse=True)


def fetch_bars(code: str, timeout: float = 6.0) -> list[Bar]:
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={code},m{BAR_MIN},,320"
    return parse_bars(_json(url, timeout)["data"][code][f"m{BAR_MIN}"])


def fetch_daily(code: str, timeout: float = 6.0) -> list[Bar]:
    return parse_bars(market_data.fetch_daily_kline_rows(code, 60, timeout))


def parse_bars(rows: Iterable[list[Any]]) -> list[Bar]:
    return [Bar(str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in rows if len(r) > 5]


# ---------------------------------------------------------------- 算数


def average(day: Day, slot: int) -> float | None:
    """日均线：今天到这一刻的成交均价。指数不适用。"""
    known = [s for s in day.volumes if s <= slot]
    last = max(known, default=-1)
    volume, (price, amount) = day.volumes.get(last, 0.0), day.minutes.get(last, (0.0, 0.0))
    for unit in (100, 1):  # 科创板个股的成交量，行情源给的是股，别的是手
        if volume and price * 0.7 <= amount / (volume * unit) <= price * 1.3:
            return amount / (volume * unit)
    return None


def price_now(tape: Tape, code: str) -> float | None:
    day = tape.today.get(code)
    known = [s for s in day.minutes if s <= tape.slot] if day else []
    if not day or not known:
        return None
    return tape.last.get(code) or day.minutes[max(known)][0]


def pct_now(tape: Tape, code: str) -> float | None:
    day, price = tape.today.get(code), price_now(tape, code)
    return (price / day.prev_close - 1) * 100 if day and price and day.prev_close else None


def vs_average(tape: Tape, code: str) -> float | None:
    day, price = tape.today.get(code), price_now(tape, code)
    avg = average(day, tape.slot) if day else None
    return (price / avg - 1) * 100 if price and avg else None


def crossing(tape: Tape, code: str) -> str:
    """最近几分钟有没有穿过日均线：刚站上 / 刚跌破 / 没有。"""
    day, now = tape.today.get(code), vs_average(tape, code)
    if not day or now is None or tape.slot < OPEN_SKIP + CROSS_SPAN:
        return ""
    past = []
    for slot in range(tape.slot - CROSS_SPAN, tape.slot):
        avg = average(day, slot) if slot in day.minutes else None
        if avg:
            past.append(day.minutes[slot][0] - avg)
    if now > 0 and any(p < 0 for p in past):
        return "刚站上"
    return "刚跌破" if now < 0 and any(p > 0 for p in past) else "没有"


def from_top(tape: Tape, code: str) -> float | None:
    """离今天最高点多远，0 就是正在最高点。"""
    price, high = price_now(tape, code), today_high(tape, code)
    return min(0.0, (price / high - 1) * 100) if price and high else None


def from_low(tape: Tape, code: str) -> float | None:
    price, low = price_now(tape, code), today_low(tape, code)
    return max(0.0, (price / low - 1) * 100) if price and low else None


def market_amount(tape: Tape, slot: int, day_back: int = 0) -> float | None:
    """两市从开盘到这一刻的成交额；day_back=1 是上一个交易日。那一分钟没记上就没有，拿前一分钟顶替会以为在缩量。"""
    total = 0.0
    for code in (SH, SZ):
        day = tape.today.get(code) if day_back == 0 else (tape.before.get(code) or [None] * day_back)[day_back - 1]
        if day is None or slot not in day.minutes:
            return None
        total += day.minutes[slot][1]
    return total


def volume_gap(tape: Tape, slot: int | None = None) -> float | None:
    """两市成交额比昨天同一时刻多多少（亿）。"""
    slot = tape.known if slot is None else slot
    now, old = market_amount(tape, slot), market_amount(tape, slot, 1)
    return (now - old) / 1e8 if now and old else None


def volume_ratio(tape: Tape, slot: int | None = None) -> float | None:
    """两市最近 5 分钟的成交是昨天同一段的几倍。他说的缩和放都是和昨天同一时刻比，所以以 1 为界。"""
    slot = tape.known if slot is None else slot
    if slot - RATIO_SPAN < OPEN_SKIP:
        return None
    now, start, old, old_start = (market_amount(tape, s, back) for back in (0, 1) for s in (slot, slot - RATIO_SPAN))
    if now is None or start is None or old is None or old_start is None or old <= old_start:
        return None
    return (now - start) / (old - old_start)


def volume_turn(tape: Tape) -> str:
    """缩转放：前一段比昨天少，最近这段比昨天多；放转缩反过来。

    他贴过图的两次做T买入（12-23 13:15、12-24 10:23）都落在这样的缩转放上。
    """
    now, old = volume_ratio(tape), volume_ratio(tape, tape.known - RATIO_SPAN)
    if now is None or old is None or abs(now - old) < TURN_STEP:
        return ""
    return "缩转放" if old < 1 <= now else "放转缩" if now < 1 <= old else ""


def fading(tape: Tape) -> int:
    """两市从放量转成缩量以后，已经连着缩了几分钟。

    他说的「放到 1500E 再开始缩量」是今天先比昨天多、再往回缩；一直就比昨天少的，中间冒一下头不算放过量。
    """
    count = 0
    for slot in range(tape.known, OPEN_SKIP + RATIO_SPAN - 1, -1):
        ratio = volume_ratio(tape, slot)
        if ratio is None:
            return 0
        if ratio >= 1:
            return count if (volume_gap(tape, slot) or 0) > 0 else 0
        count += 1
    return 0


def own_turn(tape: Tape, code: str) -> str:
    """单只标的的量能拐点，同样沿用项目已有的算法。"""
    day = tape.today.get(code)
    if not day:
        return ""
    points, before = [], 0.0
    for slot in sorted(s for s in day.minutes if s <= tape.slot):
        price, total = day.minutes[slot]
        points.append(market_data.IntradayPoint(clock_of(slot), price, amount=max(0.0, total - before), cum_amount=total))
        before = total
    kind = market_data.compute_stock_volume_trend(market_data.IntradayData(code, "", day.date, day.prev_close, points)).kind
    return {"expand": "缩转放", "expand_up": "缩转放", "expand_down": "放量砸", "shrink": "放转缩"}.get(kind, "")


def today_low(tape: Tape, code: str) -> float | None:
    day = tape.today.get(code)
    seen = [p for s, (p, _) in day.minutes.items() if s <= tape.slot] if day else []
    known = [b.low for b in _bars_today(tape, code)]
    every = [*seen, *known, *([tape.lows[code]] if tape.lows.get(code) else [])]
    return min(every) if every else None


def today_high(tape: Tape, code: str) -> float | None:
    day = tape.today.get(code)
    seen = [p for s, (p, _) in day.minutes.items() if s <= tape.slot] if day else []
    known = [b.high for b in _bars_today(tape, code)]
    every = [*seen, *known, *([tape.highs[code]] if tape.highs.get(code) else [])]
    return max(every) if every else None


def _bars_today(tape: Tape, code: str) -> list[Bar]:
    return [b for b in tape.bars.get(code, []) if b.at[:8] == f"{tape.now:%Y%m%d}"]


def held_above(tape: Tape, code: str) -> int | None:
    """到现在为止，连着几根 15 分钟线收在日均线上方。

    他在 #1413 说过「大光第一次站稳了3个15分钟 在日分时均线上」，所以站稳按日均线数。
    """
    day = tape.today.get(code)
    if not day:
        return None
    count = 0
    for bar in reversed(_bars_today(tape, code)):
        avg = average(day, market_data.hhmm_to_slot(bar.at[8:]) or 0)
        if avg is None or bar.close <= avg:
            break
        count += 1
    return count


def held_bars(tape: Tape, code: str) -> tuple[int, str]:
    """今天的最低点出来以后，又收完几根 15 分钟线没再破它；以及最低点在哪根线里。

    行情给的当天最低，常比这些线自己的最低再低一点点；直接拿来比，会一整天都以为最低点还在正在走的这根里。
    """
    bars, day = _bars_today(tape, code), tape.today.get(code)
    if not bars or not day:
        return 0, ""
    floor = min(b.low for b in bars)
    where = max(i for i, b in enumerate(bars) if b.low == floor)
    end = market_data.hhmm_to_slot(bars[-1].at[8:]) or 0
    running = [p for s, (p, _) in day.minutes.items() if end < s <= tape.slot] + [price_now(tape, code) or floor]
    if min(running) < floor or tape.fell.get(code, -1) > end:
        return 0, "还没收完的这根"
    label = f"{bars[where].at[8:10]}:{bars[where].at[10:12]} 那根"
    return len(bars) - 1 - where, label


def next_bar_close(slot: int) -> str:
    """正在走的这根 15 分钟线几点收。"""
    minute = slot if slot <= market_data.SLOT_LUNCH else slot - 1
    end = min(240, (minute // BAR_MIN + 1) * BAR_MIN)
    return clock_of(end if end <= market_data.SLOT_LUNCH else end + 1)


def surge(tape: Tape, code: str) -> tuple[float, int] | None:
    """最近半小时里，10 分钟之内最猛的一次上拉：涨了几个百分点、第几分钟启动（从最低处涨出门槛的一半）。"""
    day = tape.today.get(code)
    if not day:
        return None
    slots = [s for s in sorted(day.minutes) if tape.slot - LEAD_WINDOW <= s <= tape.slot]
    best: tuple[float, int] | None = None
    for i, start in enumerate(slots):
        for end in slots[i + 1 :]:
            if end - start > LEAD_SPAN:
                break
            rise = (day.pct(end) or 0) - (day.pct(start) or 0)
            if best is None or rise > best[0] + 1e-9:
                best = (rise, start)
    if best is None:
        return None
    floor = day.pct(best[1]) or 0
    half = LEAD_STEP.get(code, 0.6) / 2
    return best[0], next((s for s in slots if s >= best[1] and (day.pct(s) or 0) >= floor + half), best[1])


def who_leads(tape: Tape) -> tuple[str, str]:
    """最近半小时谁主动拉：大光 / 半导体 / 都没有；和一句说明。"""
    found = {code: surge(tape, code) for code in (DAGUANG, T170)}
    if not all(found.values()):
        return "", ""
    score = {code: v[0] / LEAD_STEP[code] for code, v in found.items() if v}
    names = {DAGUANG: "大光", T170: "半导体"}
    parts = "，".join(f"{names[c]}最猛一段 {v[0]:+.1f} 个点（{clock_of(v[1])} 起）" for c, v in found.items() if v)
    pulled = [c for c in score if score[c] >= 1]
    if not pulled:
        return "都没有", parts
    if len(pulled) == 2:
        early, late = sorted(pulled, key=lambda c: found[c][1])  # type: ignore[index]
        gap = found[late][1] - found[early][1]  # type: ignore[index]
        # 隔得远的是两回事，看后一次；挨得近的看谁先启动，同时启动的看谁拉得猛
        pulled = [late] if gap > LEAD_SPAN else [early] if gap >= 2 else [max(pulled, key=lambda c: score[c])]
    return names[pulled[0]], parts


def second_push(tape: Tape, code: str) -> tuple[bool, bool, str]:
    """第二次冲高：是不是缩量没过前高（并且已经转头）；之后是不是刚跌破日均线；一句说明。只看最近半小时里的那一次。

    他在 #53 说「这种第二次冲高半小时如果缩量不过前高 那就果断走」，这半小时里「绝对不能破的点」是日均线，
    所以第二个高点要在日均线上方才算冲高；已经跌到日均线下面的，机会过去了，不再提示。
    """
    day = tape.today.get(code)
    slots = [s for s in sorted(day.minutes) if OPEN_SKIP <= s <= tape.slot] if day else []  # 刚开盘那几分钟的量没法比
    if not day or len(slots) < 15:
        return False, False, ""
    pct = {s: day.pct(s) or 0.0 for s in slots}
    first = max(slots, key=lambda s: (pct[s], -s))
    trough, pushes = first, []  # (第二个高点, 它之前的最低处)
    for slot in [s for s in slots if s > first]:
        if slot == tape.bought:  # 提醒过买的，从买入那一刻重新数：在那之前冲的那次，和这一笔无关
            trough, pushes = slot, []
        elif pct[slot] < pct[trough]:
            trough = slot
        elif pct[slot] - pct[trough] >= PUSH_BACK and slot >= tape.slot - PUSH_SPAN:
            pushes.append((slot, trough))
    if not pushes:
        return False, False, ""
    second, trough = max(pushes, key=lambda p: (pct[p[0]], -p[0]))
    started = [s for s in slots if first - 20 <= s < first] or [s for s in day.minutes if s < first]  # 一开盘就冲到顶的，从开盘算起
    base = min(started, key=lambda s: (day.pct(s) or 0.0, -s))
    rise = pct[first] - min(day.pct(s) or 0.0 for s in day.minutes if s <= first)
    line, avg = average(day, second), vs_average(tape, code)
    if rise < PUSH_RISE or pct[first] - pct[trough] < PUSH_BACK or not line or day.minutes[second][0] < line:
        return False, False, ""
    rate1, rate2 = _rate(day, base, first), _rate(day, trough, second)
    note = f"{clock_of(first)} 冲到 {pct[first]:+.2f}%，{clock_of(second)} 第二次到 {pct[second]:+.2f}%，每分钟成交是第一次的 {round(100 * rate2 / rate1) if rate1 else 0}%"
    turned = pct[slots[-1]] <= pct[second] - PUSH_TURN + 1e-9
    return turned and rate2 < rate1 and (avg or 0) >= 0, crossing(tape, code) == "刚跌破", note


def water(tape: Tape, code: str) -> tuple[str, str]:
    """第二次上水面（从昨收下方回到上方），量比第一次多还是少。

    他在 #2003 说过「大光11点上水面的量比10点20的要少 所以大光没有企稳」。
    """
    day = tape.today.get(code)
    ups, under = [], False
    for slot in sorted(s for s in day.minutes if s <= tape.slot) if day else []:
        pct = day.pct(slot) or 0.0  # type: ignore[union-attr]
        if pct <= -WATER_EDGE:
            under = True
        elif under and pct >= WATER_EDGE:
            ups.append(slot)
            under = False
    if not day or len(ups) < 2:
        return "没有第二次", f"今天 {clock_of(ups[0])} 上过一次水面" if ups else ""
    done = [(day.amount_at(s) - day.amount_at(max(0, s - WATER_SPAN))) / 1e8 for s in ups[-2:]]
    note = "，".join(f"{clock_of(s)} 上水面前 {WATER_SPAN} 分钟成交 {a:.1f} 亿" for s, a in zip(ups[-2:], done))
    return "更多" if done[1] > done[0] else "更少", note


def _rate(day: Day, start: int, end: int) -> float:
    return (day.minutes[end][1] - day.minutes[start][1]) / max(1, end - start)


def day_structure(tape: Tape, code: str) -> str:
    """最近三根日 K（今天这根按现价）是不是底分型、顶分型。今天没收盘前都不算数。"""
    bars = _past(tape, code)[-2:]
    low, high = today_low(tape, code), today_high(tape, code)
    if len(bars) < 2 or low is None or high is None:
        return ""
    a, b = bars
    if b.low < a.low and b.high < a.high and low > b.low and high > b.high:
        return "底分型"
    if b.high > a.high and b.low > a.low and high < b.high and low < b.low:
        return "顶分型"
    return "都不是"


def _past(tape: Tape, code: str) -> list[Bar]:
    """今天之前的日K，旧的在前。"""
    return [b for b in tape.daily.get(code, []) if b.at < f"{tape.now:%Y-%m-%d}"]


def low_days(tape: Tape, code: str) -> tuple[int, int] | None:
    """最近一次创 20 天新低之后，连着几天没再新低（今天也算一天），其中前几天收红几天。

    他在 #1994 说稳住「最低要求 三天不出新低并且收盘收红」，在 #2094 说「要从没有新低的那天开始算」。
    """
    past, low = _past(tape, code), today_low(tape, code)
    if len(past) <= NEW_LOW_DAYS or low is None:
        return None
    lows, after = [b.low for b in past], 0
    if low < min(lows[-NEW_LOW_DAYS:]):
        return 0, 0
    # 往回找真正跌破过前 20 天最低的那天；不能找这 20 天里最低的那天，旧低点一移出去天数就会乱跳
    while len(past) - 1 - after >= NEW_LOW_DAYS and lows[-1 - after] >= min(lows[len(past) - 1 - after - NEW_LOW_DAYS : len(past) - 1 - after]):
        after += 1
    red = sum(past[-i].close > past[-i - 1].close for i in range(1, after + 1))
    return after + 1, red


def is_new_low(tape: Tape, code: str) -> bool | None:
    """今天有没有跌破前 20 个交易日的最低。"""
    quiet = low_days(tape, code)
    return quiet[0] == 0 if quiet else None


def vs_ma5(tape: Tape, code: str) -> tuple[float, int] | None:
    """比 5 日均线高百分之几（今天按现价算），以及收盘连续几天在 5 日线上方，不含今天。"""
    closes, price = [b.close for b in _past(tape, code)], price_now(tape, code)
    if len(closes) < 15 or not price:
        return None
    count = 0
    while count < 10 and closes[-1 - count] >= statistics.fmean(closes[len(closes) - count - 5 : len(closes) - count]):
        count += 1
    return (price / statistics.fmean([*closes[-4:], price]) - 1) * 100, count


def full_day_amount(tape: Tape, code: str) -> float | None:
    """推今天全天能成交多少（亿）：走完的照实算；没走的看今天到现在的快慢，越早越往前几天的平均水平靠。

    算法来自 github.com/LostMoonkin/ashare-volpulse（MIT 协议）。
    """
    day = tape.today.get(code)
    if not day:
        return None
    done = day.amount_at(tape.slot)
    if tape.slot >= DAY_END:
        return done / 1e8
    past = [(d.amount_at(tape.slot), d.amount_at(DAY_END)) for d in (tape.before.get(code) or [])[:4]]
    past = [(part, full) for part, full in past if part and full]
    if not past:
        return None
    share, usual = statistics.fmean(part / full for part, full in past), statistics.fmean(full for _, full in past)
    trust = share / (share + FORECAST_LEAN)
    pace = trust * done / (usual * share) + 1 - trust
    return (done + pace * usual * (1 - share)) / 1e8


def closed_bars(tape: Tape, code: str) -> list[Bar]:
    """已经收完的日K，旧的在前；收盘以后，今天的也算进来。"""
    past, price = _past(tape, code), price_now(tape, code)
    if tape.slot < DAY_END or not price:
        return past
    return [*past, Bar(f"{tape.now:%Y-%m-%d}", price, price, today_high(tape, code) or price, today_low(tape, code) or price)]


def days_above(bars: Iterable[Bar], level: float, want: int, since: str) -> tuple[int, str]:
    """收盘连着几天站上某个点位；since 之后头一次站满 want 天是哪一天，没有就是空的。"""
    count, first = 0, ""
    for bar in bars:
        count = count + 1 if bar.close >= level else 0
        if count >= want and bar.at > since:
            first = first or bar.at
    return count, first


def key_levels(bars: list[Bar], price: float | None = None) -> dict[str, float]:
    """20 日线（他说的中轨）、5 日线，和前一天的最高、最低。盘中给上现价，两条日线就跟着动，和行情软件上看到的一样。"""
    closes = [b.close for b in bars] + ([price] if price else [])
    lines = {f"{n} 日线": statistics.fmean(closes[-n:]) for n in LEVEL_DAYS if len(closes) >= n}
    return {k: round(v, 3) for k, v in {**lines, "前一天最高": bars[-1].high, "前一天最低": bars[-1].low}.items()} if bars else {}


def t_levels(tape: Tape, code: str) -> dict[str, float]:
    """今天做T看的两个价：最高往下、最低往上 3%。他说「不管上去还是下来都是对于ETF来说3%就是极限了」（#2858）。"""
    high, low = today_high(tape, code), today_low(tape, code)
    return {"当天最高 −3%": round(high * 0.97, 3), "当天最低 +3%": round(low * 1.03, 3)} if high and low else {}


def buy_stop(tape: Tape, code: str) -> float | None:
    """今天买的，止损放在哪。和「盘面」那张表同一个算法。"""
    price, low = price_now(tape, code), today_low(tape, code)
    if not price or not low:
        return None
    return strategy.entry_stops([*((b.at, b.low) for b in _past(tape, code)), (f"{tape.now:%Y-%m-%d}", low)], price)[0]["stop"]


# ---------------------------------------------------------------- 指标表


@dataclass(frozen=True)
class Metric:
    id: str
    name: str
    unit: str = ""
    digits: int = 1
    note: str = ""  # 怎么算的
    choices: tuple[str, ...] = ()
    close: bool = False  # 收盘才算数，盘中满足了也先不提醒


METRICS: tuple[Metric, ...] = (
    Metric("vol_gap", "两市成交比昨天同一时刻多", "亿", 0, "上证加深证的累计成交额，减去上一个交易日同一时刻的"),
    Metric("vol_gap_15m", "这个差距最近 15 分钟变化", "亿", 0, "正数是在放量，负数是在缩量"),
    Metric("vol_5m", "两市最近 5 分钟成交是昨天同一段的", "倍", 2, "不到 1 是缩量，超过 1 是放量"),
    Metric("vol_turn", "两市量能拐点", note="前 5 分钟比昨天同一段少、最近 5 分钟比昨天多，叫缩转放；放转缩反过来", choices=("缩转放", "放转缩", "没有")),
    Metric("vol_fade", "两市放转缩之后连着缩量", "分钟", 0, "先要比昨天同一时刻多，再每 5 分钟和昨天同一段比，不到 1 倍就是在缩"),
    Metric("vol_full", "两市全天成交预估", "亿", 0, "按前几天同一时刻占全天的比例推"),
    Metric("dg_price", "大光价格", "元", 2),
    Metric("dg_pct", "大光涨跌", "%", 2),
    Metric("dg_avg", "大光比日均线", "%", 2, "日均线按当天成交均价算"),
    Metric("dg_hold", "大光在日均线上方站稳的 15 分钟线", "根", 0, "15 分钟线连着几根收在日均线上方"),
    Metric("dg_floor", "大光没再创今天新低的 15 分钟线", "根", 0, "今天最低点之后，又收完几根没再破它"),
    Metric("dg_top", "大光离今天最高点", "%", 2, "现价和今天最高价比"),
    Metric("dg_water", "大光第二次上水面的量", note="和前一次上水面比", choices=("更多", "更少", "没有第二次")),
    Metric("dg_full", "大光全天成交预估", "亿", 0, "按前几天同一时刻占全天的比例推，收盘才算数", close=True),
    Metric("dg_new_low", "大光跌破前 20 天最低", note="他只说「新低」；这里拿今天最低价和前 20 个交易日的最低价比，盘中碰到就算", choices=("是", "否")),
    Metric("dg_days", "大光连续没创新低的天数", "天", 0, "从最近一次跌破前 20 天最低之后算，今天也算一天，收盘才算数", close=True),
    Metric("dg_shape", "大光日K结构", note="今天这根按现价，收盘才算数", choices=("底分型", "顶分型", "都不是"), close=True),
    Metric("hw_pct", "海外链平均涨跌", "%", 2, "八只大票的平均"),
    Metric("hw_above", "海外链站上日均线的只数", "只", 0, "一共八只"),
    Metric("lead", "最近半小时谁主动拉", note="10 分钟里大光拉 1 个点以上、170 拉 0.6 个点以上才算", choices=("大光", "半导体", "都没有")),
    Metric("t_price", "170 价格", "元", 3),
    Metric("t_pct", "170 涨跌", "%", 2),
    Metric("t_avg", "170 比日均线", "%", 2, "日均线按当天成交均价算"),
    Metric("t_line", "170 穿过日均线", note="最近 5 分钟里从日均线一边到了另一边", choices=("刚站上", "刚跌破", "没有")),
    Metric("t_top", "170 离今天最高点", "%", 2, "现价和今天最高价比"),
    Metric("t_low", "170 比今天最低点高", "%", 2, "现价和今天最低价比"),
    Metric("t_floor", "170 没再创今天新低的 15 分钟线", "根", 0, "今天最低点之后，又收完几根没再破它；0 就是还在创新低"),
    Metric("t_turn", "170 量能拐点", note="最近 5 分钟比之前 15 分钟", choices=("缩转放", "放转缩", "放量砸", "没有")),
    Metric("t_second", "170 缩量二次不过高", note="第二次上冲没过前高、每分钟成交比第一次少、已经回落 0.2 个百分点以上；第二个高点要在日均线上方，提醒过买的要在买入之后", choices=("是", "否")),
    Metric("t_break", "170 第二次冲高后跌破日均线", note="第二次冲高后的半小时里，刚从日均线上方掉下来", choices=("是", "否")),
    # 下面四个说的是程序提醒过的做T到哪一步了，由盘中循环填；不代表人真的买了
    Metric("t_open", "做T到哪一步", note="按程序提醒过的买和卖算，不知道你实际做没做", choices=("没有", SOLD, *HOLDING, DONE)),
    Metric("t_gain", "170 比提醒做T买入时", "%", 2, "和提醒买入那一刻的价格比，不是你的成交价"),
    Metric("t_stop", "170 跌破提醒买入时的当天最低", note="他说的「新低」，按提醒买入那一刻的当天最低价算", choices=("是", "否")),
    Metric("t_days", "提醒做T买入之后过了几个交易日", "天", 0),
    Metric("kc_pct", "科创50 涨跌", "%", 2),
    Metric("sh_price", "上证点位", "点", 0),
    Metric("sh_pct", "上证涨跌", "%", 2),
    Metric("sh_new_low", "上证跌破前 20 天最低", choices=("是", "否")),
    Metric("sh_ma5", "上证比 5 日线", "%", 2, "今天按现价算，收盘才算数", close=True),
    Metric("yellow", "黄线减白线", "个点", 2, "用中证1000 减沪深300 代替"),
    Metric("bank_pct", "银行涨跌", "%", 2, "银行ETF"),
    Metric("robot_pct", "机器人涨跌", "%", 2, "机器人ETF"),
    Metric("burst_buy", "今天科创和半导体基金被爆买", "亿", 0, "几分钟内放量十倍以上、主动买占六成以上的合计"),
)
METRIC = {m.id: m for m in METRICS}

CHIP_FUNDS = ("科创", "半导体", "芯片")


def measure(tape: Tape) -> dict[str, Any]:
    """这一刻每个指标的值；算不出来的不放进去。"""
    slot = tape.slot
    gap = volume_gap(tape)
    gap_before = volume_gap(tape, tape.known - BAR_MIN) if tape.known > BAR_MIN else None
    dg, t170, sh = (price_now(tape, c) for c in (DAGUANG, T170, SH))
    fulls = [full_day_amount(tape, c) for c in (SH, SZ)] if slot >= OPEN_SKIP else []
    quiet, ma5 = low_days(tape, DAGUANG), vs_ma5(tape, SH)
    pcts = [v for v in (pct_now(tape, c) for c in OVERSEAS) if v is not None]
    above = [v > 0 for v in (vs_average(tape, c) for c in OVERSEAS) if v is not None]
    small, big = pct_now(tape, ZZ1000), pct_now(tape, HS300)
    yes = {True: "是", False: "否"}
    push = second_push(tape, T170)
    values: dict[str, Any] = {
        "vol_gap": gap,
        "vol_gap_15m": gap - gap_before if gap is not None and gap_before is not None else None,
        "vol_5m": volume_ratio(tape),
        "vol_turn": (volume_turn(tape) or "没有") if gap is not None else None,
        "vol_fade": fading(tape) if gap is not None else None,
        "vol_full": sum(fulls) if fulls and all(fulls) else None,  # type: ignore[arg-type]
        "dg_price": dg,
        "dg_pct": pct_now(tape, DAGUANG),
        "dg_avg": vs_average(tape, DAGUANG),
        "dg_hold": held_above(tape, DAGUANG),
        "dg_floor": held_bars(tape, DAGUANG)[0] if _bars_today(tape, DAGUANG) else None,
        "dg_top": from_top(tape, DAGUANG),
        "dg_water": water(tape, DAGUANG)[0] if dg else None,
        "dg_full": full_day_amount(tape, DAGUANG) if slot >= OPEN_SKIP else None,
        "dg_new_low": yes.get(is_new_low(tape, DAGUANG)),  # type: ignore[arg-type]
        "dg_days": quiet[0] if quiet else None,
        "dg_shape": day_structure(tape, DAGUANG) or None,
        "hw_pct": statistics.fmean(pcts) if pcts else None,
        "hw_above": sum(above) if above else None,
        "lead": who_leads(tape)[0] or None,
        "t_price": t170,
        "t_pct": pct_now(tape, T170),
        "t_avg": vs_average(tape, T170),
        "t_line": crossing(tape, T170) or None,
        "t_top": from_top(tape, T170),
        "t_low": from_low(tape, T170),
        "t_floor": held_bars(tape, T170)[0] if _bars_today(tape, T170) else None,
        "t_turn": (own_turn(tape, T170) or "没有") if t170 else None,
        "t_second": yes[push[0]] if t170 else None,
        "t_break": yes[push[1]] if t170 else None,
        "kc_pct": pct_now(tape, KC50),
        "sh_price": sh,
        "sh_pct": pct_now(tape, SH),
        "sh_new_low": yes.get(is_new_low(tape, SH)),  # type: ignore[arg-type]
        "sh_ma5": ma5[0] if ma5 else None,
        "yellow": small - big if small is not None and big is not None else None,
        "bank_pct": pct_now(tape, BANK),
        "robot_pct": pct_now(tape, ROBOT),
        "burst_buy": sum(b["amount_yi"] for b in tape.bursts if b.get("kind") == "爆买" and any(w in b["name"] for w in CHIP_FUNDS)),
    }
    return {k: round(v, METRIC[k].digits) if isinstance(v, float) else v for k, v in values.items() if v is not None}


# ---------------------------------------------------------------- 条件


def met(cond: dict[str, Any], values: dict[str, Any]) -> bool | None:
    """一个条件现在满不满足；没有数据返回 None。cond 形如 {"m": "vol_gap", "op": ">=", "v": 500}。"""
    now = values.get(cond["m"])
    if now is None:
        return None
    want, op = cond["v"], cond["op"]
    if op in ("=", "=="):
        return now == want
    if op == "!=":
        return now != want
    if isinstance(now, str) or isinstance(want, str):
        return None
    return {">=": now >= want, "<=": now <= want, ">": now > want, "<": now < want}[op]


def all_met(conds: list[dict[str, Any]], values: dict[str, Any], clock: str) -> bool:
    """几个条件是不是同时到了。收盘才算数的指标，快收盘之前都不算到。"""
    if clock < CLOSE_LOOK and any(METRIC[c["m"]].close for c in conds):
        return False
    return all(met(c, values) for c in conds)


def clean_cond(raw: Any) -> dict[str, Any] | None:
    """认得的条件才留下：指标在表里、比较方式对、数值类型对得上。"""
    if not isinstance(raw, dict):
        return None
    metric, op, value = METRIC.get(str(raw.get("m") or "")), str(raw.get("op") or ""), raw.get("v")
    if metric is None:
        return None
    if metric.choices:
        ok = op in ("=", "==", "!=") and value in metric.choices
        return {"m": metric.id, "op": "!=" if op == "!=" else "=", "v": value} if ok else None
    if op not in (">=", "<=", ">", "<") or isinstance(value, bool):
        return None
    try:
        number = round(float(value), 3)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    if metric.id in ("dg_top", "t_top") and number > 0:  # 这两个只会是 0 或负数，写成正数的是在说「回落了多少」
        return {"m": metric.id, "op": {">": "<", "<": ">"}[op[0]] + op[1:], "v": -number}
    return {"m": metric.id, "op": op, "v": number}


def show(metric: Metric, value: Any) -> str:
    if isinstance(value, str):
        return value
    sign = "+" if metric.unit in ("%", "个点") or metric.id.startswith("vol_gap") else ""
    return f"{value:{sign}.{metric.digits}f}{metric.unit if metric.unit in ('%',) else ' ' + metric.unit if metric.unit else ''}"


# ---------------------------------------------------------------- 写成文字给 AI 看


def _signed(value: float | None, digits: int = 2) -> str:
    return "--" if value is None else f"{value:+.{digits}f}"


def _at(tape: Tape, slot: int) -> Tape:
    """同一天早些时候的样子，只用来算那一刻的涨跌和量能差。"""
    clock = clock_of(slot)
    now = tape.now.replace(hour=int(clock[:2]), minute=int(clock[3:]))
    return Tape(now, tape.today, tape.before)


def timeline(tape: Tape) -> list[str]:
    """今天每 15 分钟一行，让 AI 看得到一天是怎么走过来的。"""
    rows = ["时间 | 两市比昨天同刻多(亿) | 大光% | 大光这段成交(亿) | 海外链% | 170% | 170这段成交(亿) | 科创50% | 上证% | 黄线减白线 | 机器人%"]
    slots = [s if s <= market_data.SLOT_LUNCH else s + 1 for s in range(BAR_MIN, 241, BAR_MIN)]
    before = 0
    for slot in [s for s in slots if s < tape.slot] + [tape.slot]:
        then = _at(tape, slot)
        links = [v for v in (pct_now(then, c) for c in OVERSEAS) if v is not None]
        small, big = pct_now(then, ZZ1000), pct_now(then, HS300)
        done = {c: (d.amount_at(slot) - (d.amount_at(before) if before else 0)) / 1e8 for c in (DAGUANG, T170) if (d := tape.today.get(c))}
        cells = [
            _signed(volume_gap(then), 0),
            _signed(pct_now(then, DAGUANG)),
            f"{done.get(DAGUANG, 0):.1f}",
            _signed(statistics.fmean(links) if links else None),
            _signed(pct_now(then, T170)),
            f"{done.get(T170, 0):.1f}",
            _signed(pct_now(then, KC50)),
            _signed(pct_now(then, SH)),
            _signed(small - big if small is not None and big is not None else None),
            _signed(pct_now(then, ROBOT)),
        ]
        rows.append(f"{clock_of(slot)} | " + " | ".join(cells))
        before = slot
    return rows


def half_hour(tape: Tape) -> list[str]:
    """最近半小时每 5 分钟一行：量是在缩还是在放，价格在日均线哪一边。"""
    rows = ["时间 | 两市这 5 分钟是昨天同一段的几倍 | 170% | 170比日均线% | 170这段成交(亿) | 大光% | 大光比日均线%"]
    for slot in range(tape.slot - 5 * RATIO_SPAN, tape.slot + 1, RATIO_SPAN):
        if slot < RATIO_SPAN:
            continue
        then, day = _at(tape, slot), tape.today.get(T170)
        ratio = volume_ratio(then)
        done = (day.amount_at(slot) - day.amount_at(slot - RATIO_SPAN)) / 1e8 if day else 0.0
        cells = ["--" if ratio is None else f"{ratio:.2f}", _signed(pct_now(then, T170)), _signed(vs_average(then, T170)), f"{done:.2f}", _signed(pct_now(then, DAGUANG)), _signed(vs_average(then, DAGUANG))]
        rows.append(f"{clock_of(slot)} | " + " | ".join(cells))
    return rows


def recent_days(tape: Tape, count: int = 6) -> list[str]:
    """前几天收盘的涨跌，和两市成交额。"""
    rows = []
    names = {SH: "上证", DAGUANG: "大光", T170: "170", KC50: "科创50"}
    closes = {c: [b for b in tape.daily.get(c, []) if b.at < f"{tape.now:%Y-%m-%d}"] for c in names}
    for i in range(count, 0, -1):
        parts, day = [], ""
        for code, name in names.items():
            bars = closes[code]
            if len(bars) > i:
                day = bars[-i].at
                parts.append(f"{name} {(bars[-i].close / bars[-i - 1].close - 1) * 100:+.1f}%")
        total = sum(d.amount_at(DAY_END) for c in (SH, SZ) for d in tape.before.get(c, []) if d.date == day)
        if parts:
            rows.append(f"{day[5:]}：" + "，".join(parts) + (f"，两市成交 {total / 1e8:.0f} 亿" if total else ""))
    return rows


FUND_NAMES = {"588080": "科创50ETF易方达", "588000": "科创50ETF华夏", "588170": "科创半导体ETF(170)", "588200": "科创芯片ETF", "510300": "沪深300ETF华泰", "510050": "上证50ETF"}


def share_lines(tape: Tape) -> list[str]:
    if len(tape.shares) < 2:
        return []
    (day, now), (_, last) = tape.shares[0], tape.shares[1]
    far_day, far = tape.shares[min(5, len(tape.shares) - 1)]
    out = []
    for code, name in FUND_NAMES.items():
        if code in now and code in last and code in far:
            out.append(f"{name} {now[code]:.0f} 亿份，比前一天 {now[code] - last[code]:+.1f}，比 {far_day[5:]} {now[code] - far[code]:+.1f}")
    return [f"{day[5:]} 收盘后公布的份额（当天的要晚上才有）：" + "；".join(out)] if out else []


def describe(tape: Tape, values: dict[str, Any]) -> str:
    """盘面写成给 AI 看的文字。括号里是指标代号，写条件时用。"""

    def v(mid: str) -> str:
        return f"{show(METRIC[mid], values[mid])}（{mid}）" if mid in values else f"没有数据（{mid}）"

    def names(codes: dict[str, str]) -> str:
        return "，".join(f"{n} {_signed(pct_now(tape, c), 1)}%" for c, n in codes.items() if pct_now(tape, c) is not None)

    def note(text: str) -> str:
        return f"（{text}）" if text else ""

    quiet, ma5 = low_days(tape, DAGUANG), vs_ma5(tape, SH)
    floor = min((b.low for b in _past(tape, DAGUANG)[-NEW_LOW_DAYS:]), default=None)
    sectors = sorted(((pct_now(tape, c) or 0, n) for c, n in SECTORS.items() if pct_now(tape, c) is not None), reverse=True)
    lines = [
        f"现在是 {tape.now:%Y-%m-%d} 周{'一二三四五六日'[tape.now.weekday()]} {tape.now:%H:%M}。正在走的 15 分钟线 {next_bar_close(tape.slot)} 收。",
        f"两市量能：比昨天同一时刻 {v('vol_gap')}；这个差距最近 15 分钟变了 {v('vol_gap_15m')}；最近 5 分钟是昨天同一段的 {v('vol_5m')}；拐点 {v('vol_turn')}；放转缩之后已经连着缩量 {v('vol_fade')}；全天预估 {v('vol_full')}。",
        f"大光今天：{v('dg_price')}，{v('dg_pct')}，最低 {today_low(tape, DAGUANG)}，最高 {today_high(tape, DAGUANG)}，离最高 {v('dg_top')}；"
        f"比分时日均线 {v('dg_avg')}，在它上方站稳 {v('dg_hold')}；没再破今天最低 {v('dg_floor')}；"
        f"第二次上水面的量 {v('dg_water')}{note(water(tape, DAGUANG)[1])}；全天成交预估 {v('dg_full')}。",
        f"大光日线：前 20 天最低 {floor}，今天跌破了没有 {v('dg_new_low')}；没再创新低已经 {v('dg_days')}{f'，前面收红 {quiet[1]} 天' if quiet and quiet[0] else ''}；日K结构 {v('dg_shape')}。",
        f"海外链八只平均 {v('hw_pct')}，站上分时日均线 {v('hw_above')}。{names(OVERSEAS)}。",
        f"谁主动：{v('lead')}{note(who_leads(tape)[1])}。",
        f"170：{v('t_price')}，{v('t_pct')}，最低 {today_low(tape, T170)}，最高 {today_high(tape, T170)}，离最高 {v('t_top')}，比最低高 {v('t_low')}，没再破今天最低 {v('t_floor')}；比分时日均线 {v('t_avg')}，{v('t_line')}；"
        f"自己的量能 {v('t_turn')}；缩量二次不过高 {v('t_second')}{note(second_push(tape, T170)[2])}；第二次冲高后跌破日均线 {v('t_break')}。",
        f"做T到哪一步：{v('t_open')}"
        + (f"；170 比提醒买入时 {v('t_gain')}，跌破当时的当天最低没有 {v('t_stop')}，过了 {v('t_days')}。" if values.get("t_open") in HOLDING else f"。{T_STEPS.get(values.get('t_open', ''), '')}"),
        f"科创50 {v('kc_pct')}。半导体大票：{names(CHIPS)}。",
        f"上证 {v('sh_price')}，{v('sh_pct')}；比 5 日线 {v('sh_ma5')}{f'，之前收盘连续 {ma5[1]} 天在 5 日线上方' if ma5 else ''}；"
        f"跌破前 20 天最低 {v('sh_new_low')}；黄线减白线 {v('yellow')}。",
        f"银行 {v('bank_pct')}，机器人 {v('robot_pct')}。板块（ETF）：" + "，".join(f"{n} {p:+.1f}%" for p, n in sectors) + "。",
    ]
    if tape.bursts:
        told = [f"{b['from']}–{b['to']} {b['name']} {b['amount_yi']:g} 亿，{b['kind'] or '方向没算出来'}，价格 {b['move_pct'] or 0:+.2f}%" for b in tape.bursts[-8:]]
        lines.append(f"指数基金突然放量：{'；'.join(told)}。科创和半导体基金被爆买合计 {v('burst_buy')}。看不出是谁在买。")
    else:
        lines.append(f"指数基金今天没有突然放量（burst_buy 为 {values.get('burst_buy', 0)}）。")
    lines += share_lines(tape)
    if tape.night:
        lines.append("隔夜美股：" + "，".join(f"{n} {p:+.2f}%" for n, p in tape.night) + "。")
    lines += ["前几天收盘：", *recent_days(tape), "今天走势：", *timeline(tape), "最近半小时：", *half_hour(tape)]
    return "\n".join(lines)
