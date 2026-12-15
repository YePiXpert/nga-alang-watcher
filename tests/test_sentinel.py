from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sentinel  # noqa: E402
import watcher  # noqa: E402


def _bj(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=sentinel.BEIJING_TZ)


class TestSentinel(unittest.TestCase):
    def test_elapsed_trading_minutes_and_estimate(self) -> None:
        # 2026-12-11 is Friday
        self.assertEqual(sentinel.elapsed_trading_minutes(_bj(2026, 12, 11, 9, 10)), 0)
        self.assertEqual(sentinel.elapsed_trading_minutes(_bj(2026, 12, 11, 10, 0)), 30)
        self.assertEqual(sentinel.elapsed_trading_minutes(_bj(2026, 12, 11, 12, 0)), 120)
        self.assertEqual(sentinel.elapsed_trading_minutes(_bj(2026, 12, 11, 13, 30)), 150)
        self.assertEqual(sentinel.elapsed_trading_minutes(_bj(2026, 12, 11, 15, 10)), 240)
        # Weekend
        self.assertEqual(sentinel.elapsed_trading_minutes(_bj(2026, 12, 12, 10, 30)), 0)
        self.assertEqual(sentinel.estimate_full_day_amount(60.0, _bj(2026, 12, 11, 11, 30)), 120.0)

    def test_compute_technicals_boll_and_ma(self) -> None:
        # Build 60 days of constant 0.800 except last day replaced by live price 0.820 -> verify exact MA & BOLL
        rows = [[f"2026-10-{i:02d}", "0.800", "0.800", "0.810", "0.790", "100"] for i in range(1, 31)]
        rows += [[f"2026-11-{i:02d}", "0.800", "0.800", "0.810", "0.790", "100"] for i in range(1, 31)]
        rows[-1][0] = "2026-12-11"
        tech = sentinel.compute_technicals(rows, live_price=0.820, today_str="2026-12-11")
        self.assertEqual(tech["count"], 60)
        # 19 * 0.800 + 0.820 = 16.020 / 20 = 0.801
        self.assertAlmostEqual(tech["boll_mid"], 0.8010, places=4)
        self.assertGreater(tech["boll_upper"], tech["boll_mid"])
        self.assertLess(tech["boll_lower"], tech["boll_mid"])
        self.assertGreater(tech["boll_pos_pct"], 100.0)
        self.assertAlmostEqual(tech["ma60"], round((59 * 0.8 + 0.82) / 60, 4), places=4)

    def test_count_consecutive_above_3700(self) -> None:
        rows = [
            ["2026-12-08", "3680", "3695", "3702", "3675", "100"],
            ["2026-12-09", "3698", "3705", "3712", "3690", "100"],
            ["2026-12-10", "3706", "3718", "3725", "3701", "100"],
            ["2026-12-11", "3720", "3710", "3728", "3702", "100"],
        ]
        # Before 14:55, exclude today's incomplete close -> 2 days (Dec 09, Dec 10)
        self.assertEqual(
            sentinel.count_consecutive_above(rows, 3700.0, live_price=3715.0, today_str="2026-12-11", include_today_close=False),
            2,
        )
        # After 14:55, include today's live price >= 3700 -> 3 days!
        self.assertEqual(
            sentinel.count_consecutive_above(rows, 3700.0, live_price=3715.0, today_str="2026-12-11", include_today_close=True),
            3,
        )

    def test_evaluate_signals_and_dedup(self) -> None:
        s_cfg = sentinel.default_sentinel_config()
        s_state: dict = {}
        now_active = _bj(2026, 12, 11, 10, 45)  # elapsed = 75 min

        # 1) Low buy zone + volume fade + index 3600 breach + gauge pullback + gauge shrink
        snap = {
            "symbol": {
                "name": "科创半导体ETF",
                "price": 0.768,
                "chg_pct": -3.8,
                "low": 0.765,
                "high": 0.805,
                "est_amount_yi": 110.0,
                "pct_5m": -0.3,
                "rate_ratio_10m": 0.25,
            },
            "technicals": {"ma13": 0.769, "ma60": 0.786, "boll_lower": 0.758, "boll_upper": 0.840},
            "index": {"price": 3592.0, "chg_pct": -1.4, "consec_above_days": 0},
            "gauge": {
                "name": "中际旭创",
                "price": 400.0,
                "prev_close": 413.5,
                "high": 416.0,
                "chg_pct": -2.0,
                "amount_yi": 50.0,
                "est_amount_yi": 125.0,
            },
        }
        sigs = sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, now_active)
        keys = {s["key"] for s in sigs}
        self.assertIn("low_buy_zone", keys)
        self.assertIn("volume_fade", keys)
        self.assertIn("index_3600_breach", keys)
        self.assertIn("gauge_pullback", keys)
        self.assertIn("gauge_shrink", keys)
        self.assertNotIn("stop_loss_breach", keys)

        # Same-day repeat must not re-fire
        sigs_again = sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, now_active)
        self.assertEqual(sigs_again, [])

        # 2) Stop loss breach + 5m surge -> fires timeSensitive
        snap_crash = {
            "symbol": {
                "name": "科创半导体ETF",
                "price": 0.748,
                "chg_pct": -6.2,
                "low": 0.748,
                "high": 0.805,
                "est_amount_yi": 220.0,
                "pct_5m": -1.8,
                "rate_ratio_10m": 1.6,
            },
            "technicals": {"ma13": 0.769, "ma60": 0.786, "boll_lower": 0.758, "boll_upper": 0.840},
            "index": {"price": 3705.0, "chg_pct": 1.5, "consec_above_days": 2},
            "gauge": {"name": "中际旭创", "price": 420.0, "prev_close": 413.5, "high": 422.0, "chg_pct": 1.5, "est_amount_yi": 200.0},
        }
        sigs2 = sentinel.evaluate_sentinel_signals(s_cfg, snap_crash, s_state, now_active)
        keys2 = {s["key"]: s for s in sigs2}
        self.assertIn("stop_loss_breach", keys2)
        self.assertEqual(keys2["stop_loss_breach"]["level"], "timeSensitive")
        self.assertIn("surge_5m", keys2)
        self.assertIn("index_3700_break", keys2)

        # Outside trading hours -> silent
        self.assertEqual(sentinel.evaluate_sentinel_signals(s_cfg, snap_crash, s_state, _bj(2026, 12, 11, 15, 5)), [])

    def test_check_sentinel_once_and_ai_prompt_integration(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        state = watcher.load_state(Path("/nonexistent/state.json"))

        fake_quotes = {
            "sh588170": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF", "price": 0.832, "prev_close": 0.807, "open": 0.808, "chg_pct": 3.1, "high": 0.833, "low": 0.805, "amount_yi": 85.0, "turnover": 12.1, "time": "20261211141000"},
            "sh000001": {"code": "sh000001", "short_code": "000001", "name": "上证指数", "price": 3630.0, "prev_close": 3615.0, "open": 3616.0, "chg_pct": 0.41, "high": 3635.0, "low": 3604.0, "amount_yi": 6000.0, "turnover": 0.8, "time": "20261211141000"},
            "sh000688": {"code": "sh000688", "short_code": "000688", "name": "科创50", "price": 1350.0, "prev_close": 1340.0, "open": 1341.0, "chg_pct": 0.75, "high": 1355.0, "low": 1327.0, "amount_yi": 900.0, "turnover": 1.6, "time": "20261211141000"},
            "sz300308": {"code": "sz300308", "short_code": "300308", "name": "中际旭创", "price": 412.0, "prev_close": 413.5, "open": 390.0, "chg_pct": -0.36, "high": 418.0, "low": 387.5, "amount_yi": 140.0, "turnover": 3.2, "time": "20261211141000"},
            "sh688012": {"code": "sh688012", "short_code": "688012", "name": "中微公司", "price": 265.0, "prev_close": 278.0, "open": 270.0, "chg_pct": -4.68, "high": 272.5, "low": 255.9, "amount_yi": 55.0, "turnover": 2.1, "time": "20261211141000"},
        }
        fake_sym_rows = [[f"2026-11-{i:02d}", "0.80", "0.80", "0.81", "0.79", "100"] for i in range(1, 26)]
        fake_idx_rows = [[f"2026-11-{i:02d}", "3610", "3620", "3630", "3600", "100"] for i in range(1, 26)]

        notified: list[str] = []

        def fake_notify(title, body, url, ncfg, log, **kwargs):
            notified.append(title)
            return ["bark"]

        now_ts = _bj(2026, 12, 11, 14, 10).timestamp()
        with tempfile.TemporaryDirectory() as td:
            snap_path = Path(td) / "sentinel_snapshot.json"
            with (
                patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
                patch.object(sentinel, "fetch_daily_kline", side_effect=[fake_sym_rows, fake_idx_rows]),
                patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            ):
                snap = sentinel.check_sentinel_once(cfg, state, snap_path, logger, now_ts=now_ts, force=True, notify_fn=fake_notify)

            self.assertEqual(snap["symbol"]["price"], 0.832)
            self.assertEqual(snap["position"]["shares"], 105100)
            self.assertGreater(snap["position"]["pnl"], 0)
            self.assertTrue(any("高抛区" in t for t in notified))
            self.assertTrue(snap_path.exists())

            ctx = sentinel.format_sentinel_context_for_ai(snap)
            self.assertIn("105100份", ctx)
            self.assertIn("BOLL", ctx)
            msgs = watcher.build_ai_crowd_prompt([], [], market_snapshot="", slot_label="14:10", sentinel_context=ctx)
            self.assertIn("盘面哨兵与个人持仓快照", msgs[1]["content"])

    def test_ma55_state_and_alerts(self) -> None:
        def mk_rows(prev_c: float, cur_c: float, cur_lo: float, cur_v: float, ts: str = "202612151100"):
            rows = [[f"20261214{10 + (i % 4):02d}00", "0.800", "0.800", "0.801", "0.799", "1000"] for i in range(54)]
            rows.append(["202612151045", str(prev_c), str(prev_c), str(prev_c + 0.001), str(prev_c - 0.001), "1000"])
            rows.append([ts, str(cur_c), str(cur_c), str(cur_c + 0.001), str(cur_lo), str(cur_v)])
            return rows

        st_up = sentinel.compute_ma55_state(mk_rows(0.799, 0.806, 0.799, 1500), "m15", now_bj=_bj(2026, 12, 15, 11, 0))
        self.assertEqual((st_up["signal"], st_up["signal_label"]), ("breakout_up", "放量突破15m55"))

        st_proj = sentinel.compute_ma55_state(mk_rows(0.799, 0.806, 0.799, 500), "m15", now_bj=_bj(2026, 12, 15, 10, 50))
        self.assertAlmostEqual(st_proj["vol_ratio"], 1.50, places=2)
        self.assertEqual(st_proj["signal"], "breakout_up")

        st_early = sentinel.compute_ma55_state(mk_rows(0.799, 0.806, 0.799, 50), "m15", now_bj=_bj(2026, 12, 15, 10, 46))
        self.assertAlmostEqual(st_early["vol_ratio"], 1.00, places=2)
        self.assertEqual(st_early["signal"], "")

        st_pb = sentinel.compute_ma55_state(mk_rows(0.810, 0.800, 0.799, 600), "m15", now_bj=_bj(2026, 12, 15, 11, 0))
        self.assertEqual((st_pb["signal"], st_pb["signal_label"]), ("pullback_hold", "缩量回踩15m55"))

        st_stall = sentinel.compute_ma55_state(mk_rows(0.795, 0.799, 0.795, 700), "m15", now_bj=_bj(2026, 12, 15, 11, 0))
        self.assertEqual((st_stall["signal"], st_stall["signal_label"]), ("resist_stall", "冲15m55滞涨"))

        st_dn = sentinel.compute_ma55_state(mk_rows(0.805, 0.794, 0.794, 1600), "m60", now_bj=_bj(2026, 12, 15, 11, 30))
        self.assertEqual((st_dn["signal"], st_dn["signal_label"]), ("break_down", "放量跌破60m55"))

        s_cfg = sentinel.default_sentinel_config()
        s_state: dict = {}
        snap = {
            "symbol": {"name": "科创半导体ETF", "price": 0.806, "chg_pct": 1.0, "low": 0.795, "high": 0.807, "est_amount_yi": 150.0},
            "technicals": {"ma13": 0.796, "ma60": 0.783, "boll_lower": 0.62, "boll_mid": 0.75, "boll_upper": 0.88, "boll_pos_pct": 65.0},
            "index": {"name": "上证指数", "price": 3635.0, "chg_pct": 0.1, "consec_above_days": 0},
            "gauge": {"name": "中际旭创", "price": 410.0, "prev_close": 412.0, "high": 413.0, "chg_pct": -0.5, "est_amount_yi": 160.0},
            "ma55": {"symbol": {"m15": st_up, "m60": st_dn}, "index": {"m15": st_stall, "m60": {}}},
        }
        # 首次仅记录基准状态，不刷屏
        self.assertEqual(sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 15, 10, 50)), [])
        # 切换状态 -> 触发
        snap["ma55"]["symbol"]["m15"] = st_pb
        sigs = sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 15, 10, 51))
        self.assertTrue(any(s["key"] == "ma55_symbol_m15_pullback_hold" for s in sigs))
        # 30 分钟冷却期内不重复触发
        snap["ma55"]["symbol"]["m15"] = st_early
        sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 15, 10, 52))
        snap["ma55"]["symbol"]["m15"] = st_pb
        self.assertEqual(sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 15, 10, 55)), [])

        ctx = sentinel.format_sentinel_context_for_ai(snap)
        self.assertIn("15m55=", ctx)
        self.assertIn("60m55=", ctx)


if __name__ == "__main__":
    unittest.main()
