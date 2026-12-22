"""把 AI 返回的纯文本切成可排版的块（零第三方依赖、零 UI 依赖）。

模型被要求少用 Markdown，于是返回的是「【一、…】」分段、「情景A（…）：」起头和「• 」列表
混排的长文本，直接贴进界面就是一堵墙。这里只做结构识别，不改写任何内容：

- ``{"type": "h",  "text"}``                 小标题
- ``{"type": "p",  "text", "lead"?}``        段落，``lead`` 为「情绪温度」「情景A（…）」一类起头语
- ``{"type": "li", "text", "lead"?, "mark"}`` 列表项，``mark`` 为「•」或序号
- ``{"type": "note", "text"}``               免责声明等附注

网页端与桌面端都只渲染这些块，且一律按纯文本处理，不解释其中的任何标记。
"""

from __future__ import annotations

import re
from typing import Any

_MAX_BLOCKS = 400

_HEAD_BRACKET = re.compile(r"^【([^】]{1,80})】\s*(.*)$")
_HEAD_MD = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")
_BULLET = re.compile(r"^(?:[•·●▪◦]\s*|[-*–—]\s+)(.+)$")
# 「1. 」「2、」「3)」「(4)」；「0.766 附近」「3.5%」这类小数开头的句子不算序号
_NUMBERED = re.compile(r"^(?:(\d{1,2})(?:\.(?!\d)|[、)）])|[（(](\d{1,2})[)）])\s*(.+)$")
# 起头语：不超过 60 字、自身不含句内标点。半角冒号后面必须是空白或中文，避开时间与网址
_LEAD = re.compile(
    r"^((?:[^\s：:，,。；;！!？?（(【\[•]|[（(][^）)：:]{0,40}[）)]| (?=\S)){1,40})(?:：\s*|:(?=\s|[\u4e00-\u9fff])\s*)(\S.*)$"
)
_NOTE = re.compile(r"^(?:[（(]?注[：:]|以上.{0,40}不构成|[^，。]{0,12}不构成(?:任何)?投资建议)")
_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")


def _clean(line: str) -> str:
    s = _STRONG.sub(r"\2", line.strip())
    return s.replace("`", "").lstrip(">").strip()


def _split_lead(text: str) -> tuple[str, str]:
    m = _LEAD.match(text)
    if not m:
        return "", text
    lead = m.group(1).strip()
    # 纯数字（多为时间、比分）不是起头语
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", lead):
        return "", text
    return lead, m.group(2).strip()


def _block(kind: str, text: str, *, mark: str = "") -> dict[str, str]:
    lead, rest = _split_lead(text)
    out = {"type": kind, "text": rest}
    if lead:
        out["lead"] = lead
    if mark:
        out["mark"] = mark
    return out


def parse_ai_blocks(text: Any) -> list[dict[str, str]]:
    """解析 AI 文本；空输入返回空列表，识别不出结构时逐行退化为普通段落。"""
    blocks: list[dict[str, str]] = []
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        line = _clean(raw)
        if not line or re.fullmatch(r"[-=_*\s]{3,}", line):
            continue

        m = _HEAD_BRACKET.match(line)
        if m:
            blocks.append({"type": "h", "text": m.group(1).strip()})
            line = m.group(2).strip()
            if not line:
                continue
        else:
            m = _HEAD_MD.match(line)
            if m:
                blocks.append({"type": "h", "text": m.group(1).strip()})
                continue

        if _NOTE.match(line):
            blocks.append({"type": "note", "text": line})
            continue

        # 整行就是一个序号项或列表项
        m = _NUMBERED.match(line)
        if m:
            blocks.append(_block("li", m.group(3).strip(), mark=m.group(1) or m.group(2)))
            continue

        # 「精选楼友观点：• A • B」写在同一行的列表，拆成起头段落 + 若干列表项
        if "•" in line:
            head, *items = line.split("•")
            head = head.strip()
            if head:
                lead = head.rstrip("：:").strip()
                if head != lead and len(lead) <= 40:
                    blocks.append({"type": "p", "text": "", "lead": lead})
                else:
                    blocks.append(_block("p", head))
            for item in items:
                item = item.strip()
                if item:
                    blocks.append(_block("li", item, mark="•"))
            continue

        m = _BULLET.match(line)
        if m:
            blocks.append(_block("li", m.group(1).strip(), mark="•"))
            continue

        blocks.append(_block("p", line))
    return blocks[:_MAX_BLOCKS]
