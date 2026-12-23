import http.cookiejar
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import error as urllib_error
from urllib import request as urllib_request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watcher  # noqa: E402
import sentinel  # noqa: E402
import screener  # noqa: E402
import web_ui  # noqa: E402


class TestWebUiServer(unittest.TestCase):
    def setUp(self) -> None:
        mood = patch.object(sentinel.core_sentiment, "fetch_market_sentiment", return_value={"ok": False})
        mood.start()  # 复盘会去取情绪温度，测试里不能真的联网
        self.addCleanup(mood.stop)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.cfg_path = self.base_dir / "config.json"
        cfg = watcher.default_config()
        cfg["web"]["password"] = "secret123"
        cfg["web"]["auto_start"] = False
        watcher.save_config(self.cfg_path, cfg)

        self.manager = web_ui.MonitorManager(self.base_dir, self.cfg_path)
        self.server = web_ui.create_server(self.manager, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib_request.build_opener(
            urllib_request.ProxyHandler({}),
            urllib_request.HTTPCookieProcessor(self.jar),
        )

    def tearDown(self) -> None:
        self.manager.close()
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _req(self, path: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib_request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib_error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_auth_protection_and_login_flow(self) -> None:
        # 1. 未登录访问敏感接口必须 401
        code, body = self._req("/api/dashboard")
        self.assertEqual(code, 401)
        self.assertFalse(body["ok"])

        code, _ = self._req("/api/config")
        self.assertEqual(code, 401)

        # 2. 错误密码返回 403
        code, body = self._req("/api/login", method="POST", payload={"password": "wrong"})
        self.assertEqual(code, 403)
        self.assertFalse(body["ok"])

        # 3. 正确密码登录成功并获得 Session Cookie
        code, body = self._req("/api/login", method="POST", payload={"password": "secret123"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

        code, body = self._req("/api/session")
        self.assertEqual(code, 200)
        self.assertTrue(body["authenticated"])

        # 4. 登录后可读取并更新 UID / CID / 轮询爆发期 / 智能特性 / 手机推送配置
        new_cfg = {
            "nga_uid": "12345678",
            "nga_cid": "testcid999999",
            "tid": 47288722,
            "author_id": 150058,
            "mute_chat_push": True,
            "polling": {
                "trading_interval_min_sec": 20,
                "trading_interval_max_sec": 35,
                "burst_duration_sec": 240,
                "burst_interval_min_sec": 9,
                "burst_interval_max_sec": 14,
                "off_hours_interval_min_sec": 300,
                "off_hours_interval_max_sec": 600,
            },
            "notify": {
                "windows_toast": False,
                "bark_url": "https://api.day.app/demo",
                "bark_urgent_sound": "bell",
                "feishu_webhook": "",
                "dingtalk_webhook": "",
                "wecom_webhook": "",
                "pushplus_token": "",
                "serverchan_sendkey": "",
            },
            "features": {
                "attach_market_quote": True,
                "market_quote_codes": "sh000688, sh588170",
                "detect_edits": True,
                "check_new_thread": True,
                "new_thread_interval_min": 45,
                "batch_merge_threshold": 4,
                "error_alert_threshold": 2,
            },
            "web": {"auto_start": True, "new_password": ""},
        }
        code, body = self._req("/api/config", method="POST", payload=new_cfg)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

        code, body = self._req("/api/config")
        self.assertEqual(code, 200)
        self.assertEqual(body["config"]["nga_uid"], "12345678")
        self.assertEqual(body["config"]["nga_cid"], "testcid999999")
        self.assertEqual(body["config"]["notify"]["bark_url"], "https://api.day.app/demo")
        self.assertEqual(body["config"]["notify"]["bark_urgent_sound"], "bell")
        self.assertEqual(body["config"]["polling"]["burst_duration_sec"], 240)
        self.assertEqual(body["config"]["polling"]["burst_interval_min_sec"], 9)
        self.assertEqual(body["config"]["features"]["market_quote_codes"], ["sh000688", "sh588170"])
        self.assertEqual(body["config"]["features"]["batch_merge_threshold"], 4)

        # 5. 模拟预览接口返回帖子并在 dashboard 中可见
        sample_post = watcher.NgaPost(
            tid=47288722,
            pid=889648330,
            lou=2368,
            author_id=150058,
            author_name="-阿狼-",
            post_date="2026-12-02 14:38",
            timestamp=1796193480,
            raw_content="不行",
            quote_author="Amam2haruna",
            quote_text="安集为什么弱",
            body_text="不行",
            category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=889648330&to=1",
        )
        with patch.object(
            watcher,
            "fetch_nga_page",
            return_value=watcher.PageResult(47288722, "救赎版", 119, 2369, 20, [sample_post]),
        ):
            code, body = self._req("/api/preview", method="POST", payload={})
        self.assertEqual(code, 200)
        self.assertEqual(len(body["posts"]), 1)

        code, body = self._req("/api/dashboard")
        self.assertEqual(code, 200)
        self.assertEqual(body["posts"][0]["pid"], 889648330)

        # 6. 退出登录后会话立即失效
        code, _ = self._req("/api/logout", method="POST", payload={})
        self.assertEqual(code, 200)
        code, _ = self._req("/api/dashboard")
        self.assertEqual(code, 401)

    def test_recent_posts_restored_after_restart(self) -> None:
        p = watcher.NgaPost(
            tid=47288722,
            pid=999001,
            lou=2700,
            author_id=150058,
            author_name="-阿狼-",
            post_date="2026-12-10 10:10",
            timestamp=1796868600,
            raw_content="重启后也应该能看到",
            body_text="重启后也应该能看到",
            category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=999001&to=1",
        )
        watcher.append_recent_posts_jsonl(self.base_dir / "logs" / "recent_posts.jsonl", [p])
        restarted = web_ui.MonitorManager(self.base_dir, self.cfg_path)
        try:
            self.assertEqual(len(restarted.recent_posts), 1)
            self.assertEqual(restarted.recent_posts[0]["pid"], 999001)
        finally:
            restarted.close()

    def test_crowd_api_refresh_and_one_click_watch_toggle(self) -> None:
        code, _ = self._req("/api/login", method="POST", payload={"password": "secret123"})
        self.assertEqual(code, 200)

        # 先填入合法 Cookie
        cfg_payload = self.manager.get_editable_config()
        cfg_payload["nga_uid"] = "12345678"
        cfg_payload["nga_cid"] = "validcid123456"
        code, body = self._req("/api/config", method="POST", payload=cfg_payload)
        self.assertEqual(code, 200)

        p1 = watcher.NgaPost(
            tid=47288722, pid=2001, lou=156825, author_id=67373702, author_name="牢宫",
            post_date="2026-12-10 09:44", timestamp=2001, raw_content="纳指震荡，看半导体承接",
            body_text="纳指震荡，看半导体承接", score=9, category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=2001&to=1",
        )
        with patch.object(watcher, "fetch_full_thread_recent", return_value=(7842, [p1])):
            code, body = self._req("/api/crowd/refresh", method="POST", payload={})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["crowd"]["posts"]), 1)
        self.assertEqual(body["crowd"]["posts"][0]["score"], 9)

        # 一键加入副观察名单
        code, body = self._req("/api/crowd/watch-author", method="POST", payload={"author_id": 67373702, "author_name": "牢宫"})
        self.assertEqual(code, 200)
        self.assertIn(67373702, body["crowd"]["watch_authors"])
        self.assertEqual(body["crowd"]["posts"][0]["role"], "watch")

        # 再次点击取消关注
        code, body = self._req("/api/crowd/watch-author", method="POST", payload={"author_id": 67373702, "author_name": "牢宫"})
        self.assertEqual(code, 200)
        self.assertNotIn(67373702, body["crowd"]["watch_authors"])
        self.assertEqual(body["crowd"]["posts"][0]["role"], "crowd")

    def test_ai_config_roundtrip_and_manual_ai_summary_endpoint(self) -> None:
        code, _ = self._req("/api/login", method="POST", payload={"password": "secret123"})
        self.assertEqual(code, 200)

        cfg_payload = self.manager.get_editable_config()
        cfg_payload["notify"]["windows_toast"] = False
        cfg_payload["urgent_keywords"] = "170, 588170, 二买"
        cfg_payload["crowd"]["high_score_threshold"] = 14
        cfg_payload["crowd"]["high_score_min_chars"] = 40
        cfg_payload["crowd"]["high_score_require_market"] = True
        cfg_payload["ai"] = {
            "enabled": True,
            "use_in_digest": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-mock-secret",
            "model": "gpt-test",
            "custom_prompt": "关注量能",
        }
        code, body = self._req("/api/config", method="POST", payload=cfg_payload)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

        code, body = self._req("/api/config")
        self.assertEqual(code, 200)
        self.assertEqual(body["config"]["urgent_keywords"], ["170", "588170", "二买"])
        self.assertEqual(body["config"]["crowd"]["high_score_threshold"], 14)
        self.assertEqual(body["config"]["crowd"]["high_score_min_chars"], 40)
        self.assertTrue(body["config"]["crowd"]["high_score_require_market"])
        self.assertEqual(body["config"]["ai"]["api_key"], "sk-mock-secret")
        self.assertEqual(body["config"]["ai"]["model"], "gpt-test")

        # 写入全楼缓存后测试手动触发 AI 解读接口 + 推送
        p1 = watcher.NgaPost(
            tid=47288722, pid=2002, lou=156900, author_id=67373702, author_name="牢宫",
            post_date="2026-12-10 15:05", timestamp=2002, raw_content="588170上影线很正常，明天看缩量",
            body_text="588170上影线很正常，明天看缩量", score=15, category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=2002&to=1",
        )
        self.manager.crowd_posts = watcher.upsert_crowd_posts_jsonl(
            self.manager.crowd_jsonl_path,
            [p1],
            primary_author_id=150058,
        )

        mock_ai = {
            "slot": "手动解读",
            "model": "gpt-test",
            "generated_at": "2026-12-10 15:08:00",
            "market_snapshot": "",
            "sample_count": 1,
            "content": "情绪温度：55分 - 多空分歧偏稳\n核心分歧与线索：关注明天回踩缩量",
        }
        with (
            patch.object(sentinel, "check_sentinel_once", return_value={}),
            patch.object(watcher, "fetch_market_snapshot", return_value="科创50 +0.51%"),
            patch.object(watcher, "generate_ai_crowd_digest", return_value=mock_ai),
            patch.object(watcher, "send_notifications", return_value=["bark", "serverchan"]) as mock_send,
        ):
            code, body = self._req("/api/crowd/ai-summary", method="POST", payload={"push": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["crowd"]["ai_summary"]["model"], "gpt-test")
        self.assertIn("多空分歧偏稳", body["crowd"]["ai_summary"]["content"])
        mock_send.assert_called_once()
        self.assertTrue((self.base_dir / "logs" / "latest_ai_summary.json").exists())

    def test_https_forwarded_proto_sets_secure_cookie(self) -> None:
        req = urllib_request.Request(
            self.base_url + "/api/login",
            data=json.dumps({"password": "secret123"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Forwarded-Proto": "https"},
            method="POST",
        )
        opener_no_jar = urllib_request.build_opener(urllib_request.ProxyHandler({}))
        with opener_no_jar.open(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            set_cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)

    def test_sentinel_endpoints_and_config_preservation(self) -> None:
        code, _ = self._req("/api/login", method="POST", payload={"password": "secret123"})
        self.assertEqual(code, 200)

        # 先保存 Cookie 与 AI Key，验证后续单独改哨兵配置绝不会清空它们
        cfg_payload = self.manager.get_editable_config()
        cfg_payload["nga_uid"] = "12345678"
        cfg_payload["nga_cid"] = "keep_my_cid_safe"
        cfg_payload["notify"]["windows_toast"] = False
        cfg_payload["ai"]["api_key"] = "sk-keep-my-key"
        code, _ = self._req("/api/config", method="POST", payload=cfg_payload)
        self.assertEqual(code, 200)

        code, body = self._req("/api/sentinel")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sentinel"]["config"]["symbol"], "sh588170")

        fake_quotes = {
            "sh588170": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF", "price": 0.805, "prev_close": 0.831, "open": 0.798, "chg_pct": -3.13, "high": 0.813, "low": 0.795, "amount_yi": 120.0, "turnover": 17.5, "time": "20261211140500"},
            "sh000001": {"code": "sh000001", "short_code": "000001", "name": "上证指数", "price": 3625.0, "prev_close": 3652.0, "open": 3616.0, "chg_pct": -0.74, "high": 3631.0, "low": 3604.0, "amount_yi": 6400.0, "turnover": 0.86, "time": "20261211140500"},
            "sh000688": {"code": "sh000688", "short_code": "000688", "name": "科创50", "price": 1348.0, "prev_close": 1387.0, "open": 1346.0, "chg_pct": -2.81, "high": 1353.0, "low": 1327.0, "amount_yi": 950.0, "turnover": 1.7, "time": "20261211140500"},
            "sz300308": {"code": "sz300308", "short_code": "300308", "name": "中际旭创", "price": 414.0, "prev_close": 413.5, "open": 390.0, "chg_pct": 0.12, "high": 418.0, "low": 387.5, "amount_yi": 148.0, "turnover": 3.3, "time": "20261211140500"},
        }
        fake_rows = [[f"2026-11-{i:02d}", "0.80", "0.80", "0.81", "0.79", "100"] for i in range(1, 26)]
        with (
            patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
            patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
            patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            patch.object(sentinel, "generate_ai_alert_brief", return_value=""),
        ):
            code, body = self._req("/api/sentinel/refresh", method="POST", payload={})
        self.assertEqual(code, 200)
        self.assertEqual(body["sentinel"]["snapshot"]["symbol"]["price"], 0.805)

        # 通过 /api/sentinel/config 更新持仓与箱体，验证立即重算且不破坏 Cookie/API Key
        with (
            patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
            patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
            patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            patch.object(sentinel, "generate_ai_alert_brief", return_value=""),
        ):
            code, body = self._req(
                "/api/sentinel/config",
                method="POST",
                payload={"position_shares": 120000, "cost_price": 0.795, "cash_available": 10000, "box_low": 0.770},
            )
        self.assertEqual(code, 200)
        self.assertEqual(body["sentinel"]["config"]["position_shares"], 120000)
        self.assertEqual(body["sentinel"]["snapshot"]["position"]["shares"], 120000)
        self.assertAlmostEqual(body["sentinel"]["snapshot"]["position"]["pnl"], 1200.0, places=2)

        code, cfg_after = self._req("/api/config")
        self.assertEqual(code, 200)
        self.assertEqual(cfg_after["config"]["nga_cid"], "keep_my_cid_safe")
        self.assertEqual(cfg_after["config"]["ai"]["api_key"], "sk-keep-my-key")

    def test_sentinel_nightly_review_config_and_endpoint(self) -> None:
        code, _ = self._req("/api/login", method="POST", payload={"password": "secret123"})
        self.assertEqual(code, 200)

        cfg_payload = self.manager.get_editable_config()
        cfg_payload["nga_uid"] = "12345678"
        cfg_payload["nga_cid"] = "keep_cid_nightly"
        cfg_payload["notify"]["windows_toast"] = False
        cfg_payload["ai"]["api_key"] = "sk-keep-nightly"
        code, _ = self._req("/api/config", method="POST", payload=cfg_payload)
        self.assertEqual(code, 200)

        fake_quotes = {
            "sh588170": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF", "price": 0.822, "prev_close": 0.815, "open": 0.816, "chg_pct": 0.86, "high": 0.825, "low": 0.810, "amount_yi": 75.0, "turnover": 10.0, "time": "20261216150000"},
            "sh000001": {"code": "sh000001", "short_code": "000001", "name": "上证指数", "price": 3640.0, "prev_close": 3630.0, "open": 3630.0, "chg_pct": 0.28, "high": 3645.0, "low": 3625.0, "amount_yi": 6100.0, "turnover": 0.8, "time": "20261216150000"},
            "sh000688": {"code": "sh000688", "short_code": "000688", "name": "科创50", "price": 1358.0, "prev_close": 1350.0, "open": 1352.0, "chg_pct": 0.59, "high": 1362.0, "low": 1348.0, "amount_yi": 850.0, "turnover": 1.5, "time": "20261216150000"},
            "sz300308": {"code": "sz300308", "short_code": "300308", "name": "中际旭创", "price": 412.0, "prev_close": 410.0, "open": 409.0, "chg_pct": 0.49, "high": 416.0, "low": 405.0, "amount_yi": 138.0, "turnover": 3.0, "time": "20261216150000"},
            "sz300570": {"code": "sz300570", "short_code": "300570", "name": "太辰光", "price": 133.5, "prev_close": 130.0, "open": 131.0, "chg_pct": 2.69, "high": 134.0, "low": 130.5, "amount_yi": 18.0, "turnover": 4.0, "time": "20261216150000"},
        }
        fake_rows = [[f"2026-11-{i:02d}", "0.80", "0.80", "0.81", "0.79", "100"] for i in range(1, 26)]
        with (
            patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
            patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
            patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            patch.object(sentinel, "generate_ai_alert_brief", return_value=""),
        ):
            code, body = self._req(
                "/api/sentinel/config",
                method="POST",
                payload={
                    "position_shares": 110000,
                    "cost_price": 0.8013,
                    "cash_available": 5226.14,
                    "extra_holdings": "sz300570,太辰光,100,131.2925",
                    "core_premises": "放量做半导体，缩量做题材；海外链出大红K切Case2。",
                    "nightly_review_time": "20:30",
                    "nightly_review_days": 5,
                    "nightly_review_model": "deepseek-v4-pro",
                    "enable_ma55_alerts": False,
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(body["sentinel"]["config"]["extra_holdings"][0]["code"], "sz300570")
            self.assertEqual(body["sentinel"]["config"]["nightly_review_model"], "deepseek-v4-pro")
            self.assertFalse(body["sentinel"]["config"]["enable_ma55_alerts"])

            code, body = self._req("/api/sentinel/refresh", method="POST", payload={})
            self.assertEqual(code, 200)
            self.assertEqual(len(body["sentinel"]["snapshot"]["extra_holdings"]), 1)

        mock_review = {
            "date": "2026-12-16",
            "generated_at": "2026-12-16 20:30:05",
            "model": "deepseek-v4-pro",
            "alang_count": 12,
            "days": 5,
            "holdings_summary": "科创半导体ETF 110000份 + 太辰光 100股",
            "premises": "放量做半导体，缩量做题材；海外链出大红K切Case2。",
            "content": "【一、今日盘面】\n测试明日条件单剧本正文",
        }
        with (
            patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
            patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
            patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            patch.object(sentinel, "generate_ai_alert_brief", return_value=""),
            patch.object(sentinel, "generate_nightly_review", return_value=mock_review),
            patch.object(watcher, "send_notifications", return_value=["bark"]) as mock_send,
        ):
            code, body = self._req("/api/sentinel/nightly-review", method="POST", payload={"push": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sentinel"]["nightly_review"]["model"], "deepseek-v4-pro")
        self.assertIn("条件单剧本", body["sentinel"]["nightly_review"]["content"])
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args.kwargs.get("group"), "NGA-Nightly")
        self.assertTrue((self.base_dir / "logs" / "latest_nightly_review.json").exists())

        # 测试 enable_ai_alert_brief / enable_dive_warning 配置保存 & POST /api/sentinel/ask 实时问答接口
        code, body = self._req(
            "/api/sentinel/config",
            method="POST",
            payload={"enable_ai_alert_brief": False, "enable_dive_warning": False, "nightly_review_model": ""},
        )
        self.assertEqual(code, 200)
        self.assertFalse(body["sentinel"]["config"]["enable_ai_alert_brief"])
        self.assertFalse(body["sentinel"]["config"]["enable_dive_warning"])
        self.assertEqual(body["sentinel"]["config"]["nightly_review_model"], "")

        with (
            patch.object(sentinel, "fetch_quotes", return_value=fake_quotes),
            patch.object(sentinel, "fetch_daily_kline", return_value=fake_rows),
            patch.object(sentinel, "fetch_minute_kline", return_value=[]),
            patch.object(sentinel, "generate_ai_alert_brief", return_value=""),
            patch.object(
                sentinel,
                "ask_sentinel_ai",
                return_value={
                    "question": "现在算圣诞树吗",
                    "answer": "属于缩量冲高回落，守住15m55可暂不割肉。不构成投资建议。",
                    "model": "deepseek-flash",
                    "asked_at": "2026-12-16 13:38:00",
                },
            ) as mock_ask,
        ):
            self._req("/api/sentinel/ask", method="POST", payload={"question": "二六三算焚决吗"})
            given = [p["body_text"] for p in mock_ask.call_args.kwargs["alang_posts"][-25:]]
            for i, text in enumerate(screener.ORIGINAL, 1):
                self.assertIn(f"双跌停战法原文第 {i} 条：{text}", given)
            self.assertLessEqual(max(map(len, given)), 140, "问 AI 时每条只留 140 字，长了会被截断")
            code, body = self._req("/api/sentinel/ask", method="POST", payload={"question": "现在算圣诞树吗"})
            self.assertFalse(any("双跌停战法原文" in p["body_text"] for p in mock_ask.call_args.kwargs["alang_posts"]))
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["reply"]["model"], "deepseek-flash")
        self.assertIn("15m55", body["reply"]["answer"])

        # 测试双跌停筛选配置 & POST /api/sentinel/screener 接口
        code, body = self._req(
            "/api/sentinel/config",
            method="POST",
            payload={"screener_enabled": True, "screener_push": True, "screener_time": "20:08"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["sentinel"]["screener_config"]["run_time"], "20:08")

        mock_screen = {
            "date": "2026-12-15",
            "generated_at": "2026-12-16 14:15:00",
            "pool_total": 31,
            "candidates": [{"short_code": "002017", "name": "东信和平", "vol_ratio": 0.281}],
            "to_judge": [{"short_code": "000525", "name": "红太阳"}],
            "rejected": {"没缩量": 21},
            "report_text": "【缩量双跌停·12/15】符合 1 只\n1. 东信和平 002017",
        }
        with (
            patch.object(screener, "run_double_limit_down_screen", return_value=mock_screen),
            patch.object(watcher, "send_notifications", return_value=["bark"]) as mock_send_scr,
        ):
            code, body = self._req("/api/sentinel/screener", method="POST", payload={"push": True, "date": "20261215"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("跌停池 31 只，符合 1 只，要你定 1 只，已推送手机", body["message"])
        self.assertEqual(body["sentinel"]["screener"]["pool_total"], 31)
        self.assertIn("东信和平", body["sentinel"]["screener"]["report_text"])
        mock_send_scr.assert_called_once()
        self.assertEqual(mock_send_scr.call_args.kwargs.get("group"), "NGA-Screener")
        self.assertTrue((self.base_dir / "logs" / "latest_screener.json").exists())

        code, cfg_after = self._req("/api/config")
        self.assertEqual(cfg_after["config"]["nga_cid"], "keep_cid_nightly")
        self.assertEqual(cfg_after["config"]["ai"]["api_key"], "sk-keep-nightly")

    def test_sync_api_token_events_and_bidirectional_state(self) -> None:
        # 1. 带 issue_token=True 登录应签发 api_token（且 /api/config 不暴露）
        code, login_body = self._req("/api/login", method="POST", payload={"password": "secret123", "issue_token": True})
        self.assertEqual(code, 200)
        api_token = login_body.get("api_token", "")
        self.assertTrue(len(api_token) >= 32)

        # 用无 Cookie 的新 opener + X-API-Token 访问同步接口
        no_cookie_opener = urllib_request.build_opener(urllib_request.ProxyHandler({}))

        def tok_req(path: str, method: str = "GET", payload: dict | None = None, token: str = api_token) -> tuple[int, dict]:
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"X-API-Token": token}
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib_request.Request(self.base_url + path, data=data, headers=headers, method=method)
            try:
                with no_cookie_opener.open(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib_error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        bad_code, _ = tok_req("/api/sync/state", token="wrong-token")
        self.assertEqual(bad_code, 401)

        # 2. 触发通知应通过 watcher.set_event_sink 自动落盘 EventBus 并被 /api/sync/poll 拉取
        logger = watcher.setup_logging()
        watcher.send_notifications(
            "[高抛区] 科创半导体ETF 触及 0.831",
            "测试统一事件流",
            "https://bbs.nga.cn/read.php?tid=47288722",
            {},
            logger,
            group="NGA-Sentinel",
            category="sentinel",
            symbol="sh588170",
            ai_brief="上方有压力，可逢高减仓。",
        )
        code, poll_res = tok_req("/api/sync/poll?since_id=0&state_rev=0")
        self.assertEqual(code, 200)
        self.assertTrue(poll_res["ok"])
        self.assertGreaterEqual(poll_res["latest_event_id"], 1)
        self.assertEqual(poll_res["events"][-1]["category"], "sentinel")
        self.assertEqual(poll_res["events"][-1]["ai_brief"], "上方有压力，可逢高减仓。")
        self.assertIsNotNone(poll_res["state"])

        # 3. 桌面端推送持仓变更 -> 云端递增 revision 并更新 sentinel 配置
        cur_state = dict(poll_res["state"])
        base_rev = cur_state["revision"]
        cur_state["cash_available"] = 8888.50
        cur_state["holdings"] = [
            {"code": "sh588170", "name": "科创半导体ETF", "shares": 90000, "cost_price": 0.795},
            {"code": "sz300570", "name": "太辰光", "shares": 200, "cost_price": 132.5},
        ]
        code, push_res = tok_req(
            "/api/sync/state",
            method="POST",
            payload={"base_revision": base_rev, "source": "desktop", "state": cur_state},
        )
        self.assertEqual(code, 200)
        new_rev = push_res["revision"]
        self.assertGreater(new_rev, base_rev)
        s_cfg = self.manager.get_sentinel_config()
        self.assertEqual(s_cfg["position_shares"], 90000)
        self.assertAlmostEqual(s_cfg["cash_available"], 8888.50, places=2)
        self.assertEqual(len(s_cfg["extra_holdings"]), 1)
        self.assertEqual(s_cfg["extra_holdings"][0]["shares"], 200)

        # 4. 重复相同内容推送不产生虚假版本膨胀
        code, dup_res = tok_req(
            "/api/sync/state",
            method="POST",
            payload={"base_revision": new_rev, "source": "desktop", "state": push_res["state"]},
        )
        self.assertEqual(code, 200)
        self.assertEqual(dup_res["revision"], new_rev)

        # 5. 过期 base_revision + 不同内容触发 409 冲突
        stale = dict(push_res["state"])
        stale["cash_available"] = 1234.0
        code, conf_res = tok_req(
            "/api/sync/state",
            method="POST",
            payload={"base_revision": max(1, new_rev - 1) if new_rev > 1 else 0, "source": "desktop", "state": stale},
        )
        if new_rev > 1:
            self.assertEqual(code, 409)
            self.assertTrue(conf_res.get("conflict"))

        # 6. /api/sync/hub 返回完整聚合面板数据（含阿狼最新发言、全楼讨论及角色标记）
        p_init = watcher.NgaPost(
            tid=47288722, pid=9001, lou=2810, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-22 15:11", timestamp=1797923460, raw_content="初版",
            quote_author="", quote_text="", body_text="初版正文", image_count=0,
            image_urls=[], category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=9001&to=1",
        )
        p_edit = watcher.NgaPost(
            tid=47288722, pid=9001, lou=2810, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-22 15:11", timestamp=1797923460, raw_content="编辑版",
            quote_author="", quote_text="", body_text="控好亏损\n只做擅长方向", image_count=0,
            image_urls=[], category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=9001&to=1",
            is_edited=True,
        )
        self.manager._record_posts([p_init], is_preview=False)
        self.manager._record_posts([p_edit], is_preview=False)
        self.manager.crowd_posts = [
            {"pid": 9101, "lou": 175254, "author_id": 67274430, "author_name": "楼友A", "post_date": "2026-12-22 20:01", "body_text": "看好半导体", "score": 5},
            {"pid": 9001, "lou": 2810, "author_id": 150058, "author_name": "-阿狼-", "post_date": "2026-12-22 15:11", "body_text": "控好亏损", "score": 20},
        ]
        self.manager.crowd_summary = {"total_posts": 2, "high_score_count": 1}
        self.manager.latest_ai_summary = {"generated_at": "2026-12-22 20:05", "model": "deepseek", "content": "全楼偏谨慎"}

        code, poll_res2 = tok_req("/api/sync/poll?since_id=0&state_rev=0")
        self.assertEqual(code, 200)
        lp = poll_res2["brief"]["latest_alang_post"]
        self.assertIsNotNone(lp)
        self.assertEqual(lp["lou"], 2810)
        self.assertTrue(lp["is_edited"])
        self.assertEqual(lp["preview"], "控好亏损 只做擅长方向")
        self.assertEqual(poll_res2["brief"]["crowd_count"], 2)

        code, hub_res = tok_req("/api/sync/hub")
        self.assertEqual(code, 200)
        self.assertTrue(hub_res["ok"])
        self.assertIn("events", hub_res)
        self.assertIn("brief", hub_res)
        self.assertIn("sentinel_config", hub_res)
        # 同 pid 编辑记录只保留最新 1 条，不重复
        matching_9001 = [p for p in hub_res["alang_posts"] if p.get("pid") == 9001]
        self.assertEqual(len(matching_9001), 1)
        self.assertTrue(matching_9001[0]["is_edited"])
        # 全楼讨论与 AI 解读一并同步给桌面端
        self.assertEqual(len(hub_res["crowd_posts"]), 2)
        self.assertEqual(hub_res["crowd_posts"][0]["role"], "crowd")
        self.assertEqual(hub_res["crowd_posts"][1]["role"], "primary")
        self.assertEqual(hub_res["crowd_ai_summary"]["content"], "全楼偏谨慎")


if __name__ == "__main__":
    unittest.main()
