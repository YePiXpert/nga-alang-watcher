"""拿最近 40 来天的行情，把 AI 阿狼从头跑一遍，结果写进 server/alang_tested.json，成绩单拿它当底数。

    python3 tools/alang_replay.py [行情文件]

行情文件还没有就现下载、存下来，下次直接用；不写就不留。4 核机器上要三四分钟。

和盘中真跑的不一样在哪：
- 行情是新浪的 5 分钟线，中间那几分钟按匀速补上：几分钟以上的走势是准的，一分钟里的尖峰看不到；
- 不问 AI，程序说条件够了就当它也同意；真跑的时候它会拦掉一部分买；
- 没有基金份额、隔夜美股和指数基金异动。
不推送，不碰线上的记录，也用不到持仓。改了 alang_rules.json 里的 board，或者改了什么时候叫买叫卖，要重跑一遍。
"""

from __future__ import annotations

from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import pickle
import sys
import tempfile
from typing import Any
from urllib import request as urllib_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import market_data  # noqa: E402
from server import alang_ai as ai, alang_facts as facts, alang_score, alang_watch  # noqa: E402

LOG = logging.getLogger("alang-replay")
LOG.disabled = True
STEP = timedelta(seconds=6)
BEFORE = 4  # 盘中也只有前 4 天的分钟线
BARS = 200
URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol={}&scale=5&ma=no&datalen=1970"
HEADERS = {"User-Agent": market_data._DEFAULT_UA, "Referer": "https://finance.sina.com.cn/"}

# ---------------------------------------------------------------- 行情


def again(fetch: Any, *args: Any) -> Any:
    for left in (2, 1, 0):
        try:
            return fetch(*args)
        except Exception:
            if not left:
                raise


def five_minutes(code: str) -> list[dict[str, str]]:
    with urllib_request.urlopen(urllib_request.Request(URL.format(code), headers=HEADERS), timeout=15) as resp:
        return json.loads(resp.read()) or []


def read(code: str) -> dict[str, list[Any]]:
    """一只标的的分钟线（补出来的）、15 分钟线和日K。"""
    daily = facts.parse_bars(again(market_data.fetch_daily_kline_rows, code, 160, 8))
    by_date: dict[str, list[dict[str, str]]] = {}
    for row in again(five_minutes, code):
        by_date.setdefault(row["day"][:10], []).append(row)
    days, bars = [], []
    for date, rows in sorted(by_date.items()):
        if len(rows) < 48 or rows[0]["day"][11:16] != "09:35":
            continue  # 没走完的、缺了一截的
        price, lots, yuan = float(rows[0]["open"]), 0.0, 0.0
        day = facts.Day(date, next((b.close for b in reversed(daily) if b.at < date), 0.0), {0: (price, 0.0)}, {0: 0.0})
        for row in rows:
            end = market_data.hhmm_to_slot(row["day"][11:16]) or 0
            start = max(day.minutes)
            if start == market_data.SLOT_LUNCH:  # 13:00 和 11:30 是同一刻
                start += 1
                day.minutes[start], day.volumes[start] = (price, yuan), lots
            close, volume, amount = float(row["close"]), float(row["volume"]) / 100, float(row["amount"])
            for s in range(start + 1, end + 1):
                part = (s - start) / (end - start)
                day.minutes[s], day.volumes[s] = (round(price + (close - price) * part, 4), yuan + amount * part), lots + volume * part
            price, lots, yuan = close, lots + volume, yuan + amount
        days.append(day)
        for i in range(0, len(rows), 3):
            three = rows[i : i + 3]
            stamp = three[-1]["day"][:16].translate(str.maketrans("", "", "-: "))
            bars.append(facts.Bar(stamp, float(three[0]["open"]), float(three[-1]["close"]), max(float(r["high"]) for r in three), min(float(r["low"]) for r in three)))
    return {"days": days[::-1], "bars": bars, "daily": daily}


class History:
    """存下来的行情，截到某一刻。closed 和 update 是盘中循环要的。"""

    closed = False

    def __init__(self, path: Path) -> None:
        self.quotes: dict[str, dict[str, list[Any]]] = pickle.loads(path.read_bytes())
        self.dates = sorted(d.date for d in self.quotes[facts.T170]["days"])
        self._kept: facts.Tape | None = None

    def update(self, now: datetime) -> bool:
        return True

    def at(self, now: datetime, bursts: list[dict[str, Any]]) -> facts.Tape:
        if self._kept and f"{self._kept.now:%Y%m%d%H%M}" == f"{now:%Y%m%d%H%M}":
            return self._kept
        date, stamp, slot = f"{now:%Y-%m-%d}", f"{now:%Y%m%d%H%M}", market_data.hhmm_to_slot(f"{now:%H:%M}") or 0
        tape = facts.Tape(now)
        for code, got in self.quotes.items():
            for i, day in enumerate(got["days"]):
                if day.date == date:
                    upto = lambda line: {s: v for s, v in line.items() if s <= slot}  # noqa: E731
                    tape.today[code] = facts.Day(date, day.prev_close, upto(day.minutes), upto(day.volumes))
                    tape.before[code] = got["days"][i + 1 : i + 1 + BEFORE]
            last = bisect_right([b.at for b in got["bars"]], stamp)
            tape.bars[code] = got["bars"][max(0, last - BARS) : last]
            tape.daily[code] = [b for b in got["daily"] if b.at < date]
        self._kept = tape
        return tape


def clocks(date: str, step: timedelta) -> list[datetime]:
    """一天里每隔 step 的时刻，午休跳过。"""
    out: list[datetime] = []
    for start, end in (("09:30:00", "11:30:24"), ("13:00:00", "15:00:36")):
        now, last = (datetime.fromisoformat(f"{date} {t}").replace(tzinfo=market_data.BEIJING_TZ) for t in (start, end))
        while now <= last:
            out.append(now)
            now += step
    return out


# ---------------------------------------------------------------- 跑

_history: History


def _open(path: Path) -> None:
    global _history
    _history = History(path)


def numbers_of(date: str) -> dict[tuple[str, int], dict[str, Any]]:
    """一天里每一分钟的数字，没提醒过买时的。"""
    return {(f"{now:%Y%m%d%H%M}", -1): facts.measure(_history.at(now, [])) for now in clocks(date, timedelta(minutes=1))}


def play(path: Path) -> dict[str, Any]:
    history = History(path)
    dates = history.dates[1:]  # 头一天没有「昨天」可比
    with ProcessPoolExecutor(max(1, (os.cpu_count() or 2) - 1), initializer=_open, initargs=(path,)) as pool:
        kept = {k: v for one in pool.map(numbers_of, dates) for k, v in one.items()}
    real = facts.measure

    def measure(tape: facts.Tape) -> dict[str, Any]:  # 同一分钟的数字都一样，算一次就够
        key = (f"{tape.now:%Y%m%d%H%M}", tape.bought)
        if key not in kept:
            kept[key] = real(tape)
        return dict(kept[key])

    def agree(cfg: dict[str, Any], messages: list[dict[str, str]], **more: Any) -> ai.Reply:
        values, clock = watch.values, f"{watch.seen:%H:%M}"
        ok = {act: not ai.against(watch.book, values, clock, act) for act in ai.ACTS}
        say = "可以买" if ok["T进"] else "该卖了" if ok["T出"] else "等"
        view = {"look": "试跑", "say": "试跑。", "t": say, "buy": "到了" if ok["加仓"] else "没到", "miss": "", "plans": [], "cite": [watch.book.rules[0].id], "odd": []}
        return ai.Reply(json.dumps(view, ensure_ascii=False), 1.5, {}, "stop")

    facts.measure, facts.describe = measure, lambda tape, values: ""
    with tempfile.TemporaryDirectory() as folder:
        watch = alang_watch.AlangWatch(LOG, Path(folder) / "alang_ai.json", tape=history, ask=agree, inline=True)
        watch.score.tested = {}
        for date in dates:
            for now in clocks(date, STEP):
                for alert in watch.step(now, {"api_key": "x"}, [], []):
                    watch.delivered(alert, True, now)  # 没送到的，那一笔第二天会接着盯
        rounds, hits = watch.score.doc["rounds"], watch.score.doc["hits"]
    return {"from": dates[0], "to": dates[-1], "days": len(dates), "usual": usual(history, dates), "rounds": [r for r in rounds if r["how"]], "hits": hits}


def usual(history: History, dates: list[str]) -> dict[str, float]:
    """随便挑一刻，半小时后 170 是涨是跌的比例；和这一刻买、拿 KEEP_DAYS 天，平均赚百分之几。"""
    days = {d.date: {s: round(p, 3) for s, (p, _) in d.minutes.items()} for d in history.quotes[facts.T170]["days"] if d.date in dates}
    moves = [price[s + alang_score.HALF] - p for price in days.values() for s, p in price.items() if s + alang_score.HALF in price]
    kept = [(days[later][market_data.SLOT_CLOSE] / p - 1) * 100 for date, later in zip(dates, dates[alang_score.KEEP_DAYS :]) for p in days[date].values()]
    return {"涨": round(sum(m > 0 for m in moves) / len(moves), 4), "跌": round(sum(m < 0 for m in moves) / len(moves), 4), "加": round(sum(kept) / len(kept), 2) if kept else 0.0}


def text_of(out: dict[str, Any]) -> str:
    """一笔一行，改了规矩重跑以后好对比。"""
    head = json.dumps({k: v for k, v in out.items() if not isinstance(v, list)}, ensure_ascii=False)[1:-1]
    rows = {k: ",\n".join("  " + json.dumps(r, ensure_ascii=False) for r in v) for k, v in out.items() if isinstance(v, list)}
    return "{" + ",\n".join([head, *(f' "{k}": [\n{v}\n ]' for k, v in rows.items())]) + "\n}\n"


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(folder) / "quotes.pickle"
        if not path.exists():
            with ThreadPoolExecutor(5) as pool:
                path.write_bytes(pickle.dumps(dict(zip(facts.CODES, pool.map(read, facts.CODES)))))
        out = play(path)
    alang_score.TESTED_PATH.write_text(text_of(out), encoding="utf-8")
    print(f"{out['from']} 到 {out['to']}，{out['days']} 天")
    for first in alang_score.KINDS:
        print(alang_score.total(out["rounds"], first))


if __name__ == "__main__":
    main()
