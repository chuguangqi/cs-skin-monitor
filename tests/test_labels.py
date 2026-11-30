"""标签单测。

本文件要钉死的四件事，任何一条松动，后面的预测全是假的：

1. **无前视**：给 asof 截断后，加多少未来数据都不改变历史标签
2. **出场价必须是 buy_max**：用 sell_min 出场会把亏损算成盈利
3. **右删失**：未满 14 天的锚点不生成标签，不填充
4. **不重叠**：相邻锚点间隔 ≥ horizon，否则样本自相关
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, fees, store
from collector.forecast import labels

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def _seed(conn, item_id, days, sell=100.0, buy=95.0, src="buff", start=BASE):
    for i in range(days):
        ts = (start + timedelta(days=i)).isoformat()
        store.save_snapshot(conn, item_id, src, sell_min=sell, buy_max=buy, ts=ts)


class TestLabelDefinition(unittest.TestCase):

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "l.db"
        store.init_db()
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "T | A (Factory New)",
                                       "cn_name": "A"}])
            self.item = conn.execute("SELECT id FROM items").fetchone()["id"]

    def tearDown(self):
        config.DB_PATH = self._old

    def test_exit_price_is_buy_max_not_sell_min(self):
        """进场 100，出场只有买盘 95 —— 扣 1.5% 费后必然是亏的。

        如果实现里误用 sell_min 当出场价，结果会变成 -1.5%（几乎打平），
        这个断言就会失败。
        """
        with store.connect() as conn:
            _seed(conn, self.item, 45)
            got = labels.item_labels(conn, self.item, horizon_days=14)
        self.assertEqual(len(got), 2)
        _ts, entry, exit_price, ret = got[0]
        self.assertEqual(entry, 100.0)
        self.assertEqual(exit_price, 95.0)

        expect = float(fees.net_proceeds("buff", 95.0)) / 100.0 - 1
        self.assertAlmostEqual(ret, expect, places=6)
        self.assertLess(ret, -0.05)          # 明确是亏损，不是打平

    def test_fee_is_deducted(self):
        """不扣费的话 ret 会高 1.5 个点左右，必须能测出来。"""
        with store.connect() as conn:
            _seed(conn, self.item, 45)
            got = labels.item_labels(conn, self.item, horizon_days=14)
        ret = got[0][3]
        no_fee = 95.0 / 100.0 - 1
        self.assertLess(ret, no_fee - 0.01)

    def test_right_censoring(self):
        """45 天数据 → 2 个标签；只给 20 天视角 → 0 个。"""
        with store.connect() as conn:
            _seed(conn, self.item, 45)
            self.assertEqual(len(labels.item_labels(conn, self.item, 14)), 2)
            # 锚点前 20 天内不可能有已完成的 14 天窗口
            early = BASE + timedelta(days=20)
            self.assertEqual(
                len(labels.item_labels(conn, self.item, 14, asof=early)), 0)

    def test_anchors_do_not_overlap(self):
        with store.connect() as conn:
            _seed(conn, self.item, 60)
            rows = labels._series(conn, self.item, "buff")
        picked = labels.anchors(rows, 14)
        self.assertGreaterEqual(len(picked), 3)
        for a, b in zip(picked, picked[1:]):
            gap = labels._dt(b["ts"]) - labels._dt(a["ts"])
            self.assertGreaterEqual(gap.days, 14, f"锚点间隔 {gap} 小于 horizon")

    def test_only_last_point_of_each_bucket(self):
        """桶内取最后一点，不是第一点——否则锚点会越来越旧。"""
        with store.connect() as conn:
            _seed(conn, self.item, 60)
            rows = labels._series(conn, self.item, "buff")
            picked = labels.anchors(rows, 14)
        self.assertEqual(labels._dt(picked[0]["ts"]), BASE + timedelta(days=13))


class TestNoLookahead(unittest.TestCase):
    """最关键的一条：加未来数据不能改变历史结论。"""

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "n.db"
        store.init_db()
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "T | A (Factory New)"}])
            self.item = conn.execute("SELECT id FROM items").fetchone()["id"]

    def tearDown(self):
        config.DB_PATH = self._old

    def test_future_data_does_not_change_past_labels(self):
        asof = BASE + timedelta(days=30)

        # 场景一：库里只有 30 天数据
        with store.connect() as conn:
            _seed(conn, self.item, 30)
            before = labels.item_labels(conn, self.item, 14, asof=asof)

        # 场景二：同一批数据，但又补了 30 天"未来"
        with store.connect() as conn:
            _seed(conn, self.item, 60)
            after = labels.item_labels(conn, self.item, 14, asof=asof)

        self.assertEqual(before, after)
        self.assertEqual(len(before), 1)

    def test_numeric_filter_needs_buy_max(self):
        """没有买盘价的快照不能当出场点——返回 None 就跳过，不能拿卖价顶替。"""
        with store.connect() as conn:
            for i in range(20):
                ts = (BASE + timedelta(days=i)).isoformat()
                store.save_snapshot(conn, self.item, "buff", sell_min=100.0, ts=ts)
            got = labels.item_labels(conn, self.item, 14)
        self.assertEqual(got, [])


class TestExcessReturn(unittest.TestCase):

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "e.db"
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def test_excess_is_relative_to_pool(self):
        """同涨同跌必须被剥掉：两个标的都涨 20%，超额收益都应为 0。"""
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "T | A (Factory New)"},
                {"market_hash_name": "T | B (Factory New)"},
            ])
            ids = [r["id"] for r in store.active_items(conn)]
            for iid in ids:
                _seed(conn, iid, 45, sell=100.0, buy=95.0, start=BASE)
            r = labels.build_labels(conn, 14)
            self.assertEqual(r["labels"], 4)
            rows = conn.execute("SELECT ret_net, ret_excess FROM labels").fetchall()
        for row in rows:
            self.assertAlmostEqual(row["ret_excess"], 0.0, places=9)

    def test_divergence_shows_as_signed_excess(self):
        """一个涨一个跌 → 超额一正一负，且中位数为 0 时二者互为相反数。"""
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "T | A (Factory New)"},
                {"market_hash_name": "T | B (Factory New)"},
            ])
            a, b = [r["id"] for r in store.active_items(conn)]
            # A：价格不动
            _seed(conn, a, 45, sell=100.0, buy=95.0, start=BASE)
            # B：一路涨到 200
            for i in range(45):
                ts = (BASE + timedelta(days=i)).isoformat()
                p = 100.0 + i * 5
                store.save_snapshot(conn, b, "buff", sell_min=p, buy_max=p * 0.95, ts=ts)

            labels.build_labels(conn, 14)
            ea = conn.execute("SELECT ret_excess FROM labels WHERE item_id=?", (a,)).fetchone()
            eb = conn.execute("SELECT ret_excess FROM labels WHERE item_id=?", (b,)).fetchone()

        self.assertLess(ea["ret_excess"], 0)
        self.assertGreater(eb["ret_excess"], 0)
        self.assertAlmostEqual(ea["ret_excess"] + eb["ret_excess"], 0.0, places=9)

    def test_empty_pool_returns_zero(self):
        with store.connect() as conn:
            r = labels.build_labels(conn, 14)
        self.assertEqual(r["labels"], 0)
        self.assertEqual(r["items"], 0)


if __name__ == "__main__":
    unittest.main()
