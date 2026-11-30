"""横截面定价单测。

这一层最容易犯的错不是算错，而是**方向反了**或**把「相对便宜」说成「会涨」**。
所以测试钉的是：

1. 六个信号的方向：越便宜分越高，涨上去的标的必须往后排
2. 分位同分取平均秩：全池相同时一律 50 分，不凭空造高低差
3. 跨截面必须共用一个时点：报价超时的不许混进来
4. 板块内相对：同板块只有自己时退回全池基准，而不是恒等于 0
5. 缺失信号不崩，按可用信号重新归一
6. 估值分位取 asof 之前的数据，补未来价格不改变历史结论
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, cross_section, dataset, store

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


class TestPctRank(unittest.TestCase):

    def test_monotonic_and_bounds(self):
        got = cross_section.pct_rank({"a": 1, "b": 2, "c": 3, "d": 4})
        self.assertEqual(got["a"], 12.5)
        self.assertEqual(got["d"], 87.5)
        self.assertLess(got["a"], got["b"])

    def test_ties_get_half_mass(self):
        """三个同分 + 一个最高：同分的都是 37.5，最高 87.5，不排出假高低。"""
        got = cross_section.pct_rank({"a": 5, "b": 5, "c": 5, "d": 9})
        self.assertEqual(got["a"], 37.5)
        self.assertEqual(got["b"], 37.5)
        self.assertEqual(got["d"], 87.5)

    def test_all_equal_is_fifty(self):
        got = cross_section.pct_rank({"a": 7, "b": 7, "c": 7})
        self.assertEqual(set(got.values()), {50.0})

    def test_none_is_dropped_not_zeroed(self):
        got = cross_section.pct_rank({"a": 1, "b": None, "c": 3})
        self.assertNotIn("b", got)
        self.assertEqual(len(got), 2)

    def test_single_item_is_fifty(self):
        self.assertEqual(cross_section.pct_rank({"only": 1.0}), {"only": 50.0})


class _Db(unittest.TestCase):
    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "x.db"
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def seed(self, spec):
        """spec: [(market_hash_name, cn_name, category, [价格...], {kwargs})]"""
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": s[0], "cn_name": s[1],
                                       "category": s[2]} for s in spec])
            ids = {r["market_hash_name"]: r["id"] for r in store.active_items(conn)}
            for name, _cn, _cat, prices, kw in spec:
                iid = ids[name]
                for i, p in enumerate(prices):
                    ts = (BASE + timedelta(days=i)).isoformat()
                    store.save_snapshot(
                        conn, iid, "buff", sell_min=round(p, 2),
                        buy_max=round(p * kw.get("buy_ratio", 0.95), 2),
                        sell_cnt=kw.get("sell_cnt", 100),
                        buy_cnt=kw.get("buy_cnt", 50), ts=ts)
        return ids


class TestSignals(_Db):

    def test_value_pct_is_low_when_at_historical_low(self):
        pairs = [(BASE.date() + timedelta(days=i), p)
                 for i, p in enumerate([100.0] * 20 + [80.0])]
        share, n = cross_section._value_pct(pairs, pairs[-1][0])
        self.assertEqual(n, 21)
        self.assertAlmostEqual(share, 1 / 21, places=6)
        self.assertGreater(1 - share, 0.9)          # 越接近历史低位，信号越大

    def test_value_pct_is_high_when_at_historical_high(self):
        pairs = [(BASE.date() + timedelta(days=i), 80.0 + i) for i in range(20)]
        share, _n = cross_section._value_pct(pairs, pairs[-1][0])
        self.assertAlmostEqual(share, 1.0, places=6)

    def test_short_history_gives_no_signal(self):
        pairs = [(BASE.date() + timedelta(days=i), 100.0) for i in range(5)]
        share, n = cross_section._value_pct(pairs, pairs[-1][0])
        self.assertIsNone(share)
        self.assertEqual(n, 5)

    def test_value_pct_ignores_future_rows(self):
        """补一段更低的未来价格，asof 时点的历史分位必须不变。"""
        rows = [{"ts": (BASE + timedelta(days=i)).isoformat(),
                 "sell_min": 100.0 + i, "buy_max": 95.0 + i} for i in range(30)]
        asof = rows[20]["ts"]
        a, _ = cross_section._value_pct(dataset.daily_closes(rows, asof), asof)
        poisoned = rows + [{"ts": (BASE + timedelta(days=i)).isoformat(),
                            "sell_min": 1.0, "buy_max": 1.0} for i in range(30, 45)]
        b, _ = cross_section._value_pct(dataset.daily_closes(poisoned, asof), asof)
        self.assertEqual(a, b)


class TestRank(_Db):

    def test_cheap_item_ranks_first(self):
        """A 一路跌到历史低位、买盘厚；B 刚涨到高位、买盘薄。A 必须排第一。"""
        self.seed([
            ("T | 便宜 (Factory New)", "便宜", "步枪",
             [100.0] * 20 + [95.0, 90.0, 85.0, 80.0], {"buy_cnt": 80}),
            ("T | 贵 (Factory New)", "贵", "步枪",
             [80.0] * 20 + [90.0, 100.0, 110.0, 120.0], {"buy_cnt": 10}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn, src="buff", platform="buff")
        self.assertEqual(res["pool"], 2)
        self.assertEqual(res["rows"][0]["name"], "便宜")
        self.assertGreater(res["rows"][0]["score"], res["rows"][1]["score"])
        top, bottom = res["rows"][0], res["rows"][1]
        # 只有两个标的时分位是 75 / 25，不是 100 / 0——小池子的分辨率本身就粗
        self.assertGreater(top["parts"]["value"], bottom["parts"]["value"])
        self.assertGreater(top["parts"]["demand"], bottom["parts"]["demand"])
        self.assertIn("还在跌", top["flags"])       # 便宜但仍在下跌，必须标出来

    def test_degenerate_signal_cannot_move_score(self):
        """两个标的只差在取整噪声（摩擦差 0.02 个点），分数必须一模一样。

        这是修过的一个真实缺陷：退化信号只打标记、照旧参与加权时，
        按分取整的 0.02 差别能排出 25 / 75 的分位差，于是噪声决定了名次。
        """
        self.seed([
            ("T | A (Factory New)", "A", "步枪", [100.0] * 20, {"buy_ratio": 0.95}),
            ("T | B (Factory New)", "B", "步枪", [100.0] * 20, {"buy_ratio": 0.9502}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn)
        a, b = (next(r for r in res["rows"] if r["name"] == n) for n in "AB")
        self.assertAlmostEqual(a["friction_pct"], b["friction_pct"], places=1)
        self.assertNotEqual(a["friction_pct"], b["friction_pct"])   # 确实有噪声差
        self.assertIn("friction", res["degenerate"])
        self.assertEqual(a["score"], b["score"])

    def test_rows_sorted_by_score_desc(self):
        self.seed([
            ("T | A (Factory New)", "A", "步枪", [100.0] * 20 + [90.0], {"buy_cnt": 90}),
            ("T | B (Factory New)", "B", "步枪", [100.0] * 21, {"buy_cnt": 50}),
            ("T | C (Factory New)", "C", "步枪", [100.0] * 10 + [120.0] * 11,
             {"buy_cnt": 5}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn)
        scores = [r["score"] for r in res["rows"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual([r["rank"] for r in res["rows"]], [1, 2, 3])

    def test_stale_quote_is_excluded(self):
        """B 的最后报价比 asof 早 3 天，不能混进当日横截面。"""
        self.seed([
            ("T | 新 (Factory New)", "新", "步枪", [100.0] * 20, {}),
            ("T | 旧 (Factory New)", "旧", "步枪", [100.0] * 17, {}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn)
        self.assertEqual(res["pool"], 1)
        self.assertEqual(res["rows"][0]["name"], "新")
        self.assertEqual(res["excluded"][0]["name"], "旧")
        self.assertGreater(res["excluded"][0]["age_h"], 48)

    def test_constant_signal_is_flagged_as_degenerate(self):
        """全池买卖价差相同 → 摩擦这项没有区分力，必须如实标出。"""
        self.seed([
            ("T | A (Factory New)", "A", "步枪", [100.0] * 20, {}),
            ("T | B (Factory New)", "B", "步枪", [200.0] * 20, {}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn)
        self.assertIn("friction", res["degenerate"])

    def test_missing_signal_renormalizes(self):
        """A 缺求购数 → demand 不参与加权，按剩余信号归一，而不是当成 0 分。

        用三个标的，避免「全池同值 → 信号退化」把这项测成别的东西。
        """
        self.seed([
            ("T | A (Factory New)", "A", "步枪", [100.0] * 20, {"buy_cnt": None}),
            ("T | B (Factory New)", "B", "步枪", [100.0] * 19 + [90.0], {"buy_cnt": 50}),
            ("T | C (Factory New)", "C", "步枪", [100.0] * 15 + [130.0] * 5,
             {"buy_cnt": 150}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn)
        rows = {r["name"]: r for r in res["rows"]}
        self.assertNotIn("demand", rows["A"]["used"])
        self.assertIn("demand", rows["B"]["used"])
        self.assertLess(rows["A"]["n_used"], rows["B"]["n_used"])
        self.assertIsNotNone(rows["A"]["score"])
        # 跌下来的 B 综合分应高于涨上去的 C
        self.assertGreater(rows["B"]["score"], rows["C"]["score"])

    def test_single_member_category_falls_back_to_pool(self):
        """孤票的板块中位数就是它自己，必须退回全池基准，否则这一项恒为 0。"""
        self.seed([
            ("T | A (Factory New)", "A", "步枪", [100.0] * 20 + [80.0], {}),
            ("T | B (Factory New)", "B", "匕首", [100.0] * 21, {}),
        ])
        with store.connect() as conn:
            res = cross_section.rank(conn)
        scopes = {r["name"]: r["peer_scope"] for r in res["rows"]}
        self.assertEqual(set(scopes.values()), {"全池"})
        # 跌下来的 A 在「板块内相对」上仍应拿到更高的分
        a = next(r for r in res["rows"] if r["name"] == "A")
        b = next(r for r in res["rows"] if r["name"] == "B")
        self.assertGreater(a["parts"]["peer"], b["parts"]["peer"])

    def test_no_bid_price_means_friction_unknown(self):
        """只有卖一价（Steam 就是这样）→ 摩擦算不出来，必须是 None 而不是 0。

        把「未知」写成 0 会让「价格不涨过这个数就是亏」的门槛凭空消失，
        这是会让结论整体偏乐观的一种错。
        """
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "T | A (Factory New)", "cn_name": "A"},
                {"market_hash_name": "T | B (Factory New)", "cn_name": "B"},
            ])
            ids = [r["id"] for r in store.active_items(conn)]
            for iid, series in zip(ids, ([100.0] * 20, [100.0] * 19 + [80.0])):
                for i, p in enumerate(series):
                    store.save_snapshot(
                        conn, iid, "steam", sell_min=p, sell_cnt=100,
                        ts=(BASE + timedelta(days=i)).isoformat())
            res = cross_section.rank(conn, src="steam", platform="steam")
        self.assertEqual(res["pool"], 2)
        for r in res["rows"]:
            self.assertIsNone(r["friction_pct"])
            self.assertIsNotNone(r["score"])
            self.assertNotIn("friction", r["used"])

    def test_rank_is_deterministic(self):
        self.seed([
            ("T | A (Factory New)", "A", "步枪", [100.0] * 20, {}),
            ("T | B (Factory New)", "B", "步枪", [100.0] * 19 + [90.0], {}),
        ])
        with store.connect() as conn:
            a = cross_section.rank(conn)
            b = cross_section.rank(conn)
        self.assertEqual([r["name"] for r in a["rows"]], [r["name"] for r in b["rows"]])
        self.assertEqual([r["score"] for r in a["rows"]], [r["score"] for r in b["rows"]])

    def test_empty_pool(self):
        with store.connect() as conn:
            res = cross_section.rank(conn)
        self.assertEqual(res["rows"], [])
        self.assertEqual(res["pool"], 0)


if __name__ == "__main__":
    unittest.main()
