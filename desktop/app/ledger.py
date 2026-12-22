"""账本：流水是唯一的数据源。持仓、摊薄成本、现金、本金都由流水按时间重放得到，
所以任何一笔流水都可以事后修改或删除，改完重放一遍即可。"""

from __future__ import annotations

import csv
import json
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from app.paths import replace_file, write_text_atomic
from app.portfolio import Holding, get_today_str
from app.quote_service import BEIJING_TZ

OPEN = "open"  # 期初 / 录入持仓：只加持仓，不动现金
BUY = "buy"
SELL = "sell"
DIVIDEND = "dividend"  # 分红：现金增加
DEPOSIT = "deposit"  # 转入：现金和本金都增加
WITHDRAW = "withdraw"  # 转出：现金和本金都减少
CASH_SET = "cash_set"  # 对账：把现金设为券商 App 上的数
PRINCIPAL_SET = "principal_set"  # 设置本金
POS_SET = "pos_set"  # 直接改持仓（股数、成本），不动现金
CARRY = "carry"  # 迁移旧版数据时带过来的当日已清仓盈亏

KIND_LABELS = {
    OPEN: "期初",
    BUY: "买入",
    SELL: "卖出",
    DIVIDEND: "分红",
    DEPOSIT: "转入",
    WITHDRAW: "转出",
    CASH_SET: "对账",
    PRINCIPAL_SET: "本金",
    POS_SET: "调整",
    CARRY: "结转",
}
TRADE_KINDS = (BUY, SELL)
CASH_KINDS = (DIVIDEND, DEPOSIT, WITHDRAW, CASH_SET, PRINCIPAL_SET)
_EPS = 1e-6


def now_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Entry:
    kind: str
    time: str = ""
    code: str = ""  # 规范代码，如 sh600036
    name: str = ""  # 记账时的证券名称
    price: float = 0.0  # 买卖成交价；期初 / 调整时是成本价
    shares: float = 0.0
    fee: float = 0.0
    amount: float = 0.0  # 资金类流水的金额（分红、转入、转出、对账后的现金、本金）
    fee_auto: Optional[float] = None  # 记账时系统估算的费用，用来标出“已修订”
    note: str = ""
    today_flag: bool = False  # 期初 / 调整：这是当天买入的，当日盈亏按成本算
    flows: Optional[dict] = None  # 迁移旧版数据时带过来的当日买卖流水
    id: str = ""

    @property
    def date(self) -> str:
        return self.time[:10]

    @property
    def gross(self) -> float:
        return self.price * self.shares

    @property
    def revised(self) -> bool:
        return self.fee_auto is not None and abs(self.fee - self.fee_auto) > 0.004


@dataclass
class Effect:
    """重放时这笔流水产生的结果，用于展示。"""

    cash_delta: float = 0.0
    realized: Optional[float] = None  # 卖出：相对卖出前成本的盈亏（已扣费）
    shares_after: Optional[float] = None
    cost_after: Optional[float] = None
    cash_after: float = 0.0
    error: str = ""  # 非空表示这笔没有生效（比如卖出超过当时的持仓）


@dataclass
class ClosedToday:
    """今天有买卖、但现在已经清仓的股票；当日盈亏要等拿到昨收价才能算。"""

    code: str
    prev_shares: float
    buy_amount: float
    sell_amount: float
    ref_cost: float  # 拿不到昨收价时的替代值


@dataclass
class StockStat:
    code: str
    realized: float = 0.0  # 已清仓的各轮盈亏之和（摊薄成本法下，清仓时才结算）
    dividends: float = 0.0
    fees: float = 0.0
    buy_count: int = 0
    sell_count: int = 0
    buy_amount: float = 0.0
    sell_amount: float = 0.0


@dataclass
class AccountState:
    holdings: List[Holding] = field(default_factory=list)
    cash: float = 0.0
    principal: float = 0.0
    cash_known: bool = False
    principal_known: bool = False
    closed_today: List[ClosedToday] = field(default_factory=list)
    carry_today: float = 0.0
    net_deposit_today: float = 0.0
    stats: Dict[str, StockStat] = field(default_factory=dict)
    effects: Dict[str, Effect] = field(default_factory=dict)
    names: Dict[str, str] = field(default_factory=dict)
    today: str = ""

    @property
    def ready(self) -> bool:
        """本金和现金都设置过，才能算总资产和累计盈亏。"""
        return self.cash_known and self.principal_known

    def holding(self, code: str) -> Optional[Holding]:
        for h in self.holdings:
            if h.code == code:
                return h
        return None

    def errors(self) -> List[str]:
        return [eid for eid, eff in self.effects.items() if eff.error]


@dataclass
class _Pos:
    seq: int
    shares: float = 0.0
    cost: float = 0.0
    buy_sh: float = 0.0
    buy_amt: float = 0.0
    sell_sh: float = 0.0
    sell_amt: float = 0.0
    touched_today: bool = False
    day_start_cost: float = 0.0


def ordered(entries: Iterable[Entry]) -> List[Entry]:
    """按时间排序；同一时间保持录入顺序。"""
    return [e for _i, e in sorted(enumerate(entries), key=lambda t: (t[1].time, t[0]))]


def replay(entries: Iterable[Entry], aliases: Optional[Dict[str, str]] = None, today: Optional[str] = None) -> AccountState:
    """把流水从头重放一遍，得到当前账户状态。"""
    today = today or get_today_str()
    aliases = aliases or {}
    st = AccountState(today=today)
    pos: Dict[str, _Pos] = {}

    for e in ordered(entries):
        eff = st.effects[e.id] = Effect()
        is_today = e.date == today
        if e.code and e.name:
            st.names[e.code] = e.name
        kind = e.kind
        p: Optional[_Pos] = None
        stat: Optional[StockStat] = None
        if kind in (OPEN, POS_SET, BUY, SELL):
            p = pos.get(e.code)
            if p is None:
                p = pos[e.code] = _Pos(seq=len(pos) + 1)
            if is_today and not p.touched_today:
                p.touched_today = True
                p.day_start_cost = p.cost
            stat = st.stats.setdefault(e.code, StockStat(code=e.code))

        if kind == OPEN and p is not None:
            if e.shares <= 0:
                eff.error = "股数必须大于 0"
            else:
                total = p.shares + e.shares
                p.cost = round((p.cost * p.shares + e.price * e.shares) / total, 4)
                p.shares = total
                if is_today:
                    if e.flows and e.flows.get("date") == today:
                        p.buy_sh += float(e.flows.get("buy_shares", 0.0))
                        p.buy_amt += float(e.flows.get("buy_amount", 0.0))
                        p.sell_sh += float(e.flows.get("sell_shares", 0.0))
                        p.sell_amt += float(e.flows.get("sell_amount", 0.0))
                    elif e.today_flag:
                        p.buy_sh += e.shares
                        p.buy_amt += e.price * e.shares
        elif kind == POS_SET and p is not None:
            new_shares = max(0.0, e.shares)
            preserve_flows = bool(e.flows and e.flows.get("preserve_today_flows")) and abs(p.shares - new_shares) < _EPS
            p.shares = new_shares
            p.cost = e.price
            if is_today and not preserve_flows:  # 手动改过之后，当日盈亏回到“按昨收算”，除非注明是今天买的或云端成本对齐
                p.buy_sh = p.buy_amt = p.sell_sh = p.sell_amt = 0.0
                if e.today_flag and p.shares > 0:
                    p.buy_sh, p.buy_amt = p.shares, p.cost * p.shares
        elif kind == BUY and p is not None and stat is not None:
            if e.price <= 0 or e.shares <= 0:
                eff.error = "成交价和股数必须大于 0"
            else:
                amt = e.price * e.shares + e.fee
                total = p.shares + e.shares
                p.cost = round((p.cost * p.shares + amt) / total, 4)
                p.shares = total
                st.cash -= amt
                eff.cash_delta = -amt
                stat.buy_count += 1
                stat.buy_amount += e.price * e.shares
                stat.fees += e.fee
                if is_today:
                    p.buy_sh += e.shares
                    p.buy_amt += amt
        elif kind == SELL and p is not None and stat is not None:
            if e.price <= 0 or e.shares <= 0:
                eff.error = "成交价和股数必须大于 0"
            elif e.shares > p.shares + _EPS:
                eff.error = "卖出股数超过当时的持仓"
            else:
                proceeds = e.price * e.shares - e.fee
                eff.realized = proceeds - p.cost * e.shares
                remaining = p.shares - e.shares
                if remaining > _EPS:
                    p.cost = round((p.cost * p.shares - proceeds) / remaining, 4)
                    p.shares = remaining
                else:
                    stat.realized += proceeds - p.cost * p.shares
                    p.shares = 0.0
                st.cash += proceeds
                eff.cash_delta = proceeds
                stat.sell_count += 1
                stat.sell_amount += e.price * e.shares
                stat.fees += e.fee
                if is_today:
                    p.sell_sh += e.shares
                    p.sell_amt += proceeds
        elif kind == DIVIDEND:
            st.cash += e.amount
            eff.cash_delta = e.amount
            if e.code:
                st.stats.setdefault(e.code, StockStat(code=e.code)).dividends += e.amount
        elif kind == DEPOSIT:
            st.cash += e.amount
            st.principal += e.amount
            st.cash_known = st.principal_known = True
            eff.cash_delta = e.amount
            if is_today:
                st.net_deposit_today += e.amount
        elif kind == WITHDRAW:
            st.cash -= e.amount
            st.principal -= e.amount
            st.cash_known = st.principal_known = True
            eff.cash_delta = -e.amount
            if is_today:
                st.net_deposit_today -= e.amount
        elif kind == CASH_SET:
            eff.cash_delta = e.amount - st.cash
            st.cash = e.amount
            st.cash_known = True
        elif kind == PRINCIPAL_SET:
            st.principal = e.amount
            st.principal_known = True
        elif kind == CARRY:
            if is_today:
                st.carry_today += e.amount

        if p is not None:
            eff.shares_after = p.shares
            eff.cost_after = p.cost
        eff.cash_after = st.cash

    for code, p in sorted(pos.items(), key=lambda kv: kv[1].seq):
        has_flows = p.buy_sh > 0 or p.sell_sh > 0
        if p.shares > _EPS:
            st.holdings.append(
                Holding(
                    code=code,
                    cost=p.cost,
                    shares=p.shares,
                    alias=aliases.get(code, ""),
                    trade_date=today if has_flows else "",
                    today_buy_shares=p.buy_sh,
                    today_buy_amount=p.buy_amt,
                    today_sell_shares=p.sell_sh,
                    today_sell_amount=p.sell_amt,
                )
            )
        elif has_flows:
            st.closed_today.append(
                ClosedToday(
                    code=code,
                    prev_shares=max(0.0, p.sell_sh - p.buy_sh),
                    buy_amount=p.buy_amt,
                    sell_amount=p.sell_amt,
                    ref_cost=p.day_start_cost,
                )
            )
    return st


class Ledger:
    """流水文件（JSON）。每次保存前把上一份留作 .bak。"""

    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.entries: List[Entry] = []
        self.recovered_from_backup = False
        self.load()

    @property
    def exists(self) -> bool:
        return self.path.exists()

    @staticmethod
    def _parse_raw_entries(raw: object) -> Optional[List[Entry]]:
        if not isinstance(raw, dict):
            return None
        items = raw.get("entries", [])
        if not isinstance(items, list):
            return None
        known = set(Entry.__dataclass_fields__)
        parsed: List[Entry] = []
        for item in items:
            if isinstance(item, dict) and item.get("kind") in KIND_LABELS:
                parsed.append(Entry(**{k: v for k, v in item.items() if k in known}))
        return parsed

    def load(self) -> None:
        self.entries = []
        self.recovered_from_backup = False
        if not self.path.exists():
            return
        parsed: Optional[List[Entry]] = None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            parsed = self._parse_raw_entries(raw)
        except (OSError, json.JSONDecodeError):
            parsed = None
        if parsed is not None:
            self.entries = parsed
            return

        # 主文件损坏：隔离损坏文件并尝试从 .bak.json 自动恢复，避免下次 save() 把损坏内容覆写进 .bak.json
        corrupt_dst = self.path.with_name(f"{self.path.stem}.corrupt.{int(datetime.now().timestamp())}.json")
        try:
            shutil.copy2(self.path, corrupt_dst)
        except OSError:
            pass
        bak_path = self.path.with_suffix(".bak.json")
        if bak_path.exists():
            try:
                bak_raw = json.loads(bak_path.read_text(encoding="utf-8"))
                bak_parsed = self._parse_raw_entries(bak_raw)
                if bak_parsed is not None:
                    self.entries = bak_parsed
                    self.recovered_from_backup = True
            except (OSError, json.JSONDecodeError):
                pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": self.VERSION, "entries": [asdict(e) for e in self.entries]}
        if self.path.exists():
            # 仅当现有主文件是有效 JSON 字典时才更新 .bak.json，绝不把损坏文件覆盖掉好备份
            try:
                cur_raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(cur_raw, dict):
                    shutil.copy2(self.path, self.path.with_suffix(".bak.json"))
            except (OSError, json.JSONDecodeError):
                pass
        write_text_atomic(self.path, json.dumps(payload, ensure_ascii=False, indent=1))

    def add(self, entry: Entry) -> Entry:
        if not entry.id:
            entry.id = uuid.uuid4().hex[:12]
        if not entry.time:
            entry.time = now_str()
        self.entries.append(entry)
        return entry

    def get(self, entry_id: str) -> Optional[Entry]:
        for e in self.entries:
            if e.id == entry_id:
                return e
        return None

    def remove(self, entry_id: str) -> Optional[Entry]:
        e = self.get(entry_id)
        if e is not None:
            self.entries.remove(e)
        return e

    def ordered(self) -> List[Entry]:
        return ordered(self.entries)


# ---------------------------------------------------------------- 导出

CSV_COLUMNS = ["时间", "类型", "代码", "名称", "价格", "数量", "成交金额", "费用", "现金变动", "操作后股数", "操作后成本", "现金余额", "备注"]


def display_code(norm_code: str) -> str:
    """sh600036 -> 600036.SH（带字母，Excel 不会吃掉 000001 的前导零）。"""
    if len(norm_code) == 8 and norm_code[:2].isalpha():
        return f"{norm_code[2:]}.{norm_code[:2].upper()}"
    return norm_code


def _num(val: Optional[float], digits: int = 4) -> str:
    if val is None:
        return ""
    text = f"{val:.{digits}f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def entry_row(e: Entry, eff: Optional[Effect]) -> List[str]:
    trade = e.kind in TRADE_KINDS
    pos_kind = e.kind in (OPEN, POS_SET)
    note = e.note
    if eff is not None and eff.error:
        note = f"【未生效：{eff.error}】{note}"
    return [
        e.time,
        KIND_LABELS.get(e.kind, e.kind),
        display_code(e.code) if e.code else "",
        e.name,
        _num(e.price) if (trade or pos_kind) else "",
        _num(e.shares) if (trade or pos_kind) else "",
        _num(e.gross, 2) if trade else (_num(e.amount, 2) if e.kind in CASH_KINDS else ""),
        _num(e.fee, 2) if trade else "",
        _num(eff.cash_delta, 2) if eff is not None and e.kind not in (OPEN, POS_SET, PRINCIPAL_SET, CARRY) else "",
        _num(eff.shares_after) if eff is not None and eff.shares_after is not None else "",
        _num(eff.cost_after) if eff is not None and eff.cost_after is not None else "",
        _num(eff.cash_after, 2) if eff is not None else "",
        note,
    ]


def export_csv(entries: Iterable[Entry], state: AccountState, dest: Path) -> int:
    """导出流水到 CSV（UTF-8 带 BOM，Excel 直接打开不乱码），返回行数。"""
    rows = [entry_row(e, state.effects.get(e.id)) for e in ordered(entries)]
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        writer.writerows(rows)
    return len(rows)


# ---------------------------------------------------------------- 每日快照


class DailyBook:
    """每天一条账户快照（当日盈亏、总资产等），盈亏日历和收益曲线用。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.days: Dict[str, dict] = {}
        self._dirty = False
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.days = {k: v for k, v in raw.items() if isinstance(v, dict)}
            except (OSError, json.JSONDecodeError):
                pass

    def record(self, date: str, **values: Optional[float]) -> None:
        clean = {k: round(float(v), 2) for k, v in values.items() if v is not None}
        if self.days.get(date) != clean:
            self.days[date] = clean
            self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        write_text_atomic(self.path, json.dumps(dict(sorted(self.days.items())), ensure_ascii=False, indent=1))
        self._dirty = False

    def month(self, year: int, month: int) -> Dict[int, dict]:
        prefix = f"{year:04d}-{month:02d}-"
        return {int(d[8:10]): v for d, v in self.days.items() if d.startswith(prefix)}

    def export_csv(self, dest: Path) -> int:
        cols = [("daily_pnl", "当日盈亏"), ("total_assets", "总资产"), ("market_value", "持仓市值"), ("cash", "现金"), ("principal", "本金")]
        with Path(dest).open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["日期"] + [c[1] for c in cols])
            for d, v in sorted(self.days.items()):
                writer.writerow([d] + [_num(v.get(k), 2) for k, _ in cols])
        return len(self.days)
