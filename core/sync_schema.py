"""云端大脑与桌面悬浮窗之间的统一持仓/自选/预警双向同步契约（零 UI 依赖）。"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Optional

from core.market_data import normalize_code_loose


def _safe_float(v: Any, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return default
    return fv if math.isfinite(fv) else default


def _opt_pos_float(v: Any, digits: int = 4) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv) or fv <= 0:
        return None
    return round(fv, digits)


def _opt_nonneg_float(v: Any, digits: int = 4) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv) or fv < 0:
        return None
    return round(fv, digits)


def _norm_shares(val: float) -> int | float:
    if abs(val - round(val)) < 1e-6:
        return int(round(val))
    return round(val, 2)


def normalize_sync_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    """清洗并标准化同步状态结构，合并同代码多条件预警并支持可选字段无损透传。"""
    src = raw if isinstance(raw, dict) else {}
    primary = normalize_code_loose(str(src.get("primary_symbol") or "sh588170")) or "sh588170"
    try:
        revision = max(0, int(src.get("revision") or 0))
    except (TypeError, ValueError):
        revision = 0

    cash_raw = src.get("cash_available")
    cash_known = src.get("cash_known")
    if cash_raw is None and cash_known is False:
        cash: Optional[float] = None
    elif cash_raw is None and "cash_available" in src:
        cash = None
    else:
        cash = round(max(0.0, _safe_float(cash_raw, 0.0)), 2)

    holdings_map: dict[str, dict[str, Any]] = {}
    for item in src.get("holdings") or []:
        if not isinstance(item, dict):
            continue
        code = normalize_code_loose(str(item.get("code") or ""))
        if not code:
            continue
        shares = _safe_float(item.get("shares"), -1.0)
        raw_cost = item.get("cost_price") if item.get("cost_price") is not None else item.get("cost")
        cost = _safe_float(raw_cost, 0.0)
        if shares <= 1e-6:
            continue
        holdings_map[code] = {
            "code": code,
            "name": str(item.get("name") or "").strip() or code[-6:],
            "shares": _norm_shares(shares),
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

    # 合并同代码多条 PriceAlert（桌面 AlertDialog 可能拆分为高价/低价/涨跌幅 3 条），避免后条覆盖前条导致丢预警
    alerts_map: dict[str, dict[str, Any]] = {}
    for item in src.get("alerts") or []:
        if not isinstance(item, dict):
            continue
        code = normalize_code_loose(str(item.get("code") or ""))
        if not code:
            continue
        hp = _opt_pos_float(item.get("high_price"))
        lp = _opt_pos_float(item.get("low_price"))
        pl = _opt_pos_float(item.get("pct_limit"), digits=2)
        if hp is None and lp is None and pl is None:
            continue
        en = bool(item.get("enabled", True))
        existing = alerts_map.get(code)
        if existing is None:
            alerts_map[code] = {
                "code": code,
                "enabled": en,
                "high_price": hp,
                "low_price": lp,
                "pct_limit": pl,
            }
        else:
            existing["enabled"] = bool(existing["enabled"] or en)
            if hp is not None:
                existing["high_price"] = hp
            if lp is not None:
                existing["low_price"] = lp
            if pl is not None:
                existing["pct_limit"] = pl
    alerts = sorted(alerts_map.values(), key=lambda x: x["code"])

    # box_low / box_high / stop_loss 支持 None（表示客户端未拥有或未修改该策略字段，切勿强填 sh588170 魔法数）
    box_low = _opt_nonneg_float(src.get("box_low"), digits=4)
    box_high = _opt_nonneg_float(src.get("box_high"), digits=4)
    stop_loss = _opt_nonneg_float(src.get("stop_loss"), digits=4)

    return {
        "revision": revision,
        "updated_at": str(src.get("updated_at") or "").strip(),
        "source": str(src.get("source") or "").strip(),
        "primary_symbol": primary,
        "cash_available": cash,
        "holdings": holdings,
        "watchlist": watch_list,
        "box_low": box_low,
        "box_high": box_high,
        "stop_loss": stop_loss,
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
    """把 server sentinel 配置转换成规范 SyncState（严格区分 0.0 与缺失，禁止 falsy `or` 复活魔法数）。"""
    s = sentinel_cfg if isinstance(sentinel_cfg, dict) else {}
    meta = sync_meta if isinstance(sync_meta, dict) else {}
    primary = normalize_code_loose(str(s.get("symbol") or "sh588170")) or "sh588170"

    holdings: list[dict[str, Any]] = []
    p_shares = _safe_float(s.get("position_shares"), 0.0)
    p_cost = _safe_float(s.get("cost_price"), 0.0)
    if p_shares > 1e-6:
        holdings.append(
            {
                "code": primary,
                "name": str(s.get("symbol_name") or primary[-6:]),
                "shares": _norm_shares(p_shares),
                "cost_price": round(p_cost, 4),
            }
        )
    for eh in s.get("extra_holdings") or []:
        if not isinstance(eh, dict):
            continue
        ec = normalize_code_loose(str(eh.get("code") or ""))
        if not ec or ec == primary:
            continue
        es = _safe_float(eh.get("shares"), 0.0)
        if es > 1e-6:
            holdings.append(
                {
                    "code": ec,
                    "name": str(eh.get("name") or ec[-6:]),
                    "shares": _norm_shares(es),
                    "cost_price": round(_safe_float(eh.get("cost_price"), 0.0), 4),
                }
            )

    def _cfg_level(key: str, default: float) -> float:
        raw_v = s.get(key)
        if raw_v is None or raw_v == "":
            return default
        return round(max(0.0, _safe_float(raw_v, default)), 4)

    box_low = _cfg_level("box_low", 0.766)
    box_high = _cfg_level("box_high", 0.831)
    stop_loss = _cfg_level("stop_loss", 0.753)

    alerts = [dict(a) for a in (s.get("alerts") or []) if isinstance(a, dict)]
    if not any(normalize_code_loose(str(a.get("code") or "")) == primary for a in alerts):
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
            "cash_available": round(max(0.0, _safe_float(s.get("cash_available"), 0.0)), 2),
            "holdings": holdings,
            "watchlist": watchlist,
            "box_low": box_low,
            "box_high": box_high,
            "stop_loss": stop_loss,
            "alerts": alerts,
        }
    )


def apply_sync_state_to_sentinel_cfg(sentinel_cfg: dict[str, Any], raw_state: dict[str, Any]) -> dict[str, Any]:
    """将规范 SyncState 安全写回 sentinel 配置，保留所有云端策略字段与未提供字段不被覆盖。"""
    s = dict(sentinel_cfg or {})
    src = raw_state if isinstance(raw_state, dict) else {}
    norm = normalize_sync_state(src)

    raw_primary = normalize_code_loose(str(src.get("primary_symbol") or ""))
    existing_primary = normalize_code_loose(str(s.get("symbol") or ""))
    primary = raw_primary or existing_primary or norm["primary_symbol"] or "sh588170"
    if raw_primary and not existing_primary:
        s["symbol"] = raw_primary
    elif existing_primary:
        # 以服务端主标的为主，防止桌面端旧默认值覆盖服务端切换后的主标的
        primary = existing_primary

    primary_h = next((h for h in norm["holdings"] if h["code"] == primary), None)
    if primary_h is not None:
        s["position_shares"] = _norm_shares(float(primary_h["shares"]))
        s["cost_price"] = round(float(primary_h["cost_price"]), 4)
        if primary_h.get("name") and not s.get("symbol_name"):
            s["symbol_name"] = primary_h["name"]
    else:
        s["position_shares"] = 0
        s["cost_price"] = 0.0

    extra: list[dict[str, Any]] = []
    for h in norm["holdings"]:
        if h["code"] == primary:
            continue
        extra.append(
            {
                "code": h["code"],
                "name": h.get("name") or h["code"][-6:],
                "shares": _norm_shares(float(h["shares"])),
                "cost_price": round(float(h["cost_price"]), 4),
            }
        )
    s["extra_holdings"] = extra
    if norm["cash_available"] is not None:
        s["cash_available"] = norm["cash_available"]
    s["watchlist"] = norm["watchlist"]
    s["alerts"] = norm["alerts"]

    # 仅在显式提供（非 None）时更新箱体与止损线，绝不用桌面端硬编码值覆盖云端止损
    if norm["box_low"] is not None:
        s["box_low"] = norm["box_low"]
    if norm["box_high"] is not None:
        s["box_high"] = norm["box_high"]
    if norm["stop_loss"] is not None:
        s["stop_loss"] = norm["stop_loss"]

    # 仅当 box_high / box_low 未显式提供时，才从主标的预警回填，避免旧预警覆盖用户刚改的箱体上下沿
    p_alert = next((a for a in norm["alerts"] if a["code"] == primary and a.get("enabled", True)), None)
    if p_alert is not None:
        if norm["box_high"] is None and p_alert.get("high_price"):
            s["box_high"] = float(p_alert["high_price"])
        if norm["box_low"] is None and p_alert.get("low_price"):
            s["box_low"] = float(p_alert["low_price"])

    return s
