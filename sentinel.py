from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
import json
import logging
import math
from pathlib import Path
import time
from typing import Any, Callable
from urllib import request as urllib_request

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def default_sentinel_config() -> dict[str, Any]:
    """返回盘面策略哨兵默认配置（围绕 588170 箱体/均线/BOLL + 3700 三日 + 大光风向标）。"""
    return {
        "enabled": True,
        "poll_interval_sec": 60,
        "symbol": "sh588170",
        "symbol_name": "科创半导体ETF",
        "position_shares": 105100,
        "cost_price": 0.8015,
        "cash_available": 22256.70,
        "box_low": 0.766,
        "box_high": 0.831,
        "stop_loss": 0.753,
        "index_code": "sh000001",
        "b_confirm_level": 3700.0,
        "index_support": 3600.0,
        "gauge_code": "sz300308",
        "gauge_name": "中际旭创",
        "gauge_shrink_yi": 135.0,
        "gauge_pullback_pct": 3.0,
        "weight_codes": ["sh688012", "sz002371", "sh688019"],
        "surge_pct_5m": 1.5,
        "enable_volume_fade": True,
        "push_alerts": True,
    }


def elapsed_trading_minutes(now_bj: datetime) -> int:
    """精确计算 A 股当日已开盘交易分钟数（0..240）。"""
    if now_bj.weekday() >= 5:
        return 0
    m = now_bj.hour * 60 + now_bj.minute
    if m < 9 * 60 + 30:
        return 0
    if m <= 11 * 60 + 30:
        return m - (9 * 60 + 30)
    if m < 13 * 60:
        return 120
    if m <= 15 * 60:
        return 120 + (m - 13 * 60)
    return 240


def estimate_full_day_amount(amount_yi: float, now_bj: datetime) -> float:
    """按已交易分钟数线性推算全天预估成交额（亿元）。"""
    if amount_yi <= 0:
        return 0.0
    elapsed = elapsed_trading_minutes(now_bj)
    if elapsed <= 0:
        return round(amount_yi, 2)
    if elapsed >= 240:
        return round(amount_yi, 2)
    eff_min = max(5, elapsed)
    return round(amount_yi * (240.0 / eff_min), 2)


def is_sentinel_alert_window(now_bj: datetime) -> bool:
    """仅在交易日连续竞价阶段（09:32-11:30 / 13:00-14:58）触发盘中预警。"""
    if now_bj.weekday() >= 5:
        return False
    t = now_bj.time()
    return (dt_time(9, 32) <= t <= dt_time(11, 30)) or (dt_time(13, 0) <= t <= dt_time(14, 58))


def fetch_quotes(codes: list[str], timeout: float = 5.0) -> dict[str, dict[str, Any]]:
    """批量拉取腾讯实时行情快照，key 为传入的带市场前缀代码（如 sh588170）。"""
    clean = [str(c).strip().lower() for c in codes if str(c).strip()]
    if not clean:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(clean)
    req = urllib_request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://gu.qq.com/",
        },
        method="GET",
    )
    with urllib_request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("gbk", errors="replace")

    out: dict[str, dict[str, Any]] = {}
    for line in raw.strip().splitlines():
        if "~" not in line:
            continue
        left, _, payload = line.partition("=")
        full_code = left.replace("v_", "").strip().lower()
        parts = payload.strip().strip('";').split("~")
        if len(parts) <= 38:
            continue
        try:
            price = float(parts[3] or 0)
            prev_close = float(parts[4] or 0)
            open_p = float(parts[5] or 0)
            chg_pct = float(parts[32] or 0)
            high = float(parts[33] or 0)
            low = float(parts[34] or 0)
            amount_yi = round(float(parts[37] or 0) / 10000.0, 2)
            turnover = float(parts[38] or 0)
        except (TypeError, ValueError):
            continue
        key = full_code or str(parts[2]).strip().lower()
        out[key] = {
            "code": key,
            "short_code": str(parts[2]).strip(),
            "name": str(parts[1]).strip(),
            "price": price,
            "prev_close": prev_close,
            "open": open_p,
            "chg_pct": round(chg_pct, 2),
            "high": high,
            "low": low,
            "amount_yi": amount_yi,
            "turnover": round(turnover, 2),
            "time": str(parts[30]).strip(),
        }
    return out


def fetch_daily_kline(code: str, count: int = 80, timeout: float = 6.0) -> list[list[Any]]:
    """拉取腾讯前复权日 K 数据，返回 [[date, open, close, high, low, vol], ...]。"""
    norm = str(code).strip().lower()
    if not norm:
        return []
    n = max(25, min(200, int(count)))
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={norm},day,,,{n},qfq"
    req = urllib_request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://gu.qq.com/",
        },
        method="GET",
    )
    with urllib_request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    node = (data.get("data") or {}).get(norm) or {}
    rows = node.get("qfqday") or node.get("day") or []
    return rows if isinstance(rows, list) else []


def _merged_closes(
    rows: list[list[Any]],
    live_price: float | None = None,
    today_str: str = "",
) -> list[tuple[str, float]]:
    closes: list[tuple[str, float]] = []
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 3:
            continue
        try:
            closes.append((str(r[0]).strip(), float(r[2])))
        except (TypeError, ValueError):
            continue

    if live_price is not None and live_price > 0:
        d_str = today_str.strip() or datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
        if closes and closes[-1][0] == d_str:
            closes[-1] = (d_str, float(live_price))
        else:
            closes.append((d_str, float(live_price)))
    return closes


def compute_technicals(
    rows: list[list[Any]],
    live_price: float | None = None,
    today_str: str = "",
) -> dict[str, Any]:
    """零依赖计算 MA5/10/13/20/34/60 与 BOLL(20, 2) 轨道位置。"""
    closes = [c for _, c in _merged_closes(rows, live_price=live_price, today_str=today_str)]
    res: dict[str, Any] = {
        "count": len(closes),
        "ma5": 0.0,
        "ma10": 0.0,
        "ma13": 0.0,
        "ma20": 0.0,
        "ma34": 0.0,
        "ma60": 0.0,
        "boll_upper": 0.0,
        "boll_mid": 0.0,
        "boll_lower": 0.0,
        "boll_pos_pct": None,
    }
    if not closes:
        return res

    for n in (5, 10, 13, 20, 34, 60):
        if len(closes) >= n:
            res[f"ma{n}"] = round(sum(closes[-n:]) / n, 4)

    if len(closes) >= 20:
        w = closes[-20:]
        mid = sum(w) / 20.0
        var = sum((x - mid) ** 2 for x in w) / 20.0
        std = math.sqrt(var)
        upper = mid + 2.0 * std
        lower = mid - 2.0 * std
        cur = closes[-1]
        pos_pct = ((cur - lower) / (upper - lower) * 100.0) if upper > lower else 50.0
        res["boll_mid"] = round(mid, 4)
        res["boll_upper"] = round(upper, 4)
        res["boll_lower"] = round(lower, 4)
        res["boll_pos_pct"] = round(pos_pct, 1)

    return res


def count_consecutive_above(
    rows: list[list[Any]],
    level: float,
    live_price: float | None = None,
    today_str: str = "",
    include_today_close: bool = False,
) -> int:
    """统计连续收盘价 >= level 的交易日天数（用于上证 3700 三日确认计数）。"""
    d_str = today_str.strip() or datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    series = _merged_closes(rows, live_price=(live_price if include_today_close else None), today_str=d_str)
    if not include_today_close:
        series = [(d, c) for d, c in series if d != d_str]
    cnt = 0
    for _, c in reversed(series):
        if c >= level:
            cnt += 1
        else:
            break
    return cnt


def evaluate_sentinel_signals(
    s_cfg: dict[str, Any],
    snapshot: dict[str, Any],
    sentinel_state: dict[str, Any],
    now_bj: datetime,
) -> list[dict[str, Any]]:
    """按交易规则评估当前盘面快照，返回需要推送的去重信号列表。"""
    if not is_sentinel_alert_window(now_bj):
        return []

    today_str = now_bj.strftime("%Y-%m-%d")
    if sentinel_state.get("alerts_date") != today_str:
        sentinel_state["alerts_date"] = today_str
        sentinel_state["sent_keys"] = {}

    sent_keys = sentinel_state.setdefault("sent_keys", {})
    if not isinstance(sent_keys, dict):
        sent_keys = {}
        sentinel_state["sent_keys"] = sent_keys

    cur_ts = now_bj.timestamp()
    sym = snapshot.get("symbol") or {}
    tech = snapshot.get("technicals") or {}
    idx = snapshot.get("index") or {}
    gauge = snapshot.get("gauge") or {}

    sym_name = str(sym.get("name") or s_cfg.get("symbol_name") or s_cfg.get("symbol") or "588170")
    price = float(sym.get("price") or 0)
    chg_pct = float(sym.get("chg_pct") or 0)
    low = float(sym.get("low") or 0)
    high = float(sym.get("high") or 0)
    est_amt = float(sym.get("est_amount_yi") or 0)
    pct_5m = sym.get("pct_5m")
    rate_ratio = sym.get("rate_ratio_10m")

    box_low = float(s_cfg.get("box_low", 0.766) or 0)
    box_high = float(s_cfg.get("box_high", 0.831) or 0)
    stop_loss = float(s_cfg.get("stop_loss", 0.753) or 0)
    ma13 = float(tech.get("ma13") or 0)
    ma60 = float(tech.get("ma60") or 0)
    boll_lower = float(tech.get("boll_lower") or 0)
    boll_upper = float(tech.get("boll_upper") or 0)

    elapsed = elapsed_trading_minutes(now_bj)
    signals: list[dict[str, Any]] = []

    def _can_fire(key: str, cooldown_sec: int = 0) -> bool:
        prev = sent_keys.get(key)
        if prev is None:
            return True
        if cooldown_sec <= 0:
            return False
        try:
            return (cur_ts - float(prev)) >= cooldown_sec
        except (TypeError, ValueError):
            return True

    def _emit(key: str, title: str, body: str, level: str = "") -> None:
        sent_keys[key] = cur_ts
        signals.append({
            "key": key,
            "title": title,
            "body": body,
            "level": level,
            "time": now_bj.strftime("%H:%M:%S"),
        })

    if price > 0:
        # 1) 破位红线预警（优先级高于低吸）
        stop_hit = stop_loss > 0 and price <= stop_loss and chg_pct <= -0.8
        if stop_hit and _can_fire("stop_loss_breach"):
            _emit(
                "stop_loss_breach",
                f"[风控红线] {sym_name} 触及止损观察位 {price:.3f} ({chg_pct:+.2f}%)",
                (
                    f"现价 {price:.3f} 已跌破预设止损防线 {stop_loss:.3f}。\n"
                    f"若伴随放量有效跌穿且无快速拉回，按预案控制仓位、切勿硬扛满仓。\n"
                    f"日低 {low:.3f} | 预估成交 {est_amt:.1f} 亿"
                ),
                level="timeSensitive",
            )

        # 2) 低吸 / 黄金坑区域（仅在未触发止损且非直线自由落体时提醒）
        if not stop_hit and (stop_loss <= 0 or price > stop_loss):
            buy_reasons: list[str] = []
            if box_low > 0 and price <= box_low * 1.004:
                buy_reasons.append(f"箱体下沿 {box_low:.3f}")
            if boll_lower > 0 and price <= boll_lower * 1.005:
                buy_reasons.append(f"BOLL下轨 {boll_lower:.3f}")
            if ma13 > 0 and price <= ma13 * 1.003:
                buy_reasons.append(f"MA13 {ma13:.3f}")
            if ma60 > 0 and price <= ma60 * 1.002 and chg_pct <= -1.5:
                buy_reasons.append(f"MA60 {ma60:.3f}")
            not_crashing = pct_5m is None or float(pct_5m) > -1.2
            if buy_reasons and not_crashing and _can_fire("low_buy_zone"):
                _emit(
                    "low_buy_zone",
                    f"[低吸区] {sym_name} 回踩 {' / '.join(buy_reasons[:2])} ({price:.3f})",
                    (
                        f"当前 {price:.3f} ({chg_pct:+.2f}%)，命中支撑：{'、'.join(buy_reasons)}。\n"
                        f"若分时出现缩量企稳且未破 {stop_loss:.3f}，可观察分批动用机动现金低吸。\n"
                        f"日内高低 {low:.3f}~{high:.3f} | 预估成交 {est_amt:.1f} 亿"
                    ),
                )

        # 3) 高抛 / 箱体上沿做 T 提醒
        sell_reasons: list[str] = []
        if box_high > 0 and price >= box_high * 0.996:
            sell_reasons.append(f"箱体上沿 {box_high:.3f}")
        if boll_upper > 0 and price >= boll_upper * 0.996:
            sell_reasons.append(f"BOLL上轨 {boll_upper:.3f}")
        if sell_reasons and _can_fire("high_sell_zone"):
            _emit(
                "high_sell_zone",
                f"[高抛区] {sym_name} 触及 {' / '.join(sell_reasons)} ({price:.3f})",
                (
                    f"当前 {price:.3f} ({chg_pct:+.2f}%)，进入上方压力带：{'、'.join(sell_reasons)}。\n"
                    f"在上证未确认站稳 {s_cfg.get('b_confirm_level', 3700)} 三天前，冲高滞涨可考虑把机动仓做正 T 减回底仓。"
                ),
            )

        # 4) 急跌后盘中“放转缩”信号
        if (
            bool(s_cfg.get("enable_volume_fade", True))
            and elapsed >= 45
            and chg_pct <= -2.0
            and rate_ratio is not None
            and 0 < float(rate_ratio) <= 0.35
            and low > 0
            and price >= low * 1.001
            and _can_fire("volume_fade")
        ):
            _emit(
                "volume_fade",
                f"[放转缩] {sym_name} 急跌后量能骤缩至均速 {float(rate_ratio) * 100:.0f}%",
                (
                    f"当前 {price:.3f} ({chg_pct:+.2f}%) 稳在日低 {low:.3f} 上方，近10分钟成交速率显著衰竭。\n"
                    f"抛压已进入缩量磨盘阶段，可结合均线位置观察止跌，勿在地板情绪化割肉。"
                ),
            )

        # 5) 5 分钟急拉 / 急杀突变（45 分钟冷却）
        surge_th = float(s_cfg.get("surge_pct_5m", 1.5) or 0)
        if surge_th > 0 and pct_5m is not None and abs(float(pct_5m)) >= surge_th and _can_fire("surge_5m", cooldown_sec=2700):
            direction = "急拉" if float(pct_5m) > 0 else "急杀"
            _emit(
                "surge_5m",
                f"[异动·5分钟{direction}] {sym_name} {float(pct_5m):+.2f}% → {price:.3f}",
                (
                    f"5分钟内快速{direction} {float(pct_5m):+.2f}%，当前 {price:.3f} (日内 {chg_pct:+.2f}%)。\n"
                    f"急拉冲压力带防爆头，急杀近支撑位先看量能再决定是否低吸。"
                ),
                level="timeSensitive",
            )

    # 6) 上证 3700 突破 & 3600 防线
    idx_price = float(idx.get("price") or 0)
    idx_chg = float(idx.get("chg_pct") or 0)
    b_level = float(s_cfg.get("b_confirm_level", 3700.0) or 3700.0)
    idx_support = float(s_cfg.get("index_support", 3600.0) or 3600.0)
    consec_days = int(idx.get("consec_above_days") or 0)
    if idx_price > 0:
        if b_level > 0 and idx_price >= b_level and _can_fire("index_3700_break"):
            _emit(
                "index_3700_break",
                f"[B反风向标] 上证站上 {b_level:.0f} ({idx_price:.2f}, 站稳 {consec_days}/3 天)",
                f"上证已摸上/站上 {b_level:.0f}（当前 {idx_price:.2f}, {idx_chg:+.2f}%），此前已连续收盘站稳 {consec_days} 天，重点看收盘能否保住。",
            )
        if idx_support > 0 and idx_price < idx_support and _can_fire("index_3600_breach"):
            _emit(
                "index_3600_breach",
                f"[指数预警] 上证跌破 {idx_support:.0f} ({idx_price:.2f}, {idx_chg:+.2f}%)",
                f"大盘跌破 {idx_support:.0f} 心理防线，注意控制满仓风险，看科技链是否联动补跌。",
                level="timeSensitive" if idx_chg <= -1.2 else "",
            )

    # 7) 海外链风向标（如中际旭创）：拉高后回落陷阱 + 自然缩量观察
    g_name = str(gauge.get("name") or s_cfg.get("gauge_name") or "中际旭创")
    g_price = float(gauge.get("price") or 0)
    g_prev = float(gauge.get("prev_close") or 0)
    g_high = float(gauge.get("high") or 0)
    g_chg = float(gauge.get("chg_pct") or 0)
    g_est = float(gauge.get("est_amount_yi") or 0)
    pb_th = float(s_cfg.get("gauge_pullback_pct", 3.0) or 0)
    shrink_th = float(s_cfg.get("gauge_shrink_yi", 135.0) or 0)
    if g_price > 0 and g_high > 0:
        dd_from_high = (g_high - g_price) / g_high * 100.0
        if (
            pb_th > 0
            and g_prev > 0
            and g_high >= g_prev * 0.985
            and dd_from_high >= pb_th
            and _can_fire("gauge_pullback")
        ):
            _emit(
                "gauge_pullback",
                f"[风向标警示] {g_name} 冲高回落 {dd_from_high:.2f}%（现 {g_chg:+.2f}%）",
                (
                    f"{g_name} 日高 {g_high:.2f} 回落至 {g_price:.2f}（回撤 {dd_from_high:.2f}%），"
                    f"当前成交/预估 {gauge.get('amount_yi', 0):.1f}/{g_est:.1f} 亿。\n"
                    f"防范海外链“幻境”冲高回落拖累科技情绪、压出半导体低吸坑。"
                ),
            )
        if (
            shrink_th > 0
            and elapsed >= 60
            and 0 < g_est <= shrink_th
            and g_chg >= -2.5
            and _can_fire("gauge_shrink")
        ):
            _emit(
                "gauge_shrink",
                f"[风向标缩量] {g_name} 预估全天 {g_est:.1f} 亿 ≤ {shrink_th:.0f} 亿",
                f"{g_name} 现价 {g_price:.2f} ({g_chg:+.2f}%)，预估全天量能缩至 {g_est:.1f} 亿，进入自然缩量观察窗口。",
            )

    return signals


def load_sentinel_snapshot(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sentinel_snapshot(path: Path, snapshot: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt >= 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def format_sentinel_context_for_ai(snapshot: dict[str, Any]) -> str:
    """把盘面哨兵快照压缩成紧凑 4 行上下文，注入 AI 融合参谋 Prompt。"""
    if not snapshot or not isinstance(snapshot, dict):
        return ""
    sym = snapshot.get("symbol") or {}
    tech = snapshot.get("technicals") or {}
    pos = snapshot.get("position") or {}
    idx = snapshot.get("index") or {}
    gauge = snapshot.get("gauge") or {}
    weights = snapshot.get("weights") or []
    s_cfg = snapshot.get("targets") or {}

    if not sym.get("price"):
        return ""

    lines: list[str] = []
    boll_pos = f"{tech['boll_pos_pct']}%" if tech.get("boll_pos_pct") is not None else "--"
    lines.append(
        f"主标的 {sym.get('name', '588170')}：{sym.get('price')} ({sym.get('chg_pct', 0):+.2f}%)，"
        f"日内 {sym.get('low')}~{sym.get('high')}，已成交/预估全天 {sym.get('amount_yi')}/{sym.get('est_amount_yi')}亿"
    )
    lines.append(
        f"技术与箱体：箱体 {s_cfg.get('box_low', 0.766)}~{s_cfg.get('box_high', 0.831)}（止损 {s_cfg.get('stop_loss', 0.753)}）| "
        f"BOLL {tech.get('boll_lower', 0)}/{tech.get('boll_mid', 0)}/{tech.get('boll_upper', 0)}（位 {boll_pos}）| "
        f"MA13={tech.get('ma13', 0)} MA60={tech.get('ma60', 0)}"
    )
    if pos.get("shares", 0) > 0:
        lines.append(
            f"个人持仓：{int(pos['shares'])}份，摊薄成本 {pos.get('cost_price', 0):.4f}，"
            f"当前浮盈 {pos.get('pnl', 0):+.2f}元，可用现金 {pos.get('cash', 0):.2f}元（仓位 {pos.get('pos_pct', 0):.1f}%）"
        )
    w_str = " ".join(f"{w.get('name', w.get('code'))}{w.get('chg_pct', 0):+.2f}%" for w in weights[:3])
    lines.append(
        f"风向标：上证 {idx.get('price', '--')} ({idx.get('chg_pct', 0):+.2f}%，"
        f"≥{s_cfg.get('b_confirm_level', 3700):.0f}连续{idx.get('consec_above_days', 0)}/3天) | "
        f"{gauge.get('name', '中际旭创')} {gauge.get('price', '--')}({gauge.get('chg_pct', 0):+.2f}% 预估{gauge.get('est_amount_yi', 0)}亿) | "
        f"权重 {w_str}"
    )
    return "\n".join(lines)


def _update_intraday_samples(
    s_state: dict[str, Any],
    price: float,
    amount_yi: float,
    elapsed: int,
    now_ts: float,
    today_str: str,
) -> tuple[float | None, float | None]:
    """记录盘中分时采样，返回 (5分钟涨跌幅%, 近10分钟成交速率 / 全天均速)。"""
    if s_state.get("samples_date") != today_str:
        s_state["samples_date"] = today_str
        s_state["samples"] = []
    samples = s_state.setdefault("samples", [])
    if not isinstance(samples, list):
        samples = []
        s_state["samples"] = samples

    if price > 0:
        if not samples or (now_ts - float(samples[-1][0])) >= 45:
            samples.append([round(now_ts, 1), float(price), float(amount_yi), int(elapsed)])
            if len(samples) > 45:
                del samples[:-45]

    pct_5m: float | None = None
    for ts_s, p_s, _, _ in samples:
        age = now_ts - float(ts_s)
        if 180 <= age <= 420 and float(p_s) > 0:
            pct_5m = round((price - float(p_s)) / float(p_s) * 100.0, 2)
            break

    rate_ratio_10m: float | None = None
    if elapsed >= 20 and amount_yi > 0:
        avg_rate = amount_yi / max(1, elapsed)
        for ts_s, _, amt_s, el_s in samples:
            age = now_ts - float(ts_s)
            d_el = elapsed - int(el_s)
            if 300 <= age <= 900 and d_el >= 5:
                recent_rate = max(0.0, amount_yi - float(amt_s)) / d_el
                if avg_rate > 0:
                    rate_ratio_10m = round(recent_rate / avg_rate, 3)
                break

    return pct_5m, rate_ratio_10m


def check_sentinel_once(
    cfg: dict[str, Any],
    state: dict[str, Any],
    snapshot_path: Path,
    logger: logging.Logger,
    now_ts: float | None = None,
    force: bool = False,
    notify_fn: Callable[..., list[str]] | None = None,
) -> dict[str, Any]:
    """执行一次盘面策略哨兵扫描：拉行情 + 算均线/BOLL + 评信号 + 落盘快照。"""
    s_cfg = dict(default_sentinel_config())
    s_cfg.update(cfg.get("sentinel") or {})

    existing = load_sentinel_snapshot(snapshot_path)
    if not force and not s_cfg.get("enabled", True):
        return existing

    cur_ts = time.time() if now_ts is None else now_ts
    now_bj = datetime.fromtimestamp(cur_ts, tz=BEIJING_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")

    s_state = state.setdefault("sentinel", {})
    if not isinstance(s_state, dict):
        s_state = {}
        state["sentinel"] = s_state

    is_trading = now_bj.weekday() < 5 and (
        dt_time(9, 25) <= now_bj.time() <= dt_time(11, 35)
        or dt_time(12, 55) <= now_bj.time() <= dt_time(15, 5)
    )
    poll_int = max(20, int(s_cfg.get("poll_interval_sec", 60) or 60))
    eff_int = poll_int if is_trading else 1800

    last_poll = float(s_state.get("last_poll_ts", 0.0) or 0.0)
    if not force and last_poll > 0 and (cur_ts - last_poll) < eff_int and existing:
        return existing

    sym_code = str(s_cfg.get("symbol", "sh588170")).strip().lower()
    idx_code = str(s_cfg.get("index_code", "sh000001")).strip().lower()
    gauge_code = str(s_cfg.get("gauge_code", "sz300308")).strip().lower()
    weight_codes = [str(c).strip().lower() for c in (s_cfg.get("weight_codes") or []) if str(c).strip()]
    all_codes = []
    for c in [sym_code, idx_code, "sh000688", gauge_code] + weight_codes:
        if c and c not in all_codes:
            all_codes.append(c)

    quotes = fetch_quotes(all_codes, timeout=5.0)
    if not quotes or sym_code not in quotes:
        logger.warning("盘面哨兵拉取实时行情失败或缺少主标的 %s。", sym_code)
        return existing

    s_state["last_poll_ts"] = cur_ts

    # 日 K 缓存：每 30 分钟刷新一次，避免高频调用日 K 接口
    kline_cache = s_state.setdefault("kline_cache", {})
    if not isinstance(kline_cache, dict):
        kline_cache = {}
        s_state["kline_cache"] = kline_cache

    last_k_ts = float(kline_cache.get("fetched_ts", 0.0) or 0.0)
    sym_rows = kline_cache.get("sym_rows") or []
    idx_rows = kline_cache.get("idx_rows") or []
    if force or not sym_rows or not idx_rows or (cur_ts - last_k_ts) >= 1800:
        try:
            sym_rows = fetch_daily_kline(sym_code, count=80, timeout=6.0)
            idx_rows = fetch_daily_kline(idx_code, count=80, timeout=6.0)
            kline_cache["sym_rows"] = sym_rows
            kline_cache["idx_rows"] = idx_rows
            kline_cache["fetched_ts"] = cur_ts
        except Exception as k_exc:
            logger.warning("盘面哨兵拉取日K失败（继续使用缓存）：%s", k_exc)

    sym_q = dict(quotes[sym_code])
    elapsed = elapsed_trading_minutes(now_bj)
    sym_q["est_amount_yi"] = estimate_full_day_amount(float(sym_q.get("amount_yi") or 0), now_bj)
    pct_5m, rate_ratio = _update_intraday_samples(
        s_state,
        price=float(sym_q.get("price") or 0),
        amount_yi=float(sym_q.get("amount_yi") or 0),
        elapsed=elapsed,
        now_ts=cur_ts,
        today_str=today_str,
    )
    sym_q["pct_5m"] = pct_5m
    sym_q["rate_ratio_10m"] = rate_ratio

    live_p = float(sym_q.get("price") or 0)
    technicals = compute_technicals(sym_rows, live_price=live_p, today_str=today_str)

    idx_q = dict(quotes.get(idx_code) or {})
    idx_live = float(idx_q.get("price") or 0)
    b_level = float(s_cfg.get("b_confirm_level", 3700.0) or 3700.0)
    include_today = now_bj.time() >= dt_time(14, 55)
    idx_q["consec_above_days"] = count_consecutive_above(
        idx_rows,
        level=b_level,
        live_price=idx_live,
        today_str=today_str,
        include_today_close=include_today,
    )

    kc50_q = dict(quotes.get("sh000688") or {})
    gauge_q = dict(quotes.get(gauge_code) or {})
    if gauge_q:
        gauge_q["est_amount_yi"] = estimate_full_day_amount(float(gauge_q.get("amount_yi") or 0), now_bj)
        gh = float(gauge_q.get("high") or 0)
        gp = float(gauge_q.get("price") or 0)
        gauge_q["pullback_from_high_pct"] = round(((gh - gp) / gh * 100.0) if gh > 0 else 0.0, 2)

    weights_out = [dict(quotes[c]) for c in weight_codes if c in quotes]

    # 持仓账本计算
    shares = max(0.0, float(s_cfg.get("position_shares", 0) or 0))
    cost_p = max(0.0, float(s_cfg.get("cost_price", 0) or 0))
    cash = max(0.0, float(s_cfg.get("cash_available", 0) or 0))
    mkt_val = round(shares * live_p, 2)
    total_assets = round(mkt_val + cash, 2)
    pnl = round((live_p - cost_p) * shares, 2) if (shares > 0 and cost_p > 0 and live_p > 0) else 0.0
    pnl_pct = round(((live_p - cost_p) / cost_p * 100.0) if (cost_p > 0 and live_p > 0) else 0.0, 2)
    pos_pct = round((mkt_val / total_assets * 100.0) if total_assets > 0 else 0.0, 1)

    if s_state.get("history_date") != today_str:
        s_state["history_date"] = today_str
        s_state["history"] = []
    history = s_state.setdefault("history", [])
    if not isinstance(history, list):
        history = []
        s_state["history"] = history

    snapshot: dict[str, Any] = {
        "updated_at": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_minutes": elapsed,
        "symbol": sym_q,
        "technicals": technicals,
        "position": {
            "shares": int(shares),
            "cost_price": round(cost_p, 4),
            "cash": round(cash, 2),
            "market_value": mkt_val,
            "total_assets": total_assets,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "pos_pct": pos_pct,
        },
        "index": idx_q,
        "kc50": kc50_q,
        "gauge": gauge_q,
        "weights": weights_out,
        "targets": {
            "box_low": float(s_cfg.get("box_low", 0.766) or 0.766),
            "box_high": float(s_cfg.get("box_high", 0.831) or 0.831),
            "stop_loss": float(s_cfg.get("stop_loss", 0.753) or 0.753),
            "b_confirm_level": b_level,
            "index_support": float(s_cfg.get("index_support", 3600.0) or 3600.0),
            "gauge_shrink_yi": float(s_cfg.get("gauge_shrink_yi", 135.0) or 135.0),
            "gauge_pullback_pct": float(s_cfg.get("gauge_pullback_pct", 3.0) or 3.0),
        },
        "alerts_today": list(history),
    }

    triggered = evaluate_sentinel_signals(s_cfg, snapshot, s_state, now_bj)
    if triggered:
        for sig in triggered:
            history.append(sig)
        if len(history) > 30:
            del history[:-30]
        snapshot["alerts_today"] = list(history)

        if bool(s_cfg.get("push_alerts", True)):
            if notify_fn is None:
                import watcher as _watcher

                notify_fn = _watcher.send_notifications
            tid = int(cfg.get("tid", 47288722))
            url = f"https://bbs.nga.cn/read.php?tid={tid}&page=e"
            notify_cfg = cfg.get("notify", {})
            for sig in triggered:
                logger.info("盘面哨兵触发告警：%s", sig["title"])
                extra_kw: dict[str, Any] = {"group": "NGA-Sentinel"}
                if sig.get("level"):
                    extra_kw["level"] = sig["level"]
                notify_fn(sig["title"], sig["body"], url, notify_cfg, logger, **extra_kw)

    save_sentinel_snapshot(snapshot_path, snapshot)
    return snapshot
