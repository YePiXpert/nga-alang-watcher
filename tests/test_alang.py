"""AI 阿狼：盘面数字、行情续接、规矩和模型回答的核对、盘中循环、网页接口。全部用假数据，不联网、不调模型、不真推送。"""

from __future__ import annotations

from datetime import datetime, timedelta
import gzip
import json
import logging
from pathlib import Path
import pickle
import re
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
import unittest
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from core import event_bus, market_data  # noqa: E402
from server import alang_ai as ai, alang_day, alang_facts as facts, alang_score, alang_tape, alang_watch as aw  # noqa: E402
from server.alang_facts import Bar, DAGUANG, Day, SH, SZ, T170, Tape  # noqa: E402
from tools import alang_replay  # noqa: E402
import watcher  # noqa: E402
import web_ui  # noqa: E402

LOG = logging.getLogger("test-alang")
LOG.disabled = True
TODAY, YESTERDAY = "2026-12-24", "2026-12-23"


def at(clock: str, date: str = TODAY) -> datetime:
    return datetime.fromisoformat(f"{date} {clock}").replace(tzinfo=market_data.BEIJING_TZ)


def slot(clock: str) -> int:
    return market_data.hhmm_to_slot(clock) or 0


def day(date: str, prev: float, pct=0.0, each=1e7, until: str = "15:00") -> Day:
    """每分钟成交 each 元；pct 是「第几分钟 → 涨跌幅」的函数或者一个数。"""
    out, total, lots = Day(date, prev), 0.0, 0.0
    for s in range(slot(until) + 1):
        price = prev * (1 + (pct(s) if callable(pct) else pct) / 100)
        if s != market_data.SLOT_LUNCH + 1:
            amount = each(s) if callable(each) else each
            total, lots = total + amount, lots + amount / price / 100
        out.minutes[s], out.volumes[s] = (price, total), lots
    return out


def line(points: dict[str, float]):
    """把几个时刻的涨跌幅连成折线。"""
    known = sorted((slot(c), v) for c, v in points.items())

    def f(s: int) -> float:
        for (a, x), (b, y) in zip(known, known[1:]):
            if a <= s <= b:
                return x + (y - x) * (s - a) / (b - a)
        return known[-1][1] if s > known[-1][0] else known[0][1]

    return f


def tape(clock: str, **today: Day) -> Tape:
    return Tape(at(f"{clock}:00"), {c: d for c, d in today.items()})


def bars(closes: list[float], low=0.99, high=1.01) -> list[Bar]:
    start = datetime(2026, 11, 2)
    return [Bar(f"{start + timedelta(days=i):%Y-%m-%d}", c, c, c * high, c * low) for i, c in enumerate(closes)]


# ---------------------------------------------------------------- 盘面数字


class TestFacts(unittest.TestCase):
    def test_volume_is_compared_with_the_same_minute_yesterday(self) -> None:
        t = tape("10:30", **{SH: day(TODAY, 3700, each=3e8), SZ: day(TODAY, 12000, each=5e8)})
        t.before = {SH: [day(YESTERDAY, 3700, each=2e8)], SZ: [day(YESTERDAY, 12000, each=4e8)]}
        self.assertAlmostEqual(facts.volume_gap(t), 61 * 2, places=3)
        self.assertAlmostEqual(facts.measure(t)["vol_gap_15m"], 30)
        self.assertIsNone(facts.volume_gap(tape("10:30", **{SH: day(TODAY, 3700)})))

    def test_shrinking_turns_into_growing_when_it_passes_yesterday(self) -> None:
        def turn(clock: str, each) -> tuple:
            t = tape(clock, **{SH: day(TODAY, 3700, each=each), SZ: day(TODAY, 12000, each=each)})
            t.before = {SH: [day(YESTERDAY, 3700, each=1e9)], SZ: [day(YESTERDAY, 12000, each=1e9)]}
            got = facts.measure(t)
            return got.get("vol_5m"), got["vol_turn"]

        up = lambda s: 1.2e9 if s > slot("10:20") else 0.8e9  # noqa: E731
        self.assertEqual([turn(c, up) for c in ("10:20", "10:25", "10:30")], [(0.8, "没有"), (1.2, "缩转放"), (1.2, "没有")])
        self.assertEqual(turn("10:25", lambda s: 0.8e9 if s > slot("10:20") else 1.2e9), (0.8, "放转缩"))
        self.assertEqual(turn("10:25", lambda s: 1.03e9 if s > slot("10:20") else 0.97e9)[1], "没有", "差得太少不算拐点")
        self.assertEqual(turn("09:36", up), (None, "没有"), "刚开盘的量没法比")

    def test_how_long_volume_has_been_shrinking(self) -> None:
        def fade(clock: str, each) -> int:
            t = tape(clock, **{SH: day(TODAY, 3700, each=each), SZ: day(TODAY, 12000, each=each)})
            t.before = {SH: [day(YESTERDAY, 3700, each=1e9)], SZ: [day(YESTERDAY, 12000, each=1e9)]}
            return facts.measure(t)["vol_fade"]

        down = lambda s: 1.2e9 if s <= slot("10:20") else 0.7e9  # noqa: E731
        self.assertEqual([fade(c, down) for c in ("10:20", "10:23", "10:37")], [0, 1, 15])
        self.assertEqual(fade("10:37", 0.7e9), 0, "一直缩量、没放过的不算放转缩")
        blip = lambda s: 1.2e9 if slot("10:15") < s <= slot("10:20") else 0.7e9  # noqa: E731
        self.assertEqual(fade("10:37", blip), 0, "一上午都比昨天少，中间冒一下头不算放过量")

    def test_a_minute_that_is_not_booked_is_never_compared(self) -> None:
        t = tape("10:30", **{SH: day(TODAY, 3700, each=1e9), SZ: day(TODAY, 12000, each=1e9)})
        t.before = {SH: [day(YESTERDAY, 3700, each=1e9)], SZ: [day(YESTERDAY, 12000, each=1e9)]}
        del t.today[SH].minutes[slot("10:30")]
        got = facts.measure(t)
        self.assertEqual((got["vol_gap"], got["vol_5m"], got["vol_fade"]), (0, 1, 0), "这一分钟还没到，拿上一分钟和昨天的上一分钟比")
        t = tape("10:30", **t.today)
        t.before = {SH: [day(YESTERDAY, 3700, each=1e9)], SZ: [day(YESTERDAY, 12000, each=1e9)]}
        t.today[SH].minutes[slot("10:30")] = (3700, 61e9)
        del t.today[SH].minutes[slot("10:25")]
        got = facts.measure(t)
        self.assertEqual((got.get("vol_5m"), got["vol_turn"]), (None, "没有"), "中间缺一分钟，就先不算这五分钟")

    def test_average_line_is_todays_average_price(self) -> None:
        t = tape("10:00", **{DAGUANG: day(TODAY, 100, line({"09:30": 0, "10:00": 6}))})
        self.assertAlmostEqual(facts.vs_average(t, DAGUANG), (106 / 103 - 1) * 100, delta=0.05)
        t.today[DAGUANG].volumes = {s: v * 100 for s, v in t.today[DAGUANG].volumes.items()}
        self.assertAlmostEqual(facts.vs_average(t, DAGUANG), (106 / 103 - 1) * 100, delta=0.05, msg="科创板个股的成交量给的是股")

    def test_daily_lines_follow_the_price(self) -> None:
        past = [Bar(f"2026-12-{d:02d}", c, c, c + 1, c - 1) for d, c in zip(range(1, 24), [100.0] * 18 + [110, 120, 130, 140, 150])]
        t = tape("14:59", **{SH: day(TODAY, 150, 0)})
        t.daily = {SH: [*past, Bar(TODAY, 1, 1, 1, 1)]}  # 日K里有没走完的今天，不要
        self.assertEqual(facts.closed_bars(t, SH), past)
        self.assertEqual(facts.key_levels(past), {"20 日线": 107.5, "5 日线": 130.0, "前一天最高": 151, "前一天最低": 149}, "收盘的")
        self.assertEqual(facts.key_levels(past, 140), {"20 日线": 109.5, "5 日线": 136.0, "前一天最高": 151, "前一天最低": 149}, "把现价当成今天的收盘，和行情软件上一样")
        self.assertEqual(facts.key_levels(past, 135)["5 日线"], 135.0, "价格正好在线上")
        self.assertEqual((facts.key_levels([]), facts.key_levels([], 140)), ({}, {}))
        t = tape("15:00", **{SH: day(TODAY, 150, line({"09:30": 0, "10:30": 4, "15:00": 2}))})
        t.daily = {SH: past}
        last = facts.closed_bars(t, SH)[-1]
        self.assertEqual((last.at, last.close, last.high, last.low), (TODAY, 153.0, 156.0, 150.0), "收盘以后，今天也算")

    def test_prices_that_move_with_the_day(self) -> None:
        t = tape("10:30", **{T170: day(TODAY, 0.700, line({"09:30": 0, "10:00": 2, "10:30": -2}))})
        self.assertEqual(facts.t_levels(t, T170), {"当天最高 −3%": round(0.714 * 0.97, 3), "当天最低 +3%": round(0.686 * 1.03, 3)})
        t.daily = {T170: [Bar(f"2026-12-{d}", 0.7, 0.7, 0.72, low) for d, low in (("17", 0.60), ("18", 0.69), ("21", 0.70), ("22", 0.70), ("23", 0.69))]}
        self.assertEqual(facts.buy_stop(t, T170), round(0.686 * 0.97, 4), "今天的最低也算进去；12-17 那天已经出了 5 天")
        t.lows[T170] = 0.68
        self.assertEqual(facts.buy_stop(t, T170), round(0.68 * 0.97, 4), "今天又跌出新低，跟着往下")
        t.lows[T170], t.daily[T170][3] = 0.70, Bar("2026-12-22", 0.7, 0.7, 0.72, 0.65)
        self.assertEqual(facts.buy_stop(t, T170), round(0.65 * 0.97, 4))
        self.assertEqual((facts.buy_stop(tape("10:30"), T170), facts.t_levels(tape("10:30"), T170)), (None, {}))

    def test_days_closed_above_a_level(self) -> None:
        def count(*closes: float) -> tuple[int, str]:
            return facts.days_above([Bar(f"2026-12-{8 + i:02d}", c, c, c, c) for i, c in enumerate(closes)], 3700, 3, "2026-12-10")

        self.assertEqual(count(3701, 3702, 3703, 3699), (0, ""), "他说这句话之前的不算")
        self.assertEqual(count(3600, 3600, 3600, 3700, 3701), (2, ""))
        self.assertEqual(count(3600, 3600, 3600, 3700, 3701, 3702, 3703), (4, "2026-12-13"))
        self.assertEqual(count(3600, 3600, 3600, 3700, 3701, 3702, 3650, 3710), (1, "2026-12-13"))

    def test_quarter_hour_closes_over_lunch(self) -> None:
        self.assertEqual([facts.next_bar_close(slot(c)) for c in ("09:31", "11:29", "11:30", "13:00", "13:14", "14:59")], ["09:45", "11:30", "13:15", "13:15", "13:15", "15:00"])

    def test_who_pulls_first(self) -> None:
        def lead(dg: dict[str, float], semi: dict[str, float]) -> str:
            return facts.who_leads(tape("10:30", **{DAGUANG: day(TODAY, 100, line(dg)), T170: day(TODAY, 1, line(semi))}))[0]

        flat = {"09:30": 0.0, "10:30": 0.0}
        self.assertEqual(lead({"09:30": 0, "10:10": 0, "10:18": 1.5, "10:30": 1.5}, flat), "大光")
        self.assertEqual(lead(flat, {"09:30": 0, "10:10": 0, "10:18": 1.0, "10:30": 1.0}), "半导体")
        self.assertEqual(lead({"09:30": 0, "10:16": 0, "10:24": 1.5, "10:30": 1.5}, {"09:30": 0, "10:10": 0, "10:18": 1.0, "10:30": 1.0}), "半导体", "半导体先启动，大光是跟着的")
        self.assertEqual(lead(flat, flat), "都没有")

    def test_second_push_on_less_volume(self) -> None:
        shape = line({"09:30": 0, "09:40": 0, "09:50": 2, "10:00": 1, "10:10": 1.6, "10:16": 1.2})

        def second(each) -> bool:
            return facts.second_push(tape("10:16", **{T170: day(TODAY, 1, shape, each)}), T170)[0]

        self.assertTrue(second(lambda s: 3e7 if s <= slot("09:50") else 1e7))
        self.assertFalse(second(1e7), "量没有缩")
        less = lambda s: 3e7 if s <= slot("09:50") else 1e7  # noqa: E731
        self.assertFalse(facts.second_push(tape("10:10", **{T170: day(TODAY, 1, shape, less)}), T170)[0], "还没转头")
        self.assertFalse(facts.second_push(tape("10:11", **{T170: day(TODAY, 1, line({"09:30": 0, "09:40": 0, "09:50": 2, "10:00": 1, "10:10": 1.6, "10:11": 1.47}), less)}), T170)[0], "只跌了一个价位，不算转头")

    def test_a_first_push_that_tops_at_once(self) -> None:
        shape = line({"09:30": 0, "09:35": 2, "09:50": 1, "10:00": 1.8, "10:03": 1.5})
        got = facts.second_push(tape("10:03", **{T170: day(TODAY, 1, shape, lambda s: 3e7 if s <= slot("09:35") else 1e7)}), T170)
        self.assertTrue(got[0])
        self.assertIn("是第一次的 33%", got[2])

    def test_a_push_before_the_buy_has_nothing_to_do_with_it(self) -> None:
        shape = line({"09:30": 0, "09:40": 0, "09:50": 2, "10:00": 1, "10:10": 1.6, "10:16": 1.2})
        t = tape("10:16", **{T170: day(TODAY, 1, shape, lambda s: 3e7 if s <= slot("09:50") else 1e7)})
        got = []
        for clock in ("10:01", "10:12"):
            t.bought = slot(clock)
            got.append(facts.second_push(t, T170)[0])
        self.assertEqual(got, [True, False])

    def test_a_second_push_counts_only_above_the_average_line(self) -> None:
        falling = line({"09:30": 0, "09:40": 0, "09:50": 2, "10:20": -2, "10:30": -1, "10:36": -1.4})
        got = facts.second_push(tape("10:36", **{T170: day(TODAY, 1, falling, lambda s: 3e7 if s <= slot("09:50") else 1e7)}), T170)
        self.assertEqual(got, (False, False, ""), "一路往下走时的小反弹不是冲高")

    def test_breaking_the_average_line_after_the_second_push(self) -> None:
        shape = line({"09:30": 0, "09:40": 0, "09:50": 2, "10:00": 1, "10:10": 1.9, "10:20": 0.2, "15:00": 0.2})
        early = lambda s: 3e7 if s <= slot("09:50") else 1e7  # noqa: E731
        got = {c: facts.measure(tape(c, **{T170: day(TODAY, 1, shape, early)})) for c in ("10:12", "10:20", "10:45")}
        self.assertEqual([(v["t_break"], v["t_line"]) for v in got.values()], [("否", "没有"), ("是", "刚跌破"), ("否", "没有")], "过了半小时就不再算")

    def test_crossing_the_average_line(self) -> None:
        shape = line({"09:30": 0, "10:00": -2, "10:20": -2, "10:25": 1, "15:00": 1})
        t = lambda c: tape(c, **{T170: day(TODAY, 1, shape)})  # noqa: E731
        self.assertEqual([facts.crossing(t(c), T170) for c in ("10:20", "10:26", "10:40", "09:35")], ["没有", "刚站上", "没有", ""])

    def test_second_time_above_water(self) -> None:
        shape = line({"09:30": -1, "09:40": 1, "09:50": -1, "10:00": 1, "10:10": 1})
        less = tape("10:10", **{DAGUANG: day(TODAY, 100, shape, lambda s: 3e7 if s < slot("09:45") else 1e7)})
        self.assertEqual(facts.water(less, DAGUANG)[0], "更少")
        self.assertEqual(facts.water(tape("09:45", **{DAGUANG: day(TODAY, 100, shape)}), DAGUANG)[0], "没有第二次")

    def test_bars_above_the_average(self) -> None:
        t = tape("10:20", **{DAGUANG: day(TODAY, 100, line({"09:30": 0, "10:20": 5}))})
        t.bars = {DAGUANG: [Bar("202612240945", 100, 99, 100, 99), Bar("202612241000", 99, 103, 103, 99), Bar("202612241015", 103, 104, 104, 102)]}
        self.assertEqual(facts.held_above(t, DAGUANG), 2)

    def test_bars_since_the_low(self) -> None:
        t = tape("10:20", **{T170: day(TODAY, 1, line({"09:30": 0, "09:40": -2, "10:20": 0}))})
        t.bars = {T170: [Bar("202612240945", 1, 0.99, 1, 0.98), Bar("202612241000", 0.99, 0.992, 0.992, 0.985), Bar("202612241015", 0.992, 0.995, 0.996, 0.99)]}
        t.lows = {T170: 0.979}
        self.assertEqual(facts.held_bars(t, T170), (2, "09:45 那根"), "行情给的最低比线上的低一点点，不等于还在创新低")
        t.last = {T170: 0.978}
        self.assertEqual(facts.held_bars(t, T170)[0], 0, "现价就在新低")
        t.last, t.fell = {T170: 1.0}, {T170: slot("10:17")}
        self.assertEqual(facts.held_bars(t, T170)[0], 0, "这根线里刚创过新低，又弹回来了")
        t.fell = {T170: slot("09:40")}
        self.assertEqual(facts.held_bars(t, T170)[0], 2)

    def test_the_count_does_not_jump_when_an_old_low_drops_out(self) -> None:
        closes = [130.0] * 25 + [100.0] + [110.0 + i % 3 for i in range(19)]
        got = []
        for more in range(4):
            t = tape("10:00", **{DAGUANG: day(TODAY, 115, 0.0)})
            t.daily = {DAGUANG: bars(closes + [111.0] * more)}
            got.append(facts.low_days(t, DAGUANG)[0])
        self.assertEqual(got, [20, 21, 22, 23])

    def test_days_without_a_new_low(self) -> None:
        t = tape("10:00", **{DAGUANG: day(TODAY, 100, 0.0)})
        t.daily = {DAGUANG: bars([120 - i for i in range(26)] + [96, 97])}  # 最低在倒数第三天
        self.assertEqual(facts.low_days(t, DAGUANG), (3, 2))
        self.assertFalse(facts.is_new_low(t, DAGUANG))
        t.lows = {DAGUANG: 90.0}
        self.assertEqual(facts.low_days(t, DAGUANG), (0, 0))
        self.assertTrue(facts.is_new_low(t, DAGUANG))

    def test_daily_shape(self) -> None:
        t = tape("14:50", **{DAGUANG: day(TODAY, 100, 0.0)})
        t.daily = {DAGUANG: [Bar("2026-12-22", 100, 100, 104, 98), Bar("2026-12-23", 98, 97, 101, 95)]}
        t.lows, t.highs = {DAGUANG: 97.0}, {DAGUANG: 103.0}
        self.assertEqual(facts.day_structure(t, DAGUANG), "底分型")
        t.lows = {DAGUANG: 94.0}
        self.assertEqual(facts.day_structure(t, DAGUANG), "都不是")

    def test_full_day_estimate(self) -> None:
        t = tape("10:30", **{DAGUANG: day(TODAY, 100, each=2e7)})
        t.before = {DAGUANG: [day(YESTERDAY, 100, each=1e7)]}
        early = facts.full_day_amount(t, DAGUANG)
        self.assertTrue(24.1 < early < 48.2, early)  # 今天快一倍，但还早，往昨天的水平靠
        late = tape("14:30", **{DAGUANG: day(TODAY, 100, each=2e7)})
        late.before = t.before
        self.assertTrue(early < facts.full_day_amount(late, DAGUANG) <= 48.2)
        same = tape("10:30", **{DAGUANG: day(TODAY, 100, each=1e7)})
        same.before = t.before
        self.assertAlmostEqual(facts.full_day_amount(same, DAGUANG), 24.1, places=1)

    def test_conditions(self) -> None:
        self.assertEqual(facts.clean_cond({"m": "vol_gap", "op": ">=", "v": "500"}), {"m": "vol_gap", "op": ">=", "v": 500.0})
        self.assertEqual(facts.clean_cond({"m": "lead", "op": "==", "v": "大光"}), {"m": "lead", "op": "=", "v": "大光"})
        for bad in ({"m": "nope", "op": ">=", "v": 1}, {"m": "lead", "op": ">=", "v": "大光"}, {"m": "lead", "op": "=", "v": "别的"}, {"m": "vol_gap", "op": "=", "v": 1}, {"m": "vol_gap", "op": ">=", "v": True}, {"m": "vol_gap", "op": ">=", "v": "很多"}, "x"):
            self.assertIsNone(facts.clean_cond(bad), msg=bad)
        self.assertEqual(facts.clean_cond({"m": "t_top", "op": ">=", "v": 3}), {"m": "t_top", "op": "<=", "v": -3.0})  # 说的是回落了 3 个点
        self.assertEqual(facts.clean_cond({"m": "t_top", "op": "<=", "v": -3}), {"m": "t_top", "op": "<=", "v": -3.0})
        cond = {"m": "vol_gap", "op": ">=", "v": 500.0}
        self.assertEqual([facts.met(cond, v) for v in ({"vol_gap": 500}, {"vol_gap": 499}, {})], [True, False, None])
        close = [{"m": "dg_days", "op": ">=", "v": 3.0}]
        self.assertEqual([facts.all_met(close, {"dg_days": 5}, c) for c in ("10:00", "14:49", "14:50")], [False, False, True], "收盘才算数的")

    def test_the_text_names_every_number_it_can_be_asked_about(self) -> None:
        t = tape("10:30", **{c: day(TODAY, 100, 0.5) for c in facts.CODES})
        t.before = {c: [day(YESTERDAY, 100)] for c in facts.CODES}
        t.daily = {c: bars([100 + i % 3 for i in range(30)]) for c in facts.CODES}
        text = facts.describe(t, {**facts.measure(t), "t_open": "上午的", "t_gain": 1.0, "t_stop": "否"})
        self.assertEqual([m.id for m in facts.METRICS if m.id not in text], [])
        rows = facts.timeline(t)
        self.assertEqual([r[:5] for r in rows[1:]], ["09:45", "10:00", "10:15", "10:30"])
        self.assertEqual([r[:5] for r in facts.half_hour(t)[1:]], ["10:05", "10:10", "10:15", "10:20", "10:25", "10:30"])


# ---------------------------------------------------------------- 行情续接


def quote(price: float, amount: float, volume: float = 1000.0, date: str = TODAY, clock: str = "") -> market_data.Quote:
    return market_data.Quote(code="", raw_code="", name="", price=price, prev_close=100, open_price=100, change=0, change_pct=0, updated_at=clock, date=date, amount=amount, volume=volume, high=price, low=price)


class TestTape(unittest.TestCase):
    def test_when_it_looks(self) -> None:
        got = {c: alang_tape.trading_now(at(c)) for c in ("09:28:59", "09:29:00", "11:30:30", "11:30:31", "12:59:59", "13:00:00", "15:00:40", "15:00:41")}
        self.assertEqual(list(got.values()), [False, True, True, False, False, True, True, False])
        self.assertFalse(alang_tape.trading_now(at("10:00:00", "2026-12-26")))

    def test_a_minute_keeps_its_first_quote(self) -> None:
        live = alang_tape.LiveTape(LOG)
        live.date = TODAY
        for clock, price, amount in (("10:00:01", 100, 5e8), ("10:00:31", 101, 6e8), ("10:01:02", 102, 7e8)):
            live.add(at(clock), {SH: quote(price, amount)})
        self.assertEqual(live.today[SH].minutes, {30: (100, 5e8), 31: (102, 7e8)})
        self.assertEqual(live.last[SH], 102)
        for clock, amount in (("11:30:01", 8e8), ("11:30:20", 9e8)):
            live.add(at(clock), {SH: quote(100, amount)})
        self.assertEqual(live.today[SH].minutes[market_data.SLOT_LUNCH], (100, 9e8), "中午最后一分钟要一直更新")
        live.add(at("10:02:00"), {SH: quote(103, 9e8, date=YESTERDAY)})
        self.assertNotIn(32, live.today[SH].minutes, "还停在昨天的行情不要")

    def test_a_minute_is_only_booked_near_its_start(self) -> None:
        live = alang_tape.LiveTape(LOG)
        live.date = TODAY
        live.add(at("10:00:40"), {SH: quote(100, 5e8)})
        self.assertEqual((live.today[SH].minutes, live.last[SH]), ({}, 100), "晚了 40 秒，价格能用，成交额不能当成整点的")
        live.add(at("10:01:02"), {SH: quote(100, 6e8, clock="10:00:51")})
        self.assertEqual(live.today[SH].minutes, {}, "行情自己的时间还是上一分钟的")
        live.add(at("10:01:05"), {SH: quote(100, 7e8, clock="10:01:03")})
        self.assertEqual(live.today[SH].minutes, {31: (100, 7e8)})
        live.add(at("10:02:30"), {SH: quote(90, 7e8, clock="10:01:03")})
        self.assertEqual(live.last[SH], 100, "停住了的旧行情不要")

    def test_seconds_since_the_open(self) -> None:
        got = [alang_tape._ticks(c) for c in ("09:25:03", "09:30:05", "11:30:08", "12:10:00", "13:00:05", "14:57:03", "14:59:50", "15:00:20")]
        self.assertEqual(got, [0, 5, 7200, 7200, 7205, 14220, 14220, 14220])

    def test_reading_during_trading_leaves_out_the_running_minute(self) -> None:
        live = self.live(until="10:07")
        self.assertTrue(live.update(at("10:06:30")))
        self.assertEqual(max(live.today[SH].minutes), slot("10:06"), "10:07 那一行还没走完，留着会少算一截成交")
        self.assertEqual(max(live.today[SH].volumes), slot("10:06"))

    def live(self, until: str = "10:00") -> alang_tape.LiveTape:
        """行情源全是假的；``self.quotes`` 是报价，``self.source`` 是分钟线给到几点。"""
        self.source, self.quotes = until, {c: quote(101, 1e9) for c in facts.CODES}
        for target in (
            patch.object(facts, "fetch_days", side_effect=lambda c, *a: [day(TODAY, 100, until=self.source), day(YESTERDAY, 100)]),
            patch.object(facts, "fetch_daily", return_value=bars([100] * 30)),
            patch.object(alang_tape, "fetch_shares", return_value={}),
            patch.object(alang_tape, "fetch_night", return_value=1.0),
            patch.object(facts, "fetch_bars", return_value=[]),
            patch.object(market_data, "fetch_quotes", side_effect=lambda *a, **k: (self.quotes, "")),
        ):
            target.start()
            self.addCleanup(target.stop)
        return alang_tape.LiveTape(LOG)

    def test_a_lost_minute_is_filled_in(self) -> None:
        live = self.live()
        self.assertTrue(live.update(at("10:00:40")))
        self.source = "10:03"  # 断了一分多钟
        self.assertTrue(live.update(at("10:02:30")))
        self.assertEqual(sorted(live.today[SH].minutes)[-3:], [slot("10:00"), slot("10:01"), slot("10:02")])
        with patch.object(facts, "fetch_days", side_effect=OSError("down")):
            self.assertTrue(live.update(at("10:04:30")), "补不上也不影响盯着")

    def test_a_source_that_hangs_does_not_stop_the_watching(self) -> None:
        live, free = self.live(), threading.Event()
        self.addCleanup(free.set)
        self.assertTrue(live.update(at("10:00:01")))
        fetch = facts.fetch_days.side_effect

        def hang(code: str) -> list[Day]:
            free.wait(5)
            return fetch(code)

        self.source = "10:03"  # 10:03 那一行还没走完
        with patch.object(facts, "fetch_days", side_effect=hang) as days, patch.object(alang_tape, "ASIDE_SEC", 0.05), patch.object(alang_tape, "RETRY_SEC", 0.0):
            start = time.monotonic()
            for clock in ("10:02:30", "10:02:33", "10:03:01"):  # 断了一分多钟
                self.assertTrue(live.update(at(clock)), "分钟线没回来，照样看盘")
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertNotIn(slot("10:01"), live.today[SH].minutes)
            self.assertLessEqual(days.call_count, alang_tape.WORKERS, "同一样东西一次只取一份")
            self.source = "10:09"
            free.set()
            for _ in range(200):
                if live._arrived.qsize():
                    break
                time.sleep(0.01)
            self.assertTrue(live.update(at("10:03:04")))
        self.assertEqual(sorted(live.today[SH].minutes)[-3:], [slot("10:01"), slot("10:02"), slot("10:03")])
        self.assertEqual(live.today[SH].minutes[slot("10:03")], (101, 1e9), "10:03 用的是整点那一下的行情，不是取的时候还没走完的那一行")

    def test_a_gap_at_noon_is_filled_without_reading_everything_again(self) -> None:
        live = self.live(until="11:20")
        self.assertTrue(live.update(at("11:20:01")))
        self.source = "13:05"
        self.assertTrue(live.update(at("13:05:02")))
        lost = [s for s in range(slot("11:21"), slot("13:05")) if s not in live.today[SH].minutes]
        self.assertEqual((lost, facts.fetch_daily.call_count), ([], len(alang_tape.WITH_DAILY)))

    def test_quotes_that_stand_still_are_not_the_present(self) -> None:
        live = self.live()
        self.quotes = {c: quote(101, 1e9, clock="10:00:01") for c in facts.CODES}
        self.assertEqual([live.update(at(c)) for c in ("10:00:03", "10:00:58", "10:01:04")], [True, True, False])
        self.assertEqual(live.why, "上证的行情停住了，63 秒没动")
        self.quotes = {c: quote(101, 1e9, clock="10:01:06") for c in facts.CODES}
        self.assertTrue(live.update(at("10:01:07")))
        del self.quotes[T170]
        self.assertEqual([live.update(at(c)) for c in ("10:01:40",)], [True])
        self.quotes = {c: quote(101, 1e9, clock="10:02:20") for c in facts.CODES if c != T170}
        self.assertFalse(live.update(at("10:02:21")), "只少了 170，也没法盯")
        self.assertIn("170", live.why)

    def test_an_outage_is_one_line_in_the_log(self) -> None:
        live = self.live()
        with self.assertLogs(logging.getLogger("tape-log"), "INFO") as logs, patch.object(alang_tape.time, "monotonic") as clock:
            live.logger = logging.getLogger("tape-log")
            with patch.object(facts, "fetch_days", side_effect=OSError("down")):
                for clock.return_value in range(1000, 1600, 3):
                    live.update(at("10:00:00"))
            clock.return_value = 1700
            self.assertTrue(live.update(at("10:00:00")))
        self.assertEqual([r.getMessage()[:14] for r in logs.records], ["AI 阿狼：行情没取到 分钟", "AI 阿狼：31 项行情没取", "AI 阿狼：行情接上了"][:3])

    def test_quarter_hour_bars_come_from_the_source_or_are_made(self) -> None:
        live = alang_tape.LiveTape(LOG)
        live.date, live.today = TODAY, {DAGUANG: day(TODAY, 100, line({"09:30": 0, "09:45": 3}), until="09:46")}
        with patch.object(facts, "fetch_bars", return_value=[]) as fetch:
            live.close_bars(at("09:44:59"))
            fetch.assert_not_called()
            live.close_bars(at("09:45:02"))
        made = live.bars[DAGUANG][-1]
        self.assertEqual((made.at, round(made.close, 2)), ("202612240945", 103.0))
        real = Bar("202612240945", 100, 102.9, 103.1, 99.9)
        with patch.object(facts, "fetch_bars", return_value=[real]) as fetch:
            live.close_bars(at("09:45:05"))
            live.close_bars(at("09:45:08"))
            self.assertEqual(fetch.call_count, 2, "两只各取一次，取到就不再取")
        self.assertEqual(live.bars[DAGUANG], [real])
        running = Bar("202612241000", 102.9, 103, 103, 102)  # 09:46 去取，行情源把正在走的这根也给了
        with patch.object(facts, "fetch_bars", return_value=[real, running]):
            live._real.clear()
            live.close_bars(at("09:46:00"))
        with patch.object(facts, "fetch_bars", return_value=[real, Bar("202612241000", 102.9, 99, 103, 98)]):
            live.close_bars(at("10:00:02"))
        self.assertEqual(live.bars[DAGUANG][-1].close, 99, "没走完的时候取的那份，不能当成收完的")

    def test_all_bars_of_the_day_are_made_when_the_source_has_none(self) -> None:
        live = self.live(until="10:46")
        self.assertTrue(live.update(at("10:46:00")))  # 盘中重启，15 分钟线一根都取不到
        self.assertEqual([b.at[8:] for b in live.bars[DAGUANG]], ["0945", "1000", "1015", "1030", "1045"])

    def test_missing_data_waits_and_never_raises(self) -> None:
        live = alang_tape.LiveTape(LOG)
        with patch.object(facts, "fetch_days", side_effect=OSError("down")) as fetch:
            self.assertFalse(live.update(at("10:00:00")))
            count = fetch.call_count
            self.assertFalse(live.update(at("10:00:03")))
            self.assertEqual(fetch.call_count, count, "刚失败过，隔一会儿再试")

    def test_a_holiday_is_not_read_again_every_time(self) -> None:
        live = alang_tape.LiveTape(LOG)
        stale = {c: quote(101, 1e9, date=YESTERDAY) for c in facts.CODES}
        with patch.object(facts, "fetch_days", return_value=[day(YESTERDAY, 100)]) as days, patch.object(facts, "fetch_daily", return_value=bars([100] * 30)), patch.object(alang_tape, "fetch_shares", return_value={}), patch.object(
            alang_tape, "fetch_night", return_value=1.0
        ), patch.object(facts, "fetch_bars", return_value=[]), patch.object(market_data, "fetch_quotes", return_value=(stale, "")), patch.object(alang_tape.time, "monotonic") as clock:
            for clock.return_value in range(1000, 1240, 3):  # 四分钟
                self.assertFalse(live.update(at("10:00:00")))
            self.assertIn("可能休市", live.why)
            clock.return_value, days.return_value = 1600, [day(TODAY, 100, until="10:10"), day(YESTERDAY, 100)]
            stale.update({c: quote(101, 1e9) for c in facts.CODES})
            self.assertEqual(days.call_count, len(facts.CODES))
            self.assertTrue(live.update(at("10:10:01")), "过几分钟再看一次，原来只是行情源慢了")
            self.assertEqual(len(live.today[SH].minutes), 41, "前面那 40 分钟补上了")

    def test_reads_everything_then_only_quotes(self) -> None:
        live = self.live()
        self.assertTrue(live.update(at("10:01:00")))
        self.assertTrue(live.update(at("10:01:03")))
        self.assertEqual(facts.fetch_days.call_count, len(facts.CODES))
        t = live.at(at("10:01:03"), [])
        self.assertEqual((facts.price_now(t, SH), t.before[SH][0].date, t.night[0]), (101, YESTERDAY, ("纳斯达克", 1.0)))


# ---------------------------------------------------------------- 规矩和模型的回答


RULES = {
    "until": "2026-12-23",
    "rules": [
        {"id": "R2", "topic": "量", "if": "11 点到 500 亿", "then": "做半导体", "phase": "反弹", "says": [{"q": "11点到500E", "at": "2026-12-22 10:00", "src": "#2800"}]},
        {"id": "R1", "topic": "做T", "if": "二次缩量不过高", "then": "T 出", "phase": "", "says": [{"q": "缩量不过前高 那就果断走", "at": "2026-08-04 10:00", "src": "#53"}, {"q": "后来又说", "at": "2026-12-23 14:00", "src": "#2850"}]},
    ],
    "words": [{"word": "大光", "means": "中际旭创", "at": "2026-01-12"}],
    "core": {"t_sell": ["R1", "R9"]},
    "board": [
        {"name": "量", "if": [{"m": "vol_gap", "op": ">=", "v": 500}], "to": "13:00", "quote": {"q": "11点到500E", "at": "2026-12-24 10:02", "src": "#2874"}},
        {"name": "下午的量", "if": [{"m": "vol_gap", "op": ">=", "v": 1200}], "from": "13:00", "quote": {"q": "1点那一拨到1200E", "at": "2026-12-24 10:02", "src": "#2874"}},
        {"kind": "t_buy", "name": "缩转放", "if": [{"m": "vol_turn", "op": "=", "v": "缩转放"}], "quote": {"q": "开始放量的时候快速T入", "at": "2026-11-23 11:25", "src": "#2164"}},
        {"kind": "t_sell", "name": "二次不过高", "if": [{"m": "t_second", "op": "=", "v": "是"}], "quote": {"q": "缩量不过前高 那就果断走", "at": "2026-08-04 10:00", "src": "#53"}},
        {"kind": "t_sell", "bought": True, "name": "跌破买入时的最低", "if": [{"m": "t_stop", "op": "=", "v": "是"}], "quote": {"q": "设置一个新低附近止损出去这笔就行", "at": "2026-09-01 13:26", "src": "#699"}},
        {"kind": "t_no", "name": "今天的做T已经做过一次", "if": [{"m": "t_open", "op": "=", "v": "买卖都做完了"}], "quote": {"q": "一天就一次 做最确认的那一次", "at": "2026-10-23 13:22", "src": "#1378"}},
        {"kind": "risk", "name": "大光新低", "if": [{"m": "dg_new_low", "op": "=", "v": "是"}], "note": "新低会触发套保。他减的是题材。", "quote": {"q": "这里新低肯定会触发套保行情", "at": "2026-12-23 13:20", "src": "#2838"}},
        {"name": "坏的", "if": [{"m": "nope", "op": ">=", "v": 1}], "quote": {"q": "x", "at": "", "src": ""}},
    ],
    "trades": [{"at": "2026-12-23 10:45", "what": "做T卖出 170", "price": 0.758, "scene": "第二次冲高没过前高", "src": "#2844"}],
    "traps": [{"id": "#2879", "part": "放转缩", "why": "他后来承认了", "at": "2026-12-24 11:45"}],
}
POSTS = [{"pid": 7, "id": "#2874", "when": "2026-12-24 10:02", "text": "11点前要到500E 1点那一拨到1200E", "ask": "要多少量"}]


def book(before: str = "") -> ai.Book:
    path = Path(tempfile.mkdtemp()) / "rules.json"
    path.write_text(json.dumps(RULES, ensure_ascii=False), encoding="utf-8")
    return ai.load_book(LOG, path, before)


def answer(**change) -> str:
    base = {
        "look": "量在放，大光没稳。", "say": "量还差 80 亿，等。", "t": "等", "buy": "没到", "miss": "大光没站稳",
        "plans": [{"if": [{"m": "vol_gap", "op": ">=", "v": 500}], "by": "11:00", "do": "做半导体的 T", "else": "不做", "cite": "R2"}],
        "cite": ["R2", "#2874"], "odd": [],
    }
    return json.dumps({**base, **change}, ensure_ascii=False)


class TestAnswers(unittest.TestCase):
    def parse(self, text: str, clock: str = "10:20:00", values: dict | None = None):
        return ai.parse_view(text, book(), POSTS, values or {"vol_gap": 420, "t_price": 0.732}, at(clock))

    def test_rules_file(self) -> None:
        b = book()
        self.assertEqual(([r.id for r in b.rules], b.until, b.core, [x["name"] for x in b.board]), (["R2", "R1"], "2026-12-23", {"t_sell": ["R1"]}, ["量", "下午的量", "缩转放", "二次不过高", "跌破买入时的最低", "今天的做T已经做过一次", "大光新低"]))
        text = ai.rules_text(b)
        self.assertLess(text.index("R1 ["), text.index("R2 ["), "按说话的先后排")
        self.assertIn("做T卖点：R1", text)
        self.assertIn("12-23 10:45 做T卖出 170 0.758（#2844）。盘面：第二次冲高没过前高", text)
        early = book("2026-09-01")
        self.assertEqual([[s["q"] for s in r.says] for r in early.rules], [["缩量不过前高 那就果断走"]], "回放时看不到后来才说的话")
        self.assertEqual(early.trades, [])
        self.assertEqual(ai.load_book(LOG, Path("/nonexistent")).rules, [])

    def test_a_post_written_backwards_carries_a_warning(self) -> None:
        text = ai.posts_text([{"id": "#2879", "when": "2026-12-24 11:25", "text": "放转缩的时候买", "ask": ""}], book())
        self.assertIn("故意写反", text)

    def test_a_good_answer(self) -> None:
        view, notes = self.parse(answer())
        self.assertEqual(notes, [])
        self.assertEqual((view["t"], view["buy"], view["cite"], view["plans"][0]["by"]), ("等", "没到", ["R2", "#2874"], "11:00"))
        self.assertNotIn("doubt", view)
        self.assertEqual(ai.plan_text(view["plans"][0]), "11:00 前两市成交比昨天同一时刻多 500 亿以上")
        self.assertEqual(ai.quote_of("R1", book(), POSTS)["q"], "缩量不过前高 那就果断走")

    def test_conditions_read_like_plain_words(self) -> None:
        for metric, op, value, text in (
            ("vol_gap", ">=", 500, "两市成交比昨天同一时刻多 500 亿以上"),
            ("vol_gap", "<=", 300, "两市成交比昨天同一时刻多不到 300 亿"),
            ("vol_gap", "<=", -300, "两市成交比昨天同一时刻少 300 亿以上"),
            ("vol_gap", ">=", 0, "两市成交不比昨天同一时刻少"),
            ("vol_fade", ">=", 15, "两市放转缩之后连着缩量 15 分钟"),
            ("vol_turn", "=", "缩转放", "两市缩转放"),
            ("vol_5m", ">=", 1, "两市最近 5 分钟成交不比昨天同一段少"),
            ("vol_5m", "<=", 0.8, "两市最近 5 分钟成交不到昨天同一段的 0.8 倍"),
            ("dg_price", ">=", 400, "大光价格到 400 元"),
            ("dg_pct", ">=", 0, "大光翻红"),
            ("t_pct", "<=", -3, "170 跌到 -3%"),
            ("t_pct", ">=", -1, "170 回到 -1% 以上"),
            ("t_pct", "<=", 1.5, "170 回落到 +1.5% 以下"),
            ("dg_avg", ">=", 0, "大光站上日均线"),
            ("t_avg", "<=", -0.5, "170 比日均线低 0.5%以上"),
            ("t_top", "<=", -3, "170 从今天最高点回落 3%"),
            ("dg_top", ">=", -1, "大光离今天最高点不到 1%"),
            ("t_low", ">=", 3, "170 从今天最低点涨上来 3%"),
            ("t_low", "<=", 0, "170 创今天新低"),
            ("t_floor", "<=", 0, "170 还在创今天新低"),
            ("t_line", "=", "刚站上", "170 刚站上日均线"),
            ("lead", "=", "大光", "大光自己主动拉"),
            ("lead", "!=", "大光", "不是：大光自己主动拉"),
            ("t_second", "=", "是", "170 缩量二次不过高"),
            ("dg_new_low", "=", "否", "大光没破前 20 天最低"),
            ("dg_hold", ">=", 3, "大光在日均线上方站稳 3 根 15 分钟线"),
        ):
            self.assertEqual(ai.cond_text({"m": metric, "op": op, "v": value}), text)

    def test_every_choice_has_its_own_words(self) -> None:
        for metric in facts.METRICS:
            self.assertEqual(set(ai._WORDS.get(metric.id, {})), set(metric.choices), metric.id)

    def test_deadlines_fall_on_the_end_of_a_bar(self) -> None:
        plan = json.loads(answer())["plans"][0]
        got = [self.parse(answer(plans=[{**plan, "by": by}]))[0]["plans"][0]["by"] for by in ("11:47", "10:50", "13:00", "14:55", "15:20", "尾盘")]
        self.assertEqual(got, ["13:15", "11:00", "13:15", "15:00", "", ""])

    def test_long_words_are_cut_at_a_stop_and_his_words_stay_his(self) -> None:
        view, _ = self.parse(answer(look="快到我说的11点500E，大光没稳。", say="先等量。" + "再看看大光能不能站稳，" * 12))
        self.assertEqual(view["look"], "快到他说的11点500E，大光没稳。")
        self.assertTrue(view["say"].endswith("站稳。") and len(view["say"]) <= 90, view["say"])

    def test_the_prompt_lists_what_a_condition_may_use(self) -> None:
        system, user = (m["content"] for m in ai.build_messages(book(), POSTS, "盘面", None))
        self.assertIn("t_turn＝170 量能拐点（缩转放/放转缩/放量砸/没有）", system)
        self.assertIn("还没有", user)
        view = {"at": "2026-12-24 10:12:00", "say": "可以T。", "t": "可以买", "buy": "没到", "plans": []}
        self.assertIn("10:12 做T：可以买（当时 170 0.737）", ai.last_text(view, [{"at": "10:12", "head": "做T：可以买", "price": 0.737}]))

    def test_plans_need_a_known_condition_a_basis_and_not_be_met_already(self) -> None:
        good = json.loads(answer())["plans"][0]
        plans = [{**good, "if": [{"m": "nope", "op": ">=", "v": 1}]}, {**good, "cite": "R77"}, {**good, "do": ""}, {**good, "if": [{"m": "vol_gap", "op": ">=", "v": 400}]}, {**good, "by": "10:00"}]
        view, notes = self.parse(answer(plans=plans))
        self.assertEqual([(p["by"], p["else"]) for p in view["plans"]], [("", "")], "时限已经过了的，只留条件")
        self.assertEqual(len(notes), 4)

    def test_numbers_must_come_from_somewhere(self) -> None:
        self.assertNotIn("doubt", self.parse(answer(say="0.732 先等，差 80 亿。"))[0])
        self.assertTrue(self.parse(answer(say="跌到 0.688 再买。"))[0]["doubt"])

    def test_how_far_the_volume_is_off_comes_from_the_program(self) -> None:
        """「量差1200亿」读起来像只差 1200 亿，其实是要比昨天多 1200 亿，现在还少 830 亿。"""
        b = book()
        for item in b.board[:2]:
            item["kind"] = "buy"
        for miss, gap, clock, text in (
            ("量差1200亿，大光没站稳3个15分钟", -830, "14:30:00", "量要比昨天同一时刻多1200亿，现在少830亿，大光没站稳3个15分钟"),
            ("大光没站稳，量还差 626 亿", -126, "10:20:00", "大光没站稳，量要比昨天同一时刻多500亿，现在少126亿"),
            ("两市还差380亿才到500亿", 120, "10:20:00", "量要比昨天同一时刻多500亿，现在多120亿"),
            ("大光量还差15亿", -126, "10:20:00", "大光量还差15亿"),
            ("量没到500亿", -48, "10:20:00", "量没到500亿"),
        ):
            view = ai.parse_view(answer(miss=miss, say="先等。"), b, POSTS, {"vol_gap": gap}, at(clock))[0]
            self.assertEqual((view["miss"], "doubt" in view), (text, False), msg=miss)
        self.assertEqual(ai.volume_gap("量差1200亿", b, {}, "14:30"), "量差1200亿", "没有数字就不动")

    def test_never_speaks_as_if_he_traded(self) -> None:
        self.assertIsNone(self.parse(answer(say="狼大刚才加仓了，跟。"))[0])

    def test_broken_answers(self) -> None:
        for text in ("", "好的", "{", answer(t="满仓"), answer(say="")):
            self.assertIsNone(self.parse(text)[0], msg=text)

    def test_t_calls_need_one_of_his_points_to_hold(self) -> None:
        b, say = book(), answer(t="可以买", say="可以T。", plans=[])
        got = {turn: ai.parse_view(say, b, POSTS, {"vol_gap": 420, "vol_turn": turn}, at("10:20:00"))[0]["t"] for turn in ("缩转放", "没有")}
        self.assertEqual(got, {"缩转放": "可以买", "没有": "等"})
        self.assertIn("做T买点｜缩转放：到了（现在 缩转放）", ai.board_text(b, {"vol_turn": "缩转放"}, "10:20"))
        last = lambda step: ai.board_text(b, {"t_second": "是", "t_open": step}, "10:20").splitlines()[-1]  # noqa: E731
        self.assertIn("今天有没有接过不用你管", last("没有"))
        self.assertTrue(last("上午的").endswith("t 写「该卖了」"))
        self.assertNotIn("t 写", last("卖了没接回"), "今天提醒过了")
        b.board.append({"kind": "t_no", "name": "放量下跌", "if": [{"m": "t_pct", "op": "<", "v": 0}], "quote": {"q": "x", "at": "", "src": ""}})
        view, notes = ai.parse_view(say, b, POSTS, {"vol_turn": "缩转放", "t_pct": -4.0}, at("10:20:00"))
        self.assertEqual((view["t"], len(notes)), ("等", 1), "他说过这时候不能做")

    def test_buying_needs_the_volume_and_one_more(self) -> None:
        b = book()
        b.board = [
            {"kind": "buy", "must": True, "name": "量够", "if": [{"m": "vol_gap", "op": ">=", "v": 500}], "quote": {}},
            {"kind": "buy", "name": "大光主动", "if": [{"m": "lead", "op": "=", "v": "大光"}], "quote": {}},
        ]
        got = [ai.against(b, {"vol_gap": gap, "lead": lead}, "10:00", "加仓") for gap, lead in ((400, "大光"), (600, "都没有"), (600, "大光"))]
        self.assertEqual(got, ["量够没到", "他说过的买入或加仓条件一条都没到", ""])
        view, _ = ai.parse_view(answer(t="可以买", buy="到了", say="可以T，也可以加。", plans=[]), b, POSTS, {"vol_gap": 600, "lead": "大光"}, at("10:20:00"))
        self.assertEqual((view["t"], view["say"]), ("等", "他说过的做T买点条件一条都没到，等。买入条件到了。"), "只改掉站不住的那一半")

    def test_holding_or_waiting_is_decided_by_the_program(self) -> None:
        got = [ai.parse_view(answer(t=t, plans=[]), book(), POSTS, {"t_open": step}, at("10:20:00"))[0]["t"] for t, step in (("等", "上午的"), ("拿着", "没有"), ("可以买", "下午的"), ("拿着", "买卖都做完了"))]
        self.assertEqual(got, ["拿着", "等", "拿着", "等"])

    def test_it_never_tells_to_reduce(self) -> None:
        cut = {"for": "减仓", "if": [{"m": "vol_fade", "op": ">=", "v": 15}], "by": "", "do": "继续减仓防守", "else": "", "cite": "R2"}
        view, notes = self.parse(answer(say="大光破前低，先减一些。量不够，等，底仓不用减。", plans=[cut]))
        self.assertEqual((view["say"], view["plans"], len(notes)), ("大光破前低，量不够，等，底仓不用减。", [], 2))
        self.assertEqual(self.parse(answer(say="先减仓。", plans=[]))[0]["say"], "条件没到，等。")
        said = [{"pid": 9, "id": "#2900", "when": "2026-12-24 10:03", "text": "半导体这里要减一点", "ask": ""}]  # 他自己刚说的，引了才能照说
        view, notes = ai.parse_view(answer(say="他说半导体要减一点。", cite=["#2900"], plans=[{**cut, "cite": "#2900"}]), book(), POSTS + said, {}, at("10:20:00"))
        self.assertEqual((view["say"], [p["for"] for p in view["plans"]], notes), ("他说半导体要减一点。", [""], []))

    def test_what_counts_as_telling_to_reduce(self) -> None:
        for text in ("大光守不住就先减一些", "量不够就先减仓", "不行就减仓", "仓位减半", "降低仓位", "可以减点仓位", "先出一半底仓", "站不上400就该减了", "底仓减三成防套保"):
            self.assertEqual(ai.no_cut(text), "", text)
        for text in ("两市量比昨天减一半", "底仓不用减", "他没说过要减仓", "没必要减仓", "别急着减仓", "抛压要减弱才行", "做T的仓位出掉", "别卖底仓", "涨3个点就T出"):
            self.assertEqual(ai.no_cut(text), text)
        view, _ = self.parse(answer(look="大光破位，先减仓。量在缩。", miss="先减仓再说", plans=[{**json.loads(answer())["plans"][0], "else": "没到就减一些"}]))
        self.assertEqual((view["look"], view["miss"], view["plans"][0]["else"]), ("大光破位，量在缩。", "", ""), "依据、差什么、过点怎么办，也都要看")

    def test_answers_in_odd_shapes(self) -> None:
        plan = json.loads(answer())["plans"][0]
        for change in ({"cite": 8}, {"cite": True}, {"odd": 1}, {"plans": 1}, {"plans": "无"}, {"plans": [{**plan, "if": 5}]}, {"plans": [{**plan, "if": [{"m": "vol_gap", "op": ">=", "v": 10**400}]}]}):
            self.assertEqual(self.parse(answer(**change))[0]["t"], "等", change)
        self.assertEqual(self.parse(answer(cite="R2", plans=plan))[0]["cite"], ["R2"], "只写了一个，没写成一列，也认")

    def test_nothing_is_bought_in_the_closing_auction(self) -> None:
        got = [ai.against(book(), {"vol_turn": "缩转放", "t_second": "是", "t_open": "没有"} if act == "T出" else {"vol_turn": "缩转放", "t_second": "否", "vol_gap": 1300}, clock, act) for clock in ("14:56", "14:57") for act in ("T进", "T出")]
        self.assertEqual(got, ["", "", "已经是收盘竞价", ""])

    def test_a_fixed_slip_in_the_json_is_mended(self) -> None:
        for wrong in ('">=", "v": 500', '">=": 500'):
            text = answer().replace('"op": ">=", "v": 500', wrong)
            self.assertNotIn('"op"', text)
            self.assertEqual(self.parse(text)[0]["plans"][0]["if"], [{"m": "vol_gap", "op": ">=", "v": 500.0}])

    def test_sold_but_not_bought_back_is_half_done(self) -> None:
        b = book()
        got = [ai.against(b, {"vol_turn": "缩转放", "t_second": second, "t_open": step}, "13:14", act) for step in ("没有", facts.SOLD, facts.DONE) for act, second in (("T进", "否"), ("T出", "是"))]
        self.assertEqual(got, ["", "", "", "做T的卖出今天提醒过了，等低位接回", "今天的做T已经做过一次，他说过这时候不做T", "今天的做T已经做完一次"])

    def test_no_buy_while_the_sell_point_holds(self) -> None:
        self.assertEqual(ai.against(book(), {"vol_turn": "缩转放", "t_second": "是"}, "13:14", "T进"), "买了马上就到卖点（二次不过高）")

    def test_what_counts_at_the_close_is_not_reached_before(self) -> None:
        b = book()
        b.board = [{"kind": "buy", "name": "三天不出新低", "if": [{"m": "dg_days", "op": ">=", "v": 3}], "quote": {"q": "x", "at": "", "src": ""}}]
        got = [(ai.points(b, {"dg_days": 5}, c, "buy"), ai.against(b, {"dg_days": 5}, c, "加仓")) for c in ("10:00", "14:50")]
        self.assertEqual(got, [([], "他说过的买入或加仓条件一条都没到"), (["三天不出新低"], "")])
        self.assertIn("没到（现在 5 天，收盘才算数）", ai.board_text(b, {"dg_days": 5}, "10:00"))

    def test_reversed_posts_are_shown_but_not_used(self) -> None:
        view, _ = self.parse(answer(odd=["#2874", "#9"], cite=["#2874", "R2"]))
        self.assertEqual((view["odd"], view["cite"]), (["#2874"], ["R2"]))

    def test_thinking_switch(self) -> None:
        sent = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read1(self, size):
                return next(self.parts, b"")

        def fake(req, **kw):
            sent.append(json.loads(req.data))
            resp = Resp()
            resp.parts = iter([b"\n", b'{"choices": [{"message": {"content": "{}"}, ', b'"finish_reason": "stop"}], "usage": {"prompt_tokens": 5}}'])
            return resp

        with patch.object(ai.server_security, "safe_urlopen", side_effect=fake):
            ai.ask_model({"base_url": "https://api.deepseek.com/v1", "api_key": "k"}, [])
            ai.ask_model({"base_url": "https://api.deepseek.com/v1", "api_key": "k"}, [], think="low")
            ai.ask_model({"base_url": "https://example.com/v1", "api_key": "k"}, [], think="low")
        self.assertEqual([(b.get("thinking"), b.get("reasoning_effort")) for b in sent], [({"type": "disabled"}, None), (None, "low"), (None, None)])
        self.assertEqual([b.get("response_format") for b in sent], [{"type": "json_object"}] * 3)

        def busy(req, **kw):  # 忙的时候一直发空行吊着
            resp = Resp()
            resp.parts = iter(lambda: b"\n", None)
            return resp

        with patch.object(ai.server_security, "safe_urlopen", side_effect=busy), patch.object(ai.time, "monotonic", side_effect=range(0, 1000, 3)), self.assertRaisesRegex(RuntimeError, "等了 40 秒"):
            ai.ask_model({"api_key": "k"}, [])


FAST = {"live_base_url": "https://api.fireworks.ai/inference/v1", "live_api_key": "fk", "live_model": "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"}


class TestFireworks(unittest.TestCase):
    """这家的连接一直开着，发的东西先压一压。"""

    def setUp(self) -> None:
        self.made, self.sent, self.script, self.clock = [], [], [], 1000.0
        test = self

        class Conn:
            def __init__(self, netloc: str, timeout: float) -> None:
                self.closed = False
                test.made.append(self)

            def request(self, method: str, path: str, data: bytes, headers: dict) -> None:
                test.sent.append((path, data, headers))

            def getresponse(self) -> Any:
                got = test.script.pop(0) if test.script else (200, b'{"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 9}}')
                if isinstance(got, Exception):
                    raise got
                parts = iter([got[1]]) if isinstance(got[1], bytes) else got[1]
                return SimpleNamespace(status=got[0], reason="x", headers={}, will_close=len(got) > 2, read1=lambda size: next(parts, b""))

            def close(self) -> None:
                self.closed = True

        self.line = ai.Line()
        for target in (
            patch.object(ai.http.client, "HTTPSConnection", Conn),
            patch.object(ai, "_LINE", self.line),
            patch.object(ai.server_security, "validate_outbound_url"),
            patch.object(ai.urllib_request, "getproxies", return_value={}),
            patch.object(ai.time, "monotonic", side_effect=lambda: self.clock),
        ):
            target.start()
            self.addCleanup(target.stop)

    def ask(self, **kw: Any) -> ai.Reply:
        return ai.ask_model({k[5:]: v for k, v in FAST.items()}, [{"role": "user", "content": "量"}], **kw)

    def test_how_it_is_asked(self) -> None:
        reply = self.ask()
        path, data, headers = self.sent[0]
        body = json.loads(gzip.decompress(data))
        self.assertEqual((path, headers["Content-Encoding"], headers["Authorization"]), ("/inference/v1/chat/completions", "gzip", "Bearer fk"))
        self.assertEqual((body["model"], body["reasoning_effort"], body["temperature"]), (FAST["live_model"], "none", 0.2))
        self.assertNotIn("response_format", body)
        self.assertTrue(headers["x-session-affinity"])
        self.assertEqual((reply.text, reply.finish, reply.model, reply.usage), ("{}", "stop", FAST["live_model"], {"prompt_tokens": 9}))
        self.ask(think="low")
        self.assertEqual(json.loads(gzip.decompress(self.sent[1][1]))["reasoning_effort"], "low")

    def test_the_connection_is_used_again(self) -> None:
        self.ask()
        self.clock += 180
        self.ask()
        self.assertEqual(len(self.made), 1)
        self.clock += 301
        self.ask()
        self.assertEqual((len(self.made), self.made[0].closed), (2, True), "闲太久的不用，发了也是干等")

    def test_a_connection_that_was_dropped_is_opened_again(self) -> None:
        self.ask()
        self.script = [ConnectionResetError("gone")]
        self.assertEqual(self.ask().text, "{}")
        self.assertEqual((len(self.made), len(self.sent)), (2, 3))

    def test_a_new_connection_that_fails_is_an_error(self) -> None:
        self.script = [ConnectionResetError("gone")]
        with self.assertRaises(RuntimeError):
            self.ask()
        self.assertEqual(len(self.sent), 1)

    def test_no_answer_is_not_asked_twice(self) -> None:
        self.ask()
        self.script = [TimeoutError("timed out")]
        with self.assertRaises(RuntimeError):
            self.ask()
        self.assertEqual((len(self.sent), self.made[0].closed), (2, True), "等到头了就算了，再问一遍又要等一遍")

    def test_errors_say_what_is_wrong(self) -> None:
        self.script = [(401, b'{"error": {"message": "The API key you provided is invalid."}}')]
        with self.assertRaisesRegex(RuntimeError, "HTTP 401: The API key you provided is invalid."):
            self.ask()
        self.ask()
        self.assertEqual(len(self.made), 1, "说错了话，连接还是好的")

    def test_a_connection_the_other_side_closes_is_not_kept(self) -> None:
        self.script = [(200, b'{"choices": []}', "close")]
        self.ask()
        self.ask()
        self.assertEqual(len(self.made), 2)

    def test_blank_lines_do_not_keep_it_waiting(self) -> None:
        def blanks() -> Any:
            while True:
                self.clock += 1
                yield b"\n"

        self.script = [(200, blanks())]
        with self.assertRaisesRegex(RuntimeError, "等了 6 秒还没答完"):
            self.ask(total=6.0)
        self.assertLess(self.clock, 1010)
        self.assertTrue(self.made[0].closed)

    def test_through_a_proxy_it_goes_the_usual_way(self) -> None:
        ai.urllib_request.getproxies.return_value = {"https": "http://127.0.0.1:1"}
        with patch.object(ai.server_security, "safe_urlopen", side_effect=OSError("proxy")) as usual, self.assertRaises(RuntimeError):
            self.ask()
        self.assertEqual((usual.call_count, self.made), (1, []))


class TestShippedRules(unittest.TestCase):
    """仓库里真正用的那份规矩。"""

    def test_everything_in_it_can_be_used(self) -> None:
        raw, shipped = json.loads(ai.RULES_PATH.read_text(encoding="utf-8")), ai.load_book()
        self.assertEqual((len(shipped.rules), len(shipped.board)), (len(raw["rules"]), len(raw["board"])), "有条件认不出来，或者格式不对")
        self.assertTrue(all(shipped.core[k] for k in ("t_buy", "t_sell", "t_no", "buy", "risk")))
        said = {s["q"] for r in shipped.rules for s in r.says}
        self.assertEqual([b["name"] for b in shipped.board if b["quote"]["q"] not in said], [])

    def test_his_words_written_in_the_code_are_really_his(self) -> None:
        shipped = ai.load_book()
        said = [(s["src"], s["q"]) for r in shipped.rules for s in r.says]
        for text in (aw.NOT_BOUGHT, aw.BACK, aw.CHASING, *(b.get("note", "") for b in shipped.board)):
            for quote, src in re.findall(r"「([^」]+)」（(#\d+)）", text):
                self.assertTrue(any(src == s and quote in q for s, q in said), f"{src} 里没有「{quote}」")


    def test_the_trial_was_run_with_the_rules_in_use(self) -> None:
        """规矩改了要重跑 tools/alang_replay.py，不然成绩单说的是旧规矩。"""
        tested, judged = json.loads(alang_score.TESTED_PATH.read_text(encoding="utf-8")), set(aw.AlangWatch(LOG, Path(tempfile.mkdtemp()) / "a.json")._judged())
        self.assertEqual({h["k"] for h in tested["hits"]} - judged, set())
        self.assertTrue(0 < tested["usual"]["涨"] < 1 and 0 < tested["usual"]["跌"] < 1 and tested["usual"]["加"])
        self.assertTrue(all(r["how"] and r["end_price"] and tested["from"] <= r["date"] <= r["end_date"] <= tested["to"] for r in tested["rounds"]))

    def test_what_is_only_for_the_page_never_reaches_the_model(self) -> None:
        shipped = ai.load_book()
        for part in (shipped.size, shipped.lines):
            self.assertTrue(part["note"] and all(q["q"] and re.fullmatch(r"2026-\d\d-\d\d \d\d:\d\d", q["at"]) and q["src"] for q in part["quotes"]))
        asked = json.dumps(ai.build_messages(shipped, [], "盘面", None, []), ensure_ascii=False)
        self.assertNotIn(shipped.size["note"], asked)
        self.assertNotIn(shipped.lines["note"], asked)
        early = ai.load_book(before="2026-12-24")
        self.assertEqual((early.size, early.lines), ({}, {}), "只用某天以前的话去回放时，不给这两样")


# ---------------------------------------------------------------- 成绩单


class TestScore(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(tempfile.mkdtemp()) / "score.json"
        self.score = self.make()

    def make(self, **tested: Any) -> alang_score.Score:
        file = self.path.with_name("tested.json")
        file.write_text(json.dumps(tested), encoding="utf-8")
        return alang_score.Score(self.path, LOG, tested=file)

    def close(self, date: str, price: float) -> None:
        self.score.see(at("15:00:03", date), price, set(), set())

    def rounds(self) -> list[tuple]:
        return [(r["first"], r["date"][8:], r["price"], r.get("end_date", "")[8:], r.get("end_price"), r["how"]) for r in self.score.doc["rounds"]]

    def test_buy_first_or_sell_first(self) -> None:
        self.score.start("买", at("10:00:00"), 1.0)
        self.assertEqual(alang_score.gain(self.score.finish("买", at("13:30:00"), 1.03)), 3.0)
        self.score.start("卖", at("10:00:00", "2026-12-25"), 1.02)
        self.assertEqual(alang_score.gain(self.score.finish("卖", at("11:00:00", "2026-12-25"), 1.0)), 2.0, "卖得比接回来贵才算赚")
        self.assertEqual(self.rounds(), [("买", "24", 1.0, "24", 1.03, "叫卖"), ("卖", "25", 1.02, "25", 1.0, "接回")])
        self.assertIsNone(self.score.finish("买", at("14:00:00", "2026-12-25"), 1.0), "没有要卖的那一笔")

    def test_a_sale_that_was_never_bought_back_ends_at_the_close(self) -> None:
        self.score.start("卖", at("10:00:00"), 1.0)
        self.close(TODAY, 1.05)
        self.close(TODAY, 1.04)  # 收盘价还会跳一下
        self.score.new_day(False)
        self.close("2026-12-25", 0.9)
        self.assertEqual(self.rounds(), [("卖", "24", 1.0, "24", 1.04, "收盘")])
        self.assertEqual(alang_score.total(self.score.doc["rounds"], "卖"), {"name": "先卖后接回", "n": 1, "won": 0, "sum": -3.85, "worst": {"gain": -3.85, "date": TODAY}})

    def test_a_buy_is_followed_until_it_is_sold_or_given_up(self) -> None:
        self.score.start("买", at("14:00:00"), 1.0)
        self.close(TODAY, 0.99)
        self.score.new_day(True)
        self.assertEqual(alang_score.total(self.score.doc["rounds"], "买")["n"], 0, "没走完的不算")
        self.close("2026-12-25", 0.98)
        self.score.new_day(False)
        self.close("2026-12-28", 0.5)
        self.assertEqual(self.rounds(), [("买", "24", 1.0, "25", 0.98, "收盘")], "不再盯的那天，按最后一次收盘算")

    def test_selling_an_old_one_and_buying_it_back_are_two(self) -> None:
        self.score.start("买", at("14:00:00"), 1.0)
        self.score.new_day(True)
        self.score.finish("买", at("09:50:00", "2026-12-25"), 1.04)
        self.assertEqual(alang_score.gain(self.score.finish("卖", at("10:30:00", "2026-12-25"), 1.0)), 4.0)
        self.assertEqual(self.rounds(), [("买", "24", 1.0, "25", 1.04, "叫卖"), ("卖", "25", 1.04, "25", 1.0, "接回")])

    def test_a_sale_nobody_heard_of_does_not_end_it(self) -> None:
        self.score.start("买", at("14:00:00"), 1.0)
        self.score.finish("买", at("14:30:00"), 0.9)
        self.score.reopen(TODAY, "14:00")
        self.close(TODAY, 0.95)
        self.score.new_day(True)
        self.score.finish("买", at("10:00:00", "2026-12-25"), 1.1)
        self.assertEqual(self.rounds(), [("买", "24", 1.0, "25", 1.1, "叫卖")])
        self.score.start("买", at("10:00:00", "2026-12-28"), 1.0)
        self.score.finish("买", at("10:30:00", "2026-12-28"), 0.9)
        self.score.reopen("2026-12-28", "10:00")
        self.score.new_day(False)
        self.assertEqual((self.rounds()[1], alang_score.total(self.score.doc["rounds"], "买")["n"]), (("买", "28", 1.0, "", None, "收盘"), 1), "没记到收盘价的，不算数")

    def test_adding_is_kept_five_days_and_counts_once_a_day(self) -> None:
        days = ["2026-12-24", "2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"]
        self.score.start("加", at("10:00:00", days[0]), 1.0)
        self.score.start("加", at("13:00:00", days[0]), 1.2)
        for i, d in enumerate(days):
            self.score.new_day(False)
            self.close(d, 1 + i / 100)
        self.assertEqual(self.rounds(), [("加", "24", 1.0, "31", 1.05, "收盘")])

    def test_a_condition_counts_from_the_moment_it_has_held(self) -> None:
        see = lambda clock, price, on, held: self.score.see(at(clock), price, {"a"} if on else set(), {"a"} if held else set())  # noqa: E731
        see("10:00:00", 1.0, True, False)
        self.assertEqual(self.score.doc["hits"], [])
        see("10:00:09", 1.0, True, True)
        see("10:10:00", 1.01, False, False)
        see("10:20:00", 1.01, True, True)  # 隔得太近，还是那一次
        see("10:30:00", 1.02, False, False)
        see("11:20:00", 1.0, True, True)
        see("11:29:00", 1.0, True, True)
        self.score = self.make()  # 重启过，条件一直到着的，不当成又来了一次
        see("13:10:00", 0.98, True, True)
        see("13:20:00", 0.99, True, True)
        self.score = self.make()
        see("14:30:00", 0.97, True, True)
        self.assertEqual([(h["slot"], h["price"], h["half"]) for h in self.score.doc["hits"]], [(slot("10:00"), 1.0, 2.0), (slot("11:20"), 1.0, -1.0)], "半小时后按开着盘的分钟数，中午不算")
        self.assertEqual([alang_score.tally(self.score.doc["hits"], "a", want) for want in ("涨", "跌")], [{"n": 2, "right": 1}] * 2)

    def test_a_gap_in_the_quotes_leaves_the_half_hour_out(self) -> None:
        self.score.see(at("10:00:00"), 1.0, {"a"}, {"a"})
        self.score.see(at("10:41:00"), 1.1, {"a"}, {"a"})
        self.assertIsNone(self.score.doc["hits"][0]["half"])
        self.assertEqual(alang_score.tally(self.score.doc["hits"], "a", "涨"), {"n": 0, "right": 0})

    def test_better_than_any_other_moment(self) -> None:
        self.assertEqual([alang_score.verdict(*x) for x in ((19, 19, 0.5), (47, 30, 0.56), (47, 34, 0.56), (47, 19, 0.56))], ["次数太少", "和随便挑差不多", "比随便挑准", "不如随便挑"])

    def test_what_the_push_and_the_page_say(self) -> None:
        self.assertEqual(self.score.line("买"), "", "一笔都没有的不说")
        one = lambda price, end, date: {"first": "买", "date": date, "at": "10:00", "price": price, "how": "叫卖", "end_date": date, "end_at": "11:00", "end_price": end}  # noqa: E731
        self.score = self.make(days=40, **{"from": "2026-11-02", "to": "2026-12-25"}, usual={"涨": 0.4, "跌": 0.5, "加": 2.5},
                               rounds=[one(1.0, 1.01, "2026-11-03"), one(1.0, 0.97, "2026-11-04")], hits=[{"k": "a", "date": "2026-11-03", "slot": 9, "price": 1.0, "half": -0.1}] * 20)  # fmt: skip
        self.assertEqual(self.score.line("买"), "战绩（先买后卖）：上线前拿 40 天行情试跑 2 笔，赚 1 笔，合计 -2.0%。")
        self.score.start("买", at("10:00:00"), 1.0)
        self.score.finish("买", at("10:30:00"), 1.02)
        self.assertEqual(self.score.line("买"), "战绩（先买后卖）：上线前拿 40 天行情试跑 2 笔，赚 1 笔，合计 -2.0%；上线后 1 笔，赚 1 笔，合计 +2.0%。")
        self.close(TODAY, 1.0)
        self.score.tested["rounds"].append({**one(1.0, 1.03, "2026-11-05"), "first": "加", "how": "收盘"})
        self.score.start("卖", at("14:00:00"), 1.0)
        self.close(TODAY, 1.01)
        self.assertEqual([r["at"] for r in self.score.page({})["rounds"]], ["14:00", "10:00"], "新的在前")
        self.score.doc["rounds"].pop()
        self.assertEqual(self.score.line("加"), "战绩（买入条件到了）：上线前拿 40 天行情试跑 1 笔，赚 1 笔，拿 5 天平均 +3.0%（随便哪天买，平均也有 +2.5%）。")
        page = self.score.page({"a": {"kind": "t_sell", "name": "甲"}})
        self.assertEqual((page["since"], page["days"], [r["gain"] for r in page["rounds"]], page["sums"][0]["n"], page["tested"]["sums"][0]["worst"], page["add"][:10]), (TODAY, 1, [2.0], 1, {"gain": -3.0, "date": "2026-11-04"}, "战绩（买入条件到了）"))
        self.assertEqual(page["conds"], [{"name": "甲", "want": "跌", "word": "比随便挑准", "tested": {"n": 20, "right": 20, "any": 10}, "live": {"n": 0, "right": 0}}])


class TestReplay(unittest.TestCase):
    """拿以前的行情试跑：5 分钟线补成分钟线，截到某一刻只看得到那一刻以前的。"""

    def history(self) -> alang_replay.History:
        ends = [facts.clock_of(s) for s in (*range(5, 121, 5), *range(126, 242, 5))]
        row = lambda date, i, end: {"day": f"{date} {end}:00", "open": str(1 + i / 100), "close": str(1 + (i + 1) / 100), "high": str(1.02 + i / 100), "low": str(0.99 + i / 100), "volume": "50000", "amount": "500000"}  # noqa: E731
        rows = [row(date, i, end) for date in (YESTERDAY, TODAY) for i, end in enumerate(ends)] + [row("2026-12-25", i, end) for i, end in enumerate(ends[:9])]
        daily = [[YESTERDAY, "1", "1.48", "1.5", "0.9", "1"], [TODAY, "1", "1.48", "1.5", "0.9", "1"]]
        with patch.object(alang_replay, "five_minutes", return_value=rows), patch.object(market_data, "fetch_daily_kline_rows", return_value=daily):
            got = alang_replay.read(T170)
        path = Path(tempfile.mkdtemp()) / "q.pickle"
        path.write_bytes(pickle.dumps({T170: got}))
        return alang_replay.History(path)

    def test_a_day_out_of_five_minute_bars(self) -> None:
        history = self.history()
        self.assertEqual(history.dates, [YESTERDAY, TODAY], "没走完的那天不要")
        t = history.at(at("13:05:30"), [])
        now = t.today[T170]
        self.assertEqual((now.prev_close, max(now.minutes), len(now.minutes), [d.date for d in t.before[T170]], [b.at for b in t.daily[T170]]), (1.48, slot("13:05"), 127, [YESTERDAY], [YESTERDAY]))
        self.assertEqual([round(now.minutes[slot(c)][0], 4) for c in ("09:30", "09:33", "09:35", "11:30", "13:00", "13:05")], [1.0, 1.006, 1.01, 1.24, 1.24, 1.25])
        self.assertEqual([round(now.minutes[slot(c)][1]) for c in ("09:33", "11:30", "13:00", "13:05")], [300000, 12000000, 12000000, 12500000])
        self.assertAlmostEqual(now.volumes[slot("13:05")], 25 * 500)
        bar = t.bars[T170][-1]
        self.assertEqual((bar.at, bar.open, bar.close, round(bar.high, 2), round(bar.low, 2)), (f"{TODAY.replace('-', '')}1130", 1.21, 1.24, 1.25, 1.2))

    def test_any_moment_of_the_day(self) -> None:
        history = self.history()
        self.assertEqual(alang_replay.usual(history, [TODAY]), {"涨": 1.0, "跌": 0.0, "加": 0.0})
        with patch.object(alang_score, "KEEP_DAYS", 1):
            self.assertAlmostEqual(alang_replay.usual(history, [YESTERDAY, TODAY])["加"], 20.9, delta=0.1, msg="1 元匀速涨到 1.48 元，每一刻买的都拿到收盘：1.48 × ln 1.48 ÷ 0.48")
        clocks = [f"{c:%H:%M:%S}" for c in alang_replay.clocks(TODAY, timedelta(minutes=30))]
        self.assertEqual(clocks, ["09:30:00", "10:00:00", "10:30:00", "11:00:00", "11:30:00", "13:00:00", "13:30:00", "14:00:00", "14:30:00", "15:00:00"])


# ---------------------------------------------------------------- 盘中循环


class FakeTape:
    """每一刻的数字由测试直接给。"""

    def __init__(self) -> None:
        self.values: dict = {"vol_gap": 420, "t_price": 1.0, "t_pct": 0.5, "dg_price": 380.0, "dg_pct": 1.0, "lead": "都没有"}
        self.values.update({"vol_turn": "缩转放", "t_second": "否", "dg_new_low": "否"})  # 做T买的条件到着，卖的没到
        self.ok, self.closed, self.daily, self.today = True, False, {}, {}

    def update(self, now: datetime) -> bool:
        return self.ok

    def at(self, now: datetime, bursts: list) -> Tape:
        self.tape = Tape(now, self.today, daily=self.daily)
        return self.tape


class LoopCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tape, self.asked, self.replies, self.slow = FakeTape(), [], [], 2.0
        self.path = Path(tempfile.mkdtemp()) / "alang_ai.json"
        self.watch = self.make()
        for target in (patch.object(facts, "measure", side_effect=lambda t: dict(self.tape.values)), patch.object(facts, "describe", return_value="盘面")):
            target.start()
            self.addCleanup(target.stop)

    def fresh(self) -> None:
        """从头再来，前面的记录都不要。"""
        self.path = Path(tempfile.mkdtemp()) / "alang_ai.json"
        self.watch = self.make()

    def make(self) -> aw.AlangWatch:
        return aw.AlangWatch(LOG, self.path, tape=self.tape, ask=self.ask, book=book(), inline=True)

    def ask(self, cfg: dict, messages: list) -> ai.Reply:
        self.asked.append(self.clock)
        got = self.replies.pop(0) if self.replies else answer(plans=[])
        if isinstance(got, Exception):
            raise got
        return ai.Reply(got, self.slow, {"prompt_tokens": 20000, "prompt_cache_hit_tokens": 18000, "completion_tokens": 300}, "stop")

    def run_loop(self, start: str, end: str, posts: list | None = None, step: int = 3, key: str = "k") -> list[aw.Alert]:
        now, out = at(start), []
        while now <= at(end):
            self.clock = f"{now:%H:%M:%S}"
            out += self.watch.step(now, {"api_key": key}, posts or [], [])
            now += timedelta(seconds=step)
        return out


class TestLoop(LoopCase):
    def test_asks_after_the_first_minute_then_every_three(self) -> None:
        self.run_loop("09:29:00", "09:38:00")
        self.assertEqual(self.asked, ["09:31:00", "09:34:00", "09:37:00"])

    def test_looks_again_early_when_something_changes(self) -> None:
        self.run_loop("10:00:00", "10:00:30")
        self.tape.values["lead"] = "大光"
        self.run_loop("10:00:33", "10:01:30")
        self.assertEqual(self.asked, ["10:00:00", "10:01:00"], "两次之间至少隔一分钟")

    def test_a_t_point_does_not_wait_a_full_minute(self) -> None:
        self.tape.values["vol_turn"] = "没有"
        self.run_loop("10:00:00", "10:00:06")
        self.tape.values["vol_turn"] = "缩转放"
        self.run_loop("10:00:09", "10:00:40")
        self.assertEqual(self.asked, ["10:00:00", "10:00:09"])
        self.tape.values["vol_turn"] = "没有"
        self.run_loop("10:01:12", "10:01:15")
        self.tape.values["vol_turn"] = "缩转放"
        self.run_loop("10:01:15", "10:01:30")
        self.assertEqual(self.asked[2:], ["10:01:12", "10:01:18"], "刚问过的，隔几秒再问")

    def test_a_new_post_of_his_is_looked_at(self) -> None:
        self.run_loop("10:00:00", "10:01:00")
        self.run_loop("10:01:03", "10:01:30", [{"pid": 9, "lou": 2900, "post_date": "2026-12-24 10:01", "body_text": "先T出来", "quote_text": "别人问的"}])
        self.assertEqual(self.asked, ["10:00:00", "10:01:03"])
        self.assertEqual(self.watch.doc["posts"][0], {"pid": 9, "id": "#2900", "when": "2026-12-24 10:01", "text": "先T出来", "ask": "别人问的"})

    def test_nothing_without_a_key_or_outside_trading(self) -> None:
        self.run_loop("10:00:00", "10:05:00", key="")
        self.run_loop("11:31:00", "12:59:00", step=60)
        self.assertEqual(self.asked, [])

    def test_acting_needs_two_looks_that_agree(self) -> None:
        self.replies = [answer(plans=[], t="可以买"), answer(plans=[], t="可以买", say="缩转放，可以T。")]
        alerts = self.run_loop("10:00:00", "10:00:12")
        self.assertEqual([a.title for a in alerts], ["[AI阿狼] 做T：可以买"])
        for word in ("缩转放", "11点到500E", "12-22 10:00 #2800", "170 1.000 元（+0.50%）", "不是他本人"):
            self.assertIn(word, alerts[0].body)
        self.assertEqual(len(self.asked), 2)

    def test_one_look_that_changes_its_mind_is_not_an_alert(self) -> None:
        self.replies = [answer(plans=[], t="可以买"), answer(plans=[], t="等")]
        self.assertEqual(self.run_loop("10:00:00", "10:00:12"), [])
        self.assertEqual((self.watch.doc["view"]["t"], len(self.asked)), ("等", 2))

    def test_the_same_thing_is_not_said_again_until_the_other_side(self) -> None:
        buy, wait, sell = (answer(plans=[], t=t) for t in ("可以买", "等", "该卖了"))
        self.replies = [buy, buy, wait, buy, buy, sell, sell, buy, buy]
        alerts = self.run_loop("10:00:00", "10:08:00")  # 买点一直到着，模型又说了两次「可以买」
        self.tape.values["t_second"] = "是"
        titles = [a.title[7:] for a in alerts + self.run_loop("10:08:03", "10:16:00")]
        self.assertEqual(titles, ["做T：可以买", "做T：该卖了"], "他一天只做一次T，卖完当天不再叫买")
        self.assertEqual([v["t"] for v in self.watch.doc["views"]], ["可以买", "拿着", "拿着", "拿着", "该卖了", "等", "等", "等"])

    def test_a_sale_without_a_buy_is_only_on_the_page(self) -> None:
        """2026-12-28：没叫过买就叫卖，试跑 24 次合计亏 13.8%，不再推手机。"""
        self.tape.values["t_second"], self.tries = "是", []
        self.replies = [answer(plans=[], t="该卖了", say="二次不过高，先出。")] * 3 + [answer(plans=[])] * 2 + [answer(plans=[], t="该卖了")] * 40
        with patch.object(ai, "build_messages", wraps=ai.build_messages) as asked:
            self.assertEqual(self.phone("10:00:00", "11:29:57", lambda c: False), [])
        self.assertEqual({tuple(c.args[4]) for c in asked.call_args_list}, {()}, "没推的，也不跟模型说提醒过")
        self.assertEqual([(e["at"], e["head"], e["quiet"]) for e in self.watch.doc["log"]], [("10:00", "做T：低位接过的，该卖了", True)], "一天写一次")
        self.assertEqual((self.watch.values["t_open"], self.watch.doc["ticket"]), ("没有", None), "没人听到，不算做过T")
        view = self.watch.payload(at("11:29:58"), {"api_key": "k"})["view"]
        self.assertEqual((view["t"], self.watch.brief(at("11:29:58"))["t"]), ("低位接过的，该卖了",) * 2)
        for word in ("只写在网页上，不推手机", "没有抄底进去的人没有做T的资格"):
            self.assertIn(word, view["note"])

    def test_a_buy_after_a_sale_on_the_page_is_a_new_one(self) -> None:
        self.tape.values.update({"t_second": "是", "t_low": 2.0})
        self.tries, self.replies = [], [answer(plans=[], t="该卖了")] * 2
        self.assertEqual(self.phone("10:00:00", "10:00:12", lambda c: False), [])
        self.tape.values.update({"t_second": "否", "t_price": 0.98})
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
        ((_, title, body),) = self.phone("10:03:00", "10:05:00", lambda c: False)
        self.assertEqual(title, "做T：可以买")
        self.assertIn("止损看 0.961", body, "是新买的一笔，照样盯")
        self.assertNotIn("过卖", body, "手机上没说过卖，也就不提")
        self.assertEqual(self.watch.payload(at("10:05:03"), {"api_key": "k"})["view"]["t"], "拿着")
        self.tape.values["t_second"] = "是"
        ((_, title, body),) = self.phone("10:05:03", "11:29:57", lambda c: False)
        self.assertEqual((title, "没接过别拿底仓" in body), ("做T：该卖了", False))
        self.assertEqual(self.watch.values["t_open"], facts.DONE, "一天就这一次")
        self.assertEqual([(r["first"], r["at"], r["price"], r["how"], r["end_price"]) for r in self.watch.score.doc["rounds"]], [("卖", "10:00", 1.0, "接回", 0.98), ("买", "10:03", 0.98, "叫卖", 0.98)], "网页上说过的那次卖，成绩单里照样记")

    def test_a_buying_point_next_to_a_sale_on_the_page(self) -> None:
        steady = {"kind": "buy", "name": "大光站稳", "if": [{"m": "dg_hold", "op": ">=", "v": 3}], "quote": {"q": "站稳三个十五分钟", "at": "2026-12-20 10:00", "src": "#2700"}}
        both = answer(plans=[], t="该卖了", buy="到了", say="T的先出，大光站稳可以加。", cite=["R1"])
        for before in ([], [answer(plans=[], t="该卖了")] * 2):  # 两样一起到的，和先说了卖、后来买入条件才到的
            with self.subTest(len(before)):
                self.fresh()
                self.watch.book.board.append(steady)
                self.tape.values.update({"t_second": "是", "dg_hold": 0 if before else 3})
                self.replies = [*before, *[both] * 9]
                alerts = self.run_loop("10:00:00", "10:00:12")
                self.tape.values["dg_hold"] = 3
                (add,) = alerts + self.run_loop("10:00:15", "10:04:00")
                self.assertEqual((add.title, add.body.split("\n")[0]), ("[AI阿狼] 买入条件到了", "买入条件到了。"))
                self.assertIn("（12-20 10:00 #2700）：「站稳三个十五分钟」", add.body)
                for word in ("先出", "底仓去卖"):
                    self.assertNotIn(word, add.body)
                self.assertEqual([(e["head"], e["quiet"]) for e in self.watch.doc["log"]], [("做T：低位接过的，该卖了", True), ("买入条件到了", False)])

    def bought_the_day_before(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
        self.next_day("14:30:00", "14:30:12", YESTERDAY)
        self.assertEqual(self.watch.doc["ticket"]["date"], YESTERDAY)

    def sell_then_buy(self, *more: str) -> list[aw.Alert]:
        """昨天叫买的那一笔，今天 10:00 叫卖，10:03 又叫买；``more`` 是模型后面还怎么答。"""
        self.bought_the_day_before()
        self.tape.values.update({"t_second": "是", "t_low": 0.1})
        self.replies = [answer(plans=[], t="该卖了")] * 2
        alerts = self.run_loop("10:00:00", "10:00:12")
        self.tape.values.update({"t_second": "否", "t_price": 0.97})
        self.replies = [answer(plans=[{"for": "T出", "if": [{"m": "t_low", "op": ">=", "v": 3}], "by": "", "do": "这笔先出", "else": "", "cite": "R1"}], t="可以买")] * 2 + list(more)
        return alerts + self.run_loop("10:03:00", "10:03:12")

    def test_buying_back_ends_the_t(self) -> None:
        """2026-12-25 11:28：刚叫了接回，25 秒后破了新低，又叫「该卖了」。"""
        sold, back = self.sell_then_buy()
        self.assertEqual([a.title[7:] for a in (sold, back)], ["做T：该卖了", "做T：卖掉的，可以接回"])
        self.assertIn("\n今天 10:00 提醒过卖，这句是说给那时候卖了的人的", back.body)
        self.assertNotIn("止损看", back.body, "接回就算做完，不盯了")
        page = self.watch.payload(at("10:03:13"), {"api_key": "k"})
        self.assertEqual((self.watch.values["t_open"], self.watch.doc["ticket"], page["bought"], page["plans"]), (facts.DONE, None, None, []), "不当成新买的一笔，等着卖的预案也作废")
        self.assertEqual((page["view"]["t"], self.watch.brief(at("10:03:13"))["t"]), ("可以接回", "可以接回"))
        self.assertTrue(page["view"]["note"].startswith("今天 10:00 提醒过卖"))
        self.replies = [answer(plans=[], t="该卖了", say="破了新低，出。")] * 200
        self.tape.values.update({"t_price": 0.95, "t_low": 0.0, "t_second": "是"})  # 破了接回时的最低，别的卖点也到了，模型也说卖
        self.assertEqual(self.run_loop("10:03:15", "11:30:00") + self.run_loop("13:00:00", "14:59:57"), [])
        self.assertEqual(self.watch.payload(at("14:59:58"), {"api_key": "k"})["view"]["t"], "等")

    def test_the_day_after_buying_back_starts_afresh(self) -> None:
        self.sell_then_buy()
        self.replies = [answer(plans=[], t="可以买")] * 9
        self.assertEqual([a.title[7:] for a in self.next_day("09:31:00", "09:33:00")], ["做T：可以买"])

    def test_selling_what_was_bought_before_and_buying_it_back(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
        self.run_loop("14:30:00", "14:30:12")
        self.tape.values["t_second"], self.replies = "是", [answer(plans=[], t="该卖了")] * 2
        alerts = self.next_day("09:31:00", "09:32:00")
        self.tape.values["t_second"], self.replies = "否", [answer(plans=[], t="可以买")] * 99
        alerts += self.next_day("09:32:03", "11:00:00")
        self.assertEqual([a.title[7:] for a in alerts], ["做T：该卖了", "做T：卖掉的，可以接回"])
        self.assertEqual((self.watch.values["t_open"], self.watch.doc["ticket"]), (facts.DONE, None))

    def test_buying_back_is_known_after_a_long_log_and_a_restart(self) -> None:
        self.bought_the_day_before()
        self.tape.values["t_second"], self.replies = "是", [answer(plans=[], t="该卖了")] * 2
        self.run_loop("10:00:00", "10:00:12")
        self.watch.doc["log"] = []  # 卖的那条被挤掉了
        self.watch._save()
        self.watch, self.tape.values["t_second"], self.replies = self.make(), "否", [answer(plans=[], t="可以买")] * 2
        alerts = self.run_loop("10:03:00", "10:03:12")
        self.assertEqual(([a.title[7:] for a in alerts], self.watch.doc["ticket"]), (["做T：卖掉的，可以接回"], None))

    def test_a_break_down_is_a_warning_once_a_day(self) -> None:
        self.replies = [answer(plans=[{"for": "看", "if": [{"m": "dg_new_low", "op": "=", "v": "是"}], "by": "", "do": "防套保", "else": "", "cite": "R2"}])]  # 模型也在等这个
        self.run_loop("13:01:00", "13:01:30")
        self.tape.values["dg_new_low"] = "是"
        self.assertEqual(self.run_loop("13:01:33", "13:01:39"), [], "先看是不是一跳就回去")
        alerts = self.run_loop("13:01:42", "14:30:00")  # 不等模型，也只说一次
        self.assertEqual([(a.title, a.urgent) for a in alerts], [("[AI阿狼] 小心：大光新低", False)])
        self.assertTrue(alerts[0].body.startswith("新低会触发套保。他减的是题材。\n他的原话（12-23 13:20 #2838）"))
        self.assertEqual([r["name"] for r in self.watch.payload(at("14:30:03"), {})["risk"]], ["大光新低"])
        self.tape.values["dg_new_low"] = "否"
        self.run_loop("14:30:06", "14:30:09")
        self.assertEqual(self.watch.payload(at("14:30:12"), {})["risk"], [])

    def test_keeps_an_eye_on_the_t_it_called(self) -> None:
        self.tape.values["t_low"] = 2.0  # 1.0 元，比当天最低高 2%
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("10:00:00", "10:00:12")
        names = lambda: [b["name"] for b in self.watch.payload(at("10:00:13"), {})["board"]]  # noqa: E731
        self.assertEqual({k: self.watch.values[k] for k in ("t_open", "t_gain", "t_stop")}, {"t_open": "上午的", "t_gain": 0.0, "t_stop": "否"})
        self.assertIn("跌破买入时的最低", names())
        self.assertEqual(self.watch.payload(at("10:00:13"), {})["bought"], {"date": TODAY, "at": "10:00", "price": 1.0, "gain": 0.0, "stop": 0.9804}, "规矩里没有涨够几个点的，就只有止损")
        self.replies = [answer(plans=[], t="该卖了")] * 2
        self.tape.values.update({"t_price": 0.979, "vol_turn": "没有"})
        titles = [a.title for a in self.run_loop("10:00:15", "10:00:45")]
        self.assertEqual((titles, self.asked[2]), (["[AI阿狼] 做T：该卖了"], "10:00:15"), "跌破了马上就问")
        self.assertEqual(self.watch.values["t_open"], "买卖都做完了", "提醒过卖，这一笔就结束了")
        self.assertNotIn("跌破买入时的最低", names())
        self.assertIsNone(self.watch.payload(at("10:00:50"), {})["bought"])

    def test_says_at_which_price_to_leave_the_t(self) -> None:
        self.watch.book.board.append({"kind": "t_sell", "bought": True, "name": "涨够了", "if": [{"m": "t_gain", "op": ">=", "v": 3}], "quote": {"q": "3个点左右都可以", "at": "2026-08-25 10:25", "src": "#484"}})
        self.tape.values["t_low"] = 2.0
        self.replies = [answer(plans=[], t="可以买")] * 2
        (buy,) = self.run_loop("10:00:00", "10:00:12")
        self.assertIn("\n止盈看 1.030（+3%，#484），止损看 0.980（买的时候的当天最低，放量跌破才走，#699）。\n", buy.body)
        got = self.watch.payload(at("10:00:13"), {})["bought"]
        self.assertEqual((got["goal"], got["stop"]), (1.03, 0.9804))
        self.tape.values["t_price"] = 1.03
        self.run_loop("10:00:15", "10:00:15")
        self.assertGreaterEqual(self.watch.values["t_gain"], 3, "到了这个价，他那条卖点就到")
        self.watch.book = ai.load_book()
        for price in (0.667, 0.7, 0.704, 0.715, 0.758, 1.234):
            goal = self.watch._exits({"price": price, "low": price})["goal"][0]
            gains = [round((p / price - 1) * 100, 2) for p in (goal - 0.001, goal)]
            self.assertTrue(gains[0] < 3 <= gains[1], (price, goal, gains))
        self.assertEqual(self.watch._exit_text({"price": 0.715, "low": 0.703}), "止盈看 0.737（+3%，#484），止损看 0.703（买的时候的当天最低，放量跌破才走，旧609）。")

    def test_the_t_it_called_is_kept_over_night_for_three_days(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("14:30:00", "14:30:12")
        seen = []
        for day in ("2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30"):
            self.clock = day
            self.watch.step(at("09:31:00", day), {"api_key": "k"}, [], [])
            seen.append((self.watch.values["t_open"], self.watch.values.get("t_days")))
        self.assertEqual(seen, [("前几天的", 1), ("前几天的", 2), ("前几天的", 3), ("没有", None)])

    def test_a_plan_that_sells_the_t_is_told_once(self) -> None:
        exit_plan = {"for": "T出", "if": [{"m": "t_stop", "op": "=", "v": "是"}], "by": "", "do": "这笔先出", "else": "", "cite": "R1"}
        self.tape.values["t_low"] = 2.0
        for first, text in (("拿着", "条件到了：170 跌破提醒买入时的当天最低。这笔先出"), ("该卖了", "量还差 80 亿，等。")):
            with self.subTest(first):
                self.fresh()
                self.tape.values["t_price"] = 1.0
                self.replies = [answer(plans=[exit_plan], t="可以买")] * 2 + [answer(plans=[], t=first)] + [answer(plans=[], t="该卖了")] * 4
                self.run_loop("10:00:00", "10:00:12")
                self.tape.values["t_price"] = 0.979
                titles = [a.title[7:] for a in self.run_loop("10:00:15", "10:08:00")]
                self.assertEqual(titles, ["做T：该卖了"], "预案和模型谁先说都行，只推一遍")
                self.assertEqual(self.watch.doc["log"][-1]["text"], text)
                self.assertIsNone(self.watch.doc["ticket"])
                self.assertEqual(self.watch.doc["view"]["t"], "等")

    def test_a_buy_that_has_already_run_up_says_do_not_chase(self) -> None:
        for name, cond in (("大光站稳", {"m": "dg_hold", "op": ">=", "v": 3}), ("大光缩量", {"m": "dg_full", "op": "<=", "v": 130})):
            self.watch.book.board.append({"kind": "buy", "name": name, "if": [cond], "quote": {"q": "x", "at": "", "src": ""}})
        self.tape.values.update({"dg_hold": 3, "t_pct": 2.44, "t_top": -0.6})
        self.replies = [answer(plans=[], buy="到了")] * 2
        alerts = self.run_loop("10:00:00", "10:00:12")
        self.assertEqual([a.title for a in alerts], ["[AI阿狼] 买入条件到了"])
        self.assertIn("\n他提过的买入条件，到了 1 个：大光站稳；没到：大光缩量。\n", alerts[0].body)
        self.assertIn("170 现在 +2.44%，离今天最高点 0.60%，别追高。他说「当你们选择追高进来之后", alerts[0].body)
        self.assertIn("别追高", self.watch.payload(at("10:00:13"), {})["view"]["note"])
        self.tape.values["t_pct"] = -0.5
        self.run_loop("10:00:15", "10:00:18")
        self.assertEqual(self.watch.payload(at("10:00:19"), {})["view"]["note"], "")

    def test_the_same_clue_in_another_mix_is_not_pushed_again(self) -> None:
        clue = lambda *more: {"for": "看", "if": [{"m": "vol_gap", "op": ">=", "v": 500}, *more], "by": "", "do": "看大光", "else": "", "cite": "R2"}  # noqa: E731
        self.replies = [answer(plans=[clue()]), answer(plans=[clue({"m": "lead", "op": "=", "v": "大光"})])]
        self.run_loop("10:00:00", "10:00:30")
        self.tape.values["vol_gap"] = 520
        self.assertEqual(len(self.run_loop("10:00:33", "10:00:45")), 1)
        self.tape.values["lead"] = "大光"
        self.assertEqual(self.run_loop("10:00:48", "10:00:57"), [])
        self.assertEqual([p["state"] for p in self.watch.doc["plans"]], ["到了"], "不推，页面上照样看得到")

    def test_a_plan_cannot_call_a_buy_he_would_not_make(self) -> None:
        plan = {"for": "T进", "if": [{"m": "vol_gap", "op": ">=", "v": 500}], "by": "", "do": "可以T进", "else": "", "cite": "R2"}
        self.tape.values["vol_turn"] = "没有"
        self.replies = [answer(plans=[plan])]
        self.run_loop("10:00:00", "10:00:30")
        self.tape.values["vol_gap"] = 600
        self.assertEqual(self.run_loop("10:00:33", "10:00:45"), [])
        self.assertEqual(self.asked[-1], "10:00:42", "不推，但是马上让模型重看")

    def test_his_sell_point_is_told_even_if_the_model_wants_to_hold(self) -> None:
        self.tape.values["t_low"] = 2.0
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着", say="拿着，再看看。")] * 5
        self.run_loop("10:00:00", "10:00:12")
        self.tape.values["t_price"] = 0.979  # 跌破了买入时的当天最低，模型还想拿
        alerts = self.run_loop("10:00:15", "10:03:00")
        self.assertEqual([a.title for a in alerts], ["[AI阿狼] 做T：该卖了"])
        self.assertIn("跌破买入时的最低。AI 想再拿一会儿，这条是程序按他的条件提醒的。", alerts[0].body)
        self.assertEqual((self.watch.doc["log"][-1]["at"], self.watch.doc["ticket"]), ("10:01", None))
        self.assertEqual(self.watch.payload(at("10:03:03"), {})["view"]["t"], "等")

    def test_his_sell_point_is_on_the_page_even_if_the_model_says_nothing(self) -> None:
        self.tape.values["t_second"] = "是"
        self.replies = [answer(plans=[], say="没接过，不卖。")] * 40  # 模型一直只写「等」
        self.assertEqual(self.run_loop("10:00:00", "10:01:00"), [])
        (entry,) = json.loads(self.path.read_text(encoding="utf-8"))["log"]
        self.assertEqual((entry["at"], entry["head"], entry["text"], entry["quiet"]), ("10:01", "做T：低位接过的，该卖了", "二次不过高。这条是程序按他的条件提醒的。", True), "没有要推的，也马上存下来")
        self.assertEqual(self.watch.payload(at("10:01:03"), {"api_key": "k"})["view"]["say"], entry["text"])
        self.watch = self.make()
        self.assertEqual((self.run_loop("10:01:03", "11:29:57"), len(self.watch.doc["log"]), len(self.watch.score.doc["rounds"])), ([], 1, 1), "重启过也不再写一遍")

    def test_a_plan_for_a_sale_nobody_bought_is_not_pushed(self) -> None:
        plan = {"for": "T出", "if": [{"m": "vol_gap", "op": ">=", "v": 500}], "by": "", "do": "低位接的先出", "else": "", "cite": "R1"}
        self.replies = [answer(plans=[plan])] * 9
        self.run_loop("10:00:00", "10:00:30")
        self.tape.values.update({"vol_gap": 520, "t_second": "是"})
        self.assertEqual(self.run_loop("10:00:33", "10:00:45"), [])
        self.assertEqual([(e["text"], e["quiet"]) for e in self.watch.doc["log"]], [("条件到了：两市成交比昨天同一时刻多 500 亿以上。低位接的先出", True)])

    def test_the_t_it_called_is_minded_when_the_model_is_away(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [OSError("down")] * 9
        self.run_loop("10:00:00", "10:00:12")
        self.tape.values["t_second"] = "是"
        alerts = self.run_loop("10:00:15", "10:06:00")
        self.assertEqual([(a.title, "AI 这会儿没答上来" in a.body) for a in alerts], [("[AI阿狼] 做T：该卖了", True), ("[AI阿狼] AI 没在答，判断先停了", False)])

    def test_when_the_model_stays_away_it_says_so_and_when_it_is_back(self) -> None:
        self.replies = [answer(plans=[])] + [RuntimeError("HTTP 402: Insufficient Balance")] * 4
        alerts = self.run_loop("10:00:00", "10:30:00")
        self.assertEqual([a.title[7:] for a in alerts], ["AI 没在答，判断先停了", "AI 又在答了"])
        self.assertIn("AI 账户余额不足", alerts[0].body)
        self.assertIn("提醒过买的那一笔，卖点到了照样叫", alerts[0].body)
        self.assertEqual([e["head"] for e in self.watch.doc["log"]], ["AI 没在答，判断先停了", "AI 又在答了"])

    def test_a_question_that_never_comes_back_is_given_up(self) -> None:
        self.replies = [answer(plans=[])]
        self.run_loop("10:00:00", "10:00:12")
        run, held = self.watch._run, []
        self.watch._run = lambda *job: held.append(job)
        self.run_loop("10:00:15", "10:03:48")
        self.assertEqual((len(held), self.watch.payload(at("10:03:48"), {"api_key": "k"})["problem"]), (1, "AI 没答上来（等了 45 秒没有回音），过一会儿再试，条件照盯"))
        self.watch._run = run
        self.run_loop("10:03:51", "10:05:00")
        self.assertEqual(self.asked[-1], "10:04:48")
        view = self.watch.doc["view"]
        self.replies = [answer(plans=[], say="早就过时的话。")]
        run(*held[0])
        self.run_loop("10:05:03", "10:05:09")
        self.assertEqual(self.watch.doc["view"], view, "放弃了的那次又答回来，不要")

    def test_a_slow_answer_is_not_used(self) -> None:
        self.replies, self.slow = [answer(plans=[], t="可以买")] * 9, 60.0
        self.assertEqual(self.run_loop("10:00:00", "10:02:00"), [])
        self.assertIsNone(self.watch.doc.get("view"))

    def test_an_answer_that_waited_for_this_side_is_still_used(self) -> None:
        self.replies = [answer(plans=[], say="先等。")]
        self.run_loop("10:00:00", "10:00:00")
        self.run_loop("10:00:50", "10:00:50")  # 模型两秒就答了，是这边卡了 50 秒才去拿
        self.assertEqual((self.watch.doc["view"]["say"], self.watch._errors), ("先等。", 0))

    def test_an_answer_nobody_can_read_does_not_stop_the_watching(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("10:00:00", "10:00:12")
        with patch.object(ai, "parse_view", side_effect=RuntimeError("odd")):
            self.run_loop("10:03:00", "10:03:12")
        self.assertIn("RuntimeError odd", self.watch._why)
        self.tape.values["t_second"] = "是"
        self.assertEqual([a.title for a in self.run_loop("10:03:15", "10:05:00")], ["[AI阿狼] 做T：该卖了"])

    def test_a_condition_that_went_away_while_it_was_answering(self) -> None:
        self.replies, self.slow = [answer(plans=[], t="可以买", say="可以T。")] * 2, 10.0
        self.run_loop("10:00:00", "10:00:15")
        self.tape.values["vol_turn"] = "没有"
        self.assertEqual(self.run_loop("10:00:18", "10:00:40"), [])
        self.assertEqual((self.watch.doc["view"]["t"], self.watch.doc["view"]["say"]), ("等", "他说过的做T买点条件一条都没到，等。"))

    def test_what_was_asked_before_the_break_does_not_count_after_it(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[])] * 9
        self.run_loop("11:30:24", "11:30:27")
        self.assertEqual(self.run_loop("13:00:00", "13:00:30"), [])

    def test_nothing_is_called_after_the_close(self) -> None:
        buy = {"for": "T进", "if": [{"m": "vol_gap", "op": ">=", "v": 500}], "by": "", "do": "可以T进", "else": "", "cite": "R2"}
        self.replies = [answer(plans=[buy])] * 9
        self.run_loop("14:55:00", "14:59:57")
        self.assertLess(self.asked[-1], "14:57")
        self.tape.values["vol_gap"] = 600
        self.assertEqual(self.run_loop("15:00:00", "15:00:40"), [])
        self.assertEqual((self.watch.doc["ticket"], self.watch.doc["log"]), (None, []))

    def test_a_deadline_at_the_close_does_not_make_it_ask_all_the_time(self) -> None:
        plan = {"for": "T出", "if": [{"m": "t_gain", "op": ">=", "v": 3}], "by": "15:00", "do": "涨够了，出", "else": "没出就拿着，等明天", "cite": "R1"}
        self.replies = [answer(plans=[plan], t="可以买")] * 2 + [answer(plans=[plan], t="拿着")] * 40
        self.run_loop("14:40:00", "14:59:57")
        self.assertEqual([c for c in self.asked if c >= "14:50"], ["14:50:03", "14:53:03", "14:56:03"], "还是三分钟一次")
        self.assertEqual([p["state"] for p in self.watch.doc["plans"]], ["等着"])

    def test_questions_keep_their_distance(self) -> None:
        self.replies = [answer()]
        self.run_loop("10:59:57", "11:00:30")  # 11:00 过点没到，可三秒前刚问过
        self.assertEqual(self.asked, ["10:59:57", "11:00:03"])

    def test_adding_is_said_once(self) -> None:
        steady = {"m": "dg_hold", "op": ">=", "v": 3}
        self.watch.book.board.append({"kind": "buy", "name": "大光站稳", "if": [steady], "quote": {"q": "x", "at": "", "src": ""}})
        plan = {"for": "加仓", "if": [steady], "by": "", "do": "可以加", "else": "", "cite": "R2"}
        more = {**plan, "if": [{"m": "vol_gap", "op": ">=", "v": 500}]}
        self.replies = [answer(plans=[plan, more])] + [answer(plans=[more], buy="到了")] * 40
        self.run_loop("10:00:00", "10:01:00")
        self.tape.values["dg_hold"] = 3  # 模型两遍说到了只要几秒，预案还在等条件站稳
        self.assertEqual([a.title for a in self.run_loop("10:01:03", "10:03:00")], ["[AI阿狼] 买入条件到了"])
        self.run_loop("10:03:03", "10:59:00", step=9)
        self.tape.values["vol_gap"] = 520
        self.assertEqual(self.run_loop("10:59:03", "10:59:15"), [], "隔了 45 分钟以上，可一直都是到了，换个理由不再说一遍")
        self.assertEqual(self.watch.doc["log"][-1]["at"], "10:01")


    def test_the_title_and_the_words_say_the_same(self) -> None:
        self.watch.book.board.append({"kind": "buy", "name": "大光站稳", "if": [{"m": "dg_hold", "op": ">=", "v": 3}], "quote": {"q": "x", "at": "", "src": ""}})
        self.tape.values["dg_hold"] = 3
        self.replies = [answer(plans=[], t="等", buy="到了"), answer(plans=[], t="可以买", buy="到了", say="可以加，也可以T。")]
        alerts = self.run_loop("10:00:00", "10:00:12")
        self.assertEqual([(a.title, a.body.split("\n")[0]) for a in alerts], [("[AI阿狼] 买入条件到了", "买入条件到了。")])

    def test_the_page_says_what_the_program_just_pushed(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], say="先拿着，等它涨。", t="拿着")] + [OSError("down")] * 9
        self.run_loop("10:00:00", "10:04:00")
        self.tape.values["t_second"] = "是"
        self.run_loop("10:04:03", "10:06:00")
        view = self.watch.payload(at("10:06:03"), {"api_key": "k"})["view"]
        self.assertEqual((view["t"], view["note"], view["quotes"][0]["src"]), ("该卖了", "", "#53"))
        self.assertTrue(view["say"].startswith("二次不过高。"))

    def test_a_t_from_yesterday_is_sold_without_the_note_for_others(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
        self.run_loop("14:30:00", "14:30:12")
        self.tape.values["t_second"] = "是"
        now, alerts = at("09:31:00", "2026-12-25"), []
        while now < at("09:33:00", "2026-12-25"):
            self.clock = f"{now:%H:%M:%S}"
            alerts += self.watch.step(now, {"api_key": "k"}, [], [])
            now += timedelta(seconds=3)
        self.assertEqual([a.title for a in alerts], ["[AI阿狼] 做T：该卖了"])
        self.assertNotIn("没接过别拿底仓", alerts[0].body)
        self.assertEqual(self.watch.payload(now, {"api_key": "k"})["view"]["note"], "")

    def test_a_long_holiday_is_not_counted(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("14:30:00", "14:30:12")
        self.tape.daily = {SH: [Bar(d, 1, 1, 1, 1) for d in ("2026-12-22", "2026-12-23", TODAY)]}  # 后面放了一周假
        self.clock = "after"
        self.watch.step(at("09:31:00", "2027-01-04"), {"api_key": "k"}, [], [])
        self.assertEqual((self.watch.values["t_open"], self.watch.values["t_days"]), ("前几天的", 1))

    def test_the_numbers_know_when_a_t_was_called(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("10:00:00", "10:00:03")
        self.assertEqual(self.tape.tape.bought, -1)
        self.run_loop("10:00:06", "10:00:12")
        self.assertEqual(self.tape.tape.bought, slot("10:00"))

    def test_an_outage_is_told_while_a_t_is_open(self) -> None:
        self.tape.ok = False
        self.assertEqual(self.run_loop("09:50:00", "09:59:57"), [], "手上没有做T，不用说")
        self.tape.ok = True
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("10:00:00", "10:00:12")
        self.tape.ok = False
        alerts = self.run_loop("10:06:00", "10:20:00")
        self.assertEqual([(a.title, a.urgent) for a in alerts], [("[AI阿狼] 行情断了，做T那笔没人盯", True)])
        self.assertTrue(alerts[0].body.startswith("10:06 起取不到行情"))
        self.tape.ok = True
        back = self.run_loop("10:20:03", "10:20:06")
        self.assertEqual([(a.title, a.body) for a in back], [("[AI阿狼] 行情接上了", "10:06 到 10:20 没取到行情，做T那笔现在接着盯。")])
        self.tape.ok, self.tape.closed = False, True
        self.assertEqual(self.run_loop("10:20:09", "10:30:00"), [], "休市不是断了")

    def next_day(self, start: str, end: str, date: str = "2026-12-25") -> list[aw.Alert]:
        now, out = at(start, date), []
        while now <= at(end, date):
            self.clock = f"{now:%H:%M:%S}"
            out += self.watch.step(now, {"api_key": "k"}, [], [])
            now += timedelta(seconds=3)
        return out

    def test_an_outage_at_the_open_is_told_once_and_so_is_its_end(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("14:30:00", "14:30:12")
        self.tape.ok = False
        self.assertEqual([(a.title[7:], a.body[:5]) for a in self.next_day("09:29:00", "09:50:00")], [("行情断了，做T那笔没人盯", "09:29")])
        self.watch = self.make()  # 断着的时候重启了
        self.assertEqual(self.next_day("09:50:03", "09:59:57"), [])
        self.tape.ok = True
        self.assertEqual([(a.title[7:], a.body) for a in self.next_day("10:00:00", "10:00:30")], [("行情接上了", "09:29 到 10:00 没取到行情，做T那笔现在接着盯。")])

    def test_what_was_announced_is_taken_back_even_after_a_restart(self) -> None:
        self.replies = [OSError("down")] * 3
        self.assertEqual([a.title[7:] for a in self.run_loop("10:00:00", "10:04:00")], ["AI 没在答，判断先停了"])
        self.watch = self.make()
        self.assertEqual([a.title[7:] for a in self.run_loop("10:04:03", "10:05:00")], ["AI 又在答了"])

    def test_a_long_log_does_not_open_a_second_t(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 40
        self.run_loop("10:00:00", "10:00:12")
        self.tape.values["t_second"] = "是"
        self.run_loop("10:00:15", "10:02:00")
        self.watch.doc["log"] = []  # 记录只留最近 60 条，买和卖那两条被挤掉了
        self.tape.values["t_second"] = "否"
        self.assertEqual(self.run_loop("10:02:03", "10:20:00"), [])
        self.assertEqual(self.watch.values["t_open"], facts.DONE)

    def test_a_warning_is_not_a_clue(self) -> None:
        self.replies = [answer()] + [answer(plans=[])] * 9
        with patch.object(aw, "MAX_ALERTS", 1):
            self.run_loop("10:00:00", "10:00:12")
            self.tape.values["vol_gap"] = 600
            self.assertEqual(len(self.run_loop("10:00:15", "10:01:00")), 1)
            self.tape.values["dg_new_low"] = "是"
            self.assertEqual([a.title for a in self.run_loop("10:01:03", "10:02:00")], ["[AI阿狼] 小心：大光新低"], "线索推满了，这条照推")

    # ---- 往手机上推

    def phone(self, start: str, end: str, down: Callable[[str], bool], date: str = TODAY) -> list[tuple[str, str]]:
        """一边盯一边推；``down`` 说这一刻渠道是不是坏的。返回手机上先后收到的。"""
        now, got = at(start, date), []
        while now <= at(end, date):
            self.clock = f"{now:%H:%M:%S}"
            self.watch.step(now, {"api_key": "k"}, [], [])
            for alert in self.watch.to_send(now):
                self.tries.append(self.clock)
                self.watch.delivered(alert, not down(self.clock), now)
                if not down(self.clock):
                    got.append((self.clock, alert.title[7:], alert.body))
            now += timedelta(seconds=3)
        return got

    def test_the_phone_never_ends_on_something_outdated(self) -> None:
        self.tries, self.replies = [], [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 40
        self.assertEqual([t for _, t, _ in self.phone("10:00:00", "10:05:57", lambda c: False)], ["做T：可以买"])
        self.tape.ok = False
        self.assertEqual(self.phone("10:06:00", "10:11:57", lambda c: True), [], "服务器自己断网了，行情和推送一起没")
        self.tape.ok = True
        self.assertEqual([t for _, t, _ in self.phone("10:12:00", "10:20:00", lambda c: False)], ["行情接上了"], "「断了」没推出去，接上以后就不用再推")

    def test_a_buy_that_did_not_get_out_changes_what_the_sale_says(self) -> None:
        self.tries, self.replies = [], [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 40
        self.assertEqual(self.phone("10:00:00", "10:06:00", lambda c: True), [])
        self.assertLess(self.tries[-1], "10:05:10", "买的推五分钟就算了，价格早不是那个价格")
        self.assertTrue(self.watch.doc["log"][0]["lost"])
        self.tape.values["t_second"] = "是"
        got = self.phone("10:06:03", "10:08:00", lambda c: False)
        self.assertEqual([t for _, t, _ in got], ["做T：低位接过的，该卖了"])
        self.assertIn("10:00 提醒买的那条没推到手机上", got[0][2])

    def test_nothing_is_bought_back_when_the_sale_did_not_get_out(self) -> None:
        self.bought_the_day_before()
        self.tries, self.replies, self.tape.values["t_second"] = [], [answer(plans=[], t="该卖了")] * 2, "是"
        self.assertEqual(self.phone("10:00:00", "10:02:57", lambda c: True), [])
        self.assertTrue(self.tries and self.watch.doc["log"][0]["lost"])
        self.tape.values["t_second"], self.replies = "否", [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
        got = self.phone("10:03:00", "10:04:00", lambda c: False)
        self.assertEqual([t for _, t, _ in got], ["做T：可以买"], "卖的那条没人听到，这就是新买的一笔，照样盯")
        self.assertEqual((self.watch.values["t_open"], self.watch.doc["ticket"]["at"]), ("上午的", "10:03"))

    def test_a_sale_goes_on_until_it_gets_out(self) -> None:
        self.tries, self.replies = [], [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 99
        self.phone("10:00:00", "10:00:30", lambda c: False)
        self.tape.values["t_second"], self.tries = "是", []
        self.assertEqual(self.phone("10:00:33", "10:30:00", lambda c: True), [])
        self.assertLess(len(self.tries), 35, "头五分钟推得勤，后面隔两分钟")
        self.watch, self.tape.values["t_price"] = self.make(), 0.97  # 等着的时候重启了
        got = self.phone("10:30:03", "10:40:00", lambda c: False)
        self.assertEqual([t for _, t, _ in got], ["做T：该卖了"])
        self.assertTrue(got[0][2].startswith("这条 10:01 就该到，当时没推出去。170 当时 1.000，现在 0.970。\n"))
        self.assertEqual((self.watch.doc["unsent"], self.watch.doc["log"][-1]["lost"]), ([], False))

    def test_what_cannot_be_acted_on_any_more_is_not_sent(self) -> None:
        self.tries, self.replies = [], [answer(plans=[], t="可以买")] * 2
        self.assertEqual(self.phone("11:29:30", "11:40:00", lambda c: c < "11:33:00"), [], "买的，中午收了就不推了")
        self.watch, self.path = self.make(), self.path.with_name("other.json")
        self.watch, self.replies = self.make(), [answer(plans=[], t="可以买")] * 2
        self.assertEqual(self.phone("14:56:00", "15:00:40", lambda c: c < "14:57:10"), [])

    def test_a_sale_nobody_heard_of_is_watched_again_next_day(self) -> None:
        self.tries, self.replies = [], [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 99
        self.phone("14:30:00", "14:30:12", lambda c: False)
        self.tape.values["t_second"] = "是"
        self.assertEqual(self.phone("14:50:00", "15:00:40", lambda c: True), [], "收盘以后不推")
        self.assertEqual((self.watch.doc["ticket"]["at"], self.watch.doc["unsent"]), ("14:30", []))
        got = self.phone("09:31:00", "09:33:00", lambda c: False, "2026-12-25")
        self.assertEqual([t for _, t, _ in got], ["做T：该卖了"])

    def test_a_condition_is_reported_the_moment_it_holds(self) -> None:
        self.replies = [answer()]
        self.run_loop("10:00:00", "10:00:30")
        self.tape.values["vol_gap"] = 505
        self.assertEqual(self.run_loop("10:00:33", "10:00:36"), [], "先看是不是一跳就回去")
        self.tape.values["vol_gap"] = 480
        self.assertEqual(self.run_loop("10:00:39", "10:00:42"), [])
        self.tape.values["vol_gap"] = 520
        alerts = self.run_loop("10:00:45", "10:00:57")
        self.assertEqual([a.title for a in alerts], ["[AI阿狼] 条件到了：两市成交比昨天同一时刻多 500 亿以上"])
        self.assertTrue(alerts[0].body.startswith("条件到了：两市成交比昨天同一时刻多 500 亿以上。做半导体的 T\n"), "标题在手机上会被截断，正文里也要有")
        self.assertFalse(alerts[0].urgent)
        self.assertEqual(self.asked[-1], "10:00:54", "条件到了马上重看")

    def test_numbers_that_only_count_at_the_close(self) -> None:
        self.replies = [answer(plans=[{"if": [{"m": "dg_shape", "op": "=", "v": "底分型"}], "by": "", "do": "可以买大光", "else": "", "cite": "R2"}])]
        self.tape.values["dg_shape"] = "都不是"
        self.run_loop("14:40:00", "14:40:30")
        self.tape.values["dg_shape"] = "底分型"
        self.replies = [answer(plans=[{"if": [{"m": "dg_shape", "op": "=", "v": "底分型"}], "by": "", "do": "可以买大光", "else": "", "cite": "R2"}])]
        self.assertEqual(self.run_loop("14:40:33", "14:42:00"), [])
        self.assertEqual([p["state"] for p in self.watch.doc["plans"]], ["等着"])
        self.assertEqual(len(self.run_loop("14:50:00", "14:50:12")), 1)

    def test_a_deadline_that_passes(self) -> None:
        self.replies = [answer()]
        self.run_loop("10:50:00", "10:50:30")
        self.assertEqual(self.run_loop("11:00:00", "11:00:00"), [], "没等到、不用动手的，不推")
        self.assertEqual((self.watch.doc["plans"][0]["state"], self.asked[-1]), ("没到", "11:00:00"), "到点马上让模型重看")

    def test_a_t_that_did_not_rise_in_time(self) -> None:
        plan = {"for": "T出", "if": [{"m": "t_gain", "op": ">=", "v": 3}], "by": "11:00", "do": "涨够了，出", "else": "没出就拿着，等下午", "cite": "R1"}
        self.replies = [answer(plans=[plan], t="可以买")] * 2 + [answer(plans=[plan], t="拿着")] * 9
        self.run_loop("10:50:00", "10:59:27")
        self.tape.values["t_second"] = "是"
        alerts = self.run_loop("10:59:30", "11:01:00")
        self.assertIn("11:00:00", self.asked, "过点没到，马上让模型重看")
        self.assertEqual([(a.title, a.body.split("\n")[0]) for a in alerts], [("[AI阿狼] 做T：该卖了", "二次不过高。AI 想再拿一会儿，这条是程序按他的条件提醒的。")], "叫卖的时候说的是他的卖点，不是模型那句「没出就拿着」")

    def test_errors_slow_it_down_but_conditions_go_on(self) -> None:
        self.replies = [answer(), OSError("down"), OSError("down")]
        self.run_loop("10:00:00", "10:03:00")
        self.tape.values["vol_gap"] = 600
        self.assertEqual(len(self.run_loop("10:03:03", "10:03:15")), 1)
        self.run_loop("10:03:18", "10:08:00")
        self.assertEqual(self.asked, ["10:00:00", "10:03:00", "10:04:03", "10:06:06"])

    def test_counts_the_money_but_has_no_limit(self) -> None:
        self.run_loop("10:00:00", "10:00:30")
        self.assertAlmostEqual(self.watch.doc["yuan"], 2 * (18000 * 0.02 + 2000 + 300 * 4) / 1e6, places=5)
        self.watch.doc.update({"yuan": 50.0, "calls": 5000})
        self.run_loop("10:03:00", "10:07:00")
        self.assertEqual(self.asked, ["10:00:00", "10:03:00", "10:06:00"])
        out = self.watch.payload(at("10:07:01"), {"api_key": "k"})
        self.assertEqual((out["spent"], out["problem"]), ({"calls": 5002, "yuan": 50.01}, ""))

    def fast_ask(self, fail: dict[int, Any] | None = None) -> list[tuple[str, dict]]:
        """盯盘专用的那家先问；fail 是它第几次怎么不行。"""
        asked: list[tuple[str, dict]] = []

        def ask(cfg: dict, messages: list, **kw: Any) -> ai.Reply:
            fast = cfg.get("model") == FAST["live_model"]
            asked.append(("fast" if fast else "usual", kw))
            got = (fail or {}).get(sum(w == "fast" for w, _ in asked)) if fast else None
            if isinstance(got, Exception):
                raise got
            usage = {"prompt_tokens": 20000, "prompt_tokens_details": {"cached_tokens": 18000}, "completion_tokens": 300}
            text = answer(plans=[]) if got in (None, "cut") else got
            return ai.Reply(text, 1.0, usage, "length" if got == "cut" else "stop", cfg.get("model", ""))

        self.watch._ask_model = ask
        return asked

    def fast_loop(self, start: str, end: str, **cfg: str) -> None:
        now = at(start)
        while now <= at(end):
            self.watch.step(now, {"api_key": "k", **FAST, **cfg}, [], [])
            now += timedelta(seconds=3)

    def test_the_fast_one_is_asked_first(self) -> None:
        asked = self.fast_ask()
        self.fast_loop("10:00:00", "10:03:30")
        self.assertEqual([w for w, _ in asked], ["fast", "fast"])
        self.assertLessEqual(asked[0][1]["total"], 10, "它不答的时候，不能等太久")
        out = self.watch.payload(at("10:03:30"), {"api_key": "k", **FAST})
        self.assertEqual((out["fast"], out["spent"]["calls"]), ({"name": "Fireworks", "calls": 2, "why": ""}, 2))
        self.assertAlmostEqual(self.watch.doc["yuan"], 2 * (18000 * 0.05 + 2000 * 2.5 + 300 * 10) / 1e6, places=5)
        self.assertIsNone(self.watch.payload(at("10:03:30"), {"api_key": "k", **FAST, "live_model": ""})["fast"], "三样没填全就不用它")

    def test_when_the_fast_one_fails_the_usual_one_answers_at_once(self) -> None:
        for bad in (RuntimeError("HTTP 503: busy"), "cut", "对不起，我不能", "{没写完"):
            with self.subTest(str(bad)):
                self.fresh()
                asked = self.fast_ask({1: bad})
                self.fast_loop("10:00:00", "10:00:09")
                self.assertEqual([w for w, _ in asked], ["fast", "usual"])
                self.assertEqual(asked[1][1], {}, "平时那家按平时的等法")
                self.assertEqual((self.watch.doc["view"]["t"], self.watch.doc["calls"], self.watch.doc["fast"]), ("等", 1, 0))
        self.fast_ask({1: RuntimeError("HTTP 503: busy")})
        self.fast_loop("10:03:00", "10:03:09")
        self.assertEqual(self.watch.payload(at("10:03:09"), {"api_key": "k", **FAST})["fast"]["why"], "那边太忙")

    def test_the_time_lost_on_the_fast_one_counts(self) -> None:
        self.fast_ask({1: RuntimeError("timed out")})
        clock = iter([0.0, 6.0, 6.0])
        with patch.object(aw.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(self.watch._ask({"api_key": "k", **FAST}, []).seconds, 7.0)

    def test_a_fast_one_that_keeps_failing_rests(self) -> None:
        now = [1000.0]
        with patch.object(aw.time, "monotonic", side_effect=lambda: now[0]):
            asked = self.fast_ask({i: RuntimeError("HTTP 401: no") for i in range(1, 9)})
            cfg = {"api_key": "k", **FAST}
            for _ in range(5):
                self.watch._ask(cfg, [])
            self.assertEqual([w for w, _ in asked], ["fast", "usual"] * 3 + ["usual"] * 2)
            now[0] += aw.FAST_REST_SEC
            self.watch._ask(cfg, [])
            self.assertEqual([w for w, _ in asked[-2:]], ["fast", "usual"], "歇够了再试一次")
            self.watch._ask({**cfg, "live_api_key": "new"}, [])
            self.assertEqual([w for w, _ in asked[-2:]], ["fast", "usual"], "换了密钥马上再试")

    def test_a_good_answer_wipes_the_slate(self) -> None:
        asked = self.fast_ask({i: RuntimeError("HTTP 503: busy") for i in (1, 2, 4, 5)})
        for _ in range(6):
            self.watch._ask({"api_key": "k", **FAST}, [])
        self.assertEqual([w for w, _ in asked], ["fast", "usual"] * 2 + ["fast"] + ["fast", "usual"] * 2 + ["fast"], "连着三次才歇")

    def test_only_the_fast_one(self) -> None:
        asked = self.fast_ask({1: RuntimeError("HTTP 401: no")})
        self.fast_loop("10:00:00", "10:02:00", api_key="")
        self.assertEqual([w for w, _ in asked], ["fast", "fast"], "没有别家可换，隔一会儿再问它")
        self.assertEqual((asked[0][1], self.watch.doc["fast"]), ({}, 1))
        self.assertEqual(self.watch.payload(at("10:02:00"), FAST)["fast"]["why"], "")

    def test_the_rest_between_two_looks_ends_with_the_answer(self) -> None:
        stop, watch = aw.threading.Event(), aw.AlangWatch(LOG, self.path, tape=self.tape, ask=self.ask, book=book())
        self.clock = ""
        start = aw.time.monotonic()
        aw.threading.Timer(0.05, watch._run, args=({"api_key": "k"}, [], aw.Answer(at("10:00:00"), at("10:00:00"), {}, [], ""))).start()
        self.assertFalse(watch.rest(stop, 5))
        self.assertLess(aw.time.monotonic() - start, 2)
        start = aw.time.monotonic()
        self.assertFalse(watch.rest(stop, 0.3))
        self.assertGreaterEqual(aw.time.monotonic() - start, 0.29, "没有新答案就歇满")
        aw.threading.Timer(0.05, stop.set).start()
        self.assertTrue(watch.rest(stop, 5), "叫停了就收工")
        self.assertTrue(watch.rest(stop, 5))

    def test_looks_back_at_every_alert(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("11:20:00", "11:20:09")
        self.tape.values["t_price"] = 1.02
        self.run_loop("13:18:00", "13:21:00", step=30)
        self.assertEqual(self.watch.doc["log"][0]["after"], {"half": 2.0}, "午休不算在半小时里")
        self.tape.values["t_price"] = 0.99
        self.run_loop("15:00:03", "15:00:06")
        self.assertEqual(self.watch.doc["log"][0]["after"], {"half": 2.0, "close": -1.0})

    def test_every_call_tells_how_such_calls_went(self) -> None:
        done = {"first": "买", "date": "2026-11-03", "at": "10:00", "price": 1.0, "how": "叫卖", "end_date": "2026-11-03", "end_at": "11:00", "end_price": 0.99}
        first, second = self.sell_then_buy()
        self.assertIn("\n这一笔：12月23日 14:30 买 1.000，现在卖 1.000，+0.00%，没算手续费。\n", first.body)
        self.assertIn("\n这一笔：10:00 卖 1.000，现在接回 0.970，+3.09%，没算手续费。\n", second.body)
        self.fresh()
        self.watch.score.tested = {"days": 40, "rounds": [done]}
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
        self.tape.values.update({"t_price": 1.0, "t_second": "否"})
        (buy,) = self.run_loop("10:00:00", "10:00:12")
        self.assertIn("\n战绩（先买后卖）：上线前拿 40 天行情试跑 1 笔，赚 0 笔，合计 -1.0%。\n", buy.body)
        self.watch._new_day(at("09:29:00", "2026-12-25"))
        self.tape.values.update({"t_price": 1.02, "t_second": "是"})
        (sell,) = [a for t in range(9, 90, 3) for a in self.watch.step(at("10:00:00", "2026-12-25") + timedelta(seconds=t), {}, [], [])]
        self.assertIn("\n这一笔：12月24日 10:00 买 1.000，现在卖 1.020，+2.00%，没算手续费。\n", sell.body)
        self.assertEqual([r["how"] for r in self.watch.score.doc["rounds"]], ["叫卖"])

    def test_a_sale_that_did_not_get_out_is_not_a_finished_round(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 99
        self.run_loop("10:00:00", "10:00:12")
        self.tape.values["t_second"] = "是"
        self.assertEqual(len(self.run_loop("10:01:00", "10:02:30")), 1)
        self.assertEqual(self.watch.score.doc["rounds"][0]["how"], "叫卖")
        self.watch.to_send(at("15:30:00"))
        self.assertEqual((self.watch.score.doc["rounds"][0]["how"], bool(self.watch.doc["ticket"])), ("", True), "没人听到，那一笔接着算")

    def test_a_buy_that_is_given_up_ends_at_the_last_close(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 99
        self.run_loop("10:00:00", "10:00:12")
        self.tape.values["t_price"] = 0.9
        self.run_loop("15:00:00", "15:00:03")
        self.watch._new_day(at("09:29:00", "2026-12-29"))
        self.assertEqual(self.watch.score.doc["rounds"][0]["how"], "", "还在盯")
        self.watch._new_day(at("09:29:00", "2026-12-30"))
        self.assertEqual((self.watch.doc["ticket"], self.watch.score.doc["rounds"][0]["how"], self.watch.score.doc["rounds"][0]["end_price"]), (None, "收盘", 0.9))

    def test_an_add_says_how_much_and_how_it_went(self) -> None:
        self.with_size(3600, 3690, today=3720)
        done = {"first": "加", "date": "2026-11-03", "at": "10:00", "price": 1.0, "how": "收盘", "end_date": "2026-11-10", "end_at": "15:00", "end_price": 1.02}
        self.watch.score.tested = {"days": 40, "rounds": [done], "usual": {"加": 2.5}}
        self.watch.book.board.append({"kind": "buy", "name": "大光站稳", "if": [{"m": "dg_hold", "op": ">=", "v": 3}], "quote": {"q": "x", "at": "", "src": ""}})
        self.tape.values["dg_hold"] = 3
        self.replies = [answer(plans=[], buy="到了")] * 9
        (add,) = self.run_loop("10:00:00", "10:00:12")
        self.assertIn("\n仓位：熊市里，总仓位只放牛市的 1/4；", add.body)
        self.assertIn("\n止损：照他 3月5日说的（旧1104），今天买的，13 个交易日里跌破 0.102 没收回来就走。", add.body)
        self.assertIn("\n战绩（买入条件到了）：上线前拿 40 天行情试跑 1 笔，赚 1 笔，拿 5 天平均 +2.0%（随便哪天买，平均也有 +2.5%）。\n", add.body)
        self.assertEqual([(r["first"], r["how"]) for r in self.watch.score.doc["rounds"]], [("加", "")])

    def test_only_what_he_calls_for_or_against_a_t_is_scored(self) -> None:
        self.tape.values.update({"vol_gap": 600, "dg_new_low": "是"})
        self.run_loop("10:00:00", "10:00:06")
        self.assertEqual(self.watch.score.doc["hits"], [], "一闪而过的不算")
        self.run_loop("10:00:09", "10:00:12")
        self.assertEqual({(h["k"], h["price"]) for h in self.watch.score.doc["hits"]}, {("vol_turn=缩转放", 1.0), ("dg_new_low=是", 1.0)}, "买够不够量的，看加仓那几笔")
        self.assertEqual([c["name"] for c in self.watch.payload(at("10:00:13"), {})["score"]["conds"]], ["缩转放", "二次不过高", "大光新低"])
        self.tape.values["t_price"] = 0.95
        self.run_loop("10:30:00", "10:30:06")
        self.assertEqual([h["half"] for h in self.watch.score.doc["hits"]], [-5.0, -5.0])
        self.watch = self.make()
        self.assertEqual(len(self.watch.score.doc["hits"]), 2, "存着的，重启不丢")

    def with_size(self, *closes: float, today: float) -> None:
        said = {"q": "过3700三天就可以确认B反开启了", "at": "2026-12-10 11:02", "src": "#2571"}
        self.watch.book.size = {"level": 3700, "days": 3, "since": "2026-12-10", "quotes": [said], "note": "x"}
        self.watch.book.lines = {"note": "y", "quotes": [said]}
        dates = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22", YESTERDAY][-len(closes) :]
        self.tape.daily = {code: [Bar(d, c * k, c * k, c * k * 1.01, c * k * 0.99) for d, c in zip(dates, closes)] for code, k in ((SH, 1.0), (T170, 0.001))}
        self.tape.values["sh_price"] = today
        self.tape.today = {SH: day(TODAY, today), T170: day(TODAY, 0.105)}

    def test_how_much_to_hold(self) -> None:
        text = lambda: self.watch.payload(at("10:00:07"), {})["size"]["text"]  # noqa: E731
        self.with_size(3600, 3690, 3702, 3710, today=3720)
        self.assertEqual(text(), "熊市里，总仓位只放牛市的 1/4；上证收盘连着 3 天站上 3700，才加到一半。", "还没读到行情")
        self.assertEqual(self.run_loop("10:00:00", "10:00:06"), [])
        self.assertEqual(text(), "熊市里，总仓位只放牛市的 1/4；上证收盘连着 3 天站上 3700，才加到一半。现在 2 天，12月23日收在 3710。")
        self.fresh()
        self.with_size(3690, 3702, 3710, 3705, today=3720)
        (told,) = self.run_loop("10:00:00", "10:00:30")
        self.assertEqual(told.title, "[AI阿狼] 上证连着 3 天站上 3700")
        self.assertIn("总仓位可以加到牛市的一半。\n他的原话（12-10 11:02 #2571）：「过3700三天就可以确认B反开启了」\n", told.body)
        self.watch = self.make()
        self.with_size(3690, 3702, 3710, 3705, today=3720)
        self.assertEqual(self.run_loop("10:01:00", "10:01:30"), [], "重启也不再说一遍")
        self.watch.doc["sent"].clear()
        self.watch.doc["daily"]["date"] = TODAY
        self.assertEqual(self.watch._mind_size(at("15:00:03")), [], "当天收盘已经来不及动手，第二天开盘再说")
        self.fresh()
        self.with_size(3702, 3710, 3705, 3720, 3650, today=3720)
        self.assertEqual(self.run_loop("10:00:00", "10:00:30"), [])
        self.assertEqual(text(), "熊市里，总仓位只放牛市的 1/4；上证收盘连着 3 天站上 3700，才加到一半。12月21日满过 3 天，后来又跌回去了，他没说过跌回去怎么办。现在 0 天，12月23日收在 3650。")

    def test_key_prices_of_the_day(self) -> None:
        self.assertIsNone(self.watch.payload(at("10:00:00"), {})["levels"])
        self.with_size(*[100.0] * 4, 110.0, today=99.0)
        self.tape.values["t_price"] = 0.105
        self.run_loop("10:00:00", "10:00:03")
        got = self.watch.payload(at("10:00:04"), {})["levels"]
        first = {"name": "5 日线", "t": {"at": 0.103, "gap": 1.9}, "sh": {"at": 101.8, "gap": -2.8}}
        self.assertEqual((got["date"], got["live"], got["rows"][0]), (YESTERDAY, True, first), "跟着现价动；没有 20 天日K就不列 20 日线")
        self.assertEqual([r["name"] for r in got["rows"]], ["5 日线", "前一天最高", "前一天最低", "当天最高 −3%", "当天最低 +3%"])
        self.assertEqual(got["rows"][3], {"name": "当天最高 −3%", "t": {"at": 0.102, "gap": 2.9}, "sh": None}, "3% 说的是 ETF，不是指数")
        after = self.watch.payload(at("20:00:00"), {})["levels"]
        self.assertEqual((after["live"], [r["name"] for r in after["rows"]], after["rows"][0]["sh"]), (False, ["5 日线", "前一天最高", "前一天最低"], {"at": 102.0, "gap": 7.8}), "没在盘中，就都按最近一次收盘算")
        self.assertEqual(self.watch.payload(at("08:30:00") + timedelta(days=1), {})["levels"]["live"], False, "第二天开盘前，不能还拿昨天盘中的")
        self.watch = self.make()
        self.with_size(*[100.0] * 4, 110.0, today=99.0)
        self.assertEqual(self.watch.payload(at("10:00:05"), {})["levels"]["live"], False, "刚重启，还没看过盘")
        self.tape.daily[SH] = self.tape.daily[SH][-3:]
        self.run_loop("10:00:06", "10:00:06")
        self.assertIsNone(self.watch.payload(at("10:00:07"), {})["levels"]["rows"][0]["sh"], "少了一边的，那一格空着")

    def test_goes_on_after_a_restart_and_starts_over_next_day(self) -> None:
        self.replies = [answer(t="可以买")] * 2
        self.run_loop("10:00:00", "10:00:12", [{"pid": 9, "lou": 2900, "post_date": "2026-12-24 09:50", "body_text": "量不够", "quote_text": ""}])
        self.watch = self.make()
        out = self.watch.payload(at("10:01:00"), {"api_key": "k"})
        self.assertEqual((out["view"]["t"], len(out["plans"]), len(out["log"]), out["spent"]["calls"]), ("可以买", 1, 1, 2))
        self.clock = "next day"
        self.watch.step(at("09:31:00", "2026-12-25"), {"api_key": "k"}, [], [])
        doc = self.watch.doc
        self.assertEqual((doc["date"], doc["log"], doc["plans"], doc["calls"], doc["past"][0]["date"], doc["posts"][0]["id"]), ("2026-12-25", [], [], 0, TODAY, "#2900"))

    def test_only_clues_have_a_daily_limit(self) -> None:
        clue = lambda v: {"for": "看", "if": [{"m": "vol_gap", "op": ">=", "v": v}], "by": "", "do": "看大光", "else": "", "cite": "R2"}  # noqa: E731
        self.tape.values["t_low"] = 2.0
        with patch.object(aw, "MAX_ALERTS", 1):
            self.replies = [answer(plans=[clue(500), clue(600)])] + [answer(plans=[], t="可以买")] * 2 + [answer(plans=[], t="拿着")] * 9
            self.run_loop("10:00:00", "10:00:12")
            self.tape.values["vol_gap"] = 610
            alerts = self.run_loop("10:00:15", "10:02:00")
            self.tape.values["t_price"] = 0.979
            alerts += self.run_loop("10:02:03", "10:05:00")
        self.assertEqual([a.title[7:] for a in alerts], ["条件到了：两市成交比昨天同一时刻多 500 亿以上", "做T：可以买", "做T：该卖了"], "线索只推一条，买卖照推")
        self.assertEqual([e["quiet"] for e in self.watch.doc["log"]], [False, True, False, False])

    def test_an_alert_that_did_not_get_out_is_marked(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        alert = self.run_loop("10:00:00", "10:00:12")[0]
        self.assertTrue(alert.urgent)
        for ok in (False, True):
            self.watch.delivered(alert, ok, at("10:00:12"))
            self.assertEqual(self.watch.payload(at("10:00:15"), {})["log"][0].get("lost"), not ok)

    def test_no_market_data(self) -> None:
        self.tape.ok = False
        self.run_loop("10:00:00", "10:05:00")
        self.assertEqual(self.asked, [])
        self.assertIn("行情", self.watch.payload(at("10:05:00"), {"api_key": "k"})["problem"])

    def test_what_the_page_gets(self) -> None:
        self.replies = [answer()]
        self.run_loop("10:00:00", "10:00:12")
        out = json.loads(json.dumps(self.watch.payload(at("10:00:13"), {"api_key": "k"}), ensure_ascii=False))
        self.assertEqual(out["plans"][0]["parts"][0]["now"], "+420 亿")
        self.assertEqual((out["view"]["quotes"][0]["src"], out["board"][0]["ok"], out["live"], out["at"]), ("#2800", False, True, "10:00:12"))
        self.assertEqual([[b["name"] for b in self.watch.payload(at(c), {})["board"]][0] for c in ("12:59:59", "13:00:00")], ["量", "下午的量"])
        self.assertEqual([b["kind"] for b in self.watch.payload(at("13:00:00"), {})["board"]][1:], ["做T买点", "做T卖点", "不能做T", "要小心"])


# ---------------------------------------------------------------- 分时图


class TestDayChart(LoopCase):
    BEFORE = "2026-12-22"

    def setUp(self) -> None:
        super().setUp()
        self.fetched = 0
        self.source: list[Day] | Exception = [day(TODAY, 1.0, 1.0, until="14:00"), day(YESTERDAY, 0.99), day(self.BEFORE, 0.98)]
        self.watch.lines = alang_day.Lines(LOG, self.fetch)

    def fetch(self) -> list[Day]:
        self.fetched += 1
        if isinstance(self.source, Exception):
            raise self.source
        return self.source

    def test_the_line_and_every_call_of_today(self) -> None:
        self.replies = [answer(plans=[], t="可以买")] * 2
        rows = [(1, "2026-12-24 09:50", "量不够 大光也没稳"), (2, "2026-12-24 09:55", "哈哈哈早上好"), (3, "2026-12-24 08:50", "今天还是看量能"), (4, "2026-12-23 14:00", "缩量了")]
        self.run_loop("10:00:00", "10:00:12", [{"pid": n, "lou": 2900 + n, "post_date": when, "body_text": text, "quote_text": ""} for n, when, text in rows])
        self.watch._tell("行情断了，做T那笔没人盯", "先自己看着。", at("10:05:00"), "行情")
        got = json.loads(json.dumps(self.watch.day(at("14:00:05")), ensure_ascii=False))
        self.assertEqual((got["today"], got["date"], got["dates"], got["prev"], got["failed"]), (TODAY, TODAY, [TODAY, YESTERDAY, self.BEFORE], 1.0, False))
        self.assertEqual((got["line"][0][:2], got["line"][60], len(got["line"])), ([0, 1.01], [60, 1.01, 1.01], slot("14:00") + 1), "第几分钟、价格、日均线")
        self.assertEqual([(c["at"], c["slot"], c["head"], c["price"]) for c in got["calls"]], [("10:00", 30, "做T：可以买", 1.0)], "程序自己的情况不标在图上")
        self.assertEqual((got["logged"], got["replay"], got["his"]), (True, False, []))
        self.assertEqual([(p["id"], p["at"], p["slot"]) for p in got["posts"]], [("#2901", "09:50", 20)], "聊天的、开盘前的、别的日子的都不标")

    def test_days_before_have_their_own_marks(self) -> None:
        call = {"id": "131420-2", "at": "13:14", "kind": "判断变了", "head": "做T：可以买", "text": "接", "quote": None, "acts": ["T进"], "price": 0.737, "slot": 135, "after": {"half": -0.54}}
        self.watch.doc["past"] = [{"date": YESTERDAY, "log": [call], "calls": 1, "yuan": 0.1, "replay": True}]
        got = self.watch.day(at("10:00:00"), YESTERDAY)
        self.assertEqual((got["date"], got["logged"], got["replay"], got["calls"]), (YESTERDAY, True, True, [call]))
        self.assertEqual(got["his"], [{"at": "10:45", "slot": 75, "what": "做T卖出 170", "price": 0.758, "src": "#2844"}])
        got["calls"][0]["after"]["close"] = 9
        self.assertEqual(call["after"], {"half": -0.54}, "给页面的是一份拷贝")
        got = self.watch.day(at("10:00:00"), self.BEFORE)
        self.assertEqual((got["date"], got["logged"], got["replay"], got["calls"], got["his"]), (self.BEFORE, False, False, [], []))
        for odd in ("2020-01-01", "x", ""):
            self.assertEqual(self.watch.day(at("10:00:00"), odd)["date"], TODAY, "没有那一天，给最近的一天")

    def test_replayed_days_stay_marked_when_the_day_changes(self) -> None:
        self.watch.doc["past"] = [{"date": YESTERDAY, "log": [], "calls": 0, "yuan": 0.0, "replay": True}]
        for date in (TODAY, "2026-12-25"):
            self.clock = date
            self.watch.step(at("09:31:00", date), {"api_key": "k"}, [], [])
        self.assertEqual([(r["date"], r.get("replay")) for r in self.watch.doc["past"]], [(TODAY, None), (YESTERDAY, True)])

    def test_many_pages_ask_the_source_once(self) -> None:
        for _ in range(3):
            self.watch.day(at("10:00:00"))
        self.assertEqual(self.fetched, 1)
        later = time.monotonic() + alang_day.LIVE_SEC + 1
        with patch.object(alang_day.time, "monotonic", return_value=later):
            self.watch.day(at("10:00:16"))
            self.assertEqual(self.fetched, 2)
            self.watch.day(at("15:30:00"))
        with patch.object(alang_day.time, "monotonic", return_value=later + alang_day.LIVE_SEC + 1):
            self.watch.day(at("15:30:16"))
            self.assertEqual(self.fetched, 3)
        with patch.object(alang_day.time, "monotonic", return_value=later + 2 * alang_day.LIVE_SEC + 2):
            self.watch.day(at("15:30:32"))
            self.assertEqual(self.fetched, 3, "收盘以后隔久一点再取")

    def test_a_failing_source_keeps_the_last_line(self) -> None:
        good, self.source = self.source, RuntimeError("timed out")
        got = self.watch.day(at("10:00:00"))
        self.assertEqual((got["date"], got["dates"], got["failed"]), ("", [], True))
        clock = time.monotonic()
        for step, (source, failed, date) in enumerate([(good, False, TODAY), (RuntimeError("x"), True, TODAY), ([], True, TODAY), (good, False, TODAY)], 1):
            self.source = source
            with patch.object(alang_day.time, "monotonic", return_value=clock + step * (alang_day.RETRY_SEC + 1)):
                got = self.watch.day(at("10:00:00"))
            self.assertEqual((got["failed"], got["date"], self.fetched), (failed, date, step + 1))

    def test_one_line_for_the_top_of_every_page(self) -> None:
        self.assertIsNone(self.watch.brief(at("10:00:00")))
        self.replies = [answer(plans=[], t="可以买")] * 2
        self.run_loop("10:00:00", "10:00:12")
        self.assertEqual(self.watch.brief(at("10:00:13")), {"t": "可以买", "buy": "没到"})
        for when in (at("15:00:00"), at("09:20:00", "2026-12-25")):
            self.assertIsNone(self.watch.brief(when), "收盘以后、第二天开盘前，说的都不是现在")


# ---------------------------------------------------------------- 网页和推送


class TestWeb(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "config.json").write_text(json.dumps({"web": {"password": "p" * 10}, "ai": {"api_key": "k"}}), encoding="utf-8")
        with patch.object(event_bus, "EventBus"):
            self.m = web_ui.MonitorManager(self.dir, self.dir / "config.json")
        self.addCleanup(self.m.close)
        self.m.burst_watch.kick = lambda: None

    def test_off_until_switched_on(self) -> None:
        with patch.object(self.m.alang, "step", side_effect=lambda now, *_: self.call(now, "做T：可以买")) as step:
            self.m._check_alang(at("10:00:00"))
            step.assert_not_called()
            ok, _, out = self.m.update_alang({"enabled": True})
            self.assertTrue(ok and out["enabled"] and out["push"])
            with patch.object(watcher, "send_notifications", return_value=["bark"]) as send:
                self.m._check_alang(at("10:00:00"))
                self.assertEqual(send.call_args.args[:2], ("[AI阿狼] 做T：可以买", "正文"))
                self.m.update_alang({"push": False})
                self.m._check_alang(at("10:00:03"))
                self.assertEqual((send.call_count, self.m.alang.doc["unsent"]), (1, []))
        self.assertEqual(json.loads((self.dir / "config.json").read_text(encoding="utf-8"))["alang_ai"], {"enabled": True, "push": False})
        self.assertFalse(self.m.update_alang({"enabled": "yes"})[0])

    def call(self, now: datetime, head: str, urgent: bool = True) -> None:
        """一条要推的提醒。"""
        self.m.alang._queue(aw.Alert(f"[AI阿狼] {head}", "正文", urgent, head), now, {"做T"} if urgent else set())

    def test_a_call_that_does_not_get_out_is_sent_again(self) -> None:
        self.m.cfg["notify"] = {"windows_toast": True, "bark_url": "https://example.com/x"}
        self.m.update_alang({"enabled": True})
        self.call(at("10:00:00"), "做T：该卖了")
        self.call(at("10:00:00"), "条件到了", urgent=False)
        with patch.object(self.m.alang, "step"), patch.object(watcher, "send_notifications", side_effect=[["windows_toast"]] * 3 + [["bark"]]) as send:
            for sec in range(0, 120, 3):
                self.m._check_alang(at("10:00:00") + timedelta(seconds=sec))
        got = [(c.args[0][7:], c.args[1][:9], c.args[3]["windows_toast"], c.kwargs["level"], c.kwargs["event"]) for c in send.call_args_list]
        self.assertEqual(got, [("做T：该卖了", "正文", True, "timeSensitive", True), ("条件到了", "正文", True, "", True)] + [("做T：该卖了", "这条 10:00 ", False, "timeSensitive", False)] * 2)
        self.assertEqual(self.m.alang.doc["unsent"], [])

    def test_a_channel_that_hangs_does_not_stop_the_watching(self) -> None:
        self.m.cfg["notify"] = {"bark_url": "https://example.com/x"}
        self.m.update_alang({"enabled": True})
        free, sent = threading.Event(), []
        self.addCleanup(free.set)

        def send(title: str, *args, **kwargs) -> list[str]:
            free.wait(5)
            sent.append(title[7:])
            return ["bark"]

        self.call(at("10:00:00"), "做T：可以买")
        with patch.object(self.m.alang, "step") as step, patch.object(watcher, "send_notifications", side_effect=send), patch.object(aw, "PUSH_SEC", 0.05):
            start = time.monotonic()
            for sec in (0, 3, 6):
                self.m._check_alang(at("10:00:00") + timedelta(seconds=sec))
            self.call(at("10:00:08"), "条件到了", urgent=False)
            self.call(at("10:00:09"), "做T：该卖了")
            self.m._check_alang(at("10:00:09"))
            self.assertEqual((step.call_count, sent), (4, []))
            self.assertLess(time.monotonic() - start, 1.0)
            free.set()
            self.m._alang_push.join(5)
        self.assertEqual(sent, ["做T：可以买", "条件到了", "做T：该卖了"], "排着队推，不会一条推两遍")

    def test_an_error_later_in_the_step_does_not_swallow_the_call(self) -> None:
        self.m.update_alang({"enabled": True})

        def step(now: datetime, *_) -> None:
            self.call(now, "做T：该卖了")
            raise RuntimeError("x")

        with patch.object(self.m.alang, "step", side_effect=step), patch.object(watcher, "send_notifications", return_value=["bark"]) as send, self.assertRaises(RuntimeError):
            self.m._check_alang(at("10:00:00"))
        self.assertEqual(send.call_count, 1)

    def test_watching_goes_on_when_his_posts_do_not_come_in(self) -> None:
        got = self.m.get_alang()
        self.assertEqual((got["running"], got["posting"]), (False, False))
        stop = web_ui.threading.Event()
        self.addCleanup(stop.set)
        self.m._burst_stop, self.m._alang_thread = stop, web_ui.threading.Thread(target=stop.wait, daemon=True)
        self.m._alang_thread.start()
        got = self.m.get_alang()
        self.assertEqual((got["running"], got["posting"]), (True, False), "NGA 要重新登录时，盘面照看")

    def test_goes_on_after_an_error(self) -> None:
        stop, waits = web_ui.threading.Event(), []

        def rest(event: Any, sec: float) -> bool:
            waits.append(sec)
            return len(waits) > 4

        with patch.object(self.m.alang, "rest", side_effect=rest), patch.object(stop, "wait", side_effect=waits.append), patch.object(self.m, "_check_alang", side_effect=[None, RuntimeError("x"), None]):
            self.m._alang_loop(stop)
        self.assertEqual(waits, [aw.POLL_SEC, aw.POLL_SEC, 60.0, aw.POLL_SEC, aw.POLL_SEC])


if __name__ == "__main__":
    unittest.main()
