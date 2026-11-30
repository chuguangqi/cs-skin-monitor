"""rental 的算式与口径。参数是「会变的事实」，但算式关系必须钉死：

- 真实年化 = 日租金率 × 出租率 × (1 − 分成) × 365，网传算法少了两个因子；
- 「不知道」（None）和「0」是两回事，价格缺失不能计成租不出去钱；
- 参数越界必须报错，而不是静默给出一个没意义的数。
"""
import unittest

from collector import rental


class TestAnnualized(unittest.TestCase):
    def test_default_matches_formula(self):
        # 0.10 × 0.40 × 0.90 × 365 = 13.14 —— 默认参数下约 13%
        self.assertAlmostEqual(rental.annualized_pct(), 13.14, places=2)

    def test_occupancy_and_fee_pull_it_down(self):
        full = rental.annualized_pct(occupancy=1.0, fee=0.0)
        real = rental.annualized_pct()
        self.assertLess(real, full,
                        "出租率和分成两个因子必须把年化压下来，否则模型等于白写")

    def test_zero_occupancy_means_zero_income(self):
        self.assertEqual(rental.annualized_pct(occupancy=0.0), 0.0)

    def test_rejects_bad_occupancy(self):
        for bad in (-0.1, 1.5):
            with self.assertRaises(ValueError):
                rental.annualized_pct(occupancy=bad)

    def test_rejects_bad_fee(self):
        for bad in (-0.05, 1.0):
            with self.assertRaises(ValueError):
                rental.annualized_pct(fee=bad)

    def test_rejects_negative_rate(self):
        with self.assertRaises(ValueError):
            rental.annualized_pct(rate_pct=-0.1)


class TestNaiveVsReal(unittest.TestCase):
    def test_naive_is_rate_times_365(self):
        self.assertAlmostEqual(rental.naive_annualized_pct(0.15), 54.75, places=2)

    def test_naive_larger_than_real(self):
        # 网传 40-60% 的来源：隐含出租率 100%、分成 0%
        self.assertGreater(rental.naive_annualized_pct(), rental.annualized_pct())


class TestIncome(unittest.TestCase):
    def test_daily_rent(self):
        self.assertAlmostEqual(rental.daily_rent(100.0), 0.10, places=6)

    def test_missing_price_is_none_not_zero(self):
        for bad in (None, 0.0, -5.0):
            self.assertIsNone(rental.daily_rent(bad),
                              "价格缺失是「不知道」，计成 0 会伪装成「租不出去钱」")

    def test_monthly_income_deducts_occupancy_and_fee(self):
        # 100 元 × 0.10%/天 = 0.10；× 30 × 0.40 × 0.90 = 1.08
        self.assertAlmostEqual(rental.monthly_income(100.0), 1.08, places=6)

    def test_monthly_income_follows_missing_price(self):
        self.assertIsNone(rental.monthly_income(None))


class TestRentVsEv(unittest.TestCase):
    def test_same_ruler_conversion(self):
        # 出租 14 天：13.14% × 14/365 ≈ 0.504%；波段 4.1 bp/天 × 14 = 57.4 bp = 0.574%
        r = rental.rent_vs_ev(13.14, 4.1, days=14)
        self.assertAlmostEqual(r["rent_pct"], 0.5043, places=3)
        self.assertAlmostEqual(r["ev_pct"], 0.574, places=3)

    def test_ev_higher_means_rent_not_worth_buying_for(self):
        r = rental.rent_vs_ev(13.14, 4.1)
        self.assertLess(r["rent_pct"], r["ev_pct"])
        self.assertIn("为了收租而买", r["note"])

    def test_negative_ev_is_called_out(self):
        # 合成数据 / 反向样本下波段期望可为负：此时「出租更高」是显然的，
        # 必须同时提示两个数都可能是噪声，不能读成「出租很好」
        r = rental.rent_vs_ev(13.14, -4.6)
        self.assertGreater(r["rent_pct"], r["ev_pct"])
        self.assertIn("唯一为正的现金流", r["note"])
        self.assertIn("噪声", r["note"])

    def test_rent_higher_means_rent_has_value(self):
        r = rental.rent_vs_ev(40.0, 4.1)
        self.assertGreater(r["rent_pct"], r["ev_pct"])
        self.assertIn("长持期间租金本身就有价值", r["note"])

    def test_missing_ev_still_returns_rent_side(self):
        r = rental.rent_vs_ev(13.14, None)
        self.assertIsNone(r["ev_pct"])
        self.assertIn("还没有可用样本", r["note"])

    def test_rejects_bad_days(self):
        with self.assertRaises(ValueError):
            rental.rent_vs_ev(13.14, 4.1, days=0)


class TestGrade(unittest.TestCase):
    # 默认参数下 14 天租金收益 ≈ 13.14% × 14/365 ≈ 0.504%
    def test_high_volatility_drowns_rent(self):
        g = rental.grade(2.0)   # 2.0% > 3 × 0.504%
        self.assertIn("高波动", g)
        self.assertIn("倍", g)

    def test_sideways_marks_rentable(self):
        g = rental.grade(0.4)   # 0.4% < 0.504%
        self.assertIn("横盘", g)
        self.assertIn("适合出租", g)

    def test_middle_band_is_neutral(self):
        self.assertIn("中性", rental.grade(1.0))

    def test_unknown_volatility_returns_none(self):
        self.assertIsNone(rental.grade(None), "波动未知时不猜，交给调用方显示")


class TestPlan(unittest.TestCase):
    def test_summary_fields(self):
        rows = [{"name": "A", "price": 100.0, "sigma_h_pct": 2.0},
                {"name": "B", "cost": 50.0, "sigma_h_pct": None}]
        out = rental.plan(rows)
        self.assertEqual(out["n"], 2)
        self.assertEqual(len(out["rows"]), 2)
        self.assertAlmostEqual(out["apr_pct"], 13.14, places=2)
        self.assertEqual(out["rows"][0]["daily_rent"], 0.1)
        self.assertAlmostEqual(out["rows"][1]["price"], 50.0,
                               msg="没有 price 时回退到 cost（买入成本口径）")
        self.assertIsNone(out["rows"][1]["grade"])

    def test_price_missing_keeps_row_but_no_money(self):
        out = rental.plan([{"name": "C", "price": None}])
        self.assertIsNone(out["rows"][0]["daily_rent"])
        self.assertIsNone(out["rows"][0]["monthly_income"])

    def test_empty_pool_still_reports_apr(self):
        # 年化是参数属性，池空时看板照样要能显示「这一节算的是什么」
        out = rental.plan([])
        self.assertEqual(out["n"], 0)
        self.assertAlmostEqual(out["apr_pct"], 13.14, places=2)

    def test_env_style_params_passthrough(self):
        out = rental.plan([{"name": "D", "price": 100.0}],
                          rate_pct=0.20, occupancy=1.0, fee=0.0)
        self.assertAlmostEqual(out["apr_pct"], 73.0, places=2)   # 0.20 × 365
        self.assertAlmostEqual(out["rows"][0]["monthly_income"], 6.0, places=6)


if __name__ == "__main__":
    unittest.main()
