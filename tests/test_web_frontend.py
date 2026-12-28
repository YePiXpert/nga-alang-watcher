"""网页后台：静态资源交付、安全约束、轻量轮询接口与桌面协同数据的契约测试。"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import error as urllib_error
from urllib import request as urllib_request

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

import watcher  # noqa: E402
import web_ui  # noqa: E402
from core import market_data  # noqa: E402
from server import web_static  # noqa: E402

STATIC = _REPO / "server" / "static"
SNAPSHOT = {
    "updated_at": "2026-12-22 14:30:00",
    "symbol": {"code": "sh588170", "short_code": "588170", "name": "科创半导体ETF华夏", "price": 0.754, "chg_pct": -5.87},
    "index": {"code": "sh000001", "short_code": "000001", "name": "上证指数", "price": 3603.06, "chg_pct": -0.58},
    "gauge": {"code": "sz300308", "short_code": "300308", "name": "中际旭创", "price": 401.43, "chg_pct": -9.91},
    "position": {"shares": 1000, "cost_price": 0.8, "pos_pct": 100.0, "total_assets": 754.0, "total_market_value": 754.0},
    "targets": {"stop_loss": 0.753, "box_low": 0.766, "box_high": 0.831},
    "regime": {"effective_state": "RISK", "state_label": "高危防守"},
    "alerts_today": [],
}


class _NoRedirect(urllib_request.HTTPErrorProcessor):
    """304 与 4xx 都当作普通响应返回，便于断言。"""

    def http_response(self, request, response):  # noqa: ANN001
        return response

    https_response = http_response


class TestWebFrontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cfg = watcher.default_config()
        cfg["web"]["password"] = "secret123"
        cfg["web"]["auto_start"] = False
        cfg["sentinel"].update({"levels_auto": False, **SNAPSHOT["targets"]})
        watcher.save_config(base / "config.json", cfg)
        cls.manager = web_ui.MonitorManager(base, base / "config.json")
        cls.manager.sentinel_snapshot = json.loads(json.dumps(SNAPSHOT))
        cls.manager.latest_nightly_review = {
            "date": "2026-12-22", "generated_at": "2026-12-22 20:30:00", "content": "【一、结论】\n情景A：减仓\n1. 跌破 3600",
        }
        cls.server = web_ui.create_server(cls.manager, "127.0.0.1", 0)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.opener = urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirect())
        _, hdrs, _ = cls.fetch("/api/login", method="POST", payload={"password": "secret123"})
        cls.cookie = {"Cookie": hdrs["Set-Cookie"].split(";", 1)[0]}
        cls.token = {"X-API-Token": cls.manager.get_api_token()}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.manager.close()
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    @classmethod
    def fetch(cls, path, headers=None, method="GET", payload=None):  # noqa: ANN001
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        hdrs = {"Content-Type": "application/json"} if data is not None else {}
        hdrs.update(headers or {})
        req = urllib_request.Request(cls.base_url + path, data=data, headers=hdrs, method=method)
        with cls.opener.open(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()

    def get_json(self, path, **kw):  # noqa: ANN001, ANN003
        code, _, raw = self.fetch(path, **kw)
        return code, json.loads(raw)

    # ---------------------------------------------------------------- 静态资源

    def test_page_has_strict_csp_and_no_inline_code(self) -> None:
        code, hdrs, raw = self.fetch("/")
        html = raw.decode("utf-8")
        self.assertEqual(code, 200)
        csp = hdrs["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe", csp)
        self.assertEqual(hdrs["X-Frame-Options"], "DENY")
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", html), "页面里不能有内联脚本")
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html), "页面里不能有内联事件")
        self.assertIsNone(re.search(r"\sstyle\s*=|<style", html), "页面里不能有内联样式")
        self.assertNotIn("{{", html, "静态资源占位符必须全部替换")

    def test_every_referenced_asset_is_served_and_cached(self) -> None:
        _, _, raw = self.fetch("/")
        urls = set(re.findall(r'"(/static/[^"]+)"', raw.decode("utf-8")))
        self.assertGreaterEqual(len(urls), 10)
        manifest = next(u for u in urls if u.endswith(".webmanifest"))
        _, _, body = self.fetch(manifest)
        icons = [i["src"] for i in json.loads(body)["icons"]]
        self.assertTrue(icons)
        for url in sorted(urls | set(icons)):
            code, hdrs, body = self.fetch(url)
            self.assertEqual(code, 200, msg=url)
            self.assertTrue(body, msg=url)
            self.assertRegex(url, r"\.[0-9a-f]{12}\.\w+$", "地址要带内容哈希，更新后浏览器才会取新文件")
            self.assertIn("immutable", hdrs["Cache-Control"], msg=url)
            self.assertEqual(hdrs["X-Content-Type-Options"], "nosniff")
        self.assertIn("text/javascript", self.fetch(next(u for u in urls if u.endswith(".js")))[1]["Content-Type"])

    def test_page_is_revalidated_and_compressed(self) -> None:
        _, hdrs, plain = self.fetch("/")
        self.assertEqual(hdrs["Cache-Control"], "no-cache")
        code, h304, body = self.fetch("/", headers={"If-None-Match": hdrs["ETag"]})
        self.assertEqual((code, body), (304, b""))
        self.assertEqual(h304["ETag"], hdrs["ETag"])
        _, hgz, packed = self.fetch("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(hgz["Content-Encoding"], "gzip")
        self.assertEqual(gzip.decompress(packed), plain)

    def test_nothing_outside_the_bundle_is_reachable(self) -> None:
        for path in ("/static/", "/static/nope.js", "/static/../config.json", "/static/%2e%2e/config.json", "/static/app.css", "/static/js/core.js"):
            code, _, body = self.fetch(path)
            self.assertEqual(code, 404, msg=path)
            self.assertNotIn(b"secret123", body)

    def test_missing_static_directory_reports_instead_of_crashing(self) -> None:
        with patch.object(web_static, "get_bundle", side_effect=ValueError("静态资源不存在：index.html")):
            code, body = self.get_json("/")
            self.assertEqual(code, 500)
            self.assertIn("server/static", body["message"])
        self.assertEqual(self.fetch("/api/health")[0], 200)
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("{{static:a.js}}", encoding="utf-8")
            with self.assertRaises(ValueError):
                web_static.load_bundle(Path(d))

    def test_scripts_never_build_markup_from_strings(self) -> None:
        # 论坛昵称、发言与 AI 输出都是外部内容，只能以文本节点写入页面
        banned = re.compile(r"\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML|document\.write|\beval\(|new Function|srcdoc")
        files = sorted((STATIC / "js").glob("*.js"))
        self.assertGreaterEqual(len(files), 7)
        for f in files:
            hit = banned.search(f.read_text(encoding="utf-8"))
            self.assertIsNone(hit, msg=f"{f.name}: {hit.group(0) if hit else ''}")

    def test_scripts_only_use_ids_that_exist(self) -> None:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        ids = re.findall(r'\bid="([\w-]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), "页面里 id 不能重复")
        created = {"popNext", "logBox"}  # 由脚本创建
        for f in (STATIC / "js").glob("*.js"):
            for name in re.findall(r"\$\('([\w-]+)'\)", f.read_text(encoding="utf-8")):
                self.assertIn(name, set(ids) | created, msg=f"{f.name} 引用了不存在的 #{name}")

    def test_every_tab_has_a_page_and_an_icon(self) -> None:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        tabs = re.findall(r'<a href="#/(\w+)" data-nav="(\w+)"><svg class="icon" data-icon="(\w+)"', html)
        self.assertEqual([t for t in tabs if len(set(t)) != 1], [])
        names = [t[0] for t in tabs]
        self.assertEqual(sorted(names), sorted(re.findall(r'<section data-view="(\w+)"', html)))
        scripts = "\n".join(f.read_text(encoding="utf-8") for f in (STATIC / "js").glob("*.js"))
        for name in names:
            self.assertRegex(scripts, rf"App\.views\.{name} = \{{", msg=name)
            self.assertRegex(scripts, rf"\n    {name}: '", msg=f"{name} 没有图标")

    def test_the_chart_counts_minutes_like_the_server(self) -> None:
        js = (STATIC / "js" / "alangday.js").read_text(encoding="utf-8")
        last = re.search(r"const LAST = (\d+);", js).group(1)
        marks = re.findall(r"\[(\d+|LAST), '([\d:]+)", re.search(r"const TIMES = (.+);", js).group(1))
        self.assertEqual(len(marks), 5)
        self.assertEqual([int(last if s == "LAST" else s) for s, _ in marks], [market_data.hhmm_to_slot(c) for _, c in marks])

    def test_settings_form_covers_real_config_keys(self) -> None:
        js = (STATIC / "js" / "settings.js").read_text(encoding="utf-8")
        cfg = self.manager.get_editable_config()
        for path in re.findall(r"\b(?:f|n|sw)\(C, '([\w.]+)'", js):
            if path == "web.new_password":
                continue
            node = cfg
            for part in path.split("."):
                self.assertIn(part, node, msg=f"设置页字段 {path} 在服务器配置里不存在")
                node = node[part]
        known = set(self.manager.get_sentinel_config()) | {"screener_enabled", "screener_push", "screener_time"}
        for key in re.findall(r"\b(?:f|n|sw)\(S, '(\w+)'", js):
            self.assertIn(key, known, msg=f"设置页字段 {key} 在哨兵配置里不存在")

    # ---------------------------------------------------------------- 接口

    def test_admin_only_endpoints(self) -> None:
        for path in ("/api/pulse", "/api/posts", "/api/logs", "/api/crowd", "/api/sentinel", "/api/config"):
            self.assertEqual(self.fetch(path)[0], 401, msg=path)
            self.assertEqual(self.fetch(path, headers=self.token)[0], 403, msg=path)
            self.assertEqual(self.fetch(path, headers=self.cookie)[0], 200, msg=path)

    def test_pulse_is_small_and_revisions_follow_content(self) -> None:
        code, _, raw = self.fetch("/api/pulse", headers=self.cookie)
        self.assertEqual(code, 200)
        self.assertLess(len(raw), 4096, "心跳每 5 秒一次，必须保持轻量")
        pulse = json.loads(raw)
        for name in ("posts", "crowd", "sentinel", "config"):
            self.assertEqual(self.get_json(f"/api/{name}", headers=self.cookie)[1]["rev"], pulse["revs"][name], msg=name)

        post = {"pid": 7, "lou": 1, "timestamp": 1766380000, "post_date": "2026-12-22 10:00:00", "body_text": "测试", "is_preview": False}
        with patch.object(self.manager, "recent_posts", [post]):
            after = self.get_json("/api/pulse", headers=self.cookie)[1]
        self.assertNotEqual(after["revs"]["posts"], pulse["revs"]["posts"])
        self.assertEqual(after["revs"]["sentinel"], pulse["revs"]["sentinel"], "其他数据没变就不该重新下载")
        self.assertEqual(after["latest_post"], {"pid": 7, "timestamp": 1766380000})

    def test_ticker_uses_short_code_and_flags_the_stop(self) -> None:
        tick = self.get_json("/api/pulse", headers=self.cookie)[1]["ticker"]
        self.assertEqual((tick["symbol"]["short"], tick["symbol"]["digits"]), ("588170", 3))
        self.assertEqual(tick["index"]["digits"], 2)
        self.assertEqual(tick["alert"]["message"], "距止损价 0.753 仅 0.13%")
        broken = json.loads(json.dumps(SNAPSHOT))
        broken["symbol"]["price"] = 0.74
        with patch.object(self.manager, "sentinel_snapshot", broken):
            tick = self.get_json("/api/pulse", headers=self.cookie)[1]["ticker"]
        self.assertEqual(tick["alert"]["message"], "已跌破止损价 0.753")

    def test_every_page_says_what_the_ai_says(self) -> None:
        with patch.object(self.manager.alang, "brief", return_value={"t": "可以买", "buy": "没到"}):
            self.assertIsNone(self.get_json("/api/pulse", headers=self.cookie)[1]["ticker"]["wolf"], "没打开就不提")
            with patch.dict(self.manager.cfg, {"alang_ai": {"enabled": True, "push": True}}):
                self.assertEqual(self.get_json("/api/pulse", headers=self.cookie)[1]["ticker"]["wolf"], {"t": "可以买", "buy": "没到"})

    def test_the_chart_of_a_day_is_admin_only(self) -> None:
        path = "/api/alang/day?date=2026-12-23"
        with patch.object(self.manager.alang, "day", return_value={"date": "2026-12-23"}) as day:
            self.assertEqual([self.fetch(path, headers=h)[0] for h in ({}, self.token)], [401, 403])
            day.assert_not_called()
            self.assertEqual(self.get_json(path, headers=self.cookie), (200, {"ok": True, "day": {"date": "2026-12-23"}}))
            self.assertEqual(day.call_args.args[1], "2026-12-23")
            self.assertEqual(self.fetch("/api/alang/day", headers=self.cookie)[0], 200)
            self.assertEqual(day.call_args.args[1], "")

    def test_large_payloads_are_compressed_but_secrets_are_not(self) -> None:
        gz = {**self.cookie, "Accept-Encoding": "gzip"}
        _, hdrs, raw = self.fetch("/api/sentinel", headers=gz)
        self.assertEqual(hdrs.get("Content-Encoding"), "gzip")
        sent = json.loads(gzip.decompress(raw))["sentinel"]
        self.assertTrue(sent["key_levels"]["levels"])
        self.assertEqual(sent["position_gauge"]["over_pct"], 70.0)
        self.assertEqual([b["type"] for b in sent["nightly_review"]["blocks"]], ["h", "p", "li"])
        _, hdrs, _ = self.fetch("/api/config", headers=gz)
        self.assertNotIn("Content-Encoding", hdrs, "含密钥的响应不压缩")

    def test_rejected_save_leaves_nothing_behind(self) -> None:
        before = self.manager.get_editable_config()
        bad = {"nga_uid": "1", "nga_cid": "2", "mute_chat_push": True, "tid": 999, "notify": {"feishu_webhook": "http://169.254.169.254/x"}}
        code, body = self.get_json("/api/config", method="POST", payload=bad, headers=self.cookie)
        self.assertEqual(code, 400)
        self.assertTrue(body["message"])
        self.assertEqual(self.manager.get_editable_config(), before)

        sent = self.manager.get_sentinel_config()
        code, _ = self.get_json("/api/sentinel/config", method="POST", payload={"cost_price": 0.5, "symbol": "不是代码"}, headers=self.cookie)
        self.assertEqual(code, 400)
        self.assertEqual(self.manager.get_sentinel_config(), sent)

    def test_partial_save_only_touches_sent_fields(self) -> None:
        before = self.manager.get_sentinel_config()
        code, body = self.get_json("/api/sentinel/config", method="POST", payload={"box_low": 0.7}, headers=self.cookie)
        self.assertEqual(code, 200)
        after = body["sentinel"]["config"]
        self.assertEqual(after["box_low"], 0.7)
        ignore = {"box_low", "sync_revision", "sync_updated_at", "sync_source"}
        self.assertEqual({k: v for k, v in after.items() if k not in ignore}, {k: v for k, v in before.items() if k not in ignore})

    # ---------------------------------------------------------------- 桌面协同

    def test_desktop_token_can_refresh_crowd_but_not_manage(self) -> None:
        with patch.object(self.manager, "refresh_crowd_now", return_value=(True, "已刷新", {"posts": []})) as mock:
            code, body = self.get_json("/api/crowd/refresh", method="POST", payload={}, headers=self.token)
        self.assertEqual((code, body["ok"]), (200, True))
        mock.assert_called_once()
        for path in ("/api/crowd/watch-author", "/api/config", "/api/sentinel/config", "/api/stop", "/api/test-notify"):
            self.assertEqual(self.fetch(path, method="POST", payload={}, headers=self.token)[0], 403, msg=path)

    def test_hub_carries_market_view_for_desktop(self) -> None:
        code, hub = self.get_json("/api/sync/hub", headers=self.token)
        self.assertEqual(code, 200)
        market = hub["market"]
        self.assertEqual(set(market), {"key_levels", "position_gauge", "alert", "position", "quotes"})
        self.assertEqual([q["name"] for q in market["quotes"]], ["上证指数", "中际旭创"])
        self.assertEqual(market["alert"]["label"], "止损价")


if __name__ == "__main__":
    unittest.main()
