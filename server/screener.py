from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import math
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterable
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from core import sentiment as core_sentiment
from core.storage import read_json_dict, write_json_atomic
import sentinel

BEIJING_TZ = sentinel.BEIJING_TZ
DEFAULT_USER_AGENT = sentinel.DEFAULT_USER_AGENT

# 条件照阿狼主楼「狼大焚诀 · 双跌停战法」原文，不加不减。他明说的由程序判：前一天是放量红K、不能是黑K（第 3 条），
# 量小于那根红K的 1/3（第 4 条），第二天或第三天买（第 5 条）。他没给数字的（第 1、2 条）只列数字，看着不像的标成
# 「你来定」，不替他编标准。他自己破例做过的票，也不拿来放宽规则：「我不是列了条件了？你还自己总结缩减？」
ORIGINAL = (
    "近期内板块曾经走出上涨行情 不能选下跌行情的板块和下跌行情的个股",
    "个股近期有一波强势上涨 如果是连扳行情更好",
    "缩量跌停前一天是放量红K，有没有上影无所谓 当然上影越小越好 不能是黑K",
    "缩量跌停的量能要小于最后一根红K的1/3甚至是1/4 越小越好。",
    "第二天或第三天的打开跌停板的时候买入",
    "当板块龙头持续反弹时持有，板块弱化或板块龙头反弹遇阻力时卖出，放在个股反弹第一笔减仓在最近的一根上方压力均线或者第二根黑K的一半跌幅，"
    "第二笔是如果板块龙头遇阻停止反弹则个股清仓。",
)
RED_VOL_LINE = 1 / 3  # 第 4 条
LAST_DAY = 2  # 第 5 条：第三天还能买，所以只看第一、第二个跌停日
RALLY_DAYS = 10  # 个股的「近期」
SECTOR_DAYS = 20  # 板块的「近期」，也用来算平时的量
WEAKEST_PICK = 38  # 他举例、点名或买过的 10 只票里，10 日涨得最少的一只也有 38%
LISTED = 8  # 推送里每组最多逐只列几只，其余只报数
LHB_FAILED = "这次没取到"  # 不能留空，留空的意思是近期没上过榜

# 第五、六条要人盯盘，连同他后来补的几句，一字不改地跟在名单后面
PLAYBOOK = (
    ("买", f"「{ORIGINAL[4]}」「最好上午开板 证明资金比较急切」「如果板块都没反弹 那就没有达到条件」"),
    ("卖", f"「{ORIGINAL[5]}」「如果明天板块继续弱就不留 如果强就等一等」"),
    ("分寸", "「不要买太多了 这种吃一口就行」「正常收益就是3-5个点」「这种东西追就是死 大仓位博弈也是死」「超过三个不解封证明里面抛压过大或者有重大利空。这种我不参与」"),
)
BASIS = (
    "第 3、4、5 条他说得明确，程序直接判。放量按高于 20 日均量算。",
    f"第 1、2 条他没给数字，程序只列数字。板块在跌、个股在跌，或者个股没有连板、涨得又比他选过的 10 只票都少（最少的 10 日也涨了 {WEAKEST_PICK}%），就标「你来定」。个股在跌又没有一波强势上涨的，算不符合。",
    "板块只查得到行业指数。他举例的龙州股份炒的是概念，当时行业指数在跌，遇到这种要看它炒的那个概念。",
    "他做过或想做的票里，圣阳、再升、中曼、洲际也没完全对上这几条。照原文筛，这种票不会列出来。",
    "ST 不看，他说过「我建议任何人都不要做任何ST」。换手、开板次数和龙虎榜原文没有，只给你参考。",
)


def default_screener_config() -> dict[str, Any]:
    """返回「缩量双跌停」每日筛选器默认配置。"""
    return {
        "enabled": True,
        "run_time": "20:05",
        "push": True,
        "push_when_empty": True,
        "include_lhb": True,
    }


def _parse_days_dt(pool_item: dict[str, Any]) -> int:
    try:
        return int(pool_item.get("days") or 1)
    except (TypeError, ValueError):
        return 1


def _limit_ratio(short_code: str) -> Decimal:
    """跌停后剩几成：主板 10%，创业板和科创板 20%，北交所 30%。"""
    if short_code.startswith(("30", "68")):
        return Decimal("0.8")
    return Decimal("0.7") if short_code.startswith(("4", "8", "92")) else Decimal("0.9")


def _calc_limit_down_price(close_p: float, ratio: Decimal = Decimal("0.9")) -> float:
    """按 A 股交易所规则（ROUND_HALF_UP 四舍五入到分）计算次日跌停价。"""
    return float((Decimal(f"{close_p:.2f}") * ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def load_latest_screen(path: Path) -> dict[str, Any]:
    return read_json_dict(path)


def save_latest_screen(path: Path, data: dict[str, Any]) -> None:
    write_json_atomic(path, data)


def _twice(call: Callable[[], Any]) -> Any:
    """这些公开行情接口偶尔超时，隔一秒再试一次；还不行就照常抛出。"""
    try:
        return call()
    except Exception:
        time.sleep(1)
        return call()


def fetch_limit_down_pool(date_yyyymmdd: str, timeout: float = 8.0) -> tuple[str, list[dict[str, Any]]]:
    """分页拉取东方财富跌停股池（getTopicDTPool），返回 (qdate, pool_list)。"""
    d_clean = re.sub(r"[^0-9]", "", str(date_yyyymmdd or ""))[:8]
    if not d_clean:
        d_clean = datetime.now(BEIJING_TZ).strftime("%Y%m%d")
    return core_sentiment.fetch_push2ex_pool("getTopicDTPool", d_clean, timeout=timeout)


def _fetch_sector_page(board_type: str, offset: int, timeout: float) -> dict[str, str]:
    url = (
        "https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
        f"?board_type={board_type}&sort_type=priceRatio&direct=down&offset={offset}&count=100"
    )
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": "https://gu.qq.com/", "Connection": "close"}
    with urllib_request.urlopen(urllib_request.Request(url, headers=headers, method="GET"), timeout=timeout) as resp:
        obj = json.loads(resp.read().decode("utf-8", errors="replace"))
    rows = (obj.get("data") or {}).get("rank_list") or []
    pairs = ((str(r.get("name") or "").strip(), str(r.get("code") or "").strip()) for r in rows if isinstance(r, dict))
    return {name: code for name, code in pairs if name and re.fullmatch(r"pt\w+", code)}


def fetch_sector_codes(timeout: float = 8.0) -> dict[str, str]:
    """申万行业名 → 腾讯板块代码（二级优先，一级补缺）；取不到的部分留空。"""

    def page(args: tuple[str, int]) -> dict[str, str]:
        try:
            return _twice(lambda: _fetch_sector_page(*args, timeout=timeout))
        except Exception:
            return {}

    out: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        for part in ex.map(page, (("hy2", 0), ("hy2", 100), ("hy", 0))):
            for name, code in part.items():
                out.setdefault(name, code)
    return out


def _strip_sector_suffix(name: str) -> str:
    return re.sub(r"(?:[ⅠⅡⅢ]+|行业)$", "", str(name or "").strip())


def match_sector(hybk: str, names: Iterable[str]) -> str:
    """跌停池里的行业名常被截成 4 个字：先找同名，再去掉「Ⅱ」比，最后按最长的公共开头找。"""
    want = _strip_sector_suffix(hybk)
    pool = list(names)
    if not want:
        return ""
    if hybk in pool:
        return hybk
    stripped = [(_strip_sector_suffix(n), n) for n in pool]
    same = [n for k, n in stripped if k == want]
    if same:
        return same[0]
    close = [(min(len(k), len(want)), n) for k, n in stripped if min(len(k), len(want)) >= 2 and (k.startswith(want) or want.startswith(k))]
    if not close:
        return ""
    longest = max(size for size, _ in close)
    return min((n for size, n in close if size == longest), key=len)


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
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": "https://data.eastmoney.com/", "Connection": "close"}

    def load() -> dict[str, Any]:
        with urllib_request.urlopen(urllib_request.Request(url, headers=headers, method="GET"), timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    try:
        rows = (_twice(load).get("result") or {}).get("data") or []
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
            logger.warning("拉取 %s 龙虎榜失败：%s", sc, exc)
        return LHB_FAILED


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


def _change(new: float, old: float) -> float:
    return (new / old - 1.0) * 100.0 if old > 0 else 0.0


def _is_red(bars: list[dict[str, Any]], i: int) -> bool:
    """红K：收盘高于开盘；开盘等于收盘（一字、T 字）时看是不是比昨天收得高。"""
    bar = bars[i]
    if bar["close"] != bar["open"]:
        return bar["close"] > bar["open"]
    return i > 0 and bar["close"] > bars[i - 1]["close"]


def _find_day(bars: list[dict[str, Any]], day_iso: str) -> int | None:
    return next((i for i in range(len(bars) - 1, -1, -1) if bars[i]["date"] == day_iso), None)


def sector_trend(rows: list[list[Any]] | None, day_iso: str, days: int = 1) -> dict[str, float] | None:
    """板块在首个跌停日之前 20 个交易日的涨幅，以及 day_iso 当天的涨跌；数据不够时返回 None。"""
    bars = _parse_daily_bars(rows or [])
    at = _find_day(bars, day_iso)
    if at is None or at - days < SECTOR_DAYS:
        return None
    base = at - days
    return {
        "rise": _change(bars[base]["close"], bars[base - SECTOR_DAYS]["close"]),
        "today": _change(bars[at]["close"], bars[at - 1]["close"]),
    }


def _is_st(name: str) -> bool:
    return "ST" in name.upper() or "退" in name


def _full_code(pool_item: dict[str, Any]) -> str:
    short_code = str(pool_item.get("c") or "").strip()
    if short_code.startswith(("4", "8", "92")):
        return "bj" + short_code
    is_sh = str(pool_item.get("m") or "") == "1" or short_code.startswith("6")
    return ("sh" if is_sh else "sz") + short_code


def check_double_limit_down(
    pool_item: dict[str, Any],
    daily_rows: list[list[Any]],
    sector_rows: list[list[Any]] | None = None,
    day_iso: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """拿原文前四条逐条核对一只跌停股，返回 (核对结果, 跳过原因)，两者必有一个为空。

    checks 按原文的顺序排：ok 为 True 对上、False 不符合、None 他没给数字而且看着不像，要人来定。
    verdict 是整只票的结论：有一条不符合就是 miss，有要人定的是 ask，其余是 match。
    """
    short_code = str(pool_item.get("c") or "").strip()
    name = str(pool_item.get("n") or "").strip()
    if not short_code or not name:
        return None, "资料不全"
    if _is_st(name):
        return None, "ST"
    days = _parse_days_dt(pool_item)
    if days > LAST_DAY:
        return None, "跌停已满三天"

    bars = _parse_daily_bars(daily_rows)
    today = _find_day(bars, day_iso) if day_iso else len(bars) - 1
    if today is None:
        return None, "K线缺当天"
    prev = today - days  # 首个跌停的前一天
    if prev < RALLY_DAYS:
        return None, "K线不足"
    limit_downs = range(prev + 1, today + 1)
    if any(_change(bars[i]["close"], bars[i - 1]["close"]) > -8.8 for i in limit_downs):
        return None, "K线未跌停"
    red = next((i for i in range(prev, -1, -1) if _is_red(bars, i)), None)
    if red is None:
        return None, "前面没有红K"
    ratio = _limit_ratio(short_code)
    month_ago = max(0, prev - SECTOR_DAYS)

    # 第 1 条：板块。行业指数在跌也不判死，它炒的可能是别的概念
    sector_name = str(pool_item.get("hybk") or "").strip()
    trend = sector_trend(sector_rows, bars[today]["date"], days)
    if trend is None:
        sector_text = f"{sector_name or '行业'}走势没取到，自己看一眼"
    else:
        sector_text = f"{sector_name} 20 日 {trend['rise']:+.1f}%，跌停当天 {trend['today']:+.1f}%"
        if trend["rise"] <= 0:
            sector_text += "。板块在跌就不能选，除非它炒的是别的概念"
    sector = {"key": "sector", "label": "板块", "ok": True if trend and trend["rise"] > 0 else None, "text": sector_text}

    # 第 2 条：个股。连板他说更好，直接算强；没有连板就和他选过的票比
    rally = _change(bars[prev]["close"], min(b["close"] for b in bars[prev - RALLY_DAYS : prev + 1]))
    month = _change(bars[prev]["close"], bars[month_ago]["close"])
    limit_up = float(1 - ratio) * 100 - 0.5
    streak = longest = boards = 0
    for i in range(prev - RALLY_DAYS + 1, prev + 1):
        streak = streak + 1 if _change(bars[i]["close"], bars[i - 1]["close"]) >= limit_up else 0
        boards += streak > 0
        longest = max(longest, streak)
    falling, weak = month <= 0, longest < 2 and rally < WEAKEST_PICK
    rise_text = f"10 日涨 {rally:.0f}%，" + (f"{boards} 个涨停" + (f"，最长 {longest} 连板" if longest > 1 else "") if boards else "没有涨停")
    if falling:
        rise_text += f"。20 日 {month:+.0f}%，还在跌"
    elif weak:
        rise_text += f"。他选过的票最少也涨了 {WEAKEST_PICK}%"
    rise = {"key": "rally", "label": "个股", "ok": False if falling and weak else None if falling or weak else True, "text": rise_text, "gap": f"个股 20 日 {month:+.0f}%", "tally": "个股在跌"}

    # 第 3 条：前一天是放量红K，不能是黑K
    bar, before = bars[prev], [b["vol"] for b in bars[month_ago:prev]]
    times = bar["vol"] / (sum(before) / len(before))
    prev_pct = _change(bar["close"], bars[prev - 1]["close"])
    shadow = _change(bar["high"], bar["close"])
    is_red = _is_red(bars, prev)
    if not is_red:
        candle_text, candle_gap = f"黑K {prev_pct:+.1f}%", "前一天是黑K"
    else:
        candle_text = f"{'放量' if times >= 1 else ''}红K {prev_pct:+.1f}%，量是 20 日均量的 {times:.1f} 倍，" + (f"上影 {shadow:.1f}%" if shadow >= 0.05 else "没有上影")
        candle_gap = "前一天红K没放量"
    candle = {"key": "candle", "label": "前一天", "ok": is_red and times >= 1, "text": candle_text, "gap": candle_gap, "tally": candle_gap}

    # 第 4 条：每个跌停日的量都要小于最后一根红K的 1/3
    ratios = [bars[i]["vol"] / bars[red]["vol"] for i in limit_downs]
    worst = max(ratios)
    ratio_text = "、".join(f"{r:.2f}" for r in ratios)
    red_day = bars[red]["date"][5:].replace("-", "/")
    volume = {
        "key": "volume",
        "label": "缩量",
        "ok": worst < RED_VOL_LINE,
        "text": f"{'两天的量分别' if days == 2 else '量'}是 {red_day} 红K的 {ratio_text} 倍" + ("，不到 1/4" if worst < 1 / 4 else ""),
        "gap": f"量是红K的 {ratio_text} 倍",
        "tally": "没缩量",
    }

    checks = [sector, rise, candle, volume]
    missed = [c for c in (volume, candle, rise) if c["ok"] is False]
    unsure = [c["label"] for c in checks if c["ok"] is None]
    cur = bars[today]
    try:
        opened = max(0, int(pool_item.get("oc") or 0))
    except (TypeError, ValueError):
        opened = 0
    try:
        turnover = float(pool_item.get("hs") or 0)
    except (TypeError, ValueError):
        turnover = 0.0
    one_line = cur["high"] - cur["low"] < 1e-4
    close_p = round(cur["close"], 2)
    return {
        "code": _full_code(pool_item),
        "short_code": short_code,
        "name": name,
        "days": days,
        "close": close_p,
        "next_dt_price": _calc_limit_down_price(close_p, ratio),
        "kind": "一字跌停" if one_line else f"盘中开过 {opened} 次板" if opened else "封住后没开过",
        "verdict": "miss" if missed else "ask" if unsure else "match",
        "checks": [{k: c[k] for k in ("key", "label", "ok", "text")} for c in checks],
        "gap": "、".join(c["gap"] for c in missed),
        "misses": len(missed),
        "tally": missed[0]["tally"] if missed else "",
        "unsure": "、".join(unsure),
        "vol_ratio": round(worst, 3),
        "vol_basis": f"对比 {red_day} 红K",
        "turnover": round(turnover, 2) if math.isfinite(turnover) else 0.0,
        "streak": longest,
        "limit_days": boards,
        "sector": sector_name or "--",
        "sector_chg": None if trend is None else round(trend["today"], 2),
        "oc": opened,
        "lhb_brief": "",
        "action_hint": f"等第{'二' if days == 1 else '三'}天开板：板块在反弹、跌停板打开的时候才买，最好上午开；一直封死就不动",
    }, ""


def _report_stock(i: int, c: dict[str, Any]) -> str:
    lines = [f"{i}. {c['name']} {c['short_code']}　收盘 {c['close']:.2f}，次日跌停价 {c['next_dt_price']:.2f}，等第{'二' if c['days'] == 1 else '三'}天开板"]
    for n, check in enumerate(c["checks"], 1):
        lines.append(f"   {n} {check['label']}{'（你来定）' if check['ok'] is None else ''}：{check['text']}")
    lines.append(f"   参考，原文没有：换手 {c['turnover']:.2f}%，{c['kind']}")
    if c["lhb_brief"]:
        lines.append(f"   近7日龙虎榜：{c['lhb_brief']}")
    return "\n".join(lines)


def _build_report(result: dict[str, Any]) -> str:
    full, ask, others = result["candidates"], result["to_judge"], result["others"]
    unread = [c["name"] for c in others if c.get("unread")]
    day = result["date"][5:].replace("-", "/")
    lines = [
        f"【缩量双跌停·{day}】" + (f"符合 {len(full)} 只" if full else "没有符合的"),
        f"跌停池 {result['pool_total']} 只，按阿狼主楼原文逐条核对。",
    ]
    if result["partial_day"]:
        lines.append("还没收盘，今天的量没走完，缩量看着会比实际好，收盘后再看一遍。")
    if result["sentiment"].get("ok") and result["sentiment"].get("summary"):
        lines.append(f"短线生态：{result['sentiment']['summary']}")
    for title, group in (("符合", full), ("你来定，标出来的那条程序判不了，其余都对上了", ask)):
        if not group:
            continue
        lines.append(f"\n{title}")
        lines += [_report_stock(i, c) for i, c in enumerate(group[:LISTED], 1)]
        if len(group) > LISTED:
            lines.append(f"另有 {len(group) - LISTED} 只，在网页「盘面」里看")
    if unread:
        lines.append(f"\n日K没取到，没核对，自己看一眼：{'、'.join(unread[:LISTED])}{'等' if len(unread) > LISTED else ''}")
    if full or ask:
        lines.append("\n怎么做，他的原话")
        lines += [f"{label}：{text}" for label, text in PLAYBOOK]
    if result["rejected"]:
        lines.append("\n不符合：" + "、".join(f"{k} {n} 只" for k, n in result["rejected"].items()))
        if others:
            lines.append("每只差在哪，网页「盘面」里有。")
    lines.append("\n这是边缘打野模块，不计入主仓权限。只做机械核对，不构成投资建议。")
    return "\n".join(lines)


def method_notes() -> list[dict[str, Any]]:
    """把原文六条和他后来补的话整理成发言的样子，问 AI 时一起给它，免得它自己编条件。"""
    said = [f"双跌停战法原文第 {i} 条：{text}" for i, text in enumerate(ORIGINAL, 1)]
    said += [f"双跌停补充（{label}）：「{line}」" for label, text in PLAYBOOK for line in re.findall(r"「([^」]+)」", text) if line not in ORIGINAL]
    return [{"lou": "主楼", "post_date": "", "body_text": text} for text in said]


def run_double_limit_down_screen(
    cfg: dict[str, Any],
    logger: logging.Logger,
    date_yyyymmdd: str = "",
    now_bj: datetime | None = None,
) -> dict[str, Any]:
    """拿全市场跌停池逐只核对「双跌停战法」原文，并生成手机上能直接看的报告。"""
    ref_now = now_bj or datetime.now(BEIJING_TZ)
    s_cfg = dict(default_screener_config())
    if isinstance(cfg.get("screener"), dict):
        s_cfg.update(cfg["screener"])

    today_yyyymmdd = ref_now.strftime("%Y%m%d")
    d_req = re.sub(r"[^0-9]", "", str(date_yyyymmdd or ""))[:8] or today_yyyymmdd
    qdate, pool = _twice(lambda: fetch_limit_down_pool(d_req, timeout=8.0))
    eff_yyyymmdd = (qdate if len(qdate) == 8 else d_req) if not date_yyyymmdd else d_req
    target_iso = f"{eff_yyyymmdd[:4]}-{eff_yyyymmdd[4:6]}-{eff_yyyymmdd[6:8]}"
    is_historical = bool(date_yyyymmdd and eff_yyyymmdd < today_yyyymmdd)

    # 往前要 20 日均量、20 日板块涨幅，再加最多两个跌停日；补看过去某天时把中间隔的天数也算上
    kline_count = 30
    if is_historical:
        try:
            gap = (ref_now.date() - datetime.strptime(eff_yyyymmdd, "%Y%m%d").date()).days
            kline_count = max(30, min(240, gap + 30))
        except ValueError:
            kline_count = 60

    def _safe(what: str, call: Callable[[], Any], fallback: Any) -> Any:
        try:
            return call()
        except Exception as exc:
            logger.warning("双跌停筛选取%s失败：%s", what, exc)
            return fallback

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_codes = ex.submit(_safe, "板块代码", fetch_sector_codes, {})
        f_sent = None
        if not is_historical:
            f_sent = ex.submit(
                _safe, "短线生态", lambda: core_sentiment.fetch_market_sentiment(eff_yyyymmdd, 6.0, (qdate, pool)), {}
            )
        sector_codes = f_codes.result() or {}
        sentiment_info = (f_sent.result() if f_sent else None) or {}

    rejected: dict[str, int] = {}

    def _reject(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    # 光看名字和天数就能排除的，不用拉 K 线
    to_check: list[dict[str, Any]] = []
    for item in pool:
        if _is_st(str(item.get("n") or "")):
            _reject("ST")
        elif _parse_days_dt(item) > LAST_DAY:
            _reject("跌停已满三天")
        else:
            to_check.append(item)

    sector_of = {id(i): sector_codes.get(match_sector(str(i.get("hybk") or "").strip(), sector_codes), "") for i in to_check}
    wanted = list(dict.fromkeys([_full_code(i) for i in to_check] + [c for c in sector_of.values() if c]))
    bars_of: dict[str, list[list[Any]] | None] = {}

    def _daily(code: str) -> list[list[Any]] | None:
        return _safe(f" {code} 日K", lambda: _twice(lambda: sentinel.fetch_daily_kline(code, count=kline_count, timeout=6.0)), None)

    if wanted:
        with ThreadPoolExecutor(max_workers=min(6, len(wanted))) as ex:
            bars_of = dict(zip(wanted, ex.map(_daily, wanted)))

    groups: dict[str, list[dict[str, Any]]] = {"match": [], "ask": [], "miss": []}
    unread: list[dict[str, Any]] = []
    for item in to_check:
        rows = bars_of.get(_full_code(item))
        if not rows:
            _reject("日K没取到")
            code = str(item.get("c") or "")
            unread.append({"name": str(item.get("n") or code), "short_code": code, "days": _parse_days_dt(item), "gap": "日K没取到，没核对", "unread": True})
            continue
        found, skipped = check_double_limit_down(item, rows, bars_of.get(sector_of[id(item)]), target_iso)
        if found is None:
            _reject(skipped)
            continue
        groups[found["verdict"]].append(found)
        if found["verdict"] == "miss":
            _reject(found["tally"])
    full, ask, others = groups["match"], groups["ask"], groups["miss"]
    for group in (full, ask, others):
        group.sort(key=lambda c: (c["misses"], c["vol_ratio"]))

    listed = full + ask
    if bool(s_cfg.get("include_lhb", True)) and listed:
        with ThreadPoolExecutor(max_workers=min(4, len(listed))) as ex:
            briefs = ex.map(lambda c: fetch_stock_lhb_brief(c["short_code"], target_iso, 7, 6.0, logger), listed)
            for c, brief in zip(listed, briefs):
                c["lhb_brief"] = brief

    result = {
        "module": "edge_double_limit_down",
        "module_note": "边缘打野模块（固定小仓不贪，不污染主趋势仓位权限）",
        "date": target_iso,
        "generated_at": ref_now.strftime("%Y-%m-%d %H:%M:%S"),
        "partial_day": target_iso == ref_now.strftime("%Y-%m-%d") and ref_now.hour < 15,
        "pool_total": len(pool),
        "candidates": full,
        "to_judge": ask,
        "others": unread + [{k: c[k] for k in ("name", "short_code", "days", "gap")} for c in others],
        "rejected": dict(sorted(rejected.items(), key=lambda kv: -kv[1])),
        "sector_ok": bool(sector_codes),
        "sentiment": sentiment_info,
        "original": list(ORIGINAL),
        "playbook": [list(p) for p in PLAYBOOK],
        "basis": list(BASIS),
    }
    result["report_text"] = _build_report(result)
    return result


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
    ask = result.get("to_judge") or []
    if should_push and (cands or ask or force or bool(s_cfg.get("push_when_empty", True))):
        if notify_fn is None:
            import watcher as _watcher

            notify_fn = _watcher.send_notifications
        tid = int(cfg.get("tid", 47288722))
        url = f"https://bbs.nga.cn/read.php?tid={tid}&page=e"
        parts = [
            f"{label} {len(group)} 只：{'、'.join(c['name'] for c in group[:3])}{' 等' if len(group) > 3 else ''}"
            for label, group in (("符合", cands), ("你来定", ask))
            if group
        ]
        title = f"[缩量双跌停·{result['date'][5:]}] {'；'.join(parts) or '没有符合的'}"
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
