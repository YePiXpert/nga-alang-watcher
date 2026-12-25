"""「AI 阿狼」那一页的分时图：170 近五个交易日的价格和日均线，上面标三种记号。

- AI 提醒过的，每天的记录里有；
- 他本人的买卖，只有他贴了成交截图、人工录进规矩文件的才有；
- 他盘中说到盘面的话，聊天的不标。
"""

from __future__ import annotations

from datetime import datetime
import logging
import re
import threading
import time
from typing import Any, Callable, Iterable

from core import market_data
from server import alang_facts as facts
from server.alang_tape import trading_now

LIVE_SEC, IDLE_SEC, RETRY_SEC = 15.0, 60.0, 20.0  # 盘中、收盘后隔多久重新取一次；没取到的，隔多久再试
TIMEOUT_SEC = 5.0
FIRST, LAST = "09:15", "15:00"

# 只管图上标不标，发言页里都有
_TALK = re.compile(
    r"\d\s*[EＥ亿]|大盘|指数|盘面|行情|趋势|量能|[放缩]量|量[还也都]?不|[买卖]盘|净[买卖]|[黄白K]线|均线|新[低高]|企稳|拉闸|护盘|兜底|GJD|国家队|套利|套保"
    r"|海外链|[大二]光|半导体|170|国算|机器人|题材|ETF|KC50|FOMO|股指|期指|筹码|融资|[跌涨]停|抄底|追高|止[损盈]|仓|[做正反]T|T[进出入]",
    re.IGNORECASE,
)


class Lines:
    """几个页面同时要，只取一次；取不到就接着用上一份。"""

    def __init__(self, logger: logging.Logger, fetch: Callable[[], list[facts.Day]] | None = None) -> None:
        self.logger = logger
        self._fetch = fetch or (lambda: facts.fetch_days(facts.T170, TIMEOUT_SEC))
        self._lock = threading.Lock()
        self._days: list[facts.Day] = []
        self._until = 0.0
        self.failed = False

    def days(self, now: datetime) -> list[facts.Day]:
        """最近的一天在前。"""
        with self._lock:
            if time.monotonic() < self._until:
                return self._days
            wait = LIVE_SEC if trading_now(now) else IDLE_SEC
            try:
                days = self._fetch()
                if not days:
                    raise RuntimeError("是空的")
                self._days, self.failed = days, False
            except Exception as exc:  # 图取不到，不该影响别的
                if not self.failed:
                    self.logger.warning("AI 阿狼：分时图没取到，%s", exc)
                self.failed, wait = True, RETRY_SEC
            self._until = time.monotonic() + wait
            return self._days


def points(day: facts.Day) -> list[list[float | None]]:
    """``[第几分钟, 价格, 日均线]``"""
    out: list[list[float | None]] = []
    for slot in sorted(day.minutes):
        average = facts.average(day, slot)
        out.append([slot, day.minutes[slot][0], round(average, 4) if average else None])
    return out


def spot(clock: str) -> dict[str, Any]:
    return {"at": clock, "slot": market_data.hhmm_to_slot(clock)}


def his_trades(trades: Iterable[dict[str, Any]], date: str) -> list[dict[str, Any]]:
    return [{**spot(t["at"][11:16]), "what": t["what"], "price": t["price"], "src": t["src"]} for t in trades if t["at"][:10] == date and t.get("price")]


def his_words(posts: Iterable[dict[str, Any]], date: str) -> list[dict[str, Any]]:
    return [
        {**spot(p["when"][11:16]), "id": p["id"], "text": p["text"][:300]}
        for p in posts
        if p["when"][:10] == date and FIRST <= p["when"][11:16] <= LAST and _TALK.search(p["text"])
    ]
