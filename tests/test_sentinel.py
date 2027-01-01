import json
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sentinel  # noqa: E402
from server import his_words  # noqa: E402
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
        s_cfg = {**sentinel.default_sentinel_config(), "levels_auto": False, "box_low": 0.766, "box_high": 0.831, "stop_loss": 0.753, "index_support": 3600.0}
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
        keys_map = {s["key"]: s for s in sigs}
        self.assertIn("low_buy_zone", keys_map)
        self.assertEqual(keys_map["low_buy_zone"]["level"], "timeSensitive")
        self.assertIn("volume_fade", keys_map)
        self.assertIn("index_3600_breach", keys_map)
        self.assertIn("gauge_pullback", keys_map)
        self.assertIn("gauge_shrink", keys_map)
        self.assertNotIn("stop_loss_breach", keys_map)

        # 验证高抛区同样为 timeSensitive 且 default nightly_review_model 为空（默认沿用 ai.model）
        self.assertEqual(s_cfg.get("nightly_review_model"), "")
        snap_high = dict(snap)
        snap_high["symbol"] = dict(snap["symbol"], price=0.832, chg_pct=2.5)
        sigs_high = sentinel.evaluate_sentinel_signals(s_cfg, snap_high, s_state, now_active)
        self.assertIn("high_sell_zone", {s["key"] for s in sigs_high})
        high_sig = [s for s in sigs_high if s["key"] == "high_sell_zone"][0]
        self.assertEqual(high_sig["level"], "timeSensitive")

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

    def test_parse_extra_holdings_and_multi_holding_snapshot(self) -> None:
        raw_txt = """
        # 辅助持仓清单
        300570，太辰光，100，131.2925
        sz300570,太辰光重复,200,130.0
        688012 中微公司 100 250.5
        invalid_line
        """
        parsed = sentinel.parse_extra_holdings(raw_txt)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0], {"code": "sz300570", "name": "太辰光", "shares": 100, "cost_price": 131.2925})
        self.assertEqual(parsed[1], {"code": "sh688012", "name": "中微公司", "shares": 100, "cost_price": 250.5})

        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["sentinel"]["position_shares"] = 110000
        cfg["sentinel"]["cost_price"] = 0.8013
        cfg["sentinel"]["cash_available"] = 5226.14
        cfg["sentinel"]["extra_holdings"] = [parsed[0]]
        cfg["sentinel"]["core_premises"] = "放量做半导体，缩量做题材；二线光绑定中际旭创。"
        state = watcher.load_state(Path("/nonexistent/state.json"))

        fake_quotes = {
            "sh588170": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF", "price": 0.820, "prev_close": 0.815, "open": 0.816, "chg_pct": 0.61, "high": 0.825, "low": 0.810, "amount_yi": 70.0, "turnover": 10.0, "time": "20261216145500"},
            "sh000001": {"code": "sh000001", "short_code": "000001", "name": "上证指数", "price": 3640.0, "prev_close": 3630.0, "open": 3630.0, "chg_pct": 0.28, "high": 3645.0, "low": 3625.0, "amount_yi": 6100.0, "turnover": 0.8, "time": "20261216145500"},
            "sh000688": {"code": "sh000688", "short_code": "000688", "name": "科创50", "price": 1360.0, "prev_close": 1350.0, "open": 1352.0, "chg_pct": 0.74, "high": 1365.0, "low": 1345.0, "amount_yi": 880.0, "turnover": 1.5, "time": "20261216145500"},
            "sz300308": {"code": "sz300308", "short_code": "300308", "name": "中际旭创", "price": 412.0, "prev_close": 410.0, "open": 409.0, "chg_pct": 0.49, "high": 416.0, "low": 405.0, "amount_yi": 138.0, "turnover": 3.0, "time": "20261216145500"},
            "sz300570": {"code": "sz300570", "short_code": "300570", "name": "太辰光", "price": 135.0, "prev_close": 130.0, "open": 131.0, "chg_pct": 3.85, "high": 136.0, "low": 130.5, "amount_yi": 18.5, "turnover": 4.2, "time": "20261216145500"},
        }
        fake_rows = [[f"2026-11-{i:02d}", "0.80", "0.80", "0.81", "0.79", "100"] for i in range(1, 26)]
        now_ts = _bj(2026, 12, 16, 14, 55).timestamp()
        with tempfile.TemporaryDirectory() as td:
            snap_path = Path(td) / "sentinel_snapshot.json"
            with (
                patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
                patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
                patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            ):
                snap = sentinel.check_sentinel_once(cfg, state, snap_path, logger, now_ts=now_ts, force=True, notify_fn=lambda *a, **k: [])

        self.assertEqual(snap["position"]["shares"], 110000)
        self.assertAlmostEqual(snap["position"]["extra_market_value"], 13500.0, places=2)
        self.assertAlmostEqual(snap["position"]["extra_pnl"], round((135.0 - 131.2925) * 100, 2), places=2)
        self.assertAlmostEqual(snap["position"]["total_assets"], round(110000 * 0.82 + 13500.0 + 5226.14, 2), places=2)
        self.assertEqual(len(snap["extra_holdings"]), 1)
        self.assertEqual(snap["extra_holdings"][0]["name"], "太辰光")
        ctx = sentinel.format_sentinel_context_for_ai(snap)
        self.assertIn("太辰光", ctx)
        self.assertIn("当前大局观前提：放量做半导体", ctx)

    def test_collect_recent_alang_posts_5day_window(self) -> None:
        now_bj = _bj(2026, 12, 16, 20, 35)
        with tempfile.TemporaryDirectory() as td:
            p_path = Path(td) / "recent_posts.jsonl"
            records = [
                {"pid": 1, "lou": 2500, "post_date": "2026-12-09 10:00", "timestamp": int(_bj(2026, 12, 9, 10, 0).timestamp()), "body_text": "7天前旧帖", "category": "盘面"},
                {"pid": 2, "lou": 2610, "post_date": "2026-12-12 10:00", "timestamp": int(_bj(2026, 12, 12, 10, 0).timestamp()), "body_text": "第一条市场分析", "category": "盘面"},
                {"pid": 3, "lou": 2620, "post_date": "2026-12-13 21:00", "timestamp": int(_bj(2026, 12, 13, 21, 0).timestamp()), "body_text": "今晚看剧", "category": "闲聊"},
                {"pid": 4, "lou": 2630, "post_date": "2026-12-14 14:00", "timestamp": int(_bj(2026, 12, 14, 14, 0).timestamp()), "body_text": "第二条原版", "category": "盘面"},
                {"pid": 4, "lou": 2630, "post_date": "2026-12-14 14:05", "timestamp": int(_bj(2026, 12, 14, 14, 5).timestamp()), "body_text": "第二条补充版", "category": "盘面"},
                {"pid": 5, "lou": 2640, "post_date": "2026-12-15 11:00", "timestamp": int(_bj(2026, 12, 15, 11, 0).timestamp()), "body_text": "放量做半导体", "category": "盘面"},
                {"pid": 6, "lou": 2650, "post_date": "2026-12-15 15:00", "timestamp": int(_bj(2026, 12, 15, 15, 0).timestamp()), "body_text": "Case1与Case2", "category": "盘面"},
                {"pid": 7, "lou": 2680, "post_date": "2026-12-16 10:45", "timestamp": int(_bj(2026, 12, 16, 10, 45).timestamp()), "body_text": "二线光机会", "category": "盘面"},
            ]
            # 乱序写入，验证返回按时间正序且过滤闲聊、去重 pid
            p_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in reversed(records)) + "\n", encoding="utf-8")
            got = sentinel.collect_recent_alang_posts(p_path, days=5, max_posts=40, now_bj=now_bj)
            self.assertEqual([x["pid"] for x in got], [2, 4, 5, 6, 7])
            self.assertEqual(got[1]["body_text"], "第二条补充版")

    def test_nightly_review_prompt_model_fallback_and_window_dedup(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["ai"] = {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-mock",
            "model": "deepseek-flash",
            "timeout_sec": 30,
            "max_tokens": 2048,
        }
        cfg["sentinel"]["core_premises"] = "外围大跌狗队护盘；海外链出大红K进入Case2。"
        cfg["sentinel"]["nightly_review_model"] = "deepseek-v4-pro"
        cfg["sentinel"]["nightly_review_time"] = "20:30"
        cfg["sentinel"]["nightly_review_push"] = True

        snap = {
            "updated_at": "2026-12-16 15:01:00",
            "symbol": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF", "price": 0.822, "chg_pct": 1.2, "low": 0.809, "high": 0.825, "amount_yi": 78.0, "est_amount_yi": 78.0},
            "technicals": {"ma5": 0.812, "ma13": 0.805, "ma60": 0.785, "boll_lower": 0.76, "boll_mid": 0.80, "boll_upper": 0.84, "boll_pos_pct": 77.5},
            "ma55": {"symbol": {"m15": {"ma55": 0.811, "vol_ratio": 1.15}, "m60": {"ma55": 0.804}}, "index": {"m15": {"ma55": 3630.0}, "m60": {"ma55": 3622.0}}},
            "position": {"shares": 110000, "cost_price": 0.8013, "cash": 5226.14, "market_value": 90420.0, "total_market_value": 103548.0, "total_assets": 108774.14, "pnl": 2277.0, "total_pnl": 2276.75, "pnl_pct": 2.58, "pos_pct": 95.2},
            "extra_holdings": [{"code": "sz300570", "short_code": "300570", "name": "太辰光", "shares": 100, "cost_price": 131.2925, "price": 131.28, "chg_pct": 1.1, "low": 129.0, "high": 133.0, "amount_yi": 15.0, "est_amount_yi": 15.0, "market_value": 13128.0, "pnl": -1.25, "pnl_pct": -0.01}],
            "index": {"price": 3640.0, "chg_pct": 0.3, "consec_above_days": 0},
            "kc50": {"price": 1358.0, "chg_pct": 0.8},
            "gauge": {"name": "中际旭创", "price": 412.0, "chg_pct": 0.4, "amount_yi": 138.0, "est_amount_yi": 138.0, "pullback_from_high_pct": 0.9},
            "weights": [{"name": "中微公司", "chg_pct": 1.5}],
            "targets": {"box_low": 0.766, "box_high": 0.831, "stop_loss": 0.753, "b_confirm_level": 3700.0, "core_premises": "外围大跌狗队护盘；海外链出大红K进入Case2。"},
        }

        msgs = sentinel.build_nightly_review_prompt(
            snap,
            [{"lou": 2680, "post_date": "2026-12-16 10:45", "category": "盘面", "quote_author": "楼友A", "quote_text": "二线光能看吗", "body_text": "缩量第三天回水面"}],
            [{"author_id": 999, "author_name": "高赞友", "score": 20, "body_text": "看下午量能"}],
            cfg["sentinel"],
        )
        self.assertIn("外围大跌狗队护盘", msgs[1]["content"])
        self.assertIn("太辰光", msgs[1]["content"])
        self.assertIn("#2680 12-16 10:45\n  楼友楼友A说：二线光能看吗\n  他说：缩量第三天回水面", msgs[1]["content"])

        called_models: list[str] = []

        class _OkResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "【一、今日盘面与阿狼近5日主线演变】\n测试剧本正文"}}]}).encode("utf-8")

        class _LenResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"finish_reason": "length", "message": {"content": "【一、半截截断正文"}}]}).encode("utf-8")

        def fake_urlopen(req, timeout=30):
            body = json.loads(req.data.decode("utf-8"))
            called_models.append(body["model"])
            if body["model"] == "deepseek-v4-pro":
                return _LenResp()
            return _OkResp()

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            rec_path = td_p / "recent_posts.jsonl"
            crowd_path = td_p / "crowd_posts.jsonl"
            rev_path = td_p / "latest_nightly_review.json"
            rec_path.write_text(
                json.dumps({"pid": 101, "lou": 2680, "post_date": "2026-12-16 10:45", "timestamp": int(_bj(2026, 12, 16, 10, 45).timestamp()), "body_text": "二线光有机会", "category": "盘面"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            state: dict = {}
            pushed: list[tuple[str, str]] = []

            def fake_notify(t, b, u, ncfg, log, **kw):
                pushed.append((t, kw.get("group", "")))
                return ["bark"]

            with (
                patch.object(sentinel, "fetch_daily_kline", return_value=[]),
                patch.object(sentinel, "fetch_minute_kline", return_value=[]),
                patch.object(sentinel.urllib_request, "urlopen", side_effect=fake_urlopen),
            ):
                # 1) 周末不触发
                self.assertIsNone(sentinel.check_nightly_review_once(cfg, state, snap, rec_path, crowd_path, rev_path, logger, now_ts=_bj(2026, 12, 19, 20, 40).timestamp(), notify_fn=fake_notify))
                # 2) 工作日 19:50 窗口外不触发
                self.assertIsNone(sentinel.check_nightly_review_once(cfg, state, snap, rec_path, crowd_path, rev_path, logger, now_ts=_bj(2026, 12, 16, 19, 50).timestamp(), notify_fn=fake_notify))
                # 3) 盘中 14:00 force=True 不占掉晚间配额
                res_day = sentinel.check_nightly_review_once(cfg, state, snap, rec_path, crowd_path, rev_path, logger, now_ts=_bj(2026, 12, 16, 14, 0).timestamp(), force=True, push_override=False, notify_fn=fake_notify)
                self.assertIsNotNone(res_day)
                self.assertEqual(res_day["model"], "deepseek-flash")
                self.assertNotIn("nightly_review_date", state.get("sentinel", {}))
                self.assertEqual(len(pushed), 0)

                # 4) 晚间 20:45 窗口内自动触发并去重
                called_models.clear()
                res_night = sentinel.check_nightly_review_once(cfg, state, snap, rec_path, crowd_path, rev_path, logger, now_ts=_bj(2026, 12, 16, 20, 45).timestamp(), notify_fn=fake_notify)
                self.assertIsNotNone(res_night)
                self.assertEqual(called_models, ["deepseek-v4-pro", "deepseek-flash"])
                self.assertEqual(state["sentinel"]["nightly_review_date"], "2026-12-16")
                self.assertEqual(len(pushed), 1)
                self.assertEqual(pushed[0][1], "NGA-Nightly")
                self.assertTrue(rev_path.exists())

                # 同晚第二次不重复触发
                self.assertIsNone(sentinel.check_nightly_review_once(cfg, state, snap, rec_path, crowd_path, rev_path, logger, now_ts=_bj(2026, 12, 16, 20, 55).timestamp(), notify_fn=fake_notify))

    def test_nightly_review_rests_on_a_holiday(self) -> None:
        logger = watcher.setup_logging()
        cfg = {"ai": {"api_key": "k"}, "sentinel": {"nightly_review_push": False}}
        review = {"content": "剧本", "model": "m", "days": 5, "alang_count": 0, "holdings_summary": "空仓"}
        state: dict = {}
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(sentinel.market_data, "is_market_holiday", return_value=True),
            patch.object(sentinel, "generate_nightly_review", return_value=review) as write,
        ):
            base = Path(td)

            def check(minute: int, **extra):  # noqa: ANN003
                return sentinel.check_nightly_review_once(
                    cfg, state, {"sentiment": {"summary": "有了"}}, base / "recent.jsonl", base / "crowd.jsonl", base / "review.json", logger,
                    now_ts=_bj(2026, 12, 16, 20, minute).timestamp(), **extra,
                )

            with self.assertLogs(logger, "INFO") as seen:
                self.assertEqual([check(35), check(45)], [None, None])
            self.assertEqual(len(seen.output), 1, "一天只记一行")
            write.assert_not_called()
            self.assertNotIn("nightly_review_date", state["sentinel"])
            self.assertEqual(check(50, force=True), review, "手动生成照旧")

    def test_nightly_review_quotes_only_his_own_words(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["ai"] = {"enabled": True, "base_url": "https://api.example.com/v1", "api_key": "sk-mock", "model": "mock", "timeout_sec": 30, "max_tokens": 2048}
        snap = {"updated_at": "2026-12-16 15:01:00", "symbol": {"code": "sh588170", "name": "科创半导体ETF", "price": 0.8, "chg_pct": 0.0}, "sentiment": {"summary": "平"}}

        def post(lou: int, day: int, hour: int, text: str, ask: str = "") -> dict:
            when = _bj(2026, 12, day, hour, 0)
            return {"pid": lou, "lou": lou, "post_date": when.strftime("%Y-%m-%d %H:%M"), "timestamp": int(when.timestamp()), "quote_author": "楼友A" if ask else "", "quote_text": ask, "body_text": text, "category": "盘面"}

        rows = [post(2600 + n, 14, 9 + n // 10, f"第{n}条，大光没有新低，仓位先留着") for n in range(50)]
        rows.append(post(2690, 16, 11, "很多人就是不愿意做  贪心  不甘心", ask="我原计划是收盘跌破一千三就清仓"))
        trap = next(iter(sentinel.alang_ai.load_book().traps))
        rows.append(post(int(trap[1:]), 16, 13, "全部满仓就完了，明天必然涨停"))
        answer = (
            "【一、权限定级】\n三层权限：RISK。\n原话 #2690：很多人就是不愿意做\n原话 #2690：我原计划是收盘跌破一千三就清仓\n"
            f"原话 {trap}：全部满仓就完了，明天必然涨停\n\n【二、持仓体检】\n他自己的计划是“收盘跌破一千三清仓”。主仓不动。"
        )
        asked: list[list[dict]] = []
        pushed: list[str] = []

        def fake_chat(endpoint, key, model, messages, **kw):
            asked.append(messages)
            return answer, "stop", 0

        with tempfile.TemporaryDirectory() as td:
            posts_path, review_path = Path(td) / "recent_posts.jsonl", Path(td) / "latest_nightly_review.json"
            posts_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            with (
                patch.object(sentinel, "fetch_daily_kline", return_value=[]),
                patch.object(sentinel, "fetch_minute_kline", return_value=[]),
                patch.object(sentinel, "_call_chat_completion", side_effect=fake_chat),
                self.assertLogs(logger, "WARNING") as logs,
            ):
                got = sentinel.check_nightly_review_once(
                    cfg, {}, snap, posts_path, Path(td) / "crowd_posts.jsonl", review_path, logger, now_ts=_bj(2026, 12, 16, 20, 45).timestamp(),
                    notify_fn=lambda title, body, *a, **kw: pushed.append(body) or ["bark"],
                )
            saved = json.loads(review_path.read_text(encoding="utf-8"))

        want = (
            "【一、权限定级】\n三层权限：RISK。\n\n【阿狼近几日的原话】\n• 12-16 11:00「很多人就是不愿意做 贪心 不甘心」（#2690）\n"
            "（注：AI 有 3 处在转述他，或者跟他的帖子对不上，已经删掉。）\n\n【二、持仓体检】\n主仓不动。"
        )
        self.assertEqual(got["content"], want)
        self.assertEqual(saved["content"], want)
        self.assertEqual(pushed, [f"{want}\n\n模型：mock | 阿狼近3日发言：51条"], "推送的也是核对过的，天数和条数是实际看到的")
        self.assertIn("一千三", "".join(logs.output), "删了什么，日志里查得到")

        system, user = (m["content"] for m in asked[0])
        self.assertIn(his_words.RULE, system)
        for ours in ("阿狼核心纪律", "阿狼主体系", "阿狼交易体系"):
            self.assertNotIn(ours, system + user, "程序自己定的规则不能说成他的")
        self.assertIn("共 51 条", user)
        self.assertIn("第0条，", user, "存下来的都给它看，不只是最后四十条")
        self.assertNotIn("明天必然涨停", user, "他故意写反的那条不给它看")

    def test_alert_ai_brief_and_ask_sentinel_ai(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["ai"] = {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-mock-flash",
            "model": "deepseek-flash",
            "timeout_sec": 20,
            "max_tokens": 2048,
        }
        cfg["sentinel"]["enable_ai_alert_brief"] = True
        state = watcher.load_state(Path("/nonexistent/state.json"))

        fake_quotes = {
            "sh588170": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF", "price": 0.835, "prev_close": 0.810, "open": 0.812, "chg_pct": 3.09, "high": 0.838, "low": 0.808, "amount_yi": 95.0, "turnover": 13.0, "time": "20261216100500"},
            "sh000001": {"code": "sh000001", "short_code": "000001", "name": "上证指数", "price": 3630.0, "prev_close": 3620.0, "open": 3621.0, "chg_pct": 0.28, "high": 3635.0, "low": 3610.0, "amount_yi": 5000.0, "turnover": 0.7, "time": "20261216100500"},
            "sh000688": {"code": "sh000688", "short_code": "000688", "name": "科创50", "price": 1350.0, "prev_close": 1340.0, "open": 1341.0, "chg_pct": 0.75, "high": 1355.0, "low": 1335.0, "amount_yi": 800.0, "turnover": 1.4, "time": "20261216100500"},
            "sz300308": {"code": "sz300308", "short_code": "300308", "name": "中际旭创", "price": 438.0, "prev_close": 418.0, "open": 415.0, "chg_pct": 4.78, "high": 442.0, "low": 412.0, "amount_yi": 160.0, "turnover": 3.5, "time": "20261216100500"},
        }
        fake_rows = [[f"2026-11-{i:02d}", "0.80", "0.80", "0.81", "0.79", "100"] for i in range(1, 26)]
        sent_msgs: list[tuple[str, str, str]] = []

        def fake_notify(title, body, url, ncfg, log, **kw):
            sent_msgs.append((title, body, kw.get("level", "")))
            return ["bark"]

        captured_models: list[str] = []

        class _FlashResp:
            def __init__(self, text: str):
                self._text = text

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": self._text}}]}).encode("utf-8")

        def fake_urlopen(req, timeout=20):
            payload = json.loads(req.data.decode("utf-8"))
            captured_models.append(payload["model"])
            return _FlashResp("量价温和放量突破箱体上沿0.831，建议逢滞涨分批减1万份锁利。")

        now_bj = _bj(2026, 12, 16, 10, 5)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            snap_path = td_p / "sentinel_snapshot.json"
            rec_path = td_p / "recent_posts.jsonl"
            rec_path.write_text(
                json.dumps({"pid": 1, "lou": 2680, "post_date": "2026-12-16 10:04", "timestamp": int(now_bj.timestamp()), "body_text": "大光回水面", "category": "盘面"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            with (
                patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
                patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
                patch.object(sentinel, "fetch_minute_kline", return_value=[]),
                patch.object(sentinel.urllib_request, "urlopen", side_effect=fake_urlopen),
            ):
                snap = sentinel.check_sentinel_once(cfg, state, snap_path, logger, now_ts=now_bj.timestamp(), force=True, notify_fn=fake_notify)

                reply = sentinel.ask_sentinel_ai(
                    cfg,
                    snap,
                    "现在算真突破还是圣诞树？",
                    [{"lou": 2691, "post_date": "2026-12-16 13:24", "body_text": "320E净投放转移到海外链"}],
                    [],
                    logger,
                    now_bj=now_bj,
                )

            self.assertTrue(any(m[2] == "timeSensitive" and "高抛区" in m[0] for m in sent_msgs))
            high_msg = [m for m in sent_msgs if "高抛区" in m[0]][0]
            self.assertIn("🤖 AI 实时研判：", high_msg[1])
            self.assertIn("锁利", high_msg[1])
            self.assertTrue(all(m == "deepseek-flash" for m in captured_models))
            self.assertIsNotNone(reply)
            self.assertEqual(reply["model"], "deepseek-flash")
            self.assertIn("0.831", reply["answer"])

            # AI 失败时绝不阻塞原规则告警发送
            state2 = watcher.load_state(Path("/nonexistent/state.json"))
            sent_msgs.clear()
            with (
                patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
                patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
                patch.object(sentinel, "fetch_minute_kline", return_value=[]),
                patch.object(sentinel.urllib_request, "urlopen", side_effect=TimeoutError("ai down")),
            ):
                sentinel.check_sentinel_once(cfg, state2, snap_path, logger, now_ts=now_bj.timestamp(), force=True, notify_fn=fake_notify)
            self.assertTrue(any("高抛区" in m[0] for m in sent_msgs))

    def test_dive_warning_weight_divergence_and_cooldown(self) -> None:
        s_cfg = sentinel.default_sentinel_config()
        self.assertIn("sh688072", s_cfg["weight_codes"])
        s_state: dict = {}
        t0 = _bj(2026, 12, 16, 13, 19)

        # 1) 权重未拐头 -> 不误报
        snap_flat = {
            "symbol": {"name": "科创半导体ETF华夏", "price": 0.830, "prev_close": 0.818, "high": 0.843, "chg_pct": 1.47, "est_amount_yi": 160.0, "pct_5m": 0.12, "rate_ratio_10m": 0.65},
            "technicals": {"ma13": 0.805, "ma60": 0.785, "boll_lower": 0.76, "boll_upper": 0.840},
            "ma55": {"symbol": {"m15": {"ma55": 0.809, "vol_ratio": 0.62}}},
            "index": {"price": 3633.0, "chg_pct": 0.1, "consec_above_days": 0},
            "gauge": {"name": "中际旭创", "price": 448.0, "prev_close": 418.0, "high": 450.5, "chg_pct": 7.18, "est_amount_yi": 240.0, "pct_5m": 1.20},
            "weights": [
                {"name": "中微公司", "pct_5m": 0.10, "dd_5m": -0.05, "pullback_from_high_pct": 0.8},
                {"name": "拓荆科技", "pct_5m": -0.10, "dd_5m": -0.15, "pullback_from_high_pct": 0.9},
            ],
        }
        sigs_flat = sentinel.evaluate_sentinel_signals(s_cfg, snap_flat, s_state, t0)
        self.assertNotIn("dive_warn_divergence", {s["key"] for s in sigs_flat})

        # 2) 还原 13:19 跳水前现场：588170 卡在 0.830 缩量滞后，权重先砸 + 大光 5m 爆拉抽血 -> 触发 timeSensitive
        snap_dive = {
            "symbol": {"name": "科创半导体ETF华夏", "price": 0.830, "prev_close": 0.818, "high": 0.843, "chg_pct": 1.47, "est_amount_yi": 160.0, "pct_5m": 0.0, "rate_ratio_10m": 0.62},
            "technicals": {"ma13": 0.805, "ma60": 0.785, "boll_lower": 0.76, "boll_upper": 0.840},
            "ma55": {"symbol": {"m15": {"ma55": 0.809, "vol_ratio": 0.62}}},
            "index": {"price": 3633.0, "chg_pct": 0.1, "consec_above_days": 0},
            "gauge": {"name": "中际旭创", "price": 448.97, "prev_close": 418.0, "high": 450.5, "chg_pct": 7.41, "est_amount_yi": 245.0, "pct_5m": 1.35},
            "weights": [
                {"name": "中微公司", "pct_5m": -0.48, "dd_5m": -0.55, "pullback_from_high_pct": 1.7},
                {"name": "北方华创", "pct_5m": -0.36, "dd_5m": -0.45, "pullback_from_high_pct": 2.4},
                {"name": "拓荆科技", "pct_5m": -0.62, "dd_5m": -0.78, "pullback_from_high_pct": 3.5},
            ],
        }
        sigs_dive = sentinel.evaluate_sentinel_signals(s_cfg, snap_dive, s_state, t0)
        dive_hits = [s for s in sigs_dive if s["key"] == "dive_warn_divergence"]
        self.assertEqual(len(dive_hits), 1)
        self.assertEqual(dive_hits[0]["level"], "timeSensitive")
        self.assertIn("防跳水·权重背离", dive_hits[0]["title"])
        self.assertIn("拓荆科技", dive_hits[0]["body"])
        self.assertIn("抽血", dive_hits[0]["body"])

        # 3) 45 分钟冷却期内不重复触发
        sigs_cd = sentinel.evaluate_sentinel_signals(s_cfg, snap_dive, s_state, _bj(2026, 12, 16, 13, 30))
        self.assertNotIn("dive_warn_divergence", {s["key"] for s in sigs_cd})

    def test_fetch_daily_kline_uses_ifzq_and_proxy_fallback(self) -> None:
        from unittest import mock

        class _Resp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, exc_type, exc, tb) -> None:
                return None

        sample_rows = [["2026-12-15", "9.90", "10.00", "10.10", "9.80", "12000"], ["2026-12-16", "10.00", "10.20", "10.30", "9.90", "12345"]]

        # 1) 主源 ifzq.gtimg.cn（不带 web. 前缀）直接成功
        seen_urls: list[str] = []

        def ok_urlopen(req, timeout=6.0):
            seen_urls.append(req.full_url)
            body = json.dumps({"code": 0, "data": {"sh588170": {"qfqday": sample_rows}}}).encode("utf-8")
            return _Resp(body)

        with mock.patch.object(sentinel.urllib_request, "urlopen", side_effect=ok_urlopen):
            rows = sentinel.fetch_daily_kline("sh588170", count=30)
        self.assertEqual(rows, sample_rows)
        self.assertEqual(len(seen_urls), 1)
        self.assertTrue(seen_urls[0].startswith("https://ifzq.gtimg.cn/appstock/app/fqkline/get"))
        self.assertNotIn("web.ifzq.gtimg.cn", seen_urls[0])

        # 2) 主源报错时自动回退 proxy.finance.qq.com（兼容前导 '='）
        fallback_urls: list[str] = []

        def fallback_urlopen(req, timeout=6.0):
            fallback_urls.append(req.full_url)
            if "ifzq.gtimg.cn" in req.full_url:
                raise RuntimeError("HTTP 501")
            body = ("=" + json.dumps({"code": 0, "data": {"sz000001": {"qfqday": sample_rows}}})).encode("utf-8")
            return _Resp(body)

        with mock.patch.object(sentinel.urllib_request, "urlopen", side_effect=fallback_urlopen):
            rows_fb = sentinel.fetch_daily_kline("sz000001", count=40)
        self.assertEqual(rows_fb, sample_rows)
        self.assertEqual(len(fallback_urls), 2)
        self.assertIn("proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get", fallback_urls[1])

        # 3) 主备全部失败时抛出异常
        def fail_urlopen(req, timeout=6.0):
            raise RuntimeError("network down")

        with mock.patch.object(sentinel.urllib_request, "urlopen", side_effect=fail_urlopen):
            with self.assertRaises(RuntimeError):
                sentinel.fetch_daily_kline("sz000001", count=40)

    def test_market_volume_inflection_rule10(self) -> None:
        s_cfg = sentinel.default_sentinel_config()
        s_state: dict = {}
        snap = {
            "symbol": {"name": "科创半导体ETF", "price": 0.815, "chg_pct": 0.4, "low": 0.805, "high": 0.819, "est_amount_yi": 130.0},
            "technicals": {},
            "index": {"name": "上证指数", "price": 3630.0, "chg_pct": 0.1, "consec_above_days": 0},
            "gauge": {"name": "中际旭创", "price": 430.0, "prev_close": 420.0, "high": 432.0, "chg_pct": 2.38, "est_amount_yi": 180.0},
            "market_volume": {
                "total_amount_yi": 9800.0,
                "delta_pct": 12.5,
                "est_full_yi": 16800.0,
                "vol_trend": "expand",
                "vol_trend_label": "↗缩转放",
                "vol_trend_ratio": 1.38,
            },
        }
        sigs = sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 16, 13, 20))
        self.assertIn("market_vol_expand", {s["key"] for s in sigs})
        mv_sig = next(s for s in sigs if s["key"] == "market_vol_expand")
        self.assertIn("↗缩转放", mv_sig["title"])
        # 30 分钟冷却内同方向不重复
        sigs2 = sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 16, 13, 35))
        self.assertNotIn("market_vol_expand", {s["key"] for s in sigs2})
        # 切换为放转缩可立即触发
        snap["market_volume"]["vol_trend"] = "shrink"
        snap["market_volume"]["vol_trend_label"] = "↘放转缩"
        sigs3 = sentinel.evaluate_sentinel_signals(s_cfg, snap, s_state, _bj(2026, 12, 16, 13, 36))
        self.assertIn("market_vol_shrink", {s["key"] for s in sigs3})


if __name__ == "__main__":
    unittest.main()
