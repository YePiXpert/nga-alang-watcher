import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import sentiment, sync_schema


class TestSyncProtocolAndSentiment(unittest.TestCase):
    def test_roundtrip_sentinel_sync_state_and_digest(self) -> None:
        s_cfg = {
            "symbol": "sh588170",
            "symbol_name": "科创半导体ETF",
            "position_shares": 110000,
            "cost_price": 0.8013,
            "cash_available": 5226.14,
            "extra_holdings": [{"code": "sz300570", "name": "太辰光", "shares": 100, "cost_price": 131.2925}],
            "watchlist": ["sz300308", "sh688012"],
            "box_low": 0.766,
            "box_high": 0.831,
            "stop_loss": 0.753,
            "core_premises": "放量做半导体",
            "gauge_code": "sz300308",
        }
        st1 = sync_schema.sentinel_cfg_to_sync_state(s_cfg, {"revision": 3, "source": "web"})
        self.assertEqual(st1["revision"], 3)
        self.assertEqual(len(st1["holdings"]), 2)
        self.assertEqual(st1["holdings"][0]["code"], "sh588170")
        self.assertEqual(st1["holdings"][1]["code"], "sz300570")

        # 改 revision/updated_at/source 或乱序不改变内容摘要（防双向回环）
        st2 = dict(st1)
        st2["revision"] = 99
        st2["source"] = "desktop"
        st2["holdings"] = list(reversed(st1["holdings"]))
        self.assertEqual(sync_schema.canonical_digest(st1), sync_schema.canonical_digest(st2))

        # 写回 sentinel_cfg 时绝不丢 core_premises / gauge_code 等云端策略字段
        merged = sync_schema.apply_sync_state_to_sentinel_cfg(s_cfg, st2)
        self.assertEqual(merged["position_shares"], 110000)
        self.assertEqual(merged["core_premises"], "放量做半导体")
        self.assertEqual(merged["gauge_code"], "sz300308")
        self.assertEqual(len(merged["extra_holdings"]), 1)
        self.assertEqual(merged["extra_holdings"][0]["code"], "sz300570")

    def test_sentiment_computation(self) -> None:
        zt = [{"c": "600001", "n": "连板王", "lbc": 5, "hybk": "半导体"}, {"c": "000001", "n": "首板", "lbc": 1, "hybk": "光通信"}] * 15
        zb = [{"c": "000002", "n": "炸板A"}] * 6
        dt = [{"c": "600712", "n": "南宁百货"}] * 4
        res = sentiment.compute_sentiment_metrics("20261216", zt, zb, dt)
        self.assertTrue(res["ok"])
        self.assertEqual(res["zt_count"], 30)
        self.assertEqual(res["dt_count"], 4)
        self.assertEqual(res["max_boards"], 5)
        self.assertGreaterEqual(res["score"], 50)
        self.assertIn("情绪", res["summary"])

    def test_push2ex_pool_sort_param_per_endpoint(self) -> None:
        captured_urls: list[str] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"data": {"qdate": "20261216", "pool": []}}).encode("utf-8")

        def _fake_urlopen(req, timeout=8.0):
            captured_urls.append(req.full_url)
            return _FakeResp()

        with mock.patch("core.sentiment.urllib_request.urlopen", side_effect=_fake_urlopen):
            res = sentiment.fetch_market_sentiment("20261216")

        self.assertTrue(res["ok"])
        self.assertEqual(len(captured_urls), 3)
        by_ep = {}
        for url in captured_urls:
            for ep in ("getTopicZTPool", "getTopicZBPool", "getTopicDTPool"):
                if ep in url:
                    by_ep[ep] = url
        self.assertIn("sort=fbt%3Aasc", by_ep["getTopicZTPool"])
        self.assertIn("sort=fbt%3Aasc", by_ep["getTopicZBPool"])
        self.assertIn("sort=fund%3Aasc", by_ep["getTopicDTPool"])


if __name__ == "__main__":
    unittest.main()
