"""AI 阿狼的成绩单：叫过的每一笔、每个条件到了以后 170 怎么走，都记下来，对的错的都留着。

- 一笔有头有尾：先买后卖，或者先卖后接回。按提醒那一刻的价格算，没算手续费；没叫接回的，当天收盘算；买了没叫卖的，
  一直盯到不再盯的那天收盘；「买入条件到了」他没说什么时候卖，拿满 5 个交易日算；
- 他盯的条件每到一次记一次，半小时后看 170 有没有往该走的方向走；
- 上线以前的，是拿行情把程序从头跑一遍得来的（tools/alang_replay.py），存在 alang_tested.json，格式一样，和上线以后的分开数；
- 光看对了几次、赚了多少没有用，要和「随便挑一刻」比：跌的日子多，闭着眼说跌也能对一半多；行情在涨，随便哪天买、拿 5 天也是赚的。
"""

from __future__ import annotations

from datetime import datetime
from itertools import takewhile
import logging
import math
from pathlib import Path
from typing import Any, Iterable

from core import market_data
from core.storage import read_json_dict, write_json_atomic

TESTED_PATH = Path(__file__).with_name("alang_tested.json")
KINDS = {"买": "先买后卖", "卖": "先卖后接回", "加": "买入条件到了"}
KEEP_DAYS = 5  # 「买入条件到了」拿几个交易日算一笔，程序定的
HALF, LATE = 30, 5  # 半小时后对一次；断过行情、晚了 5 分钟以上的不算
APART = 45  # 同一个条件隔这么多分钟才再记一次
WANT = {"t_buy": "涨", "t_sell": "跌", "t_no": "跌", "care": "跌", "risk": "跌"}  # 这类条件到了以后，170 往哪走才算对
ENOUGH, CLEAR = 20, 2.0  # 至少 20 次，而且和随便挑差出两个标准误，才说准或不准；程序定的
SHOWN = 10  # 页面上列最近几笔


def gain(one: dict[str, Any]) -> float:
    """这一笔赚了百分之几。先卖的，卖得比接回来贵才算赚。"""
    start, end = one["price"], one["end_price"]
    return round((start / end if one["first"] == "卖" else end / start) * 100 - 100, 2)


def total(rounds: Iterable[dict[str, Any]], first: str) -> dict[str, Any]:
    """这一种走完了的一共几笔、赚几笔、合计多少（每笔用同样多的钱）。"""
    done = [(gain(r), r["date"]) for r in rounds if r["first"] == first and r["how"] and r.get("end_price")]
    worst = min(done, default=(0.0, ""))
    return {
        "name": KINDS[first],
        "n": len(done),
        "won": sum(g > 0 for g, _ in done),
        "sum": round(sum(g for g, _ in done), 2),
        "worst": {"gain": worst[0], "date": worst[1]},
    }


def tally(hits: Iterable[dict[str, Any]], key: str, want: str) -> dict[str, int]:
    """某个条件到了以后，对过几次、几次走对了。"""
    moves = [h["half"] for h in hits if h["k"] == key and h.get("half") is not None]
    return {"n": len(moves), "right": sum(m > 0 if want == "涨" else m < 0 for m in moves)}


def verdict(known: int, right: int, usual: float) -> str:
    """和随便挑一刻比，准不准。usual 是随便挑也能对的比例。"""
    if known < ENOUGH:
        return "次数太少"
    apart = (right - known * usual) / math.sqrt(known * usual * (1 - usual))
    return "比随便挑准" if apart >= CLEAR else "不如随便挑" if apart <= -CLEAR else "和随便挑差不多"


class Score:
    """上线以后的记录存在自己的文件里，一直留着。由盘中循环在锁里调用。"""

    def __init__(self, path: Path, logger: logging.Logger, tested: Path = TESTED_PATH) -> None:
        self.path, self.logger = path, logger
        self.doc = read_json_dict(path)
        for key in ("days", "rounds", "hits"):
            self.doc.setdefault(key, [])
        self.tested = read_json_dict(tested)
        self._day = ""
        self._was: set[str] = set()  # 今天已经算到过、还没走开的条件
        self._dirty = False

    # ------------------------------------------------------------ 一笔一笔的买卖

    def _open(self) -> list[dict[str, Any]]:
        return [r for r in self.doc["rounds"] if not r["how"]]

    def start(self, first: str, now: datetime, price: float) -> None:
        date = f"{now:%Y-%m-%d}"
        if first != "加" or all((r["first"], r["date"]) != (first, date) for r in self.doc["rounds"]):  # 买入条件一天里到过几次的，算头一次
            self._add(first, date, f"{now:%H:%M}", price)

    def _add(self, first: str, date: str, at: str, price: float) -> dict[str, Any]:
        one = {"first": first, "date": date, "at": at, "price": price, "how": ""}
        self.doc["rounds"].append(one)
        self._dirty = True
        return one

    def finish(self, first: str, now: datetime, price: float) -> dict[str, Any] | None:
        """叫了卖、叫了接回，把没走完的那一笔结了，返回它。"""
        date = f"{now:%Y-%m-%d}"
        one = next((r for r in self._open() if r["first"] == first), None)
        if one is None and first == "卖":  # 今天卖的是之前提醒买的，那一笔已经结了；又接回来，从卖的那一刻另算一笔
            sold = next((r for r in reversed(self.doc["rounds"]) if r["how"] == "叫卖" and r["end_date"] == date), None)
            one = self._add("卖", date, sold["end_at"], sold["end_price"]) if sold else None
        if one:
            one.update({"end_date": date, "end_at": f"{now:%H:%M}", "end_price": price, "how": "叫卖" if first == "买" else "接回"})
            self._dirty = True
        return one

    def reopen(self, date: str, at: str) -> None:
        """叫卖的那条始终没推到手机上：没人听到，买的那一笔接着算。"""
        for one in self.doc["rounds"]:
            if (one["first"], one["date"], one["at"], one["how"]) == ("买", date, at, "叫卖"):
                one["how"], self._dirty = "", True
                for key in ("end_date", "end_at", "end_price"):
                    del one[key]

    def new_day(self, holding: bool) -> None:
        """不会再走下去的，定在最后一次收盘；收盘价没记到的，不算数。"""
        for one in self._open():
            if one["first"] == "卖" or (one["first"] == "买" and not holding):
                one["how"], self._dirty = "收盘", True

    def _at_close(self, date: str, price: float) -> None:
        for one in self.doc["rounds"]:
            if one["how"] and (one["how"] != "收盘" or one.get("end_date") != date):
                continue
            done = one["first"] == "卖" or (one["first"] == "加" and sum(d > one["date"] for d in self.doc["days"]) >= KEEP_DAYS)
            end = {"end_date": date, "end_at": "15:00", "end_price": price, "how": "收盘" if done else ""}
            if any(one.get(k) != v for k, v in end.items()):
                one.update(end)
                self._dirty = True

    # ------------------------------------------------------------ 条件到了以后怎么走

    def _today(self) -> list[dict[str, Any]]:
        return list(takewhile(lambda h: h["date"] == self._day, reversed(self.doc["hits"])))

    def see(self, now: datetime, price: float | None, on: set[str], held: set[str]) -> None:
        """每次看盘来一趟。on 是现在满足的条件，held 是已经满足得够久、算到了的。"""
        if not price:
            return
        date, slot = f"{now:%Y-%m-%d}", market_data.hhmm_to_slot(f"{now:%H:%M}") or 0
        if self._day != date:
            self._day = date
            self._was = {h["k"] for h in self._today()}  # 盘中重启过：之前到了、现在还满足的，不当成又到了一次
            if date not in self.doc["days"]:
                self.doc["days"].append(date)
                self._dirty = True
        self._was &= on
        for key in sorted(held - self._was):
            self._was.add(key)
            if all(slot - h["slot"] >= APART for h in self._today() if h["k"] == key):
                self.doc["hits"].append({"k": key, "date": date, "slot": slot, "price": price})
                self._dirty = True
        for hit in self._today():
            past = slot - hit["slot"]
            if "half" not in hit and past >= HALF:
                hit["half"], self._dirty = round((price / hit["price"] - 1) * 100, 2) if past <= HALF + LATE else None, True
        if slot >= market_data.SLOT_CLOSE:
            self._at_close(date, price)
        if self._dirty:
            self._save()

    def _save(self) -> None:
        self._dirty = False
        try:
            write_json_atomic(self.path, self.doc, indent=None)
        except OSError as exc:
            self.logger.warning("AI 阿狼：成绩单没存上 %s", exc)

    # ------------------------------------------------------------ 给推送和网页

    def line(self, first: str) -> str:
        """照这种喊法做，以前怎么样。"""
        told = []
        for when, rounds in ((f"上线前拿 {self.tested.get('days')} 天行情试跑", self.tested.get("rounds", [])), ("上线后", self.doc["rounds"])):
            got = total(rounds, first)
            if got["n"]:
                made = f"拿 {KEEP_DAYS} 天平均 {got['sum'] / got['n']:+.1f}%" if first == "加" else f"合计 {got['sum']:+.1f}%"
                told.append(f"{when} {got['n']} 笔，赚 {got['won']} 笔，{made}")
                if first == "加" and rounds is self.tested.get("rounds"):
                    told[-1] += f"（随便哪天买，平均也有 {self.tested['usual']['加']:+.1f}%）"
        return f"战绩（{KINDS[first]}）：{'；'.join(told)}。" if told else ""

    def page(self, board: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """board 是要看准不准的条件：代号 → 条件。"""
        usual, rows = self.tested.get("usual") or {}, []
        for key, item in board.items():
            want = WANT[item["kind"]]
            before, chance = tally(self.tested.get("hits", []), key, want), usual.get(want, 0.5)
            rows.append({"name": item["name"], "want": want, "word": verdict(before["n"], before["right"], chance), "tested": {**before, "any": round(before["n"] * chance)}, "live": tally(self.doc["hits"], key, want)})
        done = [r for r in self.doc["rounds"] if r["how"] and r.get("end_price")]
        return {
            "since": min(self.doc["days"], default=""),
            "days": len(self.doc["days"]),
            "rounds": [{**r, "gain": gain(r)} for r in reversed(done[-SHOWN:])],
            "sums": self._sums(self.doc["rounds"]),
            "tested": {**{k: self.tested.get(k, "") for k in ("from", "to", "days")}, "sums": self._sums(self.tested.get("rounds", []))},
            "add": self.line("加"),
            "conds": rows,
        }

    @staticmethod
    def _sums(rounds: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [t for t in (total(rounds, first) for first in ("买", "卖")) if t["n"]]
