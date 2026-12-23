"""指数基金突然放量：看哪只指数基金在几分钟里被大笔买入或卖出。

- 「平时」是前四天里最平静的一天、同一时段每分钟的成交额。今天某一分钟达到平时的 10 倍、且不少于 5000 万，
  算放量；中间停不超过 3 分钟的连成一段，一段合计满 2 亿才列出来。这几个数是本项目自定的，不是阿狼的说法；
- 主动买、主动卖看外盘和内盘，是行情商按成交价推断的，看不出是谁在买；
- 正在放量、一段满 10 亿的推送一次；同一段不重复推，服务重启也不重推；
- 开着推送时盘中一直盯，关掉推送就只在有人打开页面时取行情。中途开始的，先用今天的分钟成交和逐笔把前面的补齐；
- 只摆事实，不给买卖结论。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gzip
import json
import logging
import math
import re
import statistics
import threading
import time
from typing import Any, Iterable
from urllib import request as urllib_request

from core import market_data

POOL: tuple[tuple[str, str], ...] = (
    ("sh510050", "上证50ETF华夏"),
    ("sh510100", "上证50ETF易方达"),
    ("sh510300", "沪深300ETF华泰柏瑞"),
    ("sh510310", "沪深300ETF易方达"),
    ("sh510330", "沪深300ETF华夏"),
    ("sz159919", "沪深300ETF嘉实"),
    ("sh515330", "沪深300ETF天弘"),
    ("sh510500", "中证500ETF南方"),
    ("sh512500", "中证500ETF华夏"),
    ("sz159922", "中证500ETF嘉实"),
    ("sh510580", "中证500ETF易方达"),
    ("sh512100", "中证1000ETF南方"),
    ("sz159845", "中证1000ETF华夏"),
    ("sh560010", "中证1000ETF广发"),
    ("sz159629", "中证1000ETF富国"),
    ("sz159633", "中证1000ETF易方达"),
    ("sh563300", "中证2000ETF华泰柏瑞"),
    ("sz159531", "中证2000ETF南方"),
    ("sh562660", "中证2000ETF华夏"),
    ("sz159338", "中证A500ETF国泰"),
    ("sh512050", "A500ETF华夏"),
    ("sh563360", "A500ETF华泰柏瑞"),
    ("sz159361", "A500ETF易方达"),
    ("sh563220", "A500ETF富国"),
    ("sz159353", "中证A500ETF景顺"),
    ("sh510210", "上证指数ETF富国"),
    ("sh510760", "上证指数ETF国泰"),
    ("sz159915", "创业板ETF易方达"),
    ("sz159952", "创业板ETF广发"),
    ("sz159977", "创业板ETF天弘"),
    ("sz159949", "创业板50ETF华安"),
    ("sh588000", "科创50ETF华夏"),
    ("sh588080", "科创50ETF易方达"),
    ("sh588050", "科创50ETF工银"),
    ("sh588060", "科创50ETF广发"),
    ("sh588220", "科创100ETF鹏华"),
    ("sh588190", "科创100ETF银华"),
    ("sh588030", "科创100ETF博时"),
    ("sh589800", "科创综指ETF易方达"),
    ("sh589680", "科创综指ETF鹏华"),
    ("sh588170", "科创半导体ETF华夏"),
    ("sh588200", "科创芯片ETF嘉实"),
    ("sh512480", "半导体ETF国联安"),
    ("sz159995", "芯片ETF华夏"),
)
NAMES = dict(POOL)

USUAL_TIMES = 10
MINUTE_MIN = 5e7
RUN_MIN = 2e8
GAP_MIN = 3
BUY_PCT, SELL_PCT = 60, 40  # 主动买占到六成叫爆买，不到四成叫爆卖
ALERT_YI = 10  # 一段满这么多亿才推送

POLL_SEC = 3.0  # 开着推送时，盘中隔这么久看一次。行情也是 3 秒一跳，慢了会把成交记到后一分钟

TTL_SEC = 2.5
RETRY_SEC = 20.0
STALE_SEC = 30  # 停了这么久没取行情，中间的成交就分不清是哪一分钟的，要重新补齐
TIMEOUT_SEC = 6.0
WORKERS = 8

# 连续竞价的每一分钟，按开始时刻记。开盘和收盘的集合竞价每天都大，不算
SLOTS = (*range(570, 690), *range(780, 897))
_INDEX = {minute: i for i, minute in enumerate(SLOTS)}

Minutes = dict[int, tuple[float, float]]  # 第几分钟 → (成交额, 价格)
Sides = dict[int, tuple[float, float]]  # 第几分钟 → (主动买, 主动卖)，单位是手


def slot_of(clock: str) -> int | None:
    """``14:30:05`` → 第几分钟；不在连续竞价时段返回 None。"""
    return _INDEX.get(int(clock[0:2]) * 60 + int(clock[3:5]))


def clock_of(slot: int) -> str:
    return f"{SLOTS[slot] // 60:02d}:{SLOTS[slot] % 60:02d}"


def _trading_second(now: datetime) -> int:
    """今天到现在已经连续交易了多少秒，午休不算。"""
    sec = now.hour * 3600 + now.minute * 60 + now.second
    return max(0, min(sec, 41400) - 34200) + max(0, min(sec, 53820) - 46800)


# ---------------------------------------------------------------- 取数


def _get(url: str) -> bytes:
    headers = {"User-Agent": market_data._DEFAULT_UA, "Referer": "https://gu.qq.com/", "Accept-Encoding": "gzip"}
    with urllib_request.urlopen(urllib_request.Request(url, headers=headers), timeout=TIMEOUT_SEC) as resp:
        raw = resp.read()
        return gzip.decompress(raw) if resp.headers.get("Content-Encoding") == "gzip" else raw


def fetch_days(code: str) -> list[tuple[str, Minutes, float]]:
    """近五个交易日，最近一天在前：日期、每分钟的成交、当天累计成交额。"""
    data = json.loads(_get(f"https://ifzq.gtimg.cn/appstock/app/day/query?_var=&code={code}"))["data"][code]["data"]
    return [(str(d["date"]), per_minute(d["data"]), float(d["data"][-1].split(" ")[3])) for d in data if d["data"]]


def per_minute(rows: Iterable[str]) -> Minutes:
    """``HHMM 价格 累计手数 累计金额`` → 每一分钟；行情里的 HHMM 是这一分钟的结束时刻。"""
    out: Minutes = {}
    before = 0.0
    for row in rows:
        label, price, _, total = row.split(" ")[:4]
        slot = _INDEX.get(int(label[:2]) * 60 + int(label[2:]) - 1)
        if slot is not None:
            out[slot] = (float(total) - before, float(price))
        before = float(total)
    return out


def fetch_sides(code: str, first: int, last: int) -> Sides:
    """某一段时间里每分钟的主动买、主动卖，由逐笔成交倒推。"""
    base = f"https://stock.gtimg.cn/data/index.php?appn=detail&c={code}&action="
    start, end = f"{clock_of(first)}:00", f"{clock_of(last)}:59"
    rows: list[list[str]] = []
    for page, span in enumerate(_quoted(_get(f"{base}timeline"))):
        since, _, until = span.partition("~")
        if since <= end and until >= start:
            rows += [r.split("/") for r in _quoted(_get(f"{base}data&p={page}"))]
    return {slot: v for slot, v in split_sides(rows).items() if first <= slot <= last}


def _quoted(raw: bytes) -> list[str]:
    found = re.search(r'"(.*)"', raw.decode("gb18030", errors="replace"), re.S)
    return [part for part in found[1].split("|") if part] if found else []


def split_sides(rows: Iterable[list[str]]) -> Sides:
    """每笔是 3 秒内的合计。这些基金的买一卖一通常只差一厘，均价落在两者之间哪里，就知道买卖各占多少。

    逐笔里自带的买卖标记把整 3 秒都算成一边，和全天外盘内盘对不上，所以不用。
    """
    out: Sides = {}
    bid: int | None = None
    for row in rows:
        if len(row) != 7 or float(row[4]) <= 0:
            continue
        lots = float(row[4])
        ticks = float(row[5]) / lots * 10  # 均价，单位是厘
        low = math.floor(ticks + 0.02)
        share = ticks - low
        if share >= 0.02:
            bid = low
        elif bid is None:
            bid = low
            continue  # 头一笔全在一个价上，分不出方向
        elif low > bid:
            share, bid = 1.0, low - 1
        else:
            share, bid = 0.0, low
        slot = slot_of(row[1])
        if slot is not None:
            buy, sell = out.get(slot, (0.0, 0.0))
            out[slot] = (buy + share * lots, sell + (1 - share) * lots)
    return out


# ---------------------------------------------------------------- 判断


def usual_amounts(days: list[Minutes]) -> list[float]:
    """平时每分钟成交多少：不低于全天的中位数；同一时段（前后各两分钟）本来就热闹的，按那几天里最平静的一天算。

    取最平静的一天，是因为有的基金连着几天都在尾盘放量，取平均会把真的放量当成平常。
    """
    every = [amount for day in days for amount, _ in day.values()]
    if not every:
        return []
    flat = statistics.median(every)
    out = []
    for slot in range(len(SLOTS)):
        near = [[day[s][0] for s in range(slot - 2, slot + 3) if s in day] for day in days]
        out.append(max(flat, min((statistics.median(n) for n in near if n), default=0.0)))
    return out


def find_runs(minutes: Minutes, usual: list[float]) -> list[tuple[int, int]]:
    """放量的时间段：(第一分钟, 最后一分钟)。"""
    runs: list[tuple[int, int]] = []
    for slot in sorted(minutes):
        if minutes[slot][0] < max(USUAL_TIMES * usual[slot], MINUTE_MIN):
            continue
        if runs and slot - runs[-1][1] <= GAP_MIN + 1:
            runs[-1] = (runs[-1][0], slot)
        else:
            runs.append((slot, slot))
    return [r for r in runs if sum(minutes[s][0] for s in range(r[0], r[1] + 1) if s in minutes) >= RUN_MIN]


def describe(code: str, run: tuple[int, int], minutes: Minutes, usual: list[float], sides: Sides) -> dict[str, Any]:
    span = [s for s in range(run[0], run[1] + 1) if s in minutes]
    amount = sum(minutes[s][0] for s in span)
    normal = sum(usual[s] for s in span)
    buy = sum(sides[s][0] for s in span if s in sides)
    sell = sum(sides[s][1] for s in span if s in sides)
    buy_pct = round(100 * buy / (buy + sell)) if buy + sell else None
    before = minutes.get(run[0] - 1, minutes[run[0]])[1]
    price = minutes[run[1]][1]
    return {
        "code": code,
        "name": NAMES[code],
        "from": clock_of(run[0]),
        "to": clock_of(run[1]),
        "minutes": run[1] - run[0] + 1,
        "amount_yi": round(amount / 1e8, 1),
        "usual_yi": round(normal / 1e8, 2),
        "times": round(amount / normal) if normal else None,
        "buy_pct": buy_pct,
        "kind": "" if buy_pct is None else "爆买" if buy_pct >= BUY_PCT else "爆卖" if buy_pct <= SELL_PCT else "买卖都多",
        "price": price,
        "move_pct": round((price / before - 1) * 100, 2) if before else None,
    }


# ---------------------------------------------------------------- 推送


def push_on(cfg: dict[str, Any]) -> bool:
    """没设置过就算开着。"""
    conf = cfg.get("etf_burst")
    return bool(conf.get("push", True)) if isinstance(conf, dict) else True


def alerts_due(board: dict[str, Any], sent: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """该推送的几段，和更新后的记录。记录里是每只基金上次推到了几点，之后才开始的算新的一段。"""
    same_day = isinstance(sent, dict) and sent.get("day") == board["day"]
    done = dict(sent.get("funds") or {}) if same_day else {}
    due = []
    for row in board["rows"]:
        if row["live"] and row["amount_yi"] >= ALERT_YI and row["from"] > done.get(row["code"], ""):
            done[row["code"]] = row["to"]
            due.append(row)
    return due, {"day": board["day"], "funds": done}


def alert_text(row: dict[str, Any]) -> tuple[str, str, str]:
    """标题、正文、点开后的行情页。"""
    kind = row["kind"]
    label = kind if kind in ("爆买", "爆卖") else "放量"
    facts = [f"{row['from']} 开始", f"是平时的 {row['times']} 倍"]
    if row["buy_pct"] is not None:
        facts.append(f"主动买占 {row['buy_pct']}%")
    if row["move_pct"] is not None:
        facts.append(f"价格 {row['move_pct']:+.2f}%")
    caution = {
        "爆买": "看不出是谁在买，放量也不等于会涨。",
        "爆卖": "看不出是谁在卖，放量也不等于会跌。",
        "买卖都多": "买的和卖的差不多，看不出方向。",
    }.get(kind, "买卖方向还没算出来。")
    title = f"[{label}] {row['name']} {row['minutes']} 分钟成交 {row['amount_yi']:g} 亿"
    return title, "，".join(facts) + "。\n" + caution, f"https://quote.eastmoney.com/{row['code']}.html"


# ---------------------------------------------------------------- 盘中跟踪


class BurstWatch:
    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self._lock = threading.Lock()
        self._busy = threading.Lock()
        self._until = 0.0
        self._phase = ""
        self._second = 0  # 最近一次取行情时，今天已经交易了多少秒
        self._rebuilt = -math.inf
        self.day = ""
        self.failed = False
        self.reading = False  # 正在从头读，页面过几秒再来取
        self._usual: dict[str, list[float]] = {}
        self._minutes: dict[str, Minutes] = {}
        self._sides: dict[str, Sides] = {}
        self._last: dict[str, tuple[float, float | None, float | None]] = {}

    def update(self, now: datetime | None = None) -> None:
        """该更新时更新一次；别处正在更新就不重复。"""
        if time.monotonic() < self._until or not self._busy.acquire(blocking=False):
            return
        try:
            self.refresh(now)
        finally:
            self._busy.release()

    def kick(self) -> None:
        """同上，但放到后台，不让页面等。"""
        if time.monotonic() >= self._until and not self._busy.locked():
            threading.Thread(target=self.update, daemon=True, name="etf-burst").start()

    def refresh(self, now: datetime | None = None) -> None:
        now = now or datetime.now(market_data.BEIJING_TZ)
        try:
            self._step(now)
            self.failed = False
            self._until = time.monotonic() + TTL_SEC
        except Exception as exc:  # 行情源出任何问题都不该影响别的功能
            if not self.failed:
                self.logger.warning("基金异动：行情没取到 %s", exc)
            self.failed = True
            self._until = time.monotonic() + RETRY_SEC

    def _step(self, now: datetime) -> None:
        second = _trading_second(now) if now.weekday() < 5 else 0
        phase = f"{now:%Y%m%d}-{'开盘前' if second == 0 else '盘中' if now.hour < 15 else '收盘后'}"
        if phase != self._phase or second - self._second > STALE_SEC:
            self.rebuild()
            self._phase = phase
        elif market_data.is_continuous_trading(now):
            quotes, err = market_data.fetch_quotes(list(NAMES), timeout=TIMEOUT_SEC)
            if err:
                raise RuntimeError(err)
            if all(q.date.replace("-", "") <= self.day for q in quotes.values()):
                self.add(quotes)
            elif time.monotonic() - self._rebuilt > RETRY_SEC:
                self.rebuild()  # 刚开盘时分钟数据还停在昨天，隔一会儿再读
        self._second = second

    def rebuild(self) -> None:
        """从头读一遍：平时的量、今天每分钟的成交；放量的那几段随后补上买卖方向。"""
        self._rebuilt = time.monotonic()
        self.reading = True
        try:
            self._read_all()
        finally:
            self.reading = False

    def _read_all(self) -> None:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            got = [(code, days) for code, days in pool.map(self._try_days, NAMES) if days]
            if not got:
                raise RuntimeError("分钟成交为空")
            day = max(days[0][0] for _, days in got)
            sides = self._sides if day == self.day else {}
            usual: dict[str, list[float]] = {}
            minutes: dict[str, Minutes] = {}
            last: dict[str, tuple[float, float | None, float | None]] = {}
            for code, days in got:
                normal = usual_amounts([m for d, m, _ in days if d != day])
                if not normal:
                    continue
                usual[code], minutes[code] = normal, {}
                for d, today, total in days:
                    if d == day:
                        minutes[code], last[code] = today, (total, None, None)
            with self._lock:
                self.day, self._usual, self._minutes, self._sides, self._last = day, usual, minutes, sides, last
            jobs = [(c, run) for c in minutes for run in find_runs(minutes[c], usual[c]) if not _covered(run, minutes[c], sides.get(c, {}))]
            for code, found in pool.map(self._try_sides, jobs):
                with self._lock:
                    sides.setdefault(code, {}).update(found)

    def _try_days(self, code: str) -> tuple[str, list[tuple[str, Minutes, float]]]:
        try:
            return code, fetch_days(code)
        except Exception:
            return code, []

    def _try_sides(self, job: tuple[str, tuple[int, int]]) -> tuple[str, Sides]:
        code, run = job
        try:
            return code, fetch_sides(code, *run)
        except Exception:
            return code, {}

    def add(self, quotes: dict[str, market_data.Quote]) -> None:
        """把一次行情和上一次相减，差出来的成交记到行情时刻所在的那一分钟，和官方分钟成交的算法一样。"""
        with self._lock:
            for code, q in quotes.items():
                minutes = self._minutes.get(code)
                slot = slot_of(q.updated_at) if len(q.updated_at) >= 5 else None
                if minutes is None or slot is None:
                    continue
                last = self._last.get(code)
                if last is not None and q.amount <= last[0]:
                    continue  # 没有新成交；行情源偶尔也会倒回几秒前的数
                self._last[code] = (q.amount, q.buy_lots, q.sell_lots)
                if last is None:
                    continue
                minutes[slot] = (minutes.get(slot, (0.0, 0.0))[0] + q.amount - last[0], q.price)
                if q.buy_lots is not None and q.sell_lots is not None and last[1] is not None and last[2] is not None:
                    sides = self._sides.setdefault(code, {})
                    buy, sell = sides.get(slot, (0.0, 0.0))
                    sides[slot] = (buy + max(0.0, q.buy_lots - last[1]), sell + max(0.0, q.sell_lots - last[2]))

    def payload(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(market_data.BEIJING_TZ)
        today = self.day == f"{now:%Y%m%d}"
        slot = slot_of(f"{now:%H:%M}") if today else None  # 午休和收盘后没有「正在放量」
        with self._lock:
            rows = []
            for code, minutes in self._minutes.items():
                for run in find_runs(minutes, self._usual[code]):
                    row = describe(code, run, minutes, self._usual[code], self._sides.get(code, {}))
                    row["live"] = slot is not None and slot - run[1] <= GAP_MIN
                    rows.append(row)
            rows.sort(key=lambda r: (r["live"], r["to"], r["amount_yi"]), reverse=True)
            return {
                "day": self.day,
                "today": today,
                "failed": self.failed,
                "reading": self.reading,
                "count": len(self._minutes),
                "rows": rows,
            }


def _covered(run: tuple[int, int], minutes: Minutes, sides: Sides) -> bool:
    """这一段的买卖方向是不是大体都有了。"""
    known = sum((sides[s][0] + sides[s][1]) * 100 * minutes[s][1] for s in range(run[0], run[1] + 1) if s in sides and s in minutes)
    return known >= 0.8 * sum(minutes[s][0] for s in range(run[0], run[1] + 1) if s in minutes)
