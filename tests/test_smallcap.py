"""小资金视角单测。

这一层最容易出的错是**口径**，不是逻辑：

1. 摩擦 6.43 个点 ≠ 价格要涨 6.43%。前者是「现在卖掉亏成本的比例」，
   后者是「回到成本要涨多少」，两者差 f/(1−f)。混用会把结论方向搞反。
2. 波动率是**日**波动，14 天的量级要乘 √14。直接拿日波动跟 14 天门槛比，
   会把所有标的都判成「翻不过去」。
3. 预算筛选之后，**板块基准仍要用全池**——基准描述市场，不描述钱包。
4. 没有波动率数据时 climb 必须是 None，不能是 0：0 会让它排到最后并
   显示成「波动极小」，而真相是「不知道」。
"""
import math
import unittest

from collector import smallcap
from tests.test_cross_section import BASE, _Db


class TestRiseNeeded(unittest.TestCase):

    def test_friction_is_not_the_rise_needed(self):
        """摩擦 6.425% → 要涨 6.866%，不是 6.425%。"""
        self.assertAlmostEqual(smallcap.rise_needed_pct(6.425), 6.8662, places=4)
        self.assertGreater(smallcap.rise_needed_pct(6.425), 6.425)

    def test_zero_friction_needs_no_rise(self):
        self.assertEqual(smallcap.rise_needed_pct(0.0), 0.0)

    def test_none_stays_none(self):
        self.assertIsNone(smallcap.rise_needed_pct(None))

    def test_nonsense_is_rejected(self):
        """摩擦 100% 意味着卖出一分钱拿不回来，除零必须挡住。"""
        self.assertIsNone(smallcap.rise_needed_pct(100.0))
        self.assertIsNone(smallcap.rise_needed_pct(140.0))

    def test_monotonic(self):
        vals = [smallcap.rise_needed_pct(f) for f in (1, 5, 10, 20, 50)]
        self.assertEqual(vals, sorted(vals))


class TestSigma(unittest.TestCase):

    def test_daily_vol_scales_by_sqrt_t(self):
        self.assertAlmostEqual(smallcap.sigma_over(1.0, 14), math.sqrt(14), places=6)
        self.assertAlmostEqual(smallcap.sigma_over(0.4, 14), 1.4967, places=3)

    def test_short_horizon_is_smaller(self):
        self.assertLess(smallcap.sigma_over(1.0, 7), smallcap.sigma_over(1.0, 14))

    def test_missing_vol_is_none_not_zero(self):
        for v in (None, 0, -1):
            self.assertIsNone(smallcap.sigma_over(v))


class TestAnnotate(unittest.TestCase):

    def _row(self, **kw):
        base = {"cost": 100.0, "friction_pct": 6.425, "vol_14d": 1.0}
        base.update(kw)
        return base

    def test_climb_and_need_sigma_are_reciprocal(self):
        r = smallcap.annotate([self._row()])[0]
        # 两者互为倒数，且必须保留全精度——四位取整会把 0.9996 变成 1.0，
        # 正好跨过「翻得过去」的门槛线。
        self.assertAlmostEqual(r["climb"] * r["need_sigma"], 1.0, places=9)
        self.assertAlmostEqual(r["climb"], 0.54494, places=5)
        self.assertAlmostEqual(r["need_sigma"], 1.83506, places=5)

    def test_friction_cny_is_absolute_money(self):
        """¥4.12 的箱子，摩擦 6.43% ≈ 每注亏 ¥0.26。"""
        r = smallcap.annotate([self._row(cost=4.12)])[0]
        self.assertAlmostEqual(r["friction_cny"], 0.26, places=2)

    def test_profit_at_one_sigma_is_negative_when_friction_dominates(self):
        r = smallcap.annotate([self._row(cost=4.12)])[0]
        self.assertLess(r["profit_1sigma"], 0)

    def test_profit_at_one_sigma_positive_when_vol_is_high(self):
        r = smallcap.annotate([self._row(cost=4.12, vol_14d=5.0)])[0]
        self.assertGreater(r["profit_1sigma"], 0)

    def test_missing_vol_keeps_climb_none(self):
        r = smallcap.annotate([self._row(vol_14d=None)])[0]
        self.assertIsNone(r["climb"])
        self.assertIsNone(r["need_sigma"])
        self.assertIsNone(r["profit_1sigma"])
        self.assertIsNotNone(r["rise_needed_pct"])   # 摩擦口径仍可用

    def test_missing_friction_keeps_rise_none(self):
        r = smallcap.annotate([self._row(friction_pct=None)])[0]
        self.assertIsNone(r["rise_needed_pct"])
        self.assertIsNone(r["climb"])

    def test_zero_vol_is_not_a_valid_climb(self):
        r = smallcap.annotate([self._row(vol_14d=0.0)])[0]
        self.assertIsNone(r["climb"])


class TestPeerBenchmark(_Db):

    def test_benchmark_uses_full_pool_not_affordable_subset(self):
        """板块中位数必须含买不起的成员，否则「相对板块」变成「相对我的钱包」。"""
        rows = [
            {"item_id": 1, "category": "步枪", "_dev": 0.30, "raw": {}},
            {"item_id": 2, "category": "步枪", "_dev": 0.10, "raw": {}},
            {"item_id": 3, "category": "步枪", "_dev": -0.40, "raw": {}},
        ]
        from collector import cross_section as cs
        cs._fill_peer(rows)
        # 全池中位数 0.10 → 1 号相对板块弱 0.20
        self.assertAlmostEqual(rows[0]["raw"]["peer"], -0.20, places=6)
        self.assertAlmostEqual(rows[1]["raw"]["peer"], 0.0, places=6)

        # 若只看前两个（预算筛掉第三个），中位数变 0.20，1 号的结论会从
        # −0.20 变成 −0.10——差一倍，足以改变名次。这正是不能先裁后算的原因。
        only_two = [dict(r, raw={}) for r in rows[:2]]
        cs._fill_peer(only_two)
        self.assertAlmostEqual(only_two[0]["raw"]["peer"], -0.10, places=6)


class TestBudgetPool(_Db):

    def seed_mixed(self):
        """一件小件、一件中件、一件大件，都同板块，价格恒定。"""
        return self.seed([
            ("Tiny | Case", "小件", "箱子", [4.12] * 20, {}),
            ("Mid | Skin", "中件", "箱子", [30.0] * 20, {}),
            ("Big | Knife", "大件", "箱子", [1000.0] * 20, {}),
        ])

    def test_budget_filters_pool(self):
        self.seed_mixed()
        from collector import cross_section as cs, store
        with store.connect() as conn:
            res = cs.rank(conn, src="buff", platform="buff", budget=50.0)
        self.assertEqual(res["pool"], 2)
        self.assertEqual(res["pool_all"], 3)
        names = {r["name"] for r in res["rows"]}
        self.assertEqual(names, {"小件", "中件"})
        over = [x for x in res["excluded"] if x.get("reason") == "超出预算"]
        self.assertEqual(len(over), 1)
        self.assertEqual(over[0]["name"], "大件")

    def test_lots_are_whole_units(self):
        self.seed_mixed()
        from collector import cross_section as cs, store
        with store.connect() as conn:
            res = cs.rank(conn, src="buff", platform="buff", budget=50.0)
        row = {r["name"]: r for r in res["rows"]}
        self.assertEqual(row["小件"]["lots"], 12)      # 50 // 4.12
        self.assertEqual(row["中件"]["lots"], 1)       # 50 // 30

    def test_no_budget_keeps_everyone(self):
        self.seed_mixed()
        from collector import cross_section as cs, store
        with store.connect() as conn:
            res = cs.rank(conn, src="buff", platform="buff")
        self.assertEqual(res["pool"], 3)
        self.assertIsNone(res["rows"][0]["lots"])

    def test_budget_too_small_reports_shortage(self):
        """预算买不起任何一件 → 报「买不起」并给出最便宜的那件，不是「没数据」。"""
        self.seed_mixed()
        from collector import cross_section as cs, store
        with store.connect() as conn:
            res = cs.rank(conn, src="buff", platform="buff", budget=1.0)
        self.assertEqual(res["pool"], 0)
        self.assertTrue(res.get("short_of_budget"))
        self.assertEqual(res["cheapest"]["name"], "小件")
        self.assertAlmostEqual(res["cheapest"]["cost"], 4.12, places=2)

    def test_rank_any_does_not_fall_back_on_shortage(self):
        """预算不够时不退回 Steam——那只会换一批更贵的报价。"""
        self.seed_mixed()
        from collector import cross_section as cs, store
        with store.connect() as conn:
            res = cs.rank_any(conn, src="buff", platform="buff", budget=1.0)
        self.assertNotIn("fallback_from", res)
        self.assertTrue(res.get("short_of_budget"))


class TestPlan(unittest.TestCase):

    def _res(self, rows, **kw):
        base = {"rows": rows, "pool_all": len(rows), "cheapest": None}
        base.update(kw)
        return base

    def test_empty_budget_reports_cheapest(self):
        plan = smallcap.plan(
            {"rows": [], "cheapest": {"name": "小件", "cost": 4.12, "px": 4.12}},
            budget=1.0)
        self.assertIn("买不起", plan["verdict"])
        self.assertIn("小件", plan["verdict"])
        self.assertAlmostEqual(plan["min_cost"], 4.12, places=2)

    def test_all_infeasible_says_so_plainly(self):
        rows = [{"name": "A", "cost": 10.0, "friction_pct": 6.425,
                 "vol_14d": 0.2, "lots": 3}]
        plan = smallcap.plan(self._res(rows), budget=30.0)
        self.assertEqual(plan["feasible"], [])
        self.assertIn("没有一个", plan["verdict"])

    def test_feasible_is_detected(self):
        rows = [{"name": "A", "cost": 10.0, "friction_pct": 6.425,
                 "vol_14d": 3.0, "lots": 3}]
        plan = smallcap.plan(self._res(rows), budget=30.0)
        self.assertEqual(len(plan["feasible"]), 1)
        self.assertIn("能覆盖回本门槛", plan["verdict"])

    def test_rank_by_climb_orders_desc(self):
        rows = [
            {"name": "A", "cost": 10.0, "friction_pct": 6.425, "vol_14d": 0.5},
            {"name": "B", "cost": 10.0, "friction_pct": 6.425, "vol_14d": 4.0},
        ]
        plan = smallcap.plan(self._res(rows), budget=30.0)
        self.assertEqual([r["name"] for r in plan["rank_by_climb"]], ["B", "A"])

    def test_capital_note_quantifies_one_sigma(self):
        best = {"name": "A", "cost": 4.12, "lots": 12, "profit_1sigma": 0.5}
        note = smallcap.capital_note(300.0, best)
        self.assertIn("¥6.00", note)          # 0.5 × 12
        self.assertIn("余额宝", note)

    def test_capital_note_says_loss_when_negative(self):
        """负收益不能写成「净赚 ¥-1.35」——读者会先看到「净赚」两个字。"""
        best = {"name": "A", "cost": 2.22, "lots": 135, "profit_1sigma": -0.01}
        note = smallcap.capital_note(300.0, best)
        self.assertIn("净亏", note)
        self.assertNotIn("净赚", note)
        self.assertIn("¥1.35", note)

    def test_capital_note_empty_without_numbers(self):
        self.assertEqual(smallcap.capital_note(300.0, {"cost": 4.12}), "")


if __name__ == "__main__":
    unittest.main()
