"""桌面端云端客户端、双向无损同步桥与统一内核复用测试。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "desktop"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import cloud_client, quote_service, sync_bridge
from app.portfolio import PriceAlert
from app.store import Store


class TestDesktopCloudSync(unittest.TestCase):
    def test_quote_service_reuses_core_without_web_ifzq(self) -> None:
        from core import market_data

        md_src = (_REPO / "core" / "market_data.py").read_text(encoding="utf-8")
        self.assertNotIn("https://web.ifzq.gtimg.cn", md_src)
        self.assertIs(quote_service.fetch_kline_daily, market_data.fetch_kline_daily)
        self.assertIs(quote_service.fetch_intraday_minute, market_data.fetch_intraday_minute)
        self.assertEqual(quote_service.normalize_a_share_code("588170"), "sh588170")

    def test_cloud_client_headers_and_token_login(self) -> None:
        captured: list[tuple[str, dict[str, str]]] = []

        class _Resp:
            def __init__(self, body: dict) -> None:
                self._b = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._b

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *a) -> None:
                return None

        def fake_urlopen(req, timeout=8.0):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            captured.append((req.full_url, hdrs))
            if "/api/login" in req.full_url:
                return _Resp({"ok": True, "api_token": "tok_abc_123"})
            return _Resp({"ok": True, "latest_event_id": 5, "events": [], "state_revision": 1, "state": None})

        cli = cloud_client.CloudClient("https://server.yep.li")
        with mock.patch.object(cloud_client.urllib_request, "urlopen", side_effect=fake_urlopen):
            tok = cli.login_for_token("pw123")
            self.assertEqual(tok, "tok_abc_123")
            poll_res = cli.poll(since_id=2, state_rev=1)
        self.assertTrue(poll_res["ok"])
        self.assertIn("mozilla/5.0", captured[0][1].get("user-agent", "").lower())
        self.assertEqual(captured[1][1].get("x-api-token"), "tok_abc_123")

    def test_lossless_sync_bridge_no_duplicate_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td))
            store.set_account(principal=100000.0, cash=5226.14, note="init")
            store.set_position("sh588170", 110000, 0.8013, name="科创半导体ETF")
            store.config.alerts = [PriceAlert(code="sh588170", enabled=True, high_price=0.831, low_price=0.766)]
            store.config.watchlist = ["sz300308"]
            store.save_config()

            local_state = sync_bridge.build_local_sync_state(store)
            self.assertEqual(local_state["holdings"][0]["shares"], 110000)
            self.assertAlmostEqual(local_state["cash_available"], 5226.14, places=2)

            # 1) 相同内容再次应用：零变更、绝不增加流水条数
            before_len = len(store.ledger.entries)
            changed, _ = sync_bridge.apply_remote_sync_state(store, local_state)
            self.assertFalse(changed)
            self.assertEqual(len(store.ledger.entries), before_len)

            # 2) 云端手机端加仓太辰光 + 调整现金 -> 无损同步回本地账本
            remote = dict(local_state)
            remote["cash_available"] = 12000.0
            remote["holdings"] = [
                {"code": "sh588170", "name": "科创半导体ETF", "shares": 100000, "cost_price": 0.799},
                {"code": "sz300570", "name": "太辰光", "shares": 100, "cost_price": 131.2925},
            ]
            remote["watchlist"] = ["sz300308", "sh688012"]
            changed2, msg2 = sync_bridge.apply_remote_sync_state(store, remote)
            self.assertTrue(changed2)
            self.assertIn("太辰光", msg2)
            self.assertEqual(store.find("sh588170").shares, 100000)
            self.assertEqual(store.find("sz300570").shares, 100)
            self.assertAlmostEqual(store.state.cash, 12000.0, places=2)
            self.assertEqual(store.config.watchlist, ["sz300308", "sh688012"])

            # 3) 再次同步完全一致的状态：零变更
            after_len = len(store.ledger.entries)
            changed3, _ = sync_bridge.apply_remote_sync_state(store, sync_bridge.build_local_sync_state(store))
            self.assertFalse(changed3)
            self.assertEqual(len(store.ledger.entries), after_len)

    def test_cloud_client_refresh_crowd_and_alang_bar_setting_roundtrip(self) -> None:
        captured: list[tuple[str, str, dict[str, str]]] = []

        class _Resp:
            def __init__(self, body: dict) -> None:
                self._b = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._b

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *a) -> None:
                return None

        def fake_urlopen(req, timeout=8.0):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            captured.append((req.get_method(), req.full_url, hdrs))
            return _Resp({"ok": True, "message": "全楼已刷新", "posts": []})

        cli = cloud_client.CloudClient("https://server.yep.li", token="tok_xyz")
        with mock.patch.object(cloud_client.urllib_request, "urlopen", side_effect=fake_urlopen):
            res = cli.refresh_crowd()
        self.assertTrue(res["ok"])
        self.assertEqual(captured[0][0], "POST")
        self.assertTrue(captured[0][1].endswith("/api/crowd/refresh"))
        self.assertEqual(captured[0][2].get("x-api-token"), "tok_xyz")

        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td))
            self.assertTrue(store.config.settings.cloud_show_alang_bar)
            store.config.settings.cloud_show_alang_bar = False
            store.save_config()
            store2 = Store(Path(td))
            self.assertFalse(store2.config.settings.cloud_show_alang_bar)


if __name__ == "__main__":
    unittest.main()
