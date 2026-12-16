"""账本、账户视图、数据中枢、旧数据迁移、便携数据目录的测试。全部用临时目录和假数据。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "desktop"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import paths
from app.account import build_view
from app.ledger import BUY, CASH_SET, DEPOSIT, DIVIDEND, OPEN, POS_SET, SELL, DailyBook, Entry, display_code, replay
from app.portfolio import get_today_str, load_config
from app.quote_service import Quote, parse_kline_payload
from app.store import Store


def q(code: str, price: float, prev: float, name: str = "测试", prec: int = 2) -> Quote:
    return Quote(code, code[2:], name, price, prev, prev, price - prev, (price / prev - 1) * 100, prec, "10:00:00")


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()


class TestLedgerAndStore(StoreCase):
    def test_cash_cost_and_total_assets(self) -> None:
        s = self.store
        self.assertFalse(s.state.ready)
        s.add_cash_entry(DEPOSIT, 100000, note="开局")
        self.assertTrue(s.state.ready)
        msg = s.trade("sh600036", "buy", 40.0, 1000, 5.0, name="招商银行", fee_auto=5.0)
        self.assertIn("1000", msg)
        self.assertAlmostEqual(s.state.cash, 100000 - 40005.0)
        h = s.find("sh600036")
        assert h is not None
        self.assertAlmostEqual(h.cost, 40.005, places=4)

        s.trade("sh600036", "sell", 42.0, 400, 10.0)
        h = s.find("sh600036")
        assert h is not None
        self.assertEqual(h.shares, 600)
        # 摊薄成本 = (40005 − (16800 − 10)) / 600
        self.assertAlmostEqual(h.cost, (40005 - 16790) / 600, places=4)
        self.assertAlmostEqual(s.state.cash, 100000 - 40005 + 16790)

        view = build_view(s.state, {"sh600036": q("sh600036", 43.0, 42.5)})
        self.assertTrue(view.ready and view.complete)
        self.assertAlmostEqual(view.total_assets, s.state.cash + 43.0 * 600)
        # 累计盈亏 = 总资产 − 本金 = 全部卖出所得 + 现在市值 − 全部买入成本
        self.assertAlmostEqual(view.total_pnl, 16790 + 25800 - 40005, places=2)
        self.assertAlmostEqual(view.position_ratio, 25800 / view.total_assets)
        self.assertAlmostEqual(view.weights["sh600036"], 25800 / view.total_assets)
        # 今天买的又卖了一部分：当日盈亏 = 市值 + 卖出所得 − 买入花费
        self.assertAlmostEqual(view.daily_pnl, 25800 + 16790 - 40005, places=2)
        # 本金是今天才转入的，没有“昨日总资产”可比，收益率退回按持仓口径算
        self.assertAlmostEqual(view.daily_pct, view.summary.total_daily_pnl_pct)

    def test_account_setup_and_reconcile(self) -> None:
        s = self.store
        s.set_position("sz300059", 1000, 18.0, name="东方财富")
        self.assertFalse(s.state.ready)
        s.set_account(principal=100000, cash=80000)
        self.assertTrue(s.state.ready)
        view = build_view(s.state, {"sz300059": q("sz300059", 19.0, 18.5)})
        self.assertAlmostEqual(view.total_assets, 99000)
        self.assertAlmostEqual(view.total_pnl, -1000)
        self.assertAlmostEqual(view.daily_pnl, 500)
        self.assertAlmostEqual(view.daily_pct, 500 / 98500 * 100)
        # 行情没到齐时不给总资产，免得显示一个错的数
        self.assertIsNone(build_view(s.state, {}).total_assets)

        s.trade("sz300059", "buy", 19.0, 100, 1.0)
        self.assertAlmostEqual(s.state.cash, 80000 - 1901)
        s.set_account(cash=78000.5)  # 按券商 App 对账
        self.assertAlmostEqual(s.state.cash, 78000.5)
        self.assertAlmostEqual(s.state.principal, 100000)

    def test_edit_fee_recalculates_everything(self) -> None:
        s = self.store
        s.add_cash_entry(DEPOSIT, 50000)
        s.trade("sh600036", "buy", 40.0, 500, 2.0, fee_auto=2.0)
        entry = s.last_entry()
        assert entry is not None
        self.assertFalse(entry.revised)
        s.update_entry(entry.id, fee=5.0)
        entry = s.ledger.get(entry.id)
        assert entry is not None
        self.assertTrue(entry.revised)
        self.assertAlmostEqual(s.find("sh600036").cost, 20005 / 500, places=4)
        self.assertAlmostEqual(s.state.cash, 50000 - 20005)
        # 改价格、改数量也一样
        s.update_entry(entry.id, price=40.1, shares=600)
        self.assertEqual(s.find("sh600036").shares, 600)
        self.assertAlmostEqual(s.state.cash, 50000 - 40.1 * 600 - 5)
        # 重新读盘，结果一致
        again = Store(self.dir)
        self.assertAlmostEqual(again.state.cash, s.state.cash)
        self.assertEqual(again.find("sh600036").shares, 600)

    def test_invalid_changes_are_rolled_back(self) -> None:
        s = self.store
        s.trade("sh600036", "buy", 40.0, 500, 0.0)
        buy = s.last_entry()
        s.trade("sh600036", "sell", 41.0, 500, 0.0)
        assert buy is not None
        with self.assertRaises(ValueError):
            s.delete_entry(buy.id)  # 删掉买入，后面的卖出就没股票可卖了
        with self.assertRaises(ValueError):
            s.update_entry(buy.id, shares=300)
        with self.assertRaises(ValueError):
            s.trade("sh600519", "sell", 1500, 100, 1.0)
        self.assertEqual(len(s.ledger.entries), 2)
        self.assertEqual(s.state.errors(), [])

    def test_preview_does_not_change_anything(self) -> None:
        s = self.store
        s.add_cash_entry(DEPOSIT, 30000)
        s.set_position("sh600900", 1000, 27.1, name="长江电力")
        n = len(s.ledger.entries)
        pv = s.preview_trade("sh600900", "buy", 28.46, 500, 1.36)
        self.assertEqual(len(s.ledger.entries), n)
        self.assertAlmostEqual(pv.cash_after, 30000 - 14231.36)
        self.assertEqual(pv.shares_after, 1500)
        self.assertAlmostEqual(pv.cost_after, (27100 + 14231.36) / 1500, places=4)
        sell = s.preview_trade("sh600900", "sell", 28.0, 1000, 15.0)
        self.assertAlmostEqual(sell.realized, 28000 - 15 - 27100)
        with self.assertRaises(ValueError):
            s.preview_trade("sh600900", "sell", 28.0, 1001, 0.0)

    def test_positions_dividend_undo_and_stats(self) -> None:
        s = self.store
        s.set_position("sh600900", 1000, 27.1)
        self.assertEqual(s.ledger.entries[-1].kind, OPEN)
        s.set_position("sh600900", 1200, 26.8)
        self.assertEqual(s.ledger.entries[-1].kind, POS_SET)
        self.assertEqual(s.find("sh600900").shares, 1200)
        s.add_cash_entry(DIVIDEND, 820, code="sh600900")
        self.assertAlmostEqual(s.state.stats["sh600900"].dividends, 820)
        self.assertAlmostEqual(s.state.cash, 820)
        undone = s.undo_last()
        assert undone is not None
        self.assertEqual(undone.kind, DIVIDEND)
        self.assertAlmostEqual(s.state.cash, 0)
        self.assertTrue(s.remove_position("sh600900"))
        self.assertIsNone(s.find("sh600900"))
        self.assertFalse(s.remove_position("sh600900"))

    def test_csv_mirror_and_export(self) -> None:
        s = self.store
        s.trade("sz000001", "buy", 12.3, 100, 0.5, name="平安银行")
        raw = s.journal_csv.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # Excel 认中文靠 BOM
        text = raw.decode("utf-8-sig")
        self.assertIn("000001.SZ", text)  # 带字母，Excel 不会吃掉前导零
        self.assertIn("买入", text)
        out = self.dir / "out.csv"
        self.assertEqual(s.export_ledger(out), 1)
        self.assertEqual(display_code("sh600036"), "600036.SH")

    def test_backup_roundtrip(self) -> None:
        s = self.store
        s.add_cash_entry(DEPOSIT, 50000)
        s.trade("sh600036", "buy", 40.0, 500, 2.0)
        s.add_watch("sh601899")
        bundle = self.dir / "backup.json"
        s.export_backup(bundle)
        s.trade("sh600036", "sell", 41.0, 500, 2.0)
        self.assertIsNone(s.find("sh600036"))
        msg = s.import_backup(bundle)
        self.assertIn("1 只持仓", msg)
        self.assertEqual(s.find("sh600036").shares, 500)
        self.assertEqual(s.config.watchlist, ["sh601899"])
        self.assertTrue((self.dir / "导入前自动备份.json").exists())
        bad = self.dir / "bad.json"
        bad.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            s.import_backup(bad)
        # 旧版导出的 portfolio.json 也能导入，持仓转成期初流水
        old = self.dir / "old.json"
        old.write_text(json.dumps({"holdings": [{"code": "sz300059", "cost": 18.0, "shares": 1000}], "settings": {}}), encoding="utf-8")
        s.import_backup(old)
        self.assertEqual([h.code for h in s.holdings], ["sz300059"])

    def test_watchlist_and_alias(self) -> None:
        s = self.store
        self.assertTrue(s.add_watch("sh601899"))
        self.assertFalse(s.add_watch("sh601899"))
        s.set_position("sh510300", 2000, 3.8)
        s.set_alias("sh510300", "300ETF")
        self.assertEqual(s.find("sh510300").alias, "300ETF")
        again = Store(self.dir)
        self.assertEqual(again.config.watchlist, ["sh601899"])
        self.assertEqual(again.name_of("sh510300"), "300ETF")
        s.remove_watch("sh601899")
        self.assertEqual(s.config.watchlist, [])


class TestReplayRules(unittest.TestCase):
    def test_cash_set_overrides_and_carry(self) -> None:
        today = "2026-11-26"
        entries = [
            Entry(kind=DEPOSIT, id="1", time="2026-11-20 09:00:00", amount=10000),
            Entry(kind=BUY, id="2", time="2026-11-21 10:00:00", code="sh600036", price=40, shares=100, fee=1),
            Entry(kind=CASH_SET, id="3", time="2026-11-22 09:00:00", amount=5990),
            Entry(kind=SELL, id="4", time=f"{today} 10:00:00", code="sh600036", price=41, shares=100, fee=1),
        ]
        st = replay(entries, today=today)
        self.assertAlmostEqual(st.effects["3"].cash_delta, 5990 - 5999)
        self.assertAlmostEqual(st.cash, 5990 + 4099)
        self.assertEqual(st.holdings, [])
        self.assertEqual(st.closed_today[0].prev_shares, 100)
        view = build_view(st, {"sh600036": q("sh600036", 41.5, 40.5)})
        self.assertAlmostEqual(view.daily_pnl, 4099 - 40.5 * 100)  # 卖出所得 − 昨收市值
        self.assertTrue(view.complete)

    def test_sort_is_by_time_then_insertion(self) -> None:
        entries = [
            Entry(kind=SELL, id="s", time="2026-11-21 10:00:00", code="sh600036", price=41, shares=100),
            Entry(kind=BUY, id="b", time="2026-11-20 10:00:00", code="sh600036", price=40, shares=100),
        ]
        st = replay(entries, today="2026-11-26")
        self.assertEqual(st.errors(), [])
        self.assertEqual(st.holdings, [])


class TestMigration(unittest.TestCase):
    def test_v3_portfolio_becomes_opening_entries(self) -> None:
        today = get_today_str()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "portfolio.json").write_text(
                json.dumps(
                    {
                        "holdings": [
                            {"code": "sh600036", "cost": 43.734, "shares": 500, "alias": "招行"},
                            {
                                "code": "sz300059",
                                "cost": 18.4447,
                                "shares": 1100,
                                "trade_date": today,
                                "today_buy_shares": 100,
                                "today_buy_amount": 1830.5,
                                "today_sell_shares": 100,
                                "today_sell_amount": 1860.6,
                            },
                            {"code": "sh605117", "cost": 76.258, "shares": 200, "buy_date": today},
                        ],
                        "settings": {"theme": "light", "opacity": 0.94, "today_closed_pnl": 109.19, "today_closed_pnl_date": today, "boss_key": "Alt+Q"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (d / "操作明细.csv").write_text("旧版明细", encoding="utf-8")

            s = Store(d)
            self.assertEqual([h.code for h in s.holdings], ["sh600036", "sz300059", "sh605117"])
            self.assertEqual(s.find("sh600036").alias, "招行")
            self.assertEqual(s.config.settings.theme, "light")
            self.assertEqual(s.config.settings.opacity, 1.0)
            self.assertEqual(s.config.schema, 4)
            self.assertFalse(s.state.ready)
            self.assertTrue((d / "portfolio.v3.bak.json").exists())
            self.assertTrue((d / "操作明细.v3.csv").exists())
            self.assertTrue((d / "ledger.json").exists())
            self.assertNotIn("holdings", json.loads((d / "portfolio.json").read_text(encoding="utf-8")))

            quotes = {"sh600036": q("sh600036", 44.0, 43.5), "sz300059": q("sz300059", 18.6, 18.4), "sh605117": q("sh605117", 77.0, 76.0)}
            view = build_view(s.state, quotes)
            expect = (
                (44.0 - 43.5) * 500  # 老仓按昨收
                + (18.6 * 1100 - 18.4 * 1100 - 1830.5 + 1860.6)  # 今天做过 T，沿用旧版记的流水
                + (77.0 - 76.258) * 200  # 今天新买的按成本
                + 109.19  # 今天已清仓的盈亏
            )
            self.assertAlmostEqual(view.daily_pnl, expect, places=2)

            # 第二次启动不再迁移
            n = len(s.ledger.entries)
            self.assertEqual(len(Store(d).ledger.entries), n)

    def test_v3_journal_rows_become_real_trades(self) -> None:
        """旧版明细里的买入 / 清仓补成真正的流水，持仓和成本跟迁移出来的一模一样。"""
        today = get_today_str()
        cost_after = round((27.10 * 1000 + 14230 + 1.36) / 1500, 4)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "portfolio.json").write_text(
                json.dumps(
                    {
                        "holdings": [
                            {"code": "sh600900", "cost": cost_after, "shares": 1500, "trade_date": today,
                             "today_buy_shares": 500, "today_buy_amount": 14231.36},
                            {"code": "sz300750", "cost": 251.3, "shares": 100},
                        ],
                        "settings": {"today_closed_pnl": -117.0, "today_closed_pnl_date": today},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            header = "时间,操作,代码,名称,成交价,股数,成交金额,费用,资金变动,已实现盈亏,操作后股数,操作后成本,备注\n"
            rows = (
                f"{today} 09:35:12,买入,600900.SH,长江电力,28.46,500,14230.00,1.36,-14231.36,,1500,{cost_after},\n"
                f"{today} 09:39:50,清仓,601318.SH,中国平安,52.18,300,15654.00,9.33,15644.67,-561.33,0,0,\n"
            )
            (d / "操作明细.csv").write_text(header + rows, encoding="utf-8-sig")

            s = Store(d)
            kinds = sorted(e.kind for e in s.ledger.entries)
            self.assertEqual(kinds, sorted([OPEN, OPEN, BUY, OPEN, SELL]))  # 两条补的期初 + 原来的宁德期初 + 买 + 卖
            self.assertEqual([(h.code, h.shares, h.cost) for h in s.holdings], [("sh600900", 1500, cost_after), ("sz300750", 100, 251.3)])
            sell = next(e for e in s.ledger.entries if e.kind == SELL)
            self.assertAlmostEqual(s.state.effects[sell.id].realized, -561.33, places=2)
            self.assertEqual([c.code for c in s.state.closed_today], ["sh601318"])
            self.assertTrue((d / "操作明细.v3.已导入.csv").exists())
            self.assertFalse((d / "操作明细.v3.csv").exists())

            # 当日盈亏：长江电力按“昨收 × 1000 + 今天买的 500 按成交额”算，平安按卖出额 − 昨收
            quotes = {"sh600900": q("sh600900", 28.50, 28.22), "sz300750": q("sz300750", 260.0, 255.0), "sh601318": q("sh601318", 52.3, 52.57)}
            view = build_view(s.state, quotes)
            expect = (28.50 * 1500 - 28.22 * 1000 - 14231.36) + (260.0 - 255.0) * 100 + (15644.67 - 52.57 * 300)
            self.assertAlmostEqual(view.daily_pnl, expect, places=2)

            # 再启动一次不会重复补
            self.assertEqual(len(Store(d).ledger.entries), 5)


class TestDailyBook(unittest.TestCase):
    def test_record_and_month(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "daily.json"
            book = DailyBook(path)
            book.record("2026-11-25", daily_pnl=512.004, total_assets=None, market_value=78000)
            book.record("2026-11-26", daily_pnl=-33.3, total_assets=103000.5, market_value=78900, cash=24100.5, principal=100000)
            book.save()
            again = DailyBook(path)
            m = again.month(2026, 11)
            self.assertEqual(sorted(m), [25, 26])
            self.assertEqual(m[25], {"daily_pnl": 512.0, "market_value": 78000.0})
            self.assertEqual(again.export_csv(Path(tmp) / "d.csv"), 2)


class TestKline(unittest.TestCase):
    def test_parse_kline_payload(self) -> None:
        payload = {"code": 0, "data": {"sh600519": {"qfqday": [["2026-11-25", "1470.00", "1474.84", "1480.00", "1466.00", "20000"], ["2026-11-26", "1470.00", "1465.19", "1470.00", "1456.00", "18659"], ["bad"]]}}}
        bars = parse_kline_payload("600519", payload)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[-1].date, "2026-11-26")
        self.assertAlmostEqual(bars[-1].close, 1465.19)
        self.assertEqual(parse_kline_payload("600519", {"data": {}}), [])
        idx = parse_kline_payload("sh000001", {"data": {"sh000001": {"day": [["2026-11-26", "3490.14", "3475.46", "3497.81", "3469.65", "1"]]}}})
        self.assertAlmostEqual(idx[0].high, 3497.81)


class TestPortablePaths(unittest.TestCase):
    def test_portable_dir_and_legacy_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe_dir = root / "app"
            appdata = root / "appdata"
            (appdata / "StockFloater").mkdir(parents=True)
            legacy = appdata / "StockFloater" / "portfolio.json"
            legacy.write_text(json.dumps({"holdings": [{"code": "sh600036", "cost": 40, "shares": 100}]}), encoding="utf-8")

            env = {k: v for k, v in os.environ.items() if k != paths.ENV_OVERRIDE}
            env["APPDATA"] = str(appdata)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(paths, "app_dir", return_value=exe_dir), mock.patch.object(paths, "_cached_dir", None):
                d = paths.data_dir()
                self.assertEqual(d, exe_dir / paths.DATA_DIR_NAME)
                self.assertTrue(paths.is_portable())
                migrated = d / paths.CONFIG_NAME
                self.assertTrue(migrated.exists())
                self.assertTrue(legacy.exists())  # 旧文件保留
                self.assertEqual(load_config(migrated).holdings[0].code, "sh600036")


if __name__ == "__main__":
    unittest.main()
