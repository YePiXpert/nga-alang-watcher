"""AI 阿狼的盘中循环：一直算盘面、盯条件，隔几分钟让模型重看一次。

- 条件到没到由程序每 3 秒看一次，到了马上提醒，不等模型；
- 模型每 3 分钟重看一次，盘面突然变了、他发了新帖、条件到了就提前看；在自己的线程里跑，不耽误盯条件，答得太慢的不用；
- 说法变成「可以买 / 该卖了 / 买入条件到了」时先让它再看一遍，两次一样、那一刻的盘面也还站得住，才算；
- 做T的买，程序和模型都同意才叫，他说一天就做一次T，所以一天最多叫一次；做T的卖，他说「果断走」，条件到了就叫；
- 提醒过买的那一笔由程序记着，盯到提醒卖为止，隔天也接着盯；行情断了盯不了，也要说一声；
- 没提醒过买就到了卖点的，只写在网页上，不推手机，也不算做过T：后面到了买点，照样当新买的一笔来叫、来盯；
- 前几天提醒买的那一笔，今天叫过卖、后面再叫买的，是接回：接回来这次T就做完了，不当成新买的一笔去盯，当天不再叫卖；
- 大光破前低这种要小心的事，程序看到就说一声，一天一次；他没说过这时候要减 170，所以不叫人减；
- 每条提醒都记下当时 170 的价格，半小时后和收盘各对一次，页面上看得到对错；每一笔、每个条件的对错另外记在成绩单里，一直留着；
- 总仓位放多少，按他说的两档：上证收盘站满他说的天数，第二天一开盘说一声；关键价位每天收盘后换新的；
- 同一件事不重复提醒；只是线索的一天最多推 15 条，要动手的不限；收盘以后不再叫；
- 要推的排成一队，先发生的先推：没推出去的隔一会儿再推，被新说法盖过的、来不及动手的就不推了；
- 当天的记录、没推出去的、说过「断了」还没说「接上了」的，都存在文件里，重启后接着来。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import math
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable, Protocol
from urllib import parse as urllib_parse

from core import market_data
from core.storage import read_json_dict, write_json_atomic
from server import alang_ai as ai, alang_day, alang_facts as facts, alang_score, alang_tape

POLL_SEC = 3.0
EVERY_SEC = 180  # 没有变化时，隔这么久重看一次
GAP_SEC = 60  # 盘面变了提前看，两次之间也至少隔这么久
TURN_SEC = 5  # 做T的条件刚到，等不了一分钟
HOLD_SEC = 9  # 条件要连着满足这么久才算到了，免得一跳一跳地误报
CONFIRM_SEC = 150  # 复核拖过这么久，第一遍就不算了
LATE_SEC = 45  # 问了这么久才答，盘面早变了，不用；平时两三秒就答，最慢的一次 23 秒
BREAK_SEC = 120  # 中间停了这么久（午休、关掉又打开），之前问到一半的都不接着算
LOST_SEC = 180  # 行情断了这么久，手上还有提醒过买的那一笔，就推一条
FAST_SEC = 6.0  # 盯盘专用的那家平时一两秒就答，过了这么久就换平时那家
FAST_FAILS, FAST_REST_SEC = 3, 300.0  # 它连着这么多次不行，就先歇一会儿，免得次次都白等
LAST_ASK, CLOSED = ai.AUCTION, "15:00"  # 收盘竞价开始就不再问
PUSH_SEC = 2.0  # 推送平时一两秒就好，过了这么久还没好，先回来看盘
AGAIN_MIN = 45  # 同一件事隔这么久才会再提醒
ALONE_SEC = 60  # 做T的卖点到了这么久，模型还没说卖，程序自己提醒
HOLD_DAYS = 3  # 做T的那一笔最多盯这么多个交易日，他说过「不能做个隔3日的T吗？」（#778）
MAX_ALERTS = 15  # 只是线索的，一天最多推这么多
BACKOFF_SEC = (60, 120, 300)
AWAY_TIMES = 3  # 连着这么多次没答上来，推一条说判断停了
RESEND_SEC, SLOW_SEC, SOON_SEC = 20, 120, 300  # 要动手的没推出去：头 5 分钟隔 20 秒再推，之后隔 2 分钟；买的过了 5 分钟就不推了，价格早不是那个价格
REASONS = {"HTTP 401": "AI 密钥不对", "HTTP 402": "AI 账户余额不足", "HTTP 429": "问得太密", "HTTP 503": "那边太忙"}

POSTS_DAYS, POSTS_MAX = 14, 320
VIEWS_MAX, LOG_MAX, PAST_DAYS = 200, 60, 10

# 这些一变就提前重看；数字类的，变这么多才算
WATCHED = ("lead", "vol_turn", "t_line", "t_second", "t_break", "t_stop", "dg_new_low", "dg_water")
JUMPS = {"dg_pct": 0.8, "t_pct": 0.6, "vol_gap": 200.0, "sh_pct": 0.4}

CLUE = "条件到了"
HEAD = {"T进": "做T：可以买", "T出": "做T：该卖了", "加仓": "买入条件到了"}
HEAD_ALONE = "做T：低位接过的，该卖了"  # 没提醒过买就说卖，标题里先讲清楚是对谁说的
LONE = "先卖"  # 没提醒过买的卖，今天写过了；和推到手机上的 T出 分开记
HEAD_BACK = "做T：卖掉的，可以接回"  # 今天先叫过卖的，再叫买也一样要讲清楚
NOT_BOUGHT = "程序没有记着要卖的那一笔，这句是说给低位接过的人的，只写在网页上，不推手机。没接过别拿底仓去卖，他说「没有抄底进去的人没有做T的资格」（#160）。"
UNHEARD = "{} 提醒买的那条没推到手机上，这句是说给低位接过的人的。没接过别拿底仓去卖，他说「没有抄底进去的人没有做T的资格」（#160）。"
BACK = "今天 {} 提醒过卖，这句是说给那时候卖了的人的：接回来，今天这次T就做完了，不再叫卖，他说「一天就一次」（#1378）。没卖过、这时候新买的，程序不盯，卖点要自己看。"
CUT = "止损：照他 3月5日说的（旧1104），今天买的，13 个交易日里跌破 {:.3f} 没收回来就走。这是最近 5 天最低再往下 3%，往前找 5 天是程序定的。底仓他不看价格，看份额（#2790）。"
CHASING = "170 现在 {}，离今天最高点 {}，别追高。他说「当你们选择追高进来之后 无论后面是涨还是跌 你的钱大概会亏出去」（#2578）。"
CAUTION = "AI 按他的话推演，不是他本人说的，会错。"

# 每百万字的价钱（元）：命中缓存、没命中、输出。DeepSeek 工作日白天翻倍；Fireworks 按 1 美元 6.7 元换算，全天一样
PRICE = (0.02, 1.0, 4.0)
FAST_PRICE = {"deepseek-v4p1-flash-1214-ultrafast": (0.05, 2.5, 10.0)}


class TapeSource(Protocol):
    def update(self, now: datetime) -> bool: ...

    def at(self, now: datetime, bursts: list[dict[str, Any]]) -> facts.Tape: ...


@dataclass
class Alert:
    title: str
    body: str
    urgent: bool = False  # 要动手的，没推出去得再推
    id: str = ""  # 今天记录里的哪一条
    again: bool = False  # 推过一次没推出去的


@dataclass
class Answer:
    asked: datetime
    ready: datetime
    values: dict[str, Any]
    posts: list[dict[str, Any]]
    board: str  # 当时给模型看的盘面
    reply: ai.Reply | None = None
    error: str = ""


def clean_config(raw: Any) -> dict[str, bool]:
    raw = raw if isinstance(raw, dict) else {}
    return {"enabled": bool(raw.get("enabled", False)), "push": bool(raw.get("push", True))}


def _reason(why: str) -> str:
    return next((text for code, text in REASONS.items() if code in why), why[:60])


def usual(ai_cfg: dict[str, Any]) -> bool:
    """平时那家能不能用。"""
    return bool(str(ai_cfg.get("api_key") or "").strip())


def fast_of(ai_cfg: dict[str, Any]) -> dict[str, str] | None:
    """盯盘专用的接口，三样都填了才算。"""
    got = {k: str(ai_cfg.get(f"live_{k}") or "").strip() for k in ("base_url", "api_key", "model")}
    return got if all(got.values()) else None


def name_of(base_url: str) -> str:
    host = urllib_parse.urlsplit(base_url).hostname or ""
    return "Fireworks" if host.endswith("fireworks.ai") else host


def has_key(ai_cfg: dict[str, Any]) -> bool:
    return usual(ai_cfg) or fast_of(ai_cfg) is not None


def cost_of(usage: dict[str, Any], when: datetime, model: str = "") -> float:
    """这次花了多少钱（元）；价目里没有的模型按 DeepSeek 算，算不准。"""
    hit = int(usage.get("prompt_cache_hit_tokens") or (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    miss = int(usage.get("prompt_cache_miss_tokens") or max(0, int(usage.get("prompt_tokens") or 0) - hit))
    fast = FAST_PRICE.get(model.rsplit("/", 1)[-1])
    busy = not fast and when.weekday() < 5 and (9 <= when.hour < 12 or 14 <= when.hour < 18)
    price = fast or PRICE
    cost = hit * price[0] + miss * price[1] + int(usage.get("completion_tokens") or 0) * price[2]
    return cost / 1e6 * (2 if busy else 1)


def his_posts(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """监控存下来的发言，换成给模型看的样子。引用别人的话单独放，不会当成他说的。"""
    out = []
    for r in rows:
        text = re.sub(r"\s+", " ", str(r.get("body_text") or "")).strip()
        if text and r.get("lou") and not r.get("is_preview"):
            ask = re.sub(r"\s+", " ", str(r.get("quote_text") or "")).strip()
            out.append({"pid": int(r.get("pid") or 0), "id": f"#{r['lou']}", "when": str(r.get("post_date") or ""), "text": text, "ask": ask})
    return out


class AlangWatch:
    def __init__(
        self,
        logger: logging.Logger,
        path: Path,
        *,
        tape: TapeSource | None = None,
        ask: Callable[..., ai.Reply] = ai.ask_model,
        book: ai.Book | None = None,
        inline: bool = False,
    ) -> None:
        """inline 给回放用：模型在原地跑，用了几秒就让时钟过几秒才生效。"""
        self.logger = logger
        self.path = path
        self.tape: TapeSource = tape or alang_tape.LiveTape(logger)
        self.lines = alang_day.Lines(logger)
        self.score = alang_score.Score(path.with_name("alang_score.json"), logger)
        self.inline = inline
        self.book = book or ai.load_book(logger)
        self._ask_model = ask
        self.awake = threading.Event()  # 模型答上来了，不用等到下一个 3 秒
        self._fast: dict[str, str] | None = None  # 盯盘专用的那家，下面三个说的是它：连着几次没答上来、歇到什么时候、为什么
        self._fast_fails, self._fast_rest, self._fast_why = 0, 0.0, ""
        self._lock = threading.Lock()
        self._asking: Answer | None = None  # 正在等的那一次；等太久就放弃，它再答回来也不要
        self._answer: Answer | None = None
        self._asked: datetime | None = None  # 上一次问模型的时刻
        self._basis: tuple[Any, ...] = ()  # 上一次问模型时的盘面、最新一帖、放量次数
        self._pause: datetime | None = None
        self._errors = 0
        self._why = ""  # 模型为什么没答上来
        self._first: dict[str, Any] | None = None  # 第一遍说要动手的判断，等第二遍
        self._alone: datetime | None = None  # 模型不在、卖点又到了，是从什么时候开始的
        self._on: dict[str, datetime] = {}  # 他盯的条件里现在到了的，各是从什么时候到的
        self._nudge = False
        self._tried: datetime | None = None  # 上一次看盘的时刻，看没看成都算
        self._gone: datetime | None = None  # 行情从什么时候断的
        self._sessions: list[str] = []  # 最近的交易日，今天之前的
        self.problem = ""
        self.values: dict[str, Any] = {}
        self._lines: dict[str, dict[str, float]] = {}  # 盘中跟着现价动的关键价位
        self._stop: float | None = None  # 今天买的，止损放在哪
        self.seen: datetime | None = None
        self.doc = read_json_dict(path)
        self.doc.setdefault("posts", [])
        self.doc.setdefault("past", [])
        self.doc.setdefault("ticket", None)  # 提醒过做T买入、还没提醒卖的那一笔
        self.doc.setdefault("unsent", [])  # 要推到手机上、还没推出去的，先发生的在前
        self.doc.setdefault("gone", "")  # 说过「行情断了」，还没说「接上了」：从什么时候断的
        self.doc.setdefault("away", "")  # 说过「AI 没在答」，还没说「又在答了」：哪天说的

    # ------------------------------------------------------------ 每 3 秒一次

    def step(self, now: datetime, ai_cfg: dict[str, Any], posts: Iterable[dict[str, Any]], bursts: list[dict[str, Any]]) -> list[Alert]:
        """返回这一刻该提醒的事。"""
        if not alang_tape.trading_now(now):
            return []
        with self._lock:
            if self._tried and (now - self._tried).total_seconds() > BREAK_SEC:
                self._forget()
            self._tried = now
        if not self.tape.update(now):
            with self._lock:
                self.problem = getattr(self.tape, "why", "") or "行情没取到，过一会儿再试"
                return self._lost(now)
        tape, ticket = self.tape.at(now, bursts), self.doc["ticket"]
        tape.bought = ticket["slot"] if ticket and ticket["date"] == f"{now:%Y-%m-%d}" else -1
        values, stop = facts.measure(tape), facts.buy_stop(tape, facts.T170)
        with self._lock:
            self.problem = ""
            self._sessions = [b.at for b in tape.daily.get(facts.SH, [])]
            self._new_day(now)
            self._mark_t(values)
            self._mark_on(now, values)
            fresh = self._keep_posts(posts, now)
            self.values, self.seen, self._stop = values, now, stop
            alerts: list[Alert] = []
            if f"{now:%H:%M}" < CLOSED:
                alerts = self._back(now) + self._take_answer(now, values) + self._mind_risk(now, values) + self._check_plans(now, values) + self._mind_sell(now, values, ai_cfg)
            looked, daily = self._look_back(now, values), self._mark_daily(tape)
            alerts += self._mind_size(now)
            on = self._on.keys() & self._judged().keys()
            held = {k for k in on if (now - self._on[k]).total_seconds() >= HOLD_SEC and f"{now:%H:%M}" < LAST_ASK}
            self.score.see(now, values.get("t_price"), on, held)
            if fresh or alerts or looked or daily:
                self._save()
            why = self._due(now, values, len(bursts), ai_cfg)
            if not why:
                return alerts
            board = facts.describe(tape, values) + "\n\n" + ai.board_text(self.book, values, f"{now:%H:%M}")
            told = [e for e in self.doc["log"] if e["price"] and not (e["acts"] and e.get("quiet"))]  # 只写在网页上的不算提醒过
            messages = ai.build_messages(self.book, self.doc["posts"], board, self.doc.get("view"), told[-6:])
            self._asking, self._asked, self._nudge = Answer(now, now, values, list(self.doc["posts"]), board), now, False
            self._basis = (values, self._newest(), len(bursts))
            job = (dict(ai_cfg), messages, self._asking)
        if self.inline:
            self._run(*job)
        else:
            threading.Thread(target=self._run, args=job, daemon=True, name="alang-ai").start()
        return alerts

    def rest(self, stop: threading.Event, seconds: float) -> bool:
        """两次看盘中间歇着，模型一答上来就提前醒。返回是不是该收工了。"""
        end = time.monotonic() + seconds
        while not stop.is_set() and (left := end - time.monotonic()) > 0:
            if self.awake.wait(min(left, 0.2)):
                break
        self.awake.clear()
        return stop.is_set()

    def _ask(self, ai_cfg: dict[str, Any], messages: list[dict[str, str]]) -> ai.Reply:
        """填了盯盘专用的接口就先问它；它没答、答得不全，马上换平时那家。"""
        fast, spare, start = fast_of(ai_cfg), usual(ai_cfg), time.monotonic()
        if fast != self._fast:  # 换过密钥或地址，之前的不算
            self._fast, self._fast_fails, self._fast_rest, self._fast_why = fast, 0, 0.0, ""
        if not fast or (spare and start < self._fast_rest):
            return self._ask_model(ai_cfg, messages)
        try:
            reply = self._ask_model(fast, messages, **({"timeout": FAST_SEC, "total": FAST_SEC} if spare else {}))
            if reply.finish != "stop":
                raise RuntimeError("答得不全")
            ai.load_answer(reply.text)  # 读不出来的也算没答上来
            self._fast_fails, self._fast_why, reply.fast = 0, "", True
            return reply
        except Exception as exc:
            self._fast_fails += 1
            self._fast_why = _reason(str(exc))
            if self._fast_fails >= FAST_FAILS:
                self._fast_rest = time.monotonic() + FAST_REST_SEC
            if not spare:
                raise
            self.logger.warning("AI 阿狼：%s 没答上来（连着第 %d 次），换平时那家问：%s", name_of(fast["base_url"]), self._fast_fails, exc)
        lost = time.monotonic() - start
        reply = self._ask_model(ai_cfg, messages)
        reply.seconds += lost
        return reply

    def _run(self, ai_cfg: dict[str, Any], messages: list[dict[str, str]], answer: Answer) -> None:
        try:
            answer.reply = self._ask(ai_cfg, messages)
            if self.inline:
                answer.ready = answer.asked + timedelta(seconds=answer.reply.seconds)
        except Exception as exc:  # 模型那边出任何问题，盯条件都要照常
            answer.error = str(exc) or type(exc).__name__
        with self._lock:
            if self._asking is answer:
                self._answer, self._asking = answer, None
        self.awake.set()

    def _forget(self) -> None:
        self._asking, self._answer, self._first, self._alone, self._gone = None, None, None, None, None
        self._nudge = False
        self._on.clear()

    # ------------------------------------------------------------ 什么时候问模型

    def _due(self, now: datetime, values: dict[str, Any], bursts: int, ai_cfg: dict[str, Any]) -> str:
        if self._asking or self._answer or not self.book.rules or not has_key(ai_cfg):
            return ""
        clock = f"{now:%H:%M}"
        if (self._pause and now < self._pause) or clock in ("09:29", "09:30", "13:00") or clock >= LAST_ASK:
            return ""  # 刚开盘那一分钟还没有东西可看
        if self._first or self._errors:
            return "再看一遍" if self._first else "上次没答上来"
        if self._asked is None or self._asked.date() != now.date():
            return "今天第一次"
        gap = (now - self._asked).total_seconds()
        if self._nudge and gap >= TURN_SEC:
            return "条件到了"
        if gap >= EVERY_SEC:
            return "到时间了"
        old = self._basis[0]
        if gap >= TURN_SEC and any(
            not ai.against(self.book, values, clock, act) and set(ai.points(self.book, values, clock, kind)) - set(ai.points(self.book, old, clock, kind))
            for act, kind in (("T进", "t_buy"), ("T出", "t_sell"))
        ):
            return "做T的条件到了"
        return "盘面变了" if gap >= GAP_SEC and self._moved(values, bursts) else ""

    def _moved(self, values: dict[str, Any], bursts: int) -> bool:
        if not self._basis:
            return True
        old, newest, count = self._basis
        if newest != self._newest() or count != bursts:
            return True
        if any(values.get(k) != old.get(k) for k in WATCHED):
            return True
        return any(abs(values[k] - old[k]) >= step for k, step in JUMPS.items() if k in values and k in old)

    def _newest(self) -> int:
        return max((p["pid"] for p in self.doc["posts"]), default=0)

    def _mark_t(self, values: dict[str, Any]) -> None:
        """做T到哪一步，提醒过买的那一笔现在怎么样了，写进这一刻的数字里。只是程序记的，不代表人真的买了。"""
        for key in ("t_gain", "t_stop", "t_days"):
            values.pop(key, None)
        ticket, price = self.doc["ticket"], values.get("t_price")
        if not ticket or not price:
            told = self.doc["sent"]  # 今天叫过的
            values["t_open"] = facts.DONE if "T进" in told else facts.SOLD if "T出" in told else "没有"
            return
        days = self._passed(ticket["date"], self.doc["date"])
        values["t_open"] = "前几天的" if days else "上午的" if ticket["slot"] <= market_data.SLOT_LUNCH else "下午的"
        values["t_gain"] = round((price / ticket["price"] - 1) * 100, 2)
        values["t_stop"] = "是" if price < ticket["low"] else "否"
        values["t_days"] = days

    def _mark_on(self, now: datetime, values: dict[str, Any]) -> None:
        clock = f"{now:%H:%M}"
        met = [_plan_key(b) for b in ai.board_now(self.book, clock, values) if facts.all_met(b["if"], values, clock)]
        self._on = {k: self._on.get(k, now) for k in met}

    def _judged(self) -> dict[str, dict[str, Any]]:
        """成绩单要对准不准的条件。看的是做T到哪一步的不算，那些看每一笔；加仓的要放几天才看得出，也看每一笔。"""
        return {_plan_key(b): b for b in self.book.board if b.get("kind") in alang_score.WANT and not b.get("bought") and all(c["m"] != "t_open" for c in b["if"])}

    def _mark_daily(self, tape: facts.Tape) -> bool:
        """按最近一次收盘算的几个数：关键价位，和上证连着几天站上他说的点位。存着，不开盘的时候也看得到。返回变没变。
        盘中跟着现价动的那一份不存，收盘以后也不用它。"""
        codes = {"t": facts.T170, "sh": facts.SH}
        bars = {k: facts.closed_bars(tape, code) for k, code in codes.items()}
        if not all(bars.values()):
            return False
        self._lines = {k: facts.key_levels(bars[k], facts.price_now(tape, code)) for k, code in codes.items()}
        self._lines["t"].update(facts.t_levels(tape, facts.T170))
        new: dict[str, Any] = {"date": bars["sh"][-1].at, "close": {k: b[-1].close for k, b in bars.items()}, "levels": {k: facts.key_levels(b) for k, b in bars.items()}}
        if size := self.book.size:
            new["stood"], new["reached"] = facts.days_above(bars["sh"], size["level"], size["days"], size["since"])
        changed = new != self.doc.get("daily")
        self.doc["daily"] = new
        return changed

    def _sold_at(self, values: dict[str, Any]) -> str:
        """今天几点提醒过卖、还没接回。没推到手机上的不算：没人听到，也就没人卖。"""
        if values.get("t_open") != facts.SOLD or any("T出" in e["acts"] and e.get("lost") for e in self.doc["log"]):
            return ""
        return self.doc["sent"]["T出"][11:16]

    def _passed(self, since: str, date: str) -> int:
        """从 since 之后到 date 过了几个交易日：按上证的日K数，长假不算；没有日K就数工作日。"""
        if self._sessions and self._sessions[0] <= since:
            return sum(since < d < date for d in self._sessions) + (since < date)
        first = datetime.fromisoformat(since)
        return sum((first + timedelta(days=i)).weekday() < 5 for i in range(1, (datetime.fromisoformat(date) - first).days + 1))

    # ------------------------------------------------------------ 行情断了

    def _lost(self, now: datetime) -> list[Alert]:
        """手上有提醒过买、还没提醒卖的那一笔，行情断久了要说一声：没消息不等于没到卖点。"""
        if getattr(self.tape, "closed", False) or not self.doc["ticket"] or f"{now:%H:%M}" >= LAST_ASK:
            return []
        self._gone = self._gone or now
        since = self._gone
        if self.doc["gone"][:10] == f"{now:%Y-%m-%d}" or (now - since).total_seconds() < LOST_SEC:
            return []
        self._new_day(now)
        if not self.doc["ticket"]:
            return []  # 隔得太久，不盯了
        self.doc["gone"] = _stamp(since)
        return self._tell("行情断了，做T那笔没人盯", f"{since:%H:%M} 起取不到行情，卖点到了也不知道。手上有这一笔的，先自己看着，接上了再告诉你。", now, "行情")

    def _back(self, now: datetime) -> list[Alert]:
        since, self._gone = self.doc["gone"], None
        if not since:
            return []
        self.doc["gone"] = ""
        when = since[11:16] if since[:10] == f"{now:%Y-%m-%d}" else f"{since[5:10]} {since[11:16]}"
        return self._tell("行情接上了", f"{when} 到 {now:%H:%M} 没取到行情，" + ("做T那笔现在接着盯。" if self.doc["ticket"] else "现在接着盯。"), now, "行情")

    def _tell(self, head: str, text: str, now: datetime, about: str) -> list[Alert]:
        """程序自己的情况，不是买卖。"""
        self._new_day(now)
        entry = {"id": self._id(now), "at": f"{now:%H:%M}", "kind": "说明", "head": head, "text": text, "quote": None, "acts": [], "price": None, "slot": _slot(now), "after": {}}
        self.doc["log"] = [*self.doc["log"], entry][-LOG_MAX:]
        alert = self._queue(Alert(f"[AI阿狼] {head}", text, True, entry["id"]), now, {about})
        self._save()
        return [alert]

    def _id(self, now: datetime) -> str:
        return f"{now:%H%M%S}-{len(self.doc['log'])}"

    # ------------------------------------------------------------ 模型答完之后

    def _failed(self, why: str, now: datetime) -> list[Alert]:
        self._errors += 1
        self._why = _reason(why)
        self._pause = now + timedelta(seconds=BACKOFF_SEC[min(self._errors, len(BACKOFF_SEC)) - 1])
        self.logger.warning("AI 阿狼：模型没答上来（第 %d 次）：%s", self._errors, why)
        if self._errors != AWAY_TIMES or self.doc["away"] == f"{now:%Y-%m-%d}":
            return []
        self.doc["away"] = f"{now:%Y-%m-%d}"
        return self._tell("AI 没在答，判断先停了", f"连着 {self._errors} 次没答上来：{self._why}。程序还在盯条件，提醒过买的那一笔，卖点到了照样叫；买点要 AI 也同意才叫，这会儿不会叫。", now, "AI")

    def _take_answer(self, now: datetime, values: dict[str, Any]) -> list[Alert]:
        if self._asking and (now - self._asking.asked).total_seconds() > LATE_SEC:
            self._asking = None
            return self._failed(f"等了 {LATE_SEC} 秒没有回音", now)
        answer = self._answer
        if answer is None or now < answer.ready:
            return []
        self._answer = None
        if answer.reply is None:
            return self._failed(answer.error, now)
        self.doc["calls"] += 1
        self.doc["fast"] = self.doc.get("fast", 0) + answer.reply.fast
        self.doc["yuan"] = round(self.doc["yuan"] + cost_of(answer.reply.usage, answer.asked, answer.reply.model), 5)
        if answer.reply.seconds > LATE_SEC:  # 按它答了多久算；是这边卡住了才拿晚的，不怪它，下面会按现在的盘面再对一遍
            return self._failed("答得太慢，盘面已经变了", now)
        try:
            view, notes = ai.parse_view(answer.reply.text, self.book, answer.posts, answer.values, answer.asked, answer.board)
        except Exception as exc:  # 答得再怪，盯条件也要照常
            view, notes = None, [f"{type(exc).__name__} {exc}"]
        if view is None:
            return self._failed("答得不能用：" + "；".join(notes), now)
        away, self.doc["away"] = self.doc["away"], ""
        back = self._tell("AI 又在答了", "刚才连着几次没答上来，现在判断接着做。", now, "AI") if away else []
        self._errors, self._pause = 0, None
        view["seconds"] = round(answer.reply.seconds, 1)

        first, self._first = self._first, None
        if first and (answer.asked - _time(first["at"])).total_seconds() > CONFIRM_SEC:
            first = None
        acts = self._acts(view)
        if acts and first is None:
            self._first = view  # 要动手的说法，先不算数，马上再问一遍
        else:
            split = [ai.ACTS[a] for a in acts if first and first[ai.ACTS[a][0]] != ai.ACTS[a][1]]
            if split:
                notes.append(f"两遍说法不一样，「{'、'.join(v for _, v in split)}」不算；第二遍说：{view['say']}")
                view.update({k: ai.calm_of(answer.values)[k] for k, _ in split})
                view["say"] = ai.standing(view) or "两遍看法不一样，先等。"
            notes += ai.settle(view, self.book, values, f"{now:%H:%M}")  # 答的这几秒里，条件可能已经没了
        if notes:
            self.logger.info("AI 阿狼：%s", "；".join(notes))
        if self._first:
            self._save()
            return back
        acts = self._acts(view)
        self._accept(view, now)
        return back + self._say(acts, view, now, values)

    def _acts(self, view: dict[str, Any]) -> list[str]:
        """和现在挂着的判断相比，新出现的要动手的说法。"""
        return [act for act, (k, v) in ai.ACTS.items() if view[k] == v and not self._stands(act)]

    def _stands(self, act: str) -> bool:
        """今天挂着的判断已经是这个说法。"""
        view, (key, value) = self.doc.get("view") or {}, ai.ACTS[act]
        return str(view.get("at", ""))[:10] == self.doc["date"] and view.get(key) == value

    def _accept(self, view: dict[str, Any], now: datetime) -> None:
        plans, view = view["plans"], {k: v for k, v in view.items() if k != "plans"}
        kept = {_plan_key(p): p for p in self.doc["plans"] if p["state"] == "等着"}
        carry = lambda p: {k: v for k, v in kept.get(_plan_key(p), {}).items() if k in ("since", "held")}  # noqa: E731
        fresh = [{"since": f"{now:%H:%M}", **p, **carry(p), "state": "等着"} for p in plans]
        # 条件刚满足、还在确认的那几秒里正好重看了一次，这条不能丢
        same = {_plan_key(p) for p in plans}
        self.doc["plans"] = [p for k, p in kept.items() if p.get("held") and k not in same] + fresh
        self.doc["view"] = {**view, "plans": plans}
        self.doc["views"] = [*self.doc["views"], {k: view[k] for k in ("at", "say", "t", "buy")}][-VIEWS_MAX:]
        self._save()

    # ------------------------------------------------------------ 盯条件

    def _check_plans(self, now: datetime, values: dict[str, Any]) -> list[Alert]:
        alerts: list[Alert] = []
        clock = f"{now:%H:%M}"
        for plan in self.doc["plans"]:
            if plan["state"] != "等着":
                continue
            if facts.all_met(plan["if"], values, clock):
                since = _time(plan.setdefault("held", _stamp(now)))
                if (now - since).total_seconds() < HOLD_SEC:
                    continue
                plan["state"], plan["hit"] = "到了", clock
                self._nudge = True
                alerts += self._plan_alert(plan, now, values)
                continue
            plan.pop("held", None)
            if plan["by"] and clock >= plan["by"]:  # 过点没到，马上让模型重看，卖不卖由它和他的卖点定
                plan["state"] = "没到"
                self._nudge = True
        return alerts

    def _plan_alert(self, plan: dict[str, Any], now: datetime, values: dict[str, Any]) -> list[Alert]:
        """预案的条件到了。要动手的，和判断一样得有他说过的条件撑着，不然只叫模型重看，不推。"""
        act, told = plan["for"], f"条件到了：{ai.plan_text({**plan, 'by': ''})}"
        why = ai.against(self.book, values, f"{now:%H:%M}", act) if act else ""
        if why:
            self.logger.info("AI 阿狼：%s，不提醒「%s」，因为%s", told, plan["do"], why)
            return []
        if self._stands(act) if act else self._heard(plan, now):  # 已经是这个说法的，换个理由又到了也是同一件事；线索换个搭配也一样。页面上看得到
            return []
        quote = ai.quote_of(plan["cite"], self.book, self.doc["posts"])
        return self._remind(HEAD[act] if act else told, f"{told}。{plan['do']}", quote, [act] if act else [], "plan:" + _plan_key(plan), CLUE, now, values)

    def _mind_sell(self, now: datetime, values: dict[str, Any], ai_cfg: dict[str, Any]) -> list[Alert]:
        """他说的卖点到了是「果断走」，不由模型决定：到了一分钟模型还没说卖（没答上来，或者有别的想法），程序自己提醒。"""
        clock, ticket = f"{now:%H:%M}", self.doc["ticket"]
        names = [] if ai.against(self.book, values, clock, "T出") else ai.points(self.book, values, clock, "t_sell")
        if not names:
            self._alone = None
            return []
        self._alone = self._alone or now
        if (now - self._alone).total_seconds() < ALONE_SEC:
            return []
        quote = next(b["quote"] for b in self.book.board if b["name"] == names[0])
        who = "AI 这会儿没答上来，" if self._errors or not has_key(ai_cfg) else "AI 想再拿一会儿，" if ticket else ""
        alerts = self._remind(HEAD["T出"], f"{names[0]}。{who}这条是程序按他的条件提醒的。", quote, ["T出"], "", "程序提醒", now, values)
        self._nudge = self._nudge or bool(alerts)  # 卖了，模型那边的说法也得跟着换
        return alerts

    def _risks(self, now: datetime, values: dict[str, Any]) -> list[dict[str, Any]]:
        """现在到了的、要小心的事。"""
        clock = f"{now:%H:%M}"
        return [b for b in ai.board_now(self.book, clock, values) if b.get("kind") == "risk" and facts.all_met(b["if"], values, clock)]

    def _mind_risk(self, now: datetime, values: dict[str, Any]) -> list[Alert]:
        """要小心的事一到就说一声，一天一次，不等模型。"""
        alerts: list[Alert] = []
        for item in self._risks(now, values):
            key = "plan:" + _plan_key(item)  # 模型也拿它当线索的，不再推一遍
            if key not in self.doc["sent"] and (now - self._on.get(_plan_key(item), now)).total_seconds() >= HOLD_SEC:
                alerts += self._remind(f"小心：{item['name']}", item.get("note", ""), item["quote"], [], key, "程序提醒", now, values)
        return alerts

    def _mind_size(self, now: datetime) -> list[Alert]:
        """上证收盘站满他说的天数，第二天一开盘说一声：总仓位可以加了。"""
        size, seen, date = self.book.size, self.doc.get("daily") or {}, f"{now:%Y-%m-%d}"
        if not size or seen.get("stood") != size["days"] or seen["date"] >= date or "仓位" in self.doc["sent"]:
            return []
        self.doc["sent"]["仓位"] = _stamp(now)
        said = "\n".join(f"他的原话（{q['at'][5:]} {q['src']}）：「{q['q']}」" for q in size["quotes"][:2])
        return self._tell(f"上证连着 {size['days']} 天站上 {size['level']}", f"{self._size_text()}\n{said}\n{CAUTION}", now, "仓位")

    # ------------------------------------------------------------ 提醒

    def _say(self, acts: list[str], view: dict[str, Any], now: datetime, values: dict[str, Any]) -> list[Alert]:
        acts = [a for a in acts if not self._told(a, now)]  # 预案刚推过同一件事的，不再推一遍
        if not acts:
            return []
        quote = next((q for q in (ai.quote_of(c, self.book, self.doc["posts"]) for c in view["cite"]) if q), None)
        if view["t"] != "该卖了" or self.doc["ticket"]:
            return self._remind("，".join(HEAD[a] for a in acts), view["say"], quote, acts, "", "判断变了", now, values)
        if "T出" in acts:  # 没提醒过买的，只写在网页上
            self._remind(HEAD["T出"], view["say"], quote, ["T出"], "", "判断变了", now, values)
        if "加仓" not in acts:
            return []
        names = ai.points(self.book, values, f"{now:%H:%M}", "buy")  # 买入条件也到着的照推，只是它那句话里带着卖，不能用
        quote = next((b["quote"] for b in self.book.board if b["name"] in names), None)
        return self._remind(HEAD["加仓"], ai.standing({**view, "t": "等"}), quote, ["加仓"], "", "判断变了", now, values)

    def _heard(self, plan: dict[str, Any], now: datetime) -> bool:
        """刚提醒过的预案里，已经有这里面的某个条件。"""
        parts = set(_plan_key(plan).split("&"))
        return any(k.startswith("plan:") and parts & set(k[5:].split("&")) and self._told(k, now) for k in self.doc["sent"])

    def _told(self, key: str, now: datetime) -> bool:
        last = self.doc["sent"].get(key)
        return bool(last and (now - _time(last)).total_seconds() < AGAIN_MIN * 60)

    def _remind(self, head: str, text: str, quote: dict[str, str] | None, acts: list[str], key: str, kind: str, now: datetime, values: dict[str, Any]) -> list[Alert]:
        ticket, sold = self.doc["ticket"], None
        lone = "T出" in acts and not ticket  # 没提醒过买的卖：只写在网页上，一天写一次
        told = LONE in self.doc["sent"] if lone else all(self._told(k, now) for k in (acts or [key]))  # 要动手的看这个动作叫过没有，换个条件又到了也是同一件事
        if told:
            return []
        back = self._sold_at(values) if "T进" in acts else ""  # 今天先卖后买的，是接回
        alone = BACK.format(back) if back else "" if "T出" not in acts else NOT_BOUGHT if not ticket else UNHEARD.format(ticket["at"]) if ticket.get("lost") else ""
        head = head.replace(HEAD["T进"], HEAD_BACK).replace(HEAD["T出"], HEAD_ALONE) if alone else head
        full = kind == CLUE and not acts and sum(e["kind"] == CLUE and not e["acts"] for e in self.doc["log"]) >= MAX_ALERTS
        self.doc["sent"].update({k: _stamp(now) for k in (*([LONE] if lone else acts), key) if k})
        entry = {"id": self._id(now), "at": f"{now:%H:%M}", "kind": kind, "head": head, "text": text, "quote": quote, "acts": acts, "price": values.get("t_price"), "slot": _slot(now), "after": {}, "alone": alone, "quiet": full or lone}
        self.doc["log"] = [*self.doc["log"], entry][-LOG_MAX:]
        if acts and kind != "判断变了":  # 程序自己叫的，页面上的判断也跟着换，不然和推送说的对不上
            view = self.doc.get("view") or {}
            view = view if view.get("at", "")[:10] == self.doc["date"] else {"t": "等", "buy": "没到", "plans": []}
            self.doc["view"] = {**view, **dict(ai.ACTS[a] for a in acts), "at": _stamp(now), "look": "", "say": text, "miss": "", "cite": [], "odd": [], "doubt": False, "quote": quote}
        price, score = values.get("t_price"), []  # score 是推送里那几句战绩
        if back:  # 接回就算做完：不记成新的一笔，等着卖的预案也作废
            self.doc["plans"] = [p for p in self.doc["plans"] if p["for"] != "T出"]
            score.append(_result(self.score.finish("卖", now, price) if price else None))
        elif "T进" in acts and price:
            low = round(price / (1 + values.get("t_low", 0) / 100), 4)  # 当时的当天最低，止损看它
            self.doc["ticket"] = {"date": f"{now:%Y-%m-%d}", "at": f"{now:%H:%M}", "slot": _slot(now), "price": price, "low": low, "id": entry["id"]}
            self.doc["sent"].pop("T出", None)
            if LONE in self.doc["sent"]:  # 网页上写过的那次卖，在成绩单里到这一刻接回
                self.score.finish("卖", now, price)
            score.append(self.score.line("买"))
            self.score.start("买", now, price)
        elif lone:
            if price:
                self.score.start("卖", now, price)
        elif "T出" in acts:
            self.doc["ticket"], sold = None, ticket
            score.append(_result(self.score.finish("买", now, price) if price else None))
        if "加仓" in acts and price:
            score.append(self.score.line("加"))
            self.score.start("加", now, price)
        self._mark_t(values)  # 做T到哪一步变了，后面接着判断的都要用新的
        if full or lone:
            self._save()
            return []
        buying = [*self._buy_points(values, f"{now:%H:%M}"), CUT.format(self._stop) if self._stop else "", f"仓位：{self._size_text()}" if self.book.size else ""] if "加仓" in acts else []
        leave = self._exit_text(self.doc["ticket"]) if "T进" in acts and not back and price else ""
        lines = [t for t in (text, leave, *buying, *self._side_notes(alone, acts, values), *score) if t]
        if quote:
            lines.append(f"他的原话（{quote['at'][5:16]} {quote['src']}）：「{quote['q']}」")
        quotes = [f"{name} {facts.show(facts.METRIC[p], values[p])}（{facts.show(facts.METRIC[c], values[c])}）" for name, p, c in (("170", "t_price", "t_pct"), ("大光", "dg_price", "dg_pct")) if p in values and c in values]
        lines += ["现在 " + "，".join(quotes)] if quotes else []
        alert = Alert(f"[AI阿狼] {head}", "\n".join([*lines, CAUTION]), bool(acts), entry["id"])
        about = {"加仓" if a == "加仓" else "做T" for a in acts}
        return [self._queue(alert, now, about, price=price, buy=bool({"T进", "加仓"} & set(acts)), sold=sold)]

    # ------------------------------------------------------------ 往手机上推

    def _queue(self, alert: Alert, now: datetime, about: set[str], **more: Any) -> Alert:
        """排到要推的后面。同一件事有了新说法，还没推出去的旧说法就不推了，不然手机上最后看到的是错的。"""
        waiting = [u for u in self.doc["unsent"] if not u["about"] or set(u["about"]) - about]
        item = {"id": alert.id, "title": alert.title, "body": alert.body, "urgent": alert.urgent, "at": _stamp(now), "tried": "", "about": sorted(about)}
        self.doc["unsent"] = [*waiting, {**item, **more}]
        return alert

    def _drop_late(self, now: datetime) -> bool:
        """来不及动手的不推了。卖的那条始终没推到手机上，就不算提醒过，那一笔隔天接着盯。"""
        late = [u for u in self.doc["unsent"] if not _worth(u, now)]
        for item in late:
            if (sold := item.get("sold")) and not self.doc["ticket"]:
                self.doc["ticket"] = sold
                self.score.reopen(sold["date"], sold["at"])
        self.doc["unsent"] = [u for u in self.doc["unsent"] if u not in late]
        return bool(late)

    def to_send(self, now: datetime) -> list[Alert]:
        """这一刻该推的，先发生的在前。"""
        with self._lock:
            if self._drop_late(now):
                self._save()
            waiting = self.doc["unsent"]
            fresh = any(not u["tried"] for u in waiting)  # 有新的要推，等着的先推，顺序才不乱
            price = self.values.get("t_price") if self.seen and (now - self.seen).total_seconds() < GAP_SEC else None
            return [_letter(u, now, price) for u in waiting if fresh or _rested(u, now)]

    def wanted(self, alert: Alert) -> bool:
        """前面那条推得慢的时候，后面这条可能已经被新说法盖过了。"""
        with self._lock:
            return any(u["id"] == alert.id for u in self.doc["unsent"])

    def delivered(self, alert: Alert, ok: bool | None, now: datetime) -> None:
        """推出去没有，记在那条提醒上，页面上看得到。ok 为空是没填推送渠道，谈不上推没推出去。"""
        with self._lock:
            again = ok is False and alert.urgent
            for item in [u for u in self.doc["unsent"] if u["id"] == alert.id]:
                item["tried"] = _stamp(now)
            self.doc["unsent"] = [u for u in self.doc["unsent"] if u["id"] != alert.id or again]
            marks = [e for e in self.doc.get("log", []) if e["id"] == alert.id]
            ticket = self.doc["ticket"]
            if ticket and ticket.get("id") == alert.id and ticket["date"] == f"{now:%Y-%m-%d}":
                marks.append(ticket)  # 买的那条没推到，后面叫卖的时候说法要换
            for item in marks if ok is not None else []:
                item["lost"] = not ok
            self._save()

    def drop_unsent(self) -> list[str]:
        """推送关着：要推的都不推了，返回标题。"""
        with self._lock:
            dropped, self.doc["unsent"] = [u["title"] for u in self.doc["unsent"]], []
            if dropped:
                self._save()
            return dropped

    def _buy_points(self, values: dict[str, Any], clock: str) -> list[str]:
        """他前后提过好几个买入条件，没说过要凑齐几个；到了哪些、差哪些，都摆出来。"""
        names = [b["name"] for b in ai.board_now(self.book, clock, values) if b.get("kind") == "buy"]
        held = ai.points(self.book, values, clock, "buy")
        short = [n for n in names if n not in held]
        return [f"他提过的买入条件，到了 {len(held)} 个：{'、'.join(held)}{'；没到：' + '、'.join(short) if short else ''}。"] if held else []

    def _exits(self, ticket: dict[str, Any]) -> dict[str, tuple[float, str]]:
        """提醒买的那一笔，到哪个价走，是他哪一条说的：涨够几个点，和跌破买的时候的当天最低。规矩里没有的就没有。"""
        said = {(c["m"], c["op"]): (c["v"], b["quote"]["src"]) for b in self.book.board if b.get("bought") for c in b["if"]}
        out = {}
        if ("t_gain", ">=") in said:
            want, src = said["t_gain", ">="]  # 涨幅只看到小数点后两位，差半分也算到了
            out["goal"] = (math.ceil(ticket["price"] * (1 + (want - 0.005) / 100) * 1000 - 1e-6) / 1000, f"+{want:g}%，{src}")
        if ("t_stop", "=") in said:
            out["stop"] = (ticket["low"], f"买的时候的当天最低，放量跌破才走，{said['t_stop', '='][1]}")
        return out

    def _exit_text(self, ticket: dict[str, Any]) -> str:
        names = {"goal": "止盈", "stop": "止损"}
        told = [f"{names[k]}看 {at:.3f}（{why}）" for k, (at, why) in self._exits(ticket).items()]
        return "，".join(told) + "。" if told else ""

    def _side_notes(self, alone: str, acts: list[str], values: dict[str, Any]) -> list[str]:
        """容易理解错的两句，由程序补上：没提醒过买就说卖，是对谁说的；买入条件到的时候已经涨上去了。"""
        notes = [alone] if alone else []
        if "加仓" in acts and values.get("t_pct", 0) > 0 and "t_top" in values:
            notes.append(CHASING.format(facts.show(facts.METRIC["t_pct"], values["t_pct"]), facts.show(facts.METRIC["t_top"], abs(values["t_top"])).lstrip("+")))
        return notes

    def _look_back(self, now: datetime, values: dict[str, Any]) -> bool:
        """提醒之后 170 走成什么样：半小时后一次，收盘一次。"""
        slot, price, done = _slot(now), values.get("t_price"), False
        for entry in self.doc["log"]:
            if not price or not entry.get("price"):
                continue
            move = round((price / entry["price"] - 1) * 100, 2)
            if "half" not in entry["after"] and slot - entry["slot"] >= 30:
                entry["after"]["half"], done = move, True
            if slot >= market_data.SLOT_CLOSE and entry["after"].get("close") != move:
                entry["after"]["close"], done = move, True
        return done

    # ------------------------------------------------------------ 每天的记录

    def _new_day(self, now: datetime) -> None:
        date = f"{now:%Y-%m-%d}"
        if self.doc.get("date") == date:
            return
        if self.doc.get("date"):
            kept = {k: self.doc[k] for k in ("date", "log", "calls", "yuan") if k in self.doc}
            self.doc["past"] = [kept, *self.doc["past"]][:PAST_DAYS]
        oldest = f"{now - timedelta(days=POSTS_DAYS):%Y-%m-%d}"
        # 发言从哪天开始给，一天里不变，只在后面加，模型那边才能一直用缓存
        self.doc["posts"] = [p for p in self.doc["posts"] if p["when"] >= oldest][-POSTS_MAX:]
        self._drop_late(now)
        self.doc.update({"date": date, "plans": [], "views": [], "log": [], "sent": {}, "calls": 0, "fast": 0, "yuan": 0.0})
        self.doc.setdefault("view", None)
        if self.doc["ticket"] and self._passed(self.doc["ticket"]["date"], date) > HOLD_DAYS:
            self.doc["ticket"] = None
        self.score.new_day(bool(self.doc["ticket"]))
        self._forget()
        self._errors, self._pause = 0, None
        self._save()

    def _keep_posts(self, rows: Iterable[dict[str, Any]], now: datetime) -> bool:
        """监控那边只留最近一百来条，这里多留几天。改过的旧帖用新内容。"""
        known = {p["pid"]: p for p in self.doc["posts"]}
        oldest = f"{now - timedelta(days=POSTS_DAYS):%Y-%m-%d}"
        fresh = [p for p in his_posts(rows) if known.get(p["pid"]) != p and p["when"] >= oldest]
        if not fresh:
            return False
        known.update({p["pid"]: p for p in fresh})
        self.doc["posts"] = sorted(known.values(), key=lambda p: (p["when"], p["pid"]))
        return True

    def _save(self) -> None:
        try:
            write_json_atomic(self.path, self.doc, indent=None)
        except OSError as exc:
            self.logger.warning("AI 阿狼：记录没存上 %s", exc)

    # ------------------------------------------------------------ 给网页

    def payload(self, now: datetime, ai_cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            today = self.doc.get("date") == f"{now:%Y-%m-%d}"
            fresh = self.seen is not None and 0 <= (now - self.seen).total_seconds() < 20
            view = self.doc.get("view")
            ticket = self.doc["ticket"]
            clock, fast = f"{now:%H:%M}", fast_of(ai_cfg)
            return {
                "ready": bool(self.book.rules),
                "key": has_key(ai_cfg),
                "today": f"{now:%Y-%m-%d}",
                "trading": alang_tape.trading_now(now),
                "live": fresh,
                "at": f"{self.seen:%H:%M:%S}" if fresh and self.seen else "",
                "asking": self._asking is not None,
                "checking": self._first is not None,
                "problem": self.problem or (f"AI 没答上来（{self._why}），过一会儿再试，条件照盯" if self._errors else ""),
                "view": self._view_out(view) if view else None,
                "risk": [{"name": b["name"], "note": b.get("note", ""), "quote": b["quote"]} for b in self._risks(now, self.values)] if today else [],
                "plans": [self._plan_out(p, clock) for p in self.doc.get("plans", [])] if today else [],
                "board": [self._board_out(b, clock) for b in ai.board_now(self.book, clock, self.values)],
                "bought": {**{k: ticket[k] for k in ("date", "at", "price")}, "gain": self.values.get("t_gain"), **{k: at for k, (at, _) in self._exits(ticket).items()}} if ticket else None,
                "log": list(reversed(self.doc.get("log", []))) if today else [],
                "spent": {"calls": self.doc["calls"], "yuan": round(self.doc["yuan"], 2)} if today else {"calls": 0, "yuan": 0.0},
                "fast": {"name": name_of(fast["base_url"]), "calls": self.doc.get("fast", 0) if today else 0, "why": self._fast_why if usual(ai_cfg) else ""} if fast else None,
                "past": self.doc["past"][:PAST_DAYS],
                "size": {"text": self._size_text(), "note": self.book.size["note"], "quotes": self.book.size["quotes"]} if self.book.size else None,
                "levels": self._levels_out(now),
                "score": self.score.page(self._judged()),
                "rules": len(self.book.rules),
                "rules_to": self.book.until,
            }

    def brief(self, now: datetime) -> dict[str, str] | None:
        """每一页顶上都看得到的一句：做T和买入现在怎么说。不在盘中、今天还没判断过，就没有。"""
        with self._lock:
            view = self.doc.get("view")
            if not view or view["at"][:10] != f"{now:%Y-%m-%d}" or f"{now:%H:%M}" >= CLOSED:
                return None
            return {"t": self._t_word(view), "buy": view["buy"]}

    def day(self, now: datetime, date: str = "") -> dict[str, Any]:
        """分时图要的：那天的价格和日均线，AI 提醒过的、他本人的买卖、他当时说的话。没有那一天就给最近的一天。"""
        days = self.lines.days(now)  # 要等行情源，不能占着锁，盯盘在等
        out: dict[str, Any] = {"today": f"{now:%Y-%m-%d}", "dates": [d.date for d in days], "failed": self.lines.failed, "date": ""}
        if not days:
            return out
        day = next((d for d in days if d.date == date), days[0])
        with self._lock:
            record = next((r for r in (self.doc, *self.doc["past"]) if r.get("date") == day.date), None)
            calls = [{**e, "after": dict(e["after"])} for e in (record or {}).get("log", []) if e.get("price")]  # 没有价格的是程序自己的情况
            posts = list(self.doc["posts"])
        return {
            **out,
            "date": day.date,
            "prev": day.prev_close,
            "line": alang_day.points(day),
            "calls": calls,
            "logged": record is not None,
            "replay": bool((record or {}).get("replay")),  # 还没上线那几天，是事后重放出来的，规矩里有他后来才说的话
            "his": alang_day.his_trades(self.book.trades, day.date),
            "posts": alang_day.his_words(posts, day.date),
        }

    def _alone_note(self, view: dict[str, Any]) -> str:
        """挂着的买或卖，只是说给一部分人的，那句说明。"""
        act = next((a for a, (k, v) in ai.ACTS.items() if k == "t" and view["t"] == v), "")
        return next((e["alone"] for e in reversed(self.doc.get("log", [])) if act in e["acts"]), "")

    def _t_word(self, view: dict[str, Any]) -> str:
        if view["t"] in ("可以买", "该卖了") and self._alone_note(view):
            return "可以接回" if view["t"] == "可以买" else "低位接过的，该卖了"
        return "等" if view["t"] == "拿着" and not self.doc["ticket"] else view["t"]  # 程序刚提醒过卖，模型还没重看

    def _view_out(self, view: dict[str, Any]) -> dict[str, Any]:
        cites = [q for q in (view.get("quote"), *(ai.quote_of(c, self.book, self.doc["posts"]) for c in view["cite"])) if q]
        odd = [q for q in (ai.quote_of(c, self.book, self.doc["posts"]) for c in view.get("odd", [])) if q]
        note = " ".join(self._side_notes(self._alone_note(view), [act for act, (k, v) in ai.ACTS.items() if view[k] == v], self.values))
        return {**{k: view[k] for k in ("at", "look", "say", "buy", "miss")}, "t": self._t_word(view), "note": note, "doubt": bool(view.get("doubt")), "quotes": cites, "odd": odd}

    def _size_text(self) -> str:
        """总仓位放多少：他说的两档，和上证现在站了几天。"""
        level, days, seen = self.book.size["level"], self.book.size["days"], self.doc.get("daily") or {}
        stood, reached = seen.get("stood"), seen.get("reached")
        if stood is not None and stood >= days:
            return f"上证收盘已经连着 {stood} 天站上 {level}，按他说的，B 反开启了，总仓位可以加到牛市的一半。"
        rule = f"熊市里，总仓位只放牛市的 1/4；上证收盘连着 {days} 天站上 {level}，才加到一半。"
        if stood is None:
            return rule
        once = f"{_day(reached)}满过 {days} 天，后来又跌回去了，他没说过跌回去怎么办。" if reached else ""
        return f"{rule}{once}现在 {stood} 天，{_day(seen['date'])}收在 {seen['close']['sh']:.0f}。"

    def _levels_out(self, now: datetime) -> dict[str, Any] | None:
        """关键价位，和现价比它高还是低。盘中跟着现价动；收了盘、还没开盘的时候，按最近一次收盘算。"""
        seen = self.doc.get("daily")
        if not seen or not self.book.lines:
            return None
        live = bool(self._lines) and self.doc["date"] == f"{now:%Y-%m-%d}" > seen["date"] and f"{now:%H:%M}" < CLOSED
        lines = self._lines if live else seen["levels"]
        price = {k: (live and self.values.get(f"{k}_price")) or close for k, close in seen["close"].items()}
        cell = lambda k, at: {"at": at, "gap": round((price[k] / at - 1) * 100, 1)} if at else None  # noqa: E731
        return {"date": seen["date"], "live": live, "rows": [{"name": name, **{k: cell(k, lines[k].get(name)) for k in lines}} for name in lines["t"]], **self.book.lines}

    def _plan_out(self, plan: dict[str, Any], clock: str) -> dict[str, Any]:
        return {
            "by": plan["by"],
            "do": plan["do"],
            "else": plan["else"],
            "state": plan["state"],
            "since": plan["since"],
            "hit": plan.get("hit", ""),
            "parts": [self._cond_out(c, clock) for c in plan["if"]],
            "quote": ai.quote_of(plan["cite"], self.book, self.doc["posts"]),
        }

    def _board_out(self, item: dict[str, Any], clock: str) -> dict[str, Any]:
        parts = [self._cond_out(c, clock) for c in item["if"]]
        return {"kind": ai.CORE_NAMES.get(item.get("kind", ""), ""), "name": item["name"], "note": item.get("note", ""), "ok": all(p["ok"] for p in parts), "parts": parts, "quote": item["quote"]}

    def _cond_out(self, cond: dict[str, Any], clock: str) -> dict[str, Any]:
        metric, value = facts.METRIC[cond["m"]], self.values.get(cond["m"])
        plain = metric.id == "t_open" or metric.choices == ("是", "否")
        return {"text": ai.cond_text(cond), "now": "" if value is None else facts.show(metric, value), "plain": plain, "ok": facts.all_met([cond], self.values, clock), "close": metric.close, "note": metric.note}


def _plan_key(plan: dict[str, Any]) -> str:
    return "&".join(sorted(f"{c['m']}{c['op']}{c['v']}" for c in plan["if"]))


def _result(one: dict[str, Any] | None) -> str:
    """这一笔走完了，赚了多少。"""
    if not one:
        return ""
    first, then = ("卖", "接回") if one["first"] == "卖" else ("买", "卖")
    day = "" if one["date"] == one["end_date"] else _day(one["date"]) + " "
    return f"这一笔：{day}{one['at']} {first} {one['price']:.3f}，现在{then} {one['end_price']:.3f}，{alang_score.gain(one):+.2f}%，没算手续费。"


def _day(date: str) -> str:
    return f"{int(date[5:7])}月{int(date[8:10])}日"


def _worth(item: dict[str, Any], now: datetime) -> bool:
    """没推出去的还值不值得推：卖的、程序自己的情况，当天收盘前都算数；买的要还买得成，价格也还没走远。"""
    age, clock = (now - _time(item["at"])).total_seconds(), f"{now:%H:%M}"
    if not item["tried"] and age < GAP_SEC:
        return True  # 刚定下来的，总要推一次
    if item["at"][:10] != f"{now:%Y-%m-%d}" or clock >= CLOSED:
        return False
    return not item.get("buy") or (age < SOON_SEC and (clock < "11:30" or "13:00" <= clock < LAST_ASK))


def _rested(item: dict[str, Any], now: datetime) -> bool:
    """离上一次没推出去，隔得够不够久。"""
    age = (now - _time(item["at"])).total_seconds()
    return (now - _time(item["tried"])).total_seconds() >= (RESEND_SEC if age < SOON_SEC else SLOW_SEC)


def _letter(item: dict[str, Any], now: datetime, price: float | None) -> Alert:
    """推到手机上的样子。晚了的写明本来几点就该到，和这中间 170 走到哪了。"""
    alert = Alert(item["title"], item["body"], item["urgent"], item["id"], bool(item["tried"]))
    if not item["tried"] and (now - _time(item["at"])).total_seconds() < RESEND_SEC:
        return alert
    moved = f"170 当时 {item['price']:.3f}，现在 {price:.3f}。" if item.get("price") and price else ""
    return replace(alert, body=f"这条 {item['at'][11:16]} 就该到，当时没推出去。{moved}\n{alert.body}")


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=market_data.BEIJING_TZ)


def _stamp(now: datetime) -> str:
    return f"{now:%Y-%m-%d %H:%M:%S}"


def _slot(now: datetime) -> int:
    return market_data.hhmm_to_slot(f"{now:%H:%M}") or 0
