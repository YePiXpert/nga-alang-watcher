"""出站请求的错误状态与重定向：用真实的本地 HTTP 服务验证，不 mock urlopen。

自建 opener 若漏掉 ``HTTPErrorProcessor``，4xx/5xx 会被当成正常响应，mock 掉 urlopen 的测试发现不了。
"""

from __future__ import annotations

import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib import error as urllib_error
from urllib import request as urllib_request

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "desktop"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import watcher  # noqa: E402
import web_ui  # noqa: E402
from app import cloud_client  # noqa: E402
from server import security  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict[str, str]]] = []

    def _reply(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        code = int(self.path.strip("/").split("/")[0] or 200)
        body = json.dumps({"ok": code < 400, "message": f"状态 {code}"}).encode("utf-8")
        if self.path.endswith("/html"):
            body = b"<html><h1>502 Bad Gateway</h1></html>"
        if self.path.endswith("/slow"):
            time.sleep(0.5)  # 客户端这时已经等不及断开，不用再回
            self.close_connection = True
            return
        self.send_response(code)
        if code == 302:
            self.send_header("Location", "/200/after-redirect")
        if "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _reply

    def log_message(self, *args) -> None:  # noqa: ANN002
        return None


class TestHttpErrors(unittest.TestCase):
    def setUp(self) -> None:
        _Handler.seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _open(self, path: str):  # noqa: ANN202
        req = urllib_request.Request(self.base + path)
        return security.safe_urlopen(req, timeout=3, allow_http=True, allow_private=True)

    def test_server_helper_raises_on_error_status_and_follows_safe_redirects(self) -> None:
        for code in (401, 403, 429, 502):
            with self.assertRaises(urllib_error.HTTPError) as ctx:
                self._open(f"/{code}")
            self.assertEqual(ctx.exception.code, code)
            self.assertIn(f"状态 {code}", security.extract_http_error_detail(ctx.exception))
        with self._open("/302") as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(_Handler.seen[-1][0], "/200/after-redirect")

    def test_server_helper_redirect_rules(self) -> None:
        handler = security._SafeRedirectHandler(allow_http=True, allow_private=True)
        req = urllib_request.Request(
            "https://a.example/v1", headers={"Authorization": "Bearer k", "X-API-Token": "tok", "Accept": "x"}
        )
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/")
        with mock.patch.object(security.socket, "getaddrinfo", return_value=[]):
            moved = handler.redirect_request(req, None, 302, "Found", {}, "https://b.example/v1")
        self.assertEqual({k.lower() for k in moved.headers}, {"accept"}, "跨站重定向必须去掉密钥与令牌")

    def test_gateway_error_is_not_counted_as_sent(self) -> None:
        notify = {"bark_url": self.base + "/502/html"}
        log = logging.getLogger("test-http")
        with mock.patch.object(watcher.time, "sleep"), self.assertLogs(log, "WARNING") as logs:
            sent = watcher.send_notifications("t", "b", "", notify, log, level="timeSensitive")
        self.assertEqual(sent, [], "网关报错时不能算作已送达")
        self.assertEqual(len(_Handler.seen), 2, "强提醒遇到临时错误应当重试一次")
        self.assertIn("HTTP 502", logs.output[0])

    def test_desktop_client_reports_status_reason_and_reads_gzip(self) -> None:
        cli = cloud_client.CloudClient(self.base, "tok")
        self.assertEqual(cli._request("/200")["message"], "状态 200")
        self.assertEqual(_Handler.seen[-1][1]["accept-encoding"], "gzip")
        for code in (401, 409, 500):
            with self.assertRaises(cloud_client.CloudApiError) as ctx:
                cli._request(f"/{code}", method="POST", payload={})
            self.assertEqual((ctx.exception.status, str(ctx.exception)), (code, f"状态 {code}"))
        self.assertEqual(cli._request("/302")["message"], "状态 200")
        self.assertEqual(_Handler.seen[-1][1].get("x-api-token"), "tok", "同站重定向保留令牌")

    def test_desktop_client_explains_failures_in_plain_words(self) -> None:
        def reason(path: str, base: str = "", timeout: float = 3) -> str:
            with self.assertRaises(cloud_client.CloudApiError) as ctx:
                cloud_client.CloudClient(base or self.base, "tok")._request(path, timeout=timeout)
            return str(ctx.exception)

        self.assertEqual(reason("/502/html"), "服务器出错（502）")
        self.assertEqual(reason("/404/html"), "请求没有成功，检查地址（404）")
        self.assertIn("不是监控后台的数据", reason("/200/html"))
        self.assertIn("等待超时", reason("/200/slow", timeout=0.2))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed = f"http://127.0.0.1:{s.getsockname()[1]}"  # 占住端口但不监听
            text = reason("/200", base=closed, timeout=5)
        self.assertRegex(text, "拒绝连接|等待超时")
        for exc in (socket.gaierror(11001, "getaddrinfo failed"), ssl.SSLError("WRONG_VERSION_NUMBER"), ConnectionResetError(104, "reset")):
            self.assertNotRegex(cloud_client._plain_reason(urllib_error.URLError(exc)), "[A-Za-z]{6,}")
        self.assertEqual(cloud_client._plain_reason(ValueError("别的原因")), "别的原因")

    def test_desktop_client_redirect_rules(self) -> None:
        handler = cloud_client._SafeCloudRedirectHandler()
        req = urllib_request.Request("https://a.example/api", headers={"X-API-Token": "tok"})
        moved = handler.redirect_request(req, None, 302, "Found", {}, "https://b.example/api")
        self.assertNotIn("x-api-token", {k.lower() for k in moved.headers}, "跨站重定向必须去掉令牌")
        with self.assertRaises(cloud_client.CloudApiError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://a.example/api")


class TestDesktopConflict(unittest.TestCase):
    """手机上改过持仓之后，电脑推送旧版本必须得到冲突，而不是被当成同步成功。"""

    def test_stale_push_raises_409_with_newer_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = watcher.default_config()
            cfg["web"].update(password="secret123", auto_start=False)
            watcher.save_config(base / "config.json", cfg)
            manager = web_ui.MonitorManager(base, base / "config.json")
            server = web_ui.create_server(manager, "127.0.0.1", 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}"
                cli = cloud_client.CloudClient(url, manager.get_api_token())
                manager.update_sentinel_config({"position_shares": 3000})
                stale = cli.get_state()
                manager.update_sentinel_config({"position_shares": 2000})
                stale["cash_available"] = 1.0
                with self.assertRaises(cloud_client.CloudApiError) as ctx:
                    cli.push_state(stale, base_revision=stale["revision"])
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.payload["state"]["holdings"][0]["shares"], 2000)
                self.assertEqual(manager.get_sentinel_config()["position_shares"], 2000, "手机上的修改不能被覆盖")
                with self.assertRaises(cloud_client.CloudApiError) as ctx:
                    cloud_client.CloudClient(url, "expired").poll()
                self.assertEqual(ctx.exception.status, 401)
            finally:
                manager.close()
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
