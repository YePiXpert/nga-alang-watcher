"""从同花顺（或别的券商软件）复制出来的持仓表里认出 代码 / 股数 / 成本价，和本地持仓比对。

用法：在同花顺持仓页全选、复制，粘进“从同花顺同步持仓”。各家导出的列名不一样，先按表头认列，
认不出表头就逐行猜：一行里的 6 位数字是代码，后面第一个整数是股数，再往后第一个带小数的是成本价。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from app.portfolio import Holding
from app.quote_service import normalize_a_share_code

CODE_HEADS = ("证券代码", "股票代码", "代码")
NAME_HEADS = ("证券名称", "股票名称", "名称")
# 越靠前越优先：“股票余额 / 实际数量”是总持股，“可用余额”只是能卖的部分，不要
SHARE_HEADS = ("股票余额", "实际数量", "持仓数量", "当前持仓", "证券数量", "股份余额", "持股数量", "持股数", "参考持股", "持仓", "数量", "余额")
COST_HEADS = ("成本价", "参考成本价", "摊薄成本价", "持仓成本价", "买入成本", "保本价", "成本")
SKIP_SHARE_HEADS = ("可用", "冻结", "在途", "可卖")

_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")
_CODE_CELL = re.compile(r"^(?:(?:sh|sz|bj)[._-]?)?(\d{6})(?:[._-]?(?:sh|sz|bj))?$", re.IGNORECASE)


@dataclass
class SyncRow:
    code: str
    name: str
    shares: float
    cost: float


@dataclass
class SyncChange:
    code: str
    name: str
    action: str  # add / change / same / remove
    shares: float = 0.0
    cost: float = 0.0
    old_shares: float = 0.0
    old_cost: float = 0.0


def _cells(line: str) -> List[str]:
    """同花顺复制出来是 Tab 分隔；也认逗号（CSV）和空格分隔。
    Tab/CSV 保留空单元格（仅剔除尾部连续空列），防止中间空列导致后续列左移错位。"""
    line = line.rstrip("\r\n")
    if "\t" in line:
        parts = [c.strip().strip('"').strip("=").strip('"') for c in line.split("\t")]
        while parts and not parts[-1]:
            parts.pop()
        return parts
    elif "," in line:  # CSV：带引号的 "2,000" 当一格
        import csv

        parts = [c.strip().strip('"').strip("=").strip('"') for c in next(csv.reader([line.strip()]))]
        while parts and not parts[-1]:
            parts.pop()
        return parts
    else:
        return [c.strip().strip('"').strip("=").strip('"') for c in line.split() if c.strip()]


def _num(text: str) -> Optional[float]:
    t = text.replace(",", "").replace("，", "").strip()
    return float(t) if _NUM.match(t) else None


def _find(heads: Sequence[str], header: List[str], skip: Sequence[str] = ()) -> int:
    for h in heads:
        for i, cell in enumerate(header):
            if h in cell and not any(s in cell for s in skip):
                return i
    return -1


def _code(text: str) -> str:
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    if not m:
        return ""
    try:
        return normalize_a_share_code(m.group(1))
    except ValueError:
        return ""


def parse_holdings_text(text: str) -> Tuple[List[SyncRow], List[str]]:
    """返回（认出的持仓, 没认出的行的说明）。同一只出现多次只取第一次。"""
    lines = [ln for ln in (text or "").replace("\r", "").split("\n") if ln.strip()]
    rows: List[SyncRow] = []
    problems: List[str] = []
    cols: Optional[Tuple[int, int, int, int]] = None
    seen = set()
    for ln in lines:
        cells = _cells(ln)
        if cells and _find(CODE_HEADS, cells) >= 0 and not _code(ln):
            ci = _find(CODE_HEADS, cells)
            cols = (ci, _find(NAME_HEADS, cells), _find(SHARE_HEADS, cells, SKIP_SHARE_HEADS), _find(COST_HEADS, cells))
            continue
        code = _code(ln)
        if not code:
            continue
        name, shares, cost = "", None, None
        if cols is not None and cols[2] >= 0 and cols[3] >= 0 and len(cells) > max(cols):
            ci, ni, si, oi = cols
            code = _code(cells[ci]) or code
            name = cells[ni] if ni >= 0 else ""
            shares, cost = _num(cells[si]), _num(cells[oi])
        if shares is None or cost is None:  # 没有表头或者列对不上：逐格猜
            start = next((i for i, c in enumerate(cells) if _CODE_CELL.match(c)), -1)
            nums: List[Tuple[str, float]] = []
            for c in cells[start + 1:]:
                if not c:
                    continue
                v = _num(c)
                if v is None:
                    if not name and re.search(r"[\u4e00-\u9fa5A-Za-z]", c):
                        name = c
                    continue
                nums.append((c, v))
            idx = next(
                (i for i, (c, v) in enumerate(nums) if v > 0 and ("." not in c or abs(v - round(v)) < 1e-6)),
                -1,
            )
            shares = nums[idx][1] if idx >= 0 else None
            cost = next((v for c, v in nums[idx + 1:] if "." in c), None) if idx >= 0 else None
            if cost is None and idx >= 0 and idx + 1 < len(nums):
                cost = nums[idx + 1][1]
        if code in seen:
            continue
        if shares is None or cost is None:
            problems.append(f"{code[2:]} 这一行没认出股数和成本价")
            continue
        if shares <= 0:
            continue  # 已经卖光的行
        seen.add(code)
        rows.append(SyncRow(code=code, name=name, shares=shares, cost=round(cost, 4)))
    return rows, problems


def diff_holdings(rows: Sequence[SyncRow], holdings: Sequence[Holding], names: Dict[str, str]) -> List[SyncChange]:
    """和本地持仓比：新增、改了、没变、同花顺里没有（可能已经卖了）。"""
    have = {h.code: h for h in holdings}
    out: List[SyncChange] = []
    for r in rows:
        h = have.get(r.code)
        name = r.name or names.get(r.code, "")
        if h is None:
            out.append(SyncChange(r.code, name, "add", r.shares, r.cost))
        elif abs(h.shares - r.shares) > 1e-6 or abs(h.cost - r.cost) > 0.0005:
            out.append(SyncChange(r.code, name, "change", r.shares, r.cost, h.shares, h.cost))
        else:
            out.append(SyncChange(r.code, name, "same", r.shares, r.cost, h.shares, h.cost))
    pasted = {r.code for r in rows}
    for h in holdings:
        if h.code not in pasted:
            out.append(SyncChange(h.code, names.get(h.code, ""), "remove", 0.0, 0.0, h.shares, h.cost))
    return out
