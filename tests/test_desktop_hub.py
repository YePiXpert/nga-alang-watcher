"""桌面端云端大脑窗口的数据整理、富文本拼接，以及两边持仓核对的测试（不需要 Qt）。数据全是编的。"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "desktop"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import hub_model as model
from app.store import Store
from app.sync_bridge import apply_remote_sync_state, build_local_sync_state, holding_differences
from app.ui import hub_html
from core import market_view

TODAY = "2026-12-22"
POST_URL = "https://bbs.nga.cn/read.php?tid=1&pid=101"


def _hub() -> dict:
    snapshot = {
        "symbol": {"code": "sh588170", "price": 0.760},
        "technicals": {"ma5": 0.79, "ma20": 0.78, "ma60": 0.77},
        "position": {"shares": 20000, "cost_price": 0.81, "pos_pct": 95.0, "total_market_value": 15200.0, "total_assets": 16000.0},
        "targets": {"box_low": 0.768, "box_high": 0.831, "stop_loss": 0.753},
        "swing_protection": {"stop_13d_price": 0.7304},
        "regime": {"effective_state": "RISK"},
    }
    return {
        "brief": {
            "symbol_code": "sh588170",
            "symbol_name": "科创半导体ETF",
            "symbol_price": 0.760,
            "symbol_chg": -5.1,
            "stop_loss": 0.753,
            "box_low": 0.768,
            "box_high": 0.831,
            "snapshot_at": f"{TODAY} 14:55:00",
            "swing_protection": snapshot["swing_protection"],
            "regime": {
                "effective_state": "RISK", "state_label": "高危防守", "position_cap": "仓位 ≤30%或空仓",
                "index_state": "RISK", "stage": "MA144下方缩量观察", "symbol_state": "ADJUST", "symbol_stage": "平台整理",
                "ma144": 3842.6, "ma144_dist_pct": -6.23,
            },
            "intraday_t": {
                "t_permission": "禁止买T(RISK)",
                "forbid_redlines": [{"label": "破位", "advice": "不接"}],
                "chase_5pct_redline": True,
            },
            "sentiment": {"score": 37, "label": "退潮"},
            "market_volume": {"total_amount_yi": 14340, "delta_pct": -3.2, "vol_trend_label": "↘ 缩量"},
        },
        "market": {
            "key_levels": market_view.build_key_levels(snapshot),
            "position_gauge": market_view.build_position_gauge(snapshot),
            "position": snapshot["position"],
            "quotes": [{"name": "上证指数", "price": 3603.06, "chg_pct": -0.58}, {"name": "停牌", "price": 0}],
        },
    }


class TestMarketModel(unittest.TestCase):
    def test_live_price_is_used_for_levels_and_alert(self) -> None:
        m = model.market_model(_hub())
        self.assertEqual((m.price, m.code, m.digits), (0.760, "588170", 3))
        self.assertFalse(any(lv["broken"] for lv in m.levels))
        self.assertIn("止损价 0.753", m.headline)
        self.assertTrue(m.alert)

        live = model.market_model(_hub(), live=(0.750, -6.4))
        self.assertEqual((live.price, live.chg), (0.750, -6.4))
        self.assertEqual(live.headline, "已跌破止损价 0.753")
        self.assertEqual([lv["text"] for lv in live.levels if lv["broken"]], ["0.753"])

    def test_lines_that_follow_the_market(self) -> None:
        hub = _hub()
        hub["brief"].update(levels_auto=True, stop_loss=0.679, box_low=0.70, box_high=0.81, swing_protection={"stop_13d_price": 0.679, "ma5_profit_guard": 0.755})
        self.assertEqual(model.market_model(hub, live=(0.678, -3.0)).headline, "已跌破止损线 0.679")
        self.assertNotIn("止盈", model.market_model(hub, live=(0.754, -1.0)).headline, "还亏着，没有止盈")
        hub["market"]["position"]["cost_price"] = 0.70
        self.assertEqual(model.market_model(hub, live=(0.754, -1.0)).headline, "已跌破止盈线 0.755")

    def test_position_over_cap_and_privacy(self) -> None:
        m = model.market_model(_hub())
        self.assertTrue(m.over)
        self.assertEqual(m.gauge_text, "当前仓位 95%，超出 65 个百分点，约 1.0 万元")
        self.assertNotIn("元", model.market_model(_hub(), privacy=True).gauge_text)

    def test_text_rows(self) -> None:
        m = model.market_model(_hub())
        self.assertEqual(dict(m.reasons)["标的"], "震荡，平台整理")
        self.assertEqual(dict(m.reasons)["牛熊线"], "上证距 MA144（3842.6）-6.23%")
        rows = {k: (v, warn) for k, v, warn in m.intraday}
        self.assertEqual(rows["权限"], ("禁止买T(RISK)", True))
        self.assertEqual(rows["禁买"], ("破位，不接", True))
        self.assertIn("追高", rows)
        self.assertNotIn("缺口", rows, "没有内容的行不显示")
        self.assertIn("两市 1.43 万亿，较昨 -3.2%，缩量", m.mood)
        self.assertEqual([q[0] for q in m.quotes], ["上证指数"])

    def test_old_server_without_market_block_still_works(self) -> None:
        hub = _hub()
        del hub["market"]
        m = model.market_model(hub, live=(0.750, -6.4), holding=True)
        self.assertFalse(m.has_levels)
        self.assertEqual(m.gauge_text, "")
        self.assertEqual(m.headline, "已跌破止损价 0.753", "旧服务器没给持仓时按本机持仓判断")
        self.assertNotIn("止损", model.market_model(hub, live=(0.750, -6.4), holding=False).headline)

    def test_junk_never_raises(self) -> None:
        for hub in (None, [], {}, {"brief": None, "market": []}, {"brief": {"regime": "x", "intraday_t": [1]}, "market": {"quotes": [1]}}):
            m = model.market_model(hub)
            self.assertEqual((m.state, m.levels, m.headline), ("", [], ""), msg=repr(hub))


class TestEvents(unittest.TestCase):
    def _one(self, **over) -> model.EventItem:
        ev = {"category": "alang", "title": "[重点] 阿狼 #12 👍8", "body": "正文", "time_str": f"{TODAY} 10:05:00", "url": POST_URL}
        ev.update(over)
        return model.event_items([ev])[0]

    def test_title_time_and_preview(self) -> None:
        it = self._one(body="第一行\n> 回复 [小王]：原话\n时间：10:05\n直达：https://x\n🤖 AI：重复的一段", ai_brief="观望")
        self.assertEqual((it.kind, it.title, it.day, it.time), ("重点", "阿狼 #12 8 赞", TODAY, "10:05"))
        self.assertEqual(it.body, "第一行 回复 小王：原话")
        self.assertEqual((it.ai, it.tab, it.pid), ("观望", "alang", 101))
        long = self._one(body="长" * 500).body
        self.assertEqual(len(long), model.PREVIEW_CHARS + 1)
        self.assertTrue(long.endswith("…"))

    def test_page_source_from_early_versions_is_cut(self) -> None:
        it = self._one(body="Reply to Post by abc (2026-12-22 09:00) 看好</span> <div class='x'>垃圾")
        self.assertEqual(it.body, "看好")

    def test_only_latest_edit_of_a_post_is_kept(self) -> None:
        def ev(eid: int, url: str, cat: str = "alang") -> dict:
            return {"id": eid, "category": cat, "title": f"t{eid}", "url": url, "time_str": f"{TODAY} 10:00:00"}

        items = model.event_items([ev(5, POST_URL), ev(4, POST_URL), ev(3, "https://bbs.nga.cn/read.php?pid=102"), ev(2, ""), ev(1, "")])
        self.assertEqual([i.title for i in items], ["t5", "t3", "t2", "t1"])

    def test_only_signals_are_emphasized_and_shown_in_full(self) -> None:
        sig = self._one(category="sentinel", title="[哨兵] 破位", body="一\n二", level="timeSensitive")
        self.assertEqual((sig.strong, sig.tab, sig.body), (True, "", "一\n二"))
        self.assertFalse(self._one(level="timeSensitive").strong)
        self.assertEqual(model.event_items([{"category": "alang", "title": "[重点] x"}], stealth=True)[0].kind, "LOG")

    def test_limit_and_junk(self) -> None:
        self.assertEqual(len(model.event_items([{"title": str(i)} for i in range(99)], limit=7)), 7)
        for junk in (None, {}, "x", [None, 1]):
            self.assertEqual(model.event_items(junk), [])


class TestSmallHelpers(unittest.TestCase):
    def test_dates(self) -> None:
        self.assertEqual(model.day_name("2026-12-22", TODAY), "今天")
        self.assertEqual(model.day_name("2026-12-21", TODAY), "昨天")
        self.assertEqual(model.day_name("2026-12-20", TODAY), "12 月 20 日 周日")
        self.assertEqual(model.day_name("2025-12-20", TODAY), "2025 年 12 月 20 日 周六")
        self.assertEqual(model.day_name("昨晚", TODAY), "昨晚")
        self.assertEqual(model.when(f"{TODAY} 20:31:00", TODAY), "20:31")
        self.assertEqual(model.when("2026-12-21 20:31:00", TODAY), "12-21 20:31")
        self.assertEqual(model.when(None, TODAY), "")

    def test_numbers(self) -> None:
        self.assertEqual((model.pct(1.5), model.pct(-1.5), model.pct(0), model.pct(None)), ("+1.50%", "-1.50%", "0.00%", "--"))
        self.assertEqual((model.amount_yi(14340), model.amount_yi(876), model.amount_yi("x")), ("1.43 万亿", "876 亿", "--"))
        self.assertIsNone(model.number(float("nan")))
        self.assertIsNone(model.number(True))

    def test_crowd_line(self) -> None:
        s = {"total_count": 80, "unique_authors": 41, "sentiment": {"label": "谨慎偏空", "bull_pct": 35}}
        self.assertEqual(model.crowd_line(s), "谨慎偏空　乐观 35%，谨慎 65%　41 人的 80 条发言")
        self.assertEqual(model.crowd_line({}), "")


class TestHtml(unittest.TestCase):
    EVIL = "<img src=x onerror=1>\"'&"

    def _assert_safe(self, page: str) -> None:
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img", page)

    def test_outside_text_is_escaped_everywhere(self) -> None:
        e = self.EVIL
        post = {
            "pid": 1, "lou": e, "category": e, "body_text": e, "quote_text": e, "quote_author": e, "market_snapshot": e,
            "author_name": e, "post_date": f"{TODAY} 10:00:00", "url": f"javascript:{e}", "image_urls": [f"javascript:{e}", e],
        }
        cand = {**{k: e for k in ("name", "short_code", "kind", "lhb_brief")}, "days": 1, "checks": [{"label": e, "text": e, "ok": ok} for ok in (True, False, None)]}
        for page in (
            hub_html.alang_page([post], TODAY),
            hub_html.crowd_page([post], {"hot_topics": [{"topic": e, "count": e}]}, {"content": e, "generated_at": e}, TODAY),
            hub_html.events_page([{"title": e, "body": e, "ai_brief": e, "time_str": e, "category": "system"}], TODAY),
            hub_html.screener_page({
                "generated_at": "x", "candidates": [cand], "to_judge": [cand], "others": [{"name": e, "gap": e}, {"name": e, "unread": True}], "rejected": {e: 1},
                "sentiment": {"summary": e}, "playbook": [[e, e], e], "original": [e], "basis": [e],
            }),
            hub_html.nightly_page({"content": f"【{e}】\n{e}\n• {e}：{e}"}),
            hub_html.ask_page([{"q": e, "a": e, "model": e}, {"q": e, "error": e}, {"q": e}]),
            hub_html.pairs([(e, e, True)], 60),
        ):
            self._assert_safe(page)
            self.assertNotIn("javascript:", page.replace(hub_html.esc(e), ""))

    def test_only_forum_links_are_kept(self) -> None:
        for good in ("https://bbs.nga.cn/read.php?tid=1", "http://img.nga.178.com/a.jpg", "https://ngabbs.com/x"):
            self.assertEqual(hub_html.nga_url(good), good)
        for bad in ("javascript:alert(1)", "file:///C:/x", "file://bbs.nga.cn/x", "https://evil.com/nga.cn", "https://nga.cn.evil.com/", "https://xnga.cn/", "//nga.cn/", "http://[", None):
            self.assertEqual(hub_html.nga_url(bad), "", msg=repr(bad))

    def test_events_link_to_the_full_post(self) -> None:
        page = hub_html.events_page([{"category": "alang", "title": "x", "url": POST_URL, "time_str": f"{TODAY} 10:00:00"}], TODAY)
        self.assertIn("href='tab:alang#p101'", page)
        self.assertIn("name='p101'", hub_html.alang_page([{"pid": 101, "body_text": "x"}], TODAY))

    def test_date_row_only_when_the_day_changes(self) -> None:
        posts = [{"pid": i, "post_date": f"2026-12-{d} 10:00:00"} for i, d in enumerate((22, 22, 21, 20), 1)]
        page = hub_html.alang_page(posts, TODAY)
        self.assertEqual(page.count("class='day'"), 2)
        self.assertNotIn("今天", page)
        self.assertIn("昨天", page)

    def test_crowd_digest_folds(self) -> None:
        digest = {"content": "结论一\n\n第二段\n\n第三段", "generated_at": f"{TODAY} 11:30:00"}
        folded = hub_html.crowd_page([], {}, digest, TODAY)
        self.assertIn("展开全文", folded)
        self.assertNotIn("第三段", folded)
        full = hub_html.crowd_page([], {}, digest, TODAY, expanded=True)
        self.assertIn("第三段", full)
        self.assertIn("收起", full)

    def test_screener_with_and_without_candidates(self) -> None:
        base = {"generated_at": "x", "pool_total": 23, "rejected": {"个股在跌": 3, "没缩量": 9}, "playbook": [["买", "「开板的时候买入」"]]}
        none = hub_html.screener_page(base)
        self.assertIn("跌停池 23 只，没有符合的<", none)
        self.assertNotIn("开板的时候买入", none, "没有票的日子不用讲怎么买")
        self.assertLess(none.index("没缩量"), none.index("个股在跌"), "淘汰原因按数量从多到少")

        def stock(**kw):
            checks = [{"label": "板块", "ok": kw.pop("ok"), "text": "物流 20 日 -3.9%"}, {"label": "个股", "ok": True, "text": "10 日涨 107%"}]
            return {"name": "某某股份", "code": "sz002001", "days": 1, "close": 9.9, "next_dt_price": None, "turnover": 10.4, "kind": "一字跌停", "checks": checks, **kw}

        page = hub_html.screener_page({
            **base, "partial_day": True, "original": ["板块曾经走出上涨行情"], "basis": ["程序只列数字"],
            "candidates": [stock(ok=True)], "to_judge": [stock(ok=None, name="另一只", days=2)],
            "others": [{"name": "第三只", "gap": "前一天是黑K"}],
        })
        for text in (
            "跌停池 23 只，符合 1 只，要你定 1 只<", "还没收盘", "002001", "等第二天开板", "等第三天开板", "收盘 9.90，次日跌停价 --",
            "<div class='sub'>1 板块：物流", "<div class='warn'>1 板块（你来定）：物流", "<div class='sub'>2 个股：10 日涨 107%", "参考，原文没有：换手 10.40%，一字跌停",
            "开板的时候买入", "第三只", "前一天是黑K", "1　板块曾经走出上涨行情", "程序只列数字",
        ):
            self.assertIn(text, page)
        self.assertLess(page.index("某某股份"), page.index("另一只"))

        unread = hub_html.screener_page({**base, "others": [{"name": "拉不到", "gap": "日K没取到，没核对", "unread": True}]})
        self.assertIn("自己看一眼：拉不到", unread)
        self.assertNotIn("次日不用盯", unread)
        self.assertIn("次日不用盯", none)

    def test_screener_result_from_an_older_server(self) -> None:
        old = {"generated_at": "x", "pool_total": 5, "candidates": [{"name": "某某股份", "short_code": "002001", "close": 9.9, "tol_reasons": [], "vol_ratio": 0.2}], "rejected": {}}
        page = hub_html.screener_page(old)
        for text in ("某某股份", "002001", "收盘 9.90"):
            self.assertIn(text, page)
        self.assertNotIn("None", page)

    def test_empty_pages_say_what_to_expect(self) -> None:
        pages = (
            hub_html.events_page(None, TODAY), hub_html.alang_page(None, TODAY), hub_html.crowd_page(None, None, None, TODAY),
            hub_html.screener_page(None), hub_html.nightly_page(None), hub_html.ask_page([]),
        )
        for page in pages:
            self.assertGreater(len(page), 20)
            self.assertNotIn("None", page)

    def test_ask_states(self) -> None:
        self.assertIn("正在分析", hub_html.ask_page([{"q": "怎么看"}]))
        self.assertIn("接口超时", hub_html.ask_page([{"q": "怎么看", "error": "接口超时"}]))
        page = hub_html.ask_page([{"q": "怎么看", "a": "【一、结论】\n先观望", "model": "m1"}])
        self.assertNotIn("【", page)
        self.assertIn("一、结论", page)


class TestHoldingDifferences(unittest.TestCase):
    """1.0.0 会把版本冲突当成上传成功，两边版本号相同而持仓不同；启动时要能认出来。"""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.store = Store(Path(self._td.name))
        self.store.set_account(principal=20000.0, cash=500.0, note="起始")
        self.store.set_position("sh588170", 3000, 0.8105, name="科创半导体ETF")
        self.store.set_position("sh600900", 100, 27.554, name="长江电力")

    def test_same_content_is_silent(self) -> None:
        self.assertEqual(holding_differences(self.store, build_local_sync_state(self.store)), [])

    def test_rounding_and_negative_cash_are_not_differences(self) -> None:
        self.store.set_position("sh600900", 100.333, 27.55444, name="长江电力")
        self.store.set_account(cash=-12.345, note="透支")
        self.assertEqual(holding_differences(self.store, build_local_sync_state(self.store)), [])

    def test_watchlist_and_alerts_do_not_count(self) -> None:
        remote = {**build_local_sync_state(self.store), "watchlist": ["sz000001"], "alerts": [{"code": "sz000001", "high_price": 20}]}
        self.assertEqual(holding_differences(self.store, remote), [])

    def test_each_difference_names_both_sides(self) -> None:
        remote = build_local_sync_state(self.store)
        remote["holdings"] = [
            {"code": "sh588170", "name": "科创半导体ETF", "shares": 2000, "cost_price": 0.8105},
            {"code": "sz000001", "name": "平安银行", "shares": 200, "cost_price": 10.2},
        ]
        remote["cash_available"] = 1310.5
        self.assertEqual(
            holding_differences(self.store, remote),
            [
                "科创半导体ETF\n电脑：3000 股，成本 0.8105\n云端：2000 股，成本 0.8105",
                "长江电力\n电脑：100 股，成本 27.5540\n云端：没有这只",
                "平安银行\n电脑：没有这只\n云端：200 股，成本 10.2000",
                "现金\n电脑：500.00\n云端：1,310.50",
            ],
        )
        apply_remote_sync_state(self.store, remote)
        self.assertEqual(holding_differences(self.store, remote), [], "换成云端的之后两边一致")


if __name__ == "__main__":
    unittest.main()
