"""A 股短线情绪体温计：基于免费东财 push2ex 涨停/炸板/跌停池汇总赚钱效应与情绪温度。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from typing import Any
from urllib import request as urllib_request

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def fetch_push2ex_pool(
    endpoint: str,
    date_yyyymmdd: str,
    timeout: float = 8.0,
    page_size: int = 200,
    max_pages: int = 5,
) -> tuple[str, list[dict[str, Any]]]:
    """分页拉取东方财富 push2ex 股池（自动翻页避免极端行情 >200 只静默截断）。"""
    sort_param = "fund%3Aasc" if endpoint == "getTopicDTPool" else "fbt%3Aasc"
    ps = max(20, min(200, int(page_size or 200)))
    pages = max(1, min(10, int(max_pages or 5)))
    qdate = ""
    all_rows: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for page_idx in range(pages):
        url = (
            f"https://push2ex.eastmoney.com/{endpoint}"
            f"?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
            f"&Pageindex={page_idx}&pagesize={ps}&sort={sort_param}&date={date_yyyymmdd}"
        )
        req = urllib_request.Request(
            url,
            headers={
                "User-Agent": DEFAULT_UA,
                "Referer": "https://quote.eastmoney.com/ztb/detail",
                "Connection": "close",
            },
            method="GET",
        )
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        data = payload.get("data") or {}
        qd = str(data.get("qdate") or "")
        if qd and not qdate:
            qdate = qd
        pool = data.get("pool") or []
        if not isinstance(pool, list) or not pool:
            break
        for row in pool:
            if not isinstance(row, dict):
                continue
            code = str(row.get("c") or "").strip()
            if code and code in seen_codes:
                continue
            if code:
                seen_codes.add(code)
            all_rows.append(row)
        try:
            total_cnt = int(data.get("tc") or 0)
        except (TypeError, ValueError):
            total_cnt = 0
        if len(pool) < ps or (total_cnt > 0 and len(all_rows) >= total_cnt):
            break

    return (qdate or date_yyyymmdd or ""), all_rows


# 保持向后兼容别名
_fetch_push2ex_pool = fetch_push2ex_pool


def compute_sentiment_metrics(
    date_str: str,
    zt_pool: list[dict[str, Any]],
    zb_pool: list[dict[str, Any]],
    dt_pool: list[dict[str, Any]],
    *,
    partial: bool = False,
) -> dict[str, Any]:
    """根据涨停/炸板/跌停池列表计算短线情绪温度（0..100）与连板高度（三池统一过滤 ST）。"""
    zt_non_st = [x for x in zt_pool if "ST" not in str(x.get("n") or "").upper()]
    zb_non_st = [x for x in zb_pool if "ST" not in str(x.get("n") or "").upper()]
    dt_non_st = [x for x in dt_pool if "ST" not in str(x.get("n") or "").upper()]
    zt_count = len(zt_non_st)
    zb_count = len(zb_non_st)
    dt_count = len(dt_non_st)

    denom = zt_count + zb_count
    zb_rate = round((zb_count / denom * 100.0), 1) if denom > 0 else 0.0

    max_boards = 0
    leaders: list[dict[str, Any]] = []
    for item in zt_non_st:
        try:
            lb = int(item.get("lbc") or 1)
        except (TypeError, ValueError):
            lb = 1
        if lb > max_boards:
            max_boards = lb
        leaders.append(
            {
                "code": str(item.get("c") or ""),
                "name": str(item.get("n") or ""),
                "boards": lb,
                "sector": str(item.get("hybk") or ""),
            }
        )
    leaders.sort(key=lambda x: x["boards"], reverse=True)
    top_leaders = leaders[:3]

    # 情绪温度打分模型（0..100，中性基准 50）
    score = 45.0
    score += min(28.0, zt_count * 0.45)
    score += min(16.0, max(0, max_boards - 1) * 3.0)
    score -= min(28.0, dt_count * 1.1)
    if denom >= 10:
        if zb_rate >= 35.0:
            score -= min(18.0, (zb_rate - 35.0) * 0.6)
        elif zb_rate <= 20.0:
            score += 6.0
    score_int = max(0, min(100, int(round(score))))

    if score_int >= 76:
        label = "亢奋"
    elif score_int >= 58:
        label = "回暖"
    elif score_int >= 42:
        label = "震荡"
    elif score_int >= 26:
        label = "退潮"
    else:
        label = "冰点"

    fmt_date = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}" if len(date_str) == 8 else date_str
    top_txt = f" 最高{max_boards}板" if max_boards > 0 else ""
    partial_tag = " [部分缺失]" if partial else ""
    summary = f"情绪{score_int}分({label}) | 涨停{zt_count} 跌停{dt_count} 炸板{zb_count}({zb_rate:.0f}%){top_txt}{partial_tag}"

    return {
        "ok": True,
        "partial": partial,
        "date": fmt_date,
        "zt_count": zt_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate": zb_rate,
        "max_boards": max_boards,
        "top_leaders": top_leaders,
        "score": score_int,
        "label": label,
        "summary": summary,
    }


def fetch_market_sentiment(
    date_yyyymmdd: str = "",
    timeout: float = 8.0,
    prefetched_dt: tuple[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """并发拉取东财当日涨停/炸板/跌停池并计算短线情绪温度；支持复用已抓跌停池，关键池缺失不伪造假分数。"""
    target = (date_yyyymmdd or "").strip().replace("-", "")
    if not target:
        target = datetime.now(BEIJING_TZ).strftime("%Y%m%d")

    def _run_ep(ep: str) -> tuple[bool, str, list[dict[str, Any]]]:
        try:
            qd, rows = fetch_push2ex_pool(ep, target, timeout=timeout)
            return True, qd, rows
        except Exception:
            return False, "", []

    endpoints = ["getTopicZTPool", "getTopicZBPool"]
    if prefetched_dt is None:
        endpoints.append("getTopicDTPool")

    results: dict[str, tuple[bool, str, list[dict[str, Any]]]] = {}
    with ThreadPoolExecutor(max_workers=len(endpoints)) as pool_exec:
        futs = {ep: pool_exec.submit(_run_ep, ep) for ep in endpoints}
        for ep, fut in futs.items():
            results[ep] = fut.result()

    if prefetched_dt is not None:
        results["getTopicDTPool"] = (True, str(prefetched_dt[0] or ""), list(prefetched_dt[1] or []))

    zt_ok, zt_qd, zt_pool = results["getTopicZTPool"]
    zb_ok, zb_qd, zb_pool = results["getTopicZBPool"]
    dt_ok, dt_qd, dt_pool = results["getTopicDTPool"]

    qdates = [d for d in (zt_qd, dt_qd, zb_qd) if d]
    resolved_date = qdates[0] if qdates else target
    date_mismatch = len(set(qdates)) > 1

    # 涨停池或跌停池任一失败时不能伪造完整打分（避免崩溃日 dt=0 虚高或大涨日 zt=0 虚低）
    if not (zt_ok and dt_ok):
        fmt_date = (
            f"{resolved_date[:4]}-{resolved_date[4:6]}-{resolved_date[6:]}"
            if len(resolved_date) == 8
            else resolved_date
        )
        return {
            "ok": False,
            "partial": bool(zt_ok or zb_ok or dt_ok),
            "date": fmt_date,
            "zt_count": len([x for x in zt_pool if "ST" not in str(x.get("n") or "").upper()]) if zt_ok else 0,
            "dt_count": len([x for x in dt_pool if "ST" not in str(x.get("n") or "").upper()]) if dt_ok else 0,
            "zb_count": len([x for x in zb_pool if "ST" not in str(x.get("n") or "").upper()]) if zb_ok else 0,
            "zb_rate": 0.0,
            "max_boards": 0,
            "top_leaders": [],
            "score": None,
            "label": "未知",
            "summary": "情绪数据暂不可用",
        }

    return compute_sentiment_metrics(
        resolved_date,
        zt_pool,
        zb_pool if zb_ok else [],
        dt_pool,
        partial=(not zb_ok) or date_mismatch,
    )
