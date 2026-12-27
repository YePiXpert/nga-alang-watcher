"""晚间复盘里写成「他说的」话，必须在他自己的帖子里逐字找得到。

模型只挑句子、报楼层号；原文由程序从他的帖子里取，单独列成一块。
正文别处不许提他，提了就删。楼友的话也给模型看，但标明是楼友说的。
"""

from __future__ import annotations

from difflib import SequenceMatcher
from functools import lru_cache
import re
from typing import Any, Iterable, NamedTuple, Optional, Tuple
import unicodedata

MOST = 6  # 最多放几条
SPARE = 4  # 模型一句都没挑对，程序自己取几条
LONG = 120  # 他的帖子多半不到 120 字，整条放；更长的才截
SURE = 8  # 没报楼层号或者报错了，至少这么多个字一字不差才认
NEAR = 6  # 报对了楼层但抄走了样，至少连着对上这么多个字，才换成那一楼的原文

TITLE = "【阿狼近几日的原话】"
PICKED = "（注：AI 没挑出对得上的原话，下面几条是程序按关键词取的最近发言。）"
QUIET = "（这几天没有存到他讲行情的发言。）"
GONE = "（注：AI 有 {} 处在转述他，或者跟他的帖子对不上，已经删掉。）"

RULE = (
    "【他的话怎么写】这一条最要紧。「他」指 NGA 的 -阿狼-。\n"
    "- 他说过什么，只能照抄，不能转述、概括、拼接，也不能替他下结论。\n"
    "- 只有标着「他说」的才是他的话。标着「楼友说」的是别人的话，他只是在回复，不等于他说过，也不等于他同意。\n"
    "- 抄他的话只有一种写法，单独占一行：原话 #楼层号：照抄的一整句\n"
    "- 抄整句，带上「如果……」「只要……」这样的前提，一个字都不改。程序会拿去和他的帖子逐字比对，对不上的整行删掉。\n"
    "- 除了这种行，正文别的地方一律不提他，不写楼层号，也不要用引号。"
)


class Post(NamedTuple):
    lou: int
    when: str  # 12-25 11:08
    text: str
    who: str  # 他在回谁，没有就是空的
    ask: str  # 那个人说的，不是他说的


Hit = Tuple[Post, int, int]  # 哪条帖子，从第几个字到第几个字


def read(rows: Iterable[dict[str, Any]], traps: Iterable[str] = ()) -> list[Post]:
    """监控存下来的发言。他承认过是故意写反来干扰 AI 的那几条（traps）不要。"""
    skip, out = set(traps), []
    for r in rows:
        text = _flat(r.get("body_text"))
        if not text or not r.get("lou") or f"#{r['lou']}" in skip:
            continue
        who = re.sub(r"\[/?[a-z]+[^\]]*\]", "", str(r.get("quote_author") or "")).strip()
        who = "匿名" if who.startswith("#anony") else who
        out.append(Post(int(r["lou"]), str(r.get("post_date") or "")[5:16], text, who, _flat(r.get("quote_text"))))
    return out


def lines(posts: Iterable[Post]) -> list[str]:
    """给模型看的样子：他的话和楼友的话各占一行，各标各的。"""
    out = []
    for p in posts:
        out.append(f"#{p.lou} {p.when}")
        if p.ask:
            out.append(f"  楼友{p.who}说：{p.ask[:60]}")
        out.append(f"  他说：{p.text}")
    return out


def _flat(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


@lru_cache(maxsize=1024)
def _key(text: str) -> tuple[str, tuple[int, ...]]:
    """只留字和数，标点、空格、全角半角都不管；同时记下每个字在原文的第几位。"""
    keep, at = [], []
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKC", char).lower():
            if c.isalnum():
                keep.append(c)
                at.append(i)
    return "".join(keep), tuple(at)


def _size(text: str) -> int:
    return len(_key(text)[0])


def _find(words: str, lou: int, posts: list[Post]) -> Optional[Hit]:
    """这句话在他哪条帖子里。一字不差的，楼层报错了也认；抄走了样的，只在报的那一楼里换成最像的那句原文。"""
    key = _key(words)[0]
    if not key:
        return None
    cited = [p for p in posts if p.lou == lou]
    for p in cited + (posts[::-1] if len(key) >= SURE else []):
        i = _key(p.text)[0].find(key)
        if i >= 0:
            return _whole(p, i, len(key))
    for p in cited:
        text = _key(p.text)[0]
        same = SequenceMatcher(None, key, text, autojunk=False).find_longest_match(0, len(key), 0, len(text))
        if same.size >= NEAR:
            return _whole(p, same.b, same.size)
    return None


def _whole(post: Post, i: int, size: int) -> Hit:
    """整条放。太长的在他自己断开的地方截，两头轮着往外补：只抄半句「如果……那就……」，意思就反了。"""
    text, at = post.text, _key(post.text)[1]
    cuts = sorted({0, len(text), *(m.end() for m in re.finditer(r"[\s，。！？；,!?;]+", text))})
    x = max(k for k, c in enumerate(cuts) if c <= at[i])
    y = min(k for k, c in enumerate(cuts) if c > at[i + size - 1])
    while True:
        front = x > 0 and cuts[y] - cuts[x - 1] <= LONG
        x -= front
        back = y < len(cuts) - 1 and cuts[y + 1] - cuts[x] <= LONG
        y += back
        if not front and not back:
            return post, cuts[x], cuts[y]


def _add(said: list[Hit], hit: Hit) -> None:
    """同一条里抄了两段，挨着或者叠着的，并成一段。"""
    post, a, b = hit
    for old in [h for h in said if h[0] == post and h[1] <= b and a <= h[2]]:
        said.remove(old)
        a, b = min(a, old[1]), max(b, old[2])
    said.append((post, a, b))


def _block(said: list[Hit], posts: list[Post]) -> list[str]:
    """他的原话，从早到晚。没放全的，用省略号标出来。"""
    note = []
    if not said:
        found = [(p, m) for p in posts for m in [_TOPIC.search(_key(p.text)[0])] if m and _size(p.text) >= 20]
        said = [_whole(p, m.start(), len(m[0])) for p, m in found[-SPARE:]]
        note = [PICKED if said else QUIET]
    return note + [
        f"• {p.when}「{'……' if a else ''}{p.text[a:b].strip()}{'……' if b < len(p.text) else ''}」（#{p.lou}）"
        for p, a, b in sorted(said, key=lambda h: (h[0].lou, h[1]))[-MOST:]
    ]


_NUM = r"[#＃](\d{2,5})(?!\d)"  # 楼层号；六位的是股票代码
_LOU = re.compile(_NUM)
_HEAD = re.compile(r"[\s*#]*(【[^】]*】)\**")
_CITE = re.compile(rf"(?:[^\w#＃]|[\d①-⑳])*(?:他的|他说|阿狼)?(?:原话)?[^\w#＃]*{_NUM}(.*)$")
# 一对引号，连同后面括号里的楼层号；或者单独一个楼层号
_MARK = re.compile(
    rf"(?:「([^「」]+)」|“([^“”]+)”|『([^『』]+)』|‘([^‘’]+)’|\"([^\"]+)\")(?:\s*[（(][^（）()]*?{_NUM}[^（）()]*[）)])?"
    rf"|[（(][^（）()]*{_NUM}[^（）()]*[）)]\s*|{_NUM}(?:\s*楼)?"
)
_HIM = re.compile(r"-?阿狼-?|(?<!匹)狼|楼主|帖主|主帖|原帖|作者|(?<![其吉])他(?![们人国日处])|原话|主线演变|日主线")
_CROWD = re.compile(r"楼友|网友|兰斯洛")
_TOPIC = re.compile(r"170|kc|科创|半导体|大光|中继|海外链|份额|仓位|[加减]仓|做t|止跌|新低")


def check(text: str, posts: list[Post]) -> tuple[str, list[str]]:
    """把模型写好的复盘过一遍。返回能发出去的文字，和删掉的那几处。"""
    out: list[str] = []
    said: list[Hit] = []
    gone: list[str] = []
    heads, place = 0, -1
    for line in text.splitlines():
        cite = _CITE.match(line)
        if cite and (heads <= 1 or "原话" in line[: cite.start(1)]):
            hit = _find(cite[2], int(cite[1]), posts)
            if hit:
                _add(said, hit)
            else:
                gone.append(line.strip())
            continue
        head = _HEAD.match(line)
        title = _title(head[1]) if head else ""
        heads += bool(title)
        if place < 0 and heads == 2:
            place = len(out)
        body = _keep(line[head.end() if head else 0 :], posts, said, gone, story=heads <= 1)
        if title or body.strip() or not line.strip():
            out.append(title + body)
    if place < 0:  # 没分段，就放在免责那一行前面
        place = next((i for i, line in enumerate(out) if re.match(r"\s*[（(]?注[:：]", line)), len(out))
    while place and not out[place - 1].strip():
        place -= 1
    out[place:place] = ["", TITLE, *_block(said, posts), *([GONE.format(len(gone))] if gone else [])]
    return "\n".join(out).strip(), gone


def _title(head: str) -> str:
    """小标题里也不提他，那一段是分析，不是他说的。只剩他的，整个标题不要。"""
    him = _HIM.search(head)
    left = head[: him.start()].rstrip("与和及、，, ") + "】" if him else head
    return left if _size(left) else ""


def _keep(text: str, posts: list[Post], said: list[Hit], gone: list[str], story: bool) -> str:
    """一行里能留的部分。story 是第一段：提了他，后面接着的多半还在讲他，删到句号为止；一开口就讲他的，整行不留。"""
    kept, drop = "", ""
    for i, piece in enumerate(_pieces(text)):
        if drop:
            gone[-1] += piece.strip()
        else:
            before = len(gone)
            kept += _piece(piece, posts, said, gone, story)
            if story and len(gone) > before and _HIM.search(piece):
                drop = "句" if i else "行"
        if drop == "句" and piece.rstrip().endswith("。"):
            drop = ""
    return kept


def _pieces(text: str) -> list[str]:
    """按句号、分号断句，引号里面的不断。"""
    out, start, inside = [], 0, False
    for i, c in enumerate(text):
        inside = not inside if c == '"' else c in "「“『‘" or (inside and c not in "」”』’")
        if c in "。；！？;!?" and not inside:
            out.append(text[start : i + 1])
            start = i + 1
    return [*out, text[start:]]


def _piece(piece: str, posts: list[Post], said: list[Hit], gone: list[str], story: bool) -> str:
    """一句话。提了他的不留；第一段里报了楼层号又不是原话的，是在转述他，也不留。引着他原话的，原话挪到他那一块。

    别的留着，去掉引号和楼层号，免得看着像他说的。
    """
    floors = [int(n) for n in _LOU.findall(piece)]
    hits: list[Hit] = []
    rest = [_size(_MARK.sub("", piece))]

    def bare(m: re.Match[str]) -> str:
        words = next(filter(None, m.groups()[:5]), "")
        hit = _find(words, int(m[6] or [*floors, 0][0]), posts) if words else None
        if hit:
            hits.append(hit)
        else:
            rest.append(_size(words))
        return f"「{words}」" if words and _CROWD.search(piece) else words

    plain = _MARK.sub(bare, piece)
    him = bool(_HIM.search(plain))
    told = him or (story and bool(set(floors) - {h[0].lou for h in hits}))
    short = sum(rest) <= 12  # 除了他的原话，没有别的说法
    if told and not hits:
        hits += [h for n in floors for h in [_find(plain, n, posts)] if h]
        short = short and plain.rstrip().endswith(("：", ":"))  # 「他的原话：」这种小标题
    for hit in hits:
        _add(said, hit)
    if told and not short:
        gone.append(piece.strip())
    return "" if told or (hits and short) else plain
