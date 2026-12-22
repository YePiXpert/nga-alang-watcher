"""关键价位表、仓位对照与 AI 文本分块（网页与桌面共用的视图模型）测试。"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from core import ai_text, market_view, strategy


def _snapshot() -> dict:
    return {
        "symbol": {"code": "sh588170", "price": 0.754},
        "technicals": {
            "ma5": 0.7946, "ma13": 0.8108, "ma20": 0.7796, "ma60": 0.768, "ma144": 0.9084,
            "boll_upper": 0.8921, "boll_mid": 0.7796, "boll_lower": 0.6672, "low_13d": 0.753,
        },
        "ma55": {"symbol": {"m15": {"ma20": 0.7844, "ma55": 0.7972, "ma233": 0.8055}, "m60": {"ma55": 0.8041}}},
        "swing_protection": {
            "f382": 0.8578, "f500": 0.803, "f618": 0.7482, "f786": 0.6703,
            "low_13d": 0.753, "stop_13d_price": 0.7304, "day_channel_stop": 0.9099, "week_channel_stop": 0.8911,
        },
        "position": {
            "shares": 20000, "cost_price": 0.8105, "pos_pct": 99.9,
            "total_market_value": 15080.0, "total_assets": 15100.0,
        },
        "targets": {"box_low": 0.766, "box_high": 0.831, "stop_loss": 0.753},
        "regime": {"effective_state": "RISK"},
    }


class TestKeyLevels(unittest.TestCase):
    def test_levels_are_sorted_merged_and_measured_from_price(self) -> None:
        res = market_view.build_key_levels(_snapshot())
        prices = [lv["price"] for lv in res["levels"]]
        self.assertEqual(prices, sorted(prices, reverse=True))
        self.assertEqual(len(prices), len(set(prices)), "同价必须合并成一档")

        by_text = {lv["text"]: lv for lv in res["levels"]}
        stop = by_text["0.753"]
        self.assertEqual(stop["labels"], ["止损价", "13 日低点"])
        self.assertEqual(stop["kind"], "stop")
        self.assertAlmostEqual(stop["dist_pct"], -0.13, places=2)
        self.assertTrue(stop["near"])
        self.assertEqual(by_text["0.780"]["labels"], ["MA20", "BOLL 中轨"])
        self.assertGreater(by_text["0.766"]["dist_pct"], 0)
        # 成本 0.8105 与 MA13 0.8108 按报价精度同为 0.811
        self.assertEqual(by_text["0.811"]["labels"], ["成本价", "MA13"])
        self.assertEqual(by_text["0.811"]["kind"], "cost")

    def test_default_view_keeps_nearest_and_all_personal_lines(self) -> None:
        res = market_view.build_key_levels(_snapshot())
        shown = [lv for lv in res["levels"] if lv["primary"]]
        above = [lv for lv in shown if lv["price"] > 0.754]
        below = [lv for lv in shown if lv["price"] <= 0.754]
        self.assertGreaterEqual(len(above), market_view.DEFAULT_SPAN)
        self.assertEqual(len(below), market_view.DEFAULT_SPAN)
        for label in ("止损价", "成本价", "箱体上沿", "箱体下沿", "13 日破位止损"):
            self.assertTrue(any(label in lv["labels"] for lv in shown), msg=label)
        self.assertLess(len(shown), len(res["levels"]))

    def test_precision_and_exact_cost(self) -> None:
        snap = _snapshot()
        snap["technicals"] = {}
        levels = market_view.build_key_levels(snap)["levels"]
        self.assertIn("0.8105", [lv["text"] for lv in levels], "成本单独成档时保留四位小数")

        stock = {
            "symbol": {"code": "sz300001", "price": 50.0},
            "position": {"shares": 100, "cost_price": 48.1234},
            "technicals": {"ma5": 49.456},
        }
        res = market_view.build_key_levels(stock)
        self.assertEqual(res["digits"], 2)
        self.assertIn("49.46", [lv["text"] for lv in res["levels"]])

    def test_reprice_moves_the_table_to_a_fresher_price(self) -> None:
        table = market_view.build_key_levels(_snapshot())
        moved = market_view.reprice_levels(table, 0.752)
        self.assertEqual(moved["price"], 0.752)
        stop = next(lv for lv in moved["levels"] if lv["text"] == "0.753")
        self.assertTrue(stop["broken"], "现价跌到止损下方后必须标为跌破")
        self.assertAlmostEqual(stop["dist_pct"], 0.13, places=2)
        before = next(lv for lv in table["levels"] if lv["text"] == "0.753")
        self.assertFalse(before["broken"], "原表不能被改动")
        same = _snapshot()
        same["symbol"]["price"] = 0.752
        self.assertEqual(moved["levels"], market_view.build_key_levels(same)["levels"], "与服务器直接按新价计算的结果一致")
        self.assertEqual(market_view.reprice_levels(table, 0), table)
        self.assertEqual(market_view.reprice_levels(None, 0.7), {})

    def test_missing_or_broken_input_never_raises(self) -> None:
        for bad in (None, [], "x", {}, {"symbol": None}, {"symbol": {"price": "abc"}}, {"symbol": {"price": float("nan")}}):
            self.assertEqual(market_view.build_key_levels(bad)["levels"], [])
        snap = _snapshot()
        snap["technicals"] = {"ma5": None, "ma10": "n/a", "ma20": float("inf"), "ma60": -1, "ma144": 0}
        snap["ma55"] = None
        snap["swing_protection"] = []
        snap["position"] = {"shares": 0, "cost_price": 0.8}
        labels = [x for lv in market_view.build_key_levels(snap)["levels"] for x in lv["labels"]]
        self.assertEqual(sorted(labels), sorted(["止损价", "箱体下沿", "箱体上沿"]), "空仓不显示成本价")


class TestLevelAlert(unittest.TestCase):
    def _alert(self, price: float, **over: object) -> dict | None:
        snap = _snapshot()
        snap["symbol"]["price"] = price
        for key, value in over.items():
            snap[key] = value
        return market_view.build_level_alert(snap)

    def test_stop_comes_first_and_stays_after_it_breaks(self) -> None:
        self.assertEqual(self._alert(0.754)["message"], "距止损价 0.753 仅 0.13%")
        self.assertEqual(self._alert(0.753)["message"], "已跌破止损价 0.753")
        far = self._alert(0.735)
        self.assertEqual((far["message"], far["broken"]), ("已跌破止损价 0.753", True), "跌得再远也要继续提示")
        # 止损价以外的 13 日破位线同样算止损
        self.assertEqual(self._alert(0.73, targets={})["message"], "已跌破 13 日破位止损 0.730")

    def test_box_lines_and_quiet_zone(self) -> None:
        self.assertEqual(self._alert(0.77)["message"], "距箱体下沿 0.766 仅 0.52%")
        self.assertEqual(self._alert(0.765)["message"], "已跌破箱体下沿 0.766")
        self.assertEqual(self._alert(0.832)["message"], "已站上箱体上沿 0.831")
        self.assertIsNone(self._alert(0.80), "离自己设的线都很远时不打扰")
        for bad in (None, {}, {"symbol": {"price": 0}}):
            self.assertIsNone(market_view.build_level_alert(bad))

    def test_empty_position_ignores_stop(self) -> None:
        self.assertIsNone(self._alert(0.74, position={"shares": 0}))
        snap = _snapshot()
        snap["symbol"]["price"] = 0.74
        broken = [lv["labels"][0] for lv in market_view.build_key_levels(snap)["levels"] if lv["broken"]]
        self.assertEqual(broken, ["止损价"])
        snap["position"]["shares"] = 0
        self.assertFalse(any(lv["broken"] for lv in market_view.build_key_levels(snap)["levels"]))


class TestPositionGauge(unittest.TestCase):
    def test_over_cap(self) -> None:
        g = market_view.build_position_gauge(_snapshot())
        self.assertEqual((g["pos_pct"], g["cap_pct"], g["over_pct"]), (99.9, 30, 69.9))
        self.assertAlmostEqual(g["over_value"], 15080.0 - 15100.0 * 0.3, places=2)

    def test_within_cap_and_unknown_state(self) -> None:
        snap = _snapshot()
        snap["regime"] = {"effective_state": "UPTREND"}
        g = market_view.build_position_gauge(snap)
        self.assertEqual((g["cap_pct"], g["over_pct"], g["over_value"]), (100, 0.0, 0.0))
        for snap2 in ({}, {"position": {"pos_pct": 10}}, {"regime": {"effective_state": "???"}, "position": {"pos_pct": 10}}):
            self.assertIsNone(market_view.build_position_gauge(snap2)["over_pct"])

    def test_numeric_cap_covers_every_state(self) -> None:
        for state in strategy._STATE_META:
            self.assertIsInstance(strategy.position_cap_pct(state), int, msg=state)
        self.assertIsNone(strategy.position_cap_pct(None))
        reg = strategy.evaluate_market_regime([], {"price": 3600})
        self.assertEqual(reg["position_cap_pct"], strategy.position_cap_pct(reg["effective_state"]))


class TestAiBlocks(unittest.TestCase):
    def test_sections_leads_and_numbering(self) -> None:
        blocks = ai_text.parse_ai_blocks(
            "【一、权限定级】\n当前 RISK。\n\n情景A（外围大跌低开/托底）：低开则减仓\n"
            "【四、清单】\n1. 中际旭创连续 3 日收阴\n2、跌破 3600\n"
            "注：以上为基于公开行情与历史发言的纪律复盘剧本，不构成任何投资建议。"
        )
        self.assertEqual([b["type"] for b in blocks], ["h", "p", "p", "h", "li", "li", "note"])
        self.assertEqual(blocks[2]["lead"], "情景A（外围大跌低开/托底）")
        self.assertEqual(blocks[2]["text"], "低开则减仓")
        self.assertEqual([blocks[4]["mark"], blocks[5]["mark"]], ["1", "2"])

    def test_inline_bullets_after_a_lead(self) -> None:
        blocks = ai_text.parse_ai_blocks("情绪温度：18 - 真实恐慌\n精选楼友观点：• [甲 #1] 观点一 • [乙 #2] 观点二")
        self.assertEqual(blocks[0], {"type": "p", "lead": "情绪温度", "text": "18 - 真实恐慌"})
        self.assertEqual(blocks[1], {"type": "p", "lead": "精选楼友观点", "text": ""})
        self.assertEqual([b["text"] for b in blocks[2:]], ["[甲 #1] 观点一", "[乙 #2] 观点二"])

    def test_numbers_times_and_urls_are_not_structure(self) -> None:
        for line in ("0.766 附近是箱体下沿，15:08 前不动", "3.5% 是回撤线", "https://bbs.nga.cn/read.php?tid=1 参考", "09:45-10:00 观察窗"):
            self.assertEqual(ai_text.parse_ai_blocks(line), [{"type": "p", "text": line}])

    def test_markdown_is_stripped_and_markup_stays_plain_text(self) -> None:
        blocks = ai_text.parse_ai_blocks("## 结论\n**权限结论**：偏弱 <img src=x onerror=alert(1)>\n---\n`代码`")
        self.assertEqual(blocks[0], {"type": "h", "text": "结论"})
        self.assertEqual(blocks[1], {"type": "p", "lead": "权限结论", "text": "偏弱 <img src=x onerror=alert(1)>"})
        self.assertEqual(blocks[2]["text"], "代码")

    def test_empty_input(self) -> None:
        for empty in (None, "", "  \n\n"):
            self.assertEqual(ai_text.parse_ai_blocks(empty), [])


if __name__ == "__main__":
    unittest.main()
