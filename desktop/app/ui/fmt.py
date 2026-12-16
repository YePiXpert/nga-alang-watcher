"""界面上数字的统一写法。"""

from __future__ import annotations

from typing import Optional

MASK = "****"  # 隐私模式下金额的替代显示


def money(v: float, digits: int = 2) -> str:
    """24512.6 -> 24,512.60"""
    return f"{v:,.{digits}f}"


def signed_money(v: float, digits: int = 2) -> str:
    """775 -> +775.00，-117 -> -117.00"""
    return f"{'+' if v > 0 else ''}{v:,.{digits}f}"


def signed_pct(v: Optional[float], digits: int = 2) -> str:
    """0.75 -> +0.75%；None -> --"""
    if v is None:
        return "--"
    return f"{'+' if v > 0 else ''}{v:.{digits}f}%"


def shares_text(v: float) -> str:
    return f"{int(round(v))}" if abs(v - round(v)) < 1e-6 else f"{v:g}"


def compact_money(v: float) -> str:
    """大数用“万”：1234567 -> 123.46万；小数保持两位。带正负号请先自己加。"""
    if abs(v) >= 100000:
        return f"{v / 10000:,.2f}万"
    return f"{v:,.2f}"


def amount_cn(v: float) -> str:
    """成交额：5860000000 -> 58.6亿；12340000 -> 1234万"""
    if v >= 1e12:
        return f"{v / 1e12:.2f}万亿"
    if v >= 1e8:
        return f"{v / 1e8:.1f}亿" if v < 1e11 else f"{v / 1e8:.0f}亿"
    if v >= 1e4:
        return f"{v / 1e4:.0f}万"
    return f"{v:.0f}"


def signed_amount_cn(v: float) -> str:
    """带符号成交额差值：+620亿 / -447亿 / +1.05万亿 / +8500万"""
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    a = abs(v)
    if a >= 1e12:
        return f"{sign}{a / 1e12:.2f}万亿"
    if a >= 1e8:
        return f"{sign}{a / 1e8:.0f}亿" if a >= 1e10 else f"{sign}{a / 1e8:.1f}亿"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.0f}万"
    return f"{sign}{a:.0f}"


def volume_hands_cn(v: float) -> str:
    """成交量（手）：425000 -> 42.5万手；1280 -> 1280手"""
    if v >= 1e8:
        return f"{v / 1e8:.2f}亿手"
    if v >= 1e4:
        return f"{v / 1e4:.1f}万手" if v < 1e6 else f"{v / 1e4:.0f}万手"
    return f"{v:.0f}手"


def price_text(v: float, precision: int = 2) -> str:
    return f"{v:.{precision}f}"


def mask(text: str, privacy: bool) -> str:
    return MASK if privacy else text
