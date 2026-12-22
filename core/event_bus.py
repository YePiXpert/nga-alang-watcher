"""统一云端事件总线：持久化告警、阿狼重点帖、双跌停筛选与晚间复盘事件流（logs/events.jsonl）。"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from core.storage import write_text_atomic

BEIJING_TZ = timezone(timedelta(hours=8))

VALID_CATEGORIES = ("sentinel", "volume", "alang", "crowd", "screener", "nightly", "system")


@dataclass
class CloudEvent:
    """云端大脑产生的单条标准化事件。"""

    id: int
    ts: float
    time_str: str
    category: str
    level: str
    title: str
    body: str
    ai_brief: str = ""
    symbol: str = ""
    url: str = ""
    channels: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def infer_event_category(group: str = "", title: str = "", explicit: str = "") -> str:
    """根据通知分组或标题自动归类到标准事件分类。"""
    exp = str(explicit or "").strip().lower()
    if exp in VALID_CATEGORIES:
        return exp
    g = str(group or "").strip().lower()
    t = str(title or "")
    if "volume" in g or t.startswith("[两市量能]"):
        return "volume"
    if "screener" in g or "双跌停" in t:
        return "screener"
    if "nightly" in g or "晚间复盘" in t or "盘后复盘" in t:
        return "nightly"
    if "crowd" in g or "全楼" in t:
        return "crowd"
    if "sentinel" in g or any(
        k in t
        for k in (
            "[低吸区]",
            "[高抛区]",
            "[止损破位]",
            "[风控红线]",
            "[牛熊底线",
            "[做T禁买红线]",
            "[低开缺口卖点]",
            "[5日线利润保护]",
            "[15m233",
            "[13日止损",
            "[防跳水",
            "[放转缩]",
            "[异动",
            "[B反风向标]",
            "[指数预警]",
            "[风向标",
            "m1555",
            "m6055",
            "15m55",
            "60m55",
            "55线",
        )
    ):
        return "sentinel"
    if "alang" in g or "阿狼" in t or "[重点" in t or "[盘面" in t or "[编辑" in t:
        return "alang"
    return "system"


def infer_event_level(level: str = "", title: str = "") -> str:
    lv = str(level or "").strip().lower()
    if lv in ("urgent", "important", "normal"):
        return lv
    if lv == "timesensitive":
        return "urgent"
    t = str(title or "")
    if any(
        k in t
        for k in (
            "[止损",
            "[风控红线]",
            "[牛熊底线",
            "[做T禁买红线]",
            "[低开缺口卖点]",
            "[5日线利润保护]",
            "[防跳水",
            "[重点",
            "[高抛区]",
            "[低吸区]",
        )
    ):
        return "important"
    return "normal"


class EventBus:
    """线程安全、支持重启恢复与环形裁剪的本地 JSONL 事件流。"""

    def __init__(
        self,
        path: Path,
        max_keep: int = 500,
        trim_threshold: int = 600,
    ) -> None:
        self.path = Path(path)
        self.max_keep = max(50, int(max_keep))
        self.trim_threshold = max(self.max_keep + 20, int(trim_threshold))
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._next_id = 1
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._events = []
            self._next_id = 1
            return
        loaded: list[dict[str, Any]] = []
        max_id = 0
        try:
            for line in self.path.read_text(encoding="utf-8", errors="ignore").splitlines():
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(obj, dict) or not obj.get("title"):
                    continue
                try:
                    eid = int(obj.get("id") or 0)
                except (TypeError, ValueError):
                    eid = 0
                if eid <= 0:
                    eid = max_id + 1
                obj["id"] = eid
                max_id = max(max_id, eid)
                loaded.append(obj)
        except OSError:
            loaded = []
        if len(loaded) > self.max_keep:
            loaded = loaded[-self.max_keep :]
        self._events = loaded
        self._next_id = max_id + 1

    @staticmethod
    def _clone_event(ev: dict[str, Any]) -> dict[str, Any]:
        out = dict(ev)
        out["channels"] = list(ev.get("channels") or [])
        return out

    def _rewrite_events(self, events: list[dict[str, Any]]) -> None:
        text = "\n".join(json.dumps(e, ensure_ascii=False) for e in events)
        if text:
            text += "\n"
        write_text_atomic(self.path, text)

    def publish(
        self,
        title: str,
        body: str = "",
        *,
        category: str = "",
        group: str = "",
        level: str = "",
        ai_brief: str = "",
        symbol: str = "",
        url: str = "",
        channels: Optional[list[str]] = None,
        ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """写入一条事件并持久化（先落盘再更新内存，超过阈值时原子裁剪保留最新 max_keep 条）。"""
        now_ts = float(ts) if ts is not None else time.time()
        dt_bj = datetime.fromtimestamp(now_ts, BEIJING_TZ)
        cat = infer_event_category(group=group, title=title, explicit=category)
        lv = infer_event_level(level=level, title=title)
        with self._lock:
            ev = CloudEvent(
                id=self._next_id,
                ts=round(now_ts, 3),
                time_str=dt_bj.strftime("%Y-%m-%d %H:%M:%S"),
                category=cat,
                level=lv,
                title=str(title or "").strip()[:180],
                body=str(body or "").strip()[:4000],
                ai_brief=str(ai_brief or "").strip()[:1200],
                symbol=str(symbol or "").strip().lower(),
                url=str(url or "").strip()[:400],
                channels=[str(c) for c in (channels or []) if str(c).strip()],
            ).to_dict()
            next_events = [*self._events, ev]
            if len(next_events) >= self.trim_threshold:
                trimmed = next_events[-self.max_keep :]
                self._rewrite_events(trimmed)
                self._events = trimmed
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                    f.flush()
                self._events.append(ev)
            self._next_id += 1
            return self._clone_event(ev)

    def latest_id(self) -> int:
        with self._lock:
            return (self._events[-1]["id"] if self._events else max(0, self._next_id - 1))

    def since(
        self,
        since_id: int = 0,
        limit: int = 50,
        categories: Optional[set[str]] = None,
    ) -> list[dict[str, Any]]:
        """返回 id > since_id 的增量事件（按 id 升序分页，从最早未读开始，不跳漏中间事件）。"""
        lim = max(1, min(200, int(limit or 50)))
        sid = max(0, int(since_id or 0))
        cats = {c.strip().lower() for c in categories if c and c.strip()} if categories else None
        with self._lock:
            out = [
                self._clone_event(e)
                for e in self._events
                if int(e.get("id") or 0) > sid and (cats is None or str(e.get("category") or "").lower() in cats)
            ]
        return out[:lim]

    def recent(self, limit: int = 50, categories: Optional[set[str]] = None) -> list[dict[str, Any]]:
        """返回最近若干条事件（按时间倒序，最新在前）。"""
        lim = max(1, min(200, int(limit or 50)))
        cats = {c.strip().lower() for c in categories if c and c.strip()} if categories else None
        with self._lock:
            items = [
                self._clone_event(e)
                for e in self._events
                if (cats is None or str(e.get("category") or "").lower() in cats)
            ]
        items.reverse()
        return items[:lim]
