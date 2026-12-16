import json
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import screener  # noqa: E402
import sentinel  # noqa: E402
import watcher  # noqa: E402


def _bj(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=screener.BEIJING_TZ)


class TestDoubleLimitDownScreener(unittest.TestCase):
    def test_evaluate_real_20261215_cases(self) -> None:
        # 1) 东信和平 002017（12/15 真实数据）：3连板 + 12/14红K + 12/15 量比~0.281 -> 入围（·）
        dongxin_pool = {"c": "002017", "m": 0, "n": "东信和平", "hs": 5.65, "days": 1, "oc": 7, "hybk": "通信设备"}
        dongxin_rows = [
            ["2026-12-04", "13.66", "13.89", "14.31", "13.37", "855413"],
            ["2026-12-07", "13.26", "14.17", "14.49", "12.71", "826126"],
            ["2026-12-08", "13.56", "13.05", "13.67", "12.75", "609147"],
            ["2026-12-09", "13.09", "14.36", "14.36", "12.85", "565169"],
            ["2026-12-10", "15.49", "15.80", "15.80", "15.11", "405860"],
            ["2026-12-11", "16.55", "17.38", "17.38", "16.53", "780669"],
            ["2026-12-14", "17.07", "17.41", "17.91", "15.99", "1168085"],
            ["2026-12-15", "16.93", "15.67", "16.95", "15.67", "327901"],
            ["2026-12-16", "14.10", "15.83", "16.75", "14.10", "858438"],  # 含次日行也能按 target_date_iso 准确定位 12/15
        ]
        hit, reason = screener.evaluate_double_limit_down_candidate(
            dongxin_pool, dongxin_rows, sector_chg=-2.70, target_date_iso="2026-12-15"
        )
        self.assertIsNotNone(hit, msg=f"预期东信和平入围，却被剔除：{reason}")
        self.assertEqual(hit["short_code"], "002017")
        self.assertEqual(hit["kind"], "常规型")
        self.assertEqual(hit["badge"], "·")  # 板块 -2.70% 略微在容忍区
        self.assertEqual(hit["streak"], 3)
        self.assertAlmostEqual(hit["close"], 15.67, places=2)
        self.assertAlmostEqual(hit["next_dt_price"], 14.10, places=2)
        self.assertLessEqual(hit["vol_ratio"], 0.55)

        # 若板块未走弱 (-1.0%) -> 六条全过 ★
        hit_star, _ = screener.evaluate_double_limit_down_candidate(
            dongxin_pool, dongxin_rows, sector_chg=-1.0, target_date_iso="2026-12-15"
        )
        self.assertEqual(hit_star["badge"], "★")

        # 2) 一鸣食品 605179（12/15 真实数据）：量不够缩 -> 剔除「不叫缩量」
        yiming_pool = {"c": "605179", "m": 1, "n": "一鸣食品", "hs": 5.90, "days": 1, "oc": 4, "hybk": "饮料乳品"}
        yiming_rows = [
            ["2026-12-08", "18.48", "19.68", "19.68", "18.03", "222803"],
            ["2026-12-09", "20.25", "19.59", "20.97", "18.60", "349902"],
            ["2026-12-10", "19.00", "21.55", "21.55", "18.94", "305524"],
            ["2026-12-11", "22.50", "23.71", "23.71", "22.30", "172610"],
            ["2026-12-14", "24.34", "26.08", "26.08", "24.33", "463481"],
            ["2026-12-15", "24.51", "23.47", "25.37", "23.47", "236452"],
        ]
        # 补充前置天数确保 >= 7 行
        yiming_rows.insert(0, ["2026-12-07", "17.54", "17.89", "18.33", "17.54", "90161"])
        hit_ym, reason_ym = screener.evaluate_double_limit_down_candidate(
            yiming_pool, yiming_rows, sector_chg=-1.5, target_date_iso="2026-12-15"
        )
        self.assertIsNone(hit_ym)
        self.assertEqual(reason_ym, "不叫缩量")

        # 3) 证通电子 002197（12/15 真实数据）：前一日大黑K放巨量跌停 -> 剔除「黑K之后跌停」
        zt_pool = {"c": "002197", "m": 0, "n": "证通电子", "hs": 11.73, "days": 1, "oc": 2, "hybk": "IT服务Ⅱ"}
        zt_rows = [
            ["2026-12-08", "10.50", "11.36", "11.52", "9.80", "2230645"],
            ["2026-12-09", "10.79", "11.00", "12.36", "10.51", "2327588"],
            ["2026-12-10", "10.98", "11.15", "11.95", "10.54", "2182364"],
            ["2026-12-11", "10.60", "10.65", "11.68", "10.04", "2193698"],
            ["2026-12-14", "10.91", "9.59", "11.14", "9.59", "1966416"],
            ["2026-12-15", "9.12", "8.63", "9.22", "8.63", "626324"],
        ]
        zt_rows.insert(0, ["2026-12-07", "9.54", "10.89", "10.89", "9.22", "2383557"])
        hit_zt, reason_zt = screener.evaluate_double_limit_down_candidate(
            zt_pool, zt_rows, sector_chg=-1.0, target_date_iso="2026-12-15"
        )
        self.assertIsNone(hit_zt)
        self.assertEqual(reason_zt, "黑K之后跌停")

    def test_sealed_type_filters_and_schedule_dedup(self) -> None:
        # 封死型一字跌停（高换手/低换手、连板段天量对比）
        sealed_pool = {"c": "002999", "m": 0, "n": "封死测试", "hs": 2.1, "days": 1, "oc": 0, "hybk": "机械"}
        sealed_rows = [
            ["2026-12-08", "10.00", "10.00", "10.10", "9.90", "100000"],
            ["2026-12-09", "10.20", "11.00", "11.00", "10.10", "300000"],
            ["2026-12-10", "11.20", "12.10", "12.10", "11.10", "500000"],
            ["2026-12-11", "12.50", "13.31", "13.31", "12.40", "700000"],
            ["2026-12-14", "13.50", "13.60", "13.80", "13.20", "1000000"],  # 天量红K
            ["2026-12-15", "12.24", "12.24", "12.24", "12.24", "80000"],    # 极度缩量一字跌停
        ]
        sealed_rows.insert(0, ["2026-12-07", "9.90", "10.00", "10.10", "9.80", "80000"])
        hit, _ = screener.evaluate_double_limit_down_candidate(sealed_pool, sealed_rows, sector_chg=-0.5, target_date_iso="2026-12-15")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["kind"], "封死型")
        self.assertEqual(hit["badge"], "★")

        # 板块暴跌剔除
        hit_bad_sec, r_sec = screener.evaluate_double_limit_down_candidate(sealed_pool, sealed_rows, sector_chg=-4.0, target_date_iso="2026-12-15")
        self.assertIsNone(hit_bad_sec)
        self.assertEqual(r_sec, "板块走弱")

        # ST / 20cm 剔除
        st_hit, st_r = screener.evaluate_double_limit_down_candidate({"c": "300123", "n": "创业测试", "days": 1}, sealed_rows)
        self.assertIsNone(st_hit)
        self.assertEqual(st_r, "ST/非主板")

        # 定时窗口 & 去重逻辑
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["screener"] = screener.default_screener_config()
        state: dict = {}
        pushed: list[tuple[str, str]] = []

        def fake_notify(t, b, u, ncfg, log, **kw):
            pushed.append((t, kw.get("group", "")))
            return ["bark"]

        with tempfile.TemporaryDirectory() as td:
            scr_path = Path(td) / "latest_screener.json"
            with (
                patch.object(screener, "fetch_limit_down_pool", return_value=("20261216", [sealed_pool])),
                patch.object(screener, "fetch_industry_changes", return_value={"机械": -0.5}),
                patch.object(sentinel, "fetch_daily_kline", return_value=sealed_rows),
                patch.object(screener, "fetch_stock_lhb_brief", return_value="12-15 净买+3200万（1家机构买入）"),
            ):
                # 周末跳过
                self.assertIsNone(screener.check_screener_once(cfg, state, scr_path, logger, now_ts=_bj(2026, 12, 19, 20, 10).timestamp(), notify_fn=fake_notify))
                # 盘中 force=True 不锁定今晚自动触发
                r_day = screener.check_screener_once(cfg, state, scr_path, logger, now_ts=_bj(2026, 12, 16, 14, 15).timestamp(), force=True, push_override=False, notify_fn=fake_notify)
                self.assertIsNotNone(r_day)
                self.assertNotIn("last_run_date", state.get("screener", {}))
                self.assertEqual(len(pushed), 0)

                # 晚间 20:10 自动触发并推送 + 锁定当日
                r_night = screener.check_screener_once(cfg, state, scr_path, logger, now_ts=_bj(2026, 12, 16, 20, 10).timestamp(), notify_fn=fake_notify)
                self.assertIsNotNone(r_night)
                self.assertEqual(len(r_night["candidates"]), 1)
                self.assertIn("1家机构买入", r_night["candidates"][0]["lhb_brief"])
                self.assertEqual(state["screener"]["last_run_date"], "2026-12-16")
                self.assertEqual(len(pushed), 1)
                self.assertEqual(pushed[0][1], "NGA-Screener")
                self.assertTrue(scr_path.exists())

                # 同晚第二次静默
                self.assertIsNone(screener.check_screener_once(cfg, state, scr_path, logger, now_ts=_bj(2026, 12, 16, 20, 20).timestamp(), notify_fn=fake_notify))

    def test_qq_sina_sector_fetch_and_prefix_matching(self) -> None:
        smap = {
            "通信设备": 2.89,
            "照明设备Ⅱ": -0.45,
            "IT服务Ⅱ": 0.30,
            "房地产开发": -1.17,
            "家电零部件Ⅱ": -1.04,
            "旅游及景区": -1.90,
            "一般零售": -2.06,
        }
        self.assertEqual(screener.lookup_sector_change("通信设备", smap), 2.89)
        self.assertEqual(screener.lookup_sector_change("照明设备", smap), -0.45)
        self.assertEqual(screener.lookup_sector_change("IT服务Ⅱ", smap), 0.30)
        self.assertEqual(screener.lookup_sector_change("房地产开", smap), -1.17)
        self.assertEqual(screener.lookup_sector_change("家电零部", smap), -1.04)
        self.assertEqual(screener.lookup_sector_change("旅游及景", smap), -1.90)
        self.assertEqual(screener.lookup_sector_change("一般零售", smap), -2.06)

        class _FakeResp:
            def __init__(self, raw: bytes):
                self._raw = raw

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self._raw

        def fake_urlopen_qq(req, timeout=8.0):
            u = req.full_url
            if "board_type=hy2" in u:
                return _FakeResp(json.dumps({"data": {"rank_list": [{"name": "通信设备", "zdf": 2.89}]}}).encode("utf-8"))
            if "board_type=hy" in u:
                return _FakeResp(json.dumps({"data": {"rank_list": [{"name": "通信", "zdf": 2.94}]}}).encode("utf-8"))
            raise RuntimeError("unexpected")

        with patch.object(screener.urllib_request, "urlopen", side_effect=fake_urlopen_qq):
            got = screener.fetch_industry_changes()
        self.assertEqual(got["通信设备"], 2.89)
        self.assertEqual(got["通信"], 2.94)

        # 腾讯异常时降级至新浪接口
        def fake_urlopen_sina(req, timeout=8.0):
            if "newSinaHy" in req.full_url:
                return _FakeResp('var S_Finance_bankuai_sinaindustry = {"new_dzxx":"new_dzxx,电子信息,10,1,0,0.45"}'.encode("gbk"))
            raise TimeoutError("qq down")

        with patch.object(screener.urllib_request, "urlopen", side_effect=fake_urlopen_sina):
            got_fb = screener.fetch_industry_changes()
        self.assertEqual(got_fb["电子信息"], 0.45)


if __name__ == "__main__":
    unittest.main()
