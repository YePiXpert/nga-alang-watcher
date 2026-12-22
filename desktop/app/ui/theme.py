"""主题：色板、字体、矢量图标、投影，以及弹窗里标准控件的样式表。
数值与效果图 design/mockup.html 保持一致（CSS 里的 px 在这里就是像素大小）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Tuple, Union

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF

UI_FAMILY = "Microsoft YaHei UI"
NUM_FAMILY = "Bahnschrift"  # Windows 自带的 DIN 风格字体，数字好看；配合 tnum 等宽对齐
UI_FONT_CSS = '"Microsoft YaHei UI", "Segoe UI", sans-serif'
NUM_FONT_CSS = '"Bahnschrift", "Segoe UI", "Microsoft YaHei UI", sans-serif'


@dataclass(frozen=True)
class Palette:
    key: str
    label: str
    stealth: bool
    bg: str  # 卡片底色
    bg2: str  # 次级底色：输入框、指数格、详情区
    bg3: str  # 再深一级：按钮、进度条轨道
    card: str  # 叠在色调渐变上的半透明小卡片
    hover: str
    sel: str
    line: str  # 细分隔线
    line2: str  # 卡片描边、较明显的分隔线
    t1: str  # 主文字
    t2: str  # 次文字
    t3: str  # 弱文字
    up: str  # 涨（红）
    down: str  # 跌（绿）
    flat: str
    up_soft: str
    down_soft: str
    accent: str
    accent_soft: str
    orb1: str  # 球体渐变（上）
    orb2: str  # 球体渐变（下）
    pill_up: str  # 涨跌幅色块
    pill_up_text: str
    pill_down: str
    pill_down_text: str
    warn: str  # 均价线、提示
    live: str  # “交易中”状态点
    tint: str  # 面板头部的涨跌色调
    shadow: float  # 投影浓度


THEMES: Dict[str, Palette] = {
    "dark": Palette(
        key="dark", label="暗夜", stealth=False,
        bg="#16181D", bg2="#1E2128", bg3="#282C35", card="rgba(255, 255, 255, 0.05)",
        hover="rgba(255, 255, 255, 0.04)", sel="rgba(76, 141, 255, 0.10)",
        line="rgba(255, 255, 255, 0.07)", line2="rgba(255, 255, 255, 0.12)",
        t1="#F1F3F6", t2="#A8B0BC", t3="#6B7381",
        up="#F5455C", down="#19B37D", flat="#8A93A3",
        up_soft="rgba(245, 69, 92, 0.15)", down_soft="rgba(25, 179, 125, 0.15)",
        accent="#4C8DFF", accent_soft="rgba(76, 141, 255, 0.14)",
        orb1="#2C303B", orb2="#14161B",
        pill_up="#F5455C", pill_up_text="#FFFFFF", pill_down="#19B37D", pill_down_text="#FFFFFF",
        warn="#F2B43C", live="#2ECC8F", tint="rgba(245, 69, 92, 0.17)", shadow=0.55,
    ),
    "light": Palette(
        key="light", label="浅色", stealth=False,
        bg="#FFFFFF", bg2="#F4F6F9", bg3="#E8ECF1", card="rgba(15, 23, 42, 0.045)",
        hover="rgba(15, 23, 42, 0.035)", sel="rgba(37, 99, 235, 0.07)",
        line="rgba(15, 23, 42, 0.08)", line2="rgba(15, 23, 42, 0.14)",
        t1="#161A21", t2="#515B6A", t3="#8D96A4",
        up="#E5283E", down="#0B9A62", flat="#7A8494",
        up_soft="rgba(229, 40, 62, 0.10)", down_soft="rgba(11, 154, 98, 0.10)",
        accent="#2563EB", accent_soft="rgba(37, 99, 235, 0.09)",
        orb1="#FFFFFF", orb2="#E6EAF0",
        pill_up="#E5283E", pill_up_text="#FFFFFF", pill_down="#0B9A62", pill_down_text="#FFFFFF",
        warn="#C98A0C", live="#12A66A", tint="rgba(229, 40, 62, 0.10)", shadow=0.30,
    ),
    "stealth": Palette(
        key="stealth", label="素色隐蔽", stealth=True,
        bg="#1B1D22", bg2="#22252B", bg3="#2C2F36", card="rgba(255, 255, 255, 0.04)",
        hover="rgba(255, 255, 255, 0.035)", sel="rgba(255, 255, 255, 0.06)",
        line="rgba(255, 255, 255, 0.06)", line2="rgba(255, 255, 255, 0.10)",
        t1="#D8DCE3", t2="#979FAB", t3="#676F7B",
        up="#D8DCE3", down="#7E8794", flat="#7E8794",
        up_soft="rgba(255, 255, 255, 0.09)", down_soft="rgba(255, 255, 255, 0.045)",
        accent="#8E97A5", accent_soft="rgba(255, 255, 255, 0.07)",
        orb1="#2D3037", orb2="#191B20",
        pill_up="#C5CAD2", pill_up_text="#1B1D22", pill_down="#383C44", pill_down_text="#B9BFC8",
        warn="#979FAB", live="#8E97A5", tint="rgba(255, 255, 255, 0.05)", shadow=0.50,
    ),
}


def get_palette(key: str) -> Palette:
    return THEMES.get(key, THEMES["dark"])


# ---------------------------------------------------------------- 颜色

_RGBA_RE = re.compile(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)")
ColorLike = Union[str, QColor]


def qc(color: ColorLike, alpha: float = -1.0) -> QColor:
    """色板字符串（#hex 或 rgba(...)）转 QColor；alpha >= 0 时覆盖透明度。"""
    if isinstance(color, QColor):
        c = QColor(color)
    else:
        m = _RGBA_RE.fullmatch(color.strip())
        if m:
            c = QColor(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            c.setAlphaF(float(m.group(4)))
        else:
            c = QColor(color)
    if alpha >= 0:
        c.setAlphaF(alpha)
    return c


def mix(a: ColorLike, b: ColorLike, t: float) -> QColor:
    """把颜色 a 按比例 t（0..1）混进 b，相当于 CSS 的 color-mix(a t, b)。"""
    ca, cb = qc(a), qc(b)
    t = max(0.0, min(1.0, t))
    return QColor(
        round(ca.red() * t + cb.red() * (1 - t)),
        round(ca.green() * t + cb.green() * (1 - t)),
        round(ca.blue() * t + cb.blue() * (1 - t)),
    )


def warn_text(p: Palette) -> str:
    """提醒色写成文字时用：浅色主题的琥珀色偏亮，压深到看得清；隐蔽主题不用彩色。"""
    if p.stealth:
        return p.t1
    return mix(p.warn, p.t1, 0.65).name() if p.key == "light" else p.warn


def note_text(p: Palette) -> str:
    """补充说明用的弱文字：比 t2 轻，又比 t3 看得清。"""
    return mix(p.t2, p.t3, 0.55).name()


def pnl_color(value: float, p: Palette) -> str:
    if value > 0:
        return p.up
    if value < 0:
        return p.down
    return p.flat


# ---------------------------------------------------------------- 字体

_FONT_CACHE: Dict[Tuple[str, float, int], QFont] = {}


def ui_font(px: float, weight: QFont.Weight = QFont.Normal) -> QFont:
    """中文界面字体。px 是像素大小，和效果图 CSS 一致。"""
    key = ("ui", px, int(weight))
    f = _FONT_CACHE.get(key)
    if f is None:
        f = QFont(UI_FAMILY)
        f.setPixelSize(max(1, round(px)))
        f.setWeight(weight)
        _FONT_CACHE[key] = f
    return QFont(f)


def num_font(px: float, weight: QFont.Weight = QFont.DemiBold) -> QFont:
    """数字字体（等宽数字）。只用来画数字、百分号和代码，中文请用 ui_font。"""
    key = ("num", px, int(weight))
    f = _FONT_CACHE.get(key)
    if f is None:
        f = QFont(NUM_FAMILY)
        f.setPixelSize(max(1, round(px)))
        f.setWeight(weight)
        try:
            f.setFeature(QFont.Tag("tnum"), 1)
        except Exception:
            pass
        _FONT_CACHE[key] = f
    return QFont(f)


# ---------------------------------------------------------------- 投影与卡片


def draw_shadow(p: QPainter, rect: QRectF, radius: float, blur: int = 28, dy: float = 8.0, alpha: float = 0.5) -> None:
    """在 rect 周围画柔和投影，效果接近 CSS 的 box-shadow: 0 dy blur。
    过渡带以（下移 dy 后的）矩形边缘为中心，向外、向内各 blur/2；调用方要给窗口留出透明边距：
    左右 >= blur/2，下方 >= blur/2 + dy。"""
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    base = QRectF(rect).translated(0, dy)
    half = blur / 2.0
    n = max(1, int(blur))
    for k in range(n):  # 从最外圈往里叠，累计浓度按二次曲线上升
        grow = half - k
        a = alpha * (2 * k + 1) / (n * n)
        if a <= 0.0015:
            continue
        c = QColor(0, 0, 0)
        c.setAlphaF(min(1.0, a))
        p.setBrush(c)
        r = max(0.0, radius + grow)
        p.drawRoundedRect(base.adjusted(-grow, -grow, grow, grow), r, r)
    p.restore()


def draw_card(p: QPainter, rect: QRectF, radius: float, palette: Palette, shadow: bool = True) -> None:
    """画一张带投影、圆角和细描边的卡片底。"""
    if shadow:
        draw_shadow(p, rect, radius, alpha=palette.shadow)
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(QPen(qc(palette.line2), 1.0))
    p.setBrush(qc(palette.bg))
    p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
    p.restore()


# ---------------------------------------------------------------- 图标

ICON_NAMES = (
    "plus", "x", "down", "up", "more", "eye", "eye_off", "book", "gear", "sort", "download", "edit",
    "trash", "bell", "check", "undo", "calendar", "refresh", "pin", "swap", "chart",
)


def draw_icon(p: QPainter, name: str, rect: QRectF, color: ColorLike, width: float = 1.7) -> None:
    """在 rect 里画一个线性图标（24 格坐标，圆头圆角）。"""
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    s = min(rect.width(), rect.height()) / 24.0
    p.translate(rect.center().x() - 12 * s, rect.center().y() - 12 * s)
    p.scale(s, s)
    col = qc(color)
    pen = QPen(col, width)
    pen.setCosmetic(True)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)

    def line(*pts: Tuple[float, float]) -> None:
        p.drawPolyline(QPolygonF([QPointF(x, y) for x, y in pts]))

    if name == "plus":
        line((12, 5), (12, 19))
        line((5, 12), (19, 12))
    elif name == "x":
        line((6.5, 6.5), (17.5, 17.5))
        line((17.5, 6.5), (6.5, 17.5))
    elif name == "down":
        line((6, 9.5), (12, 15.5), (18, 9.5))
    elif name == "up":
        line((6, 14.5), (12, 8.5), (18, 14.5))
    elif name == "more":
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        for x in (5.5, 12.0, 18.5):
            p.drawEllipse(QPointF(x, 12), 1.5, 1.5)
    elif name in ("eye", "eye_off"):
        path = QPainterPath(QPointF(2.5, 12))
        path.quadTo(12, 2.4, 21.5, 12)
        path.quadTo(12, 21.6, 2.5, 12)
        p.drawPath(path)
        p.drawEllipse(QPointF(12, 12), 2.8, 2.8)
        if name == "eye_off":
            line((4.5, 4.5), (19.5, 19.5))
    elif name == "book":
        p.drawRoundedRect(QRectF(5, 4.5, 14, 15), 1.6, 1.6)
        line((9, 9), (15, 9))
        line((9, 13), (15, 13))
    elif name == "gear":
        line((4, 7), (13, 7))
        line((17, 7), (20, 7))
        line((4, 17), (7, 17))
        line((11, 17), (20, 17))
        p.drawEllipse(QPointF(15, 7), 2, 2)
        p.drawEllipse(QPointF(9, 17), 2, 2)
    elif name == "sort":
        line((7, 5), (7, 19))
        line((4, 16), (7, 19), (10, 16))
        line((17, 19), (17, 5))
        line((14, 8), (17, 5), (20, 8))
    elif name == "download":
        line((12, 4.5), (12, 15))
        line((7.5, 11), (12, 15.5), (16.5, 11))
        line((5, 19.5), (19, 19.5))
    elif name == "edit":
        line((4.5, 19.5), (8.1, 19.5), (19, 8.6), (15.4, 5), (4.5, 15.9), (4.5, 19.5))
    elif name == "trash":
        line((5, 7), (19, 7))
        line((9.5, 7), (9.5, 4.5), (14.5, 4.5), (14.5, 7))
        line((7, 7), (7.8, 19.5), (16.2, 19.5), (17, 7))
    elif name == "bell":
        path = QPainterPath(QPointF(6.5, 16.5))
        path.lineTo(6.5, 11.5)
        path.cubicTo(6.5, 4.0, 17.5, 4.0, 17.5, 11.5)
        path.lineTo(17.5, 16.5)
        path.lineTo(19, 18.5)
        path.lineTo(5, 18.5)
        path.closeSubpath()
        p.drawPath(path)
        tail = QPainterPath(QPointF(10.2, 20.6))
        tail.quadTo(12, 22.4, 13.8, 20.6)
        p.drawPath(tail)
    elif name == "check":
        line((5.5, 12.5), (10, 17), (18.5, 7.5))
    elif name == "undo":
        line((9, 7), (5, 11), (9, 15))
        path = QPainterPath(QPointF(5, 11))
        path.lineTo(14, 11)
        path.cubicTo(20.5, 11, 20.5, 19, 14, 19)
        path.lineTo(11, 19)
        p.drawPath(path)
    elif name == "calendar":
        p.drawRoundedRect(QRectF(4, 5, 16, 15), 2, 2)
        line((4, 10), (20, 10))
        line((8, 3), (8, 7))
        line((16, 3), (16, 7))
    elif name == "refresh":
        p.drawArc(QRectF(5, 5, 14, 14), 50 * 16, 270 * 16)
        line((18.8, 4.6), (18.8, 9.2), (14.2, 9.2))
    elif name == "pin":
        line((12, 15), (12, 21))
        line((8.5, 3.5), (15.5, 3.5), (14.5, 9.5), (17.5, 12.5), (17.5, 14.5), (6.5, 14.5), (6.5, 12.5), (9.5, 9.5), (8.5, 3.5))
    elif name == "swap":
        line((4, 9), (20, 9))
        line((16, 5), (20, 9))
        line((20, 15), (4, 15))
        line((8, 19), (4, 15))
    elif name == "chart":
        line((4, 19.5), (20, 19.5))
        line((5, 15), (9, 10), (13, 13), (19, 5))
    p.restore()


def build_app_icon(theme_key: str = "dark") -> QIcon:
    """托盘 / 窗口图标：圆角方块 + 一条折线。"""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    if theme_key == "light":
        bg, border, line_c = QColor("#F3F5F9"), QColor("#CBD5E1"), QColor("#2563EB")
    elif theme_key == "stealth":
        bg, border, line_c = QColor("#252932"), QColor("#4A5263"), QColor("#B4BCC8")
    else:
        bg, border, line_c = QColor("#161922"), QColor("#353D50"), QColor("#5B9BFF")
    path = QPainterPath()
    path.addRoundedRect(QRectF(4, 4, size - 8, size - 8), 14, 14)
    painter.fillPath(path, bg)
    painter.setPen(QPen(border, 2.5))
    painter.drawPath(path)
    wave = QPainterPath(QPointF(14, 40))
    wave.lineTo(25, 31)
    wave.lineTo(35, 37)
    wave.lineTo(49, 21)
    painter.setPen(QPen(line_c, 4.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.drawPath(wave)
    painter.end()
    return QIcon(pm)


# ---------------------------------------------------------------- 样式表


def menu_qss(p: Palette) -> str:
    return f"""
    QMenu {{
        background-color: {p.bg}; color: {p.t1}; border: 1px solid {p.line2}; border-radius: 10px;
        padding: 5px; font-family: {UI_FONT_CSS}; font-size: 12px;
    }}
    QMenu::item {{ padding: 6px 24px 6px 12px; border-radius: 6px; }}
    QMenu::item:selected {{ background-color: {p.hover}; }}
    QMenu::item:disabled {{ color: {p.t3}; }}
    QMenu::separator {{ height: 1px; background: {p.line}; margin: 4px 8px; }}
    QMenu::indicator {{ width: 12px; height: 12px; left: 5px; }}
    """


def form_qss(p: Palette) -> str:
    """弹窗里标准控件的样式：输入框、下拉、按钮、勾选框、表格、滚动条。
    按钮用 objectName 区分：primary / buy / sell / ghost（默认）/ link / danger / chip（可勾选的小标签）。
    标签用 objectName：hint（弱提示）、hintOk、hintWarn、section（小节标题）、num（数字）。"""
    return f"""
    QWidget {{ font-family: {UI_FONT_CSS}; font-size: 12.5px; color: {p.t1}; }}
    QLabel {{ background: transparent; }}
    QLabel#hint {{ font-size: 11.5px; color: {p.t3}; }}
    QLabel#hintOk {{ font-size: 11.5px; color: {p.t2}; }}
    QLabel#hintWarn {{ font-size: 11.5px; color: {p.warn}; }}
    QLabel#section {{ font-size: 12.5px; font-weight: 600; color: {p.t1}; }}
    QLabel#field {{ font-size: 12.5px; color: {p.t2}; }}
    QLabel#num {{ font-family: {NUM_FONT_CSS}; font-size: 13px; font-weight: 500; color: {p.t1}; }}
    QFrame#group {{ background-color: {p.bg2}; border-radius: 11px; }}
    QFrame#sep {{ background-color: {p.line}; max-height: 1px; min-height: 1px; border: none; }}
    QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox, QDateTimeEdit {{
        background-color: {p.bg2}; border: 1px solid {p.line}; border-radius: 10px;
        padding: 0 10px; min-height: 34px; color: {p.t1};
        selection-background-color: {p.accent}; selection-color: #FFFFFF;
        font-family: {NUM_FONT_CSS}; font-size: 14px;
    }}
    QFrame#group QLineEdit, QFrame#group QComboBox, QFrame#group QDoubleSpinBox {{ background-color: {p.bg}; }}
    QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus, QDateTimeEdit:focus {{ border: 1px solid {p.accent}; }}
    QLineEdit:read-only {{ color: {p.t2}; }}
    QLineEdit:disabled, QComboBox:disabled {{ color: {p.t3}; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox::down-arrow {{ image: none; width: 0; height: 0; }}
    QComboBox QAbstractItemView {{
        background-color: {p.bg}; border: 1px solid {p.line2}; border-radius: 8px; color: {p.t1}; padding: 4px;
        selection-background-color: {p.sel}; selection-color: {p.t1}; outline: none;
        font-family: {UI_FONT_CSS}; font-size: 12.5px;
    }}
    QDoubleSpinBox::up-button, QDoubleSpinBox::down-button, QSpinBox::up-button, QSpinBox::down-button,
    QDateTimeEdit::up-button, QDateTimeEdit::down-button {{ width: 0; border: none; }}
    QPushButton {{
        background-color: {p.bg3}; border: none; border-radius: 9px; padding: 0 14px; min-height: 32px;
        color: {p.t1}; font-size: 12.5px; font-weight: 600;
    }}
    QPushButton:hover {{ background-color: {p.line2}; }}
    QPushButton:disabled {{ color: {p.t3}; background-color: {p.bg2}; }}
    QPushButton#primary {{ background-color: {p.accent}; color: #FFFFFF; }}
    QPushButton#buy {{ background-color: {p.pill_up}; color: {p.pill_up_text}; }}
    QPushButton#sell {{ background-color: {p.pill_down}; color: {p.pill_down_text}; }}
    QPushButton#primary:hover, QPushButton#buy:hover, QPushButton#sell:hover {{ border: 1px solid {p.line2}; }}
    QPushButton#primary:disabled, QPushButton#buy:disabled, QPushButton#sell:disabled {{ background-color: {p.bg3}; color: {p.t3}; }}
    QPushButton#link {{ background: transparent; color: {p.accent}; padding: 0 4px; min-height: 22px; font-weight: 500; }}
    QPushButton#link:hover {{ text-decoration: underline; }}
    QPushButton#danger {{ background: transparent; color: {p.up}; padding: 0 4px; min-height: 22px; font-weight: 500; }}
    QPushButton#danger:hover {{ text-decoration: underline; }}
    QPushButton#chip {{
        background-color: {p.bg2}; border: 1px solid {p.line}; border-radius: 8px; padding: 0 4px; min-height: 24px;
        color: {p.t2}; font-size: 11.5px; font-weight: 400;
    }}
    QPushButton#chip:hover {{ border-color: {p.line2}; color: {p.t1}; }}
    QPushButton#chip:checked {{ background-color: {p.accent_soft}; border-color: {p.accent}; color: {p.accent}; }}
    QCheckBox, QRadioButton {{ spacing: 7px; background: transparent; }}
    QCheckBox::indicator, QRadioButton::indicator {{
        width: 15px; height: 15px; border: 1px solid {p.t3}; border-radius: 4px; background: {p.bg};
    }}
    QRadioButton::indicator {{ border-radius: 8px; }}
    QCheckBox::indicator:checked, QRadioButton::indicator:checked {{ background-color: {p.accent}; border-color: {p.accent}; }}
    QSlider::groove:horizontal {{ height: 4px; background: {p.bg3}; border-radius: 2px; }}
    QSlider::sub-page:horizontal {{ background: {p.accent}; border-radius: 2px; }}
    QSlider::handle:horizontal {{ background: {p.accent}; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}
    QScrollArea {{ background: transparent; border: none; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    QScrollBar:vertical {{ width: 6px; background: transparent; margin: 2px; }}
    QScrollBar::handle:vertical {{ background: {p.line2}; border-radius: 3px; min-height: 24px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar:horizontal {{ height: 6px; background: transparent; margin: 2px; }}
    QScrollBar::handle:horizontal {{ background: {p.line2}; border-radius: 3px; min-width: 24px; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    QTableWidget {{
        background: transparent; border: none; gridline-color: transparent;
        font-family: {NUM_FONT_CSS}; font-size: 13px; color: {p.t1};
        selection-background-color: {p.sel}; selection-color: {p.t1}; outline: none;
    }}
    QTableWidget::item {{ padding: 0 6px; border-top: 1px solid {p.line}; }}
    QHeaderView {{ background: transparent; }}
    QHeaderView::section {{
        background: transparent; color: {p.t3}; border: none; padding: 4px 6px;
        font-family: {UI_FONT_CSS}; font-size: 11px; font-weight: 400;
    }}
    QTableCornerButton::section {{ background: transparent; border: none; }}
    QToolTip {{ background-color: {p.bg2}; color: {p.t1}; border: 1px solid {p.line2}; padding: 4px 7px; font-size: 11.5px; }}
    """
