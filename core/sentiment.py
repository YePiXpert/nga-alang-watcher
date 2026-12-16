"""A 股短线情绪体温计：基于免费东财 push2ex 涨停/炸板/跌停池汇总赚钱效应与情绪温度。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib import request as urllib_request

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _fetch_push2ex_pool(endpoint: str, date_yyyymmdd: str, timeout: float = 8.0) -> tuple[str, list[dict[str, Any]]]:
    sort_param = "fund%3Aasc" if endpoint == "getTopicDTPool" else "fbt%3Aasc"
    url = (
        f"https://push2ex.eastmoney.com/{endpoint}"
        f"?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
        f"&Pageindex=0&pagesize=200&sort={sort_param}&date={date_yyyymmdd}"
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
    qdate = str(data.get("qdate") or date_yyyymmdd or "")
    pool = data.get("pool") or []
    return qdate, (pool if isinstance(pool, list) else [])


def compute_sentiment_metrics(
    date_str: str,
    zt_pool: list[dict[str, Any]],
    zb_pool: list[dict[str, Any]],
    dt_pool: list[dict[str, Any]],
) -> dict[str, Any]:
    """根据涨停/炸板/跌停池列表计算短线情绪温度（0..100）与连板高度。"""
    zt_non_st = [x for x in zt_pool if "ST" not in str(x.get("n") or "").upper()]
    dt_non_st = [x for x in dt_pool if "ST" not in str(x.get("n") or "").upper()]
    zt_count = len(zt_non_st)
    zb_count = len(zb_pool)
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
    summary = f"情绪{score_int}分({label}) | 涨停{zt_count} 跌停{dt_count} 炸板{zb_count}({zb_rate:.0f}%){top_txt}"

    return {
        "ok": True,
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


def fetch_market_sentiment(date_yyyymmdd: str = "", timeout: float = 8.0) -> dict[str, Any]:
    """拉取东财当日涨停/炸板/跌停池并计算短线情绪温度；任意子接口异常时优雅降级。"""
    target = (date_yyyymmdd or "").strip().replace("-", "")
    if not target:
        target = datetime.now(BEIJING_TZ).strftime("%Y%m%d")

    zt_pool: list[dict[str, Any]] = []
    zb_pool: list[dict[str, Any]] = []
    dt_pool: list[dict[str, Any]] = []
    resolved_date = target
    ok_cnt = 0

    for ep, box in (("getTopicZTPool", zt_pool), ("getTopicZBPool", zb_pool), ("getTopicDTPool", dt_pool)):
        try:
            qd, rows = _fetch_push2ex_pool(ep, target, timeout=timeout)
            if qd:
                resolved_date = qd
            box.extend(rows)
            ok_cnt += 1
        except Exception:
            continue

    if ok_cnt == 0:
        return {
            "ok": False,
            "date": f"{target[:4]}-{target[4:6]}-{target[6:]}" if len(target) == 8 else target,
            "zt_count": 0,
            "dt_count": 0,
            "zb_count": 0,
            "zb_rate": 0.0,
            "max_boards": 0,
            "top_leaders": [],
            "score": None,
            "label": "未知",
            "summary": "情绪数据暂不可用",
        }

    return compute_sentiment_metrics(resolved_date, zt_pool, zb_pool, dt_pool)
