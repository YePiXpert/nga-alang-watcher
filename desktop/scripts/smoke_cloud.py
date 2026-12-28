"""全离屏冒烟截图脚本：渲染 CloudHubDialog 与 QuietPanel 三套主题效果（绝不弹出桌面窗口）。"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile

_DESKTOP_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _DESKTOP_DIR.parent
for _p in (str(_REPO_ROOT), str(_DESKTOP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app.portfolio import PriceAlert
from app.quote_service import Quote
from app.store import Store
from app.ui.cloud_hub import CloudHubDialog
from app.ui.floater import FloaterApp


def run_smoke(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication(sys.argv)
    saved: list[Path] = []

    with tempfile.TemporaryDirectory() as td:
        store = Store(Path(td))
        store.set_account(principal=100000.0, cash=5226.14, note="smoke")
        store.set_position("sh588170", 110000, 0.8013, name="科创半导体ETF")
        store.set_position("sz300570", 100, 131.2925, name="太辰光")
        store.config.alerts = [PriceAlert(code="sz300570", enabled=True, high_price=140.0, low_price=125.0)]
        store.config.watchlist = ["sz300308", "sh688012"]
        store.save_config()

        ctl = FloaterApp(app, store=store, live=False)
        ctl.cloud_online = True
        ctl.quotes = {
            "sh588170": Quote("sh588170", "588170", "科创半导体ETF", 0.821, 0.818, 0.809, 0.003, 0.37, 3, "14:30:57"),
            "sz300570": Quote("sz300570", "300570", "太辰光", 132.66, 130.30, 127.03, 2.36, 1.81, 2, "14:30:57"),
            "sh000001": Quote("sh000001", "000001", "上证指数", 3630.50, 3627.56, 3608.43, 2.94, 0.08, 2, "14:30:57"),
            "sz300308": Quote("sz300308", "300308", "中际旭创", 444.94, 418.18, 412.55, 26.76, 6.40, 2, "14:30:57"),
        }
        ctl._recompute()

        hub_data = {
            "state_revision": 4,
            "brief": {
                "symbol_code": "sh588170",
                "symbol_name": "科创半导体ETF",
                "symbol_price": 0.821,
                "symbol_chg": 0.37,
                "signal_light": "neutral",
                "signal_text": "偏强运行",
                "levels_auto": True,
                "box_low": 0.79,
                "box_high": 0.835,
                "stop_loss": 0.766,
                "sentiment": {"score": 62, "label": "回暖", "summary": "情绪62分(回暖) | 涨停54 跌停20 炸板22%"},
                "market_volume": {"total_amount_yi": 14820.0, "vol_trend_label": "↗缩转放"},
            },
            "events": [
                {
                    "id": 12,
                    "time_str": "2026-12-16 14:30:10",
                    "category": "sentinel",
                    "title": "[高抛区] 科创半导体ETF 触及 BOLL上轨 0.824",
                    "body": "当前 0.821 (+0.37%)，上方逼近压力区。",
                    "ai_brief": "中际旭创拉升抽血，可逢高先把机动仓减回底仓。",
                },
                {
                    "id": 11,
                    "time_str": "2026-12-16 14:15:02",
                    "category": "alang",
                    "title": "[重点·盘面] -阿狼- #2680 (14:14)",
                    "body": "二线光只用看太辰光就行了，紧盯大光量能。",
                },
            ],
            "alang_posts": [
                {"lou": 2680, "post_date": "2026-12-16 14:14", "category": "重点·盘面", "body_text": "二线光只用看太辰光就行了。"},
            ],
            "screener": {
                "date": "2026-12-16",
                "pool_total": 20,
                "to_judge": [{"code": "sh600712", "name": "南宁百货", "days": 1, "close": 4.97, "checks": [{"label": "板块", "ok": None, "text": "一般零售 20 日 -2.1%"}]}],
                "sentiment": {"summary": "情绪62分(回暖) | 涨停54 跌停20"},
                "report_text": "【缩量双跌停·12/16】没有符合的\n1. 南宁百货 600712　收盘 4.97",
            },
            "nightly_review": {
                "date": "2026-12-15",
                "model": "deepseek-flash",
                "alang_count": 18,
                "content": "【一、今日盘面】外围承压下科创50与半导体设备抗跌。",
            },
        }

        dlg = CloudHubDialog(ctl)
        dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
        dlg.set_connection_state(True, 4)
        dlg.update_hub_data(hub_data)

        for theme in ("dark", "light", "stealth"):
            ctl.settings.theme = theme
            ctl._apply_settings()
            dlg.apply_palette(ctl.palette)
            dlg.show()
            app.processEvents()
            p_hub = out_dir / f"cloud_hub_{theme}.png"
            dlg.grab_card().save(str(p_hub))
            saved.append(p_hub)

            if theme == "dark":
                ctl.quiet.setAttribute(Qt.WA_DontShowOnScreen, True)
                ctl.quiet.refresh()
                ctl.quiet.setWindowOpacity(1.0)
                ctl.quiet.show()
                app.processEvents()
                p_quiet = out_dir / "quiet_panel_with_cloud.png"
                ctl.quiet.grab().save(str(p_quiet))
                ctl.quiet.hide()
                saved.append(p_quiet)

        dlg.hide()
    return saved


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(os.getcwd()) / "smoke_out"
    files = run_smoke(dest)
    print("GENERATED:", [str(f) for f in files])
