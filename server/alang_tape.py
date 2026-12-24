"""把实时行情续成 alang_facts 要的盘面。

- 前几天的分钟线、日K、基金份额和隔夜美股，每天开盘前读一次；今天的分钟线由 3 秒一次的行情续上，中途启动先把前面的补齐；
- 每分钟记的是整点那一下的累计成交，和行情源的分钟线、和昨天同一时刻比才对得上；断过一阵，那几分钟就空着，
  再从分钟线里补，不拿晚到的数顶替，不然看上去就像突然缩量、放量；
- 行情自己带的时间落后太多，就当作断了，不当成现在的价格；
- 大光和 170 的 15 分钟线每到收线时再取一次；取不到就用分钟线拼；
- 补分钟线、取 15 分钟线都在旁边的线程里，最多等 2 秒：行情源卡住的时候，盯条件不能跟着停。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import logging
from queue import SimpleQueue
import threading
import time
from typing import Any, Callable, TypeVar
from urllib import parse as urllib_parse, request as urllib_request

from core import market_data
from server import alang_facts as facts
from server.alang_facts import Bar, Day, Tape

NEEDED = {facts.SH: "上证", facts.SZ: "深证", facts.DAGUANG: "大光", facts.T170: "170"}  # 少了这几只就没法判断
WITH_BARS = (facts.DAGUANG, facts.T170)
WITH_DAILY = (facts.DAGUANG, facts.T170, facts.SH, facts.KC50)
US = {"us.IXIC": "纳斯达克", "usNVDA.OQ": "英伟达", "usAVGO.OQ": "博通"}
SHARE_DAYS = 6

WORKERS = 6
TIMEOUT_SEC = 6.0
ASIDE_SEC = 2.0  # 旁边的线程平时不到一秒就取回来；过了这么久还没好，先看盘，取到了下次再并进来
STUCK_SEC = 120.0  # 取了这么久还没回来，当它回不来了，可以再取
LATE_SEC = 60  # 行情自己带的时间落后这么多，就是停住了
BOOK_SEC = (-5, 20)  # 整点前后这几秒里的行情，才能当这一分钟的数
RETRY_SEC = 20.0
IDLE_SEC = 300.0  # 行情的日期不是今天（休市），隔这么久再看一次
BAR_TRIES = 8

T = TypeVar("T")


def trading_now(now: datetime) -> bool:
    """盘中。开盘前一分钟先把历史读好；收盘后多看几十秒，把集合竞价那一笔记进来。"""
    clock = now.hour * 10000 + now.minute * 100 + now.second
    return now.weekday() < 5 and (92900 <= clock <= 113030 or 130000 <= clock <= 150040)


def _ticks(clock: str) -> int:
    """开盘以来走了多少秒：午休不算，收盘集合竞价那三分钟也不算（指数那时一分钟才跳一次）。"""
    hour, minute, sec = (int(x) for x in clock.split(":"))
    at = hour * 3600 + minute * 60 + sec
    return min(max(at - 34200, 0), 7200) + min(max(at - 46800, 0), 7020)


# ---------------------------------------------------------------- 取数


def fetch_shares(day: str) -> dict[str, float]:
    """上交所公布的那天收盘后的基金份额（亿份）；还没公布或者休市时为空。"""
    query = urllib_parse.urlencode(
        {"isPagination": "true", "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1", "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": day}
    )
    req = urllib_request.Request(
        f"https://query.sse.com.cn/commonQuery.do?{query}", headers={"User-Agent": market_data._DEFAULT_UA, "Referer": "https://www.sse.com.cn/"}
    )
    with urllib_request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        rows = json.loads(resp.read()).get("result") or []
    return {r["SEC_CODE"]: float(r["TOT_VOL"]) / 1e4 for r in rows if r.get("SEC_CODE") in facts.FUND_NAMES}


def fetch_night(code: str, today: str) -> float | None:
    """昨晚美股收盘的涨跌幅；最近一天离得太远（长假、停更）就不要。"""
    data = facts._json(f"https://ifzq.gtimg.cn/appstock/app/usfqkline/get?param={code},day,,,8,qfq", TIMEOUT_SEC)["data"][code]
    rows = [r for r in data.get("qfqday") or data.get("day") or [] if r[0] < today]
    if len(rows) < 2 or datetime.fromisoformat(today) - datetime.fromisoformat(rows[-1][0]) > timedelta(days=4):
        return None
    return (float(rows[-1][2]) / float(rows[-2][2]) - 1) * 100


def _until(day: Day, now: datetime) -> Day:
    """只留已经走完的分钟。"""
    slot = market_data.hhmm_to_slot(f"{now:%H:%M}") or 0
    day.minutes = {s: v for s, v in day.minutes.items() if s <= slot}
    day.volumes = {s: v for s, v in day.volumes.items() if s <= slot}
    return day


def bar_of(day: Day, end: int) -> Bar | None:
    """用分钟线拼一根收在 end 的 15 分钟线。"""
    span = [day.minutes[s][0] for s in range(end - facts.BAR_MIN, end + 1) if s in day.minutes and s != market_data.SLOT_LUNCH + 1]
    if not span:
        return None
    return Bar(f"{day.date.replace('-', '')}{facts.clock_of(end).replace(':', '')}", span[0], span[-1], max(span), min(span))


# ---------------------------------------------------------------- 实时


class LiveTape:
    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self.date = ""
        self.failed = False
        self.closed = False  # 行情的日期不是今天，多半是休市
        self.why = ""  # 盘面用不了的原因，给网页看
        self._again = 0.0  # 行情出错后，到这个时刻才再试
        self._history = ""  # 日K、份额、美股是哪天读的
        self._real: dict[str, list[Bar]] = {}  # 行情源给的 15 分钟线，只要收完的；bars 里还没取到的那几根是拼的
        self._tries: dict[str, int] = {}  # 每一根去取过几次
        self._fill_at = 0.0  # 下一次能补分钟线的时刻
        self._busy: dict[str, float] = {}  # 旁边正在取什么，从什么时候开始的
        self._arrived: SimpleQueue[tuple[str, str, dict[str, Any], dict[str, str], Callable[[dict[str, Any]], None]]] = SimpleQueue()
        self._missed: dict[str, str] = {}  # 这一轮没取到的，和原因
        self._told: set[str] = set()  # 日志里已经写过没取到的
        self.today: dict[str, Day] = {}
        self.before: dict[str, list[Day]] = {}
        self.bars: dict[str, list[Bar]] = {}
        self.daily: dict[str, list[Bar]] = {}
        self.last: dict[str, float] = {}
        self.stamps: dict[str, int] = {}  # 每只的行情自己带的时间（开盘以来第几秒）
        self.lows: dict[str, float] = {}
        self.highs: dict[str, float] = {}
        self.fell: dict[str, int] = {}
        self.shares: list[tuple[str, dict[str, float]]] = []
        self.night: list[tuple[str, float]] = []

    def update(self, now: datetime) -> bool:
        """续上这一刻的行情；返回盘面能不能用，不能用的原因在 why 里。不往外抛。"""
        if time.monotonic() < self._again:
            return False
        detail = ""
        try:
            self.why = detail = self._follow(now)
        except Exception as exc:  # 行情源出任何问题都不该影响别的功能
            self.why, detail, self._again = "行情没取到，过一会儿再试", f"行情没取到 {exc}", time.monotonic() + RETRY_SEC
        down = bool(self.why) and not self.closed
        if down and not self.failed:
            self.logger.warning("AI 阿狼：%s", detail)
        elif self.failed and not self.why:
            self.logger.info("AI 阿狼：行情接上了")
            self._told.clear()
        self.failed = down
        self._report()
        return not self.why

    def _follow(self, now: datetime) -> str:
        """取一次行情，返回盘面用不了的原因。"""
        if self.date != f"{now:%Y-%m-%d}":
            self.read(now)
        quotes, err = market_data.fetch_quotes(list(facts.CODES), timeout=TIMEOUT_SEC)
        if err:
            raise RuntimeError(err)
        self.add(now, quotes)
        self.closed = not self.last
        if self.closed:  # 休市那天行情源照样有回应，日期是上一个交易日
            self._again = time.monotonic() + (RETRY_SEC if f"{now:%H:%M}" < "09:40" else IDLE_SEC)
            return "还没开盘" if f"{now:%H:%M}" < "09:30" else "行情还停在上一个交易日，今天可能休市"
        self._collect()
        self.fill(now)
        self.close_bars(now)
        late = {c: _ticks(f"{now:%H:%M:%S}") - self.stamps.get(c, 0) for c in NEEDED}
        worst = max(late, key=lambda c: late[c])
        long = f"{late[worst]} 秒" if late[worst] < 120 else f"{late[worst] // 60} 分钟"
        return f"{NEEDED[worst]}的行情停住了，{long}没动" if late[worst] > LATE_SEC else ""

    def read(self, now: datetime) -> None:
        """补齐今天已经走过的和前几天的。正在走的这一分钟，行情源也给，可它的成交还没走完，不要。"""
        date = f"{now:%Y-%m-%d}"
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            days = dict(zip(facts.CODES, pool.map(lambda c: self._try(facts.fetch_days, c, default=[]), facts.CODES)))
            if not all(days[c] for c in NEEDED):
                raise RuntimeError("分钟线不全")
            if self._history != date:
                daily = dict(zip(WITH_DAILY, pool.map(lambda c: self._try(facts.fetch_daily, c, default=[]), WITH_DAILY)))
                if not all(daily.values()):
                    raise RuntimeError("日K不全")
                past = [b.at for b in daily[facts.SH] if b.at < date][-SHARE_DAYS:]
                shares = zip(past, pool.map(lambda d: self._try(fetch_shares, d, default={}), past))
                night = zip(US.values(), pool.map(lambda c: self._try(fetch_night, c, date, default=None), US))
                self.daily = daily
                self.shares = sorted(((d, s) for d, s in shares if s), reverse=True)
                self.night = [(name, pct) for name, pct in night if pct is not None]
                self._history = date
        if self.date != date:
            self.last, self.lows, self.highs, self.fell, self.stamps = {}, {}, {}, {}, {}
            self.bars, self._real, self._tries, self._told = {}, {}, {}, set()
        self.date = date
        self.today = {c: _until(d, now) for c, found in days.items() for d in found if d.date == date}
        self.before = {c: [d for d in found if d.date < date] for c, found in days.items()}

    def _try(self, fetch: Callable[..., T], *args: Any, default: T) -> T:
        try:
            return fetch(*args)
        except Exception as exc:
            self._missed[str(args[0])] = str(exc) or type(exc).__name__
            return default

    def _aside(self, what: str, codes: list[str], fetch: Callable[[str], T], merge: Callable[[dict[str, T]], None]) -> bool:
        """在旁边的线程里取，取回来的由盯盘的线程并进来。同一样东西一次只取一份；返回这次有没有去取。"""
        if time.monotonic() - self._busy.get(what, -STUCK_SEC) < STUCK_SEC:
            return False
        self._busy[what], date = time.monotonic(), self.date

        def job() -> None:
            found: dict[str, T] = {}
            missed: dict[str, str] = {}

            def one(code: str) -> None:
                try:
                    found[code] = fetch(code)
                except Exception as exc:
                    missed[code] = str(exc) or type(exc).__name__

            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                list(pool.map(one, codes))
            self._arrived.put((what, date, found, missed, merge))

        worker = threading.Thread(target=job, daemon=True, name="alang-fetch")
        worker.start()
        worker.join(ASIDE_SEC)
        self._collect()
        return True

    def _collect(self) -> None:
        while not self._arrived.empty():
            what, date, found, missed, merge = self._arrived.get()
            self._busy.pop(what, None)
            self._missed.update(missed)
            if date == self.date:
                merge(found)

    def _report(self) -> None:
        """没取到的，断一次只在日志里写一行。"""
        fresh = [name for name in self._missed if name not in self._told]
        if fresh:
            self.logger.info("AI 阿狼：%d 项行情没取到，%s：%s", len(fresh), fresh[0], self._missed[fresh[0]])
        self._told.update(self._missed)
        self._missed.clear()

    def add(self, now: datetime, quotes: dict[str, market_data.Quote]) -> None:
        slot, clock, start = market_data.hhmm_to_slot(f"{now:%H:%M}"), _ticks(f"{now:%H:%M:%S}"), _ticks(f"{now:%H:%M}:00")
        for code, q in quotes.items():
            if slot is None or q.price <= 0 or q.is_suspended or q.date != self.date:
                continue
            told = _ticks(q.updated_at) if q.updated_at.count(":") == 2 else clock
            if clock - told > LATE_SEC:
                continue  # 停住了的旧行情
            day = self.today.setdefault(code, Day(self.date, q.prev_close))
            day.prev_close = q.prev_close or day.prev_close
            self.last[code], self.stamps[code] = q.price, told
            if q.low > 0 and q.high > 0:
                if q.low < self.lows.get(code, 0.0):
                    self.fell[code] = slot
                self.lows[code], self.highs[code] = q.low, q.high
            # 整点后的第一笔就是这一分钟的数；中午和收盘是最后一分钟，要一直更新
            if slot in (market_data.SLOT_LUNCH, market_data.SLOT_CLOSE) or (slot not in day.minutes and BOOK_SEC[0] <= told - start <= BOOK_SEC[1]):
                day.minutes[slot], day.volumes[slot] = (q.price, q.amount), q.volume

    def fill(self, now: datetime) -> None:
        """断过一阵，没记上的那几分钟从分钟线里补。"""
        slot = market_data.hhmm_to_slot(f"{now:%H:%M}") or 0
        short = [c for c, d in self.today.items() if len(d.minutes) <= slot and any(s not in d.minutes for s in range(slot + (now.second >= BOOK_SEC[1])))]
        if not short or time.monotonic() < self._fill_at:
            return
        self._fill_at = time.monotonic() + RETRY_SEC

        def merge(found: dict[str, list[Day]]) -> None:
            for code, days in found.items():
                for day in (_until(d, now) for d in days if d.date == self.date):  # 按去取的那一刻截断：并进来的时候已经走完的，取的时候可能还没走完
                    self.today[code].minutes = {**day.minutes, **self.today[code].minutes}
                    self.today[code].volumes = {**day.volumes, **self.today[code].volumes}

        self._aside("分钟线", short, facts.fetch_days, merge)

    def close_bars(self, now: datetime) -> None:
        """刚收了一根 15 分钟线就去取；行情源可能晚几秒，没有就先用分钟线拼，下次再取。"""
        slot = market_data.hhmm_to_slot(f"{now:%H:%M}") or 0
        minute = slot if slot <= market_data.SLOT_LUNCH else slot - 1
        ends = [e if e <= market_data.SLOT_LUNCH else e + 1 for e in range(facts.BAR_MIN, minute + 1, facts.BAR_MIN)]
        if not ends:
            return
        closed = {f"{now:%Y%m%d}{facts.clock_of(e).replace(':', '')}": e for e in ends}
        last = max(closed)

        def merge(found: dict[str, list[Bar]]) -> None:
            self._real.update({c: [b for b in rows if b.at <= last] for c, rows in found.items()})  # 正在走的那根行情源也给，不要

        short = [c for c in WITH_BARS if not any(b.at == last for b in self._real.get(c, []))]
        if short and self._tries.get(last, 0) < BAR_TRIES and self._aside("15 分钟线", short, facts.fetch_bars, merge):
            self._tries[last] = self._tries.get(last, 0) + 1
        for code in WITH_BARS:
            real = self._real.get(code, [])
            lack = [e for at, e in closed.items() if not any(b.at == at for b in real)] if code in self.today else []
            self.bars[code] = [*real, *(bar for bar in (bar_of(self.today[code], e) for e in lack) if bar)]

    def at(self, now: datetime, bursts: list[dict[str, Any]]) -> Tape:
        stamp = f"{now:%Y%m%d%H%M}"
        bars = {c: [b for b in rows if b.at <= stamp] for c, rows in self.bars.items()}
        return Tape(now, self.today, self.before, bars, self.daily, self.lows, self.highs, self.last, bursts, self.shares, self.night, self.fell)
