"""桌面端 Store 账本与云端 SyncState 之间的无损双向同步桥（合并多条件预警，绝不硬编码覆盖云端止损）。"""

from __future__ import annotations

from typing import Any, Dict, Tuple

from core.sync_schema import canonical_digest, normalize_sync_state

from app.portfolio import PriceAlert
from app.store import Store


def _merge_local_alerts(alerts: list[PriceAlert]) -> list[dict[str, Any]]:
    """按股票代码合并桌面端可能拆分成多行的 PriceAlert（高价/低价/涨跌幅），防止同步丢条件。"""
    merged: dict[str, dict[str, Any]] = {}
    for a in alerts:
        hp = round(float(a.high_price), 4) if (a.high_price is not None and float(a.high_price) > 0) else None
        lp = round(float(a.low_price), 4) if (a.low_price is not None and float(a.low_price) > 0) else None
        pl = round(float(a.pct_limit), 2) if (a.pct_limit is not None and float(a.pct_limit) > 0) else None
        if hp is None and lp is None and pl is None:
            continue
        cur = merged.get(a.code)
        if cur is None:
            merged[a.code] = {
                "code": a.code,
                "enabled": bool(a.enabled),
                "high_price": hp,
                "low_price": lp,
                "pct_limit": pl,
            }
        else:
            cur["enabled"] = bool(cur["enabled"] or a.enabled)
            if hp is not None:
                cur["high_price"] = hp
            if lp is not None:
                cur["low_price"] = lp
            if pl is not None:
                cur["pct_limit"] = pl
    return list(merged.values())


def build_local_sync_state(store: Store, primary_symbol: str = "") -> dict[str, Any]:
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

    alerts = _merge_local_alerts(list(store.config.alerts))
    p_alert = next((a for a in alerts if a["code"] == primary and a.get("enabled", True)), None)

    saved_box_high = getattr(s, "cloud_box_high", None)
    saved_box_low = getattr(s, "cloud_box_low", None)
    saved_stop_loss = getattr(s, "cloud_stop_loss", None)

    box_high = p_alert["high_price"] if (p_alert and p_alert.get("high_price") is not None) else saved_box_high
    box_low = p_alert["low_price"] if (p_alert and p_alert.get("low_price") is not None) else saved_box_low

    return normalize_sync_state(
        {
            "revision": int(getattr(s, "cloud_state_revision", 0) or 0),
            "source": "desktop",
            "primary_symbol": primary,
            "cash_available": round(float(store.state.cash), 2) if store.state.cash_known else None,
            "cash_known": bool(store.state.cash_known),
            "holdings": holdings,
            "watchlist": list(store.config.watchlist),
            "box_low": box_low,
            "box_high": box_high,
            "stop_loss": saved_stop_loss,
            "alerts": alerts,
        }
    )


def holding_differences(store: Store, remote_raw: dict[str, Any]) -> list[str]:
    """本机与云端在持仓、现金上的差别，逐条写成给人看的话；一致时返回空列表。

    本机这边先换成上传时的样子再比（取整、负现金记 0 等），否则舍入会被当成差别。自选股和预警的差别不算。
    """
    local, remote = build_local_sync_state(store), normalize_sync_state(remote_raw)
    mine = {h["code"]: h for h in local["holdings"]}
    cloud = {h["code"]: h for h in remote["holdings"]}

    def side(h: Any) -> str:
        return f"{h['shares']} 股，成本 {h['cost_price']:.4f}" if h else "没有这只"

    out: list[str] = []
    for code in sorted(set(mine) | set(cloud)):
        a, b = mine.get(code), cloud.get(code)
        if a and b and a["shares"] == b["shares"] and abs(a["cost_price"] - b["cost_price"]) <= 0.0005:
            continue
        name = (a or b or {}).get("name") or code[-6:]
        out.append(f"{name}\n电脑：{side(a)}\n云端：{side(b)}")
    a_cash, b_cash = local["cash_available"], remote["cash_available"]
    if a_cash is not None and b_cash is not None and abs(a_cash - b_cash) > 0.01:
        out.append(f"现金\n电脑：{a_cash:,.2f}\n云端：{b_cash:,.2f}")
    return out


def apply_remote_sync_state(store: Store, remote_raw: dict[str, Any]) -> Tuple[bool, str]:
    """将云端 SyncState 无损同步回桌面 Store：仅在有真实差异时才写 POS_SET/CASH_SET。

    绝不清除历史流水；保留云端 primary_symbol/box/stop_loss 以消除幽灵 diff；一致时零写入返回 (False, "")。
    """
    remote = normalize_sync_state(remote_raw)
    s = store.config.settings
    primary = remote["primary_symbol"] or getattr(s, "cloud_primary_symbol", "sh588170")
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

    # 1) 新增或修改持仓（若股数未变仅成本对齐，保留当日做T买卖流水不被清零）
    for code, rh in remote_map.items():
        r_shares = float(rh["shares"])
        r_cost = float(rh["cost_price"])
        cur = local_map.get(code)
        if cur is None or abs(cur[0] - r_shares) > 1e-6 or abs(cur[1] - r_cost) > 0.0005:
            same_shares = cur is not None and abs(cur[0] - r_shares) <= 1e-6
            store.set_position(
                code,
                r_shares,
                r_cost,
                name=str(rh.get("name") or store.name_of(code)),
                note="云端同步对齐",
                preserve_today_flows=same_shares,
            )
            changes.append(str(rh.get("name") or code[-6:]))

    # 2) 云端已清仓/移除的持仓
    for code in list(local_map):
        if code not in remote_map:
            store.remove_position(code, name=store.name_of(code))
            changes.append(f"清仓{store.name_of(code)}")

    # 3) 仅在云端显式提供非 None 现金且差值 > 0.01 时对齐
    r_cash_raw = remote.get("cash_available")
    if r_cash_raw is not None:
        r_cash = float(r_cash_raw)
        if (not store.state.cash_known and r_cash > 0) or (
            store.state.cash_known and abs(float(store.state.cash) - r_cash) > 0.01
        ):
            store.set_account(cash=r_cash, note="云端同步对齐")
            changes.append("现金")

    # 4) 策略元数据（主标的/箱体/止损线）、自选股与预警对齐
    cfg_dirty = False
    if primary and getattr(s, "cloud_primary_symbol", "") != primary:
        s.cloud_primary_symbol = primary
        cfg_dirty = True
    for attr, key in (("cloud_box_low", "box_low"), ("cloud_box_high", "box_high"), ("cloud_stop_loss", "stop_loss")):
        rv = remote.get(key)
        if rv is not None and getattr(s, attr, None) != rv:
            setattr(s, attr, rv)
            cfg_dirty = True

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
