"""宽基指数实时对比：几个指数并排，看今天谁强谁弱、比基准差多少。

- 名单和基准存在 ``config.json`` 的 ``index_compare`` 里，手机和电脑看到的是同一份；
- 有人打开这张表时才取行情，几台设备同时看也只向行情源要一次；
- 中证2000 不在腾讯和新浪的行情里，取自中证指数公司官网，约 15 秒一跳；
- 只摆数字，不给买卖结论。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import gzip
import json
import logging
import threading
import time
from typing import Any, Callable
from urllib import request as urllib_request

from core import market_data

POOL: tuple[tuple[str, str], ...] = (
    ("sh000001", "上证指数"),
    ("sh000016", "上证50"),
    ("sh000300", "沪深300"),
    ("sh000905", "中证500"),
    ("sh000852", "中证1000"),
    ("csi932000", "中证2000"),
    ("sz399006", "创业板指"),
    ("sh000688", "科创50"),
    ("sh000698", "科创100"),
    ("sh000680", "科创综指"),
    # 以下默认不显示，可以自己勾上
    ("sz399001", "深证成指"),
    ("sh000510", "中证A500"),
    ("sz399673", "创业板50"),
    ("sz399303", "国证2000"),
    ("bj899050", "北证50"),
)
NAMES = dict(POOL)
DEFAULT_CODES = [code for code, _ in POOL[:10]]
CSI = "csi"

MAIN_TTL_SEC = 2.5  # 盘中这么久内不重复请求
CSI_TTL_SEC = 12.0
IDLE_TTL_SEC = 60.0
RETRY_SEC = 30.0  # 取不到时隔这么久再试，免得拖慢整张表
TIMEOUT_SEC = 4.0

Quotes = dict[str, market_data.Quote]


def clean_config(raw: Any) -> dict[str, Any]:
    """整理名单：只留认识的指数，按固定顺序；没选过就用默认的；基准不在名单里时用第一个。"""
    src = raw if isinstance(raw, dict) else {}
    want = src.get("codes") if isinstance(src.get("codes"), list) else DEFAULT_CODES
    codes = [code for code, _ in POOL if code in want] or list(DEFAULT_CODES)
    base = src.get("base")
    return {"codes": codes, "base": base if base in codes else codes[0]}


# ---------------------------------------------------------------- 中证指数公司官网


def _csindex(path: str) -> Any:
    req = urllib_request.Request(
        f"https://www.csindex.com.cn/csindex-home/perf/{path}",
        headers={"User-Agent": market_data._DEFAULT_UA, "Referer": "https://www.csindex.com.cn/", "Accept-Encoding": "gzip"},
    )
    with urllib_request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))["data"]


def fetch_csi_history(digits: str, today: datetime) -> list[dict[str, Any]]:
    """去年底到昨天的日线，用来算近 5 日、20 日、今年以来和量比；一天取一次。"""
    start = f"{today.year - 1}1220"
    end = (today - timedelta(days=1)).strftime("%Y%m%d")
    rows = _csindex(f"index-perf?indexCode={digits}&startDate={start}&endDate={end}")
    return [r for r in rows or [] if r.get("close") and str(r.get("tradeDate") or "")]


def _elapsed_minutes(hms: str) -> int:
    """行情时刻对应的已开盘分钟数，1..240。"""
    m = int(hms[0:2]) * 60 + int(hms[3:5])
    return max(1, min(m, 690) - 570 + max(0, min(m, 900) - 780))


def parse_csi_quote(code: str, head: dict[str, Any], past: list[dict[str, Any]]) -> market_data.Quote | None:
    """官网实时行情头 + 日线 → 与腾讯同口径的一条行情。"""
    prev = float(head.get("closePre") or 0)
    price = float(head.get("current") or 0) or prev  # 开盘前还没有现价，先用昨收
    if prev <= 0:
        return None
    day = str(head.get("tradeDate") or "")
    past = [r for r in past if str(r["tradeDate"]) < day.replace("-", "")]

    def since(row: dict[str, Any] | None) -> float | None:
        return round((price / float(row["close"]) - 1) * 100, 2) if row else None

    last_year = [r for r in past if str(r["tradeDate"]) < f"{day[:4]}0101"]
    hms = str(head.get("tradeTime") or "")
    vol = float(head.get("tradingVol") or 0)
    five = sum(float(r.get("tradingVol") or 0) for r in past[-5:]) / 5
    ratio = (vol / _elapsed_minutes(hms)) / (five / 240) if len(past) >= 5 and five > 0 and len(hms) >= 5 else 0.0
    return market_data.Quote(
        code=code,
        raw_code=code[len(CSI):],
        name=NAMES.get(code, ""),
        price=price,
        prev_close=prev,
        open_price=float(head.get("openToday") or 0),
        change=price - prev,
        change_pct=(price / prev - 1) * 100,
        updated_at=hms,
        date=day,
        source="csindex",
        amount=float(head.get("tradingValue") or 0) * 1e8,
        volume_ratio=round(ratio, 2),
        chg_5d=since(past[-5] if len(past) >= 5 else None),
        chg_20d=since(past[-20] if len(past) >= 20 else None),
        chg_ytd=since(last_year[-1] if last_year else None),
    )


# ---------------------------------------------------------------- 行情缓存


class _Feed:
    """一个行情源：有效期内共用上次结果，取不到时保留旧数据并标记。"""

    def __init__(self, name: str, pull: Callable[[list[str]], Quotes], ttl: float, logger: logging.Logger) -> None:
        self.name, self.pull, self.ttl, self.logger = name, pull, ttl, logger
        self.quotes: Quotes = {}
        self.asked: frozenset[str] = frozenset()
        self.until = 0.0
        self.missing: frozenset[str] = frozenset()  # 最近一次没取到的

    def due(self, codes: list[str]) -> bool:
        return bool(codes) and not (self.asked.issuperset(codes) and time.monotonic() < self.until)

    def refresh(self, codes: list[str], live: bool) -> None:
        err = ""
        try:
            got = self.pull(codes)
        except Exception as exc:  # 行情源出任何问题都不该让页面报错
            got, err = {}, str(exc)
        missing = [c for c in codes if c not in got]
        if missing and not self.missing:
            self.logger.warning("指数对比：%s没取到 %s %s", self.name, "、".join(NAMES[c] for c in missing), err)
        self.missing = frozenset(missing)
        self.quotes.update(got)
        self.asked = frozenset(codes)
        self.until = time.monotonic() + (RETRY_SEC if not got else self.ttl if live else max(self.ttl, IDLE_TTL_SEC))


class IndexBoard:
    def __init__(self, logger: logging.Logger) -> None:
        self._lock = threading.Lock()
        self._history: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        self._main = _Feed("行情源", self._pull_main, MAIN_TTL_SEC, logger)
        self._csi = _Feed("中证官网", self._pull_csi, CSI_TTL_SEC, logger)

    @staticmethod
    def _pull_main(codes: list[str]) -> Quotes:
        quotes, err = market_data.fetch_quotes(codes, timeout=TIMEOUT_SEC)
        if err:
            raise RuntimeError(err)
        return quotes

    def _pull_csi(self, codes: list[str]) -> Quotes:
        out: Quotes = {}
        today = datetime.now(market_data.BEIJING_TZ)
        for code in codes:
            digits = code[len(CSI):]
            head = _csindex(f"index-perf-oneday?indexCode={digits}")["intraDayHeader"]
            day = today.strftime("%Y%m%d")
            if self._history.get(code, ("",))[0] != day:
                self._history[code] = (day, fetch_csi_history(digits, today))
            quote = parse_csi_quote(code, head, self._history[code][1])
            if quote:
                out[code] = quote
        return out

    def payload(self, conf: dict[str, Any]) -> dict[str, Any]:
        """整张表：行情、和基准的差距、能选的指数。"""
        codes, base = conf["codes"], conf["base"]
        status, _ = market_data.get_market_status()
        live = market_data.should_poll_quotes_fast()
        if market_data.is_market_holiday():
            status, live = "休市", False
        groups = (
            (self._main, [c for c in codes if not c.startswith(CSI)]),
            (self._csi, [c for c in codes if c.startswith(CSI)]),
        )
        with self._lock:
            due = [(feed, group) for feed, group in groups if feed.due(group)]
            if due:
                with ThreadPoolExecutor(max_workers=len(due)) as pool:
                    list(pool.map(lambda job: job[0].refresh(job[1], live), due))
            quotes = {**self._main.quotes, **self._csi.quotes}
            late = {c for feed, group in groups for c in group if c in feed.missing}
        rows = build_rows(codes, base, quotes)
        for row in rows:
            row["late"] = row["code"] in late
        return {
            "base": base,
            "rows": rows,
            "pool": [{"code": c, "name": n, "on": c in codes} for c, n in POOL],
            "status": status,
            "live": live,
            "updated_at": max((r.get("time") or "" for r in rows), default=""),
        }


def build_rows(codes: list[str], base: str, quotes: Quotes) -> list[dict[str, Any]]:
    """``gap`` 是今日涨跌幅减去基准的涨跌幅，单位是百分点。"""
    ref = quotes.get(base)
    rows: list[dict[str, Any]] = []
    for code in codes:
        q = quotes.get(code)
        if q is None:
            rows.append({"code": code, "name": NAMES[code], "price": None})
            continue
        rows.append(
            {
                "code": code,
                "name": NAMES[code],
                "price": round(q.price, 2),
                "chg_pct": round(q.change_pct, 2),
                "gap": round(q.change_pct - ref.change_pct, 2) if ref is not None and code != base else None,
                "chg_5d": q.chg_5d,
                "chg_20d": q.chg_20d,
                "chg_ytd": q.chg_ytd,
                "amount_yi": round(q.amount / 1e8, 1) or None,
                "volume_ratio": round(q.volume_ratio, 2) or None,
                "time": q.updated_at,
            }
        )
    return rows
