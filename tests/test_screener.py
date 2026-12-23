from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import event_bus  # noqa: E402
import screener  # noqa: E402
import sentinel  # noqa: E402
import watcher  # noqa: E402

CASES = json.loads((Path(__file__).parent / "fixtures" / "double_limit_down.json").read_text(encoding="utf-8"))["cases"]


def _bj(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=screener.BEIJING_TZ)


def _case(name: str, day: str) -> dict:
    return next(c for c in CASES if c["pool"]["n"] == name and c["day"] == day)


def _sector_rows(case: dict) -> list[list]:
    return [[day, close, close, close, close, 1] for day, close in case["sector"]]


def _check(case: dict, rows=None, sector="same", day=None, **pool):
    sector_rows = _sector_rows(case) if sector == "same" else sector
    return screener.check_double_limit_down({**case["pool"], **pool}, rows or case["rows"], sector_rows, day or case["day"])


def _group(found: dict | None) -> str:
    return "跳过" if found is None else {"match": "符合", "ask": "你来定", "miss": "不符合"}[found["verdict"]]


class TestAgainstHisOwnWords(unittest.TestCase):
    """拿阿狼举例、点名、买过和否掉的票验收：照他写的原文判，他自己破例的也不为它放宽。"""

    def test_stocks_he_named_are_a_match(self) -> None:
        for key in (("盛新锂能", "2025-11-21"), ("烽火通信", "2026-01-15"), ("巨力索具", "2026-01-15"), ("海格通信", "2026-01-15"), ("英维克", "2026-04-21")):
            with self.subTest(key):
                found, _ = _check(_case(*key))
                self.assertEqual((_group(found), found["gap"], found["unsure"]), ("符合", "", ""))

    def test_his_own_example_with_a_falling_industry_is_left_to_the_reader(self) -> None:
        found, _ = _check(_case("龙州股份", "2025-12-16"))
        self.assertEqual((_group(found), found["unsure"]), ("你来定", "板块"))
        self.assertEqual(found["checks"][0]["text"], "物流 20 日 -3.9%，跌停当天 -0.6%。板块在跌就不能选，除非它炒的是别的概念")

    def test_his_own_exceptions_do_not_loosen_the_rules(self) -> None:
        for key, gap in (
            (("中曼石油", "2026-02-02"), "前一天是黑K"),
            (("洲际油气", "2026-02-02"), "前一天是黑K"),
            (("圣阳股份", "2026-04-21"), "量是红K的 0.49 倍、前一天是黑K"),
            (("再升科技", "2026-05-29"), "量是红K的 0.37 倍"),
            (("再升科技", "2026-06-01"), "量是红K的 0.37、0.03 倍"),
        ):
            with self.subTest(key):
                found, _ = _check(_case(*key))
                self.assertEqual((_group(found), found["gap"]), ("不符合", gap))

    def test_stocks_he_turned_down_are_out(self) -> None:
        for key, gap in (
            (("一鸣食品", "2026-12-15"), "量是红K的 0.51 倍"),
            (("证通电子", "2026-12-15"), "前一天是黑K"),
            (("华东重机", "2026-12-15"), "量是红K的 2.02 倍、前一天是黑K"),
            (("华东重机", "2026-12-16"), "量是红K的 2.02、0.21 倍、前一天是黑K"),
            (("顺灏股份", "2026-01-14"), "量是红K的 0.38、0.67 倍"),
            (("立昂微", "2026-07-02"), "量是红K的 0.69 倍"),
            (("峨眉山Ａ", "2026-12-16"), "量是红K的 0.42 倍"),
        ):
            with self.subTest(key):
                found, _ = _check(_case(*key))
                self.assertEqual((_group(found), found["gap"]), ("不符合", gap))

    def test_recent_ones_that_fit(self) -> None:
        for name, day, ratio, floor in (("东信和平", "2026-12-15", 0.281, 14.10), ("二六三", "2026-12-22", 0.274, 6.67), ("汇源通信", "2026-12-22", 0.33, 10.22)):
            with self.subTest(name):
                found, _ = _check(_case(name, day))
                self.assertEqual((_group(found), found["vol_ratio"], found["next_dt_price"]), ("符合", ratio, floor))


class TestRules(unittest.TestCase):
    BASE = _case("二六三", "2026-12-22")  # 前一天红K 7.70 → 8.23，量 5203188；当天跌停收 7.41

    def _rows(self, prev=None, prev_vol=None, today_vol=None, run_up=None, month_ago=None) -> list[list]:
        """改前一天的 [开,收,高,低] 和量、当天的量；run_up 把前 10 天压平成一个价，month_ago 改 20 天前的收盘。"""
        rows = [list(r) for r in self.BASE["rows"]]
        if prev:
            rows[-2][1:5] = prev
        if prev_vol:
            rows[-2][5] = prev_vol
        if today_vol:
            rows[-1][5] = today_vol
        if run_up:
            for r in rows[-12:-2]:
                r[1:5] = [run_up] * 4
        if month_ago:
            rows[-22][1:5] = [month_ago] * 4
        return rows

    def _verdict(self, **kw) -> tuple[str, str]:
        found, _ = _check(self.BASE, **kw)
        return _group(found), found["gap"] or found["unsure"]

    def test_condition_1_sector(self) -> None:
        for sector in (None, [], _sector_rows(self.BASE)[-10:]):
            found, _ = _check(self.BASE, sector=sector)
            self.assertEqual((_group(found), found["unsure"], found["sector_chg"]), ("你来定", "板块", None))
            self.assertEqual(found["checks"][0]["text"], "通信服务走势没取到，自己看一眼")
        falling = _sector_rows(self.BASE)
        falling[0][1:5] = [9999.0] * 4
        self.assertEqual(self._verdict(sector=falling), ("你来定", "板块"))

    def test_condition_2_stock(self) -> None:
        for want, kw in (
            (("符合", ""), {"run_up": 5.96}),  # 到 8.23 涨 38.1%，和他选过的里最少的一样
            (("你来定", "个股"), {"run_up": 5.97}),  # 涨 37.9%
            (("你来定", "个股"), {"month_ago": 9.00}),  # 连板，可 20 日还在跌
            (("不符合", "个股 20 日 -9%"), {"run_up": 7.00, "month_ago": 9.00}),  # 在跌，也没有一波强势上涨
        ):
            with self.subTest(kw):
                self.assertEqual(self._verdict(rows=self._rows(**kw)), want)

    def test_condition_3_red_and_heavy(self) -> None:
        self.assertEqual(self._verdict(rows=self._rows(prev=[8.24, 8.23, 8.30, 7.46])), ("不符合", "前一天是黑K"))
        self.assertEqual(self._verdict(rows=self._rows(prev_vol=600_000, today_vol=100_000)), ("不符合", "前一天红K没放量"))
        long_shadow, _ = _check(self.BASE, rows=self._rows(prev=[7.70, 8.23, 8.60, 7.46]))
        self.assertEqual(_group(long_shadow), "符合", "他说有没有上影无所谓")
        self.assertTrue(long_shadow["checks"][2]["text"].endswith("上影 4.5%"))

    def test_condition_3_flat_candle_takes_its_colour_from_the_day_before(self) -> None:
        up, _ = _check(self.BASE, rows=self._rows(prev=[8.23, 8.23, 8.23, 7.90]))
        self.assertEqual(_group(up), "符合", "T 字涨停算红K")
        rows = self._rows(prev=[7.70, 7.70, 7.70, 7.60])
        rows[-1][1:5] = [6.93] * 4
        down, _ = _check(self.BASE, rows=rows)
        self.assertEqual((down["gap"], down["kind"]), ("前一天是黑K", "一字跌停"))
        self.assertEqual(down["vol_basis"], "对比 12/18 红K", "前一天是黑K时，和更早的那根红K比")

    def test_condition_4_volume_under_one_third(self) -> None:
        self.assertEqual(self._verdict(rows=self._rows(today_vol=1_734_395)), ("符合", ""))
        self.assertEqual(self._verdict(rows=self._rows(today_vol=1_734_396)), ("不符合", "量是红K的 0.33 倍"))
        quarter, _ = _check(self.BASE, rows=self._rows(today_vol=1_300_000))
        self.assertEqual(quarter["checks"][3]["text"], "量是 12/21 红K的 0.25 倍，不到 1/4")

    def test_what_he_never_mentioned_does_not_count(self) -> None:
        crash = _sector_rows(self.BASE)
        crash[-1][1:5] = [crash[-2][2] * 0.9] * 4
        found, _ = _check(self.BASE, sector=crash, hs=30.0, oc=9)
        self.assertEqual((_group(found), found["turnover"], found["sector_chg"], found["kind"]), ("符合", 30.0, -10.0, "盘中开过 9 次板"))

    def test_other_boards_are_checked_with_their_own_limit(self) -> None:
        for code, full_code, floor in (("300467", "sz300467", 5.93), ("688467", "sz688467", 5.93), ("920467", "bj920467", 5.19)):
            with self.subTest(code):
                found, _ = _check(self.BASE, c=code)
                self.assertEqual((found["code"], found["next_dt_price"]), (full_code.replace("sz688", "sh688"), floor))
                self.assertEqual((found["limit_days"], found["streak"]), (0, 0), "涨 10% 在这些板不是涨停")

    def test_what_is_skipped_outright(self) -> None:
        not_limit = self._rows()
        not_limit[-1][2] = 8.00
        for want, kw in (
            ("ST", {"n": "*ST二六三"}),
            ("ST", {"n": "二六三退"}),
            ("资料不全", {"c": ""}),
            ("跌停已满三天", {"days": 3}),
            ("K线缺当天", {"day": "2026-12-23"}),
            ("K线不足", {"rows": self.BASE["rows"][-10:]}),
            ("K线未跌停", {"rows": not_limit}),
            ("K线未跌停", {"days": 2}),
        ):
            with self.subTest(want=want, change=next(iter(kw))):
                self.assertEqual(_check(self.BASE, **kw), (None, want))

    def test_later_bars_never_leak_in(self) -> None:
        future = self.BASE["rows"] + [["2026-12-23", 6.67, 7.30, 7.60, 6.67, 9_900_000]]
        self.assertEqual(_check(self.BASE, rows=future), _check(self.BASE))

    def test_dirty_pool_numbers(self) -> None:
        found, _ = _check(self.BASE, hs="nan", oc="x", days=None)
        self.assertEqual((found["turnover"], found["oc"], found["days"], found["kind"]), (0.0, 0, 1, "封住后没开过"))


class TestSectors(unittest.TestCase):
    NAMES = ("通信设备", "照明设备Ⅱ", "IT服务Ⅱ", "房地产开发", "房地产服务", "家电零部件Ⅱ", "旅游及景区", "通信")

    def test_names_cut_to_four_characters_still_match(self) -> None:
        for hybk, want in (
            ("通信设备", "通信设备"), ("照明设备", "照明设备Ⅱ"), ("IT服务Ⅱ", "IT服务Ⅱ"), ("房地产开", "房地产开发"),
            ("家电零部", "家电零部件Ⅱ"), ("旅游及景", "旅游及景区"), ("白酒", ""), ("", ""),
        ):
            with self.subTest(hybk):
                self.assertEqual(screener.match_sector(hybk, self.NAMES), want)

    def test_codes_prefer_the_finer_level_and_survive_a_failed_page(self) -> None:
        class _Resp:
            def __init__(self, rows):
                self._raw = json.dumps({"data": {"rank_list": rows}}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self._raw

        def fake_urlopen(req, timeout=8.0):
            url = req.full_url
            if "board_type=hy2" in url and "offset=0" in url:
                return _Resp([{"name": "综合", "code": "pt01801231"}, {"name": "坏代码", "code": "../x"}, "脏数据"])
            if "board_type=hy2" in url:
                raise TimeoutError("down")
            return _Resp([{"name": "综合", "code": "pt01801230"}, {"name": "通信", "code": "pt01801770"}])

        with patch.object(screener.urllib_request, "urlopen", side_effect=fake_urlopen):
            self.assertEqual(screener.fetch_sector_codes(), {"综合": "pt01801231", "通信": "pt01801770"})


class TestRunAndPush(unittest.TestCase):
    HIT = _case("二六三", "2026-12-22")

    def _run(self, pool, bars=None, now=None, sentiment=None, push_when_empty=True, state=None, **kw):
        """跑真正的入口，只把行情接口换掉；返回 (结果, 推送, 状态)。"""
        cfg = watcher.default_config()
        cfg["screener"] = {**screener.default_screener_config(), "push_when_empty": push_when_empty}
        state = {} if state is None else state
        pushed: list[tuple[str, str]] = []

        def fake_notify(title, body, url, ncfg, log, **meta):
            pushed.append((title, body))
            self.assertEqual((meta["group"], meta["category"]), ("NGA-Screener", "screener"))
            return ["bark"]

        def fake_bars(code, count=80, timeout=6.0, fq=None):
            if code.startswith("pt"):
                return _sector_rows(self.HIT)
            rows = (bars or {}).get(code, self.HIT["rows"])
            if isinstance(rows, Exception):
                raise rows
            return rows

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "latest_screener.json"
            with (
                patch.object(screener, "fetch_limit_down_pool", return_value=("20261222", pool)),
                patch.object(screener, "fetch_sector_codes", return_value={"通信服务": "pt01801223"}),
                patch.object(screener.core_sentiment, "fetch_market_sentiment", return_value=sentiment or {"ok": False}),
                patch.object(screener, "fetch_stock_lhb_brief", return_value="12-21 净买-2614万"),
                patch.object(sentinel, "fetch_daily_kline", side_effect=fake_bars),
                patch.object(screener.time, "sleep"),
            ):
                result = screener.check_screener_once(
                    cfg, state, path, watcher.setup_logging(), now_ts=(now or _bj(2026, 12, 22, 20, 10)).timestamp(), notify_fn=fake_notify, **kw
                )
            self.assertEqual(screener.load_latest_screen(path) if path.exists() else None, result, "存盘的和返回的一致")
        return result, pushed, state

    def _stocks(self, *specs: tuple) -> tuple[list[dict], dict[str, list]]:
        """照着二六三造几只票，只改名字、当天的量，需要时再改行业。"""
        pool, bars = [], {}
        for i, (name, volume, *hybk) in enumerate(specs):
            code = f"0024{i:02d}"
            rows = [list(r) for r in self.HIT["rows"]]
            rows[-1][5] = volume
            pool.append({**self.HIT["pool"], "c": code, "n": name, "hybk": hybk[0] if hybk else self.HIT["pool"]["hybk"]})
            bars[f"sz{code}"] = rows
        return pool, bars

    def test_report_says_what_matters(self) -> None:
        pool, bars = self._stocks(("查不到板块", 1_200_000, "没这行业"), ("放量股", 5_000_000))
        pool += [{**self.HIT["pool"], "c": "002999", "n": "ST某某"}, {**self.HIT["pool"], "c": "002998", "n": "四连跌", "days": 4}, self.HIT["pool"]]
        result, pushed, _ = self._run(pool, bars, sentiment={"ok": True, "summary": "情绪62分"})
        self.assertEqual([c["name"] for c in result["candidates"]], ["二六三"])
        self.assertEqual([c["name"] for c in result["to_judge"]], ["查不到板块"])
        self.assertEqual([(c["name"], c["gap"]) for c in result["others"]], [("放量股", "量是红K的 0.96 倍")])
        self.assertEqual(result["rejected"], {"ST": 1, "跌停已满三天": 1, "没缩量": 1})
        self.assertEqual(result["original"], list(screener.ORIGINAL))
        self.assertFalse(result["partial_day"])
        title, body = pushed[0]
        self.assertEqual(title, "[缩量双跌停·12-22] 符合 1 只：二六三；你来定 1 只：查不到板块")
        self.assertEqual(event_bus.infer_event_category(title=title), "screener")
        for text in (
            "【缩量双跌停·12/22】符合 1 只\n跌停池 5 只，按阿狼主楼原文逐条核对。\n短线生态：情绪62分\n",
            "\n符合\n1. 二六三 002467　收盘 7.41，次日跌停价 6.67，等第二天开板\n",
            "   1 板块：通信服务 20 日 +1.1%，跌停当天 -1.3%\n   2 个股：10 日涨 96%，6 个涨停，最长 3 连板\n",
            "   3 前一天：放量红K +6.5%，量是 20 日均量的 3.1 倍，上影 0.9%\n   4 缩量：量是 12/21 红K的 0.27 倍\n",
            "   参考，原文没有：换手 10.41%，封住后没开过\n   近7日龙虎榜：12-21 净买-2614万\n",
            "\n你来定，标出来的那条程序判不了，其余都对上了\n1. 查不到板块", "   1 板块（你来定）：没这行业走势没取到，自己看一眼\n", "红K的 0.23 倍，不到 1/4\n",
            "买：「第二天或第三天的打开跌停板的时候买入」", "没缩量 1 只", "每只差在哪，网页「盘面」里有", "边缘打野模块",
        ):
            self.assertIn(text, body)
        self.assertNotIn("放量股", body, "不符合的票不推到手机上")
        for made_up in ("止损", "差一条", "对上 1 只"):
            self.assertNotIn(made_up, body)

    def test_nothing_found(self) -> None:
        pool, bars = self._stocks(("放量股", 5_000_000))
        _, pushed, _ = self._run(pool, bars)
        self.assertEqual(pushed[0][0], "[缩量双跌停·12-22] 没有符合的")
        self.assertIn("【缩量双跌停·12/22】没有符合的\n", pushed[0][1])
        self.assertNotIn("怎么做", pushed[0][1])
        self.assertEqual(self._run(pool, bars, push_when_empty=False)[1], [])

    def test_one_to_judge_is_worth_a_push(self) -> None:
        _, pushed, _ = self._run(*self._stocks(("查不到板块", 1_200_000, "没这行业")), push_when_empty=False)
        self.assertEqual(pushed[0][0], "[缩量双跌停·12-22] 你来定 1 只：查不到板块")
        self.assertIn("没有符合的", pushed[0][1])

    def test_the_rest_is_sorted_by_how_close_it_is(self) -> None:
        pool, bars = self._stocks(("差两条", 2_300_000), ("量大", 5_000_000), ("量略大", 2_300_000))
        bars["sz002400"][-2][1] = 8.30  # 前一天改成黑K
        result, _, _ = self._run(pool, bars)
        self.assertEqual([c["name"] for c in result["others"]], ["量略大", "量大", "差两条"])
        self.assertEqual(result["rejected"], {"没缩量": 3})

    def test_long_lists_are_sorted_and_capped(self) -> None:
        result, pushed, _ = self._run(*self._stocks(*((f"股票{i}", 1_400_000 - i * 20_000) for i in range(10))))
        self.assertEqual([c["name"] for c in result["candidates"]], [f"股票{i}" for i in range(9, -1, -1)])
        title, body = pushed[0]
        self.assertEqual(title, "[缩量双跌停·12-22] 符合 10 只：股票9、股票8、股票7 等")
        self.assertIn("8. 股票2 ", body)
        self.assertNotIn("股票1 ", body)
        self.assertIn("另有 2 只", body)

    def test_usual_push_fits_the_phone_limit(self) -> None:
        """Bark 正文超过 3400 字节会被截断；列三只票的一晚要能完整送到。"""
        _, pushed, _ = self._run(*self._stocks(("甲甲甲甲", 1_400_000), ("乙乙乙乙", 1_500_000), ("丙丙丙丙", 1_600_000, "没这行业")))
        self.assertLess(len(pushed[0][1].encode("utf-8")), 3000)

    def test_broken_feeds_do_not_stop_the_run(self) -> None:
        bad = {**self.HIT["pool"], "c": "002777", "n": "拉不到"}
        result, pushed, _ = self._run([bad, self.HIT["pool"]], {"sz002777": TimeoutError("down")})
        self.assertEqual((result["rejected"], len(result["candidates"])), ({"日K没取到": 1}, 1))
        self.assertEqual([(c["name"], c["gap"]) for c in result["others"]], [("拉不到", "日K没取到，没核对")])
        self.assertIn("日K没取到，没核对，自己看一眼：拉不到", pushed[0][1])

    def test_one_timeout_is_retried(self) -> None:
        calls: list[int] = []

        def flaky() -> str:
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError("read timed out")
            return "ok"

        with patch.object(screener.time, "sleep"):
            self.assertEqual(screener._twice(flaky), "ok")
            with self.assertRaises(TimeoutError):
                screener._twice(lambda: (_ for _ in ()).throw(TimeoutError("down")))

    def test_failed_lhb_lookup_does_not_look_like_never_listed(self) -> None:
        logger = watcher.setup_logging()
        with patch.object(screener.time, "sleep"), patch.object(screener.urllib_request, "urlopen", side_effect=TimeoutError("down")) as opened:
            with self.assertLogs(logger, "WARNING"):
                self.assertEqual(screener.fetch_stock_lhb_brief("002467", "2026-12-22", logger=logger), screener.LHB_FAILED)
        self.assertEqual(opened.call_count, 2)

    def test_running_before_the_close_is_flagged(self) -> None:
        result, pushed, state = self._run([self.HIT["pool"]], now=_bj(2026, 12, 22, 14, 15), force=True, push_override=True)
        self.assertTrue(result["partial_day"])
        self.assertIn("还没收盘", pushed[0][1])
        self.assertNotIn("last_run_date", state["screener"], "白天手动跑，不占用今晚的自动推送")
        result, _, _ = self._run([self.HIT["pool"]], now=_bj(2026, 12, 23, 10, 0), force=True, push_override=False, date_yyyymmdd="20261222")
        self.assertFalse(result["partial_day"], "补看过去某天，量是完整的")

    def test_nightly_schedule_runs_once(self) -> None:
        pool = [self.HIT["pool"]]
        self.assertEqual(self._run(pool, now=_bj(2026, 12, 19, 20, 10))[:2], (None, []), "周六")
        self.assertEqual(self._run(pool, now=_bj(2026, 12, 22, 19, 0))[:2], (None, []), "没到点")
        _, pushed, state = self._run(pool)
        self.assertEqual((len(pushed), state["screener"]["last_run_date"]), (1, "2026-12-22"))
        self.assertEqual(self._run(pool, now=_bj(2026, 12, 22, 20, 20), state=state)[:2], (None, []), "同晚不重跑")
        self.assertEqual(self._run(pool, now=_bj(2026, 12, 23, 20, 10))[:2], (None, []), "接口还停在昨天：当作休市")


if __name__ == "__main__":
    unittest.main()
