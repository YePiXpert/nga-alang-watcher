"""核心行情代码规范化、盈亏计算与快捷键解析单元测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "desktop"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.alerts import AlertEngine, Ma55Watcher, MoveWatcher, VolumeInflectionWatcher, rules_aloud, rules_now
from app.hotkey import parse_hotkey
from app.portfolio import (
    AppConfig,
    AppSettings,
    FeeRates,
    Holding,
    PriceAlert,
    calculate_portfolio,
    calibrate_fee_rates,
    detect_security_type,
    estimate_trade_fee,
    format_orb_index,
    format_orb_money,
    format_signed_money,
    format_signed_pct,
    load_config,
    save_config,
)
from app.quote_service import (
    BEIJING_TZ,
    DayVolumeCurve,
    IntradayData,
    IntradayPoint,
    KBar,
    Ma55Snapshot,
    MarketVolumeBaseline,
    MarketVolumeSnapshot,
    MinBar,
    Quote,
    VolumeTrend,
    compute_ma55_snapshot,
    compute_market_volume_snapshot,
    compute_market_volume_trend,
    compute_moving_averages,
    compute_stock_volume_trend,
    get_market_status,
    hhmm_to_slot,
    is_etf_or_fund,
    merge_market_volume_baselines,
    normalize_a_share_code,
    parse_five_day_volume_payload,
    parse_intraday_payload,
    parse_mkline_payload,
    parse_search_payload,
    should_poll_quotes_fast,
)
from app.ui import fmt


class TestCoreLogic(unittest.TestCase):
    def test_normalize_a_share_code(self) -> None:
        self.assertEqual(normalize_a_share_code("600519"), "sh600519")
        self.assertEqual(normalize_a_share_code("688981"), "sh688981")
        self.assertEqual(normalize_a_share_code("510300"), "sh510300")
        self.assertEqual(normalize_a_share_code("000001"), "sz000001")
        self.assertEqual(normalize_a_share_code("300750"), "sz300750")
        self.assertEqual(normalize_a_share_code("159915"), "sz159915")
        self.assertEqual(normalize_a_share_code("835185"), "bj835185")
        self.assertEqual(normalize_a_share_code("920001"), "bj920001")
        self.assertEqual(normalize_a_share_code("113050"), "sh113050")
        self.assertEqual(normalize_a_share_code("123001"), "sz123001")
        # 显式前缀优先保留（如上证指数 sh000001）
        self.assertEqual(normalize_a_share_code("sh000001"), "sh000001")
        self.assertEqual(normalize_a_share_code("000001.SH"), "sh000001")
        self.assertEqual(normalize_a_share_code("600519.sh"), "sh600519")

        with self.assertRaises(ValueError):
            normalize_a_share_code("AAPL")

    def test_etf_precision(self) -> None:
        self.assertTrue(is_etf_or_fund("sh510300"))
        self.assertTrue(is_etf_or_fund("sz159915"))
        self.assertFalse(is_etf_or_fund("sh600519"))

    def test_market_status(self) -> None:
        cases = [
            (datetime(2026, 11, 23, 9, 14, 59, tzinfo=BEIJING_TZ), ("未开盘", False), False),
            (datetime(2026, 11, 23, 9, 15, 0, tzinfo=BEIJING_TZ), ("竞价中", True), True),
            (datetime(2026, 11, 23, 9, 24, 59, tzinfo=BEIJING_TZ), ("竞价中", True), True),
            (datetime(2026, 11, 23, 9, 25, 0, tzinfo=BEIJING_TZ), ("待开盘", False), True),
            (datetime(2026, 11, 23, 9, 29, 59, tzinfo=BEIJING_TZ), ("待开盘", False), True),
            (datetime(2026, 11, 23, 9, 30, 0, tzinfo=BEIJING_TZ), ("交易中", True), True),
            (datetime(2026, 11, 23, 11, 30, 0, tzinfo=BEIJING_TZ), ("交易中", True), True),
            # 11:30 刚过，界面立即显示灰点午休，后台仍静默补抓 30 秒收盘定格价
            (datetime(2026, 11, 23, 11, 30, 1, tzinfo=BEIJING_TZ), ("午休", False), True),
            (datetime(2026, 11, 23, 11, 30, 30, tzinfo=BEIJING_TZ), ("午休", False), True),
            (datetime(2026, 11, 23, 11, 30, 31, tzinfo=BEIJING_TZ), ("午休", False), False),
            (datetime(2026, 11, 23, 12, 59, 54, tzinfo=BEIJING_TZ), ("午休", False), False),
            (datetime(2026, 11, 23, 12, 59, 55, tzinfo=BEIJING_TZ), ("午休", False), True),
            (datetime(2026, 11, 23, 13, 0, 0, tzinfo=BEIJING_TZ), ("交易中", True), True),
            (datetime(2026, 11, 23, 15, 0, 0, tzinfo=BEIJING_TZ), ("交易中", True), True),
            # 15:00 刚过，界面立即显示灰点已收盘，后台仍静默补抓 30 秒收盘定格价
            (datetime(2026, 11, 23, 15, 0, 1, tzinfo=BEIJING_TZ), ("已收盘", False), True),
            (datetime(2026, 11, 23, 15, 0, 30, tzinfo=BEIJING_TZ), ("已收盘", False), True),
            (datetime(2026, 11, 23, 15, 0, 31, tzinfo=BEIJING_TZ), ("已收盘", False), False),
            (datetime(2026, 11, 23, 15, 2, 0, tzinfo=BEIJING_TZ), ("已收盘", False), False),
            # 周六
            (datetime(2026, 11, 21, 10, 0, 0, tzinfo=BEIJING_TZ), ("休市", False), False),
        ]
        for dt, expected_status, expected_fast_poll in cases:
            with self.subTest(dt=dt.isoformat()):
                self.assertEqual(get_market_status(dt), expected_status)
                self.assertEqual(should_poll_quotes_fast(dt), expected_fast_poll)

    def test_portfolio_calculation_including_negative_cost(self) -> None:
        holdings = [
            Holding(code="sh600519", cost=1500.0, shares=100),
            Holding(code="sh510300", cost=4.0, shares=10000),
            Holding(code="sz000001", cost=-2.0, shares=1000),  # 做T降至负成本
        ]
        quotes = {
            "sh600519": Quote("sh600519", "600519", "贵州茅台", 1550.0, 1520.0, 1525.0, 30.0, 1.97, 2),
            "sh510300": Quote("sh510300", "510300", "沪深300ETF", 3.90, 4.00, 3.98, -0.10, -2.50, 3),
            "sz000001": Quote("sz000001", "000001", "平安银行", 11.0, 10.5, 10.6, 0.5, 4.76, 2),
        }

        summary = calculate_portfolio(holdings, quotes)
        self.assertEqual(summary.quoted_count, 3)
        self.assertAlmostEqual(summary.positions[0].daily_pnl, 3000.0)
        self.assertAlmostEqual(summary.positions[0].total_pnl, 5000.0)
        self.assertAlmostEqual(summary.positions[1].daily_pnl, -1000.0)
        self.assertAlmostEqual(summary.positions[1].total_pnl, -1000.0)
        self.assertAlmostEqual(summary.positions[2].total_pnl, 13000.0)
        self.assertIsNone(summary.positions[2].total_pnl_pct)
        self.assertEqual(format_signed_pct(summary.positions[2].total_pnl_pct), "回本")

        self.assertAlmostEqual(summary.total_daily_pnl, 2500.0)
        self.assertAlmostEqual(summary.total_pnl, 17000.0)
        self.assertEqual(format_signed_money(17000.0), "+17,000.0")

    def test_bought_today_pnl_and_next_day_rollover(self) -> None:
        holdings = [
            Holding(code="sh600036", cost=43.734, shares=500, buy_date="2026-11-23"),
            Holding(code="sz300059", cost=18.472, shares=1100, buy_date="2026-11-23"),
            Holding(code="sh605117", cost=76.258, shares=200, buy_date="2026-11-23"),
        ]
        quotes = {
            "sh600036": Quote("sh600036", "600036", "招商银行", 43.88, 44.00, 43.73, -0.12, -0.27, 2),
            "sz300059": Quote("sz300059", "300059", "东方财富", 18.55, 18.41, 18.45, 0.14, 0.76, 2),
            "sh605117": Quote("sh605117", "605117", "德业股份", 75.30, 77.13, 76.36, -1.83, -2.37, 2),
        }

        # 当天按成本价计算当日盈亏，与券商 App 一致
        same_day = calculate_portfolio(holdings, quotes, today="2026-11-23")
        self.assertTrue(same_day.positions[0].is_bought_today)
        self.assertAlmostEqual(same_day.positions[0].daily_pnl, 73.0, places=2)
        self.assertAlmostEqual(same_day.positions[1].daily_pnl, 85.8, places=2)
        self.assertAlmostEqual(same_day.positions[2].daily_pnl, -191.6, places=2)
        self.assertAlmostEqual(same_day.total_daily_pnl, -32.8, places=2)

        # 次日自动切回按昨收价计算当日盈亏
        next_day = calculate_portfolio(holdings, quotes, today="2026-11-24")
        self.assertFalse(next_day.positions[0].is_bought_today)
        self.assertAlmostEqual(next_day.positions[0].daily_pnl, -60.0, places=2)
        self.assertAlmostEqual(next_day.positions[1].daily_pnl, 154.0, places=2)
        self.assertAlmostEqual(next_day.positions[2].daily_pnl, -366.0, places=2)
        self.assertAlmostEqual(next_day.total_daily_pnl, -272.0, places=2)

    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "portfolio.json"
            cfg = AppConfig(
                holdings=[
                    Holding(
                        code="sh600519",
                        cost=1510.5,
                        shares=200,
                        alias="茅台",
                        buy_date="2026-11-23",
                        trade_date="2026-11-23",
                        today_buy_shares=100,
                        today_buy_amount=150000.0,
                    )
                ],
                alerts=[PriceAlert(code="sh600519", enabled=True, high_price=1600.0, low_price=1450.0, pct_limit=3.0)],
                settings=AppSettings(
                    refresh_seconds=0.5,
                    opacity=0.75,
                    theme="light",
                    hover_expand=False,
                    click_outside_collapse=True,
                    orb_style="ring",
                    sort_mode="pct",
                    show_indices=True,
                    indices=["sh000001", "sz399001"],
                    privacy_mode=True,
                    auto_hide_closed=True,
                    alert_disguise_title="工作备忘",
                    alert_sound=True,
                    today_closed_pnl=320.5,
                    today_closed_pnl_date="2026-11-23",
                    boss_key="Ctrl+Shift+H",
                ),
            )
            save_config(cfg, cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(len(loaded.holdings), 1)
            self.assertEqual(loaded.holdings[0].code, "sh600519")
            self.assertEqual(loaded.holdings[0].alias, "茅台")
            self.assertEqual(loaded.holdings[0].buy_date, "2026-11-23")
            self.assertEqual(loaded.holdings[0].today_buy_shares, 100)
            self.assertEqual(len(loaded.alerts), 1)
            self.assertEqual(loaded.alerts[0].high_price, 1600.0)
            self.assertEqual(loaded.settings.refresh_seconds, 0.5)
            self.assertEqual(loaded.settings.opacity, 0.75)
            self.assertEqual(loaded.settings.theme, "light")
            self.assertFalse(loaded.settings.hover_expand)
            self.assertTrue(loaded.settings.privacy_mode)
            self.assertEqual(loaded.settings.orb_style, "ring")
            self.assertEqual(loaded.settings.sort_mode, "pct")
            self.assertEqual(loaded.aliases, {"sh600519": "茅台"})
            self.assertEqual(loaded.settings.indices, ["sh000001", "sz399001"])
            self.assertEqual(loaded.settings.alert_disguise_title, "工作备忘")
            self.assertAlmostEqual(loaded.settings.today_closed_pnl, 320.5)
            self.assertEqual(loaded.settings.boss_key, "Ctrl+Shift+H")

    def test_broker_fee_rates_estimation(self) -> None:
        self.assertEqual(detect_security_type("sh600036"), "stock")
        self.assertEqual(detect_security_type("sh510300"), "etf")
        self.assertEqual(detect_security_type("sz159915"), "etf")
        self.assertEqual(detect_security_type("sh113050"), "sh_bond")
        self.assertEqual(detect_security_type("sz123001"), "sz_bond")

        # 招行买入 500×43.73: 佣金 1.87 + 过户 0.22 = 2.09，总成本 43.734
        fee_buy, _ = estimate_trade_fee("sh600036", "buy", 43.73, 500)
        self.assertAlmostEqual(fee_buy, 2.09, places=2)
        self.assertAlmostEqual((43.73 * 500 + fee_buy) / 500, 43.734, places=3)

        # 股票小额最低 0.5 起步；卖出含万5印花税
        fee_small, _ = estimate_trade_fee("sh600036", "buy", 10.0, 100)
        self.assertAlmostEqual(fee_small, 0.51, places=2)  # 佣金0.50 + 过户0.01
        fee_sell, _ = estimate_trade_fee("sh600036", "sell", 43.73, 500)
        self.assertAlmostEqual(fee_sell, 13.02, places=2)  # 1.87 + 0.22 + 10.93

        # ETF 万1 最低0.2
        fee_etf, _ = estimate_trade_fee("sh510300", "buy", 4.0, 1000)
        self.assertAlmostEqual(fee_etf, 0.40, places=2)
        fee_etf_min, _ = estimate_trade_fee("sh510300", "buy", 1.0, 100)
        self.assertAlmostEqual(fee_etf_min, 0.20, places=2)

        # 可转债：沪万0.44、深万0.8，均最低0.5
        fee_sh_bond, _ = estimate_trade_fee("sh113050", "buy", 120.0, 200)
        self.assertAlmostEqual(fee_sh_bond, 1.06, places=2)
        fee_sz_bond, _ = estimate_trade_fee("sz123001", "sell", 120.0, 200)
        self.assertAlmostEqual(fee_sz_bond, 1.92, places=2)
        fee_bond_min, _ = estimate_trade_fee("sh113050", "buy", 100.0, 10)
        self.assertAlmostEqual(fee_bond_min, 0.50, places=2)

    def test_trade_replay_and_intraday_pnl_scenarios(self) -> None:
        from app.account import build_view
        from app.ledger import BUY, OPEN, SELL, Entry, replay

        today, next_day = "2026-11-23", "2026-11-24"
        quotes = {"sh600036": Quote("sh600036", "600036", "招商银行", 44.50, 44.00, 43.80, 0.50, 1.14, 2)}

        # 场景1：老仓 500 股（成本 42.0），盘中做T：先买 500 @ 43.6，再卖 500 @ 44.2
        entries = [
            Entry(kind=OPEN, id="a", time="2026-11-20 09:00:00", code="sh600036", price=42.0, shares=500),
            Entry(kind=BUY, id="b", time=f"{today} 10:00:00", code="sh600036", price=43.6, shares=500),
        ]
        st = replay(entries, today=today)
        self.assertEqual(st.holdings[0].shares, 1000)
        self.assertAlmostEqual(st.holdings[0].cost, 42.8, places=4)

        entries.append(Entry(kind=SELL, id="c", time=f"{today} 11:00:00", code="sh600036", price=44.2, shares=500))
        st = replay(entries, today=today)
        self.assertEqual(st.holdings[0].shares, 500)
        # 摊薄成本 = (42.8*1000 - 44.2*500) / 500 = 41.4
        self.assertAlmostEqual(st.holdings[0].cost, 41.4, places=4)

        # 当日盈亏 = 老仓(44.5-44.0)*500(250) + 做T利润(44.2-43.6)*500(300) = 550
        v1 = build_view(st, quotes)
        self.assertEqual(v1.summary.positions[0].daily_mode_label, "今日调仓/做T")
        self.assertAlmostEqual(v1.summary.positions[0].daily_pnl, 550.0, places=2)

        # 场景2：全部清仓（按现价 44.50 全卖），今日已实现盈亏仍计入当日总盈亏
        entries.append(Entry(kind=SELL, id="d", time=f"{today} 14:00:00", code="sh600036", price=44.5, shares=500))
        st = replay(entries, today=today)
        self.assertEqual(len(st.holdings), 0)
        self.assertEqual(len(st.closed_today), 1)
        self.assertAlmostEqual(build_view(st, quotes).daily_pnl, 550.0, places=2)
        # 这一轮总盈亏 = 清仓所得 22250 − 摊薄成本 41.4 × 500 = 1550（= 21800+22100+22250 − 21000−21800 − 0... 即全部卖出 − 全部买入）
        self.assertAlmostEqual(st.stats["sh600036"].realized, 44.2 * 500 + 44.5 * 500 - 42.0 * 500 - 43.6 * 500, places=2)

        # 场景3：跨天次日，昨天的清仓盈亏不带到今天
        st3 = replay(entries, today=next_day)
        self.assertEqual(st3.closed_today, [])
        self.assertAlmostEqual(build_view(st3, quotes).daily_pnl, 0.0, places=2)

    def test_calibrate_fee_rates(self) -> None:
        rates = FeeRates()
        # 25130 元买入，交割单费用 5.25 = 最低佣金 5 + 过户费 0.25
        new, text = calibrate_fee_rates(rates, "sz300750", "buy", 251.30, 100, 5.25)
        self.assertAlmostEqual(new.stock_min_commission, 5.0)
        self.assertIn("最低佣金", text)
        self.assertAlmostEqual(estimate_trade_fee("sz300750", "buy", 251.30, 100, new)[0], 5.25, places=2)
        # 22060 元买入，实际 3.30：佣金 3.08，折合万 1.396
        new2, text2 = calibrate_fee_rates(rates, "sh600036", "buy", 44.12, 500, 3.30)
        self.assertAlmostEqual(new2.stock_commission_rate, 3.08 / 22060, places=7)
        self.assertIn("万", text2)
        self.assertAlmostEqual(estimate_trade_fee("sh600036", "buy", 44.12, 500, new2)[0], 3.30, places=2)
        # 现有费率算得出来就不用改
        fee, _ = estimate_trade_fee("sh600036", "sell", 44.12, 500, rates)
        self.assertIsNone(calibrate_fee_rates(rates, "sh600036", "sell", 44.12, 500, fee))

    def test_parse_intraday_payload(self) -> None:
        stock_payload = {
            "data": {
                "sh600036": {
                    "data": {
                        "date": "20261123",
                        "data": [
                            "0930 43.73 100 437300.00",
                            "0931 44.00 300 1317300.00",
                        ],
                    },
                    "qt": {"sh600036": ["1", "招商银行", "600036", "44.00", "44.00"]},
                }
            }
        }
        parsed = parse_intraday_payload("sh600036", stock_payload)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertFalse(parsed.is_index)
        self.assertEqual(len(parsed.points), 2)
        self.assertIsNotNone(parsed.points[0].avg_price)
        self.assertAlmostEqual(parsed.points[1].avg_price or 0.0, 43.91, places=2)

        idx_payload = {
            "data": {
                "sh000001": {
                    "data": {
                        "date": "20261123",
                        "data": ["0930 3500.0 1000 3500000"],
                    },
                    "qt": {"sh000001": ["1", "上证指数", "000001", "3482.93", "3533.80"]},
                }
            }
        }
        idx_parsed = parse_intraday_payload("sh000001", idx_payload)
        self.assertIsNotNone(idx_parsed)
        assert idx_parsed is not None
        self.assertTrue(idx_parsed.is_index)
        self.assertIsNone(idx_parsed.points[0].avg_price)

    def test_alert_engine_and_cooldown(self) -> None:
        engine = AlertEngine()
        quotes = {
            "sh600036": Quote("sh600036", "600036", "招商银行", 45.20, 44.00, 44.10, 1.20, 2.73, 2),
        }
        rules = [
            PriceAlert(code="sh600036", enabled=True, high_price=45.0, low_price=42.0, pct_limit=2.5),
            PriceAlert(code="sh600036", enabled=False, high_price=40.0),
        ]
        out1 = engine.evaluate(quotes, rules, disguise_title="日程提醒", stealth=False, today="2026-11-23")
        # 应触发 high 和 pct_up 两条，停用规则不触发
        self.assertEqual(len(out1), 2)
        self.assertEqual(out1[0][0], "日程提醒")

        # 同日重复评估不重复刷屏
        out2 = engine.evaluate(quotes, rules, disguise_title="日程提醒", stealth=False, today="2026-11-23")
        self.assertEqual(len(out2), 0)

        # 跨日或 reset 后恢复触发
        out3 = engine.evaluate(quotes, rules, disguise_title="日程提醒", stealth=True, today="2026-11-24")
        self.assertEqual(len(out3), 2)
        self.assertIn("#0036", out3[0][1])

    def test_the_old_box_gives_way_to_the_live_one(self) -> None:
        old = PriceAlert(code="sh588170", high_price=0.831, low_price=0.766)
        brief = {"symbol_code": "sh588170", "levels_auto": True, "box_low": 0.70, "box_high": 0.81, "stop_loss": 0.679}

        def sides(alerts: list, now: dict) -> list:
            return [(a.high_price, a.low_price, a.pct_limit) for a in rules_now(alerts, now) if a.high_price or a.low_price or a.pct_limit]

        self.assertEqual(sides([old], brief), [(0.81, 0.70, None)])
        self.assertEqual(sides([old], {}), [], "连不上云端，也不再拿写死的数来画")
        split = [PriceAlert("sh588170", high_price=0.831), PriceAlert("sh588170", low_price=0.766), PriceAlert("sh588170", pct_limit=3.0)]
        self.assertEqual(sides(split, brief), [(None, None, 3.0), (0.81, 0.70, None)], "在预警窗口里存过一次的，拆成了几条")
        self.assertEqual(sides([PriceAlert("sh588170", low_price=0.65)], brief), [(None, 0.65, None), (0.81, None, None)], "自己设的价不动，没设的那一边用云端的")
        self.assertEqual(sides([PriceAlert("sh588170", high_price=0.75)], brief), [(0.75, None, None), (None, 0.70, None)])
        off = rules_now([PriceAlert("sh588170", enabled=False, high_price=0.831), PriceAlert("sh588170", low_price=0.766)], brief)
        self.assertEqual([(a.high_price, a.low_price) for a in off if a.enabled and (a.high_price or a.low_price)], [(None, 0.70)], "自己关掉的那一边，换了新数也还是关着")
        self.assertEqual(sides([PriceAlert("sh588170", low_price=0.766)], {}), [(None, 0.766, None)], "只有一边一样，是自己设的")
        self.assertEqual(sides([PriceAlert("sh600036", high_price=0.831, low_price=0.766)], {"box_low": 0.768, "box_high": 0.831}), [(0.831, 0.766, None)], "别的股票不管；老服务器给的也是写死的，不用")
        self.assertEqual((old.high_price, old.low_price), (0.831, 0.766), "存着的记录不改，不然会当成改动同步出去")

    def test_only_prices_set_by_hand_are_announced(self) -> None:
        """云端算的箱体碰到边不叫，云端自己也不叫；主标的自己设的价，连着云端时由云端来说。"""
        mine = [PriceAlert("sh588170", high_price=0.75), PriceAlert("sh588170", pct_limit=3.0), PriceAlert("sh600036", low_price=39.0), PriceAlert("sh600036", enabled=False, high_price=1.0)]
        quotes = {c: Quote(c, c[2:], c, p, p, p, 0.0, chg, date="2026-12-28") for c, p, chg in (("sh588170", 0.84, 4.0), ("sh600036", 38.0, 0.0))}

        def told(alerts: list, cloud_code: str = "") -> list:
            return [body.split(" (")[0] for _, body in AlertEngine().evaluate(quotes, rules_aloud(alerts, cloud_code), today="2026-12-28")]

        self.assertEqual(told([PriceAlert("sh588170", high_price=0.831, low_price=0.766)]), [], "写死的旧箱体")
        alone, cloud = told(mine), told(mine, "sh588170")
        self.assertEqual([len(alone), len(cloud)], [3, 2], (alone, cloud))
        self.assertTrue(any("涨破目标价 0.75" in t for t in alone) and not any("涨破目标价" in t for t in cloud), (alone, cloud))
        self.assertTrue(any("39" in t for t in cloud), "别的股票照旧由这里提醒")

    def test_format_orb_money(self) -> None:
        self.assertEqual(format_orb_money(-32.8), "-33")
        self.assertEqual(format_orb_money(73.0), "+73")
        self.assertEqual(format_orb_money(4560.0), "+4.6k")
        self.assertEqual(format_orb_money(18560.0), "+1.9w")
        self.assertEqual(format_orb_index(3482.93), "3483")

    def test_parse_hotkey(self) -> None:
        mods, vk = parse_hotkey("Alt+Q")
        self.assertEqual(vk, ord("Q"))
        self.assertTrue(mods > 0)

        _, f9_vk = parse_hotkey("F9")
        self.assertEqual(f9_vk, 0x78)

        with self.assertRaises(ValueError):
            parse_hotkey("Q")  # 普通字母缺少修饰键应拦截

    def test_move_watcher(self) -> None:
        def mk(code: str, price: float, prev: float, up: float = 0.0, down: float = 0.0) -> Quote:
            q = Quote(code, code[2:], "测试", price, prev, prev, price - prev, (price / prev - 1) * 100, 2, "10:00:00")
            q.limit_up, q.limit_down = up, down
            return q

        w = MoveWatcher()
        names = lambda c: "测试股"  # noqa: E731
        code = "sh600000"
        # 头一分钟只攒数据
        self.assertEqual(w.check({code: mk(code, 10.0, 10.0)}, [code], names, now=0, today="2026-12-01"), [])
        self.assertEqual(w.check({code: mk(code, 10.05, 10.0)}, [code], names, now=30, today="2026-12-01"), [])
        # 3 分钟内从 10.00 涨到 10.25：2.5 个点，提醒一次
        fired = w.check({code: mk(code, 10.25, 10.0)}, [code], names, now=180, today="2026-12-01")
        self.assertEqual(len(fired), 1)
        self.assertIn("急涨 2.5%", fired[0][1])
        # 冷却期内不再提醒
        self.assertEqual(w.check({code: mk(code, 10.6, 10.0)}, [code], names, now=240, today="2026-12-01"), [])
        # 小幅波动不提醒
        etf = "sh510300"
        w.check({etf: mk(etf, 4.000, 4.0)}, [etf], names, now=0, today="2026-12-01")
        self.assertEqual(w.check({etf: mk(etf, 4.030, 4.0)}, [etf], names, now=120, today="2026-12-01"), [])
        # 基金 1 个点就算
        self.assertEqual(len(w.check({etf: mk(etf, 4.045, 4.0)}, [etf], names, now=150, today="2026-12-01")), 1)
        # 涨停每天一次
        lim = "sz000001"
        q = mk(lim, 11.0, 10.0, up=11.0, down=9.0)
        self.assertEqual(len(w.check({lim: q}, [lim], names, now=0, today="2026-12-01")), 1)
        self.assertEqual(w.check({lim: q}, [lim], names, now=10, today="2026-12-01"), [])
        self.assertEqual(len(w.check({lim: q}, [lim], names, now=0, today="2026-12-02")), 1)

    def test_parse_search_payload(self) -> None:
        # 腾讯搜索接口的返回格式：中文是 \uXXXX 转义，条目用 ^ 分开
        raw = (
            'v_hint="sh~601318~\\u4e2d\\u56fd\\u5e73\\u5b89~zgpa~GP-A'
            "^hk~02318~\\u4e2d\\u56fd\\u5e73\\u5b89~zgpa~GP"
            "^us~pngay.ps~\\u4e2d\\u56fd\\u5e73\\u5b89~zgpa~GP"
            "^sh~688981~\\u4e2d\\u82af\\u56fd\\u9645~zxgj~GP-A-KCB"
            "^sh~510300~\\u6caa\\u6df1300ETF~hs300etf~ETF"
            "^sh~000300~\\u6caa\\u6df1300~hs300~ZS"
            "^jj~000127~\\u67d0\\u57fa\\u91d1~mjj~KJ"
            '^sh~601318~\\u4e2d\\u56fd\\u5e73\\u5b89~zgpa~GP-A";'
        )
        hits = parse_search_payload(raw)
        self.assertEqual([(h.code, h.name, h.kind) for h in hits],
                         [("sh601318", "中国平安", ""), ("sh688981", "中芯国际", "科创板"), ("sh510300", "沪深300ETF", "ETF")])
        self.assertEqual(hits[0].pinyin, "zgpa")
        self.assertEqual(parse_search_payload('v_hint="N";'), [])
        self.assertEqual(parse_search_payload(""), [])
        # 已经是中文的也认
        self.assertEqual(parse_search_payload('v_hint="sz~000001~平安银行~payh~GP-A"')[0].name, "平安银行")

    def test_intraday_minute_volume_diff(self) -> None:
        payload = {
            "data": {
                "sh588170": {
                    "data": {
                        "date": "20261203",
                        "data": [
                            "0930 0.800 10000 800000.0",
                            "0931 0.805 25000 2007500.0",
                            "0932 0.802 31000 2488700.0",
                        ],
                    },
                    "qt": {"sh588170": ["1", "科创半导体ETF", "588170", "0.802", "0.801"]},
                }
            }
        }
        parsed = parse_intraday_payload("sh588170", payload)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertAlmostEqual(parsed.points[0].volume, 10000.0)
        self.assertAlmostEqual(parsed.points[0].amount, 800000.0)
        self.assertAlmostEqual(parsed.points[1].volume, 15000.0)
        self.assertAlmostEqual(parsed.points[1].amount, 1207500.0)
        self.assertAlmostEqual(parsed.points[2].volume, 6000.0)
        self.assertAlmostEqual(parsed.points[2].amount, 481200.0)
        self.assertAlmostEqual(parsed.points[2].cum_amount, 2488700.0)

    def test_market_volume_baseline_and_snapshot(self) -> None:
        self.assertEqual(hhmm_to_slot("0930"), 0)
        self.assertEqual(hhmm_to_slot("11:10:36"), 100)
        self.assertEqual(hhmm_to_slot("11:45"), 120)
        self.assertEqual(hhmm_to_slot("15:00:02"), 241)

        sh_payload = {
            "data": {
                "sh000001": {
                    "data": [
                        {"date": "20261203", "data": ["0930 3657 10 6000000000", "1110 3668 100 430000000000"]},
                        {"date": "20261202", "data": ["0930 3655 10 7000000000", "1110 3660 100 450000000000", "1500 3667 200 840000000000"]},
                    ]
                }
            }
        }
        sz_payload = {
            "data": {
                "sz399001": {
                    "data": [
                        {"date": "20261203", "data": ["0930 11010 10 10000000000", "1110 11098 100 540000000000"]},
                        {"date": "20261202", "data": ["0930 11046 10 9000000000", "1110 11050 100 550000000000", "1500 11062 200 960000000000"]},
                    ]
                }
            }
        }
        baseline = merge_market_volume_baselines(
            parse_five_day_volume_payload("sh000001", sh_payload),
            parse_five_day_volume_payload("sz399001", sz_payload),
        )
        self.assertEqual(len(baseline.days), 2)
        sh_q = Quote("sh000001", "000001", "上证指数", 3668.0, 3667.0, 3657.0, 1.0, 0.03, 2, "11:10:36", amount=4.3e11, date="2026-12-03")
        sz_q = Quote("sz399001", "399001", "深证成指", 11098.0, 11062.0, 11010.0, 36.0, 0.33, 2, "11:10:33", amount=5.4e11, date="2026-12-03")
        hs300_q = Quote("sh000300", "000300", "沪深300", 4000.0, 3992.0, 3995.0, 8.0, 0.20, 2, "11:10:36")
        csi1000_q = Quote("sh000852", "000852", "中证1000", 6000.0, 5946.0, 5950.0, 54.0, 0.90, 2, "11:10:36")

        snap = compute_market_volume_snapshot(sh_q, sz_q, baseline, hs300_q, csi1000_q)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertAlmostEqual(snap.total_amount, 9.7e11)
        self.assertAlmostEqual(snap.prev_same_amount, 1.0e12)
        self.assertAlmostEqual(snap.delta_amount or 0.0, -3.0e10)
        self.assertAlmostEqual(snap.delta_pct or 0.0, -3.0, places=2)
        self.assertAlmostEqual(snap.est_full_amount or 0.0, 1.8e12 * 0.97)
        self.assertAlmostEqual(snap.style_diff or 0.0, 0.70, places=2)
        self.assertFalse(snap.is_closed)

        # 收盘后不再给预估
        sh_q.updated_at = "15:00:05"
        snap_closed = compute_market_volume_snapshot(sh_q, sz_q, baseline)
        assert snap_closed is not None
        self.assertTrue(snap_closed.is_closed)
        self.assertIsNone(snap_closed.est_full_amount)

    def test_moving_averages_and_volume_formatters(self) -> None:
        bars = [KBar(date=f"2026-11-{i + 1:02d}", open=10.0, close=float(i + 1), high=12.0, low=9.0, volume=1000.0) for i in range(20)]
        # 今日未收盘新日追加：closes[-5:] = [17, 18, 19, 20, 26] -> mean = 20.0
        mas = compute_moving_averages(bars, (5, 13, 20), live_price=26.0, live_date="2026-12-03")
        self.assertAlmostEqual(mas[5] or 0.0, 20.0)
        self.assertIsNotNone(mas[13])
        self.assertIsNotNone(mas[20])
        self.assertEqual(fmt.amount_cn(1.82e12), "1.82万亿")
        self.assertEqual(fmt.amount_cn(9.65e11), "9650亿")
        self.assertEqual(fmt.signed_amount_cn(-4.47e10), "-447亿")
        self.assertEqual(fmt.volume_hands_cn(425000.0), "42.5万手")

    def test_market_volume_trend_normalized(self) -> None:
        # 构造贴近 A 股早盘衰减特征的昨日累计曲线：前 5 分钟每分钟 200 亿，随后渐降至 80 亿/分、50 亿/分
        prev_slots = {0: 2e10}
        for s in range(1, 35):
            step = 2.0e10 if s <= 5 else (1.0e10 if s <= 15 else 5.0e9)
            prev_slots[s] = prev_slots[s - 1] + step
        prev_curve = DayVolumeCurve(date="2026-12-14", slot_amounts=prev_slots, full_amount=2.0e12)

        # 1) 早盘等比整体缩量 35%（相对昨日无拐点变化）：绝不能因早盘天然衰减而误报 ↘放转缩
        even_shrink = {s: v * 0.65 for s, v in prev_slots.items() if s <= 20}
        k1, l1, r1 = compute_market_volume_trend(even_shrink, prev_curve, 20)
        self.assertEqual(k1, "")
        self.assertEqual(l1, "")
        self.assertAlmostEqual(r1 or 0.0, 1.0, places=2)

        # 2) 前 15 分钟明显缩量（0.65x 昨日） -> 近 5 分钟资金回流放量（1.10x 昨日）=> ↗缩转放
        expand_slots = {s: prev_slots[s] * 0.65 for s in range(0, 16)}
        for s in range(16, 21):
            delta = prev_slots[s] - prev_slots[s - 1]
            expand_slots[s] = expand_slots[s - 1] + delta * 1.15
        k2, l2, r2 = compute_market_volume_trend(expand_slots, prev_curve, 20)
        self.assertEqual(k2, "expand")
        self.assertEqual(l2, "↗缩转放")
        self.assertGreater(r2 or 0.0, 1.5)

        # 3) 前 15 分钟放量（1.25x 昨日） -> 近 5 分钟突发失速（0.70x 昨日）=> ↘放转缩
        shrink_slots = {s: prev_slots[s] * 1.25 for s in range(0, 26)}
        for s in range(26, 31):
            delta = prev_slots[s] - prev_slots[s - 1]
            shrink_slots[s] = shrink_slots[s - 1] + delta * 0.70
        k3, l3, r3 = compute_market_volume_trend(shrink_slots, prev_curve, 30)
        self.assertEqual(k3, "shrink")
        self.assertEqual(l3, "↘放转缩")
        self.assertLess(r3 or 1.0, 0.7)

        # 4) 透过 compute_market_volume_snapshot + baseline.today_curve_for 自动识别 & 收盘清空
        today_curve = DayVolumeCurve(date="2026-12-15", slot_amounts=expand_slots, full_amount=expand_slots[20])
        baseline = MarketVolumeBaseline(days=[today_curve, prev_curve])
        sh_q = Quote("sh000001", "000001", "上证", 3650.0, 3650.0, 3650.0, 0.0, 0.0, 2, "09:50:10", amount=expand_slots[20] * 0.45, date="2026-12-15")
        sz_q = Quote("sz399001", "399001", "深证", 11000.0, 11000.0, 11000.0, 0.0, 0.0, 2, "09:50:10", amount=expand_slots[20] * 0.55, date="2026-12-15")
        snap = compute_market_volume_snapshot(sh_q, sz_q, baseline)
        assert snap is not None
        self.assertEqual(snap.vol_trend, "expand")
        self.assertEqual(snap.vol_trend_label, "↗缩转放")

        sh_q.updated_at = "15:00:05"
        snap_closed = compute_market_volume_snapshot(sh_q, sz_q, baseline)
        assert snap_closed is not None
        self.assertEqual(snap_closed.vol_trend, "")

        # 5) 无昨日曲线时在 slot >= 35 的降级路径也能工作
        flat_then_boom = {15: 1e11}
        for s in range(16, 36):
            flat_then_boom[s] = flat_then_boom[s - 1] + (5e9 if s <= 30 else 1.2e10)
        k5, l5, _ = compute_market_volume_trend(flat_then_boom, None, 35)
        self.assertEqual((k5, l5), ("expand", "↗缩转放"))

    def test_stock_volume_trend(self) -> None:
        def make_data(bars):
            pts = []
            # 注入 09:30–09:34 开盘高脉冲，验证会被自动跳过而不误报
            for m in range(5):
                pts.append(IntradayPoint(time_str=f"09:{30 + m:02d}", price=0.800, amount=9_000_000.0))
            for idx, (price, amt) in enumerate(bars):
                total_min = 9 * 60 + 35 + idx
                hh, mm = divmod(total_min, 60)
                pts.append(IntradayPoint(time_str=f"{hh:02d}:{mm:02d}", price=price, amount=amt))
            return IntradayData(code="sh588170", name="科创半导体ETF", date="2026-12-15", prev_close=0.800, points=pts, precision=3)

        # 1) 不足 15 根有效分钟线 -> 空
        self.assertEqual(compute_stock_volume_trend(make_data([(0.800, 1_000_000.0)] * 10)).kind, "")

        # 2) 平稳运行 + 跳过早盘脉冲 -> 无拐点
        self.assertEqual(compute_stock_volume_trend(make_data([(0.800, 1_000_000.0)] * 20)).kind, "")

        # 3) 近 5 分钟放量上涨 >= 0.3% -> ↗放量拉
        up_bars = [(0.800, 1_000_000.0)] * 15 + [(0.801, 2_000_000.0), (0.802, 2_200_000.0), (0.803, 2_300_000.0), (0.804, 2_100_000.0), (0.805, 2_400_000.0)]
        tr_up = compute_stock_volume_trend(make_data(up_bars))
        self.assertEqual((tr_up.kind, tr_up.label, tr_up.stealth_label), ("expand_up", "↗放量拉", "+V↑"))

        # 4) 近 5 分钟放量下跌 <= -0.3% -> ↘放量砸
        dn_bars = [(0.800, 1_000_000.0)] * 15 + [(0.799, 2_000_000.0), (0.798, 2_200_000.0), (0.797, 2_400_000.0), (0.796, 2_100_000.0), (0.795, 2_300_000.0)]
        tr_dn = compute_stock_volume_trend(make_data(dn_bars))
        self.assertEqual((tr_dn.kind, tr_dn.label, tr_dn.stealth_label), ("expand_down", "↘放量砸", "+V↓"))

        # 5) 单根突发大单（仅 1 根放量）不应误报
        spike_bars = [(0.800, 1_000_000.0)] * 19 + [(0.801, 6_000_000.0)]
        self.assertEqual(compute_stock_volume_trend(make_data(spike_bars)).kind, "")

        # 6) 放量转极度缩量 -> ↘放转缩
        sh_bars = [(0.800, 2_000_000.0)] * 15 + [(0.800, 600_000.0)] * 5
        tr_sh = compute_stock_volume_trend(make_data(sh_bars))
        self.assertEqual((tr_sh.kind, tr_sh.label, tr_sh.stealth_label), ("shrink", "↘放转缩", "-V"))

        # 7) 最后 1 根“刚切分钟只走了几秒”的极小柱不误报 ↘放转缩
        half_bars = [(0.800, 1_000_000.0)] * 19 + [(0.800, 50_000.0)]
        self.assertEqual(compute_stock_volume_trend(make_data(half_bars)).kind, "")

    def test_volume_inflection_watcher(self) -> None:
        watcher = VolumeInflectionWatcher()
        q = Quote("sh588170", "588170", "科创半导体ETF", 0.805, 0.800, 0.800, 0.005, 0.63, 3, "10:15:00")

        # 首次看到状态只记录不刷屏
        mv_expand = MarketVolumeSnapshot(total_amount=5.2e11, vol_trend="expand", vol_trend_label="↗缩转放", vol_trend_ratio=1.52)
        self.assertEqual(watcher.check_market(mv_expand, now=0.0), [])

        # 状态切换为放转缩 -> 触发一次
        mv_shrink = MarketVolumeSnapshot(total_amount=5.5e11, vol_trend="shrink", vol_trend_label="↘放转缩", vol_trend_ratio=0.62)
        fired = watcher.check_market(mv_shrink, now=60.0)
        self.assertEqual(len(fired), 1)
        self.assertIn("↘放转缩", fired[0][1])

        # 冷却期内切回又切回 shrink 不重复触发
        watcher.check_market(MarketVolumeSnapshot(total_amount=5.6e11), now=120.0)
        self.assertEqual(watcher.check_market(mv_shrink, now=180.0), [])

        # 30 分钟冷却期过后再次从平量切入 shrink 可触发（stealth=True）
        watcher.check_market(MarketVolumeSnapshot(total_amount=5.7e11), now=1950.0)
        fired_stealth = watcher.check_market(mv_shrink, stealth=True, now=2000.0)
        self.assertEqual(len(fired_stealth), 1)
        self.assertIn("VOL -V", fired_stealth[0][1])

        # 个股/ETF 量能拐点状态切换提醒
        self.assertEqual(watcher.check_stock("sh588170", VolumeTrend(), q, "半导体ETF", now=0.0), [])
        fired_stk = watcher.check_stock(
            "sh588170",
            VolumeTrend("expand_up", "↗放量拉", "+V↑", 2.1, 0.45),
            q,
            "半导体ETF",
            now=60.0,
        )
        self.assertEqual(len(fired_stk), 1)
        self.assertIn("↗放量拉", fired_stk[0][1])
        # expand_up -> expand 同向不重复轰炸
        self.assertEqual(
            watcher.check_stock(
                "sh588170",
                VolumeTrend("expand", "↗缩转放", "+V", 1.9, 0.10),
                q,
                "半导体ETF",
                now=120.0,
            ),
            [],
        )

    def test_ma55_snapshot_and_watcher(self) -> None:
        payload = {
            "data": {
                "sh588170": {
                    "m15": [
                        ["202612151045", "0.800", "0.805", "0.806", "0.799", "1000.0", {}, "0.8"],
                        ["202612151100", "0.805", "0.812", "0.814", "0.804", "1500.0", {}, "1.2"],
                    ]
                }
            }
        }
        parsed = parse_mkline_payload("sh588170", "m15", payload)
        self.assertEqual(len(parsed), 2)
        self.assertAlmostEqual(parsed[1].close, 0.812)

        def mk_bars(prev_close: float, cur_close: float, cur_low: float, cur_vol: float, ts: str = "202612151100") -> list[MinBar]:
            # 54 根基准 0.800 + 第 55 根 prev_close + 第 56 根 cur_close（前 5 根均量 = 1000）
            bars = [MinBar(f"20261214{10 + (i % 4):02d}00", 0.800, 0.800, 0.801, 0.799, 1000.0) for i in range(54)]
            bars.append(MinBar("202612151045", prev_close, prev_close, prev_close + 0.001, prev_close - 0.001, 1000.0))
            bars.append(MinBar(ts, cur_close, cur_close, cur_close + 0.001, cur_low, cur_vol))
            return bars

        # 1) 放量突破 15m55
        s_up = compute_ma55_snapshot(mk_bars(0.799, 0.806, 0.799, 1500.0), "m15", now_bj=datetime(2026, 12, 15, 11, 0, tzinfo=BEIJING_TZ))
        assert s_up is not None
        self.assertEqual((s_up.signal, s_up.signal_label), ("breakout_up", "放量突破15m55"))

        # 2) 未走完 K 线时间归一化外推：10:50 时走了 5/15 分钟已成交 500 -> 外推为 1500 (1.50x)
        s_proj = compute_ma55_snapshot(
            mk_bars(0.799, 0.806, 0.799, 500.0, ts="202612151100"),
            "m15",
            now_bj=datetime(2026, 12, 15, 10, 50, tzinfo=BEIJING_TZ),
        )
        assert s_proj is not None
        self.assertAlmostEqual(s_proj.vol_ratio or 0.0, 1.50, places=2)
        self.assertEqual(s_proj.signal, "breakout_up")

        # 3) 刚换 K 线头 2 分钟（10:46），当前量未爆量 -> 降级沿用上一根已完成 K 线量比 (1.0x) 而非噪声放大
        s_early = compute_ma55_snapshot(
            mk_bars(0.799, 0.806, 0.799, 50.0, ts="202612151100"),
            "m15",
            now_bj=datetime(2026, 12, 15, 10, 46, tzinfo=BEIJING_TZ),
        )
        assert s_early is not None
        self.assertAlmostEqual(s_early.vol_ratio or 0.0, 1.00, places=2)
        self.assertEqual(s_early.signal, "")

        # 4) 缩量回踩 15m55 不破
        s_pb = compute_ma55_snapshot(mk_bars(0.810, 0.800, 0.799, 600.0), "m15", now_bj=datetime(2026, 12, 15, 11, 0, tzinfo=BEIJING_TZ))
        assert s_pb is not None
        self.assertEqual((s_pb.signal, s_pb.signal_label), ("pullback_hold", "缩量回踩15m55"))

        # 5) 冲 15m55 缩量滞涨
        s_st = compute_ma55_snapshot(mk_bars(0.795, 0.799, 0.795, 700.0), "m15", now_bj=datetime(2026, 12, 15, 11, 0, tzinfo=BEIJING_TZ))
        assert s_st is not None
        self.assertEqual((s_st.signal, s_st.signal_label), ("resist_stall", "冲15m55滞涨"))

        # 6) 放量跌破 60m55
        s_dn = compute_ma55_snapshot(mk_bars(0.805, 0.794, 0.794, 1600.0), "m60", now_bj=datetime(2026, 12, 15, 11, 30, tzinfo=BEIJING_TZ))
        assert s_dn is not None
        self.assertEqual((s_dn.signal, s_dn.signal_label), ("break_down", "放量跌破60m55"))

        # 7) Ma55Watcher 首次仅记录、状态切换触发、30 分钟防刷屏与 stealth 文案
        w = Ma55Watcher()
        self.assertEqual(w.check("sh588170", s_up, "半导体ETF", precision=3, now=0.0), [])
        fired_pb = w.check("sh588170", s_pb, "半导体ETF", precision=3, now=60.0)
        self.assertEqual(len(fired_pb), 1)
        self.assertIn("缩量回踩15m55", fired_pb[0][1])
        # 冷却期内切走再切回 pullback_hold 不重发
        w.check("sh588170", s_early, "半导体ETF", precision=3, now=120.0)
        self.assertEqual(w.check("sh588170", s_pb, "半导体ETF", precision=3, now=180.0), [])
        # 30 分钟后再次切入可触发（stealth 模式）
        w.check("sh588170", s_early, "半导体ETF", precision=3, now=1900.0)
        fired_st = w.check("sh588170", s_pb, "半导体ETF", precision=3, stealth=True, now=2000.0)
        self.assertEqual(len(fired_st), 1)
        self.assertIn("M15-55回踩", fired_st[0][1])


if __name__ == "__main__":
    unittest.main()
