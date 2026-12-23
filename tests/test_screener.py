from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
    if found is None:
        return "跳过"
    if not found["shrunk"] or found["misses"] > 1:
        return "不列"
    return "差一条" if found["misses"] else "对上"


class TestAgainstHisOwnWords(unittest.TestCase):
    """拿阿狼举例、点名、买过和否掉的票验收：规则可以比他宽，不能比他自己做过的还严。"""

    def test_stocks_he_named_or_traded_are_listed(self) -> None:
        for key, gap in {
            ("盛新锂能", "2025-11-21"): "",
            ("烽火通信", "2026-01-15"): "",
            ("巨力索具", "2026-01-15"): "",
            ("海格通信", "2026-01-15"): "",
            ("英维克", "2026-04-21"): "",
            ("龙州股份", "2025-12-16"): "板块 20 日 -3.9%",
            ("中曼石油", "2026-02-02"): "前一天是黑K",
            ("洲际油气", "2026-02-02"): "前一天是黑K",
            ("再升科技", "2026-05-29"): "量是红K的 0.37 倍",
            ("再升科技", "2026-06-01"): "量是红K的 0.37、0.03 倍",
        }.items():
            with self.subTest(key):
                found, _ = _check(_case(*key))
                self.assertEqual((_group(found), found["gap"]), ("差一条" if gap else "对上", gap))

    def test_stocks_he_turned_down_are_not_presented_as_a_match(self) -> None:
        for key, group, gap in (
            (("一鸣食品", "2026-12-15"), "不列", "量是红K的 0.51 倍"),
            (("证通电子", "2026-12-15"), "不列", "前一天是黑K、10 日只涨 12%"),
            (("华东重机", "2026-12-15"), "不列", "量是红K的 2.02 倍、前一天是黑K"),
            (("华东重机", "2026-12-16"), "不列", "量是红K的 2.02、0.21 倍、前一天是黑K"),
            (("顺灏股份", "2026-01-14"), "不列", "量是红K的 0.38、0.67 倍"),
            (("立昂微", "2026-07-02"), "不列", "量是红K的 0.69 倍、10 日只涨 20%"),
            (("峨眉山Ａ", "2026-12-16"), "差一条", "量是红K的 0.42 倍"),
        ):
            with self.subTest(key):
                found, _ = _check(_case(*key))
                self.assertEqual((_group(found), found["gap"]), (group, gap))

    def test_stocks_the_old_rules_dropped(self) -> None:
        for name, ratio, floor in (("二六三", 0.274, 6.67), ("汇源通信", 0.33, 10.22)):
            with self.subTest(name):
                found, _ = _check(_case(name, "2026-12-22"))
                self.assertEqual(_group(found), "对上")
                self.assertEqual((found["vol_ratio"], found["next_dt_price"], found["vol_basis"]), (ratio, floor, "对比 12/21 红K"))

    def test_one_he_bought_against_his_own_text_is_still_explained(self) -> None:
        found, _ = _check(_case("圣阳股份", "2026-04-21"))
        self.assertTrue(found["shrunk"])
        self.assertEqual(found["gap"], "量是红K的 0.49 倍、前一天是黑K")


class TestRules(unittest.TestCase):
    BASE = _case("二六三", "2026-12-22")  # 前一天红K 7.70 → 8.23，量 5203188；当天跌停收 7.41

    def _rows(self, prev=None, prev_vol=None, today_vol=None) -> list[list]:
        rows = [list(r) for r in self.BASE["rows"]]
        if prev:
            rows[-2][1:5] = prev
        if prev_vol:
            rows[-2][5] = prev_vol
        if today_vol:
            rows[-1][5] = today_vol
        return rows

    def _verdict(self, **kw) -> tuple[str, str]:
        found, _ = _check(self.BASE, **kw)
        return _group(found), found["reason"]

    def test_turnover_and_a_bad_sector_day_no_longer_reject(self) -> None:
        crash = _sector_rows(self.BASE)
        crash[-1][1:5] = [crash[-2][2] * 0.9] * 4
        found, _ = _check(self.BASE, sector=crash, hs=30.0)
        self.assertEqual(_group(found), "对上")
        self.assertEqual((found["turnover"], found["sector_chg"]), (30.0, -10.0))

    def test_volume_lines_are_one_third_and_one_half(self) -> None:
        for today, want in ((1_734_395, ("对上", "")), (1_734_396, ("差一条", "缩量")), (2_601_593, ("差一条", "缩量")), (2_601_594, ("不列", "缩量"))):
            with self.subTest(today):
                self.assertEqual(self._verdict(rows=self._rows(today_vol=today)), want)

    def test_the_day_before_must_be_red_and_heavy(self) -> None:
        self.assertEqual(self._verdict(rows=self._rows(prev=[8.24, 8.23, 8.30, 7.46])), ("差一条", "前一天"))
        found, _ = _check(self.BASE, rows=self._rows(prev_vol=600_000, today_vol=100_000))
        self.assertEqual((_group(found), found["gap"]), ("差一条", "前一天红K没放量"))

    def test_flat_candle_takes_its_colour_from_the_day_before(self) -> None:
        up, _ = _check(self.BASE, rows=self._rows(prev=[8.23, 8.23, 8.23, 7.90]))
        self.assertEqual(_group(up), "对上", "T 字涨停算红K")
        rows = self._rows(prev=[7.70, 7.70, 7.70, 7.60])
        rows[-1][1:5] = [6.93] * 4
        down, _ = _check(self.BASE, rows=rows)
        self.assertEqual((down["gap"], down["kind"]), ("前一天是黑K", "一字跌停"))
        self.assertEqual(down["vol_basis"], "对比 12/18 红K", "前一天是黑K时，和更早的那根红K比")

    def test_rally_line(self) -> None:
        for start, want in ((6.33, ("对上", "")), (6.34, ("差一条", "个股"))):  # 涨到 8.23 分别是 +30.02% 和 +29.81%
            rows = self._rows()
            for r in rows[-12:-2]:
                r[1:5] = [start] * 4
            with self.subTest(start):
                self.assertEqual(self._verdict(rows=rows), want)

    def test_missing_sector_is_left_to_the_reader(self) -> None:
        for sector in (None, [], _sector_rows(self.BASE)[-10:]):
            found, _ = _check(self.BASE, sector=sector)
            self.assertEqual((_group(found), found["sector_chg"]), ("对上", None))
            self.assertIsNone(found["checks"][-1]["ok"])
            self.assertIn("没取到", found["checks"][-1]["text"])
        falling = _sector_rows(self.BASE)
        falling[0][1:5] = [9999.0] * 4
        self.assertEqual(self._verdict(sector=falling), ("差一条", "板块"))

    def test_what_is_skipped_outright(self) -> None:
        not_limit = self._rows()
        not_limit[-1][2] = 8.00
        for want, kw in (
            ("ST/非主板", {"n": "*ST二六三"}),
            ("ST/非主板", {"n": "二六三退"}),
            ("ST/非主板", {"c": "300467"}),
            ("ST/非主板", {"c": "688467"}),
            ("ST/非主板", {"c": ""}),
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

    def _stocks(self, *specs: tuple[str, int]) -> tuple[list[dict], dict[str, list]]:
        """照着二六三造几只票，只改名字和当天的量。"""
        pool, bars = [], {}
        for i, (name, volume) in enumerate(specs):
            code = f"0024{i:02d}"
            rows = [list(r) for r in self.HIT["rows"]]
            rows[-1][5] = volume
            pool.append({**self.HIT["pool"], "c": code, "n": name})
            bars[f"sz{code}"] = rows
        return pool, bars

    def test_report_says_what_matters(self) -> None:
        pool, bars = self._stocks(("差一条股", 2_300_000), ("放量股", 5_000_000))
        pool += [{**self.HIT["pool"], "c": "002999", "n": "ST某某"}, {**self.HIT["pool"], "c": "002998", "n": "四连跌", "days": 4}, self.HIT["pool"]]
        result, pushed, _ = self._run(pool, bars, sentiment={"ok": True, "summary": "情绪62分"})
        self.assertEqual([c["name"] for c in result["candidates"]], ["二六三"])
        self.assertEqual([c["name"] for c in result["near_misses"]], ["差一条股"])
        self.assertEqual([(c["name"], c["gap"]) for c in result["others"]], [("放量股", "量是红K的 0.96 倍")])
        self.assertEqual(result["rejected"], {"ST/非主板": 1, "跌停已满三天": 1, "没缩量": 1})
        self.assertFalse(result["partial_day"])
        title, body = pushed[0]
        self.assertEqual(title, "[双跌停筛选·12-22] 对上 1 只：二六三；差一条 1 只：差一条股")
        for text in (
            "【缩量双跌停·12/22】四条都对上 1 只，差一条 1 只", "短线生态：情绪62分", "1. 二六三 002467　收盘 7.41，次日跌停价 6.67，等第二天开板",
            "   缩量：量是 12/21 红K的 0.27 倍\n", "   差在缩量：量是 12/21 红K的 0.44 倍，要小于 1/3", "前一天：红K +6.5%，量是 20 日均量的 3.1 倍",
            "个股：10 日涨 96%，6 个涨停，最长 3 连板", "板块：通信服务 20 日 +1.1%，跌停当天 -1.3%", "参考：换手 10.41%，封住后没开过",
            "近7日龙虎榜：12-21 净买-2614万", "「第二天或第三天的打开跌停板的时候买入」", "没缩量 1 只", "边缘打野模块",
        ):
            self.assertIn(text, body)
        self.assertNotIn("止损", body, "他没给过止损数字，不替他编")

    def test_nothing_found(self) -> None:
        pool, bars = self._stocks(("放量股", 5_000_000))
        _, pushed, _ = self._run(pool, bars)
        self.assertEqual(pushed[0][0], "[双跌停筛选·12-22] 没有对得上的")
        self.assertIn("次日不用盯", pushed[0][1])
        self.assertNotIn("怎么做", pushed[0][1])
        self.assertEqual(self._run(pool, bars, push_when_empty=False)[1], [])

    def test_a_single_near_one_is_worth_a_push(self) -> None:
        _, pushed, _ = self._run(*self._stocks(("差一条股", 2_300_000)), push_when_empty=False)
        self.assertEqual(pushed[0][0], "[双跌停筛选·12-22] 差一条 1 只：差一条股")

    def test_two_misses_are_named_but_not_detailed(self) -> None:
        pool, bars = self._stocks(("差两条股", 2_300_000), ("放量股", 5_000_000))
        bars["sz002400"][-2][1] = 8.30  # 前一天改成黑K
        result, pushed, _ = self._run(pool, bars)
        self.assertEqual(result["rejected"], {"差两条以上": 1, "没缩量": 1})
        self.assertEqual([c["name"] for c in result["others"]], ["差两条股", "放量股"])
        self.assertIn("差两条以上，只报名字：差两条股\n", pushed[0][1])

    def test_long_lists_are_sorted_and_capped(self) -> None:
        result, pushed, _ = self._run(*self._stocks(*((f"股票{i}", 1_400_000 - i * 20_000) for i in range(10))))
        self.assertEqual([c["name"] for c in result["candidates"]], [f"股票{i}" for i in range(9, -1, -1)])
        title, body = pushed[0]
        self.assertEqual(title, "[双跌停筛选·12-22] 对上 10 只：股票9、股票8、股票7 等")
        self.assertIn("8. 股票2 ", body)
        self.assertNotIn("股票1 ", body)
        self.assertIn("另有 2 只", body)

    def test_usual_push_fits_the_phone_limit(self) -> None:
        """Bark 正文超过 3400 字节会被截断；列三只票的一晚要能完整送到。"""
        _, pushed, _ = self._run(*self._stocks(("甲甲甲甲", 1_400_000), ("乙乙乙乙", 1_500_000), ("丙丙丙丙", 2_300_000)))
        self.assertLess(len(pushed[0][1].encode("utf-8")), 3000)

    def test_broken_feeds_do_not_stop_the_run(self) -> None:
        bad = {**self.HIT["pool"], "c": "002777", "n": "拉不到"}
        result, pushed, _ = self._run([bad, self.HIT["pool"]], {"sz002777": TimeoutError("down")})
        self.assertEqual((result["rejected"], len(result["candidates"])), ({"日K没取到": 1}, 1))
        self.assertEqual([(c["name"], c["gap"]) for c in result["others"]], [("拉不到", "日K没取到，没核对")])
        self.assertIn("日K没取到，没核对，自己看一眼：拉不到", pushed[0][1])

        alone, pushed, _ = self._run([bad], {"sz002777": TimeoutError("down")})
        self.assertEqual(alone["candidates"] + alone["near_misses"], [])
        self.assertNotIn("不用盯", pushed[0][1], "没核对过的票，不能替人说不用盯")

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
