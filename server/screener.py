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

# 条件照阿狼主楼「狼大焚诀 · 双跌停战法」原文。原文给了数字的直接用；没给数字的（标 *）拿他举例、点名或买过的
# 10 只票去量（2025-11 至 2026-06 的真实日 K，见 tests/fixtures/double_limit_down.json），取比它们都宽的整数。
RED_VOL_LINE = 1 / 3  # 缩量跌停的量能要小于最后一根红K的 1/3，甚至是 1/4，越小越好
RED_VOL_CAP = 1 / 2  # * 他买过的圣阳股份是 0.49；0.51 的一鸣食品，他回「你这不符合」
RALLY_DAYS = 10  # * 个股近期有一波强势上涨，如果是连板行情更好
RALLY_PCT = 30.0  # * 那 10 只里涨得最少的，10 日也有 38%
SECTOR_DAYS = 20  # * 近期内板块曾经走出上涨行情，不能选下跌行情的板块；只有行业指数可查，炒概念的会误判
LAST_DAY = 2  # 第二天或第三天的打开跌停板的时候买入，所以只看第一、第二个跌停日
VOLUME_DAYS = 20  # * 前一天是放量红K：不低于 20 日均量
LISTED = 8  # 推送里每组最多逐只列几只，其余只报数
LHB_FAILED = "这次没取到"  # 不能留空，留空的意思是近期没上过榜

# 原文第五、六条要人盯盘，连同他后来补的几句，一字不改地跟在名单后面
PLAYBOOK = (
    ("买", "「第二天或第三天的打开跌停板的时候买入」「最好上午开板 证明资金比较急切」「如果板块都没反弹 那就没有达到条件」"),
    ("卖", "「当板块龙头持续反弹时持有」「第一笔减仓在最近的一根上方压力均线或者第二根黑K的一半跌幅，第二笔是如果板块龙头遇阻停止反弹则个股清仓」"),
    ("分寸", "「不要买太多了 这种吃一口就行」「本来也就是吃5%而已」「这种东西追就是死 大仓位博弈也是死」「超过三个不解封……这种我不参与」"),
)
BASIS = (
    "条件出自阿狼主楼「双跌停战法」原文。换手率和板块当天的涨跌，原文没有要求，只列出来给你参考。",
    "原文没给数字的地方，拿他举例、点名或买过的 10 只票去量，取得比它们都宽："
    "强势上涨算 10 日涨 30% 以上（那 10 只最少也有 38%），放量算不低于 20 日均量。",
    "板块走强算行业指数 20 日是涨的。他举例的龙州股份炒的是概念，当时行业指数也在跌，所以这条没对上时，去看它炒的那个概念。",
    "只看主板、不看 ST，是这个工具自己的设定，原文没提。",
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


def _calc_limit_down_price(close_p: float) -> float:
    """按 A 股交易所规则（ROUND_HALF_UP 四舍五入到分）计算次日 10% 跌停价。"""
    val = (Decimal(f"{close_p:.2f}") * Decimal("0.90")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(val)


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


def _is_main_board(short_code: str, name: str) -> bool:
    return "ST" not in name.upper() and "退" not in name and not short_code.startswith(("30", "68", "4", "8", "9"))


def _full_code(pool_item: dict[str, Any]) -> str:
    short_code = str(pool_item.get("c") or "").strip()
    is_sh = str(pool_item.get("m") or "") == "1" or short_code.startswith("6")
    return ("sh" if is_sh else "sz") + short_code


def check_double_limit_down(
    pool_item: dict[str, Any],
    daily_rows: list[list[Any]],
    sector_rows: list[list[Any]] | None = None,
    day_iso: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """拿原文前四条核对一只跌停股，返回 (核对结果, 跳过原因)，两者必有一个为空。

    结果里的 checks 是四条各自的结论和实际数字：ok 为 True 对上、False 没对上、None 没取到数据。
    shrunk 为 False 表示根本谈不上缩量，其余条件再好也不列。
    """
    short_code = str(pool_item.get("c") or "").strip()
    name = str(pool_item.get("n") or "").strip()
    if not short_code or not name or not _is_main_board(short_code, name):
        return None, "ST/非主板"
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

    ratios = [bars[i]["vol"] / bars[red]["vol"] for i in limit_downs]
    worst = max(ratios)
    ratio_text = "、".join(f"{r:.2f}" for r in ratios)
    red_day = bars[red]["date"][5:].replace("-", "/")
    volume = {
        "key": "volume",
        "label": "缩量",
        "ok": worst < RED_VOL_LINE,
        "text": f"{'两天的量分别' if days == 2 else '量'}是 {red_day} 红K的 {ratio_text} 倍",
        "brief": f"量是红K的 {ratio_text} 倍",
    }
    if not volume["ok"]:
        volume["text"] += "，要小于 1/3"

    prev_pct = _change(bars[prev]["close"], bars[prev - 1]["close"])
    before = [b["vol"] for b in bars[max(0, prev - VOLUME_DAYS) : prev]]
    times = bars[prev]["vol"] / (sum(before) / len(before))
    if not _is_red(bars, prev):
        candle_ok, candle_text, candle_brief = False, f"黑K {prev_pct:+.1f}%，不能是黑K", "前一天是黑K"
    else:
        candle_ok = times >= 1.0
        candle_text = f"红K {prev_pct:+.1f}%，量是 20 日均量的 {times:.1f} 倍" + ("" if candle_ok else "，没放量")
        candle_brief = "前一天红K没放量"
    candle = {"key": "candle", "label": "前一天", "ok": candle_ok, "text": candle_text, "brief": candle_brief}

    rally = _change(bars[prev]["close"], min(b["close"] for b in bars[prev - RALLY_DAYS : prev + 1]))
    streak = longest = boards = 0
    for i in range(prev - RALLY_DAYS + 1, prev + 1):
        streak = streak + 1 if _change(bars[i]["close"], bars[i - 1]["close"]) >= 9.5 else 0
        boards += streak > 0
        longest = max(longest, streak)
    board_text = f"{boards} 个涨停" + (f"，最长 {longest} 连板" if longest > 1 else "") if boards else "没有涨停"
    rise = {
        "key": "rally",
        "label": "个股",
        "ok": rally >= RALLY_PCT,
        "text": f"10 日{'' if rally >= RALLY_PCT else '只'}涨 {rally:.0f}%，{board_text}",
        "brief": f"10 日只涨 {rally:.0f}%",
    }

    sector_name = str(pool_item.get("hybk") or "").strip()
    trend = sector_trend(sector_rows, bars[today]["date"], days)
    if trend is None:
        sector_text = f"{sector_name or '行业'}走势没取到，自己看一眼"
    else:
        sector_text = f"{sector_name} 20 日 {trend['rise']:+.1f}%，跌停当天 {trend['today']:+.1f}%"
        if trend["rise"] <= 0:
            sector_text += "；要是炒的是别的概念，以那个概念为准"
    sector = {
        "key": "sector",
        "label": "板块",
        "ok": None if trend is None else trend["rise"] > 0,
        "text": sector_text,
        "brief": "" if trend is None else f"板块 20 日 {trend['rise']:+.1f}%",
    }

    checks = [volume, candle, rise, sector]
    missed = [c for c in checks if c["ok"] is False]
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
        "next_dt_price": _calc_limit_down_price(close_p),
        "kind": "一字跌停" if one_line else f"盘中开过 {opened} 次板" if opened else "封住后没开过",
        "checks": checks,
        "misses": len(missed),
        "shrunk": worst < RED_VOL_CAP,
        "reason": missed[0]["label"] if missed else "",
        "gap": "、".join(c["brief"] for c in missed),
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
    for check in sorted(c["checks"], key=lambda x: x["ok"] is not False):
        lines.append(f"   {'差在' if check['ok'] is False else ''}{check['label']}：{check['text']}")
    lines.append(f"   参考：换手 {c['turnover']:.2f}%，{c['kind']}")
    if c["lhb_brief"]:
        lines.append(f"   近7日龙虎榜：{c['lhb_brief']}")
    return "\n".join(lines)


def _build_report(result: dict[str, Any]) -> str:
    full, near = result["candidates"], result["near_misses"]
    day = result["date"][5:].replace("-", "/")
    lines = [
        f"【缩量双跌停·{day}】四条都对上 {len(full)} 只，差一条 {len(near)} 只",
        f"跌停池 {result['pool_total']} 只，照阿狼原文逐条核对，剩下的你自己筛。",
    ]
    if result["partial_day"]:
        lines.append("还没收盘，今天的量没走完，缩量看着会比实际好，收盘后再看一遍。")
    if result["sentiment"].get("ok") and result["sentiment"].get("summary"):
        lines.append(f"短线生态：{result['sentiment']['summary']}")
    for title, group in (("四条都对上", full), ("差一条", near)):
        if not group:
            continue
        lines.append(f"\n{title}")
        lines += [_report_stock(i, c) for i, c in enumerate(group[:LISTED], 1)]
        if len(group) > LISTED:
            lines.append(f"另有 {len(group) - LISTED} 只，在网页「盘面」里看")
    unread = [c["name"] for c in result["others"] if c["shrunk"] is None]
    if unread:
        lines.append(f"\n日K没取到，没核对，自己看一眼：{'、'.join(unread[:LISTED])}{'等' if len(unread) > LISTED else ''}")
    spare = [c["name"] for c in result["others"] if c["shrunk"]]
    if spare:
        lines.append(f"\n差两条以上，只报名字：{'、'.join(spare[:LISTED])}{'等' if len(spare) > LISTED else ''}")
    if full or near:
        lines.append("\n怎么做，他的原话")
        lines += [f"{label}：{text}" for label, text in PLAYBOOK]
    else:
        lines.append("\n没有四条全对上的，也没有只差一条的" + ("。" if unread else "，次日不用盯。"))
    if result["rejected"]:
        lines.append("\n没列出来：" + "、".join(f"{k} {n} 只" for k, n in result["rejected"].items()))
        if result["others"]:
            lines.append("每只差在哪，网页「盘面」里有。")
    lines.append("\n这是边缘打野模块，不计入主仓权限。只做机械核对，不构成投资建议。")
    return "\n".join(lines)


def run_double_limit_down_screen(
    cfg: dict[str, Any],
    logger: logging.Logger,
    date_yyyymmdd: str = "",
    now_bj: datetime | None = None,
) -> dict[str, Any]:
    """拿全市场跌停池逐只核对「双跌停战法」前四条，并生成手机上能直接看的报告。"""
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
        if not _is_main_board(str(item.get("c") or "").strip(), str(item.get("n") or "").strip()):
            _reject("ST/非主板")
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

    full: list[dict[str, Any]] = []
    near: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    unread: list[dict[str, Any]] = []
    for item in to_check:
        rows = bars_of.get(_full_code(item))
        if not rows:
            _reject("日K没取到")
            code = str(item.get("c") or "")
            unread.append({"name": str(item.get("n") or code), "short_code": code, "days": _parse_days_dt(item), "shrunk": None, "gap": "日K没取到，没核对"})
            continue
        found, skipped = check_double_limit_down(item, rows, bars_of.get(sector_of[id(item)]), target_iso)
        if found is None:
            _reject(skipped)
        elif found["shrunk"] and found["misses"] <= 1:
            (near if found["misses"] else full).append(found)
        else:
            _reject("差两条以上" if found["shrunk"] else "没缩量")
            others.append(found)
    for group in (full, near, others):
        group.sort(key=lambda c: (not c["shrunk"], c["misses"], c["vol_ratio"]))

    listed = full + near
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
        "near_misses": near,
        "others": unread + [{k: c[k] for k in ("name", "short_code", "days", "shrunk", "gap")} for c in others],
        "rejected": dict(sorted(rejected.items(), key=lambda kv: -kv[1])),
        "sector_ok": bool(sector_codes),
        "sentiment": sentiment_info,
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
    near = result.get("near_misses") or []
    if should_push and (cands or near or force or bool(s_cfg.get("push_when_empty", True))):
        if notify_fn is None:
            import watcher as _watcher

            notify_fn = _watcher.send_notifications
        tid = int(cfg.get("tid", 47288722))
        url = f"https://bbs.nga.cn/read.php?tid={tid}&page=e"
        parts = [
            f"{label} {len(group)} 只：{'、'.join(c['name'] for c in group[:3])}{' 等' if len(group) > 3 else ''}"
            for label, group in (("对上", cands), ("差一条", near))
            if group
        ]
        title = f"[双跌停筛选·{result['date'][5:]}] {'；'.join(parts) or '没有对得上的'}"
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
