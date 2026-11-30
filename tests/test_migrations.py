"""迁移守卫单测。

要证明三件事：
1. init_db 可以重复跑（原来 executescript 全量跑，加列第二次就报 duplicate column）
2. 已应用的迁移不会重跑，版本表不重复
3. 迁移后 7 张新表与 median 列都在
"""
import tempfile
import unittest
from pathlib import Path

from collector import config, store

# 期望的版本号从注册表推导，而不是写死 [1, 2]：
# 写死的话，每加一个迁移这个用例都要改一次，改的人会顺手把断言跟上，
# 它就从「守卫」退化成「复述实现」。
EXPECTED = [1] + [v for v, _ in store.MIGRATIONS]


class TestMigrations(unittest.TestCase):

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "m.db"
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def test_versions_recorded(self):
        with store.connect() as conn:
            self.assertEqual(store.applied_versions(conn), EXPECTED)

    def test_repeat_init_is_noop(self):
        """这是本项的核心：连跑三次不能报错，版本也不能重复。"""
        store.init_db()
        store.init_db()
        with store.connect() as conn:
            self.assertEqual(store.applied_versions(conn), EXPECTED)
            n = conn.execute("SELECT COUNT(*) c FROM _migrations").fetchone()["c"]
            self.assertEqual(n, len(EXPECTED))

    def test_new_tables_exist(self):
        with store.connect() as conn:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("_migrations", "item_ids", "rent_quotes", "labels",
                  "forecasts", "bucket_stats", "events", "alert_log"):
            self.assertIn(t, names, f"缺表 {t}")

    def test_snapshot_has_median(self):
        with store.connect() as conn:
            cols = store._columns(conn, "price_snapshots")
        self.assertIn("median", cols)
        # 旧列必须还在，否则等于静默改了别人的表
        for c in ("sell_min", "buy_max", "sell_cnt", "buy_cnt", "volume"):
            self.assertIn(c, cols)

    def test_snapshot_fields_match_signature(self):
        """SNAPSHOT_FIELDS 与 save_snapshot 的 keyword-only 形参必须一致。

        run.py 拿它做白名单过滤；两边一漂移就会静默丢字段
        （median 就是这样被白采了几个月）。
        """
        import inspect
        sig = inspect.signature(store.save_snapshot)
        # ts 是时间索引，不是数据字段，单独处理，不算在 SNAPSHOT_FIELDS 里
        params = {n for n, p in sig.parameters.items()
                  if p.kind == inspect.Parameter.KEYWORD_ONLY and n != "ts"}
        self.assertEqual(set(store.SNAPSHOT_FIELDS), params)

    def test_item_ids_roundtrip(self):
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "A | B (Factory New)",
                                       "cn_name": "AB"}])
            item_id = conn.execute("SELECT id FROM items").fetchone()["id"]
            store.set_item_id(conn, item_id, "uu", "12345")
            # 重复写同一个平台应更新而不是插入第二行
            store.set_item_id(conn, item_id, "uu", "67890")
            m = store.item_ids(conn, "uu")
            self.assertEqual(m[item_id], "67890")
            self.assertEqual(len(m), 1)

    def test_label_upsert_idempotent(self):
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "A | B (Factory New)"}])
            item_id = conn.execute("SELECT id FROM items").fetchone()["id"]
            for _ in range(3):
                store.save_label(conn, item_id, "2026-01-01T00:00:00+00:00", 14,
                                 100.0, 110.0, 0.09, 0.02)
            self.assertEqual(store.label_count(conn, 14), 1)


if __name__ == "__main__":
    unittest.main()
