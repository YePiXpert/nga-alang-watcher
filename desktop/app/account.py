"""账户视图：账本状态 + 实时行情 → 界面上要显示的全部数字。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional

from app.ledger import AccountState
from app.portfolio import PortfolioSummary, calculate_portfolio
from app.quote_service import Quote


@dataclass
class AccountView:
    summary: PortfolioSummary  # 各持仓的现价、当日盈亏、持仓盈亏
    ready: bool  # 本金和现金都设置过
    complete: bool  # 所有持仓都拿到了行情
    cash: Optional[float] = None
    principal: Optional[float] = None
    total_assets: Optional[float] = None  # 现金 + 持仓市值
    total_pnl: Optional[float] = None  # 累计盈亏 = 总资产 − 本金
    total_pnl_pct: Optional[float] = None
    daily_pnl: float = 0.0
    daily_pct: float = 0.0
    position_ratio: Optional[float] = None  # 仓位，0..1
    weights: Dict[str, float] = field(default_factory=dict)  # 每只持仓占比

    @property
    def market_value(self) -> float:
        return self.summary.total_market_value


def build_view(state: AccountState, quotes: Dict[str, Quote]) -> AccountView:
    # 今天买卖过、现在已清仓的股票：用昨收价结算当日盈亏
    closed = state.carry_today
    for c in state.closed_today:
        q = quotes.get(c.code)
        ref = q.prev_close if (q is not None and q.prev_close > 0) else c.ref_cost
        closed += c.sell_amount - ref * c.prev_shares - c.buy_amount

    summary = calculate_portfolio(state.holdings, quotes, today=state.today, closed_pnl=closed, closed_pnl_date=state.today)
    complete = summary.quoted_count == summary.total_count
    mv = summary.total_market_value
    view = AccountView(
        summary=summary,
        ready=state.ready,
        complete=complete,
        cash=state.cash if state.cash_known else None,
        principal=state.principal if state.principal_known else None,
        daily_pnl=summary.total_daily_pnl,
        daily_pct=summary.total_daily_pnl_pct,
    )
    if state.ready and complete:
        total = state.cash + mv
        view.total_assets = total
        view.total_pnl = total - state.principal
        view.total_pnl_pct = (view.total_pnl / state.principal * 100.0) if state.principal > 0 else None
        view.position_ratio = (mv / total) if total > 0 else None
        base = total - view.daily_pnl - state.net_deposit_today  # 昨天收盘时的总资产
        if base > 0:
            view.daily_pct = view.daily_pnl / base * 100.0
    denom = view.total_assets if (view.total_assets is not None and view.total_assets > 0) else mv
    view.weights = {p.holding.code: (p.market_value / denom if denom > 0 else 0.0) for p in summary.positions}
    return view
