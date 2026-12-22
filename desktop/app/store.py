"""数据中枢：配置 + 账本 + 每日快照。所有改账的操作都走这里，改完自动重放、保存、更新 CSV 镜像。"""

from __future__ import annotations

import copy
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from app import paths
from app.account import AccountView
from app.ledger import (
    BUY,
    CARRY,
    CASH_SET,
    DEPOSIT,
    DIVIDEND,
    OPEN,
    POS_SET,
    PRINCIPAL_SET,
    SELL,
    WITHDRAW,
    AccountState,
    DailyBook,
    Effect,
    Entry,
    Ledger,
    export_csv,
    now_str,
    replay,
)
from app.portfolio import AppConfig, Holding, get_today_str, load_config, save_config

LEDGER_NAME = "ledger.json"
DAILY_NAME = "daily.json"
V3_JOURNAL = "操作明细.v3.csv"  # 旧版的操作明细（迁移时改名保留）
V3_JOURNAL_DONE = "操作明细.v3.已导入.csv"
LEGACY_OPEN_NOTE = "从旧版本带过来的持仓"
LEGACY_CARRY_NOTE = "旧版本记录的当日已清仓盈亏"


def _legacy_code(raw: str) -> str:
    """旧版明细里的代码写成 600036.SH，转回 sh600036。"""
    raw = raw.strip()
    if "." in raw:
        digits, market = raw.split(".", 1)
        return market.lower() + digits
    from app.quote_service import normalize_a_share_code

    return normalize_a_share_code(raw)


def _num(text: str) -> float:
    try:
        return float(str(text).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def fmt_shares(val: float) -> str:
    return f"{int(round(val))}" if abs(val - round(val)) < 1e-6 else f"{val:g}"


@dataclass
class TradePreview:
    cash_known: bool
    cash_before: float
    cash_after: float
    shares_before: float
    shares_after: float
    cost_before: float
    cost_after: float
    realized: Optional[float]  # 卖出：相对卖出前成本的盈亏


class Store:
    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.dir = Path(data_dir) if data_dir else paths.data_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.dir / paths.CONFIG_NAME
        self.config: AppConfig = load_config(self.config_path)
        self.ledger = Ledger(self.dir / LEDGER_NAME)
        self.daily = DailyBook(self.dir / DAILY_NAME)
        self.state = AccountState()
        self._migrate_legacy()
        self.refresh()
        try:
            self._import_v3_journal()
        except Exception:  # 旧明细格式不对也不能影响启动；文件留着，下次再试
            self.refresh()

    # ================================================================ 基础

    @property
    def holdings(self) -> List[Holding]:
        return self.state.holdings

    @property
    def journal_csv(self) -> Path:
        return self.dir / paths.JOURNAL_NAME

    def refresh(self, today: Optional[str] = None) -> AccountState:
        """重放账本。跨天后也要调一次，让“今日”口径换到新的一天。"""
        self.state = replay(self.ledger.entries, self.config.aliases, today)
        return self.state

    def save_config(self) -> None:
        save_config(self.config, self.config_path)

    def find(self, code: str) -> Optional[Holding]:
        return self.state.holding(code)

    def name_of(self, code: str, fallback: str = "") -> str:
        return self.config.aliases.get(code) or self.state.names.get(code) or fallback or code[2:]

    def _commit(self) -> None:
        self.ledger.save()
        self.refresh()
        try:  # 顺手更新一份 Excel 能直接打开的流水；文件正被 Excel 占用时跳过
            export_csv(self.ledger.entries, self.state, self.journal_csv)
        except OSError:
            pass

    def _mutate(self, change: Callable[[], Optional[str]]) -> AccountState:
        """执行一次改账。如果改完有流水变得无效（比如卖出超过持仓），整体撤回并抛 ValueError。"""
        backup = [copy.copy(e) for e in self.ledger.entries]
        had_errors = set(self.state.errors())
        focus = change()
        state = replay(self.ledger.entries, self.config.aliases)
        new_errors = [eid for eid in state.errors() if eid not in had_errors]
        if new_errors:
            eid = focus if focus in new_errors else new_errors[0]
            entry = self.ledger.get(eid)
            reason = state.effects[eid].error
            self.ledger.entries = backup
            if entry is not None and eid != focus:
                raise ValueError(f"这样改之后，{entry.time[5:16]} 那笔{entry.name or ''}流水会出问题：{reason}")
            raise ValueError(reason)
        self._commit()
        return self.state

    # ================================================================ 旧数据迁移

    def _migrate_legacy(self) -> None:
        """v3 及以前把持仓存在 portfolio.json 里；第一次用 v4 时转成期初流水。"""
        cfg = self.config
        if self.ledger.exists or not cfg.holdings:
            if cfg.schema < 4:
                cfg.schema = 4
                cfg.holdings = []
                if self.config_path.exists():
                    self.save_config()
            return

        today, t = get_today_str(), now_str()
        for h in cfg.holdings:
            flows, today_flag = None, False
            if h.trade_date == today and (h.today_buy_shares > 0 or h.today_sell_shares > 0):
                flows = {
                    "date": today,
                    "buy_shares": h.today_buy_shares,
                    "buy_amount": h.today_buy_amount,
                    "sell_shares": h.today_sell_shares,
                    "sell_amount": h.today_sell_amount,
                }
            elif h.buy_date == today:
                today_flag = True
            self.ledger.add(
                Entry(kind=OPEN, time=t, code=h.code, price=h.cost, shares=h.shares, today_flag=today_flag, flows=flows, note="从旧版本带过来的持仓")
            )
        s = cfg.settings
        if s.today_closed_pnl and s.today_closed_pnl_date == today:
            self.ledger.add(Entry(kind=CARRY, time=t, amount=s.today_closed_pnl, note="旧版本记录的当日已清仓盈亏"))

        backup = self.dir / "portfolio.v3.bak.json"
        if self.config_path.exists() and not backup.exists():
            try:
                shutil.copy2(self.config_path, backup)
            except OSError:
                pass
        old_csv = self.journal_csv
        if old_csv.exists():
            try:
                old_csv.replace(self.dir / "操作明细.v3.csv")
            except OSError:
                pass
        cfg.holdings = []
        cfg.schema = 4
        s.today_closed_pnl, s.today_closed_pnl_date = 0.0, ""
        self.ledger.save()
        self.save_config()

    def _import_v3_journal(self) -> int:
        """把旧版操作明细里的每一笔（买入、卖出、录入 / 修改 / 删除持仓）补成真正的流水。

        迁移时只按最终持仓记了期初，旧版的买卖就看不到了。这里按每只股票第一笔之前的持仓补一条期初，
        后面逐笔记成买入 / 卖出，替换掉迁移时那条“最终持仓”的期初和当日结转。
        补完后每只股票的股数、成本必须和补之前一致：对不上的用一条“改持仓”校正，出错就整个放弃。
        """
        import csv
        from datetime import datetime, timedelta

        src = self.dir / V3_JOURNAL
        if not src.exists():
            return 0
        with src.open(encoding="utf-8-sig", newline="") as f:
            rows = [r for r in csv.DictReader(f) if (r.get("时间") or "").strip() and (r.get("代码") or "").strip()]
        rows.sort(key=lambda r: r["时间"])
        legacy_open = {e.code: e for e in self.ledger.entries if e.kind == OPEN and e.note == LEGACY_OPEN_NOTE}
        if not rows or not legacy_open and not any(e.kind == CARRY for e in self.ledger.entries):
            return 0  # 没有可补的：明细是空的，或者账本不是从旧版迁移来的（不能乱插）

        before = {h.code: (h.shares, h.cost) for h in self.state.holdings}
        by_code: dict = {}
        for r in rows:
            by_code.setdefault(_legacy_code(r["代码"]), []).append(r)

        added: List[Entry] = []
        sell_dates = set()
        for code, rs in by_code.items():
            first = rs[0]
            op = first.get("操作", "")
            s, amt, fee = _num(first.get("股数")), _num(first.get("成交金额")), _num(first.get("费用"))
            sa, ca = _num(first.get("操作后股数")), _num(first.get("操作后成本"))
            pre_shares = pre_cost = 0.0
            if "买" in op:
                pre_shares = sa - s
                if pre_shares > 1e-6:
                    pre_cost = (ca * sa - amt - fee) / pre_shares
            elif "清仓" in op:
                pre_shares = s
                pre_cost = ((amt - fee) - _num(first.get("已实现盈亏"))) / s if s > 0 else 0.0
            elif "卖" in op:
                pre_shares = sa + s
                pre_cost = (ca * sa + (amt - fee)) / pre_shares if pre_shares > 0 else 0.0
            if pre_shares > 1e-6:
                day = datetime.strptime(first["时间"][:10], "%Y-%m-%d") - timedelta(days=1)
                added.append(Entry(kind=OPEN, time=day.strftime("%Y-%m-%d") + " 15:00:00", code=code, name=first.get("名称", ""),
                                   price=round(pre_cost, 4), shares=pre_shares, note="旧版记录之前就有的持仓"))
            for r in rs:
                op = r.get("操作", "")
                common = dict(time=r["时间"][:19], code=code, name=r.get("名称", ""), note=(r.get("备注") or "旧版记录").strip())
                price, shares, fee = _num(r.get("成交价")), _num(r.get("股数")), _num(r.get("费用"))
                if "买" in op:
                    added.append(Entry(kind=BUY, price=price, shares=shares, fee=fee, **common))
                elif "清仓" in op or "卖" in op:
                    added.append(Entry(kind=SELL, price=price, shares=shares, fee=fee, **common))
                    sell_dates.add(r["时间"][:10])
                elif "删" in op:
                    added.append(Entry(kind=POS_SET, price=0.0, shares=0.0, **common))
                elif "录入" in op or "添加" in op or "新增" in op:
                    added.append(Entry(kind=OPEN, price=_num(r.get("操作后成本")), shares=_num(r.get("操作后股数")), **common))
                elif "改" in op:
                    added.append(Entry(kind=POS_SET, price=_num(r.get("操作后成本")), shares=_num(r.get("操作后股数")), **common))

        def change() -> None:
            keep = []
            for e in self.ledger.entries:
                if e.kind == OPEN and e.note == LEGACY_OPEN_NOTE and e.code in by_code:
                    continue  # 由逐笔流水代替
                if e.kind == CARRY and e.note == LEGACY_CARRY_NOTE and e.date in sell_dates:
                    continue  # 当天清仓的那笔现在有真正的卖出流水了
                keep.append(e)
            self.ledger.entries = keep
            for e in added:
                self.ledger.add(e)
            # 核对：每只股票的股数、成本要和补之前一样，不一样就在迁移那一刻校正回去
            after = {h.code: (h.shares, h.cost) for h in replay(self.ledger.entries, self.config.aliases).holdings}
            for code in by_code:
                want, got = before.get(code, (0.0, 0.0)), after.get(code, (0.0, 0.0))
                if abs(want[0] - got[0]) > 1e-6 or (want[0] > 0 and abs(want[1] - got[1]) > 0.0005):
                    anchor = legacy_open.get(code)
                    self.ledger.add(Entry(kind=POS_SET, time=anchor.time if anchor else now_str(), code=code,
                                          price=want[1], shares=want[0], note="按旧版最终持仓校正"))
            return None

        self._mutate(change)
        src.replace(self.dir / V3_JOURNAL_DONE)
        return len(added)

    # ================================================================ 交易

    def _trade_entry(self, code: str, side: str, price: float, shares: float, fee: float, name: str = "") -> Entry:
        if side not in ("buy", "sell"):
            raise ValueError(f"不支持的交易方向：{side}")
        if fee < 0:
            raise ValueError("费用不能为负数")
        return Entry(kind=BUY if side == "buy" else SELL, code=code, name=name or self.state.names.get(code, ""), price=price, shares=shares, fee=fee)

    def preview_trade(self, code: str, side: str, price: float, shares: float, fee: float) -> TradePreview:
        """不落账，只算这笔交易之后的现金、持仓和成本。无效时抛 ValueError。"""
        e = self._trade_entry(code, side, price, shares, fee)
        e.id, e.time = "__preview__", now_str()
        before = self.find(code)
        state = replay(self.ledger.entries + [e], self.config.aliases)
        eff = state.effects[e.id]
        if eff.error:
            raise ValueError(eff.error)
        return TradePreview(
            cash_known=self.state.cash_known,
            cash_before=self.state.cash,
            cash_after=eff.cash_after,
            shares_before=before.shares if before else 0.0,
            shares_after=eff.shares_after or 0.0,
            cost_before=before.cost if before else 0.0,
            cost_after=eff.cost_after or 0.0,
            realized=eff.realized,
        )

    def trade(
        self,
        code: str,
        side: str,
        price: float,
        shares: float,
        fee: float,
        name: str = "",
        fee_auto: Optional[float] = None,
        when: str = "",
        note: str = "",
    ) -> str:
        """记一笔买入 / 卖出，返回给用户看的结果说明。"""
        e = self._trade_entry(code, side, price, shares, fee, name)
        e.fee_auto, e.time, e.note = fee_auto, when, note

        def change() -> str:
            return self.ledger.add(e).id

        state = self._mutate(change)
        eff: Effect = state.effects[e.id]
        after = eff.shares_after or 0.0
        if side == "buy":
            return f"已买入 {fmt_shares(shares)} 股，现在持有 {fmt_shares(after)} 股，成本 {eff.cost_after:.3f}"
        if after > 1e-6:
            return f"已卖出 {fmt_shares(shares)} 股，还剩 {fmt_shares(after)} 股，成本 {eff.cost_after:.3f}"
        realized = eff.realized or 0.0
        return f"已清仓，这一轮盈亏 {'+' if realized > 0 else ''}{realized:,.2f}"

    # ================================================================ 资金

    def add_cash_entry(self, kind: str, amount: float, code: str = "", name: str = "", note: str = "", when: str = "") -> None:
        """分红 / 转入 / 转出。"""
        if kind not in (DIVIDEND, DEPOSIT, WITHDRAW):
            raise ValueError(f"不支持的资金流水：{kind}")
        if amount <= 0:
            raise ValueError("金额必须大于 0")
        self._mutate(lambda: self.ledger.add(Entry(kind=kind, time=when, code=code, name=name, amount=amount, note=note)).id)

    def set_account(self, principal: Optional[float] = None, cash: Optional[float] = None, note: str = "") -> None:
        """设置本金，或按券商 App 上的数对账现金。传 None 的那一项不动。"""
        if principal is not None and principal < 0:
            raise ValueError("本金不能为负数")

        def change() -> Optional[str]:
            t = now_str()
            if principal is not None:
                self.ledger.add(Entry(kind=PRINCIPAL_SET, time=t, amount=principal, note=note))
            if cash is not None:
                self.ledger.add(Entry(kind=CASH_SET, time=t, amount=cash, note=note))
            return None

        if principal is not None or cash is not None:
            self._mutate(change)

    # ================================================================ 直接改持仓

    def set_position(
        self,
        code: str,
        shares: float,
        cost: float,
        name: str = "",
        today_flag: bool = False,
        note: str = "",
        preserve_today_flows: bool = False,
    ) -> str:
        """录入一只已有的持仓，或直接把持仓改成指定的股数和成本（不动现金）。"""
        if shares < 0:
            raise ValueError("股数不能为负数")
        existing = self.find(code)
        if existing is None and shares <= 0:
            raise ValueError("股数必须大于 0")
        kind = OPEN if existing is None else POS_SET
        flows = {"preserve_today_flows": True} if (preserve_today_flows and kind == POS_SET) else None
        entry = Entry(
            kind=kind,
            code=code,
            name=name or self.state.names.get(code, ""),
            price=cost,
            shares=shares,
            today_flag=today_flag,
            flows=flows,
            note=note,
        )
        self._mutate(lambda: self.ledger.add(entry).id)
        if existing is None:
            return f"已录入 {fmt_shares(shares)} 股，成本 {cost:g}"
        if shares <= 0:
            return "已删除这只持仓"
        return f"持仓已改为 {fmt_shares(shares)} 股，成本 {cost:g}"

    def remove_position(self, code: str, name: str = "") -> bool:
        if self.find(code) is None:
            return False
        self.set_position(code, 0.0, 0.0, name=name, note="删除持仓（不按卖出算）")
        return True

    # ================================================================ 修订流水

    def update_entry(self, entry_id: str, **fields: object) -> None:
        """修改一笔流水的时间、价格、数量、费用、金额或备注；改完自动重算。"""
        allowed = {"time", "price", "shares", "fee", "amount", "note", "name", "today_flag"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"不能修改这些字段：{', '.join(sorted(bad))}")
        if self.ledger.get(entry_id) is None:
            raise ValueError("找不到这笔流水")

        def change() -> str:
            e = self.ledger.get(entry_id)
            assert e is not None
            for k, v in fields.items():
                setattr(e, k, v)
            if e.flows and ({"price", "shares"} & set(fields)):
                e.flows = None  # 手动改过期初，旧版带来的当日流水不再适用
            return entry_id

        self._mutate(change)

    def delete_entry(self, entry_id: str) -> None:
        if self.ledger.get(entry_id) is None:
            raise ValueError("找不到这笔流水")

        def change() -> None:
            self.ledger.remove(entry_id)
            return None

        self._mutate(change)

    def last_entry(self) -> Optional[Entry]:
        return self.ledger.entries[-1] if self.ledger.entries else None

    def undo_last(self) -> Optional[Entry]:
        """撤销最近录入的一笔流水。"""
        e = self.last_entry()
        if e is not None:
            self.delete_entry(e.id)
        return e

    # ================================================================ 自选、简称、设置

    def set_alias(self, code: str, alias: str) -> None:
        alias = alias.strip()
        if alias:
            self.config.aliases[code] = alias
        else:
            self.config.aliases.pop(code, None)
        self.save_config()
        self.refresh()

    def add_watch(self, code: str) -> bool:
        if code in self.config.watchlist:
            return False
        self.config.watchlist.append(code)
        self.save_config()
        return True

    def remove_watch(self, code: str) -> None:
        if code in self.config.watchlist:
            self.config.watchlist.remove(code)
            self.save_config()

    def replace_config(self, cfg: AppConfig) -> None:
        cfg.holdings = []
        cfg.schema = 4
        self.config = cfg
        self.save_config()
        self.refresh()

    # ================================================================ 导出、备份、快照

    def export_ledger(self, dest: Path) -> int:
        return export_csv(self.ledger.entries, self.state, dest)

    def export_backup(self, dest: Path, *, include_secrets: bool = False) -> None:
        """把设置、账本、每日快照打包成一个 JSON 备份文件（默认剥离明文 cloud_token，防桌面备份泄漏）。"""
        self.save_config()
        self.ledger.save()
        self.daily.save()
        bundle: dict = {"app": "StockFloater", "version": 4}
        for key, path in (("portfolio", self.config_path), ("ledger", self.ledger.path), ("daily", self.daily.path)):
            bundle[key] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not include_secrets and isinstance(bundle.get("portfolio"), dict):
            settings_node = bundle["portfolio"].get("settings")
            if isinstance(settings_node, dict) and settings_node.get("cloud_token"):
                settings_node = dict(settings_node)
                settings_node["cloud_token"] = ""
                bundle["portfolio"] = dict(bundle["portfolio"], settings=settings_node)
        paths.write_text_atomic(Path(dest), json.dumps(bundle, ensure_ascii=False, indent=1))

    def import_backup(self, src: Path) -> str:
        """导入备份并原子替换当前数据（导入前先校验结构并生成带时间戳的自动备份）。"""
        from datetime import datetime

        try:
            raw = json.loads(Path(src).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"读不了这个文件：{exc}") from exc
        if not isinstance(raw, dict) or not ({"ledger", "portfolio"} <= set(raw) or "holdings" in raw or "settings" in raw):
            raise ValueError("这不是 StockFloater 的备份文件")

        if "ledger" in raw:
            port_obj = raw.get("portfolio") if raw.get("portfolio") is not None else {}
            led_obj = raw.get("ledger") if raw.get("ledger") is not None else {}
            day_obj = raw.get("daily") if raw.get("daily") is not None else {}
            if not (isinstance(port_obj, dict) and isinstance(led_obj, dict) and isinstance(day_obj, dict)):
                raise ValueError("备份文件内部结构损坏，已取消导入")
            if "entries" in led_obj and not isinstance(led_obj.get("entries"), list):
                raise ValueError("备份账本 entries 字段格式不正确，已取消导入")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        latest_bak = self.dir / "导入前自动备份.json"
        self.export_backup(latest_bak, include_secrets=False)
        stamped_bak = self.dir / f"导入前自动备份_{stamp}.json"
        if stamped_bak != latest_bak:
            paths.write_text_atomic(stamped_bak, latest_bak.read_text(encoding="utf-8"))
        if "ledger" in raw:
            paths.write_text_atomic(self.config_path, json.dumps(port_obj, ensure_ascii=False, indent=1), mode=0o600)
            paths.write_text_atomic(self.ledger.path, json.dumps(led_obj, ensure_ascii=False, indent=1))
            paths.write_text_atomic(self.daily.path, json.dumps(day_obj, ensure_ascii=False, indent=1))
            kind = "备份"
        else:  # 旧版的 portfolio.json：按迁移流程转成期初流水
            paths.write_text_atomic(self.config_path, json.dumps(raw, ensure_ascii=False, indent=1), mode=0o600)
            for path in (self.ledger.path, self.daily.path):
                if path.exists():
                    path.unlink()
            kind = "旧版备份"
        self.config = load_config(self.config_path)
        self.ledger = Ledger(self.ledger.path)
        self.daily = DailyBook(self.daily.path)
        self._migrate_legacy()
        self.refresh()
        return f"已导入{kind}：{len(self.holdings)} 只持仓，{len(self.ledger.entries)} 笔流水"

    def record_daily(self, view: AccountView, date: str) -> None:
        """记下今天的账户快照（盈亏日历用）。行情不全时不记，免得存进错误的数。"""
        if not view.complete:
            return
        self.daily.record(
            date,
            daily_pnl=view.daily_pnl,
            total_assets=view.total_assets,
            market_value=view.market_value,
            cash=view.cash,
            principal=view.principal,
        )
