"""EV 排序的单测。

这一层最危险的不是算错，而是**算出一个看起来专业的错误结论**：
把「最贵的」排到第一位、把样本不足说成「不划算」、用毛涨幅冒充净收益。
所以测试钉四件事：

1. bp/天 的换算是确定的（1% / 14 天 = 71.4 bp/天，不是 0.71）
2. 分桶吃的是**当日排名分位**，不是分数绝对值（否则 30 个标的会挤进一个桶）
3. 信号方向不成立时必须降级：不能按期望排序
4. 样本不足时结论文字是「样本不足」，不是「不值得」
"""
import tempfile
import unittest
from pathlib import Path

from collector import config, ev, store


class TestBps(unittest.TestCase):

    def test_conversion(self):
        # 0.9% 的净收益摊到 14 天 = 90 bp / 14 = 6.43 bp/天
        self.assertEqual(ev.bps_per_day(0.9, 14), 6.43)
        # 1% / 14 天
        self.assertEqual(ev.bps_per_day(1.0, 14), 7.14)
        # 15% 年化的反算：4.1 bp/天 × 365 = 1496.5 bp = 14.97%
        self.assertAlmostEqual(ev.GATE_BPS * 365 / 100, 14.97, delta=0.01)

    def test_sign_kept(self):
        self.assertLess(ev.bps_per_day(-6.47, 14), 0)

    def test_degenerate(self):
        self.assertIsNone(ev.bps_per_day(None, 14))
        self.assertIsNone(ev.bps_per_day(1.0, 0))
        self.assertIsNone(ev.bps_per_day(1.0, -3))


class TestBucket(unittest.TestCase):

    def test_rank_pct_quantiles(self):
        """0–100 的排名分位 → 3 桶等频切割。"""
        self.assertEqual(ev.bucket_of(0), 0)
        self.assertEqual(ev.bucket_of(32.9), 0)
        self.assertEqual(ev.bucket_of(33.4), 1)
        self.assertEqual(ev.bucket_of(66.6), 1)
        self.assertEqual(ev.bucket_of(66.7), 2)
        self.assertEqual(ev.bucket_of(100), 2)

    def test_clamped(self):
        self.assertEqual(ev.bucket_of(-5), 0)
        self.assertEqual(ev.bucket_of(180), 2)
        self.assertIsNone(ev.bucket_of(None))

    def test_single_bucket(self):
        for p in (0, 50, 100):
            self.assertEqual(ev.bucket_of(p, buckets=1), 0)

    def test_equal_frequency(self):
        """40 个等距排名必须均分到三个桶，这是等频分桶的核心。"""
        counts = {0: 0, 1: 0, 2: 0}
        for i in range(40):
            counts[ev.bucket_of(i / 39 * 100)] += 1
        for b, n in counts.items():
            self.assertGreaterEqual(n, 13, f"桶 {b} 只有 {n} 个，分桶不均")
            self.assertLessEqual(n, 14, f"桶 {b} 有 {n} 个，分桶不均")


class TestShrink(unittest.TestCase):

    def test_empty_uses_prior(self):
        self.assertEqual(ev.shrink(None, 0, 0.02), 0.02)
        self.assertEqual(ev.shrink(0.5, 0, 0.02), 0.02)

    def test_large_n_approaches_mean(self):
        self.assertAlmostEqual(ev.shrink(0.10, 10000, 0.0), 0.10, places=3)

    def test_small_n_pulled_to_prior(self):
        got = ev.shrink(0.10, 5, 0.0)
        self.assertLess(got, 0.10)
        self.assertGreater(got, 0.0)

    def test_monotonic_in_n(self):
        """样本越多，越靠近自己的均值。"""
        vals = [ev.shrink(0.10, n, 0.0) for n in (5, 20, 80, 320)]
        self.assertEqual(vals, sorted(vals))


class TestEffectiveN(unittest.TestCase):

    def test_discount_for_correlation(self):
        # 40 个同涨同跌的标的不等于 40 条独立证据
        self.assertEqual(ev.effective_n(40), 20)
        self.assertEqual(ev.effective_n(0), 0)

    def test_never_negative(self):
        self.assertGreaterEqual(ev.effective_n(0, rho=1.5), 0)


class TestSignalHealth(unittest.TestCase):

    def test_positive_spread_is_healthy(self):
        got = ev.signal_health(12.0, -3.0)
        self.assertTrue(got["ok"])
        self.assertEqual(got["spread_bps"], 15.0)

    def test_negative_spread_degrades(self):
        """便宜桶反而更亏 → 必须标不健康，这是防止「推荐买最贵的」的那道闸。"""
        got = ev.signal_health(-46.24, 49.45)
        self.assertFalse(got["ok"])
        self.assertIn("只能当描述", got["note"])

    def test_missing_is_unknown(self):
        got = ev.signal_health(None, 5.0)
        self.assertFalse(got["ok"])
        self.assertIsNone(got["spread_bps"])
        self.assertIn("方向未定", got["note"])


class TestVerdict(unittest.TestCase):

    def test_three_states(self):
        self.assertIn("够门槛", ev.verdict(6.4))
        self.assertIn("不值得", ev.verdict(-2.0))
        self.assertIn("样本不足", ev.verdict(9.9, enough=False))
        self.assertEqual(ev.verdict(None), "无数据")

    def test_threshold_is_inclusive(self):
        """刚好等于门槛算过，不是「接近就算过」也不是「必须超过」。"""
        self.assertIn("够门槛", ev.verdict(ev.GATE_BPS))
        self.assertIn("不值得", ev.verdict(ev.GATE_BPS - 0.01))


class TestBuildOnEmpty(unittest.TestCase):
    """没有标签时不能崩，也不能编一个数出来。"""

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "e.db"
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def test_empty_db_reports_need(self):
        with store.connect() as conn:
            res = ev.build(conn)
        self.assertFalse(res["ok"])
        self.assertEqual(res["samples"], 0)
        self.assertIn("标签", res["reason"])
        self.assertEqual(res["rows"], [])
        self.assertFalse(res["signal"]["ok"])


if __name__ == "__main__":
    unittest.main()
