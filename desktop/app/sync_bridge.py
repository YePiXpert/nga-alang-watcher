"""桌面端 Store 账本与云端 SyncState 之间的无损双向同步桥。"""

from __future__ import annotations

from typing import Any, Dict, Tuple

from core.sync_schema import canonical_digest, normalize_sync_state

from app.portfolio import PriceAlert
from app.store import Store


def build_local_sync_state(store: Store, primary_symbol: str = "sh588170") -> dict[str, Any]:
    """从本地桌面 Store（ledger 重放状态 + config）构造规范 SyncState。"""
    s = store.config.settings
    primary = str(primary_symbol or getattr(s, "cloud_primary_symbol", "sh588170") or "sh588170").strip().lower()

    holdings = [
        {
            "code": h.code,
            "name": store.name_of(h.code),
            "shares": int(round(h.shares)) if abs(h.shares - round(h.shares)) < 1e-6 else round(h.shares, 2),
            "cost_price": round(float(h.cost), 4),
        }
        for h in store.holdings
        if h.shares > 1e-6
    ]

    alerts = [
        {
            "code": a.code,
            "enabled": bool(a.enabled),
            "high_price": round(float(a.high_price), 4) if a.high_price is not None else None,
            "low_price": round(float(a.low_price), 4) if a.low_price is not None else None,
            "pct_limit": round(float(a.pct_limit), 2) if a.pct_limit is not None else None,
        }
        for a in store.config.alerts
    ]

    p_alert = next((a for a in store.config.alerts if a.code == primary and a.enabled), None)
    box_high = round(float(p_alert.high_price), 4) if (p_alert and p_alert.high_price) else 0.831
    box_low = round(float(p_alert.low_price), 4) if (p_alert and p_alert.low_price) else 0.766

    return normalize_sync_state(
        {
            "revision": int(getattr(s, "cloud_state_revision", 0) or 0),
            "source": "desktop",
            "primary_symbol": primary,
            "cash_available": round(float(store.state.cash), 2) if store.state.cash_known else 0.0,
            "holdings": holdings,
            "watchlist": list(store.config.watchlist),
            "box_low": box_low,
            "box_high": box_high,
            "stop_loss": 0.753,
            "alerts": alerts,
        }
    )


def apply_remote_sync_state(store: Store, remote_raw: dict[str, Any]) -> Tuple[bool, str]:
    """将云端 SyncState 无损同步回桌面 Store：仅在有真实差异时才写 POS_SET/CASH_SET。

    绝不清除历史流水；若摘要完全一致则零写入返回 (False, "")。
    """
    remote = normalize_sync_state(remote_raw)
    primary = remote["primary_symbol"] or getattr(store.config.settings, "cloud_primary_symbol", "sh588170")
    local_now = build_local_sync_state(store, primary_symbol=primary)
    if canonical_digest(local_now) == canonical_digest(remote):
        return False, ""

    changes: list[str] = []

    local_map: Dict[str, tuple[float, float]] = {
        h.code: (float(h.shares), float(h.cost)) for h in store.holdings
    }
    remote_map: Dict[str, dict[str, Any]] = {
        h["code"]: h for h in remote["holdings"] if h.get("shares", 0) > 1e-6
    }

    # 1) 新增或修改持仓
    for code, rh in remote_map.items():
        r_shares = float(rh["shares"])
        r_cost = float(rh["cost_price"])
        cur = local_map.get(code)
        if cur is None or abs(cur[0] - r_shares) > 1e-6 or abs(cur[1] - r_cost) > 0.0005:
            store.set_position(
                code,
                r_shares,
                r_cost,
                name=str(rh.get("name") or store.name_of(code)),
                note="云端同步对齐",
            )
            changes.append(str(rh.get("name") or code[-6:]))

    # 2) 云端已清仓/移除的持仓（防止仅当云端明确持有其他仓位或明确清仓时误删 -> remote_map 为最终持仓集合）
    for code in list(local_map):
        if code not in remote_map:
            store.remove_position(code, name=store.name_of(code))
            changes.append(f"清仓{store.name_of(code)}")

    # 3) 现金差 > 0.01 且云端显式给出非负现金时对齐
    r_cash = float(remote.get("cash_available") or 0.0)
    if (not store.state.cash_known and r_cash > 0) or (
        store.state.cash_known and abs(float(store.state.cash) - r_cash) > 0.01
    ):
        store.set_account(cash=r_cash, note="云端同步对齐")
        changes.append("现金")

    # 4) 自选股与预警对齐
    cfg_dirty = False
    if list(remote.get("watchlist") or []) != list(store.config.watchlist):
        store.config.watchlist = list(remote.get("watchlist") or [])
        cfg_dirty = True

    new_alerts: list[PriceAlert] = []
    for a in remote.get("alerts") or []:
        new_alerts.append(
            PriceAlert(
                code=a["code"],
                enabled=bool(a.get("enabled", True)),
                high_price=a.get("high_price"),
                low_price=a.get("low_price"),
                pct_limit=a.get("pct_limit"),
            )
        )
    # 保证主标的参考线存在
    if primary and not any(x.code == primary for x in new_alerts):
        bh = float(remote.get("box_high") or 0) or None
        bl = float(remote.get("box_low") or 0) or None
        if bh or bl:
            new_alerts.append(PriceAlert(code=primary, enabled=True, high_price=bh, low_price=bl))

    old_alert_norm = [(x.code, x.enabled, x.high_price, x.low_price, x.pct_limit) for x in store.config.alerts]
    new_alert_norm = [(x.code, x.enabled, x.high_price, x.low_price, x.pct_limit) for x in new_alerts]
    if old_alert_norm != new_alert_norm:
        store.config.alerts = new_alerts
        cfg_dirty = True

    if cfg_dirty:
        store.save_config()

    msg = "、".join(changes[:3]) if changes else "自选/预警"
    return True, f"已从云端同步：{msg}"
