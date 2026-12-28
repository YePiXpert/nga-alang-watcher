"""箱体、止损、止盈跟着行情算：线在哪、什么时候重算、什么时候提醒、页面上怎么说。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from core import market_data, market_view, strategy, sync_schema
from server import sentinel, watcher
from server.web_ui import MonitorManager

DAYS = ["12-08", "12-09", "12-10", "12-11", "12-14", "12-15", "12-16", "12-17", "12-18", "12-21", "12-22", "12-23", "12-24", "12-25"]
LOWS = [0.80, 0.79, 0.78, 0.78, 0.79, 0.79, 0.80, 0.81, 0.81, 0.80, 0.76, 0.73, 0.72, 0.70]
TODAY = "2026-12-28"


def rows(lows: list[float] = LOWS, days: list[str] = DAYS) -> list[list]:
    """日K：最高比最低高 0.02，收在中间。"""
    return [[f"2026-{d}", low + 0.01, round(low + 0.01, 3), round(low + 0.02, 3), low, 1e8] for d, low in zip(days, lows)]


def bj(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day} {clock}:00").replace(tzinfo=market_data.BEIJING_TZ)


def swing(price: float = 0.704, high: float = 0.715, low: float = 0.688, day: str = TODAY, **more) -> dict:
    return strategy.compute_swing_and_protection(rows(), price, today_str=day, live_high=high, live_low=low, **more)


class TestLines(unittest.TestCase):
    def test_the_box_is_the_last_five_finished_days(self) -> None:
        got = swing()
        self.assertEqual((got["low_5d"], got["high_5d"], got["low_5d_date"], got["range_to"]), (0.70, 0.82, "2026-12-25", "2026-12-25"))
        self.assertEqual((got["low_13d"], got["high_13d"]), (0.70, 0.83))
        self.assertEqual(got["stop_13d_price"], 0.679, "箱体下沿再往下 3%")
        falling = swing(price=0.672, low=0.670)
        self.assertEqual((falling["low_5d"], falling["stop_13d_price"], falling["stop_13d_breached"]), (0.70, 0.679, True), "今天跌出新低，线不能跟着往下跑，不然永远跌不破")

    def test_the_box_moves_on_after_the_close(self) -> None:
        done = swing(day_done=True)
        self.assertEqual((done["low_5d"], done["high_5d"], done["low_5d_date"], done["range_to"]), (0.688, 0.78, TODAY, TODAY))
        self.assertEqual(done["stop_13d_price"], round(0.688 * 0.97, 4))
        with_bar = strategy.compute_swing_and_protection([*rows(), [TODAY, 0.70, 0.704, 0.715, 0.688, 1e8]], 0.704, today_str=TODAY, live_high=0.715, live_low=0.688)
        self.assertEqual((with_bar["low_5d"], with_bar["range_to"]), (0.70, "2026-12-25"), "日K里已经有今天这一根，没收盘也不算")
        slow_bar = strategy.compute_swing_and_protection([*rows(), [TODAY, 0.70, 0.704, 0.71, 0.69, 1e8]], 0.704, today_str=TODAY, live_high=0.80, live_low=0.688, day_done=True)
        self.assertEqual((slow_bar["low_5d"], slow_bar["high_5d"]), (0.688, 0.80), "日K的最高最低比行情慢，以行情为准")
        self.assertEqual(market_data.compute_daily_technicals_from_rows(rows([0.75, 0.70, 0.72, 0.70, 0.73], DAYS[:5]))["low_5d_date"], "2026-12-11", "一样低的，说离得最近的那天")

    def test_every_buying_day_has_its_own_stop(self) -> None:
        got = [(e["from"][5:], e["to"][5:], e["stop"], e["broken"]) for e in swing()["entry_stops"]]
        self.assertEqual(got, [
            ("12-28", "12-28", 0.6674, False), ("12-25", "12-25", 0.679, False), ("12-24", "12-24", 0.6984, False), ("12-23", "12-23", 0.7081, True),
            ("12-22", "12-22", 0.7372, True), ("12-18", "12-21", 0.7663, True), ("12-10", "12-17", 0.7566, True),
        ], "最近 13 个交易日；今天的先按到现在的最低价算")
        self.assertEqual(strategy.entry_stops([], 0.7), [])
        self.assertTrue(strategy.entry_stops([(TODAY, 0.70)], 0.679)[0]["broken"], "正好跌到线上也算破")
        deeper = strategy.compute_swing_and_protection([*rows(), [TODAY, 0.70, 0.704, 0.715, 0.68, 1e8]], 0.704, today_str=TODAY, live_high=0.715, live_low=0.688, day_done=True)
        self.assertEqual((deeper["entry_stops"][0]["stop"], deeper["stop_13d_price"]), (0.6596, 0.6596), "行情和日K的最低价不一样，取低的")

    def test_the_wave_low_takes_today_in_after_the_close(self) -> None:
        bars = [*rows(), [TODAY, 0.70, 0.66, 0.70, 0.65, 1e8]]
        got = [strategy.compute_swing_and_protection(bars, 0.66, today_str=TODAY, live_high=0.70, live_low=0.65, day_done=done)["swing_low"] for done in (False, True)]
        self.assertEqual(got, [0.70, 0.65])

    def test_nothing_to_go_on(self) -> None:
        got = strategy.compute_swing_and_protection([], 0.7, today_str=TODAY)
        self.assertEqual((got["low_5d"], got["stop_13d_price"], got["stop_13d_breached"], got["entry_stops"], got["range_to"]), (0.0, 0.0, False, [], ""))

    def test_falling_through_the_old_low_on_heavy_volume_is_seen(self) -> None:
        days = [f"2026-{m:02d}-{d:02d}" for m in (9, 10, 11) for d in range(1, 29)]
        bars = [[d, p, p, p + 10, p - 10, 1e8] for d, p in zip(days, [3000] * (len(days) - 13) + [3600] * 13)]
        got = strategy.evaluate_market_regime(bars, {"price": 3560.0}, market_vol_delta_pct=20.0, today_str="2026-12-01")
        self.assertEqual((got["effective_state"], got["stage"]), ("RISK", "放量破前低·风险期"), "以前把今天也算进前低，永远破不了")
        self.assertEqual((got["index_prev_ma20"], got["index_ma20"]), (3390.0, 3418.0), "昨天的 20 日线不含今天")
        self.assertIsNone(got["index_prev_ma144"], "不到 144 天，就没有这条线")
        long = [[f"d{i:03d}", p, p, p, p, 1e8] for i, p in enumerate([3000] * 143 + [3144, 5000])]
        self.assertEqual(strategy.evaluate_market_regime(long, {"price": 5000.0}, today_str="d144")["index_prev_ma144"], 3001.0)


class TestTargets(unittest.TestCase):
    def test_old_settings_that_were_never_touched_go_live(self) -> None:
        old = {"box_low": 0.766, "box_high": 0.831, "stop_loss": 0.753, "index_support": 3600.0, "gauge_shrink_yi": 135.0, "cost_price": 1.0}
        self.assertEqual(sentinel.upgrade_lines(old), {**old, "levels_auto": True, "gauge_shrink_yi": 130.0})
        mine = {**old, "stop_loss": 0.7, "gauge_shrink_yi": 120.0}
        self.assertEqual(sentinel.upgrade_lines(mine), {**mine, "levels_auto": False}, "自己改过的，照旧")
        for told in (True, False):
            self.assertEqual(sentinel.upgrade_lines({**old, "levels_auto": told}), {**old, "levels_auto": told}, "选过的不再动")

    def test_the_config_file_is_read_that_way(self) -> None:
        path = Path(tempfile.mkdtemp()) / "config.json"
        path.write_text(json.dumps({"sentinel": {"box_low": 0.766, "stop_loss": 0.753, "gauge_shrink_yi": 135.0}}), encoding="utf-8")
        got = watcher.load_config(path)["sentinel"]
        self.assertEqual((got["levels_auto"], got["gauge_shrink_yi"]), (True, 130.0))
        path.write_text(json.dumps({"sentinel": {"box_low": 0.68, "box_high": 0.8}}), encoding="utf-8")
        got = watcher.load_config(path)["sentinel"]
        self.assertEqual((got["levels_auto"], got["box_low"], got["stop_loss"]), (False, 0.68, 0.0))
        path.write_text("{}", encoding="utf-8")
        self.assertTrue(watcher.load_config(path)["sentinel"]["levels_auto"])

    def test_where_the_lines_come_from(self) -> None:
        snap = {"swing_protection": swing(), "regime": {"index_ma20": 3619.0}}
        got = sentinel.build_targets(sentinel.default_sentinel_config(), snap)
        self.assertEqual({k: got[k] for k in ("auto", "box_low", "box_high", "stop_loss", "index_support")}, {"auto": True, "box_low": 0.70, "box_high": 0.82, "stop_loss": 0.679, "index_support": 3619.0})
        mine = {**sentinel.default_sentinel_config(), "levels_auto": False, "box_low": 0.6, "stop_loss": 0.5}
        got = sentinel.build_targets(mine, snap)
        self.assertEqual((got["auto"], got["box_low"], got["box_high"], got["stop_loss"]), (False, 0.6, 0.0, 0.5))
        self.assertEqual(sentinel.build_targets(sentinel.default_sentinel_config(), {})["stop_loss"], 0.0, "还没扫描过，就是没有这条线")
        self.assertEqual((got["own"], sentinel.build_targets({**mine, "levels_auto": True, "alerts": [{"code": "sh588170", "high_price": 0.95}]}, snap)["own"]), ({"box_low": 0.6}, {"box_high": 0.95}), "关掉自动时，设置页先填自己设过的价")

    def test_which_day_the_quote_is_from(self) -> None:
        self.assertEqual(sentinel.trade_day([{"time": "20261225150003"}], "2026-12-27"), "2026-12-25", "周日看到的还是周五的")
        self.assertEqual(sentinel.trade_day([{}, {"time": "20261228103000"}], TODAY), TODAY)
        self.assertEqual(sentinel.trade_day([{"time": ""}, {"time": "x"}], TODAY), TODAY, "行情没给时间，就按日历")
        self.assertEqual(sentinel.trade_day([{"time": "20270105100000"}], TODAY), TODAY, "不能跑到将来")


class TestScan(unittest.TestCase):
    """真的扫一遍，行情和日K是假的，不联网。"""

    def scan(self, now: datetime, stamp: str = "", before: dict | None = None, own: dict | None = None, state: dict | None = None, minutes: list | None = None, sent: list | None = None) -> dict:
        def quote(price: float, high: float, low: float) -> dict:
            return {"name": "x", "price": price, "prev_close": price, "open": price, "chg_pct": 0.0, "high": high, "low": low, "amount_yi": 10.0, "turnover": 1.0, "time": stamp or f"{now:%Y%m%d%H%M%S}"}

        quotes = {"sh588170": quote(0.704, 0.715, 0.688), "sh000001": quote(3552.0, 3560.0, 3540.0)}
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        path = Path(box.name) / "snap.json"
        if before is not None:
            sentinel.save_sentinel_snapshot(path, before)
        if state is None:
            state = {"sentinel": {"last_poll_ts": now.timestamp() - 5}} if before is not None else {}
        cfg = watcher.default_config()
        cfg["sentinel"].update(own or {})
        with (
            patch.object(sentinel, "fetch_quotes", return_value=quotes),
            patch.object(sentinel, "fetch_daily_kline", return_value=rows()),
            patch.object(sentinel, "fetch_minute_kline", side_effect=lambda code, period, **k: (minutes or []) if period == "m1" else []),
        ):
            return sentinel.check_sentinel_once(cfg, state, path, watcher.setup_logging(), now_ts=now.timestamp(), force=before is None, notify_fn=lambda title, *a, **k: sent.append(title) if sent is not None else [])

    def test_the_lines_move_on_at_the_close(self) -> None:
        box = lambda snap: [snap["targets"][k] for k in ("box_low", "box_high", "stop_loss")]  # noqa: E731
        self.assertEqual(box(self.scan(bj(TODAY, "14:59"))), [0.70, 0.82, 0.679], "没收盘，今天不算")
        self.assertEqual(box(self.scan(bj(TODAY, "15:00"))), [0.688, 0.78, 0.6674], "收盘了，今天算进来，最早的一天出去")
        self.assertEqual(box(self.scan(bj("2026-12-29", "08:30"), stamp="20261228150003")), [0.688, 0.78, 0.6674], "第二天开盘前，看到的还是昨天的行情，昨天是走完了的")

    def test_the_first_scan_after_the_update_does_not_wait(self) -> None:
        now = bj(TODAY, "20:00")
        old = {"symbol": {"price": 0.7}, "targets": {"box_low": 0.766, "stop_loss": 0.753}}
        self.assertEqual(self.scan(now, before=old)["targets"]["stop_loss"], 0.6674, "上一版留下的快照还是写死的数，马上重扫，不等半小时")
        self.assertEqual(self.scan(now, before={**old, "targets": {**old["targets"], "auto": True}})["targets"]["stop_loss"], 0.753, "已经是新的，就按平时的间隔来")


    def test_a_touch_between_two_looks_is_not_lost(self) -> None:
        """一分钟看一次。中间碰到自己设的价又回去的，从一分钟线里找回来；设价以前碰过的不算。"""
        own = {"alerts": [{"code": "sh588170", "enabled": True, "high_price": None, "low_price": 0.70, "pct_limit": None}]}
        bar = lambda clock, low: [f"20261228{clock}", "0.703", "0.704", "0.705", str(low), "1.0", {}, "0.1"]  # noqa: E731
        state: dict = {}
        sent: list[str] = []
        self.scan(bj(TODAY, "10:01"), own={"alerts": []}, state=state, sent=sent, minutes=[bar("0959", 0.699)])
        self.scan(bj(TODAY, "10:02"), own=own, state=state, sent=sent, minutes=[bar("0959", 0.699), bar("1001", 0.700), bar("1002", 0.701)])
        self.assertEqual(sent, [], "设价以前碰过的")
        self.scan(bj(TODAY, "10:03"), own=own, state=state, sent=sent, minutes=[bar("1002", 0.701), bar("1003", 0.699)])
        self.assertEqual(sent, ["[到价] x 刚才跌到过 0.699，你设的是 0.700"])
        self.scan(bj(TODAY, "10:04"), own=own, state=state, sent=sent, minutes=[bar("1004", 0.698)])
        self.assertEqual(len(sent), 1, "一天一次")

    def test_a_holiday_does_not_repeat_the_day_before(self) -> None:
        own = {"alerts": [{"code": "sh588170", "enabled": True, "high_price": None, "low_price": 0.71, "pct_limit": None}]}
        sent: list[str] = []
        self.scan(bj("2027-01-01", "10:00"), stamp="20261231150003", own=own, sent=sent)
        self.assertEqual(sent, [], "元旦看到的还是昨天的行情")
        self.scan(bj("2026-12-31", "10:00"), own=own, sent=sent)
        self.assertEqual(sent, ["[到价] x 跌到 0.704，你设的是 0.710"])


class TestSignals(unittest.TestCase):
    def fire(self, price: float, chg: float = -2.0, cfg: dict | None = None, state: dict | None = None, at: datetime = bj(TODAY, "10:45"), reached: tuple | None = None, **snap) -> dict[str, dict]:
        cfg = {**sentinel.default_sentinel_config(), **(cfg or {})}
        full = {"symbol": {"name": "科创半导体ETF", "price": price, "chg_pct": chg, "low": price, "high": 0.75, "est_amount_yi": 100.0}, "swing_protection": swing(price=price, low=price), "technicals": {}, "index": {}, **snap}
        full["targets"] = sentinel.build_targets(cfg, full)
        return {s["key"]: s for s in sentinel.evaluate_sentinel_signals(cfg, full, {} if state is None else state, at, reached)}

    def test_a_real_break_is_told_with_his_words(self) -> None:
        self.assertNotIn("stop_loss_breach", self.fire(0.680))
        got = self.fire(0.678)["stop_loss_breach"]
        self.assertEqual((got["title"], got["level"]), ("[风控红线] 科创半导体ETF 跌破止损线 0.679，现价 0.678 (-2.00%)", "timeSensitive"))
        self.assertIn("近 5 个交易日最低 0.700（12-25），再往下 3% 是 0.679。", got["body"])
        self.assertIn("「13日内跌破波段低点的-3%没有收回 直接止损」", got["body"])
        mine = self.fire(0.678, cfg={"levels_auto": False, "stop_loss": 0.69})["stop_loss_breach"]
        self.assertIn("已跌破你设的止损价 0.690", mine["body"])
        self.assertNotIn("原话", mine["body"], "自己填的，不说成他的")

    def test_the_edges_of_a_live_box_call_nothing(self) -> None:
        self.assertEqual(self.fire(0.701), {})
        self.assertEqual(self.fire(0.819, chg=2.0), {})
        mine = {"levels_auto": False, "box_low": 0.70, "box_high": 0.82}
        self.assertIn("low_buy_zone", self.fire(0.701, cfg=mine))
        self.assertIn("high_sell_zone", self.fire(0.819, chg=2.0, cfg=mine))

    def test_a_price_set_by_hand_is_still_told(self) -> None:
        """连着云端的悬浮窗，主标的的「涨到 / 跌到」自己不响，等云端说。箱体自动算以后，云端要自己认得它们。"""
        synced = lambda **a: sync_schema.apply_sync_state_to_sentinel_cfg(sentinel.default_sentinel_config(), {"alerts": [{"code": "sh588170", **a}, {"code": "sz300308", "low_price": 999.0}]})  # noqa: E731
        self.assertEqual(self.fire(0.701, cfg=synced(low_price=0.70)), {})
        state: dict = {}
        ((key, got),) = self.fire(0.699, cfg=synced(low_price=0.70), state=state).items()
        self.assertEqual((got["title"], got["level"]), ("[到价] 科创半导体ETF 跌到 0.699，你设的是 0.700", "timeSensitive"))
        self.assertEqual(self.fire(0.698, cfg=synced(low_price=0.70), state=state), {}, "同一个价一天一次")
        self.assertEqual(len(self.fire(0.698, cfg=synced(low_price=0.698), state=state)), 1, "当天改了价，算新的")
        self.assertEqual([s["title"] for s in self.fire(0.75, chg=1.0, cfg=synced(high_price=0.75, low_price=0.60)).values()], ["[到价] 科创半导体ETF 涨到 0.750，你设的是 0.750"])
        self.assertEqual(self.fire(0.70, cfg=synced(high_price=0.831, low_price=0.766)), {}, "最早写死的那组箱体，没人设过")
        self.assertEqual(self.fire(0.70, cfg=synced(low_price=0.70, enabled=False)), {})
        self.assertEqual(set(self.fire(0.70, cfg={**synced(low_price=0.70), "levels_auto": False})), {"low_buy_zone"}, "不自动算的时候它就是箱体，不说两遍")

    def test_the_own_box_is_told_in_danger_too(self) -> None:
        """「高危防守」时不喊低吸，自己填的箱体下沿到了还是要说，只是不叫买。"""
        mine, risk = {"levels_auto": False, "box_low": 0.70, "stop_loss": 0.66}, {"effective_state": "RISK"}
        got = self.fire(0.70, cfg=mine, regime=risk)
        self.assertEqual([s["title"] for s in got.values()], ["[到价] 科创半导体ETF 跌到 0.700，你设的是 0.700"])
        self.assertEqual(self.fire(0.701, cfg=mine, regime=risk), {})
        self.assertEqual(set(self.fire(0.70, cfg=mine, regime={"effective_state": "ADJUST"})), {"low_buy_zone"})
        self.assertEqual(set(self.fire(0.66, cfg=mine, regime=risk)), {"stop_loss_breach"}, "一起跌穿的，说止损就够了")
        self.assertEqual(self.fire(0.70, cfg={"levels_auto": False}, regime=risk), {}, "没填就没有")

    def test_what_was_reached_since_the_last_look(self) -> None:
        cfg = {"alerts": [{"code": "sh588170", "high_price": 0.72, "low_price": 0.69}]}
        self.assertEqual(self.fire(0.705, cfg=cfg, reached=(0.719, 0.691)), {})
        got = self.fire(0.705, cfg=cfg, reached=(0.721, 0.689))
        self.assertEqual([s["title"][5:] for s in got.values()], ["科创半导体ETF 刚才涨到过 0.721，你设的是 0.720", "科创半导体ETF 刚才跌到过 0.689，你设的是 0.690"])
        self.assertIn("现在 0.705", got["own_涨到_0.720"]["body"])
        self.assertIn("跌到 0.688，", self.fire(0.688, cfg=cfg, reached=(0.70, 0.685))["own_跌到_0.690"]["title"], "现在就在下面，说现价")

        with patch.object(sentinel, "fetch_minute_kline", return_value=[["202612280930", "9", "9", "9", "0.1", "1"], ["202612281000", "0.7", "0.7", "0.8", "0.6", "1"], ["202612281001", "0.7", "0.7", "0.71", "0.69", "1"]]):
            self.assertEqual(sentinel.reached_since("x", 0.70, bj(TODAY, "10:00").timestamp(), bj(TODAY, "10:01")), (0.71, 0.69))
            self.assertEqual(sentinel.reached_since("x", 0.70, 0.0, bj(TODAY, "10:01")), (0.8, 0.6), "当天第一次看，从开盘算起")
        for bad in ({"side_effect": OSError("down")}, {"return_value": [["x"]]}):
            with patch.object(sentinel, "fetch_minute_kline", **bad):
                self.assertEqual(sentinel.reached_since("x", 0.70, 0.0, bj(TODAY, "10:01")), (0.70, 0.70), "拿不到就只看现价")

    def test_far_below_a_line_is_not_a_pullback_to_it(self) -> None:
        self.assertIn("low_buy_zone", self.fire(0.712, technicals={"ma13": 0.712}))
        self.assertIn("low_buy_zone", self.fire(0.706, technicals={"ma13": 0.712}))
        self.assertNotIn("low_buy_zone", self.fire(0.704, technicals={"ma13": 0.712, "ma60": 0.75, "boll_lower": 0.72}))

    def test_no_word_of_buying_while_the_page_forbids_it(self) -> None:
        near = {"technicals": {"boll_lower": 0.709}}
        self.assertIn("low_buy_zone", self.fire(0.705, **near, regime={"effective_state": "ADJUST"}))
        self.assertNotIn("low_buy_zone", self.fire(0.705, **near, regime={"effective_state": "RISK"}))

    def test_the_index_line_is_told_on_the_day_it_breaks(self) -> None:
        index = {"price": 3557.0, "chg_pct": -0.5, "consec_above_days": 0}
        fell = {"index_ma20": 3619.0, "index_prev_ma20": 3622.0, "index_prev_close": 3630.0}
        got = self.fire(0.71, index=index, regime=fell)["index_3600_breach"]
        self.assertEqual(got["title"], "[指数预警] 上证跌破 20 日线 3619 (3557.00, -0.50%)")
        self.assertIn("「收破4113就减仓 今天中轨在4113」", got["body"])
        self.assertNotIn("index_3600_breach", self.fire(0.71, index=index, regime={**fell, "index_prev_close": 3560.0}), "昨天就在下面了，不天天喊")
        self.assertNotIn("index_3600_breach", self.fire(0.71, index=index), "还没算出来")
        self.assertIn("index_3600_breach", self.fire(0.71, index=index, cfg={"levels_auto": False, "index_support": 3600.0}))
        self.assertIn("昨天收盘还在 20 日线上面，现在到下面了", got["body"])
        under = {"below_ma144": True, "ma144": 3827.0, "index_prev_ma144": 3828.0, "index_prev_close": 3830.0}
        self.assertIn("ma144_breach", self.fire(0.71, index=index, regime=under))
        self.assertNotIn("ma144_breach", self.fire(0.71, index=index, regime={**under, "index_prev_close": 3560.0}), "在 144 日线下面几个星期了，也不天天喊")

    def test_a_break_nobody_saw_is_told_at_the_next_look(self) -> None:
        """最后两分钟才跌破的、那天没开机的，第二天补一次，只补一次。"""
        index = lambda p: {"price": p, "chg_pct": -0.5, "consec_above_days": 0}  # noqa: E731
        lines = {"index_ma20": 3619.0, "index_prev_ma20": 3620.0, "ma144": 3610.0, "index_prev_ma144": 3611.0}
        up, down = {**lines, "index_prev_close": 3630.0, "below_ma144": False}, {**lines, "index_prev_close": 3600.0, "below_ma144": True}
        both, state = {"index_3600_breach", "ma144_breach"}, {}
        look = lambda day, p, regime, **k: self.fire(0.71, index=index(p), regime=regime, state=state, at=bj(day, "10:00"), **k)  # noqa: E731
        self.assertEqual(look("2026-12-28", 3625.0, up), {})
        got = look("2026-12-29", 3590.0, down)
        self.assertEqual(set(got), both)
        self.assertIn("上次看的时候还在 20 日线上面，昨天收盘已经在下面了。", got["index_3600_breach"]["body"])
        self.assertEqual(look("2026-12-30", 3590.0, down), {}, "说过了")
        self.assertEqual(look("2026-12-31", 3625.0, up), {})
        self.assertEqual(set(look("2027-01-04", 3590.0, {**up, "below_ma144": True})), both, "回到上面以后又跌破，是新的一次")
        self.assertEqual(look("2027-01-04", 3590.0, {**up, "below_ma144": True}), {})
        self.assertEqual(look("2027-01-05", 3590.0, down), {}, "昨天说过了，今天不再说")
        look("2027-01-06", 3625.0, up)
        own = {"levels_auto": False, "index_support": 3500.0}
        look("2027-01-07", 3590.0, down, cfg=own)
        self.assertEqual(look("2027-01-08", 3590.0, down), {}, "中间用过自己填的防线，不翻旧账")

    def test_daguang_shrinks_at_his_number(self) -> None:
        gauge = lambda yi: {"name": "中际旭创", "price": 400.0, "prev_close": 402.0, "high": 404.0, "chg_pct": -0.5, "amount_yi": 60.0, "est_amount_yi": yi}  # noqa: E731
        self.assertNotIn("gauge_shrink", self.fire(0.71, gauge=gauge(133.9)), "他说的是 130 亿")
        self.assertIn("gauge_shrink", self.fire(0.71, gauge=gauge(129.0)))
        self.assertNotIn("gauge_shrink", self.fire(0.71, gauge=gauge(60.0), cfg={"gauge_shrink_yi": 0}))


class TestWords(unittest.TestCase):
    def snap(self, price: float = 0.704, cost: float = 0.80, code: str = "sh588170", cfg: dict | None = None, shares: int = 1000, day: str = TODAY, **more) -> dict:
        out = {
            "symbol": {"code": code, "price": price, "high": 0.715, "low": 0.688},
            "position": {"shares": shares, "cost_price": cost},
            "technicals": {"prev_high": 0.72, "prev_low": 0.70},
            "swing_protection": swing(price=price, cost_price=cost, day=day, **more),
        }
        out["targets"] = sentinel.build_targets({**sentinel.default_sentinel_config(), **(cfg or {})}, out)
        return out

    @staticmethod
    def rows(snap: dict) -> dict[str, str]:
        return {name: lv["text"] for lv in market_view.build_key_levels(snap)["levels"] for name in lv["labels"]}

    def test_the_ladder_has_the_lines_of_the_day(self) -> None:
        got = self.rows(self.snap())
        want = {"止损线": "0.679", "箱体下沿": "0.700", "箱体上沿": "0.820", "当天最高": "0.715", "当天最低": "0.688", "当天最高 −3%": "0.694", "当天最低 +3%": "0.709", "前一天最高": "0.720", "前一天最低": "0.700"}
        self.assertEqual({k: got.get(k) for k in want}, want)
        self.assertNotIn("止损价", got)
        self.assertNotIn("止盈线", got, "亏着的时候没有止盈")
        self.assertNotIn("当天最高 −3%", self.rows(self.snap(code="sz300308")), "3% 说的是 ETF")
        self.assertEqual(self.rows(self.snap(cfg={"levels_auto": False, "stop_loss": 0.65})).get("止损价"), "0.650")

    def test_the_profit_line_only_when_there_is_a_profit(self) -> None:
        winning = self.snap(price=0.76, cost=0.70)
        self.assertEqual(self.rows(winning)["止盈线"], f"{winning['swing_protection']['ma5_profit_guard']:.3f}")
        self.assertIn("止盈线是 5 日线，跟着现价动。", market_view.explain_lines(winning)["note"])
        self.assertNotIn("止盈线", self.rows(self.snap(price=0.76, cost=0.70, shares=0)))
        self.assertIn("等赚钱了才有", market_view.explain_lines(self.snap())["note"])

    def test_the_alert_on_top_follows_the_same_lines(self) -> None:
        self.assertEqual(market_view.build_level_alert(self.snap(price=0.678))["message"], "已跌破止损线 0.679")
        self.assertIsNone(market_view.build_level_alert(self.snap(price=0.75)))

    def test_says_how_each_line_is_made(self) -> None:
        got = market_view.explain_lines(self.snap())
        self.assertTrue(got["note"].startswith("箱体是最近 5 个交易日的最高价和最低价，止损线在箱体下沿再往下 3%。每天收盘后重算，现在这两条是12月25日收盘算的。"))
        self.assertEqual([(e["when"], e["stop"], e["broken"]) for e in got["entries"][:3]], [("12月28日", "0.667", False), ("12月25日", "0.679", False), ("12月24日", "0.698", False)])
        self.assertEqual([e["when"] for e in got["entries"][-2:]], ["12月18日到12月21日", "12月10日到12月17日"])
        self.assertIn("往前找 5 天是程序定的，他没说过几天。今天买的，收盘前还会跟着今天的最低价变。底仓他不看价格，看份额。", got["how"])
        self.assertEqual([w["src"] for w in got["words"]], ["旧1104", "旧1113", "旧2193", "#2858", "#2790"])
        done = market_view.explain_lines(self.snap(day_done=True))
        self.assertIn("现在这两条是12月28日收盘算的", done["note"])
        self.assertNotIn("今天买的", done["how"])
        other = market_view.explain_lines(self.snap(code="sh588080"))
        self.assertNotIn("底仓", other["how"])
        self.assertNotIn("#2790", [w["src"] for w in other["words"]], "这句说的是 170 的份额")

    def test_own_numbers_and_nothing_yet(self) -> None:
        mine = market_view.explain_lines(self.snap(cfg={"levels_auto": False, "stop_loss": 0.65}))
        self.assertEqual((mine["auto"], mine["note"], mine["entries"]), (False, "箱体和止损价是你自己填的，不会跟着行情变。", []))
        for snap in ({}, None, {"symbol": {"price": 0.7}}, {"symbol": {"price": 0.7}, "targets": {"auto": True}}):
            self.assertIsNone(market_view.explain_lines(snap))


class TestManager(unittest.TestCase):
    def setUp(self) -> None:
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.dir = Path(box.name)
        cfg = {"web": {"password": "x"}, "sentinel": {"box_low": 0.766, "box_high": 0.831, "stop_loss": 0.753, "index_support": 3600.0, "gauge_shrink_yi": 135.0, "cost_price": 0.8, "position_shares": 1000, "sync_revision": 7, "alerts": [{"code": "sh588170", "enabled": True, "high_price": 0.831, "low_price": 0.766}]}}
        (self.dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.mgr = MonitorManager(self.dir, self.dir / "config.json")
        self.addCleanup(self.mgr.close)  # Windows 上日志还开着，临时目录就删不掉
        self.mgr.sentinel_snapshot = TestWords().snap()

    def test_saving_a_setting_does_not_bring_the_old_numbers_back(self) -> None:
        self.assertEqual(self.mgr.get_sentinel_config()["levels_auto"], True)
        ok, _, page = self.mgr.update_sentinel_config({"cost_price": 0.81})
        got = page["snapshot"]["targets"]
        self.assertEqual((ok, got["auto"], got["box_low"], got["stop_loss"], page["lines"]["auto"]), (True, True, 0.70, 0.679, True))
        self.mgr.update_sentinel_config({"levels_auto": False, "box_low": 0.68, "box_high": 0.80, "stop_loss": 0.66})
        got = self.mgr.sentinel_snapshot["targets"]
        self.assertEqual((got["auto"], got["box_low"], got["stop_loss"]), (False, 0.68, 0.66))
        self.assertEqual(watcher.load_config(self.dir / "config.json")["sentinel"]["levels_auto"], False, "存进文件了")

    def test_the_desktop_brief_moves_too(self) -> None:
        hub, brief = self.mgr.get_sync_hub(), self.mgr.get_sync_poll()["brief"]
        self.assertEqual({k: brief[k] for k in ("levels_auto", "box_low", "box_high", "stop_loss")}, {"levels_auto": True, "box_low": 0.70, "box_high": 0.82, "stop_loss": 0.679})
        self.assertEqual((hub["sentinel_config"]["levels_auto"], hub["sentinel_config"]["stop_loss"]), (True, 0.679))
        self.mgr.sentinel_snapshot = TestWords().snap(price=0.701)
        edge = self.mgr.get_sync_poll()["brief"]
        self.assertEqual((edge["signal_light"], edge["signal_text"]), ("neutral", "近箱底 0.700"), "碰到箱体的边不喊买")

    def test_a_price_from_the_desktop_does_not_switch_it_off(self) -> None:
        cfg = sync_schema.apply_sync_state_to_sentinel_cfg(self.mgr.get_sentinel_config(), {"alerts": [{"code": "sh588170", "high_price": 0.75}], "box_high": 0.75})
        self.assertEqual((cfg["levels_auto"], cfg["box_high"], sentinel.upgrade_lines(cfg)["levels_auto"]), (True, 0.75, True))
        no_alert = {**cfg, "alerts": []}
        self.assertEqual(sync_schema.sentinel_cfg_to_sync_state(no_alert)["alerts"], [], "自动算的时候，不拿没人用的旧数编一条预警")
        self.assertEqual(len(sync_schema.sentinel_cfg_to_sync_state({**no_alert, "levels_auto": False})["alerts"]), 1)

    def test_the_synced_ledger_is_left_alone(self) -> None:
        state = sync_schema.sentinel_cfg_to_sync_state(self.mgr.get_sentinel_config())
        self.assertEqual([(a["low_price"], a["high_price"]) for a in state["alerts"]], [(0.766, 0.831)], "桌面同步来的提醒价是用户自己的记录，不动它")
        self.assertEqual((state["revision"], state["box_low"], state["stop_loss"]), (7, 0.766, 0.753), "版本号一动，桌面就会拿这边的盖掉自己的持仓")
        self.mgr.update_sentinel_config({"levels_auto": True})
        self.assertEqual(self.mgr.get_sync_poll()["state_revision"], 7)


if __name__ == "__main__":
    unittest.main()
