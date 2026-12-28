"""阿狼主体系（MA144/权限链/黄白线做T/斐波那契/13日止损/5日保护/揉搓线）与兰斯洛t MA20·55·233 单元测试。"""

from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "desktop"))

from core import event_bus, market_data, strategy  # noqa: E402
from server import screener, sentinel, watcher  # noqa: E402


def _make_daily_rows(closes: list[float], *, start: date = date(2026, 1, 5), vol: float = 100000.0) -> list[list]:
    rows = []
    cur = start
    for i, c in enumerate(closes):
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        o = round(c * 0.995, 4)
        h = round(c * 1.01, 4)
        lo = round(c * 0.99, 4)
        rows.append([cur.isoformat(), f"{o}", f"{c}", f"{h}", f"{lo}", f"{vol}"])
        cur += timedelta(days=1)
    return rows


def _make_min_bars(closes: list[float], *, period_min: int = 15, vol: float = 5000.0) -> list[market_data.MinBar]:
    bars: list[market_data.MinBar] = []
    dt = datetime(2026, 11, 2, 9, 45)
    for c in closes:
        bars.append(
            market_data.MinBar(
                time_str=dt.strftime("%Y%m%d%H%M"),
                open=round(c * 0.998, 4),
                close=round(c, 4),
                high=round(c * 1.003, 4),
                low=round(c * 0.996, 4),
                volume=vol,
            )
        )
        dt += timedelta(minutes=period_min)
        if dt.hour >= 15:
            dt = (dt + timedelta(days=1)).replace(hour=9, minute=45)
    return bars


class TestAlangStrategyEngine(unittest.TestCase):
    def test_daily_ma144_and_m15_ma20_ma55_ma233(self) -> None:
        # 160 根上涨日K -> 产出 MA144 与 low_13d
        closes = [round(3000.0 + i * 5.0, 2) for i in range(160)]
        rows = _make_daily_rows(closes)
        tech = market_data.compute_daily_technicals_from_rows(rows)
        self.assertIsNotNone(tech["ma144"])
        self.assertGreater(tech["ma20"], tech["ma60"])
        self.assertGreater(tech["ma60"], tech["ma144"])
        self.assertIsNotNone(tech["low_13d"])
        self.assertIsNotNone(tech["prev_high"])

        # 240 根 15m K 线 -> 同时产出 MA20 / MA55 / MA233
        m_closes = [round(1.20 - i * 0.001, 4) for i in range(200)] + [round(0.95 + i * 0.002, 4) for i in range(40)]
        bars = _make_min_bars(m_closes)
        snap = market_data.compute_ma55_snapshot(bars, period="m15", live_price=m_closes[-1])
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.ma20)
        self.assertIsNotNone(snap.ma233)
        self.assertTrue(snap.ma233_above_close)
        self.assertGreater(snap.dist_ma233_pct, 0.0)

    def test_market_regime_ma144_and_three_layer_minimum_permission(self) -> None:
        up_closes = [round(3200.0 + i * 4.0, 2) for i in range(160)]
        up_rows = _make_daily_rows(up_closes)
        idx_q = {"price": up_closes[-1], "chg_pct": 0.8}
        sym_q = {"price": up_closes[-1], "chg_pct": 1.2}
        # 1. 三层均在多头 -> UPTREND
        reg_up = strategy.evaluate_market_regime(
            up_rows, idx_q, symbol_rows=up_rows, symbol_quote=sym_q, gauge_quote={"price": 100.0, "chg_pct": 1.0}
        )
        self.assertEqual(reg_up["effective_state"], "UPTREND")
        self.assertFalse(reg_up["below_ma144"])
        self.assertIn("75%", reg_up["position_cap"])

        # 2. 三层取最弱：指数主升但风向标暴跌 -5.5% -> 降级为 RISK
        reg_gauge_risk = strategy.evaluate_market_regime(
            up_rows, idx_q, symbol_rows=up_rows, symbol_quote=sym_q, gauge_quote={"price": 94.5, "chg_pct": -5.5}
        )
        self.assertEqual(reg_gauge_risk["index_state"], "UPTREND")
        self.assertEqual(reg_gauge_risk["gauge_state"], "RISK")
        self.assertEqual(reg_gauge_risk["effective_state"], "RISK")

        # 3. 指数有效跌破 MA144 -> RISK 且区分放量/缩量跌破
        below_p = float(reg_up["ma144"]) * 0.98
        reg_break = strategy.evaluate_market_regime(
            up_rows, {"price": below_p, "chg_pct": -2.0}, market_vol_delta_pct=25.0
        )
        self.assertEqual(reg_break["effective_state"], "RISK")
        self.assertTrue(reg_break["below_ma144"])
        self.assertIn("放量跌破144线", reg_break["break_kind"])

        reg_shrink_break = strategy.evaluate_market_regime(
            up_rows, {"price": below_p, "chg_pct": -1.0}, market_vol_delta_pct=-18.0
        )
        self.assertEqual(reg_shrink_break["effective_state"], "RISK")
        self.assertIn("缩量跌破144线", reg_shrink_break["break_kind"])

    def test_intraday_t_signals_redlines_gap_sell_and_risk_override(self) -> None:
        now_am = datetime(2026, 12, 21, 9, 50, tzinfo=market_data.BEIJING_TZ)
        reg_adj = {"effective_state": "ADJUST", "index_prev_high": 3700.0, "index_prev_close": 3690.0, "index_boll_upper": 3800.0}

        # 1. 现象1：低开 + 缩量 + 黄线在上 + 不破支撑
        t1 = strategy.evaluate_intraday_t_signals(
            now_am,
            index_quote={"price": 3680.0, "open": 3675.0, "prev_close": 3690.0},
            symbol_quote={"price": 0.80, "open": 0.798, "prev_close": 0.805, "chg_pct": -0.6},
            regime=reg_adj,
            style_diff=0.65,
            market_vol_delta_pct=-10.0,
            index_support=3600.0,
        )
        self.assertTrue(t1["in_gold_window"])
        self.assertFalse(t1["stop_loss_avoid_window"])
        self.assertTrue(any(a["code"] == "low_open_shrink_yellow" for a in t1["allow_signals"]))

        # 2. 现象2：高开 + 放量 + 黄线在上 + 09:45 后守住前高缺口下沿
        t2 = strategy.evaluate_intraday_t_signals(
            now_am,
            index_quote={"price": 3715.0, "open": 3710.0, "prev_close": 3690.0},
            symbol_quote={"price": 0.82, "open": 0.815, "prev_close": 0.805, "chg_pct": 1.86},
            regime=reg_adj,
            style_diff=0.50,
            market_vol_delta_pct=12.0,
        )
        self.assertTrue(t2["gap_up_held"])
        self.assertTrue(any(a["code"] == "high_open_expand_yellow" for a in t2["allow_signals"]))

        # 3. 禁买红线1：黄线迅速放量下穿白线 + 13:30 止损避开段 + +5% 禁追
        now_pm = datetime(2026, 12, 21, 13, 30, tzinfo=market_data.BEIJING_TZ)
        t3 = strategy.evaluate_intraday_t_signals(
            now_pm,
            index_quote={"price": 3690.0, "open": 3690.0, "prev_close": 3690.0},
            symbol_quote={"price": 0.85, "open": 0.81, "prev_close": 0.805, "chg_pct": 5.59},
            regime=reg_adj,
            style_diff=-0.35,
            prev_style_diff=0.25,
            market_vol_delta_pct=18.0,
        )
        self.assertTrue(t3["stop_loss_avoid_window"])
        self.assertTrue(t3["chase_5pct_redline"])
        self.assertTrue(any(r["code"] == "yellow_cross_down_expand" for r in t3["forbid_redlines"]))
        self.assertEqual(t3["allow_signals"], [])

        # 4. 低开横盘 3 根 15m 未过缺口（昨收）标准卖点
        m15_fail = [
            ["202612210945", "3675", "3680", "3684", "3672", "1000"],
            ["202612211000", "3680", "3682", "3686", "3678", "900"],
            ["202612211015", "3682", "3679", "3685", "3677", "800"],
        ]
        t4 = strategy.evaluate_intraday_t_signals(
            datetime(2026, 12, 21, 10, 20, tzinfo=market_data.BEIJING_TZ),
            index_quote={"price": 3679.0, "open": 3675.0, "prev_close": 3690.0},
            symbol_quote={"price": 0.80, "open": 0.80, "prev_close": 0.80, "chg_pct": 0.0},
            regime=reg_adj,
            index_m15_rows=m15_fail,
        )
        self.assertTrue(t4["low_open_gap_fail_sell"])

        # 5. RISK 市场状态覆盖所有做 T 买入权限
        t5 = strategy.evaluate_intraday_t_signals(
            now_am,
            index_quote={"price": 3680.0, "open": 3675.0, "prev_close": 3690.0},
            symbol_quote={"price": 0.80, "open": 0.798, "prev_close": 0.805, "chg_pct": -0.6},
            regime={**reg_adj, "effective_state": "RISK"},
            style_diff=0.80,
            market_vol_delta_pct=-8.0,
        )
        self.assertEqual(t5["t_permission"], "禁止买T(RISK)")
        self.assertEqual(t5["allow_signals"], [])

    def test_fibonacci_13d_protection_ma5_guard_and_rubbing_line(self) -> None:
        # 构造上升趋势 + 揉搓线（昨日长上影，今日红K长下影 -> 承接力度大但只承接不追高）
        base_closes = [round(10.0 + i * 0.15, 2) for i in range(28)]
        rows = _make_daily_rows(base_closes)
        # 覆盖最后两天为标准揉搓线（昨上影，今红K下影）
        rows[-2] = ["2026-02-12", "14.00", "14.05", "15.20", "13.98", "120000"]
        rows[-1] = ["2026-02-13", "14.00", "14.10", "14.15", "13.00", "130000"]

        swp = strategy.compute_swing_and_protection(
            rows,
            live_price=14.10,
            cost_price=12.00,
            today_str="2026-02-13",
            buy_date="2026-01-20",
            live_open=14.00,
            live_high=14.15,
            live_low=13.00,
        )
        self.assertGreater(swp["f382"], swp["f618"])
        self.assertGreater(swp["stop_13d_price"], 0)
        self.assertAlmostEqual(swp["stop_13d_price"], round(swp["low_5d"] * 0.97, 4), places=4)
        self.assertTrue(swp["rubbing_line"]["triggered"])
        self.assertEqual(swp["rubbing_line"]["label"], "承接力度大但只承接不追高")

        # 盈利单跌破 MA5 触发利润保护
        swp_guard = strategy.compute_swing_and_protection(rows, live_price=13.20, cost_price=12.00, today_str="2026-02-13")
        self.assertTrue(swp_guard["ma5_profit_breached"])

        # 下跌趋势黑K下影接上影 -> 中继下跌 + 13日时间证伪
        dn_closes = [round(20.0 - i * 0.25, 2) for i in range(28)]
        dn_rows = _make_daily_rows(dn_closes)
        dn_rows[-2] = ["2026-02-12", "13.30", "13.25", "13.35", "12.10", "120000"]
        dn_rows[-1] = ["2026-02-13", "13.25", "13.15", "14.30", "13.10", "120000"]
        swp_dn = strategy.compute_swing_and_protection(
            dn_rows,
            live_price=13.15,
            cost_price=13.30,
            today_str="2026-02-13",
            buy_date="2026-01-15",
            live_open=13.25,
            live_high=14.30,
            live_low=13.10,
        )
        self.assertTrue(swp_dn["rubbing_line"]["triggered"])
        self.assertEqual(swp_dn["rubbing_line"]["label"], "中继下跌")
        self.assertTrue(swp_dn["time_falsified_13d"])

    def test_sentinel_new_alerts_prompts_event_bus_and_screener_boundary(self) -> None:
        s_cfg = sentinel.default_sentinel_config()
        now_bj = datetime(2026, 12, 21, 13, 35, tzinfo=market_data.BEIJING_TZ)
        snap = {
            "updated_at": "2026-12-21 13:35:00",
            "symbol": {"name": "科创半导体ETF", "price": 0.820, "chg_pct": 1.2, "low": 0.805, "high": 0.825, "est_amount_yi": 18.0},
            "technicals": {"ma5": 0.830, "ma13": 0.810, "ma60": 0.790, "ma144": 0.760, "boll_lower": 0.77, "boll_mid": 0.81, "boll_upper": 0.85},
            "index": {"name": "上证指数", "price": 3580.0, "chg_pct": -1.5, "consec_above_days": 0},
            "gauge": {"name": "中际旭创", "price": 100.0, "chg_pct": -1.0, "high": 102.0, "prev_close": 101.0},
            "position": {"shares": 100000, "cost_price": 0.790, "pnl": 3000.0, "pnl_pct": 3.8, "cash": 20000.0, "pos_pct": 80.4},
            "ma55": {
                "symbol": {
                    "m15": {"ma20": 0.818, "ma55": 0.812, "ma233": 0.823, "dist_ma233_pct": 0.37, "ma233_above_close": True, "cur_price": 0.820},
                    "m60": {"ma55": 0.805},
                },
                "index": {"m15": {}, "m60": {}},
            },
            "regime": {"effective_state": "RISK", "state_label": "高危防守", "position_cap": "≤30%", "below_ma144": True, "ma144": 3620.0, "index_prev_ma144": 3621.0, "index_prev_close": 3634.0, "ma144_dist_pct": -1.1, "break_kind": "放量跌破144线", "stage": "破MA144"},
            "intraday_t": {
                "window_label": "午后噪声段(止损避开13:00-14:30)",
                "stop_loss_avoid_window": True,
                "yellow_white_label": "白线在上",
                "style_diff": -0.45,
                "gap_note": "低开未补",
                "t_permission": "禁止买T(RISK)",
                "forbid_redlines": [{"code": "yellow_cross_down_expand", "label": "黄线放量下穿白线"}],
                "low_open_gap_fail_sell": True,
                "low_open_gap_fail_target": "指数",
            },
            "swing_protection": {"f382": 0.815, "f618": 0.795, "stop_13d_price": 0.765, "day_channel_stop": 0.801, "week_channel_stop": 0.785, "ma5_profit_breached": True, "rubbing_line": {"triggered": False}},
        }
        state: dict = {}
        sigs = sentinel.evaluate_sentinel_signals(s_cfg, snap, state, now_bj)
        keys = {s["key"] for s in sigs}
        self.assertIn("ma144_breach", keys)
        self.assertIn("t_redline_yellow_down", keys)
        self.assertIn("low_open_gap_fail_sell", keys)
        self.assertIn("ma5_profit_guard", keys)
        self.assertIn("ma233_t_target", keys)

        # EventBus 正确归类所有新增标签
        for s in sigs:
            self.assertEqual(event_bus.infer_event_category(title=s["title"]), "sentinel")

        # 晚间复盘 Prompt 包含三层权限链、方案123、MA144、兰斯洛t与双跌停隔离边界
        msgs = sentinel.build_nightly_review_prompt(snap, [], [], s_cfg, now_bj=now_bj)
        sys_txt = msgs[0]["content"]
        usr_txt = msgs[1]["content"]
        self.assertIn("单向权限链", sys_txt)
        self.assertIn("方案1", sys_txt)
        self.assertIn("13:00–14:30", sys_txt)
        self.assertIn("兰斯洛t", sys_txt)
        self.assertIn("双跌停", sys_txt)
        self.assertIn("MA144", usr_txt)
        self.assertIn("0.382=", usr_txt)

        # 双跌停筛选报告明确标注边缘打野模块
        logger = watcher.setup_logging()
        with (
            patch.object(screener, "fetch_limit_down_pool", return_value=("20261221", [])),
            patch.object(screener, "fetch_sector_codes", return_value={}),
            patch.object(screener.core_sentiment, "fetch_market_sentiment", return_value={"ok": False}),
        ):
            res = screener.run_double_limit_down_screen(watcher.default_config(), logger, date_yyyymmdd="20261221", now_bj=now_bj)
        self.assertEqual(res["module"], "edge_double_limit_down")
        self.assertIn("边缘打野模块", res["report_text"])


if __name__ == "__main__":
    unittest.main()
