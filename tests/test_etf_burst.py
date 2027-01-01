"""指数基金突然放量：分钟换算、买卖方向、放量的判断、盘中跟踪、推送、网页接口。全部用假数据，不联网，也不真推送。"""

from __future__ import annotations

from datetime import datetime
import json
import logging
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from core import event_bus, market_data  # noqa: E402
from server import etf_burst as eb  # noqa: E402
import watcher  # noqa: E402
import web_ui  # noqa: E402

LOG = logging.getLogger("test-etf-burst")
LOG.disabled = True
CODE = "sh510310"
S = eb.slot_of
YI = 1e8


def at(clock: str, day: int = 23) -> datetime:
    h, m, s = (int(x) for x in clock.split(":"))
    return datetime(2026, 12, day, h, m, s, tzinfo=market_data.BEIJING_TZ)


def quiet(each: float = 300e4, price: float = 3.9) -> eb.Minutes:
    return {s: (each, price) for s in range(len(eb.SLOTS))}


def quote(code: str, clock: str, amount: float, buy: float | None = 0, sell: float | None = 0, price: float = 3.9, date: str = "2026-12-23") -> market_data.Quote:
    return market_data.Quote(
        code=code, raw_code=code[2:], name="", price=price, prev_close=3.9, open_price=3.9, change=0, change_pct=0,
        updated_at=clock, date=date, amount=amount, buy_lots=buy, sell_lots=sell,
    )


class TestMinutes(unittest.TestCase):
    def test_labels_are_the_end_of_the_minute(self) -> None:
        rows = ["0930 4.028 55208 22000000.00", "0931 4.032 252652 100000000.00", "1130 4.03 0 100000000.00", "1300 4.03 0 100000000.00", "1301 4.04 0 130000000.00", "1457 4.05 0 130500000.00", "1458 4.05 0 190000000.00", "1500 4.05 0 290000000.00"]
        got = eb.per_minute(rows)
        self.assertEqual({eb.clock_of(s): v for s, v in got.items()}, {"09:30": (78e6, 4.032), "11:29": (0.0, 4.03), "13:00": (30e6, 4.04), "14:56": (0.5e6, 4.05)})

    def test_clock_and_slot(self) -> None:
        self.assertEqual((S("09:30:00"), S("11:29:59"), S("13:00:00"), S("14:56:59")), (0, 119, 120, 236))
        for clock in ("09:25:02", "11:30:00", "12:59:59", "14:57:00", "15:00:03"):
            self.assertIsNone(S(clock), msg=clock)

    def test_trading_seconds_skip_lunch_and_auction(self) -> None:
        for clock, want in {"09:00:00": 0, "09:30:10": 10, "11:30:00": 7200, "12:30:00": 7200, "13:00:05": 7205, "14:57:00": 14220, "16:00:00": 14220}.items():
            self.assertEqual(eb._trading_second(at(clock)), want, msg=clock)


class TestSides(unittest.TestCase):
    @staticmethod
    def tick(clock: str, lots: float, price: float) -> list[str]:
        return ["0", clock, f"{price:.3f}", "0", str(lots), str(lots * 100 * price), "B"]

    def test_average_price_between_bid_and_ask(self) -> None:
        got = eb.split_sides([self.tick("14:14:02", 1000, 3.89025), self.tick("14:14:05", 1000, 3.89100), self.tick("14:14:08", 1000, 3.89000)])
        buy, sell = got[S("14:14:00")]
        self.assertAlmostEqual(buy, 250 + 1000, delta=1)
        self.assertAlmostEqual(sell, 750 + 1000, delta=1)

    def test_a_move_up_is_buying_and_down_is_selling(self) -> None:
        got = eb.split_sides([self.tick("14:14:02", 10, 3.8905), self.tick("14:15:02", 100, 3.894), self.tick("14:16:02", 100, 3.885)])
        self.assertEqual((got[S("14:15:00")], got[S("14:16:00")]), ((100.0, 0.0), (0.0, 100.0)))

    def test_unknown_start_and_junk_are_left_out(self) -> None:
        self.assertEqual(eb.split_sides([self.tick("14:14:02", 1000, 3.890), ["1", "2"], self.tick("14:14:05", 0, 3.9)]), {})

    def test_only_the_pages_that_overlap(self) -> None:
        asked: list[str] = []

        def get(url):  # noqa: ANN001
            asked.append(url.split("action=")[1])
            if "timeline" in url:
                return b'v_detail_time=[20261223,"09:25:02~10:00:00|10:00:03~14:14:30|14:14:33~14:20:00|14:20:03~15:00:00"]'
            row = "/".join(self.tick("14:14:02" if "p=1" in url else "14:15:02", 100, 3.8905))
            return f'v_detail_data=[1,"{row}"]'.encode()

        with patch.object(eb, "_get", side_effect=get):
            got = eb.fetch_sides(CODE, S("14:14:00"), S("14:15:00"))
        self.assertEqual(asked, ["timeline", "data&p=1", "data&p=2"])
        self.assertEqual(sorted(got), [S("14:14:00"), S("14:15:00")])


class TestRules(unittest.TestCase):
    def runs(self, amounts: dict[str, float]) -> list[tuple[str, str]]:
        day = {**quiet(), **{S(k): (v, 3.9) for k, v in amounts.items()}}
        return [(eb.clock_of(a), eb.clock_of(b)) for a, b in eb.find_runs(day, eb.usual_amounts([quiet()] * 4))]

    def test_needs_ten_times_and_fifty_million_and_two_hundred_million(self) -> None:
        self.assertEqual(self.runs({"14:14": 2.1 * YI}), [("14:14", "14:14")])
        self.assertEqual(self.runs({"14:14": 1.9 * YI}), [], "一段不满 2 亿")
        self.assertEqual(self.runs({f"14:1{i}": 0.49 * YI for i in range(8)}), [], "每分钟都不到 5000 万")
        big = {s: (0.3 * YI, 3.9) for s in range(len(eb.SLOTS))}
        self.assertEqual(eb.find_runs({**big, S("14:14"): (2.9 * YI, 3.9)}, eb.usual_amounts([big] * 4)), [], "平时就 3000 万的，2.9 亿还不到 10 倍")

    def test_short_pauses_are_one_run(self) -> None:
        self.assertEqual(self.runs({"14:10": 3 * YI, "14:14": 3 * YI}), [("14:10", "14:14")])
        self.assertEqual(self.runs({"14:10": 3 * YI, "14:15": 3 * YI}), [("14:10", "14:10"), ("14:15", "14:15")])

    def test_a_busy_open_is_normal(self) -> None:
        busy = {**quiet(), **{s: (0.8 * YI, 3.9) for s in range(5)}}
        usual = eb.usual_amounts([busy] * 4)
        self.assertEqual(eb.find_runs({**quiet(), 0: (3 * YI, 3.9)}, usual), [])

    def test_bursts_on_earlier_days_do_not_become_normal(self) -> None:
        late = {**quiet(), **{S(f"14:{m}"): (8 * YI, 3.9) for m in range(45, 57)}}
        usual = eb.usual_amounts([late, late, quiet(), late])
        self.assertEqual(eb.find_runs(late, usual), [(S("14:45"), S("14:56"))], "四天里三天尾盘放量，今天的也要认出来")

    def test_the_numbers_of_a_run(self) -> None:
        day = {**quiet(), S("14:13"): (300e4, 3.89), S("14:14"): (2 * YI, 3.9), S("14:16"): (4 * YI, 3.929)}
        sides = {S("14:14"): (300.0, 100.0), S("14:16"): (500.0, 100.0)}
        row = eb.describe(CODE, (S("14:14"), S("14:16")), day, eb.usual_amounts([quiet()]), sides)
        self.assertEqual((row["name"], row["from"], row["to"], row["minutes"]), ("沪深300ETF易方达", "14:14", "14:16", 3))
        self.assertEqual((row["amount_yi"], row["usual_yi"], row["times"], row["buy_pct"], row["move_pct"]), (6.0, 0.09, 67, 80, 1.0))
        unknown = eb.describe(CODE, (S("14:14"), S("14:16")), day, eb.usual_amounts([quiet()]), {})
        self.assertEqual((unknown["buy_pct"], unknown["kind"]), (None, ""), "方向还不知道就留空")

    def test_what_counts_as_buying(self) -> None:
        for buy, want in ((100, "爆买"), (60, "爆买"), (59, "买卖都多"), (41, "买卖都多"), (40, "爆卖"), (0, "爆卖")):
            row = eb.describe(CODE, (0, 0), {0: (3 * YI, 3.9)}, eb.usual_amounts([quiet()]), {0: (float(buy), 100.0 - buy)})
            self.assertEqual((row["buy_pct"], row["kind"]), (buy, want))

    def test_pool_is_index_funds_within_one_request(self) -> None:
        self.assertEqual(len(eb.NAMES), len(eb.POOL))
        self.assertLessEqual(len(eb.POOL), market_data._QUOTE_BATCH_SIZE)
        for code, name in eb.POOL:
            self.assertRegex(code, r"^(sh5|sz159)\d+$")
            self.assertIn("ETF", name)


class TestWatch(unittest.TestCase):
    def setUp(self) -> None:
        self.watch = eb.BurstWatch(LOG)
        self.days_calls = 0
        self.day = "20261223"
        self.now_minutes: eb.Minutes = {S("14:13"): (300e4, 3.89)}
        self.total = 10 * YI
        self.quotes: dict[str, market_data.Quote] = {}
        self.err: str | None = None
        self.sides: list[tuple[int, int]] = []

    def days(self, code):  # noqa: ANN001
        self.days_calls += 1
        if code != CODE:
            raise OSError("没有这一只")
        past = [(d, quiet(), 7 * YI) for d in ("20261222", "20261221", "20261218") if d != self.day]
        return [(self.day, dict(self.now_minutes), self.total), *past]

    def step(self, clock: str, day: int = 23) -> None:
        def sides(code, first, last):  # noqa: ANN001
            self.sides.append((first, last))
            return {s: (90.0, 10.0) for s in range(first, last + 1)}

        with patch.object(eb, "fetch_days", side_effect=self.days), patch.object(eb, "fetch_sides", side_effect=sides), patch.object(
            market_data, "fetch_quotes", side_effect=lambda codes, timeout=0: ({} if self.err else self.quotes, self.err)
        ):
            self.watch.refresh(at(clock, day))

    def poll(self, clock: str, amount: float, buy: float | None, sell: float | None, price: float = 3.9, **kw) -> None:  # noqa: ANN003
        self.quotes = {CODE: quote(CODE, clock, amount, buy, sell, price, **kw)}
        self.step(clock)

    def test_catches_a_burst_as_it_happens(self) -> None:
        self.step("14:14:00")
        self.assertEqual((self.days_calls, self.watch.payload(at("14:14:00"))["rows"]), (len(eb.POOL), []))
        self.poll("14:14:03", 10 * YI, 1000, 1000)
        self.poll("14:14:06", 11 * YI, 201_000, 51_000)
        self.assertEqual(self.watch.payload(at("14:14:06"))["rows"], [], "还不满 2 亿")
        self.poll("14:14:09", 12.5 * YI, 401_000, 101_000, 3.91)
        board = self.watch.payload(at("14:14:09"))
        self.assertEqual((board["day"], board["today"], board["failed"], board["count"]), ("20261223", True, False, 1))
        row = board["rows"][0]
        self.assertEqual((row["name"], row["from"], row["to"], row["amount_yi"], row["buy_pct"], row["live"]), ("沪深300ETF易方达", "14:14", "14:14", 2.5, 80, True))
        self.assertEqual(self.days_calls, len(eb.POOL), "盘中只要一次报价请求，不重读分钟数据")

    def test_what_traded_between_reading_and_the_first_quote_is_kept(self) -> None:
        self.step("14:14:00")
        self.poll("14:14:05", 12.4 * YI, 5000, 5000)
        row = self.watch.payload(at("14:14:05"))["rows"][0]
        self.assertEqual((row["amount_yi"], row["buy_pct"]), (2.4, None), "钱算进去，方向不猜")

    def test_an_older_quote_is_not_counted_twice(self) -> None:
        self.step("14:14:00")
        for amount in (10, 13, 11, 13, 13.5):
            self.poll("14:14:05", amount * YI, amount * 1000, 0)
        self.assertEqual(self.watch.payload(at("14:14:05"))["rows"][0]["amount_yi"], 3.5)

    def test_live_ends_after_three_quiet_minutes_at_lunch_and_after_the_close(self) -> None:
        self.now_minutes = {S("11:28"): (3 * YI, 3.9), S("14:50"): (4 * YI, 3.9)}
        self.step("14:53:00")
        self.assertEqual([(r["from"], r["live"]) for r in self.watch.payload(at("14:53:59"))["rows"]], [("14:50", True), ("11:28", False)])
        for clock in ("14:54:00", "14:58:00", "15:30:00"):
            self.assertFalse(any(r["live"] for r in self.watch.payload(at(clock))["rows"]), msg=clock)
        self.assertTrue(any(r["live"] for r in self.watch.payload(at("11:29:30"))["rows"]))
        self.assertFalse(any(r["from"] == "11:28" and r["live"] for r in self.watch.payload(at("12:10:00"))["rows"]), "午休时没有正在放量")

    def test_earlier_bursts_get_their_direction_once(self) -> None:
        self.now_minutes = {S("10:28"): (3 * YI, 3.9), S("10:30"): (3 * YI, 3.9)}
        self.step("14:14:00")
        self.assertEqual(self.sides, [(S("10:28"), S("10:30"))])
        self.assertEqual(self.watch.payload(at("14:14:00"))["rows"][0]["buy_pct"], 90)

    def test_rereads_after_a_pause_but_not_over_lunch(self) -> None:
        self.step("11:29:50")
        n = self.days_calls
        self.poll("13:00:05", 10 * YI, 0, 0)
        self.assertEqual(self.days_calls, n, "午休不算停了")
        self.poll("13:00:30", 10.1 * YI, 0, 0)
        self.assertEqual(self.days_calls, n)
        self.poll("13:01:30", 19 * YI, 0, 0)
        self.assertEqual(self.days_calls, 2 * n, "停了一分钟，分不清是哪一分钟的成交，重读")
        self.assertEqual(self.watch.payload(at("13:01:30"))["rows"], [], "这 9 亿不能算在一分钟里")

    def test_minutes_still_from_yesterday_at_the_open(self) -> None:
        self.day = "20261222"
        self.step("09:30:02")
        n = self.days_calls
        self.poll("09:30:05", 9 * YI, 0, 0)
        self.assertEqual((self.days_calls, self.watch.day), (n, "20261222"), "刚读过，先不重读，也不把今天的成交记到昨天")
        self.watch._rebuilt -= 60
        self.day = "20261223"
        self.poll("09:30:25", 9 * YI, 0, 0)
        self.assertEqual((self.days_calls, self.watch.day), (2 * n, "20261223"))

    def test_final_numbers_are_read_once_after_the_close(self) -> None:
        self.step("14:59:50")
        n = self.days_calls
        for clock in ("15:00:05", "15:00:40", "20:00:00"):
            self.step(clock)
        self.assertEqual(self.days_calls, 2 * n)
        self.step("10:00:00", day=26)
        self.assertEqual(self.days_calls, 3 * n, "周六读一次，看的是最近一个交易日")
        self.assertFalse(self.watch.payload(at("10:00:00", 26))["today"])

    def test_a_dead_source_keeps_what_was_there(self) -> None:
        self.now_minutes = {S("14:10"): (4 * YI, 3.9)}
        self.step("14:14:00")
        self.err = "超时"
        with patch.object(LOG, "warning") as warn:
            self.step("14:14:05")
            self.step("14:14:08")
        self.assertEqual(warn.call_count, 1, "同一个毛病只记一次日志")
        board = self.watch.payload(at("14:14:08"))
        self.assertEqual((board["failed"], len(board["rows"])), (True, 1))
        self.err = None
        self.poll("14:14:11", 10 * YI, 0, 0)
        self.assertFalse(self.watch.payload(at("14:14:11"))["failed"])

    def test_says_while_it_is_still_reading(self) -> None:
        seen: list[bool] = []

        def days(code):  # noqa: ANN001
            seen.append(self.watch.payload(at("15:10:00"))["reading"])
            return self.days(code)

        with patch.object(eb, "fetch_days", side_effect=days):
            self.watch.refresh(at("15:10:00"))
        self.assertEqual((all(seen), self.watch.payload(at("15:10:00"))["reading"]), (True, False))
        with patch.object(eb, "fetch_days", side_effect=OSError("断网")):
            self.watch.refresh(at("09:31:00", 24))
        self.assertEqual((self.watch.failed, self.watch.reading), (True, False))

    def test_nothing_at_all_is_a_failure_not_a_quiet_day(self) -> None:
        with patch.object(eb, "fetch_days", side_effect=OSError("断网")):
            self.watch.refresh(at("14:14:00"))
        self.assertEqual({k: self.watch.payload(at("14:14:00"))[k] for k in ("day", "failed", "count", "rows")}, {"day": "", "failed": True, "count": 0, "rows": []})

    def test_the_page_never_waits(self) -> None:
        started, let_go = threading.Event(), threading.Event()
        calls: list[int] = []

        def slow(now=None) -> None:  # noqa: ANN001
            calls.append(1)
            started.set()
            let_go.wait(5)

        with patch.object(self.watch, "refresh", side_effect=slow):
            self.watch.kick()
            self.assertTrue(started.wait(5))
            self.watch.kick()
            self.assertEqual(self.watch.payload()["rows"], [])
            let_go.set()
            for t in threading.enumerate():
                if t.name == "etf-burst":
                    t.join(5)
        self.assertEqual(len(calls), 1, "上一次还没完就不再开新的")
        self.assertFalse(self.watch._busy.locked())


def burst(start: str = "14:14", end: str = "14:17", yi: float = 10.7, live: bool = True, buy: int | None = 80, code: str = CODE) -> dict:
    kind = "" if buy is None else "爆买" if buy >= 60 else "爆卖" if buy <= 40 else "买卖都多"
    return {
        "code": code, "name": eb.NAMES[code], "from": start, "to": end, "minutes": 4, "amount_yi": yi, "usual_yi": 0.1,
        "times": 107, "buy_pct": buy, "kind": kind, "price": 3.9, "move_pct": 0.05, "live": live,
    }


def board(*rows: dict, day: str = "20261223") -> dict:
    return {"day": day, "today": True, "failed": False, "reading": False, "count": 44, "rows": list(rows)}


class TestAlerts(unittest.TestCase):
    def test_once_for_a_run_however_big_it_gets(self) -> None:
        due, sent = eb.alerts_due(board(burst()), None)
        self.assertEqual(([r["code"] for r in due], sent), ([CODE], {"day": "20261223", "funds": {CODE: "14:17"}}))
        self.assertEqual(eb.alerts_due(board(burst(end="14:56", yi=155)), sent)[0], [])
        self.assertEqual(eb.alerts_due(board(burst(start="14:13", end="14:20", yi=13)), sent)[0], [], "重读后起点差一分钟，还是同一段")

    def test_a_later_run_and_another_fund_are_new(self) -> None:
        _, sent = eb.alerts_due(board(burst()), {})
        due, sent = eb.alerts_due(board(burst(start="14:30", end="14:33"), burst(yi=20), burst(code="sh510050")), sent)
        self.assertEqual([(r["code"], r["from"]) for r in due], [(CODE, "14:30"), ("sh510050", "14:14")])
        self.assertEqual(eb.alerts_due(board(burst(start="14:30", end="14:35")), sent)[0], [])

    def test_small_or_finished_runs_are_left_alone(self) -> None:
        due, sent = eb.alerts_due(board(burst(yi=9.9), burst(yi=155, live=False, code="sh510050")), None)
        self.assertEqual((due, sent["funds"]), ([], {}))

    def test_a_new_day_starts_over_and_odd_records_do_not_matter(self) -> None:
        for sent in ({"day": "20261222", "funds": {CODE: "14:56"}}, {"day": "20261223", "funds": None}, "x", []):
            self.assertEqual(len(eb.alerts_due(board(burst()), sent)[0]), 1, msg=sent)

    def test_words(self) -> None:
        title, body, url = eb.alert_text(burst())
        self.assertEqual(title, "[爆买] 沪深300ETF易方达 4 分钟成交 10.7 亿")
        self.assertEqual(body, "14:14 开始，是平时的 107 倍，主动买占 80%，价格 +0.05%。\n看不出是谁在买，放量也不等于会涨。")
        self.assertEqual(url, "https://quote.eastmoney.com/sh510310.html")
        self.assertTrue(eb.alert_text(burst(buy=20))[0].startswith("[爆卖] "))
        self.assertIn("放量也不等于会跌", eb.alert_text(burst(buy=20))[1])
        for buy in (50, None):
            self.assertTrue(eb.alert_text(burst(buy=buy))[0].startswith("[放量] "))
        self.assertNotIn("主动买占", eb.alert_text(burst(buy=None))[1])
        self.assertIn("成交 155 亿", eb.alert_text(burst(yi=155.0))[0])


class TestManager(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        cfg = watcher.default_config()
        cfg["web"].update(password="secret123", auto_start=False)
        watcher.save_config(self.base / "config.json", cfg)
        self.board = board(burst())
        self.sent: list[tuple[tuple, dict]] = []
        self.manager = self.open()
        patcher = patch.object(watcher, "send_notifications", side_effect=lambda *a, **k: self.sent.append((a, k)) or ["bark"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self) -> web_ui.MonitorManager:
        manager = web_ui.MonitorManager(self.base, self.base / "config.json")
        self.addCleanup(manager.close)
        manager.burst_watch.update = lambda now=None: self.looked.append(now)
        manager.burst_watch.payload = lambda now=None: self.board
        manager.burst_watch.kick = lambda: self.looked.append("page")
        manager.index_board.payload = lambda conf: {"rows": [], "base": conf["base"]}
        self.looked: list = []
        return manager

    def test_pushes_once_and_remembers_it_after_a_restart(self) -> None:
        self.manager._check_bursts(at("14:17:05"))
        self.manager._check_bursts(at("14:17:10"))
        self.assertEqual(len(self.sent), 1)
        (title, _, url, _, _), extra = self.sent[0]
        self.assertEqual((title, url), eb.alert_text(burst())[::2])
        self.assertEqual((extra["category"], extra["symbol"]), ("volume", CODE))
        self.assertEqual(event_bus.infer_event_category(extra["group"], title, extra["category"]), "volume", "桌面端默认会弹的类型")
        self.assertEqual(json.loads((self.base / "state.json").read_text(encoding="utf-8"))["etf_burst"], {"day": "20261223", "funds": {CODE: "14:17"}})
        self.open()._check_bursts(at("14:20:00"))
        self.assertEqual(len(self.sent), 1, "重启后不重推同一段")

    def test_a_push_that_fails_is_not_repeated(self) -> None:
        with patch.object(watcher, "send_notifications", side_effect=OSError("断网")) as send:
            self.assertRaises(OSError, self.manager._check_bursts, at("14:17:05"))
            self.manager._check_bursts(at("14:17:10"))
        self.assertEqual(send.call_count, 1)

    def test_only_looks_while_trading(self) -> None:
        for clock, day in (("09:29:59", 23), ("11:30:01", 23), ("12:59:59", 23), ("15:00:01", 23), ("10:00:00", 26)):
            self.manager._check_bursts(at(clock, day))
        self.assertEqual((self.looked, self.sent), ([], []))

    def test_rests_on_a_holiday(self) -> None:
        with patch.object(market_data, "is_market_holiday", return_value=True):
            self.manager._check_bursts(at("14:17:05"))
        self.assertEqual((self.looked, self.sent), ([], []))

    def test_the_switch_on_the_page(self) -> None:
        self.assertTrue(self.manager.get_index_board()["bursts"]["push"], "没设置过就是开着")
        self.assertEqual(self.looked, ["page"])
        ok, _, res = self.manager.update_index_board({"burst_push": False})
        self.assertEqual((ok, res["bursts"]["push"]), (True, False))
        self.manager._check_bursts(at("14:17:05"))
        self.assertEqual((self.looked, self.sent), (["page", "page"], []), "关掉后不推，也不再盯")
        self.assertFalse(self.open().get_index_board()["bursts"]["push"], "重启后还是关着")
        self.manager.update_index_board({"burst_push": "yes"})
        self.assertFalse(self.manager.get_index_board()["bursts"]["push"])
        json.dumps(self.manager.update_index_board({"burst_push": True})[2])
        self.manager._check_bursts(at("14:17:05"))
        self.assertEqual(len(self.sent), 1)

    def test_other_settings_do_not_switch_it_back_on(self) -> None:
        self.manager.update_index_board({"burst_push": False})
        self.assertTrue(self.manager.update_config({"tid": 47288722})[0])
        self.manager.update_index_board({"base": "sh000300"})
        self.assertFalse(eb.push_on(json.loads((self.base / "config.json").read_text(encoding="utf-8"))))

    def test_slows_down_after_an_error_and_goes_on(self) -> None:
        waits: list[float] = []

        class Stop:
            def wait(self, sec: float) -> bool:
                waits.append(sec)
                return len(waits) > 3

        self.manager.logger.disabled = True
        self.addCleanup(setattr, self.manager.logger, "disabled", False)  # 全程序共用一个，不还原的话，后面别的测试看不到日志
        with patch.object(self.manager, "_check_bursts", side_effect=[None, OSError("盘满了"), None]) as check:
            self.manager._burst_loop(Stop())
        self.assertEqual((check.call_count, waits), (3, [3.0, 3.0, 60.0, 3.0]))

    def test_starts_and_stops_with_the_monitor(self) -> None:
        def alive() -> int:
            return sum(t.name == "etf-burst-alert" for t in threading.enumerate())

        def until(check) -> bool:  # noqa: ANN001
            end = time.monotonic() + 5
            while not check() and time.monotonic() < end:
                time.sleep(0.01)
            return check()

        ticks: list[int] = []
        with patch.object(eb, "POLL_SEC", 0.01), patch.object(self.manager, "_check_bursts", side_effect=lambda: ticks.append(1)), patch.object(
            self.manager, "_loop", side_effect=lambda: self.manager._stop_event.wait(5)
        ), patch.object(watcher, "is_cookie_configured", return_value=True):
            self.assertEqual(alive(), 0)
            for _ in range(2):
                self.assertTrue(self.manager.start()[0])
                self.assertTrue(until(lambda: alive() == 1 and ticks))
                self.manager.stop()
                self.assertTrue(until(lambda: alive() == 0))
                ticks.clear()

    def test_comes_with_the_index_board(self) -> None:
        got = self.manager.get_index_board()
        json.dumps(got)
        self.assertEqual((got["base"], got["bursts"]["rows"]), ("sh000001", [burst()]))
        self.assertTrue(self.manager.update_index_board({"base": "sh000300"})[0])
        self.assertEqual(self.looked, ["page", "page"])


class TestQuoteFields(unittest.TestCase):
    def test_tencent_buy_and_sell_volume(self) -> None:
        parts = [""] * 88
        for i, v in {1: "沪深300ETF易方达", 2: "510310", 3: "3.902", 4: "3.92", 5: "3.92", 7: "29890000", 8: "6010000", 30: "20261223144926", 37: "1398000"}.items():
            parts[i] = v
        with patch.object(market_data._TENCENT_CLIENT, "get_bytes", return_value=f'v_sh510310="{"~".join(parts)}";\n'.encode("gb18030")):
            q = market_data.fetch_quotes_tencent([CODE])[CODE]
        self.assertEqual((q.buy_lots, q.sell_lots, q.amount / YI), (29890000.0, 6010000.0, 139.8))


if __name__ == "__main__":
    unittest.main()
