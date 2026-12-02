"""store 的信号查询：按标的过滤（自选分析的数据源）。"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector import store, config  # noqa: E402


class TestRecentSignalsByItem(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp()) / "t.db"
        config.DB_PATH = tmp
        store.init_db()
        self.cm = store.connect()
        self.conn = self.cm.__enter__()
        store.upsert_items(self.conn, [
            {"market_hash_name": "A | X", "cn_name": "甲"},
            {"market_hash_name": "B | Y", "cn_name": "乙"},
        ])
        ids = {r["cn_name"]: r["id"]
               for r in self.conn.execute("SELECT id, cn_name FROM items")}
        self.conn.commit()
        self.id_a = ids["甲"]
        self.id_b = ids["乙"]
        for i in range(3):
            self.conn.execute(
                "INSERT INTO signals (item_id, ts, rule, level, message) "
                "VALUES (?, ?, ?, ?, ?)",
                (self.id_a, f"2026-12-02T0{i}:00:00+00:00", "drop_24h", "strong", "甲跌"))
        for i in range(2):
            self.conn.execute(
                "INSERT INTO signals (item_id, ts, rule, level, message) "
                "VALUES (?, ?, ?, ?, ?)",
                (self.id_b, f"2026-12-02T0{i}:00:00+00:00", "pump_early", "watch", "乙涨"))
        self.conn.commit()

    def tearDown(self):
        self.cm.__exit__(None, None, None)

    def test_filters_by_item(self):
        rows = store.recent_signals_by_item(self.conn, self.id_a)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["item_id"] == self.id_a for r in rows))

    def test_other_item_excluded(self):
        rows = store.recent_signals_by_item(self.conn, self.id_b)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["rule"] for r in rows}, {"pump_early"})

    def test_limit(self):
        rows = store.recent_signals_by_item(self.conn, self.id_a, limit=2)
        self.assertEqual(len(rows), 2)

    def test_includes_item_names(self):
        rows = store.recent_signals_by_item(self.conn, self.id_a)
        self.assertEqual(rows[0]["cn_name"], "甲")


if __name__ == "__main__":
    unittest.main()
