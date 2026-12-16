import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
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


if __name__ == "__main__":
    unittest.main()
