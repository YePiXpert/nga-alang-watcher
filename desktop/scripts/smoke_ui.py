"""界面冒烟截图：用假数据把球和面板的各种状态画成 PNG。

    .venv\\Scripts\\python.exe scripts\\smoke_ui.py <输出目录>

不联网、不建托盘、不注册老板键，窗口都用 WA_DontShowOnScreen 离屏渲染，桌面上什么也不会出现。
弹窗和账本窗口各有自己的脚本：scripts/smoke_dialogs.py、scripts/smoke_ledger.py。
"""

from __future__ import annotations

import math
import os
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["STOCKFLOATER_DATA_DIR"] = tempfile.mkdtemp(prefix="sf_smoke_")  # 保险：绝不碰真实数据目录

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app.ui.floater as floater_mod  # noqa: E402
from app.portfolio import PriceAlert, get_today_str  # noqa: E402
from app.quote_service import DayVolumeCurve, IntradayData, IntradayPoint, KBar, MarketVolumeBaseline, Quote  # noqa: E402
from app.store import Store  # noqa: E402
from app.ui.charts import slot_to_time  # noqa: E402
from app.ui.floater import FloaterApp  # noqa: E402

TODAY = get_today_str()

# (代码, 名称, 现价, 昨收, 今开, 最高, 最低, 成交额(元), 换手%, 涨跌停幅度, 小数位)
STOCKS = [
    ("sz300750", "宁德时代", 268.40, 262.34, 263.00, 269.88, 262.10, 58.6e8, 0.56, 0.2, 2),
    ("sh600900", "长江电力", 28.46, 28.22, 28.20, 28.52, 28.15, 21.3e8, 0.31, 0.1, 2),
    ("sh510300", "沪深300ETF", 3.985, 3.962, 3.965, 3.992, 3.958, 41.2e8, 1.12, 0.1, 3),
    ("sh601318", "中国平安", 52.18, 52.57, 52.60, 52.78, 52.02, 33.9e8, 0.60, 0.1, 2),
    ("sh601899", "紫金矿业", 18.94, 18.56, 18.60, 19.02, 18.55, 47.5e8, 1.21, 0.1, 2),
    ("sz002594", "比亚迪", 312.50, 308.12, 308.80, 313.66, 307.90, 39.8e8, 0.74, 0.1, 2),
    ("sh588000", "科创50ETF", 1.126, 1.123, 1.124, 1.131, 1.119, 28.4e8, 2.30, 0.2, 3),
    ("sz000333", "美的集团", 71.26, 71.51, 71.50, 71.88, 71.02, 12.7e8, 0.26, 0.1, 2),
    ("sh688981", "中芯国际", 96.30, 97.45, 97.30, 97.66, 95.82, 51.0e8, 1.48, 0.2, 2),
]
INDICES = [
    ("sh000001", "上证指数", 3412.56, 3398.10, 5.10e11, 1.12),
    ("sz399001", "深证成指", 10876.32, 10901.77, 6.82e11, 1.24),
    ("sz399006", "创业板指", 2245.18, 2221.40, 3.12e11, 1.31),
    ("sh000300", "沪深300", 3982.40, 3972.10, 2.95e11, 1.05),
    ("sh000852", "中证1000", 6128.50, 6070.20, 2.41e11, 1.28),
]
HOLD = [("sz300750", 100, 251.30), ("sh600900", 1000, 27.10), ("sh510300", 2000, 3.80), ("sh601318", 300, 54.02)]
WATCH = ["sh601899", "sz002594", "sh588000", "sz000333", "sh688981"]


def make_quotes():
    quotes = {}
    for code, name, px, prev, op, hi, lo, amt, tr, lim, prec in STOCKS:
        quotes[code] = Quote(
            code=code, raw_code=code[2:], name=name, price=px, prev_close=prev, open_price=op, change=px - prev,
            change_pct=(px / prev - 1) * 100, precision=prec, updated_at="14:32:05", high=hi, low=lo, volume=amt / px / 100,
            amount=amt, turnover=tr, volume_ratio=round(0.85 + (int(code[2:]) % 13) * 0.09, 2),
            limit_up=round(prev * (1 + lim), prec), limit_down=round(prev * (1 - lim), prec), date=TODAY,
        )
    for code, name, px, prev, amt, vr in INDICES:
        quotes[code] = Quote(
            code=code, raw_code=code[2:], name=name, price=px, prev_close=prev, open_price=prev, change=px - prev,
            change_pct=(px / prev - 1) * 100, precision=2, updated_at="14:32:05", high=max(px, prev) * 1.003,
            low=min(px, prev) * 0.997, amount=amt, volume_ratio=vr, date=TODAY,
        )
    return quotes


def make_intraday(q: Quote, slots: int = 202) -> IntradayData:
    rnd = random.Random(int(q.raw_code))
    start = q.open_price or q.prev_close
    vol = max(abs(q.price - q.prev_close) * 0.12, q.prev_close * 0.0008)
    walk = [start]
    for _ in range(slots - 1):
        walk.append(walk[-1] + (rnd.random() - 0.5) * vol)
    k = (q.price - walk[-1]) / (slots - 1)
    prices = [v + k * i for i, v in enumerate(walk)]
    pts, total, cum_amt = [], 0.0, 0.0
    base_amt = max(q.amount / max(slots, 1), 1e6)
    for i, p in enumerate(prices):
        total += p
        # U 型成交量：早盘和尾盘偏大，中间夹几次脉冲放量
        u_shape = 1.9 if i < 15 else (1.5 if i > slots - 15 else 0.75)
        spike = 2.4 if i in (22, 85, 152) else 1.0
        m_amt = base_amt * u_shape * spike * (0.55 + rnd.random() * 0.9)
        m_vol = m_amt / max(p * 100.0, 1.0)
        cum_amt += m_amt
        pts.append(IntradayPoint(time_str=slot_to_time(i), price=round(p, q.precision + 1), avg_price=total / (i + 1),
                                 volume=m_vol, amount=m_amt, cum_amount=cum_amt))
    return IntradayData(code=q.code, name=q.name, date=TODAY, prev_close=q.prev_close, points=pts,
                        high_price=max(prices), low_price=min(prices), precision=q.precision, is_index=q.code in dict((c, 1) for c, *_ in INDICES))


def make_kline(q: Quote, n: int = 60):
    rnd = random.Random(int(q.raw_code) + 7)
    bars, c = [], 1.0
    for i in range(n):
        o = c
        cl = o * (1 + (rnd.random() - 0.47) * 0.034)
        bars.append([o, max(o, cl) * (1 + rnd.random() * 0.011), min(o, cl) * (1 - rnd.random() * 0.011), cl,
                     (0.6 + rnd.random() * 1.4) * 1.2e5])
        c = cl
    k = q.price / c
    return [KBar(date=f"2026-{9 + i // 22:02d}-{1 + i % 22:02d}", open=b[0] * k, close=b[3] * k, high=b[1] * k, low=b[2] * k, volume=b[4]) for i, b in enumerate(bars)]


def new_store(ready: bool = True, holdings: bool = True, watch: bool = True) -> Store:
    store = Store(Path(tempfile.mkdtemp(prefix="sf_smoke_")))
    names = {c[0]: c[1] for c in STOCKS}
    if holdings:
        for code, shares, cost in HOLD:
            store.set_position(code, shares, cost, name=names[code])
        # 今天在长江电力上做了个 T：走势线上会出现 B / S 两个操作点
        store.trade("sh600900", "buy", 28.31, 500, 1.35, name="长江电力", when=f"{TODAY} 10:12:00")
        store.trade("sh600900", "sell", 28.52, 500, 8.6, name="长江电力", when=f"{TODAY} 14:05:00")
    if ready:
        store.set_account(principal=100000.0, cash=24512.60)
    if watch:
        for code in WATCH:
            store.add_watch(code)
    if holdings:
        # 给长江电力挂一条防守跌破价预警，验证图表防守虚线与详情提示
        store.config.alerts.append(PriceAlert(code="sh600900", enabled=True, low_price=28.18))
        store.save_config()
    return store


def make_vol_baseline() -> MarketVolumeBaseline:
    # 昨日全天 1.38 万亿，14:32 (slot 213) 累计 1.12 万亿 -> 今天 1.192 万亿相当于放量 +720亿(+6.4%)，预估 1.47万亿
    prev_slots = {s: 1.38e12 * (s / 241.0) ** 0.88 for s in range(242)}
    prev_slots[213] = 1.12e12
    return MarketVolumeBaseline(days=[DayVolumeCurve(date="2026-01-01", slot_amounts=prev_slots, full_amount=1.38e12)])


def build(qapp, store: Store, theme: str = "dark", orb_style: str = "liquid", privacy: bool = False, mode: str = "full",
          orb_size: int = 60, quiet_orb: bool = False) -> FloaterApp:
    store.config.settings.theme = theme
    store.config.settings.orb_style = orb_style
    store.config.settings.privacy_mode = privacy
    store.config.settings.panel_mode = mode
    store.config.settings.orb_size = orb_size
    store.config.settings.orb_quiet = quiet_orb
    store.config.settings.orb_idle_fade = False
    ctl = FloaterApp(qapp, store, live=False)
    quotes = make_quotes()
    ctl.quotes = quotes
    ctl.intraday = {code: make_intraday(q) for code, q in quotes.items()}
    ctl._kline = {(code, ctl._today): make_kline(q) for code, q in quotes.items()}
    ctl.market_vol_baseline = make_vol_baseline()
    ctl._last_update = "14:32:05"
    ctl._recompute()
    ctl.orb.set_state(ctl._orb_state())
    for w in (ctl.orb, ctl.full, ctl.quiet):
        w.setAttribute(Qt.WA_DontShowOnScreen, True)
    ctl.orb.restore(1700, 640, "")
    ctl.orb.show()
    return ctl


def backdrop(w: int, h: int, light: bool) -> QImage:
    img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
    p = QPainter(img)
    g = QLinearGradient(0, 0, w, h)
    if light:
        g.setColorAt(0, QColor("#C9D3DE"))
        g.setColorAt(1, QColor("#E7ECF1"))
    else:
        g.setColorAt(0, QColor("#24303D"))
        g.setColorAt(1, QColor("#3B4A5A"))
    p.fillRect(QRectF(0, 0, w, h), g)
    p.end()
    return img


def save_on_backdrop(pix, path: Path, light: bool, pad: int = 16) -> None:
    dpr = pix.devicePixelRatio()  # 高分屏下 grab 出来的是物理像素
    img = backdrop(int(pix.width() + pad * 2 * dpr), int(pix.height() + pad * 2 * dpr), light)
    img.setDevicePixelRatio(dpr)
    p = QPainter(img)
    p.drawPixmap(pad, pad, pix)
    p.end()
    img.save(str(path))


def shoot_panel(ctl: FloaterApp, out: Path, name: str, light: bool = False) -> None:
    ctl.show_panel(activate=False)
    QApplication.processEvents()
    ctl.panel.refresh()
    QApplication.processEvents()
    save_on_backdrop(ctl.panel.grab(), out / f"{name}.png", light)
    print("saved", name)


def orb_sheet(qapp, out: Path) -> None:
    """三种球 × 几种状态 × 三套主题，拼成一张图。"""
    store = new_store()
    cells = []
    for theme in ("dark", "light", "stealth"):
        row = []
        for style in ("liquid", "ring", "glass"):
            for case in ("up", "down", "privacy", "dim"):
                ctl = build(qapp, store, theme, style, privacy=(case == "privacy"))
                st = ctl._orb_state()
                if case == "down":
                    st.main, st.sub, st.value, st.pct = "-1.2万", "-2.31%", -12000.0, -2.31
                if case == "dim":
                    st.dim, st.animate = True, False
                ctl.orb.set_state(st)
                QApplication.processEvents()
                row.append(ctl.orb.grab())
                ctl.orb.close()
                ctl.panel.close()
        cells.append((theme, row))
    first = cells[0][1][0]
    dpr = first.devicePixelRatio()
    cw, ch = int(first.width() / dpr), int(first.height() / dpr)
    img = QImage(int((cw * 12 + 40) * dpr), int((ch * 3 + 40) * dpr), QImage.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    p = QPainter(img)
    for r, (theme, row) in enumerate(cells):
        bg = backdrop(int(img.width()), int((ch + 14) * dpr), theme == "light")
        bg.setDevicePixelRatio(dpr)
        p.drawImage(QPoint(0, 20 + r * ch - 7), bg)
        for i, pix in enumerate(row):
            p.drawPixmap(20 + i * cw, 20 + r * ch, pix)
    p.end()
    img.save(str(out / "orbs.png"))
    print("saved orbs")


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "smoke_out")
    out.mkdir(parents=True, exist_ok=True)
    floater_mod.get_market_status = lambda now=None: ("交易中", True)  # 截图固定成盘中状态
    qapp = QApplication.instance() or QApplication(sys.argv)

    orb_sheet(qapp, out)

    for theme in ("dark", "light", "stealth"):
        light = theme == "light"
        ctl = build(qapp, new_store(), theme)
        shoot_panel(ctl, out, f"panel_{theme}", light)
        if theme == "stealth":
            ctl.panel.close(); ctl.orb.close()
            continue
        ctl.toggle_detail("sh600900")
        shoot_panel(ctl, out, f"panel_{theme}_detail_t", light)
        ctl.set_chart_mode("k")
        ctl.panel.detail.seg.set_current("k", emit=True)
        shoot_panel(ctl, out, f"panel_{theme}_detail_k", light)
        ctl.set_chart_mode("t")
        ctl.panel.detail.seg.set_current("t", emit=True)
        ctl.toggle_detail("sh600900")
        ctl.toggle_index("sh000001")
        shoot_panel(ctl, out, f"panel_{theme}_index", light)
        ctl.toggle_index("sh000001")
        ctl.set_tab("w")
        shoot_panel(ctl, out, f"panel_{theme}_watch", light)
        ctl.toggle_detail("sh601899")
        shoot_panel(ctl, out, f"panel_{theme}_watch_detail", light)
        ctl.panel.close(); ctl.orb.close()

    ctl = build(qapp, new_store(), "dark", privacy=True)
    ctl.toggle_detail("sz300750")
    shoot_panel(ctl, out, "panel_dark_privacy", False)
    ctl.panel.close(); ctl.orb.close()

    ctl = build(qapp, new_store(ready=False), "dark")
    shoot_panel(ctl, out, "panel_dark_not_ready", False)
    ctl.panel.close(); ctl.orb.close()

    ctl = build(qapp, new_store(ready=False, holdings=False, watch=False), "dark")
    shoot_panel(ctl, out, "panel_dark_empty", False)
    ctl.set_tab("w")
    shoot_panel(ctl, out, "panel_dark_empty_watch", False)
    ctl.panel.close(); ctl.orb.close()

    # 精简清单（摸鱼用，默认）+ 小号低调球
    for theme in ("light", "dark", "stealth"):
        light = theme == "light"
        ctl = build(qapp, new_store(), theme, "ring", mode="quiet", orb_size=46, quiet_orb=True)
        shoot_panel(ctl, out, f"quiet_{theme}", light)
        save_on_backdrop(ctl.orb.grab(), out / f"quiet_{theme}_orb.png", light)
        ctl.toggle_detail("sh600900")
        shoot_panel(ctl, out, f"quiet_{theme}_detail", light)
        if theme in ("light", "dark"):
            ctl.toggle_quiet_curve()  # 今日收益曲线展开
            shoot_panel(ctl, out, f"quiet_{theme}_curve", light)
            body = ctl.quiet.body
            for i, (hit, geom, _k, _b, _p) in enumerate(list(body._curves)):  # 模拟鼠标停在线上（离屏，不动真鼠标）
                body._hover_pos = QPointF(geom.rect.left() + geom.rect.width() * 0.45, hit.center().y())
                save_on_backdrop(ctl.quiet.grab(), out / f"quiet_{theme}_hover{i}.png", light)
            body._hover_pos = None
            ctl.toggle_quiet_curve()
        ctl.toggle_index("sh000001")  # 点开上证
        shoot_panel(ctl, out, f"quiet_{theme}_index", light)
        ctl.toggle_index("sh000001")
        if theme == "light":
            ctl.set_tab("w")
            ctl.toggle_detail("sh601899")
            shoot_panel(ctl, out, "quiet_light_watch_detail", light)
            ctl.toggle_privacy()
            ctl.set_tab("h")
            shoot_panel(ctl, out, "quiet_light_privacy", light)
        ctl.quiet.close(); ctl.full.close(); ctl.orb.close()
    ctl = build(qapp, new_store(ready=False, holdings=False, watch=False), "light", "ring", mode="quiet", orb_size=46, quiet_orb=True)
    shoot_panel(ctl, out, "quiet_light_empty", True)
    ctl.quiet.close(); ctl.orb.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
