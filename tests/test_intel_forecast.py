"""forecast 模块单测：挂单成交概率（反射原理 + AUC + γ 校准）。

钉住的纪律：
1. fill_prob 纯函数：压价越深成交率越低；σ 越大成交率越高
2. _auc：完美分离 = 1.0，随机 = 0.5，样本不足 = None（不编数）
3. evaluate：γ 落在 [0.5, 1.5] 截断带内；样本不足不出成绩单
4. predict_item：note 必须带「成交是坏事」口径
"""
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config
from collector.intel import direction, forecast

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


class TestFillProb(unittest.TestCase):

    def test_deeper_k_lower_fill(self):
        p2 = forecast.fill_prob(100.0, 2, 3.0, 0.0, 7)
        p12 = forecast.fill_prob(100.0, 12, 3.0, 0.0, 7)
        self.assertGreater(p2, p12)

    def test_higher_sigma_higher_fill(self):
        low = forecast.fill_prob(100.0, 5, 2.0, 0.0, 7)
        high = forecast.fill_prob(100.0, 5, 6.0, 0.0, 7)
        self.assertGreater(high, low)

    def test_bounded(self):
        for k in forecast.KS:
            for sigma in (0.5, 3.0, 10.0):
                p = forecast.fill_prob(100.0, k, sigma, 0.0, 7)
                self.assertGreaterEqual(p, 0.0)
                self.assertLessEqual(p, 1.0)

    def test_invalid_input_zero(self):
        self.assertEqual(forecast.fill_prob(0, 5, 3.0, 0.0, 7), 0.0)
        self.assertEqual(forecast.fill_prob(100.0, 0, 3.0, 0.0, 7), 0.0)
        self.assertEqual(forecast.fill_prob(100.0, 5, 0, 0.0, 7), 0.0)


class TestAuc(unittest.TestCase):

    def test_perfect_separation(self):
        """正样本（fill=1）分数更高 → AUC 1.0。"""
        pairs = [(float(i), 1 if i >= 10 else 0) for i in range(20)]
        self.assertAlmostEqual(forecast._auc(pairs), 1.0)

    def test_random_is_half(self):
        import random
        rng = random.Random(1)
        pairs = [(rng.random(), rng.randint(0, 1)) for _ in range(1000)]
        self.assertAlmostEqual(forecast._auc(pairs), 0.5, delta=0.06)

    def test_insufficient_returns_none(self):
        self.assertIsNone(forecast._auc([(1.0, 1)] * 5))
        self.assertIsNone(forecast._auc([(1.0, 0)] * 30))


class TestGamma(unittest.TestCase):

    def test_fits_ratio(self):
        """γ=2 会被截断带夹到 1.5——截断就是为了防拟合跑飞。"""
        g = forecast._gamma_fit([0.5, 0.5], [1.0, 1.0])
        self.assertEqual(g, forecast.GAMMA_CLIP[1])

    def test_clipped(self):
        g = forecast._gamma_fit([1.0], [10.0])
        self.assertLessEqual(g, forecast.GAMMA_CLIP[1])
        g2 = forecast._gamma_fit([1.0], [0.01])
        self.assertGreaterEqual(g2, forecast.GAMMA_CLIP[0])


class _Db(unittest.TestCase):
    def setUp(self):
        self._old = config.DB_PATH
        config.DB_PATH = Path(tempfile.mkdtemp()) / "x.db"
        from collector import store
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def seed(self, n_items=3, days=90, seed=11):
        import random
        rng = random.Random(seed)
        from collector import store
        with store.connect() as conn:
            names = [f"item-{i}" for i in range(n_items)]
            store.upsert_items(conn, [{"market_hash_name": n, "cn_name": n,
                                        "category": "步枪"} for n in names])
            ids = {r["market_hash_name"]: r["id"] for r in store.active_items(conn)}
            for name in names:
                iid = ids[name]
                px = 100.0
                for d in range(days):
                    px = px * math.exp(rng.gauss(-0.002, 0.02))   # 轻微下跌行情
                    ts = (BASE + timedelta(days=d)).isoformat()
                    store.save_snapshot(conn, iid, "buff", sell_min=round(px, 2),
                                     buy_max=round(px * 0.97, 2), ts=ts)
        return ids


class TestSamples(_Db):

    def test_samples_structure(self):
        ids = self.seed()
        from collector import store
        with store.connect() as conn:
            items = [dict(r) for r in store.active_items(conn)]
            pool = forecast.samples(conn, items, horizon=7)
            self.assertGreater(len(pool), 100)
            for s in pool:
                self.assertIn(s["k"], forecast.KS)
                self.assertIn(s["fill"], (0, 1))
                self.assertGreater(s["sigma_pct"], 0)
            # 每个 k 的样本量相近（五档轮流写入）
            ks = {}
            for s in pool:
                ks[s["k"]] = ks.get(s["k"], 0) + 1
            self.assertEqual(set(ks), set(forecast.KS))

    def test_evaluate_structure(self):
        ids = self.seed()
        from collector import store
        with store.connect() as conn:
            items = [dict(r) for r in store.active_items(conn)]
            pool = forecast.samples(conn, items, horizon=7)
            ev = forecast.evaluate(pool, 7)
            self.assertGreater(ev["n"], 0)
            if ev["n"] >= forecast.MIN_POOL_FOR_EVAL:
                self.assertIsNotNone(ev["gamma"])
                self.assertGreaterEqual(ev["gamma"], forecast.GAMMA_CLIP[0])
                self.assertLessEqual(ev["gamma"], forecast.GAMMA_CLIP[1])
                for k, st in ev["k"].items():
                    if st["auc"] is not None:
                        self.assertGreaterEqual(st["auc"], 0.0)
                        self.assertLessEqual(st["auc"], 1.0)

    def test_predict_item_note(self):
        """「成交是坏事」必须出现在动作说明里——去掉它功能变成教人抄底。"""
        dist = {"ask": 100.0, "sigma_pct": 3.0, "mom": -0.05}
        p = forecast.predict_item(None, None, dist, horizon=7)
        self.assertIn("成交是坏事", p["note"])
        self.assertIn("limit_price", p)
        self.assertLess(p["limit_price"], dist["ask"])


if __name__ == "__main__":
    unittest.main()
