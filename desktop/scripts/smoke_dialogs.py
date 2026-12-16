"""弹窗冒烟截图：记一笔、录入 / 修改持仓、预警、加自选、设置各页，暗夜 + 浅色，外加几张素色隐蔽。

全部用假数据（临时数据目录 + 假行情），不联网、不碰真实数据目录、不注册老板键，窗口不会出现在屏幕上。
用法：.venv\\Scripts\\python.exe scripts\\smoke_dialogs.py <输出目录>
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="sf_dialogs_"))
os.environ["STOCKFLOATER_DATA_DIR"] = str(TMP)  # 万一有代码走 paths.data_dir()，也落在临时目录

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app.ui.dialogs as D  # noqa: E402
from app.portfolio import PriceAlert  # noqa: E402
from app.quote_service import Quote, SearchHit  # noqa: E402
from app.store import Store  # noqa: E402
from app.ui.theme import get_palette  # noqa: E402


def _q(code: str, name: str, price: float, prev: float, prec: int = 2) -> Quote:
    return Quote(
        code=code, raw_code=code[2:], name=name, price=price, prev_close=prev, open_price=prev,
        change=price - prev, change_pct=(price / prev - 1) * 100, precision=prec, updated_at="14:20:36",
    )


QUOTES = {
    "sh600900": _q("sh600900", "长江电力", 28.46, 28.22),
    "sh601318": _q("sh601318", "中国平安", 52.18, 52.57),
    "sh510300": _q("sh510300", "沪深300ETF", 3.985, 3.962, 3),
    "sh601899": _q("sh601899", "紫金矿业", 18.94, 18.56),
    "sz002594": _q("sz002594", "比亚迪", 312.50, 308.12),
    "sh600036": _q("sh600036", "招商银行", 44.12, 44.00),
}


def fake_fetch(codes, timeout=3.5):
    return {c: QUOTES[c] for c in codes if c in QUOTES}, None


D.LOOKUP_FETCHER = fake_fetch
D.fetch_quotes = fake_fetch  # 双保险：模块里任何地方都不会真的联网

SEARCH_DATA = [
    SearchHit("sh601318", "中国平安", "zgpa", ""),
    SearchHit("sz000001", "平安银行", "payh", ""),
    SearchHit("sz001359", "平安电工", "padg", ""),
    SearchHit("sh510300", "沪深300ETF华泰柏瑞", "hs300etfhtbr", "ETF"),
    SearchHit("sh688981", "中芯国际", "zxgj", "科创板"),
]


def fake_search(keyword, timeout=3.0, limit=12):
    k = keyword.strip().lower()
    return [h for h in SEARCH_DATA if k in h.name.lower() or k in h.pinyin or k in h.code[2:]]


D.SEARCH_FETCHER = fake_search
D.search_securities = fake_search


def make_store() -> Store:
    store = Store(TMP)
    store.set_position("sh600900", 1000, 27.10, name="长江电力")
    store.set_position("sh601318", 300, 54.02, name="中国平安")
    store.set_position("sh510300", 2000, 3.80, name="沪深300ETF")
    store.set_account(principal=100000, cash=24512.60)
    store.add_watch("sh601899")
    store.add_watch("sz002594")
    store.config.alerts = [
        PriceAlert(code="sh600900", enabled=True, high_price=30.0),
        PriceAlert(code="sh600900", enabled=False, pct_limit=3.0),
    ]
    store.save_config()
    return store


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir()) / "sf_dialog_shots"
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    store = make_store()
    shots = []

    def pump(seconds: float = 0.05) -> None:
        end = time.time() + seconds
        while True:
            app.processEvents()
            if time.time() >= end:
                break
            time.sleep(0.01)

    def shot(name: str, dlg, setup=None, wait: float = 0.05) -> None:
        dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
        dlg.show()
        pump(0.02)
        if setup is not None:
            setup(dlg)
        pump(wait)
        path = out / f"{name}.png"
        dlg.grab().save(str(path))
        shots.append(str(path))
        dlg.done(0)
        dlg.deleteLater()
        pump(0.01)

    def wait_lookup(dlg, seconds: float = 2.0) -> None:
        end = time.time() + seconds
        while time.time() < end and dlg.stock.status == "pending":
            pump(0.05)

    for theme in ("dark", "light"):
        pal = get_palette(theme)

        def buy(d):
            d.ed_shares.setText("500")
            d._on_chip("500", 500)
            d.shares_field.force_focus = True
            d.shares_field.update()

        shot(f"{theme}_01_trade_buy", D.TradeDialog(store, QUOTES, pal, code="sh600900", side="buy"), buy)

        def sell(d):
            d._on_chip("全部", 300)
            d.shares_field.force_focus = True

        shot(f"{theme}_02_trade_sell", D.TradeDialog(store, QUOTES, pal, code="sh601318", side="sell"), sell)

        def sell_error(d):
            d.ed_shares.setText("500")

        shot(f"{theme}_03_trade_error", D.TradeDialog(store, QUOTES, pal, code="sh601318", side="sell"), sell_error)

        def backfill(d):
            d.ed_shares.setText("200")
            d.ed_fee.setText("5.00")
            d._on_fee_edited("5.00")
            d._show_time(True)
            d.ed_price.setText("3.912")
            d._on_price_edited("3.912")

        shot(f"{theme}_04_trade_backfill", D.TradeDialog(store, QUOTES, pal, code="sh510300", side="buy"), backfill)
        shot(f"{theme}_05_trade_empty", D.TradeDialog(store, QUOTES, pal))

        def lookup_new(d):
            d.stock.set_text("002594")
            wait_lookup(d)
            d.stock._show_display()
            d.ed_shares.setText("100")

        shot(f"{theme}_06_trade_lookup", D.TradeDialog(store, {}, pal), lookup_new, wait=0.1)

        def holding_new(d):
            d.stock.set_text("601899")
            wait_lookup(d)
            d.stock._show_display()
            d.ed_shares.setText("800")
            d.ed_cost.setText("17.62")

        shot(f"{theme}_07_holding_new", D.HoldingDialog(store, QUOTES, pal), holding_new, wait=0.1)

        def holding_edit(d):
            d.ed_shares.setText("1200")
            d.ed_cost.setText("26.8")

        shot(f"{theme}_08_holding_edit", D.HoldingDialog(store, QUOTES, pal, code="sh600900"), holding_edit)
        shot(f"{theme}_09_holding_delete", D.HoldingDialog(store, QUOTES, pal, code="sh600900"), lambda d: d._ask_delete(True))
        shot(f"{theme}_10_alert", D.AlertDialog(store, QUOTES, pal, "sh600900"))

        def alert_bad(d):
            tog, _f, ed, _e = d.rows["low"]
            ed.setText("31")
            d._on_edit("low")
            d._refresh()

        shot(f"{theme}_11_alert_error", D.AlertDialog(store, QUOTES, pal, "sh600900"), alert_bad)

        def watch(d):
            d.stock.set_text("600036")
            wait_lookup(d)
            d.stock._show_display()

        shot(f"{theme}_12_watch_found", D.WatchDialog(store, {}, pal), watch, wait=0.1)

        def watch_missing(d):
            d.stock.set_text("688999")
            wait_lookup(d)

        shot(f"{theme}_13_watch_missing", D.WatchDialog(store, {}, pal), watch_missing, wait=0.1)

        for i, page in enumerate(("look", "habit", "data")):
            shot(f"{theme}_{14 + i}_settings_{page}", D.SettingsDialog(store, pal), lambda d, pg=page: d._show_page(pg))
        shot(f"{theme}_17_settings_fees", D.SettingsDialog(store, pal), lambda d: (d._show_page("data"), d._show_fees(True)))

        # 从同花顺同步持仓：粘一段假的持仓表
        paste = (
            "证券代码\t证券名称\t股票余额\t可用余额\t冻结数量\t成本价\t市价\n"
            "600900\t长江电力\t1500\t1500\t0\t27.554\t28.460\n"
            "510300\t沪深300ETF\t2000\t2000\t0\t3.800\t3.985\n"
            "601899\t紫金矿业\t800\t800\t0\t18.200\t18.940\n"
        )
        shot(f"{theme}_19_sync", D.SyncDialog(store, QUOTES, pal), lambda d: d.edit.setPlainText(paste))

        def batch(d):  # 改一只的成本、填现金
            d.rows[0][3].setText("27.250")
            d.cash_edit.setText("24480.15")

        shot(f"{theme}_20_batch", D.BatchEditDialog(store, QUOTES, pal), batch)

    # 输汉字 / 拼音搜全市场：候选列表是单独的弹出窗口，离屏打开后拼到弹窗截图上
    for theme, keyword in (("light", "pa"), ("dark", "平安")):
        pal = get_palette(theme)
        dlg = D.TradeDialog(store, QUOTES, pal)
        dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
        popup = dlg.stock.completer.popup()
        popup.setAttribute(Qt.WA_DontShowOnScreen, True)
        dlg.show()
        pump(0.05)
        dlg.stock.start_edit()
        dlg.stock.edit.setText(keyword)
        dlg.stock._on_text(keyword)
        end = time.time() + 2.0
        while time.time() < end and dlg.stock.model.rowCount() < 2:
            pump(0.05)
        dlg.stock._open_popup(select_first=True)
        pump(0.1)
        img = dlg.grab().toImage()
        from PySide6.QtGui import QPainter  # noqa: E402

        p = QPainter(img)
        off = popup.mapToGlobal(popup.rect().topLeft()) - dlg.mapToGlobal(dlg.rect().topLeft())
        p.drawPixmap(off, popup.grab())
        p.end()
        path = out / f"{theme}_18_search_{'pinyin' if keyword.isascii() else 'hanzi'}.png"
        img.save(str(path))
        shots.append(str(path))
        print("search rows:", dlg.stock.model.stringList())
        popup.hide()
        dlg.done(0)
        dlg.deleteLater()
        pump(0.01)

    pal = get_palette("stealth")
    shot("stealth_01_trade_buy", D.TradeDialog(store, QUOTES, pal, code="sh600900", side="buy"), lambda d: d.ed_shares.setText("500"))
    shot("stealth_02_settings_look", D.SettingsDialog(store, pal))

    # 设置里切主题时整窗换色
    def switch_theme(d):
        d._set_theme("light")

    shot("dark_to_light_settings_switch", D.SettingsDialog(store, get_palette("dark")), switch_theme)

    print("\n".join(shots))
    print("data dir (temp):", TMP)
    return 0


if __name__ == "__main__":
    sys.exit(main())
