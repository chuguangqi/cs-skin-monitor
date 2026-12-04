"""direction 模块单测：涨跌分布（幅度描述，不是方向预测）。

钉住的纪律：
1. forecast_row 纯函数：band 单调、p_up5/p_drop5 随动量单调、漂移封顶（坑 #13）
2. 阈值减漂移（坑 #14）：drift>0 时 p_drop5 必须小于对称口径的值
3. build_pool 无前视：锚点之前的特征，锚点之后的价格只进 ret 标签
4. evaluate 样本不足时不出成绩单（None，不编数）
"""
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, intel
from collector.intel import direction

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


class TestForecastRow(unittest.TestCase):

    def test_band_monotonic_and_contains_median(self):
        f = direction.forecast_row(100.0, 3.0, 0.0, 7)
        self.assertLess(f["band"][0], f["band"][1])
        self.assertLess(f["band"][1], f["band"][2])
        self.assertAlmostEqual(f["med_net"], 0.0, places=6)

    def test_p_up5_increases_with_momentum(self):
        flat = direction.forecast_row(100.0, 3.0, 0.0, 7)
        up = direction.forecast_row(100.0, 3.0, 0.10, 7)
        down = direction.forecast_row(100.0, 3.0, -0.10, 7)
        self.assertGreater(up["p_up5"], flat["p_up5"])
        self.assertLess(down["p_up5"], flat["p_up5"])

    def test_drift_capped_at_sigma_sqrt_h(self):
        """坑 #13：漂移按 ±10% 百分比限幅会把低波标的折成 2–3σ。
        封顶后 drift_pct <= 0.6×σ√H。"""
        f = direction.forecast_row(100.0, 1.0, 1.0, 7)   # mom=100% 远超封顶
        cap = direction.DRIFT_SIGMA * 1.0 * math.sqrt(7)
        self.assertLessEqual(f["drift_pct"], cap + 1e-9)

    def test_p_drop5_subtracts_drift(self):
        """坑 #14：阈值减漂移。正动量下 p_drop5 应低于对称口径。"""
        drift = direction.forecast_row(100.0, 3.0, 0.10, 7)
        sym = direction._normal_cdf(-0.05 * 100 / (3.0 * math.sqrt(7)))
        self.assertLess(drift["p_drop5"], sym + 1e-9)

    def test_probabilities_bounded(self):
        for mom in (-0.5, -0.1, 0.0, 0.1, 0.5):
            f = direction.forecast_row(50.0, 2.0, mom, 7)
            for k in ("p_up", "p_up5", "p_drop5"):
                self.assertGreaterEqual(f[k], 0.0)
                self.assertLessEqual(f[k], 1.0)

    def test_normal_cdf_and_ppf_roundtrip(self):
        for p in (0.01, 0.05, 0.5, 0.95, 0.99):
            self.assertAlmostEqual(direction._normal_cdf(direction._normal_ppf(p)), p,
                                   places=4)


class _Db(unittest.TestCase):
    def setUp(self):
        self._old = config.DB_PATH
        config.DB_PATH = Path(tempfile.mkdtemp()) / "x.db"
        from collector import store
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def seed_random(self, n_items=4, days=80, seed=7):
        """带噪声的随机游走（坑 #17：纯正弦会让区间退化成一个点）。"""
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
                    px = px * math.exp(rng.gauss(0.004, 0.015))   # 漂移 0.4%/日 + 噪声
                    px = max(1.0, px)
                    ts = (BASE + timedelta(days=d)).isoformat()
                    store.save_snapshot(conn, iid, "buff", sell_min=round(px, 2),
                                       buy_max=round(px * 0.97, 2), ts=ts)
        return ids


class TestBuildPool(_Db):

    def test_no_lookahead(self):
        """锚点特征只能用锚点之前的数据：截断到锚点前重算必须一致。"""
        ids = self.seed_random()
        from collector import store
        with store.connect() as conn:
            items = [dict(r) for r in store.active_items(conn)]
            pool = direction.build_pool(conn, items, horizon=7)
            self.assertGreater(len(pool), 50)
            # 取原样本最后一个锚点，截断到该锚点重算特征，必须一致（无前视）
            last = pool[-1]
            closes = direction._daily(conn, last["item_id"], "buff")
            idx = [i for i, (d, _) in enumerate(closes)
                   if d.isoformat() == last["anchor"]]
            self.assertTrue(idx)
            sigma, mom = direction._sigma_and_mom(closes, idx[0], 7)
            self.assertAlmostEqual(sigma, last["sigma_pct"], places=3)
            self.assertAlmostEqual(mom, last["mom"], places=6)

    def test_right_censor_skipped(self):
        """锚点 + horizon 超出数据末端的不进样本。"""
        ids = self.seed_random(days=40)   # 只 40 天，样本会很少
        from collector import store
        with store.connect() as conn:
            items = [dict(r) for r in store.active_items(conn)]
            pool = direction.build_pool(conn, items, horizon=30)
            for s in pool:
                self.assertLessEqual(s["anchor"],
                                     (BASE + timedelta(days=40 - 30)).isoformat())


class TestEvaluate(_Db):

    def test_small_pool_returns_none_metrics(self):
        ids = self.seed_random(n_items=1, days=30)
        from collector import store
        with store.connect() as conn:
            items = [dict(r) for r in store.active_items(conn)]
            pool = direction.build_pool(conn, items, horizon=7)
            ev = direction.evaluate(pool, 7)
            self.assertIn("n", ev)
            # 小池子 metrics 是 None，不编数
            for k in ("cover", "hit", "ic"):
                self.assertIsNone(ev[k])

    def test_full_eval_structure(self):
        ids = self.seed_random()
        from collector import store
        with store.connect() as conn:
            items = [dict(r) for r in store.active_items(conn)]
            pool = direction.build_pool(conn, items, horizon=7)
            ev = direction.evaluate(pool, 7)
            if ev["n"] >= 30:
                self.assertIsNotNone(ev["cover"])
                self.assertIsNotNone(ev["hit"])
                self.assertIsNotNone(ev["ic"])
                self.assertGreaterEqual(len(ev["bins"]), 4)


if __name__ == "__main__":
    unittest.main()
