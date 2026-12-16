"""粘贴持仓（同花顺等）解析与比对的测试。数据全是编的。"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "desktop"), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.portfolio import Holding
from app.sync import diff_holdings, parse_holdings_text


class TestParseHoldings(unittest.TestCase):
    def test_tab_table_with_header(self) -> None:
        text = (
            "证券代码\t证券名称\t股票余额\t可用余额\t冻结数量\t成本价\t市价\t盈亏\t盈亏比例(%)\t市值\n"
            "600900\t长江电力\t1500\t1000\t0\t27.554\t28.460\t1359.00\t3.29\t42690.00\n"
            "510300\t沪深300ETF\t2000\t2000\t0\t3.800\t3.985\t370.00\t4.87\t7970.00\n"
            "601318\t中国平安\t0\t0\t0\t0.000\t52.180\t0.00\t0.00\t0.00\n"
        )
        rows, problems = parse_holdings_text(text)
        self.assertEqual(problems, [])
        self.assertEqual([(r.code, r.name, r.shares, r.cost) for r in rows],
                         [("sh600900", "长江电力", 1500, 27.554), ("sh510300", "沪深300ETF", 2000, 3.8)])

    def test_other_column_names_and_csv(self) -> None:
        text = (
            '证券代码,证券名称,实际数量,可用余额,参考成本价,当前价\n'
            '="300750",宁德时代,100,100,251.300,268.40\n'
            '="000001",平安银行,"2,000",2000,10.215,10.80\n'
        )
        rows, _ = parse_holdings_text(text)
        self.assertEqual([(r.code, r.shares, r.cost) for r in rows], [("sz300750", 100, 251.3), ("sz000001", 2000, 10.215)])

    def test_no_header_guess(self) -> None:
        text = "600900 长江电力 1500 1000 27.554 28.46\n随便一行字\n"
        rows, problems = parse_holdings_text(text)
        self.assertEqual([(r.code, r.shares, r.cost) for r in rows], [("sh600900", 1500, 27.554)])
        self.assertEqual(problems, [])
        _, problems = parse_holdings_text("600900 长江电力 很多\n")
        self.assertEqual(len(problems), 1)

    def test_diff(self) -> None:
        text = "证券代码\t证券名称\t股票余额\t成本价\n600900\t长江电力\t1500\t27.554\n300750\t宁德时代\t100\t251.300\n510300\t沪深300ETF\t2000\t3.800\n"
        rows, _ = parse_holdings_text(text)
        have = [Holding("sh600900", 27.1, 1000), Holding("sh510300", 3.8, 2000), Holding("sh601318", 54.02, 300)]
        changes = {c.code: c.action for c in diff_holdings(rows, have, {})}
        self.assertEqual(changes, {"sh600900": "change", "sz300750": "add", "sh510300": "same", "sh601318": "remove"})


class TestErrLog(unittest.TestCase):
    def test_writes_only_on_error(self) -> None:
        import sys
        import tempfile
        import threading
        from pathlib import Path

        from app import errlog

        old_hook, old_thread = sys.excepthook, threading.excepthook
        try:
            with tempfile.TemporaryDirectory() as tmp:
                errlog.install(Path(tmp))
                log = Path(tmp) / errlog.LOG_NAME
                self.assertFalse(log.exists())  # 没出错就不写
                errlog.write("RuntimeError: 测试用的错误")
                self.assertIn("测试用的错误", log.read_text(encoding="utf-8"))
        finally:
            sys.excepthook, threading.excepthook = old_hook, old_thread
            errlog._path = None


if __name__ == "__main__":
    unittest.main()
