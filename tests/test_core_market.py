import gzip
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import market_data


BEIJING_TZ = timezone(timedelta(hours=8))


class TestCoreMarketData(unittest.TestCase):
    def test_fetch_daily_kline_rows_ifzq_and_proxy_fallback(self) -> None:
        class _Resp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, exc_type, exc, tb) -> None:
                return None

        sample_rows = [["2026-12-16", "0.810", "0.821", "0.843", "0.806", "100000"]]
        seen: list[str] = []

        def ok_urlopen(req, timeout=6.0):
            seen.append(req.full_url)
            body = json.dumps({"code": 0, "data": {"sh588170": {"day": sample_rows}}}).encode("utf-8")
            return _Resp(body)

        with mock.patch.object(market_data.urllib_request, "urlopen", side_effect=ok_urlopen):
            rows = market_data.fetch_daily_kline_rows("sh588170", count=30)
        self.assertEqual(rows, sample_rows)
        self.assertTrue(seen[0].startswith("https://ifzq.gtimg.cn/appstock/app/fqkline/get"))
        self.assertNotIn("web.ifzq", seen[0])

        fb_urls: list[str] = []

        def fallback_urlopen(req, timeout=6.0):
            fb_urls.append(req.full_url)
            if "ifzq.gtimg.cn" in req.full_url:
                raise RuntimeError("501")
            body = ("=" + json.dumps({"code": 0, "data": {"sz000001": {"qfqday": sample_rows}}})).encode("utf-8")
            return _Resp(body)

        with mock.patch.object(market_data.urllib_request, "urlopen", side_effect=fallback_urlopen):
            rows_fb = market_data.fetch_daily_kline_rows("sz000001", count=30)
        self.assertEqual(rows_fb, sample_rows)
        self.assertEqual(len(fb_urls), 2)
        self.assertIn("proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get", fb_urls[1])

        # 主源只给当天一根时，历史改从备源拿；备源也不行，就先用这一根
        history = [["2026-12-15", "0.800", "0.811", "0.815", "0.799", "90000"]] + sample_rows

        def stub_urlopen(backup):
            def fake(req, timeout=6.0):
                if "proxy.finance.qq.com" not in req.full_url:
                    return _Resp(json.dumps({"code": 0, "data": {"pt01801223": {"day": sample_rows}}}).encode("utf-8"))
                if backup is None:
                    raise TimeoutError("down")
                return _Resp(json.dumps({"code": 0, "data": {"pt01801223": {"day": backup}}}).encode("utf-8"))

            return fake

        for backup, want in ((history, history), (None, sample_rows), ([], sample_rows)):
            with mock.patch.object(market_data.urllib_request, "urlopen", side_effect=stub_urlopen(backup)):
                self.assertEqual(market_data.fetch_daily_kline_rows("pt01801223", count=30), want)

    def test_ma55_snapshot_and_volume_trends(self) -> None:
        bars = [
            market_data.MinBar(
                time_str=f"20261216{10 + i // 4:02d}{(i % 4) * 15:02d}",
                open=1.0,
                close=1.0,
                high=1.005,
                low=0.995,
                volume=100.0,
            )
            for i in range(56)
        ]
        bars[-2].close = 1.000
        bars[-1].close = 1.012
        bars[-1].volume = 220.0
        snap = market_data.compute_ma55_snapshot(bars, period="m15", live_price=1.015)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.signal, "breakout_up")
        self.assertEqual(snap.signal_label, "放量突破15m55")

        # 两市昨日同窗口归一化量能拐点：昨日均速平稳，今日最近 5 分钟突然放量
        prev_slots = {s: float(s * 1e10) for s in range(0, 61)}
        prev_curve = market_data.DayVolumeCurve(date="2026-12-15", slot_amounts=prev_slots, full_amount=6e11)
        today_slots = {s: float(s * 0.9e10) for s in range(0, 36)}
        for s in range(36, 41):
            today_slots[s] = today_slots[35] + (s - 35) * 1.6e10
        kind, label, accel = market_data.compute_market_volume_trend(today_slots, prev_curve, 40)
        self.assertEqual(kind, "expand")
        self.assertEqual(label, "↗缩转放")
        self.assertIsNotNone(accel)

        # 个股分钟级放量拐点
        pts = []
        for i in range(25):
            vol = 100.0 if i < 20 else 240.0
            pts.append(
                market_data.IntradayPoint(
                    time_str=f"10:{10 + i:02d}",
                    price=10.0 + (0.01 * i),
                    volume=vol,
                    amount=vol * 1000.0,
                )
            )
        idata = market_data.IntradayData(code="sh600000", name="浦发", date="2026-12-16", prev_close=10.0, points=pts)
        tr = market_data.compute_stock_volume_trend(idata)
        self.assertIn(tr.kind, ("expand", "expand_up"))

    def test_etf_split_auto_switches_to_qfq_and_preserves_3dec_latest_bar(self) -> None:
        class _Resp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, exc_type, exc, tb) -> None:
                return None

        # 模拟 588170 1拆3：不复权出现 3.579 -> 1.192 跳变，前复权历史平滑但当日被截断为 2 位小数 0.75
        raw_split_rows = [
            ["2026-07-03", "3.500", "3.579", "3.600", "3.480", "100000"],
            ["2026-07-06", "1.212", "1.192", "1.220", "1.180", "300000"],
            ["2026-12-22", "0.798", "0.754", "0.809", "0.754", "500000"],
        ]
        qfq_rows = [
            ["2026-07-03", "1.167", "1.193", "1.200", "1.160", "100000"],
            ["2026-07-06", "1.212", "1.192", "1.220", "1.180", "300000"],
            ["2026-12-22", "0.80", "0.75", "0.81", "0.75", "500000"],
        ]
        calls: list[str] = []

        def fake_opener(req, timeout=6.0):
            calls.append(req.full_url)
            if ",qfq" in req.full_url:
                return _Resp(json.dumps({"code": 0, "data": {"sh588170": {"qfqday": qfq_rows}}}).encode("utf-8"))
            return _Resp(json.dumps({"code": 0, "data": {"sh588170": {"day": raw_split_rows}}}).encode("utf-8"))

        rows = market_data.fetch_daily_kline_rows("sh588170", count=160, opener=fake_opener)
        self.assertEqual(len(calls), 2)
        self.assertIn(",qfq", calls[1])
        # 拆股前历史使用 qfq（1.193 而非 3.579），最新日保留不复权 3 位小数（0.754 而非 0.75）
        self.assertEqual(rows[0][2], "1.193")
        self.assertEqual(rows[-1][2], "0.754")


class TestMarketHoliday(unittest.TestCase):
    """休市日看行情停在哪天。两家行情源和今天的日期都是假的，不联网。"""

    HOLIDAY, TRADING = "2027-01-01", "2027-01-04"

    def setUp(self) -> None:
        self.asked: list[str] = []
        self.stuck: dict[str, str] = {}  # 行情源 → 停在哪天；没写的就是取不到
        self.today = self.HOLIDAY
        market_data._HOLIDAY.update(day="", closed=None, again=0.0)
        self.addCleanup(market_data._HOLIDAY.update, day="", closed=None, again=0.0)
        for name, fake in (
            ("_today", lambda: self.today),
            ("fetch_quotes_tencent", lambda codes, timeout=0: self._quotes("腾讯")),
            ("fetch_quotes_sina", lambda codes, timeout=0: self._quotes("新浪")),
        ):
            patcher = mock.patch.object(market_data, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _quotes(self, source: str) -> dict:
        self.asked.append(source)
        if source not in self.stuck:
            raise OSError("断网")
        return {"sh000001": SimpleNamespace(date=self.stuck[source])}

    def closed(self, clock: str = "10:00", day: str = "") -> bool:
        return market_data.is_market_holiday(datetime.fromisoformat(f"{day or self.today} {clock}").replace(tzinfo=BEIJING_TZ))

    def test_a_trading_day_is_asked_about_once(self) -> None:
        self.today = self.TRADING
        self.stuck = {"腾讯": self.TRADING}
        self.assertEqual([self.closed(c) for c in ("09:35", "10:00", "14:30", "20:30")], [False] * 4)
        self.assertEqual(self.asked, ["腾讯"])

    def test_a_holiday_takes_both_sources_and_is_checked_again(self) -> None:
        self.stuck = {"腾讯": "2026-12-31", "新浪": "2026-12-31"}
        self.assertEqual([self.closed(), self.closed("20:30")], [True, True])
        self.assertEqual(self.asked, ["腾讯", "新浪"], "十分钟内不重复问")
        market_data._HOLIDAY["again"] = 0.0
        self.stuck["新浪"] = self.today
        self.assertFalse(self.closed(), "后来发现开市了，就改过来")

    def test_unsure_counts_as_open(self) -> None:
        for stuck in ({}, {"腾讯": "2026-12-31"}, {"新浪": "2026-12-31"}, {"腾讯": "2026-12-31", "新浪": self.HOLIDAY}, {"腾讯": "", "新浪": "2026-12-31"}, {"腾讯": "0000-00-00", "新浪": "0000-00-00"}):
            market_data._HOLIDAY.update(day="", closed=None, again=0.0)
            self.stuck = stuck
            with self.subTest(stuck=stuck):
                self.assertFalse(self.closed())

    def test_a_failed_recheck_does_not_change_the_answer(self) -> None:
        self.stuck = {"腾讯": "2026-12-31", "新浪": "2026-12-31"}
        self.assertTrue(self.closed())
        market_data._HOLIDAY["again"] = 0.0
        self.stuck = {}
        self.assertTrue(self.closed())

    def test_a_new_day_starts_over(self) -> None:
        self.stuck = {"腾讯": "2026-12-31", "新浪": "2026-12-31"}
        self.assertTrue(self.closed())
        self.today = self.TRADING
        self.stuck = {"腾讯": self.TRADING}
        self.assertFalse(self.closed())

    def test_does_not_ask_when_quotes_cannot_tell(self) -> None:
        self.stuck = {"腾讯": "2026-12-31", "新浪": "2026-12-31"}
        self.assertFalse(self.closed("09:34"), "刚开盘，行情源可能还没换日期")
        self.assertFalse(self.closed(day="2026-12-25"), "问的不是今天")
        self.today = "2027-01-02"
        self.assertFalse(self.closed(), "周末由各处自己判断")
        self.assertEqual(self.asked, [])


class TestFetchBytes(unittest.TestCase):
    def setUp(self) -> None:
        self.connections = 0
        self.asked: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                outer.connections += 1
                super().setup()

            def do_GET(self) -> None:
                outer.asked.append((self.path, self.headers.get("Accept-Encoding", "")))
                body = self.path.encode() * 40
                self.send_response(404 if "missing" in self.path else 200)
                if "zip" in self.path:
                    body = gzip.compress(body)
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = "drop" in self.path  # 不打招呼就断开

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.host = f"127.0.0.1:{server.server_port}"
        for patcher in (
            mock.patch.object(market_data.http.client, "HTTPSConnection", http.client.HTTPConnection),
            mock.patch.object(market_data.urllib_request, "getproxies", return_value={}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(lambda: market_data._URL_CLIENTS.pop(self.host)._close_conn())

    def get(self, path: str) -> bytes:
        return market_data.fetch_bytes(f"https://{self.host}{path}", timeout=5)

    def test_one_handshake_for_many_requests(self) -> None:
        for path in ("/zip?code=a", "/zip?code=b", "/plain"):
            self.assertEqual(self.get(path), path.encode() * 40)
        self.assertEqual(self.asked, [(p, "gzip") for p in ("/zip?code=a", "/zip?code=b", "/plain")])
        self.assertEqual(self.connections, 1)

    def test_reconnects_when_the_server_hung_up(self) -> None:
        self.assertEqual([self.get(p) for p in ("/drop", "/zip")], [b"/drop" * 40, b"/zip" * 40])
        self.assertEqual(self.connections, 2)

    def test_an_error_page_is_an_error(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "404"):
            self.get("/missing")


if __name__ == "__main__":
    unittest.main()
