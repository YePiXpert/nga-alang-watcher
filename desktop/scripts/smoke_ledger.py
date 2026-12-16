"""操作记录窗口、修改流水弹窗、删除 / 撤销确认框的截图自检。

    .venv\\Scripts\\python.exe scripts\\smoke_ledger.py <输出目录>

全部用临时目录和编出来的假数据，不联网、不读真实数据目录、不注册老板键；
窗口带 WA_DontShowOnScreen，只在内存里画，不会出现在屏幕上。
假账里特意带了转入、分红、对账、设本金这些旧版的资金流水，确认它们照样能列出来、能改。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 先把数据目录指到临时目录，万一哪里用了默认目录也不会碰到真实数据
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="sf_ledger_smoke_"))
os.environ["STOCKFLOATER_DATA_DIR"] = str(_TMP_ROOT / "default")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from app.ledger import DEPOSIT, DIVIDEND, Entry  # noqa: E402
from app.portfolio import estimate_trade_fee, get_today_str  # noqa: E402
from app.quote_service import Quote  # noqa: E402
from app.store import Store  # noqa: E402
from app.ui.ledger_window import ConfirmDialog, EntryDialog, LedgerWindow  # noqa: E402
from app.ui.theme import get_palette  # noqa: E402

NAMES = {"sh600900": "长江电力", "sh601318": "中国平安", "sz300750": "宁德时代", "sh510300": "沪深300ETF", "sh601899": "紫金矿业", "sh600036": "招商银行"}


def quote(code: str, price: float, prev: float, prec: int = 2) -> Quote:
    return Quote(code, code[2:], NAMES.get(code, "测试"), price, prev, prev, price - prev, (price / prev - 1) * 100, prec, "14:20:36")


QUOTES = {
    "sh600900": quote("sh600900", 28.46, 28.22),
    "sh601318": quote("sh601318", 52.18, 52.57),
    "sz300750": quote("sz300750", 268.40, 262.34),
    "sh510300": quote("sh510300", 3.985, 3.962, 3),
    "sh601899": quote("sh601899", 18.94, 18.56),
}


def weekdays_back(today: date, n: int) -> list:
    out, d = [], today
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


def ts(d: date, hm: str) -> str:
    return f"{d.isoformat()} {hm}:00"


def last_entry_id(store: Store) -> str:
    return store.ledger.entries[-1].id


def seed_main(store: Store, today: date) -> dict:
    """编一套看起来像样的账：旧版的设本金 / 现金、期初持仓、几笔买卖、一笔改过费用、转入、分红、对账。"""
    wd = weekdays_back(today, 18)
    ids = {}
    store.set_account(principal=100000, cash=72900, note="开始用账本")  # 旧版留下的设本金 + 对账
    for e in store.ledger.entries[-2:]:
        store.update_entry(e.id, time=ts(wd[0], "09:00"))
    store.set_position("sh600900", 1000, 27.10, name="长江电力", note="录入已有持仓")
    ids["open"] = last_entry_id(store)
    store.update_entry(ids["open"], time=ts(wd[0], "09:01"))

    def trade(code, side, price, shares, d, hm, fee=None, note=""):
        est, _ = estimate_trade_fee(code, side, price, shares, store.config.settings.fee_rates)
        store.trade(code, side, price, shares, est if fee is None else fee, name=NAMES[code], fee_auto=est, when=ts(d, hm), note=note)
        return last_entry_id(store)

    trade("sh601318", "buy", 54.02, 500, wd[1], "10:15")
    trade("sh510300", "buy", 3.800, 2000, wd[2], "13:20")
    trade("sh601899", "buy", 18.20, 1000, wd[3], "09:41")
    ids["sell"] = trade("sh601318", "sell", 53.10, 200, wd[5], "14:05")
    store.add_cash_entry(DEPOSIT, 20000, note="银证转账", when=ts(wd[7], "09:12"))
    ids["deposit"] = last_entry_id(store)
    ids["revised"] = trade("sz300750", "buy", 251.30, 100, wd[8], "09:45", fee=5.00, note="分两笔成交")
    trade("sh601899", "sell", 18.15, 1000, wd[10], "10:30")
    store.add_cash_entry(DIVIDEND, 820, code="sh600900", name="长江电力", when=ts(wd[12], "15:00"))
    ids["dividend"] = last_entry_id(store)
    store.set_account(cash=round(store.state.cash + 12.34, 2), note="按券商 App 对账")
    ids["cash_set"] = last_entry_id(store)
    store.update_entry(ids["cash_set"], time=ts(wd[13], "15:30"))
    ids["buy"] = trade("sh600900", "buy", 28.31, 500, wd[-2], "10:42")
    for i in range(30):  # 再补一些较早的流水，看滚动
        d = wd[0] - timedelta(days=40 - i)
        if d.weekday() >= 5:
            continue
        store.set_position("sh600036", 100 + i * 100, 40 + i * 0.1, name="招商银行", note="以前的调整")
        store.update_entry(last_entry_id(store), time=ts(d, "10:00"))
    store.remove_position("sh600036", name="招商银行")
    store.update_entry(last_entry_id(store), time=ts(wd[0] - timedelta(days=5), "10:00"))
    ids["principal_set"] = next(e.id for e in store.ledger.entries if e.kind == "principal_set")
    return ids


def seed_broken(store: Store) -> None:
    """没设本金和现金、只有持仓和买卖，外加一笔没生效的流水（卖出超过当时持仓），看警示样式。"""
    store.set_position("sh600900", 1000, 27.10, name="长江电力", note="录入已有持仓")
    store.set_position("sh601318", 300, 54.02, name="中国平安")
    store.trade("sh600900", "buy", 28.31, 500, 1.35, name="长江电力", fee_auto=1.35)
    store.ledger.add(Entry(kind="sell", time="2026-01-05 10:00:00", code="sh601318", name="中国平安", price=50.0, shares=800, fee=5.0))
    store.ledger.save()
    store.refresh()


def grab(w: QWidget, path: Path, app: QApplication) -> None:
    w.setAttribute(Qt.WA_DontShowOnScreen, True)
    w.show()
    for _ in range(3):
        app.processEvents()
    w.grab().save(str(path))
    print("saved", path)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication(sys.argv)
    today = date.fromisoformat(get_today_str())

    store = Store(_TMP_ROOT / "main")
    ids = seed_main(store, today)

    # 操作记录：三套主题
    for theme in ("dark", "light", "stealth"):
        w = LedgerWindow(store, QUOTES, get_palette(theme))
        grab(w, out / f"ledger_flow_{theme}.png", app)

    # 鼠标停在第二行的删除图标上
    w = LedgerWindow(store, QUOTES, get_palette("dark"))
    w.setAttribute(Qt.WA_DontShowOnScreen, True)
    w.show()
    app.processEvents()
    w.flow._set_hover(1, "trash")
    grab(w, out / "ledger_flow_hover_dark.png", app)

    # 隐私模式
    store.config.settings.privacy_mode = True
    w = LedgerWindow(store, QUOTES, get_palette("dark"))
    grab(w, out / "ledger_flow_privacy.png", app)
    store.config.settings.privacy_mode = False

    # 行情没到齐 + 状态条消息
    w = LedgerWindow(store, {k: v for k, v in QUOTES.items() if k != "sz300750"}, get_palette("dark"))
    w.status.show_status("已保存修改，费率已校准：股票佣金 万0.854 → 万0.900")
    grab(w, out / "ledger_flow_partial_quotes.png", app)

    # 一笔没生效的流水
    broken = Store(_TMP_ROOT / "broken")
    seed_broken(broken)
    w = LedgerWindow(broken, QUOTES, get_palette("dark"))
    grab(w, out / "ledger_flow_invalid_dark.png", app)

    # 空账本
    w = LedgerWindow(Store(_TMP_ROOT / "empty"), {}, get_palette("light"))
    grab(w, out / "ledger_flow_empty_light.png", app)

    # 修改流水
    pal = get_palette("dark")
    d = EntryDialog(store, pal, ids["buy"])
    assert d.ed_fee is not None and d.chk_cal is not None
    d.ed_fee.setText("1.50")
    d.chk_cal.setChecked(True)
    grab(d, out / "entry_buy_calibrate_dark.png", app)
    d = EntryDialog(store, pal, ids["revised"])
    grab(d, out / "entry_revised_dark.png", app)
    d = EntryDialog(store, get_palette("light"), ids["sell"])
    assert d.ed_shares is not None
    d.ed_shares.setText("600")  # 超过当时持仓，看实时报错
    assert not d.btn_save.isEnabled()
    grab(d, out / "entry_sell_error_light.png", app)
    d = EntryDialog(store, get_palette("light"), ids["open"])
    grab(d, out / "entry_open_light.png", app)
    # 旧版的资金类流水：能打开、能改金额、能看删除确认
    d = EntryDialog(store, pal, ids["deposit"])
    assert d.ed_amount is not None
    d.ed_amount.setText("25000")
    grab(d, out / "entry_deposit_dark.png", app)
    for key in ("dividend", "cash_set", "principal_set"):
        d = EntryDialog(store, get_palette("light"), ids[key])
        assert d.ed_amount is not None
        d.ed_amount.setText("900")
        grab(d, out / f"entry_{key}_light.png", app)
    d = EntryDialog(store, pal, ids["deposit"])
    d.footer.setCurrentIndex(1)
    grab(d, out / "entry_delete_confirm_dark.png", app)

    # 撤销 / 删除确认框
    w = LedgerWindow(store, QUOTES, pal)
    last = store.ledger.get(ids["buy"])
    assert last is not None
    cf = ConfirmDialog(pal, "撤销最近一笔", "这是最近录入的一笔。撤销后，持仓和成本会自动重算。", "撤销", entry=w._entry_card(last))
    grab(cf, out / "confirm_undo_dark.png", app)
    dep = store.ledger.get(ids["deposit"])
    assert dep is not None
    cf = ConfirmDialog(get_palette("light"), "删除这笔流水", "删掉以后，持仓和成本会按剩下的流水重新算。", "删除", entry=w._entry_card(dep))
    grab(cf, out / "confirm_delete_light.png", app)

    # 真的改一笔、删一笔资金类流水（不经过弹窗的 exec，直接走 Store），列表照样能刷新
    store.update_entry(ids["dividend"], amount=900.0)
    store.delete_entry(ids["deposit"])
    w.refresh()
    assert all(r.id != ids["deposit"] for r in w.flow.rows)

    # 接口冒烟：refresh / set_quotes / set_tab / 改账后发 changed
    w = LedgerWindow(store, QUOTES, pal, tab="calendar")
    assert w.current_tab() == "flow"
    hits = []
    w.changed.connect(lambda: hits.append(1))
    w.set_quotes({k: quote(k, v.price * 1.01, v.prev_close, v.precision) for k, v in QUOTES.items()})
    w.set_tab("stocks")  # 只有流水这一页，传什么都显示流水
    assert w.current_tab() == "flow"
    w.set_tab("flow")
    w.refresh()
    w._after_change("测试")
    assert hits == [1]
    w.set_palette(get_palette("light"))
    grab(w, out / "ledger_flow_theme_switched.png", app)
    print("api ok; entries:", len(store.ledger.entries), "errors:", len(store.state.errors()))
    for wd in app.topLevelWidgets():
        wd.close()
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP_ROOT, ignore_errors=True)  # 假数据用完就删
    sys.exit(code)
