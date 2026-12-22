from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import math
from pathlib import Path
import re
from statistics import median
import time
from typing import Any, Callable
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from core import sentiment as core_sentiment
from core.storage import read_json_dict, write_json_atomic
import sentinel

BEIJING_TZ = sentinel.BEIJING_TZ
DEFAULT_USER_AGENT = sentinel.DEFAULT_USER_AGENT


def default_screener_config() -> dict[str, Any]:
    """返回「缩量双跌停·六条焚决」每日筛选器默认配置。"""
    return {
        "enabled": True,
        "run_time": "20:05",
        "push": True,
        "push_when_empty": True,
        "max_vol_ratio": 0.50,
        "tol_vol_ratio": 0.60,
        "max_turnover": 8.0,
        "tol_turnover": 10.0,
        "max_sealed_turnover": 5.0,
        "max_sealed_vol_ratio": 0.35,
        "tol_sealed_vol_ratio": 0.25,
        "tol_sealed_turnover": 3.5,
        "min_sector_chg": -2.5,
        "tol_sector_chg": -3.5,
        "min_rally_boards": 2,
        "include_lhb": True,
    }


def _cfg_float(cfg: dict[str, Any], key: str, default: float) -> float:
    raw = cfg.get(key)
    if raw is None or raw == "":
        return default
    try:
        v = float(raw)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _parse_days_dt(pool_item: dict[str, Any]) -> int:
    try:
        return int(pool_item.get("days") or 1)
    except (TypeError, ValueError):
        return 1


def _calc_limit_down_price(close_p: float) -> float:
    """按 A 股交易所规则（ROUND_HALF_UP 四舍五入到分）计算次日 10% 跌停价。"""
    val = (Decimal(f"{close_p:.2f}") * Decimal("0.90")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(val)


def load_latest_screen(path: Path) -> dict[str, Any]:
    return read_json_dict(path)


def save_latest_screen(path: Path, data: dict[str, Any]) -> None:
    write_json_atomic(path, data)


def fetch_limit_down_pool(date_yyyymmdd: str, timeout: float = 8.0) -> tuple[str, list[dict[str, Any]]]:
    """分页拉取东方财富跌停股池（getTopicDTPool），返回 (qdate, pool_list)。"""
    d_clean = re.sub(r"[^0-9]", "", str(date_yyyymmdd or ""))[:8]
    if not d_clean:
        d_clean = datetime.now(BEIJING_TZ).strftime("%Y%m%d")
    return core_sentiment.fetch_push2ex_pool("getTopicDTPool", d_clean, timeout=timeout)


def _fetch_qq_boards(board_type: str, offsets: tuple[int, ...], timeout: float) -> dict[str, float]:
    out: dict[str, float] = {}
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": "https://gu.qq.com/",
        "Connection": "close",
    }
    for off in offsets:
        url = (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
            f"?board_type={board_type}&sort_type=priceRatio&direct=down&offset={off}&count=100"
        )
        req = urllib_request.Request(url, headers=headers, method="GET")
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8", errors="replace"))
        rank_list = (obj.get("data") or {}).get("rank_list") or []
        for row in rank_list:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            try:
                chg = float(row.get("zdf"))
            except (TypeError, ValueError):
                continue
            if name and math.isfinite(chg):
                out[name] = round(chg, 2)
        if len(rank_list) < 100:
            break
    return out


def _fetch_sina_boards(timeout: float) -> dict[str, float]:
    url = "https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php"
    req = urllib_request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://finance.sina.com.cn/",
            "Connection": "close",
        },
        method="GET",
    )
    with urllib_request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("gb18030", errors="replace")
    m = re.search(r"=\s*(\{.*\})", raw, flags=re.DOTALL)
    if not m:
        return {}
    obj = json.loads(m.group(1))
    out: dict[str, float] = {}
    for val in obj.values():
        parts = str(val).split(",")
        if len(parts) <= 5:
            continue
        name = parts[1].strip()
        try:
            chg = float(parts[5])
        except (TypeError, ValueError):
            continue
        if name and math.isfinite(chg):
            out[name] = round(chg, 2)
    return out


def fetch_industry_changes(timeout: float = 8.0) -> dict[str, float]:
    """并发拉取行业板块当日涨跌幅：腾讯申万二级+一级为主源，新浪行业为备用源（避开东财 push2 限流）。"""
    out: dict[str, float] = {}

    def _safe_qq(bt: str, offs: tuple[int, ...]) -> dict[str, float]:
        try:
            return _fetch_qq_boards(bt, offs, timeout=timeout)
        except Exception:
            return {}

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_hy2 = ex.submit(_safe_qq, "hy2", (0, 100))
        f_hy1 = ex.submit(_safe_qq, "hy", (0,))
        hy2 = f_hy2.result()
        hy1 = f_hy1.result()

    out.update(hy2)
    for k, v in hy1.items():
        out.setdefault(k, v)
    if out:
        return out
    try:
        return _fetch_sina_boards(timeout=timeout)
    except Exception:
        return {}


def _strip_sector_suffix(name: str) -> str:
    return re.sub(r"(?:[ⅠⅡⅢ]+|行业)$", "", str(name or "").strip())


def _build_sector_index(sector_map: dict[str, float]) -> list[tuple[str, float]]:
    return [(_strip_sector_suffix(k), v) for k, v in sector_map.items()]


def lookup_sector_change(
    hybk: str,
    sector_map: dict[str, float],
    _stripped_pairs: list[tuple[str, float]] | None = None,
) -> float | None:
    """按精确、去后缀、最长前缀三层匹配行业涨跌幅；同长度前缀冲突时取较保守（较低）涨幅。"""
    raw = str(hybk or "").strip()
    if not raw or not sector_map:
        return None
    if raw in sector_map:
        return sector_map[raw]

    norm = _strip_sector_suffix(raw)
    if not norm:
        return None
    stripped_pairs = _stripped_pairs if _stripped_pairs is not None else _build_sector_index(sector_map)
    for k_norm, v in stripped_pairs:
        if k_norm == norm:
            return v

    if len(norm) >= 2:
        prefix_hits: list[tuple[int, float]] = []
        for k_norm, v in stripped_pairs:
            if len(k_norm) >= 2 and (k_norm.startswith(norm) or norm.startswith(k_norm)):
                prefix_hits.append((min(len(k_norm), len(norm)), v))
        if prefix_hits:
            best_len = max(p[0] for p in prefix_hits)
            # 同等前缀长度有多个细分板块时，取偏保守（更低）涨跌幅，防止按涨幅降序排前的子板块掩盖板块走弱
            return min(v for plen, v in prefix_hits if plen == best_len)
    return None


def fetch_stock_lhb_brief(
    short_code: str,
    ref_date_iso: str = "",
    days: int = 7,
    timeout: float = 6.0,
    logger: logging.Logger | None = None,
) -> str:
    """拉取个股近期东方财富龙虎榜摘要（支持历史日期上界过滤与同日多因合并，绝不泄露 T+1 未来数据）。"""
    sc = str(short_code or "").strip()
    if not re.match(r"^\d{6}$", sc):
        return ""
    flt_expr = f'(SECURITY_CODE="{sc}")'
    ref_dt = None
    if ref_date_iso:
        try:
            ref_dt = datetime.strptime(ref_date_iso[:10], "%Y-%m-%d")
            flt_expr += f"(TRADE_DATE<='{ref_date_iso[:10]}')"
        except ValueError:
            ref_dt = None
    flt = urllib_parse.quote(flt_expr)
    url = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?sortColumns=TRADE_DATE&sortTypes=-1&pageSize=10&pageNumber=1"
        "&reportName=RPT_DAILYBILLBOARD_DETAILSNEW"
        "&columns=SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,EXPLAIN,BILLBOARD_NET_AMT,BILLBOARD_BUY_AMT,BILLBOARD_SELL_AMT"
        f"&filter={flt}"
    )
    try:
        req = urllib_request.Request(
            url,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Referer": "https://data.eastmoney.com/",
                "Connection": "close",
            },
            method="GET",
        )
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8", errors="replace"))
        rows = (obj.get("result") or {}).get("data") or []
        if not rows:
            return ""

        # 按交易日期聚合去重（同日多条异动原因合并展示，不挤占前 2 个交易日名额）
        by_date: dict[str, dict[str, Any]] = {}
        ordered_dates: list[str] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            tdate = str(r.get("TRADE_DATE") or "")[:10]
            if not tdate:
                continue
            if ref_dt:
                try:
                    dt = datetime.strptime(tdate, "%Y-%m-%d")
                    if (ref_dt - dt).days > max(1, int(days)) or dt > ref_dt:
                        continue
                except ValueError:
                    continue
            net_wan = float(r.get("BILLBOARD_NET_AMT") or 0) / 1e4
            explain = str(r.get("EXPLAIN") or "").strip()
            slot = by_date.get(tdate)
            if slot is None:
                by_date[tdate] = {"net_wan": net_wan, "explains": [explain] if explain else []}
                ordered_dates.append(tdate)
            else:
                if explain and explain not in slot["explains"]:
                    slot["explains"].append(explain)
                if abs(net_wan) > abs(slot["net_wan"]):
                    slot["net_wan"] = net_wan

        parts: list[str] = []
        for tdate in ordered_dates[:2]:
            info = by_date[tdate]
            net_wan = info["net_wan"]
            net_s = f"{net_wan:+.0f}万" if abs(net_wan) < 10000 else f"{net_wan / 10000:+.2f}亿"
            seg = f"{tdate[5:]} 净买{net_s}"
            exp_txt = " / ".join(info["explains"])
            if exp_txt:
                seg += f"（{exp_txt[:32]}）"
            parts.append(seg)
        return "；".join(parts)
    except Exception as exc:
        if logger is not None:
            logger.debug("拉取 %s 龙虎榜失败：%s", sc, exc)
        return ""


def _parse_daily_bars(rows: list[list[Any]]) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        try:
            d = str(r[0]).strip()[:10]
            o = float(r[1])
            c = float(r[2])
            h = float(r[3])
            l = float(r[4])
            v = max(0.0, float(r[5]))
        except (TypeError, ValueError):
            continue
        if o <= 0 or c <= 0 or v <= 0:
            continue
        bars.append({"date": d, "open": o, "close": c, "high": h, "low": l, "vol": v})
    return bars


def evaluate_double_limit_down_candidate(
    pool_item: dict[str, Any],
    daily_rows: list[list[Any]],
    sector_chg: float | None = None,
    cfg: dict[str, Any] | None = None,
    target_date_iso: str = "",
    strict_target_date: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """按「缩量双跌停·六条焚决」评估单只跌停池标的，返回 (入围详情或 None, 剔除原因)。"""
    s_cfg = dict(default_screener_config())
    if isinstance(cfg, dict):
        s_cfg.update(cfg)

    short_code = str(pool_item.get("c") or "").strip()
    name = str(pool_item.get("n") or "").strip()
    if not short_code or not name:
        return None, "ST/非主板"

    # 规则 1：过滤 ST / 退市 / 非主板 10cm 标的
    name_up = name.upper()
    if "ST" in name_up or "退" in name_up or short_code.startswith(("30", "68", "4", "8", "9")):
        return None, "ST/非主板"

    # 规则 2：仅聚焦首日跌停池（为明日做双跌停观察名单）
    if _parse_days_dt(pool_item) != 1:
        return None, "非首日跌停"

    bars = _parse_daily_bars(daily_rows)
    if len(bars) < 7:
        return None, "K线不足"

    idx = len(bars) - 1
    if target_date_iso:
        t_iso = target_date_iso[:10]
        matched = [i for i, b in enumerate(bars) if b["date"] == t_iso]
        if matched:
            idx = matched[-1]
        elif strict_target_date or bars[0]["date"] > t_iso or bars[-1]["date"] > t_iso:
            return None, "K线缺目标日"
    if idx < 6:
        return None, "K线不足"

    cur = bars[idx]
    prev = bars[idx - 1]
    prev2 = bars[idx - 2] if idx >= 2 else None

    # 确认目标日确实是大跌停日（跌幅 <= -8.8%，容忍日 K 价格未含盘中细节或精度差异）
    cur_pct = (cur["close"] - prev["close"]) / prev["close"] * 100.0
    if cur_pct > -8.8:
        return None, "K线未跌停"

    # 规则 3：跌停前一日必须为红 K（close >= open 或前日涨停），严禁黑K之后跌停
    prev_pct = ((prev["close"] - prev2["close"]) / prev2["close"] * 100.0) if prev2 else 0.0
    is_prev_red = (prev["close"] >= prev["open"]) or (prev_pct >= 9.5)
    if not is_prev_red:
        return None, "黑K之后跌停"

    # 规则 4：前期必须有连板 / 强势主升
    lookback_start = max(1, idx - 8)
    max_streak = 0
    cur_streak = 0
    limit_days = 0
    for j in range(lookback_start, idx):
        p_j = (bars[j]["close"] - bars[j - 1]["close"]) / bars[j - 1]["close"] * 100.0
        if p_j >= 9.5:
            cur_streak += 1
            limit_days += 1
            if cur_streak > max_streak:
                max_streak = cur_streak
        else:
            cur_streak = 0
    rally_low = min(bars[j]["low"] for j in range(max(0, lookback_start - 1), idx))
    rally_high = max(bars[j]["high"] for j in range(lookback_start, idx))
    rally_pct = ((rally_high - rally_low) / rally_low * 100.0) if rally_low > 0 else 0.0
    min_boards = max(2, int(_cfg_float(s_cfg, "min_rally_boards", 2)))
    if not (max_streak >= min_boards or (limit_days >= min_boards and rally_pct >= 20.0)):
        return None, "无连板主升"

    # 规则 5：首日跌停极度缩量（区分 封死型 vs 常规型）
    raw_hs = pool_item.get("hs")
    raw_oc = pool_item.get("oc")
    hs_parsed = False
    oc_parsed = False
    try:
        hs = float(raw_hs)
        hs_parsed = raw_hs is not None and raw_hs != "" and math.isfinite(hs) and hs > 0
        if not math.isfinite(hs):
            hs = 0.0
    except (TypeError, ValueError):
        hs = 0.0
    try:
        oc = int(raw_oc)
        oc_parsed = raw_oc is not None and raw_oc != ""
    except (TypeError, ValueError):
        oc = 0

    is_one_line = abs(cur["open"] - cur["close"]) < 1e-4 and abs(cur["high"] - cur["low"]) < 1e-4
    is_low_open_sealed = (
        oc_parsed and hs_parsed and oc == 0 and hs <= 3.0 and cur["open"] <= cur["close"] * 1.01
    )
    is_sealed = is_one_line or is_low_open_sealed

    tol_reasons: list[str] = []
    vol_basis = ""
    if is_sealed:
        kind = "封死型"
        peak_vol = max(bars[j]["vol"] for j in range(max(0, idx - 6), idx))
        vol_ratio = (cur["vol"] / peak_vol) if peak_vol > 0 else 9.9
        vol_basis = "基准：连板段天量"
        max_s_vr = _cfg_float(s_cfg, "max_sealed_vol_ratio", 0.35)
        tol_s_vr = _cfg_float(s_cfg, "tol_sealed_vol_ratio", 0.25)
        max_s_hs = _cfg_float(s_cfg, "max_sealed_turnover", 5.0)
        tol_s_hs = _cfg_float(s_cfg, "tol_sealed_turnover", 3.5)
        if vol_ratio > max_s_vr:
            return None, "不叫缩量"
        if hs > max_s_hs:
            return None, "换手偏高"
        if vol_ratio > tol_s_vr:
            tol_reasons.append(f"封死量比{vol_ratio:.2f}在容忍区")
        if hs > tol_s_hs:
            tol_reasons.append(f"封死换手{hs:.1f}%在容忍区")
    else:
        kind = "常规型"
        prev5_vols = [bars[j]["vol"] for j in range(max(0, idx - 5), idx)]
        med_vol = float(median(prev5_vols)) if prev5_vols else 0.0
        vol_ratio = (cur["vol"] / med_vol) if med_vol > 0 else 9.9
        prev_ratio = (cur["vol"] / prev["vol"]) if prev["vol"] > 0 else 9.9
        vol_basis = "基准：前5日中位量"

        max_vr = _cfg_float(s_cfg, "max_vol_ratio", 0.50)
        tol_vr = _cfg_float(s_cfg, "tol_vol_ratio", 0.60)
        max_hs = _cfg_float(s_cfg, "max_turnover", 8.0)
        tol_hs = _cfg_float(s_cfg, "tol_turnover", 10.0)

        if vol_ratio > tol_vr:
            return None, "不叫缩量"
        if vol_ratio > max_vr:
            if prev_ratio > 0.45:
                return None, "不叫缩量"
            if prev_ratio > 0.35:
                tol_reasons.append(f"量比{vol_ratio:.2f}在容忍区")
        if hs > tol_hs:
            return None, "换手偏高"
        if hs > max_hs:
            tol_reasons.append(f"换手{hs:.1f}%在容忍区")

    # 规则 6：所属板块未整体崩塌走弱
    sector_name = str(pool_item.get("hybk") or "").strip()
    if sector_chg is not None:
        min_sec = _cfg_float(s_cfg, "min_sector_chg", -2.5)
        tol_sec = _cfg_float(s_cfg, "tol_sector_chg", -3.5)
        if sector_chg < tol_sec:
            return None, "板块走弱"
        if sector_chg < min_sec:
            tol_reasons.append(f"板块{sector_chg:+.2f}%在容忍区")

    if len(tol_reasons) > 1:
        return None, "多项踩容忍边界"

    m_flag = str(pool_item.get("m") or "")
    prefix = "sh" if (m_flag == "1" or short_code.startswith("6")) else "sz"
    full_code = f"{prefix}{short_code}"
    close_p = round(cur["close"], 2)
    next_dt_p = _calc_limit_down_price(close_p)
    badge = "★" if not tol_reasons else "·"

    return {
        "code": full_code,
        "short_code": short_code,
        "name": name,
        "close": close_p,
        "next_dt_price": next_dt_p,
        "kind": kind,
        "badge": badge,
        "tol_reasons": tol_reasons,
        "vol_ratio": round(vol_ratio, 3),
        "vol_basis": vol_basis,
        "turnover": round(hs, 2),
        "streak": max_streak,
        "limit_days": limit_days,
        "sector": sector_name or "--",
        "sector_chg": round(sector_chg, 2) if sector_chg is not None else None,
        "oc": oc,
        "lhb_brief": "",
        "action_hint": (
            "明日若撬板放量才考虑小仓位博弈（不超预设固定金额），一字封死则直接放弃；"
            "若只看红盘/半路不买"
            if kind == "封死型"
            else "明日再跌停、盘中放量开板才买；一直封死不动就不做，破预期 -2.5% 止损"
        ),
    }, ""


def run_double_limit_down_screen(
    cfg: dict[str, Any],
    logger: logging.Logger,
    date_yyyymmdd: str = "",
    now_bj: datetime | None = None,
) -> dict[str, Any]:
    """执行一次全市场「缩量双跌停·六条焚决」机械筛选并生成手机可读报告（并发拉 K 线/板块/情绪/龙虎榜）。"""
    ref_now = now_bj or datetime.now(BEIJING_TZ)
    s_cfg = dict(default_screener_config())
    if isinstance(cfg.get("screener"), dict):
        s_cfg.update(cfg["screener"])

    today_yyyymmdd = ref_now.strftime("%Y%m%d")
    d_req = re.sub(r"[^0-9]", "", str(date_yyyymmdd or ""))[:8] or today_yyyymmdd
    qdate, pool = fetch_limit_down_pool(d_req, timeout=8.0)
    eff_yyyymmdd = (qdate if len(qdate) == 8 else d_req) if not date_yyyymmdd else d_req
    target_iso = f"{eff_yyyymmdd[:4]}-{eff_yyyymmdd[4:6]}-{eff_yyyymmdd[6:8]}"
    is_historical = bool(date_yyyymmdd and eff_yyyymmdd < today_yyyymmdd)

    # 动态计算历史回测所需日 K 条数，避免 >19 交易日前的日期找不到目标日
    kline_count = 25
    if is_historical:
        try:
            delta_days = max(0, (ref_now.date() - datetime.strptime(eff_yyyymmdd, "%Y%m%d").date()).days)
            kline_count = max(25, min(240, delta_days + 25))
        except ValueError:
            kline_count = 60

    sector_map: dict[str, float] = {}
    sentiment_info: dict[str, Any] = {}
    if not is_historical:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_sec = ex.submit(fetch_industry_changes, 8.0)
            f_sent = ex.submit(
                core_sentiment.fetch_market_sentiment,
                eff_yyyymmdd,
                6.0,
                (qdate, pool),
            )
            try:
                sector_map = f_sec.result()
            except Exception:
                sector_map = {}
            try:
                sentiment_info = f_sent.result()
            except Exception:
                sentiment_info = {}

    sector_index = _build_sector_index(sector_map) if sector_map else []
    rejected: dict[str, int] = {}
    to_fetch: list[tuple[dict[str, Any], str]] = []

    for item in pool:
        sc = str(item.get("c") or "").strip()
        name = str(item.get("n") or "").strip()
        if not sc or not name:
            rejected["ST/非主板"] = rejected.get("ST/非主板", 0) + 1
            continue
        if "ST" in name.upper() or "退" in name or sc.startswith(("30", "68", "4", "8", "9")):
            rejected["ST/非主板"] = rejected.get("ST/非主板", 0) + 1
            continue
        if _parse_days_dt(item) != 1:
            rejected["非首日跌停"] = rejected.get("非首日跌停", 0) + 1
            continue
        m_flag = str(item.get("m") or "")
        full_code = ("sh" if (m_flag == "1" or sc.startswith("6")) else "sz") + sc
        to_fetch.append((item, full_code))

    def _fetch_one_kline(full_code: str) -> tuple[list[list[Any]] | None, Exception | None]:
        try:
            return sentinel.fetch_daily_kline(full_code, count=kline_count, timeout=6.0), None
        except Exception as exc:
            return None, exc

    kline_results: list[tuple[list[list[Any]] | None, Exception | None]] = []
    if to_fetch:
        workers = min(6, len(to_fetch))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            kline_results = list(ex.map(lambda pair: _fetch_one_kline(pair[1]), to_fetch))

    candidates: list[dict[str, Any]] = []
    for (item, full_code), (daily_rows, err) in zip(to_fetch, kline_results):
        if err is not None or daily_rows is None:
            logger.warning("筛选器拉取 %s 日K失败：%s", full_code, err)
            rejected["K线拉取失败"] = rejected.get("K线拉取失败", 0) + 1
            continue

        sec_name = str(item.get("hybk") or "").strip()
        sec_chg = None if is_historical else lookup_sector_change(sec_name, sector_map, _stripped_pairs=sector_index)
        hit, reason = evaluate_double_limit_down_candidate(
            pool_item=item,
            daily_rows=daily_rows,
            sector_chg=sec_chg,
            cfg=s_cfg,
            target_date_iso=target_iso,
            strict_target_date=is_historical,
        )
        if hit is not None:
            candidates.append(hit)
        else:
            rejected[reason] = rejected.get(reason, 0) + 1

    if bool(s_cfg.get("include_lhb", True)) and candidates:
        with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as ex:
            lhb_futs = [
                ex.submit(fetch_stock_lhb_brief, cand["short_code"], target_iso, 7, 6.0, logger)
                for cand in candidates
            ]
            for cand, fut in zip(candidates, lhb_futs):
                try:
                    cand["lhb_brief"] = fut.result()
                except Exception:
                    cand["lhb_brief"] = ""

    candidates.sort(key=lambda c: (0 if c["badge"] == "★" else 1, c["vol_ratio"], -c["streak"]))
    sealed_cnt = sum(1 for c in candidates if c["kind"] == "封死型")
    normal_cnt = sum(1 for c in candidates if c["kind"] == "常规型")

    short_date = f"{target_iso[5:7]}/{target_iso[8:10]}"
    lines = [
        f"【缩量双跌停·{short_date}】明日观察 {len(candidates)} 只（封死型 {sealed_cnt} / 常规型 {normal_cnt}）",
        f"（跌停池共 {len(pool)} 只，逐条卡完六条后剩 {len(candidates)} 只）",
    ]
    if sentiment_info.get("ok") and sentiment_info.get("summary"):
        lines.append(f"短线生态：{sentiment_info['summary']}")
    if candidates:
        lines.append(f"\nA类 · 首日跌停（封死型 {sealed_cnt} / 常规型 {normal_cnt}）")
        for idx, c in enumerate(candidates, 1):
            sec_tag = "历史回测·板块待核" if is_historical else "板块待核"
            sec_s = f"{c['sector']} ({c['sector_chg']:+.2f}%)" if c["sector_chg"] is not None else f"{c['sector']} ({sec_tag})"
            lines.append(
                f"{c['badge']} {idx}. {c['name']} {c['short_code']}  收盘 {c['close']:.2f}\n"
                f"   类型 {c['kind']} | 量比 {c['vol_ratio']:.3f}（{c['vol_basis']}） | 换手 {c['turnover']:.2f}%\n"
                f"   板块 {sec_s} | {c['streak']}连板 | 明日跌停价 {c['next_dt_price']:.2f}"
            )
            if c.get("lhb_brief"):
                lines.append(f"   近7日龙虎榜：{c['lhb_brief']}")
            lines.append(f"   动作：{c['action_hint']}")
    else:
        lines.append("\n今日无严格符合六条的标的出现（宁缺毋滥，明日不硬做）。")

    if rejected:
        rej_order = ("黑K之后跌停", "不叫缩量", "换手偏高", "板块走弱", "无连板主升", "非首日跌停", "ST/非主板")
        ordered_items = [(k, rejected[k]) for k in rej_order if k in rejected]
        for k, v in rejected.items():
            if k not in rej_order:
                ordered_items.append((k, v))
        lines.append("\n剔除明细：" + "、".join(f"{k} {v}只" for k, v in ordered_items))

    lines.append(
        "\n图例：★=六条全过  ·=有1项在容忍区间\n"
        "定位：【边缘打野模块】仅限极小固定金额博弈，不计入阿狼主趋势大仓权限；\n"
        "纪律：理解背后资金逻辑而非死背公式，5%~7%落袋不贪，不及预期 -2.5% 止损。\n"
        "仅为机械条件筛选，不构成投资建议。"
    )

    return {
        "module": "edge_double_limit_down",
        "module_note": "边缘打野模块（固定小仓不贪，不污染主趋势仓位权限）",
        "date": target_iso,
        "generated_at": ref_now.strftime("%Y-%m-%d %H:%M:%S"),
        "pool_total": len(pool),
        "candidates": candidates,
        "rejected": rejected,
        "sector_ok": bool(sector_map),
        "sentiment": sentiment_info,
        "report_text": "\n".join(lines),
    }


def check_screener_once(
    cfg: dict[str, Any],
    state: dict[str, Any],
    screen_path: Path,
    logger: logging.Logger,
    now_ts: float | None = None,
    force: bool = False,
    push_override: bool | None = None,
    notify_fn: Callable[..., list[str]] | None = None,
    date_yyyymmdd: str = "",
) -> dict[str, Any] | None:
    """检查并按需执行每日缩量双跌停筛选（工作日 run_time 起 90 分钟窗口内自动触发一次，防法定节假日重推）。"""
    s_cfg = dict(default_screener_config())
    if isinstance(cfg.get("screener"), dict):
        s_cfg.update(cfg["screener"])

    cur_ts = time.time() if now_ts is None else now_ts
    now_bj = datetime.fromtimestamp(cur_ts, tz=BEIJING_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")

    sc_state = state.setdefault("screener", {})
    if not isinstance(sc_state, dict):
        sc_state = {}
        state["screener"] = sc_state

    if not force:
        if not bool(s_cfg.get("enabled", True)):
            return None
        target_t = str(s_cfg.get("run_time", "20:05") or "20:05")
        if not sentinel.is_nightly_review_window(now_bj, target_t, window_minutes=90):
            return None
        if sc_state.get("last_run_date") == today_str:
            return None

    result = run_double_limit_down_screen(cfg, logger, date_yyyymmdd=date_yyyymmdd, now_bj=now_bj)
    result_trade_date = str(result.get("date") or "")

    # 非强制自动定时任务：若接口返回的实际交易日不是今天（法定节假日）或已推过该交易日，则静默记日跳过重推
    if not force and not date_yyyymmdd:
        if result_trade_date and (
            result_trade_date != today_str or sc_state.get("last_trade_date") == result_trade_date
        ):
            sc_state["last_run_date"] = today_str
            sc_state["last_run_ts"] = cur_ts
            logger.info("今日 %s 为非交易日（接口最新交易日 %s），跳过双跌停定时推送。", today_str, result_trade_date)
            return None

    save_latest_screen(screen_path, result)

    # 18:00 前（龙虎榜公布前）手动或带历史 date 回测运行，不占用今晚 20:05 自动定额
    if not date_yyyymmdd and (not force or (now_bj.hour, now_bj.minute) >= (18, 0)):
        sc_state["last_run_date"] = today_str
        sc_state["last_run_ts"] = cur_ts
        if result_trade_date:
            sc_state["last_trade_date"] = result_trade_date

    should_push = bool(s_cfg.get("push", True)) if push_override is None else bool(push_override)
    cands = result.get("candidates") or []
    if should_push and (cands or force or bool(s_cfg.get("push_when_empty", True))):
        if notify_fn is None:
            import watcher as _watcher

            notify_fn = _watcher.send_notifications
        tid = int(cfg.get("tid", 47288722))
        url = f"https://bbs.nga.cn/read.php?tid={tid}&page=e"
        if cands:
            names = " / ".join(f"{c['name']}({c['vol_ratio']:.2f})" for c in cands[:3])
            title = f"[双跌停筛选] {len(cands)}只入围：{names}"
        else:
            title = f"[双跌停筛选·{result['date'][5:]}] 明日观察 0 只"
        channels = notify_fn(
            title,
            result["report_text"],
            url,
            cfg.get("notify", {}),
            logger,
            group="NGA-Screener",
            category="screener",
        )
        logger.info("双跌停筛选结果已推送至渠道：%s | %s", ", ".join(channels) if channels else "无渠道", title)

    return result
