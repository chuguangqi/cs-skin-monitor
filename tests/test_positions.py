"""持仓账本：买入录入 / 卖出落账 / 净盈亏口径 / 看板渲染。

P&L 口径与 fees 一致：cost = cost_to_buy（买入含费），
proceeds = net_proceeds（卖出含费），pnl = proceeds/cost - 1。
"""
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector import config, store  # noqa: E402


class TestRecordSale(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp()) / "t.db"
        config.DB_PATH = tmp
        store.init_db()
        self.cm = store.connect()
        self.conn = self.cm.__enter__()
        store.upsert_items(self.conn, [
            {"market_hash_name": "Desert Eagle | Corinthian (Factory New)",
             "cn_name": "科林斯遗产", "buff_goods_id": "34402"},
        ])
        self.conn.commit()
        self.item_id = self.conn.execute(
            "SELECT id FROM items").fetchone()["id"]

    def tearDown(self):
        self.cm.__exit__(None, None, None)      # __exit__ 自带 rollback+close

    def _buy(self, price=6.50):
        store.save_position(self.conn, self.item_id, price)

    def test_no_position_returns_none(self):
        got = store.record_sale(self.conn, self.item_id, 7.0)
        self.assertIsNone(got)

    def test_pnl_with_fees(self):
        # BUFF 费率：cost = 6.50/(1-0.01)，proceeds = 7.20*(1-0.015)
        self._buy(6.50)
        got = store.record_sale(self.conn, self.item_id, 7.20)
        self.assertIsNotNone(got)
        from collector.fees import cost_to_buy, net_proceeds
        expected = net_proceeds("buff", 7.20) / cost_to_buy("buff", 6.50) - 1
        self.assertAlmostEqual(got["pnl_pct"], expected, places=6)
        self.assertAlmostEqual(got["pnl_cny"],
                              net_proceeds("buff", 7.20) - cost_to_buy("buff", 6.50),
                              places=2)

    def test_sale_closes_position(self):
        self._buy(6.50)
        store.record_sale(self.conn, self.item_id, 7.20)
        self.assertIsNone(store.open_position(self.conn, self.item_id))
        n = self.conn.execute(
            "SELECT COUNT(*) FROM realized_trades").fetchone()[0]
        self.assertEqual(n, 1)

    def test_realized_listed(self):
        self._buy(6.50)
        store.record_sale(self.conn, self.item_id, 7.20)
        rows = store.realized_trades(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cn_name"], "科林斯遗产")


class TestCliSell(unittest.TestCase):
    def test_sell_unknown_item(self):
        import argparse
        from collector.run import cmd_sell
        args = argparse.Namespace(sell=["不存在", "7.0"], sell_platform="buff")
        rc = cmd_sell(args)
        self.assertEqual(rc, 1)

    def test_sell_no_position(self):
        import argparse
        from collector.run import cmd_sell
        tmp = Path(tempfile.mkdtemp()) / "t.db"
        config.DB_PATH = tmp
        store.init_db()
        cm = store.connect()
        conn = cm.__enter__()
        try:
            store.upsert_items(conn, [
                {"market_hash_name": "X | Y", "cn_name": "测试品"}])
            conn.commit()
            item_id = conn.execute("SELECT id FROM items").fetchone()["id"]
        finally:
            cm.__exit__(None, None, None)
        args = argparse.Namespace(sell=["测试品", "7.0"], sell_platform="buff")
        rc = cmd_sell(args)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
