"""针对 P0-P3 安全修复、核心数据、筛选器、服务端并发与桌面端同步逻辑的回归测试。"""

from __future__ import annotations

import http.cookiejar
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib import error as urllib_error
from urllib import request as urllib_request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "desktop"))

from core import event_bus, market_data, sentiment, storage, sync_schema  # noqa: E402
from server import screener, security, watcher, web_ui  # noqa: E402

from app.account import build_view  # noqa: E402
from app.alerts import AlertEngine, MoveWatcher, VolumeInflectionWatcher  # noqa: E402
from app.hotkey import parse_hotkey  # noqa: E402
from app.ledger import BUY, DEPOSIT, POS_SET, WITHDRAW, Entry, Ledger, replay  # noqa: E402
from app.portfolio import PriceAlert, get_today_str  # noqa: E402
from app.quote_service import MarketVolumeSnapshot, Quote  # noqa: E402
from app.store import Store  # noqa: E402
from app.sync import parse_holdings_text  # noqa: E402
from app.sync_bridge import apply_remote_sync_state, build_local_sync_state  # noqa: E402


class _FakeResp:
    def __init__(self, body: bytes | str, status: int = 200) -> None:
        self._data = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._data if n < 0 else self._data[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _mk_quote(
    code: str,
    name: str,
    price: float,
    prev_close: float,
    *,
    amount: float = 0.0,
    volume: float = 1000.0,
    is_suspended: bool = False,
    date: str = "2026-12-21",
    updated_at: str = "14:59:00",
) -> Quote:
    chg = round(price - prev_close, 4)
    pct = round((chg / prev_close) * 100.0, 2) if prev_close > 0 else 0.0
    return Quote(
        code=code,
        raw_code=code[2:],
        name=name,
        price=price,
        prev_close=prev_close,
        open_price=prev_close,
        change=chg,
        change_pct=pct,
        updated_at=updated_at,
        is_suspended=is_suspended,
        volume=volume,
        amount=amount,
        date=date,
    )


class TestCoreFixes(unittest.TestCase):
    def test_event_bus_forward_pagination_and_classification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bus = event_bus.EventBus(Path(td) / "events.jsonl")
            for i in range(1, 11):
                bus.publish(f"事件 {i}", f"内容 {i}", category="system", channels=["bark"])
            page1 = bus.since(since_id=0, limit=3)
            self.assertEqual([e["id"] for e in page1], [1, 2, 3])
            page2 = bus.since(since_id=3, limit=4)
            self.assertEqual([e["id"] for e in page2], [4, 5, 6, 7])
            # channels 返回深拷贝，外部修改不得污染总线内部状态
            page1[0]["channels"].append("tampered")
            self.assertEqual(bus.since(since_id=0, limit=1)[0]["channels"], ["bark"])

        self.assertEqual(event_bus.infer_event_category(title="[风控红线] 回撤告警"), "sentinel")
        self.assertEqual(event_bus.infer_event_level(title="[风控红线] 回撤告警"), "important")
        # 普通帖含 "#155]" 不得误归类为 sentinel
        self.assertEqual(event_bus.infer_event_category(title="[闲聊] -阿狼- #155] 晚安"), "alang")
        self.assertEqual(event_bus.infer_event_category(title="[15m55线] 放量突破"), "sentinel")

    def test_market_data_time_slots_prefix_and_weekend_technicals(self) -> None:
        # 1. naive datetime 自动按北京时间处理
        naive_open = datetime(2026, 12, 21, 10, 0, 0)  # 周一 10:00
        status, active = market_data.get_market_status(naive_open)
        self.assertEqual(status, "交易中")
        self.assertTrue(active)
        self.assertTrue(market_data.is_continuous_trading(naive_open))
        self.assertFalse(market_data.is_continuous_trading(datetime(2026, 12, 21, 9, 26, 0)))

        # 2. SLOT_CLOSE = 241：14:59 未收盘
        self.assertEqual(market_data.SLOT_CLOSE, 241)
        sh_1459 = _mk_quote("sh000001", "上证指数", 3300.0, 3290.0, amount=4e11, updated_at="14:59:00")
        sz_1459 = _mk_quote("sz399001", "深证成指", 10500.0, 10450.0, amount=5e11, updated_at="14:59:00")
        snap = market_data.compute_market_volume_snapshot(sh_1459, sz_1459, baseline=None)
        self.assertIsNotNone(snap)
        self.assertFalse(snap.is_closed)

        # 3. _parse_json_with_prefix 剥离尾部 ';'
        obj = market_data._parse_json_with_prefix(b'kline_m15={"code":0,"data":{"ok":true}};')
        self.assertEqual(obj["code"], 0)
        self.assertTrue(obj["data"]["ok"])

        # 4. 周末/盘前引用周五收盘价不得重复追加同一根日K导致 MA 偏移
        rows = [
            ["2026-12-14", "10.0", "10.0", "10.1", "9.9", "100"],
            ["2026-12-15", "10.0", "10.0", "10.1", "9.9", "100"],
            ["2026-12-16", "10.0", "10.0", "10.1", "9.9", "100"],
            ["2026-12-17", "10.0", "10.0", "10.1", "9.9", "100"],
            ["2026-12-18", "10.0", "20.0", "20.0", "10.0", "100"],  # 周五收盘 20.0
        ]
        tech = market_data.compute_daily_technicals_from_rows(
            rows, live_price=20.0, today_str="2026-12-18"
        )
        self.assertAlmostEqual(tech["ma5"], 12.0, places=4)

    def test_market_data_empty_200_falls_back_to_proxy(self) -> None:
        # 1. fetch_minute_kline_rows 主源返回 HTTP 200 空列表时自动降级到 proxy.finance.qq.com
        row_calls: list[str] = []

        def fake_opener(req, timeout=6.0):
            url = req.full_url
            if "ifzq.gtimg.cn" in url:
                row_calls.append("ifzq")
                return _FakeResp('{"code":0,"data":{"sh588170":{"m15":[]}}}')
            row_calls.append("proxy")
            return _FakeResp('{"code":0,"data":{"sh588170":{"m15":[["202612211000","0.80","0.81","0.82","0.79","1000"]]}}}')

        rows = market_data.fetch_minute_kline_rows("sh588170", period="m15", count=10, opener=fake_opener)
        self.assertEqual(len(rows), 1)
        self.assertEqual(row_calls, ["ifzq", "proxy"])

        # 2. fetch_kline_minutes 主源空数据时同样降级到 _QQ_PROXY_CLIENT
        min_calls: list[str] = []

        def fake_ifzq_get(path, timeout=4.0):
            min_calls.append("ifzq")
            return b'kline_m15={"code":0,"data":{"sh588170":{"m15":[]}}}'

        def fake_proxy_get(path, timeout=4.0):
            min_calls.append("proxy")
            return b'kline_m15={"code":0,"data":{"sh588170":{"m15":[["202612211000","0.80","0.81","0.82","0.79","1000"]]}}}'

        with (
            patch.object(market_data._IFZQ_CLIENT, "get_bytes", side_effect=fake_ifzq_get),
            patch.object(market_data._QQ_PROXY_CLIENT, "get_bytes", side_effect=fake_proxy_get),
        ):
            bars = market_data.fetch_kline_minutes("sh588170", period="m15", count=10)
        self.assertEqual(len(bars), 1)
        self.assertEqual(min_calls, ["ifzq", "proxy"])

    def test_sentiment_st_filter_pagination_and_partial_failure(self) -> None:
        # 1. 分页拉取并按代码去重（page_size 最小钳制为 20，故构造 20 + 2 条验证翻页与去重）
        page_calls: list[int] = []

        def fake_urlopen(req, timeout=8.0):
            url = req.full_url
            if "Pageindex=0" in url:
                page_calls.append(0)
                page0 = [{"c": f"0000{i:02d}", "n": f"股{i}"} for i in range(1, 21)]
                return _FakeResp(json.dumps({"data": {"tc": 22, "qdate": "20261221", "pool": page0}}))
            page_calls.append(1)
            page1 = [{"c": "000020", "n": "股20"}, {"c": "000021", "n": "股21"}, {"c": "000022", "n": "股22"}]
            return _FakeResp(json.dumps({"data": {"tc": 22, "qdate": "20261221", "pool": page1}}))

        with patch.object(sentiment.urllib_request, "urlopen", side_effect=fake_urlopen):
            qdate, rows = sentiment.fetch_push2ex_pool("getTopicZTPool", "20261221", page_size=20)
        self.assertEqual(qdate, "20261221")
        self.assertEqual(len(rows), 22)
        self.assertEqual(page_calls, [0, 1])

        # 2. ZB 池过滤 ST，且核心池失败时返回 ok=False 而非伪造高分
        def fake_pool_ok(endpoint: str, date_str: str, **kwargs):
            if endpoint == "getTopicZTPool":
                return date_str, [{"c": "000001", "n": "龙头", "lbc": 3}, {"c": "000002", "n": "*ST退市", "lbc": 5}]
            if endpoint == "getTopicZBPool":
                return date_str, [{"c": "000003", "n": "ST炸板"}, {"c": "000004", "n": "正常炸板"}]
            return date_str, [{"c": "000005", "n": "正常跌停"}, {"c": "000006", "n": "ST跌停"}]

        with patch.object(sentiment, "fetch_push2ex_pool", side_effect=fake_pool_ok):
            res = sentiment.fetch_market_sentiment("20261221")
        self.assertTrue(res["ok"])
        self.assertEqual(res["zt_count"], 1)
        self.assertEqual(res["zb_count"], 1)
        self.assertEqual(res["dt_count"], 1)
        self.assertEqual(res["max_boards"], 3)

        def fake_pool_fail(endpoint: str, date_str: str, **kwargs):
            if endpoint == "getTopicZTPool":
                raise RuntimeError("upstream down")
            return date_str, []

        with patch.object(sentiment, "fetch_push2ex_pool", side_effect=fake_pool_fail):
            res_fail = sentiment.fetch_market_sentiment("20261221")
        self.assertFalse(res_fail["ok"])

    def test_sync_schema_multi_alert_merge_optional_fields_and_nan(self) -> None:
        raw = {
            "revision": 3,
            "primary_symbol": "sh588170",
            "cash_available": None,
            "cash_known": False,
            "box_low": None,
            "box_high": 0.84,
            "stop_loss": None,
            "holdings": [
                {"code": "sh588170", "shares": 123.5, "cost_price": 0.805},
                {"code": "sz000001", "shares": float("nan"), "cost_price": float("inf")},
            ],
            "alerts": [
                {"code": "sh588170", "low_price": 0.76, "high_price": None, "enabled": True},
                {"code": "sh588170", "low_price": None, "high_price": 0.86, "enabled": True},
            ],
        }
        norm = sync_schema.normalize_sync_state(raw)
        self.assertIsNone(norm["cash_available"])
        self.assertIsNone(norm["stop_loss"])
        self.assertIsNone(norm["box_low"])
        self.assertAlmostEqual(norm["box_high"], 0.84)
        self.assertAlmostEqual(norm["holdings"][0]["shares"], 123.5)
        self.assertEqual(len(norm["holdings"]), 1)
        self.assertEqual(len(norm["alerts"]), 1)
        self.assertEqual(norm["alerts"][0]["low_price"], 0.76)
        self.assertEqual(norm["alerts"][0]["high_price"], 0.86)

        base = watcher.default_config()["sentinel"]
        base["symbol"] = "sh588170"
        base["cash_available"] = 88888.0
        base["stop_loss"] = 0.75
        base["box_low"] = 0.77
        merged = sync_schema.apply_sync_state_to_sentinel_cfg(base, norm)
        self.assertAlmostEqual(merged["cash_available"], 88888.0)
        self.assertAlmostEqual(merged["stop_loss"], 0.75)
        self.assertAlmostEqual(merged["box_low"], 0.76)
        self.assertAlmostEqual(merged["box_high"], 0.84)

    def test_storage_atomic_write_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "secret.json"
            storage.write_json_atomic(p, {"token": "abc"}, mode=0o600)
            self.assertEqual(storage.read_json_dict(p), {"token": "abc"})
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)


class TestScreenerFixes(unittest.TestCase):
    def test_missing_day_is_rejected_and_price_rounds_half_up(self) -> None:
        closes = (8.00, 8.10, 8.00, 8.20, 8.10, 8.30, 8.40, 8.80, 9.68, 10.65, 11.61)
        rows = [[f"2026-12-{d:02d}", round(c - 0.05, 2), c, c, round(c - 0.1, 2), 100000 + 1000 * d] for d, c in enumerate(closes, 1)]
        rows.append(["2026-12-15", 10.45, 10.45, 10.45, 10.45, 12000])
        pool = {"c": "002999", "m": 0, "n": "测试股", "hs": 2.0, "days": 1, "oc": 0, "hybk": "电子"}
        self.assertEqual(screener.check_double_limit_down(pool, rows, None, "2026-12-18"), (None, "K线缺当天"))
        # 交易所四舍五入：10.45 × 0.9 = 9.405 → 9.41
        found, reason = screener.check_double_limit_down(pool, rows, None, "2026-12-15")
        self.assertIsNotNone(found, msg=reason)
        self.assertEqual(found["next_dt_price"], 9.41)

    def test_lhb_historical_upper_bound_and_same_date_merge(self) -> None:
        fake_payload = {
            "result": {
                "data": [
                    # 未来日期（T+1），回测 2026-12-15 时不得泄漏
                    {"TRADE_DATE": "2026-12-16 00:00:00", "BILLBOARD_NET_AMT": 99999999, "EXPLAIN": "次日异动"},
                    # 目标日两条上榜原因合并去重，不重复占名额
                    {"TRADE_DATE": "2026-12-15 00:00:00", "BILLBOARD_NET_AMT": 20000000, "EXPLAIN": "涨幅偏离"},
                    {"TRADE_DATE": "2026-12-15 00:00:00", "BILLBOARD_NET_AMT": -5000000, "EXPLAIN": "换手率"},
                    {"TRADE_DATE": "2026-12-14 00:00:00", "BILLBOARD_NET_AMT": 10000000, "EXPLAIN": "连板"},
                ]
            }
        }
        with patch.object(screener.urllib_request, "urlopen", return_value=_FakeResp(json.dumps(fake_payload))):
            brief = screener.fetch_stock_lhb_brief("002017", ref_date_iso="2026-12-15")
        self.assertNotIn("12-16", brief)
        self.assertIn("12-15", brief)
        self.assertIn("12-14", brief)
        self.assertIn("涨幅偏离 / 换手率", brief)


class TestServerSecurityAndConcurrency(unittest.TestCase):
    def test_ssrf_url_validation_and_log_sanitization(self) -> None:
        with self.assertRaises(ValueError):
            security.validate_outbound_url("file:///etc/passwd", allow_http=True)
        with self.assertRaises(ValueError):
            security.validate_outbound_url("http://169.254.169.254/latest/meta-data/", allow_http=True, allow_private=True)
        with self.assertRaises(ValueError):
            security.validate_outbound_url("https://127.0.0.1/hook", allow_private=False)
        with self.assertRaises(ValueError):
            security.validate_outbound_url("https://evil.example/hook", allowed_hosts=security.FEISHU_HOSTS)
        with self.assertRaises(ValueError):
            security.validate_outbound_url("https://user:pass@open.feishu.cn/open-apis/bot/v2/hook/abc")
        self.assertEqual(
            security.validate_outbound_url("https://open.feishu.cn/open-apis/bot/v2/hook/abc", allowed_hosts=security.FEISHU_HOSTS),
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
        )
        sanitized = security.sanitize_text_for_log("Bearer sk-secret123 https://api.day.app/MYSECRETKEY/?token=xyz")
        self.assertNotIn("sk-secret123", sanitized)
        self.assertNotIn("MYSECRETKEY", sanitized)
        self.assertNotIn("xyz", sanitized)

    def test_windows_toast_no_powershell_injection(self) -> None:
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            return object()

        logger = watcher.setup_logging()
        malicious = "hello'; $(calc.exe); \""
        with patch.object(watcher.os, "name", "nt"), patch.object(watcher.subprocess, "Popen", side_effect=fake_popen):
            watcher.notify_windows_toast(malicious, malicious, logger)
        script = captured["cmd"][-1]
        self.assertNotIn("calc.exe", script)
        self.assertIn("$env:NGA_TOAST_TITLE", script)
        self.assertEqual(captured["env"]["NGA_TOAST_TITLE"], malicious)

    def test_channel_business_error_detection_in_send_notifications(self) -> None:
        logger = watcher.setup_logging()
        cases = [
            ("bark", {"bark_url": "https://api.day.app/demo"}, {"code": 400, "message": "bad key"}),
            ("feishu", {"feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"}, {"code": 19024, "msg": "sign fail"}),
            ("dingtalk", {"dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=x"}, {"errcode": 310000, "errmsg": "kw"}),
            ("wecom", {"wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"}, {"errcode": 93000, "errmsg": "bad"}),
            ("pushplus", {"pushplus_token": "tok123"}, {"code": 999, "msg": "token invalid"}),
        ]
        for ch_name, notify_cfg, resp_obj in cases:
            with patch.object(watcher.urllib_request, "urlopen", return_value=_FakeResp(json.dumps(resp_obj))):
                sent = watcher.send_notifications("测试", "正文", "https://bbs.nga.cn/read.php?tid=1", notify_cfg, logger)
            self.assertEqual(sent, [], msg=f"渠道 {ch_name} 返回业务错误时不应计入 sent")

    def test_nga_html_parser_embedded_table_and_unicode_author(self) -> None:
        html = (
            "<title>测试楼</title>"
            'commonui.userInfo.setAll({"150058":{"uid":150058,"username":"\\u963f\\u72fc"}});'
            "<tr id='post1strow1'>"
            "<a id='pid9001Anchor'></a>"
            "<span id='postdate1' title='reply time'>2026-12-21 10:00</span>"
            "<a id='postauthor1' href='nuke.php?func=ucp&uid=150058'></a>"
            "<span id='postcontent1' class='postcontent ubbcode'>"
            "[quote]引用[quote]嵌套引用[/quote]尾巴[/quote]"
            "正文开始<table><tr><td>表格数据</td></tr></table><span>内嵌标签</span>正文结尾"
            "</span></td></tr>"
            "<tr id='post1strow2'>"
            "<a id='pid9002Anchor'></a>"
            "<span id='postdate2' title='reply time'>2026-12-21 10:05</span>"
            "<a id='postauthor2' href='nuke.php?func=ucp&uid=150058'></a>"
            "<span id='postcontent2' class='postcontent ubbcode'>第二条</span></td></tr>"
        )
        res = watcher.parse_nga_html(html.encode("gb18030"), tid=47288722, target_author_id=150058)
        self.assertEqual(len(res.posts), 2)
        self.assertEqual(res.posts[0].author_name, "阿狼")
        self.assertIn("正文开始", res.posts[0].body_text)
        self.assertIn("正文结尾", res.posts[0].body_text)
        self.assertNotIn("嵌套引用", res.posts[0].body_text)


class TestWebUiSecurityFixes(unittest.TestCase):
    def setUp(self) -> None:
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
        self.raw_opener = urllib_request.build_opener(urllib_request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.manager.close()
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _call(
        self,
        path: str,
        method: str = "GET",
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
        use_cookie: bool = True,
    ) -> tuple[int, dict, dict[str, str]]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        hdrs = dict(headers or {})
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib_request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        op = self.opener if use_cookie else self.raw_opener
        try:
            with op.open(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.startswith("{") else {"raw": raw}), dict(resp.headers.items())
        except urllib_error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw.startswith("{") else {"raw": raw}), dict(exc.headers.items())

    def test_api_token_scope_csrf_headers_and_xss_removal(self) -> None:
        # 1. HTML 安全响应头 & 移除内联 onclick XSS
        code, body, hdrs = self._call("/", use_cookie=False)
        self.assertEqual(code, 200)
        self.assertIn("Content-Security-Policy", hdrs)
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertNotIn("unsafe-inline", hdrs["Content-Security-Policy"])
        self.assertNotIn("onclick", body["raw"])

        # 2. 登录并获取 api_token
        code, _, _ = self._call("/api/login", "POST", {"password": "secret123"})
        self.assertEqual(code, 200)
        token = self.manager.get_api_token()
        self.assertTrue(token)

        # 3. api_token 允许访问同步路由，但严禁访问管理员路由（返回 403）
        code, _, _ = self._call("/api/sync/poll", headers={"X-API-Token": token}, use_cookie=False)
        self.assertEqual(code, 200)
        for admin_path, method in (
            ("/api/config", "GET"),
            ("/api/stop", "POST"),
            ("/api/start", "POST"),
            ("/api/token/rotate", "POST"),
        ):
            code, _, _ = self._call(
                admin_path,
                method,
                {} if method == "POST" else None,
                headers={"X-API-Token": token},
                use_cookie=False,
            )
            self.assertEqual(code, 403, msg=f"api_token 不应访问 {method} {admin_path}")

        # 4. CSRF 跨站 Origin / Sec-Fetch-Site 被拦截
        code, _, _ = self._call("/api/stop", "POST", {}, headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        code, _, _ = self._call("/api/stop", "POST", {}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(code, 403)

    def test_config_ssrf_ai_key_clear_password_rotation_and_sync_409(self) -> None:
        self._call("/api/login", "POST", {"password": "secret123"})
        # 1. 保存含合法 AI key 的配置
        cfg = self.manager.get_editable_config()
        cfg["ai"]["base_url"] = "https://api.deepseek.com/v1"
        cfg["ai"]["api_key"] = "sk-original-secret"
        code, _, _ = self._call("/api/config", "POST", cfg)
        self.assertEqual(code, 200)

        # 2. 拒绝 SSRF webhook 与非法标的代码
        bad_cfg = self.manager.get_editable_config()
        bad_cfg["notify"]["feishu_webhook"] = "http://169.254.169.254/latest/meta-data/"
        code, _, _ = self._call("/api/config", "POST", bad_cfg)
        self.assertEqual(code, 400)

        bad_code_cfg = self.manager.get_editable_config()
        bad_code_cfg["features"]["market_quote_codes"] = "not_a_stock"
        code, _, _ = self._call("/api/config", "POST", bad_code_cfg)
        self.assertEqual(code, 400)

        # 3. 修改 ai.base_url 且不重新输入 api_key 时，旧 key 自动清空防外泄
        changed_base = self.manager.get_editable_config()
        changed_base["ai"]["base_url"] = "https://api.openai.com/v1"
        changed_base["ai"]["api_key"] = ""
        code, _, _ = self._call("/api/config", "POST", changed_base)
        self.assertEqual(code, 200)
        self.assertEqual(self.manager.get_editable_config()["ai"]["api_key"], "")

        # 盯盘专用的接口单独存，换哪一边的地址就只清哪一边的 key
        both = self.manager.get_editable_config()
        both["ai"].update({"api_key": "sk-usual", "live_base_url": "https://api.fireworks.ai/inference/v1", "live_api_key": "fw-live", "live_model": "m"})
        self.assertEqual(self._call("/api/config", "POST", both)[0], 200)
        moved = self.manager.get_editable_config()
        moved["ai"]["live_base_url"] = "https://example.com/v1"
        self.assertEqual(self._call("/api/config", "POST", moved)[0], 200)
        got = self.manager.get_editable_config()["ai"]
        self.assertEqual((got["api_key"], got["live_api_key"], got["live_model"]), ("sk-usual", "", "m"))
        moved["ai"]["live_base_url"] = "http://169.254.169.254/v1"
        self.assertEqual(self._call("/api/config", "POST", moved)[0], 400)
        self.assertEqual(self._call("/api/config", "POST", {**cfg, "ai": {"enabled": False}})[0], 200)
        self.assertEqual(self.manager.get_editable_config()["ai"]["live_model"], "m", "没带上的不动")

        # 4. base_rev == 0 遇到 cur_rev > 0 返回 409 冲突
        token = self.manager.get_api_token()
        code, res1, _ = self._call(
            "/api/sync/state",
            "POST",
            {"base_rev": 0, "state": {"holdings": [{"code": "sh588170", "shares": 1000, "cost_price": 0.8}]}},
            headers={"X-API-Token": token},
            use_cookie=False,
        )
        self.assertEqual(code, 200)
        self.assertEqual(res1["revision"], 1)
        code, res2, _ = self._call(
            "/api/sync/state",
            "POST",
            {"base_rev": 0, "state": {"holdings": []}},
            headers={"X-API-Token": token},
            use_cookie=False,
        )
        self.assertEqual(code, 409)
        self.assertEqual(res2["revision"], 1)

        # 5. 单独轮换 api_token 生效
        code, rot, _ = self._call("/api/token/rotate", "POST", {})
        self.assertEqual(code, 200)
        new_token = rot["api_token"]
        self.assertNotEqual(new_token, token)
        code, _, _ = self._call("/api/sync/poll", headers={"X-API-Token": token}, use_cookie=False)
        self.assertEqual(code, 401)
        code, _, _ = self._call("/api/sync/poll", headers={"X-API-Token": new_token}, use_cookie=False)
        self.assertEqual(code, 200)

        # 6. 修改登录密码后旧 Cookie 与旧 api_token 全部失效
        pw_cfg = self.manager.get_editable_config()
        pw_cfg["web"]["new_password"] = "newpass456"
        code, _, _ = self._call("/api/config", "POST", pw_cfg)
        self.assertEqual(code, 200)
        code, _, _ = self._call("/api/config", "GET")
        self.assertEqual(code, 401)
        code, _, _ = self._call("/api/sync/poll", headers={"X-API-Token": new_token}, use_cookie=False)
        self.assertEqual(code, 401)

    def test_domain_partitioned_state_merge_preserves_watcher_cursor(self) -> None:
        watcher_state = {"last_pid": 500, "last_page": 12, "sentinel": {"prev_price": 0.8}, "screener": {}}
        with self.manager._lock:
            self.manager.state = dict(watcher_state)
            stale_screener_copy = {"last_pid": 100, "last_page": 2, "screener": {"last_trade_date": "2026-12-21"}}
            self.manager._merge_state_locked("screener", stale_screener_copy)
            self.assertEqual(self.manager.state["last_pid"], 500)
            self.assertEqual(self.manager.state["screener"]["last_trade_date"], "2026-12-21")


class TestDesktopFixes(unittest.TestCase):
    def test_hotkey_headless_and_sync_empty_column_alignment(self) -> None:
        self.assertIsNotNone(parse_hotkey("Alt+Space"))

        # Tab 制表符空列不得合并导致后续列左移
        text = "代码\t名称\t持仓\t可用\t成本价\n588170\t科创半导体\t10000\t\t0.812"
        items, errs = parse_holdings_text(text)
        self.assertEqual(errs, [])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].code, "sh588170")
        self.assertEqual(items[0].shares, 10000.0)
        self.assertAlmostEqual(items[0].cost, 0.812, places=3)

    def test_store_backup_strips_token_and_ledger_recovers_from_bak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            store = Store(d)
            store.config.settings.cloud_token = "super-secret-token"
            store.add_cash_entry(DEPOSIT, 10000.0)
            store.trade("sh588170", "buy", 0.80, 1000, 1.0, name="科创半导体")

            # 1. export_backup 默认剥离明文 cloud_token
            bak = d / "export.json"
            store.export_backup(bak)
            exported = json.loads(bak.read_text(encoding="utf-8"))
            self.assertEqual(exported["portfolio"]["settings"]["cloud_token"], "")

            # 2. import_backup 校验损坏内部结构，不覆盖现存文件
            corrupt = d / "corrupt.json"
            corrupt.write_text(json.dumps({"portfolio": {}, "ledger": {"entries": "not-a-list"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                store.import_backup(corrupt)
            self.assertEqual(len(store.holdings), 1)

            # 3. ledger.json 损坏时自动从 .bak.json 恢复且不覆盖有效备份
            store.ledger.save()
            self.assertTrue((d / "ledger.bak.json").exists())
            (d / "ledger.json").write_text("{corrupt json", encoding="utf-8")
            recovered = Ledger(d / "ledger.json")
            self.assertEqual(len(recovered.entries), 2)
            self.assertTrue((d / "ledger.bak.json").exists())

    def test_sync_bridge_preserves_multi_alerts_unknown_cash_and_today_trades(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td))
            store.trade("sh588170", "buy", 0.80, 1000, 0.5, name="科创半导体")
            store.config.alerts = [
                PriceAlert(code="sh588170", low_price=0.76, high_price=None, enabled=True),
                PriceAlert(code="sh588170", low_price=None, high_price=0.85, enabled=True),
            ]
            payload = build_local_sync_state(store, primary_symbol="sh588170")
            self.assertIsNone(payload["cash_available"])
            self.assertEqual(len(payload["alerts"]), 1)
            self.assertEqual(payload["alerts"][0]["low_price"], 0.76)
            self.assertEqual(payload["alerts"][0]["high_price"], 0.85)

            # 云端仅微调成本且包含 stop_loss，应用后应保留本地当日买入流水并持久化 cloud_stop_loss
            remote = {
                "revision": 2,
                "primary_symbol": "sh588170",
                "cash_available": None,
                "cash_known": False,
                "box_low": 0.77,
                "box_high": 0.84,
                "stop_loss": 0.74,
                "holdings": [
                    {
                        "code": "sh588170",
                        "name": "科创半导体",
                        "shares": 1000.0,
                        "cost_price": 0.802,
                    }
                ],
                "alerts": [],
            }
            changed, _summary = apply_remote_sync_state(store, remote)
            self.assertTrue(changed)
            self.assertEqual(store.config.settings.cloud_stop_loss, 0.74)
            self.assertTrue(any(e.kind == BUY for e in store.ledger.entries))
            h = store.find("sh588170")
            self.assertIsNotNone(h)
            self.assertAlmostEqual(h.today_buy_shares, 1000.0, places=2)

    def test_alerts_skip_stale_and_suspended_quotes_and_account_negative_assets(self) -> None:
        today = get_today_str()
        eng = AlertEngine()
        alerts = [PriceAlert(code="sh588170", low_price=0.78, high_price=0.85, enabled=True)]
        stale_q = _mk_quote("sh588170", "科创半导体", 0.75, 0.80, volume=1000, date="2020-01-01")
        susp_q = _mk_quote("sh588170", "科创半导体", 0.75, 0.80, volume=0, is_suspended=True, date=today)
        self.assertEqual(eng.evaluate({"sh588170": stale_q}, alerts, today=today), [])
        self.assertEqual(eng.evaluate({"sh588170": susp_q}, alerts, today=today), [])
        live_q = _mk_quote("sh588170", "科创半导体", 0.75, 0.80, volume=1000, date=today)
        self.assertEqual(len(eng.evaluate({"sh588170": live_q}, alerts, today=today)), 1)

        mw = MoveWatcher()
        mw._limits.add(("sh588170", "up"))
        mw.reset()
        self.assertEqual(mw._limits, set())

        vw = VolumeInflectionWatcher()
        self.assertEqual(vw.check_market(None), [])
        s1 = MarketVolumeSnapshot(
            total_amount=1e12,
            prev_same_amount=9e11,
            est_full_amount=1.2e12,
            delta_amount=1e11,
            delta_pct=11.0,
            slot=60,
            is_closed=False,
            vol_trend="expand",
            vol_trend_label="放量",
            vol_trend_ratio=1.3,
        )
        s2 = MarketVolumeSnapshot(
            total_amount=1.1e12,
            prev_same_amount=9.5e11,
            est_full_amount=1.3e12,
            delta_amount=1.5e11,
            delta_pct=15.0,
            slot=65,
            is_closed=False,
            vol_trend="expand_strong",
            vol_trend_label="持续放量",
            vol_trend_ratio=1.5,
        )
        self.assertEqual(vw.check_market(s1, now=100.0), [])
        self.assertEqual(vw.check_market(s2, now=105.0), [])

        # total_assets <= 0 时仓位权重不出现负值，且 WITHDRAW 正确设置 cash_known / principal_known
        st = replay(
            [
                Entry(id="1", time=f"{today} 09:30:00", kind=POS_SET, code="sh588170", shares=1000, price=0.80),
                Entry(id="2", time=f"{today} 09:31:00", kind=WITHDRAW, amount=5000.0),
            ],
            today=today,
        )
        self.assertTrue(st.cash_known)
        self.assertTrue(st.principal_known)
        q = _mk_quote("sh588170", "科创半导体", 0.80, 0.80, volume=1000, date=today)
        view = build_view(st, {"sh588170": q})
        self.assertLessEqual(view.total_assets, 0.0)
        self.assertAlmostEqual(view.weights["sh588170"], 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
