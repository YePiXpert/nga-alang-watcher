"""指数实时对比：名单整理、和基准的差距、官网行情换算、缓存与取不到时的表现、网页接口。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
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

from core import market_data  # noqa: E402
from server import index_compare as ic  # noqa: E402
import watcher  # noqa: E402
import web_ui  # noqa: E402

LOG = logging.getLogger("test-index-compare")
LOG.disabled = True


def quote(code: str, pct: float, **kw) -> market_data.Quote:  # noqa: ANN003
    base = dict(raw_code=code[-6:], name="", price=100 + pct, prev_close=100.0, open_price=100.0, change=pct, change_pct=pct, updated_at="14:30:00")
    return market_data.Quote(code=code, **{**base, **kw})


class TestConfig(unittest.TestCase):
    def test_default_list_is_the_broad_indices(self) -> None:
        conf = ic.clean_config(None)
        names = [ic.NAMES[c] for c in conf["codes"]]
        for want in ("上证50", "沪深300", "中证500", "中证1000", "中证2000", "科创50", "创业板指", "科创综指"):
            self.assertIn(want, names)
        self.assertEqual(ic.NAMES[conf["base"]], "上证指数")

    def test_bad_input_falls_back(self) -> None:
        self.assertEqual(ic.clean_config({"codes": ["nope", None, {"a": 1}]})["codes"], ic.DEFAULT_CODES)
        self.assertEqual(ic.clean_config({"codes": "sh000300"})["codes"], ic.DEFAULT_CODES)
        conf = ic.clean_config({"codes": ["sh000688", "sh000300", "sh000300"], "base": "sh000001"})
        self.assertEqual(conf, {"codes": ["sh000300", "sh000688"], "base": "sh000300"}, "按固定顺序去重；基准不在名单里就用第一个")


class TestRows(unittest.TestCase):
    def test_gap_is_the_difference_from_the_base(self) -> None:
        quotes = {"sh000300": quote("sh000300", -0.75, amount=3056e8, volume_ratio=0.96, chg_5d=-1.71), "sh000688": quote("sh000688", -2.754)}
        rows = {r["code"]: r for r in ic.build_rows(["sh000300", "sh000688", "sh000852"], "sh000300", quotes)}
        self.assertIsNone(rows["sh000300"]["gap"])
        self.assertEqual(rows["sh000688"]["gap"], -2.0)
        self.assertEqual((rows["sh000300"]["amount_yi"], rows["sh000300"]["volume_ratio"], rows["sh000300"]["chg_5d"]), (3056.0, 0.96, -1.71))
        self.assertIsNone(rows["sh000688"]["amount_yi"], "没有的数留空，不写成 0")
        self.assertEqual(rows["sh000852"], {"code": "sh000852", "name": "中证1000", "price": None})

    def test_no_gap_when_the_base_is_missing(self) -> None:
        self.assertIsNone(ic.build_rows(["sh000300", "sh000688"], "sh000300", {"sh000688": quote("sh000688", 1)})[1]["gap"])

    def test_tencent_period_changes(self) -> None:
        parts = [""] * 88
        for i, v in {1: "沪深300", 2: "000300", 3: "3926.84", 4: "3956.68", 5: "3950", 30: "20261223142912", 37: "30560000", 49: "0.96", 62: "-15.19", 63: "-1.71", 70: "0.73"}.items():
            parts[i] = v
        with patch.object(market_data._TENCENT_CLIENT, "get_bytes", return_value=f'v_sh000300="{"~".join(parts)}";\n'.encode("gb18030")):
            q = market_data.fetch_quotes_tencent(["sh000300"])["sh000300"]
        self.assertEqual((q.chg_5d, q.chg_20d, q.chg_ytd), (-1.71, 0.73, -15.19))
        self.assertAlmostEqual(q.amount / 1e8, 3056.0)
        parts[63] = ""
        with patch.object(market_data._TENCENT_CLIENT, "get_bytes", return_value=f'v_sh000300="{"~".join(parts)}";\n'.encode("gb18030")):
            self.assertIsNone(market_data.fetch_quotes_tencent(["sh000300"])["sh000300"].chg_5d)


class TestCsi(unittest.TestCase):
    HEAD = {"tradeDate": "2026-12-23", "tradeTime": "14:00:00", "openToday": 1000, "closePre": 1000.0, "current": 980.0, "tradingVol": 1800.0, "tradingValue": 2431.7}

    def past(self) -> list[dict]:
        rows = [{"tradeDate": "20251231", "close": 1225.0, "tradingVol": 1.0}]
        rows += [{"tradeDate": f"202612{d:02d}", "close": 900.0 + d, "tradingVol": 2400.0} for d in range(1, 22)]
        return rows + [{"tradeDate": "20261222", "close": 1000.0, "tradingVol": 2400.0}]

    def test_converted_to_the_same_shape(self) -> None:
        q = ic.parse_csi_quote("csi932000", self.HEAD, self.past())
        assert q is not None
        self.assertEqual((q.name, q.price, round(q.change_pct, 2), q.amount / 1e8, q.updated_at), ("中证2000", 980.0, -2.0, 2431.7, "14:00:00"))
        self.assertEqual(q.chg_ytd, -20.0)
        self.assertEqual(q.chg_5d, round((980 / 918 - 1) * 100, 2), "五个交易日前的收盘")
        self.assertEqual(q.chg_20d, round((980 / 903 - 1) * 100, 2))
        self.assertEqual(q.volume_ratio, 1.0, "180 分钟成交 1800，前五日每天 2400，正好持平")

    def test_todays_own_bar_is_not_history(self) -> None:
        rows = self.past() + [{"tradeDate": "20261223", "close": 980.0, "tradingVol": 9e9}]
        self.assertEqual(ic.parse_csi_quote("csi932000", self.HEAD, rows), ic.parse_csi_quote("csi932000", self.HEAD, self.past()))

    def test_before_the_open_and_without_history(self) -> None:
        q = ic.parse_csi_quote("csi932000", {**self.HEAD, "current": None, "tradingVol": None, "tradeTime": None}, [])
        assert q is not None
        self.assertEqual((q.price, q.change_pct, q.volume_ratio, q.chg_5d, q.chg_ytd), (1000.0, 0.0, 0.0, None, None))
        self.assertIsNone(ic.parse_csi_quote("csi932000", {}, []))

    def test_elapsed_minutes(self) -> None:
        for hms, want in {"09:30:05": 1, "10:30:00": 60, "11:30:00": 120, "12:10:00": 120, "13:30:00": 150, "15:00:03": 240, "15:20:00": 240}.items():
            self.assertEqual(ic._elapsed_minutes(hms), want, msg=hms)


class TestBoard(unittest.TestCase):
    CONF = {"codes": ["sh000300", "csi932000"], "base": "sh000300"}

    def setUp(self) -> None:
        self.board = ic.IndexBoard(LOG)
        self.main_calls = 0
        self.main_ok = True

    def _main(self, codes, timeout=0):  # noqa: ANN001
        self.main_calls += 1
        if not self.main_ok:
            return {}, "超时"
        return {c: quote(c, -0.5) for c in codes}, None

    def payload(self, conf=None, live=True, csi=None, holiday=False):  # noqa: ANN001
        with patch.object(market_data, "fetch_quotes", side_effect=self._main), patch.object(
            market_data, "should_poll_quotes_fast", return_value=live
        ), patch.object(market_data, "is_market_holiday", return_value=holiday), patch.object(ic, "_csindex", side_effect=csi or self._csi):
            return self.board.payload(conf or self.CONF)

    @staticmethod
    def _csi(path):  # noqa: ANN001
        return {"intraDayHeader": TestCsi.HEAD} if "oneday" in path else TestCsi().past()

    def test_devices_share_one_request(self) -> None:
        first = self.payload()
        self.assertEqual([r["price"] for r in first["rows"]], [99.5, 980.0])
        self.assertEqual((first["live"], first["updated_at"], len(first["pool"])), (True, "14:30:00", len(ic.POOL)))
        self.payload()
        self.payload({"codes": ["sh000300"], "base": "sh000300"})
        self.assertEqual(self.main_calls, 1)
        self.payload({"codes": ["sh000300", "sh000688"], "base": "sh000300"})
        self.assertEqual(self.main_calls, 2, "名单里多了新的就要重取")

    def test_a_holiday_is_called_closed(self) -> None:
        got = self.payload(holiday=True)
        self.assertEqual((got["status"], got["live"]), ("休市", False))

    def test_keeps_old_numbers_and_says_so(self) -> None:
        self.payload()
        self.main_ok = False
        self.board._main.until = self.board._csi.until = 0
        rows = self.payload(csi=OSError("官网打不开"))["rows"]
        self.assertEqual([(r["price"], r["late"]) for r in rows], [(99.5, True), (980.0, True)])
        self.main_ok = True
        self.board._main.until = self.board._csi.until = 0
        self.assertEqual([r["late"] for r in self.payload()["rows"]], [False, False])

    def test_one_broken_source_does_not_take_the_other_down(self) -> None:
        rows = self.payload(csi=OSError("官网打不开"))["rows"]
        self.assertEqual((rows[0]["price"], rows[0]["late"]), (99.5, False))
        self.assertEqual((rows[1]["price"], rows[1]["late"]), (None, True))

    def test_history_is_fetched_once_a_day(self) -> None:
        asked: list[str] = []

        def csi(path):  # noqa: ANN001
            asked.append(path.split("?")[0])
            return self._csi(path)

        self.payload(csi=csi)
        self.board._csi.until = 0
        self.payload(csi=csi)
        self.assertEqual((asked.count("index-perf-oneday"), asked.count("index-perf")), (2, 1))


class TestApi(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        cfg = watcher.default_config()
        cfg["web"].update(password="secret123", auto_start=False)
        watcher.save_config(self.base / "config.json", cfg)
        self.manager = web_ui.MonitorManager(self.base, self.base / "config.json")
        self.addCleanup(self.manager.close)
        for patcher in (
            patch.object(ic.IndexBoard, "payload", side_effect=lambda conf: {"base": conf["base"], "codes": conf["codes"]}),
            patch.object(self.manager.burst_watch, "kick"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        server = web_ui.create_server(self.manager, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        self.opener = urllib_request.build_opener(urllib_request.ProxyHandler({}))
        _, hdrs, _ = self.call("/api/login", {"password": "secret123"}, {})
        self.cookie = {"Cookie": hdrs["Set-Cookie"].split(";", 1)[0]}

    def call(self, path, payload=None, headers=None):  # noqa: ANN001
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib_request.Request(self.url + path, data=data, headers={"Content-Type": "application/json", **(self.cookie if headers is None else headers)})
        try:
            with self.opener.open(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), json.loads(resp.read())
        except urllib_error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), json.loads(exc.read())

    def test_only_for_the_logged_in_page(self) -> None:
        self.assertEqual(self.call("/api/index-compare", headers={})[0], 401)
        token = {"X-API-Token": self.manager.get_api_token()}
        self.assertEqual(self.call("/api/index-compare", headers=token)[0], 403)
        self.assertEqual(self.call("/api/index-compare", {"base": "sh000300"}, token)[0], 403)
        self.assertEqual(self.call("/api/index-compare", {"base": "sh000300"}, {**self.cookie, "Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_choice_is_saved_and_survives_other_settings(self) -> None:
        self.assertEqual(self.call("/api/index-compare")[2]["board"]["codes"], ic.DEFAULT_CODES)
        _, _, res = self.call("/api/index-compare", {"codes": ["sh000300", "csi932000", "sh000688"]})
        self.assertEqual({k: res["board"][k] for k in ("base", "codes")}, {"base": "sh000300", "codes": ["sh000300", "csi932000", "sh000688"]})
        self.call("/api/index-compare", {"base": "sh000688"})
        want = {"base": "sh000688", "codes": ["sh000300", "csi932000", "sh000688"]}
        self.assertTrue(self.call("/api/config", {"tid": 47288722})[2]["ok"])
        self.assertEqual(json.loads((self.base / "config.json").read_text(encoding="utf-8"))["index_compare"], want)
        board = self.call("/api/index-compare")[2]["board"]
        self.assertEqual({k: board[k] for k in ("base", "codes")}, want)

    def test_a_phone_that_leaves_is_not_an_error(self) -> None:
        server = web_ui.create_server(self.manager, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        for exc, noisy in ((BrokenPipeError(), False), (ConnectionResetError(), False), (ValueError("真的出错"), True)):
            with patch("socketserver.BaseServer.handle_error") as shout:
                try:
                    raise exc
                except Exception:
                    server.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(shout.called, noisy, msg=repr(exc))

    def test_refuses_an_empty_or_odd_list(self) -> None:
        for codes in ([], ["nope"], "sh000300", [{"a": 1}], 5):
            code, _, res = self.call("/api/index-compare", {"codes": codes})
            self.assertEqual((code, res["ok"]), (400, False), msg=codes)
        self.assertNotIn("index_compare", json.loads((self.base / "config.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
