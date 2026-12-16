"""云端大脑与桌面悬浮窗之间的统一持仓/自选/预警双向同步契约（零 UI 依赖）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from core.market_data import normalize_code_loose

BEIJING_TZ = timezone(timedelta(hours=8))


@dataclass
class SyncHolding:
    code: str
    name: str = ""
    shares: float = 0.0
    cost_price: float = 0.0


@dataclass
class SyncAlert:
    code: str
    enabled: bool = True
    high_price: Optional[float] = None
    low_price: Optional[float] = None
    pct_limit: Optional[float] = None


@dataclass
class SyncState:
    revision: int = 0
    updated_at: str = ""
    source: str = ""
    primary_symbol: str = "sh588170"
    cash_available: float = 0.0
    holdings: list[dict[str, Any]] = field(default_factory=list)
    watchlist: list[str] = field(default_factory=list)
    box_low: float = 0.766
    box_high: float = 0.831
    stop_loss: float = 0.753
    alerts: list[dict[str, Any]] = field(default_factory=list)


def _opt_float(v: Any, digits: int = 4) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    if fv <= 0:
        return None
    return round(fv, digits)


def normalize_sync_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    """清洗并标准化同步状态结构，保证前后字段稳定可比较。"""
    src = raw if isinstance(raw, dict) else {}
    primary = normalize_code_loose(str(src.get("primary_symbol") or "sh588170")) or "sh588170"
    try:
        revision = max(0, int(src.get("revision") or 0))
    except (TypeError, ValueError):
        revision = 0
    try:
        cash = round(max(0.0, float(src.get("cash_available") or 0.0)), 2)
    except (TypeError, ValueError):
        cash = 0.0

    holdings_map: dict[str, dict[str, Any]] = {}
    for item in src.get("holdings") or []:
        if not isinstance(item, dict):
            continue
        code = normalize_code_loose(str(item.get("code") or ""))
        if not code:
            continue
        try:
            shares = float(item.get("shares") or 0.0)
            cost = float(item.get("cost_price") if item.get("cost_price") is not None else item.get("cost") or 0.0)
        except (TypeError, ValueError):
            continue
        if shares <= 1e-6:
            continue
        holdings_map[code] = {
            "code": code,
            "name": str(item.get("name") or "").strip() or code[-6:],
            "shares": int(round(shares)) if abs(shares - round(shares)) < 1e-6 else round(shares, 2),
            "cost_price": round(cost, 4),
        }
    holdings = sorted(holdings_map.values(), key=lambda x: (0 if x["code"] == primary else 1, x["code"]))

    watch_list: list[str] = []
    watch_seen: set[str] = set()
    for c in src.get("watchlist") or []:
        nc = normalize_code_loose(str(c or ""))
        if nc and nc not in watch_seen:
            watch_seen.add(nc)
            watch_list.append(nc)

    alerts_map: dict[str, dict[str, Any]] = {}
    for item in src.get("alerts") or []:
        if not isinstance(item, dict):
            continue
        code = normalize_code_loose(str(item.get("code") or ""))
        if not code:
            continue
        hp = _opt_float(item.get("high_price"))
        lp = _opt_float(item.get("low_price"))
        pl = _opt_float(item.get("pct_limit"), digits=2)
        if hp is None and lp is None and pl is None:
            continue
        alerts_map[code] = {
            "code": code,
            "enabled": bool(item.get("enabled", True)),
            "high_price": hp,
            "low_price": lp,
            "pct_limit": pl,
        }
    alerts = sorted(alerts_map.values(), key=lambda x: x["code"])

    def _f(key: str, default: float) -> float:
        try:
            return round(max(0.0, float(src.get(key) if src.get(key) is not None else default)), 4)
        except (TypeError, ValueError):
            return default

    return {
        "revision": revision,
        "updated_at": str(src.get("updated_at") or "").strip(),
        "source": str(src.get("source") or "").strip(),
        "primary_symbol": primary,
        "cash_available": cash,
        "holdings": holdings,
        "watchlist": watch_list,
        "box_low": _f("box_low", 0.766),
        "box_high": _f("box_high", 0.831),
        "stop_loss": _f("stop_loss", 0.753),
        "alerts": alerts,
    }


def canonical_digest(state: dict[str, Any] | None) -> str:
    """计算同步状态的内容摘要（忽略 revision/updated_at/source 与纯展示名，彻底防回环）。"""
    norm = normalize_sync_state(state)
    payload = {
        "primary_symbol": norm["primary_symbol"],
        "cash_available": norm["cash_available"],
        "holdings": [
            {"code": h["code"], "shares": h["shares"], "cost_price": h["cost_price"]}
            for h in sorted(norm["holdings"], key=lambda x: x["code"])
        ],
        "watchlist": norm["watchlist"],
        "box_low": norm["box_low"],
        "box_high": norm["box_high"],
        "stop_loss": norm["stop_loss"],
        "alerts": norm["alerts"],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def sentinel_cfg_to_sync_state(sentinel_cfg: dict[str, Any], sync_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 server sentinel 配置转换成规范 SyncState。"""
    s = sentinel_cfg if isinstance(sentinel_cfg, dict) else {}
    meta = sync_meta if isinstance(sync_meta, dict) else {}
    primary = normalize_code_loose(str(s.get("symbol") or "sh588170")) or "sh588170"

    holdings: list[dict[str, Any]] = []
    p_shares = float(s.get("position_shares") or 0)
    p_cost = float(s.get("cost_price") or 0)
    if p_shares > 1e-6:
        holdings.append(
            {
                "code": primary,
                "name": str(s.get("symbol_name") or primary[-6:]),
                "shares": int(round(p_shares)) if abs(p_shares - round(p_shares)) < 1e-6 else round(p_shares, 2),
                "cost_price": round(p_cost, 4),
            }
        )
    for eh in s.get("extra_holdings") or []:
        if not isinstance(eh, dict):
            continue
        ec = normalize_code_loose(str(eh.get("code") or ""))
        if not ec or ec == primary:
            continue
        es = float(eh.get("shares") or 0)
        if es > 1e-6:
            holdings.append(
                {
                    "code": ec,
                    "name": str(eh.get("name") or ec[-6:]),
                    "shares": int(round(es)) if abs(es - round(es)) < 1e-6 else round(es, 2),
                    "cost_price": round(float(eh.get("cost_price") or 0), 4),
                }
            )

    box_low = round(float(s.get("box_low") or 0.766), 4)
    box_high = round(float(s.get("box_high") or 0.831), 4)
    stop_loss = round(float(s.get("stop_loss") or 0.753), 4)

    alerts = list(s.get("alerts") or [])
    if not any(isinstance(a, dict) and normalize_code_loose(str(a.get("code") or "")) == primary for a in alerts):
        if box_high > 0 or box_low > 0:
            alerts.append(
                {
                    "code": primary,
                    "enabled": True,
                    "high_price": box_high if box_high > 0 else None,
                    "low_price": box_low if box_low > 0 else None,
                    "pct_limit": None,
                }
            )

    watchlist = list(s.get("watchlist") or [])
    return normalize_sync_state(
        {
            "revision": meta.get("revision", s.get("sync_revision", 0)),
            "updated_at": meta.get("updated_at", s.get("sync_updated_at", "")),
            "source": meta.get("source", s.get("sync_source", "")),
            "primary_symbol": primary,
            "cash_available": float(s.get("cash_available") or 0.0),
            "holdings": holdings,
            "watchlist": watchlist,
            "box_low": box_low,
            "box_high": box_high,
            "stop_loss": stop_loss,
            "alerts": alerts,
        }
    )


def apply_sync_state_to_sentinel_cfg(sentinel_cfg: dict[str, Any], raw_state: dict[str, Any]) -> dict[str, Any]:
    """将规范 SyncState 安全写回 sentinel 配置，保留所有云端策略字段不被覆盖。"""
    s = dict(sentinel_cfg or {})
    norm = normalize_sync_state(raw_state)
    primary = normalize_code_loose(str(s.get("symbol") or norm["primary_symbol"] or "sh588170")) or norm["primary_symbol"]

    primary_h = next((h for h in norm["holdings"] if h["code"] == primary), None)
    if primary_h is not None:
        s["position_shares"] = int(round(primary_h["shares"]))
        s["cost_price"] = round(float(primary_h["cost_price"]), 4)
        if primary_h.get("name") and not s.get("symbol_name"):
            s["symbol_name"] = primary_h["name"]
    else:
        s["position_shares"] = 0
        # 保留原成本仅供参考或置 0
        s["cost_price"] = 0.0

    extra: list[dict[str, Any]] = []
    for h in norm["holdings"]:
        if h["code"] == primary:
            continue
        extra.append(
            {
                "code": h["code"],
                "name": h.get("name") or h["code"][-6:],
                "shares": int(round(h["shares"])),
                "cost_price": round(float(h["cost_price"]), 4),
            }
        )
    s["extra_holdings"] = extra
    s["cash_available"] = norm["cash_available"]
    s["watchlist"] = norm["watchlist"]
    s["alerts"] = norm["alerts"]

    if norm["box_low"] > 0:
        s["box_low"] = norm["box_low"]
    if norm["box_high"] > 0:
        s["box_high"] = norm["box_high"]
    if norm["stop_loss"] > 0:
        s["stop_loss"] = norm["stop_loss"]

    # 若 alerts 明确含有主标的的高低价位，也同步反映到 box_high / box_low
    p_alert = next((a for a in norm["alerts"] if a["code"] == primary and a.get("enabled", True)), None)
    if p_alert is not None:
        if p_alert.get("high_price"):
            s["box_high"] = float(p_alert["high_price"])
        if p_alert.get("low_price"):
            s["box_low"] = float(p_alert["low_price"])

    return s
