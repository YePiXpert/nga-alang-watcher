"""云端大脑窗口各页的富文本（不依赖 Qt，纯字符串，便于测试）。

外来文字一律先转义再拼接；链接只允许 NGA 站内地址和窗口自己的动作：

- ``tab:<页>#<锚点>``：切到另一页，并滚到对应的发言；
- ``fold:<名称>``：展开或收起一段。

Qt 富文本只支持一小部分 CSS：块元素没有边框，行距以字体自然行高为 100%，所以分隔线画在
表格单元格上，行距只略微放大。
"""

from __future__ import annotations

from dataclasses import dataclass
import html
import re
from typing import Any, Dict, Iterable, List, Sequence
from urllib.parse import urlparse

from core.ai_text import parse_ai_blocks

from app import hub_model as model

_LINK_HOSTS = ("nga.cn", "ngabbs.com", "nga.178.com")
# Qt 会把全角空格当普通空白合并掉，间隔要用不换行空格；表格后面的块元素上边距也不生效，要垫一行
SEP = "&nbsp;&nbsp; "
GAP = "<p style='font-size:5px;margin:0'>&nbsp;</p>"
QUOTE_CHARS = 90


@dataclass(frozen=True)
class Ink:
    """富文本用到的颜色，全部是不透明的 #rrggbb。"""

    t1: str
    t2: str
    t3: str
    line: str
    accent: str
    warn: str
    up: str
    down: str
    block: str


def esc(value: Any) -> str:
    return html.escape(str("" if value is None else value))


def lines(value: Any) -> str:
    """多行文字：转义并保留换行，连续空行并成一个。"""
    return re.sub(r"\n{3,}", "\n\n", esc(str(value or "").strip())).replace("\n", "<br>")


def nga_url(url: Any) -> str:
    """只放行 NGA 的 http(s) 地址，其他一律返回空串。"""
    u = str(url or "").strip()
    try:
        p = urlparse(u)
        host = (p.hostname or "").lower()
    except ValueError:
        return ""
    if p.scheme not in ("http", "https"):
        return ""
    return u if any(host == h or host.endswith("." + h) for h in _LINK_HOSTS) else ""


def style_sheet(ink: Ink) -> str:
    return f"""
    a {{ color: {ink.accent}; text-decoration: none; }}
    td.row {{ border-bottom: 1px solid {ink.line}; padding: 9px 0 10px 0; }}
    td.last {{ padding: 9px 0 10px 0; }}
    td.day {{ padding: 12px 0 2px 0; font-weight: 600; }}
    td.k {{ color: {ink.t2}; padding: 2px 0; }}
    td.v {{ padding: 2px 0; }}
    td.mark {{ color: {ink.t2}; }}
    td.block {{ background-color: {ink.block}; padding: 9px 11px 10px 11px; }}
    .when {{ color: {ink.t2}; font-size: 12px; }}
    .meta {{ color: {ink.t2}; font-size: 12px; }}
    .snap {{ color: {ink.t2}; font-size: 12px; margin-top: 4px; }}
    .quote {{ color: {ink.t2}; font-size: 13px; margin-top: 2px; }}
    .body {{ line-height: 113%; margin-top: 2px; }}
    .sub {{ color: {ink.t2}; font-size: 13px; line-height: 111%; margin-top: 2px; }}
    .doc {{ line-height: 114%; margin-top: 5px; }}
    .kind {{ color: {ink.accent}; }}
    .warn {{ color: {ink.warn}; }}
    .up {{ color: {ink.up}; }}
    .down {{ color: {ink.down}; }}
    .h {{ font-weight: 600; font-size: 15px; margin-top: 15px; }}
    .h0 {{ font-weight: 600; font-size: 15px; }}
    """


def _table(rows: Iterable[str]) -> str:
    return "<table width='100%' cellspacing='0' cellpadding='0'>" + "".join(rows) + "</table>"


def empty(text: str) -> str:
    return f"<p class='sub'>{esc(text)}</p>"


def _rows(items: Sequence[Dict[str, str]], today: str) -> str:
    """两列：左边时间，右边内容；换日时插一行日期。每条带锚点，便于定位和保持阅读位置。"""
    out: List[str] = []
    day = ""
    for i, it in enumerate(items):
        if it["day"] != day:
            day = it["day"]
            if day and not (i == 0 and day[:10] == today[:10]):
                out.append(f"<tr><td class='day' colspan='2'>{esc(model.day_name(day, today))}</td></tr>")
        cls = "last" if i == len(items) - 1 else "row"
        out.append(
            f"<tr><td class='{cls}' width='46'><a name='{esc(it['anchor'])}'></a><span class='when'>{esc(it['time'])}</span></td>"
            f"<td class='{cls}'>{it['html']}</td></tr>"
        )
    return _table(out)


# ---------------------------------------------------------------- AI 文本


def document(text: Any) -> str:
    """AI 长文：小标题、段落、列表；第一个小标题不留上边距。"""
    out: List[str] = []
    for i, b in enumerate(parse_ai_blocks(text)):
        body = esc(b.get("text"))
        lead = f"<b>{esc(b['lead'])}</b>{SEP}" if b.get("lead") else ""
        kind = b["type"]
        if kind == "h":
            out.append(f"<div class='{'h' if i else 'h0'}'>{body}</div>")
        elif kind == "li":
            out.append(
                "<table cellspacing='0' cellpadding='0'><tr>"
                f"<td class='mark' width='20'><div class='doc'>{esc(b.get('mark') or '•')}</div></td>"
                f"<td><div class='doc'>{lead}{body}</div></td></tr></table>"
            )
        elif kind == "note":
            out.append(f"<div class='sub'>{body}</div>")
        else:
            out.append(f"<div class='doc'>{lead}{body}</div>")
    return "".join(out)


# ---------------------------------------------------------------- 各页


def events_page(events: Any, today: str, stealth: bool = False) -> str:
    items = model.event_items(events, stealth=stealth)
    if not items:
        return empty("还没有消息。盘中信号、阿狼发言、全楼高赞和晚间复盘都会出现在这里。")
    rows = []
    for i, ev in enumerate(items):
        more = ""
        if ev.tab:
            anchor = f"#p{ev.pid}" if ev.pid and ev.tab in ("alang", "crowd") else ""
            more = f" <a href='tab:{ev.tab}{anchor}'>看全文</a>"
        parts = [f"<div><span class='{'warn' if ev.strong else 'kind'}'>{esc(ev.kind)}</span>{SEP}<b>{esc(ev.title)}</b></div>"]
        if ev.body or more:
            parts.append(f"<div class='sub'>{lines(ev.body)}{more}</div>")
        if ev.ai:
            parts.append(f"<div class='body'><span class='kind'>AI</span>{SEP}{lines(ev.ai)}</div>")
        rows.append({"day": ev.day, "time": ev.time, "anchor": f"e{i}", "html": "".join(parts)})
    return _rows(rows, today)


def _post(p: Dict[str, Any], meta: Sequence[str]) -> str:
    link = nga_url(p.get("url"))
    bits = [m for m in meta if m]
    if link:
        bits.append(f"<a href='{esc(link)}'>原帖</a>")
    out = [f"<div class='meta'>{SEP.join(bits)}</div>"]
    quote = " ".join(str(p.get("quote_text") or "").split())
    if quote:
        quote = quote if len(quote) <= QUOTE_CHARS else quote[:QUOTE_CHARS].rstrip() + "…"
        out.append(f"<div class='quote'>回复 {esc(p.get('quote_author') or '楼友')}：{esc(quote)}</div>")
    images = [nga_url(u) for u in (p.get("image_urls") or []) if isinstance(u, str)]
    images = [u for u in images if u]
    body = str(p.get("body_text") or "")
    if images:
        body = re.sub(r"\s*\[图片\]\s*", "\n", body)
    if body.strip():
        out.append(f"<div class='body'>{lines(body)}</div>")
    if images:
        links = SEP.join(f"<a href='{esc(u)}'>图片{'' if len(images) == 1 else f' {n}'}</a>" for n, u in enumerate(images, 1))
        out.append(f"<div class='meta'>{links}</div>")
    return "".join(out)


def _post_row(p: Dict[str, Any], body: str) -> Dict[str, str]:
    ts = str(p.get("post_date") or "")
    return {"day": ts[:10], "time": ts[11:16], "anchor": f"p{int(model.number(p.get('pid')) or 0)}", "html": body}


def alang_page(posts: Any, today: str, limit: int = 25) -> str:
    rows = []
    for p in model.dict_list(posts)[:limit]:
        cat = str(p.get("category") or "")
        meta = [
            f"#{esc(p.get('lou', ''))}",
            f"<span class='warn'>{esc(cat)}</span>" if "重点" in cat else esc(cat),
            "已编辑" if p.get("is_edited") else "",
        ]
        snap = str(p.get("market_snapshot") or "").strip()
        rows.append(_post_row(p, _post(p, meta) + (f"<div class='snap'>{esc(snap)}</div>" if snap else "")))
    return _rows(rows, today) if rows else empty("还没有抓到阿狼的发言。")


def crowd_page(posts: Any, summary: Any, digest: Any, today: str, expanded: bool = False, limit: int = 45) -> str:
    out: List[str] = []
    topics = model.hot_topics(summary)
    if topics:
        out.append(f"<div class='sub'>{SEP.join(f'<b>{esc(name)}</b> {n}' for name, n in topics)}</div>")
    d = model.as_dict(digest)
    content = str(d.get("content") or "").strip()
    if content:
        blocks = parse_ai_blocks(content)
        head = f"<span class='meta'>AI 解读{SEP}{esc(model.when(d.get('generated_at'), today))}</span>"
        if expanded or len(blocks) <= 1:
            text = document(content)
            toggle = "<div class='doc'><a href='fold:digest'>收起</a></div>" if len(blocks) > 1 else ""
        else:
            first = blocks[0]
            lead = f"<b>{esc(first['lead'])}</b>{SEP}" if first.get("lead") else ""
            text = f"<div class='doc'>{lead}{esc(first.get('text'))} <a href='fold:digest'>展开全文</a></div>"
            toggle = ""
        out.append(GAP if topics else "")
        out.append(_table([f"<tr><td class='block'>{head}{text}{toggle}</td></tr>"]))
    rows = []
    for p in model.dict_list(posts)[:limit]:
        score = int(model.number(p.get("score")) or 0)
        role = str(p.get("role") or "")
        meta = [
            f"<b>{esc(p.get('author_name') or 'UID ' + str(p.get('author_id', '')))}</b>",
            f"#{esc(p.get('lou', ''))}",
            "<span class='kind'>关注</span>" if role == "watch" else "",
            f"<span class='warn'>{score} 赞</span>" if score > 0 else "",
        ]
        rows.append(_post_row(p, _post(p, meta)))
    out.append(_rows(rows, today) if rows else empty("还没有全楼发言。交易时段会自动抓取，也可以点「刷新」。"))
    return "".join(out)


def _stock_rows(items: List[Dict[str, Any]]) -> str:
    """一只票一格：名字和价格在上，原文前四条逐行核对，要人来定的那条用提醒色。"""
    rows = []
    for i, c in enumerate(items):
        close, floor, turnover = (model.number(c.get(k)) for k in ("close", "next_dt_price", "turnover"))
        days = model.number(c.get("days"))
        when = f"{SEP}<span class='kind'>等第{'三' if days == 2 else '二'}天开板</span>" if days else ""
        code = c.get("short_code") or str(c.get("code") or "")[-6:]
        checks = "".join(
            f"<div class='{'warn' if k.get('ok', True) is None else 'sub'}'>{n} {esc(k.get('label'))}{'（你来定）' if k.get('ok', True) is None else ''}：{esc(k.get('text'))}</div>"
            for n, k in enumerate(model.dict_list(c.get("checks")), 1)
        )
        facts = [f"换手 {turnover:.2f}%" if turnover is not None else "", str(c.get("kind") or "")]
        extra = ["参考，原文没有：" + "，".join(x for x in facts if x) if any(facts) else "", f"近 7 日龙虎榜：{c['lhb_brief']}" if c.get("lhb_brief") else ""]
        rows.append(
            f"<tr><td class='{'last' if i == len(items) - 1 else 'row'}'>"
            f"<div><b>{esc(c.get('name'))}</b>{SEP}<span class='meta'>{esc(code)}</span>{when}</div>"
            f"<div class='body'>收盘 {'--' if close is None else f'{close:.2f}'}，次日跌停价 {'--' if floor is None else f'{floor:.2f}'}</div>"
            + checks
            + "".join(f"<div class='sub'>{esc(x)}</div>" for x in extra if x)
            + "</td></tr>"
        )
    return _table(rows)


def screener_page(scr: Any) -> str:
    r = model.as_dict(scr)
    if not r.get("generated_at") and not r.get("report_text"):
        return empty("还没有筛选结果。交易日 20:05 自动筛选，也可以点「立即筛选」。")
    full, ask, others = (model.dict_list(r.get(k)) for k in ("candidates", "to_judge", "others"))
    unread = [str(c.get("name") or "") for c in others if c.get("unread")]
    pool = int(model.number(r.get("pool_total")) or 0)
    verdict = (f"符合 {len(full)} 只" if full else "没有符合的") + (f"，要你定 {len(ask)} 只" if ask else "")
    out = [f"<div class='h0'>跌停池 {pool} 只，{verdict}</div>"]
    if not full and not ask and not unread:
        out.append("<div class='body'>次日不用盯。</div>")
    if unread:
        out.append(f"<div class='warn'>日K没取到，没核对，自己看一眼：{esc('、'.join(unread))}</div>")
    if r.get("partial_day"):
        out.append("<div class='warn'>还没收盘，今天的量没走完，缩量看着会比实际好，收盘后再看一遍。</div>")
    env = str(model.as_dict(r.get("sentiment")).get("summary") or "")
    if env:
        out.append(f"<div class='sub'>{esc(env)}</div>")
    for title, items, note in (("符合", full, ""), ("你来定", ask, "标出来的那条程序判不了，你看过再决定。其余几条都对上了。")):
        if items:
            out.append(f"{GAP}<div class='h'>{title} {len(items)} 只</div>" + (f"<div class='sub'>{note}</div>" if note else "") + _stock_rows(items))
    playbook = [x for x in (r.get("playbook") or []) if isinstance(x, (list, tuple)) and len(x) == 2]
    if (full or ask) and playbook:
        out.append(f"{GAP}<div class='h'>怎么做，他的原话</div>{pairs(playbook, 40)}")
    if others:
        out.append(f"{GAP}<div class='h'>没列出来的 {len(others)} 只，各差在哪</div>")
        out.append(pairs([(c.get("name"), c.get("gap")) for c in others], 84))
    rejected = sorted(model.as_dict(r.get("rejected")).items(), key=lambda kv: -(model.number(kv[1]) or 0))
    if rejected:
        tally = "，".join(f"{esc(k)} {int(model.number(n) or 0)} 只" for k, n in rejected)
        out.append(f"{GAP}<div class='h'>不符合的原因</div><div class='sub'>{tally}</div>")
    if not full and not ask and not rejected and r.get("report_text"):
        out.append(f"<div class='body'>{lines(r['report_text'])}</div>")
    original = [str(x) for x in (r.get("original") or []) if x]
    if original:
        out.append(f"{GAP}<div class='h'>阿狼的原文</div>" + "".join(f"<div class='sub'>{n}　{esc(x)}</div>" for n, x in enumerate(original, 1)))
    basis = [str(x) for x in (r.get("basis") or []) if x]
    if basis:
        out.append(f"{GAP}<div class='h'>程序怎么判的</div>" + "".join(f"<div class='sub'>{esc(x)}</div>" for x in basis))
    out.append(f"{GAP}<div class='sub'>边缘打野模块，不计入主仓权限。只做机械核对，不构成投资建议。</div>")
    return "".join(out)


def nightly_page(review: Any) -> str:
    content = str(model.as_dict(review).get("content") or "").strip()
    return document(content) if content else empty("还没有复盘。交易日 20:30 自动生成，也可以点「立即生成」。")


def ask_page(history: Sequence[Dict[str, Any]]) -> str:
    """问答记录，最新的在最下面（和输入框挨着）。"""
    if not history:
        return empty("直接提问，会结合实时行情、你的持仓和阿狼近 5 日发言来回答。上面三个是常问的，点一下就发。")
    out = []
    for i, item in enumerate(history):
        q = (GAP if i else "") + _table([f"<tr><td class='block'><a name='q{i}'></a><b>{esc(item.get('q'))}</b></td></tr>"])
        if item.get("error"):
            out.append(f"{q}{GAP}<div class='warn'>{esc(item['error'])}</div>")
        elif item.get("a"):
            foot = f"<div class='meta'>{esc(item['model'])}</div>" if item.get("model") else ""
            out.append(q + GAP + document(item["a"]) + foot)
        else:
            out.append(f"{q}{GAP}<div class='sub'>正在分析盘面与近几日发言…</div>")
    return "".join(out)


def pairs(rows: Iterable[Sequence[Any]], key_width: int) -> str:
    """「名称 — 内容」两列小表；第三个值为真时内容用提醒色。"""
    out = []
    for name, text, *flag in rows:
        value = f"<span class='warn'>{esc(text)}</span>" if any(flag) else esc(text)
        out.append(f"<tr><td class='k' width='{key_width}'>{esc(name)}</td><td class='v'>{value}</td></tr>")
    return _table(out)
