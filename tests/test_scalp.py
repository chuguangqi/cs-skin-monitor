"""¥100 倒卖一个月的算术：把结论钉在可复算的量上。

这里断言的每个数字都会被写进交付说明，所以宁可写死：改动若让「零漂移终值」
或「回本涨幅」变化，必须是有意的，并且要同步改文档。
"""
import json
import unittest
from pathlib import Path

from collector import scalp

FIX = Path(__file__).parent / "fixtures" / "buff_cheap_2026-11-30.json"


def quotes():
    return json.loads(FIX.read_text(encoding="utf-8"))["quotes"]


class TestCycles(unittest.TestCase):
    def test_thirty_days_seven_day_lock(self):
        # 30 ÷ 7 = 4.28 → 4；留 1 天成交 → 30 ÷ 8 = 3
        self.assertEqual(scalp.cycles_in(30, 7, 0), 4)
        self.assertEqual(scalp.cycles_in(30, 7, 1), 3)

    def test_no_lock_means_every_day(self):
        self.assertEqual(scalp.cycles_in(30, 0, 0), 30)

    def test_zero_days(self):
        self.assertEqual(scalp.cycles_in(0, 7, 1), 0)

    def test_longer_than_month_is_zero(self):
        self.assertEqual(scalp.cycles_in(30, 40, 0), 0)


class TestFeeDrag(unittest.TestCase):
    def test_zero_cycles_only_pays_withdraw(self):
        self.assertAlmostEqual(scalp.round_trip_multiplier(0.015, 0, 0.01), 0.99, places=6)

    def test_no_fee_no_withdraw_is_identity(self):
        self.assertAlmostEqual(scalp.round_trip_multiplier(0.0, 5, 0.0), 1.0, places=9)

    def test_monotone_in_cycles(self):
        a = scalp.round_trip_multiplier(0.015, 2, 0.01)
        b = scalp.round_trip_multiplier(0.015, 3, 0.01)
        self.assertLess(b, a)

    def test_break_even_exceeds_naive_sum(self):
        # 朴素算法 3×1.5% + 1% = 5.5%，但每轮本金在缩水，实际要 5.70%
        be = scalp.break_even_rise_pct(0.015, 3, 0.01)
        self.assertGreater(be, 5.5)
        self.assertAlmostEqual(be, 5.70, places=2)

    def test_break_even_is_exact_reciprocal(self):
        m = scalp.round_trip_multiplier(0.015, 3, 0.01)
        be = scalp.break_even_rise_pct(0.015, 3, 0.01) / 100.0
        self.assertAlmostEqual(m * (1 + be), 1.0, places=9)


class TestRequiredRise(unittest.TestCase):
    def test_required_rise_reproduces_target(self):
        """把解出的每轮涨幅代回去，必须正好落在目标值上。"""
        g = scalp.required_cycle_rise_pct(100.0, 10.0, 0.015, 3, 0.01) / 100.0
        end = 100.0 * (1 + g) ** 3 * (1 - 0.015) ** 3 * (1 - 0.01)
        self.assertAlmostEqual(end, 110.0, places=6)

    def test_zero_target_matches_break_even_after_compounding(self):
        """两个「回本」量纲不同：前者是每轮涨幅，后者是全月累计。
        关系必须满足 (1+每轮)^轮数 − 1 = 累计。"""
        g = scalp.required_cycle_rise_pct(100.0, 0.0, 0.015, 3, 0.01) / 100.0
        cum = scalp.break_even_rise_pct(0.015, 3, 0.01) / 100.0
        self.assertAlmostEqual((1 + g) ** 3 - 1, cum, places=9)
        self.assertLess(g, cum)          # 每轮一定小于全月累计

    def test_higher_target_needs_faster_rise(self):
        a = scalp.required_cycle_rise_pct(100.0, 5.0, 0.015, 3, 0.01)
        b = scalp.required_cycle_rise_pct(100.0, 20.0, 0.015, 3, 0.01)
        self.assertLess(a, b)

    def test_no_cycles_no_answer(self):
        self.assertIsNone(scalp.required_cycle_rise_pct(100.0, 10.0, 0.015, 0, 0.01))


class TestSpread(unittest.TestCase):
    def test_basic(self):
        self.assertAlmostEqual(scalp.spread_pct(100.0, 75.0), 25.0, places=6)

    def test_bid_above_ask_is_not_a_spread(self):
        self.assertIsNone(scalp.spread_pct(100.0, 120.0))

    def test_zero_ask(self):
        self.assertIsNone(scalp.spread_pct(0.0, 10.0))

    def test_negative_bid(self):
        self.assertIsNone(scalp.spread_pct(10.0, -1.0))


class TestAskOverMid(unittest.TestCase):
    def test_half_spread_above_mid(self):
        # 卖一 100、买一 80 → 中间价 90 → 卖一贵 11.11%
        self.assertAlmostEqual(scalp.ask_over_mid_pct(100.0, 80.0), 11.1111, places=3)

    def test_symmetric_case(self):
        # 卖一 100、买一 50 → 中间价 75 → 贵 33.33%
        self.assertAlmostEqual(scalp.ask_over_mid_pct(100.0, 50.0), 33.3333, places=3)

    def test_no_quote_no_answer(self):
        self.assertIsNone(scalp.ask_over_mid_pct(100.0, None))
        self.assertIsNone(scalp.ask_over_mid_pct(None, 80.0))
        self.assertIsNone(scalp.ask_over_mid_pct(100.0, 120.0))

    def test_zero_bid_means_no_bid_not_half_spread(self):
        # 买一 0 = 没有买单，价差无定义。当成 100% 会把中位数带偏
        self.assertIsNone(scalp.ask_over_mid_pct(100.0, 0.0))
        self.assertIsNone(scalp.spread_pct(100.0, 0.0))


class TestSpreadStats(unittest.TestCase):
    def test_filters_by_capital(self):
        q = [{"sell_min": 5.0, "buy_max": 4.0, "sell_cnt": 3},
             {"sell_min": 500.0, "buy_max": 400.0, "sell_cnt": 9}]
        st = scalp.spread_stats(q, capital=100)
        self.assertEqual(st["n"], 1)
        self.assertAlmostEqual(st["median"], 20.0, places=6)

    def test_even_count_median(self):
        q = [{"sell_min": 10.0, "buy_max": 9.0}, {"sell_min": 10.0, "buy_max": 8.0}]
        st = scalp.spread_stats(q, capital=100)
        self.assertAlmostEqual(st["median"], 15.0, places=6)   # (10% + 20%) / 2

    def test_queue_reported(self):
        q = [{"sell_min": 10.0, "buy_max": 9.5, "sell_cnt": 7}]
        self.assertEqual(scalp.spread_stats(q)["queue_median"], 7)

    def test_empty_is_none(self):
        st = scalp.spread_stats([])
        self.assertEqual(st["n"], 0)
        self.assertIsNone(st["median"])


class TestPlanGuards(unittest.TestCase):
    def test_zero_capital_rejected(self):
        with self.assertRaises(ValueError):
            scalp.plan(0)

    def test_negative_capital_rejected(self):
        with self.assertRaises(ValueError):
            scalp.plan(-50)

    def test_string_capital_is_coerced(self):
        self.assertAlmostEqual(scalp.plan("100")["zero_move_value"], 94.61, places=2)


class TestNoBidIsNotAZeroPrice(unittest.TestCase):
    def test_exit_at_bid_excludes_no_bid_items(self):
        # 三个标的里有一个没有买单：它是「卖不掉」，不该算成「价差 100%」
        q = [{"sell_min": 10.0, "buy_max": 9.0, "sell_cnt": 1},
             {"sell_min": 10.0, "buy_max": 8.0, "sell_cnt": 1},
             {"sell_min": 10.0, "buy_max": 0, "sell_cnt": 1}]
        st = scalp.spread_stats(q)
        self.assertEqual(st["n"], 2)          # 第三个被排除
        self.assertAlmostEqual(st["median"], 15.0, places=6)


class TestPlanRealQuotes(unittest.TestCase):
    """用 2026-11-30 实抓的 14 条 BUFF 报价锁住交付里的每个数字。"""

    def setUp(self):
        self.p = scalp.plan(100.0, quotes=quotes())

    def test_fee_drag(self):
        self.assertAlmostEqual(self.p["zero_move_value"], 94.61, places=2)
        self.assertAlmostEqual(self.p["zero_move_pct"], -5.39, places=2)

    def test_cycles(self):
        self.assertEqual(self.p["cycles_max"], 4)
        self.assertEqual(self.p["cycles"], 3)

    def test_break_even_both_cases(self):
        self.assertAlmostEqual(self.p["break_even_rise_pct"], 5.70, places=2)
        self.assertAlmostEqual(self.p["ideal_break_even_rise_pct"], 7.30, places=2)

    def test_buyable_spread_is_wide(self):
        sp = self.p["spread"]
        self.assertEqual(sp["n"], 10)           # 14 条里 10 条买得起
        self.assertAlmostEqual(sp["median"], 25.5, places=1)
        self.assertEqual(sp["queue_max"], 238)
        self.assertAlmostEqual(sp["over_mid"], 14.8, places=1)

    def test_exit_at_bid_is_a_cliff(self):
        # 每轮都砸买一价：¥100 → 约 ¥39，不是「略微亏损」
        self.assertLess(self.p["exit_at_bid_value"], 45.0)
        self.assertGreater(self.p["exit_at_bid_value"], 30.0)

    def test_targets_are_ordered(self):
        rows = self.p["rows"]
        self.assertEqual(rows[0]["target_pct"], -5.0)
        rises = [r["cycle_rise_pct"] for r in rows]
        self.assertEqual(rises, sorted(rises))

    def test_no_quotes_still_works(self):
        p = scalp.plan(100.0)
        self.assertEqual(p["spread"]["n"], 0)
        self.assertIsNone(p["exit_at_bid_value"])
        self.assertAlmostEqual(p["zero_move_value"], 94.61, places=2)

    def test_capital_scales_linearly(self):
        p = scalp.plan(1000.0, quotes=quotes())
        self.assertAlmostEqual(p["zero_move_value"], 946.1, places=1)


if __name__ == "__main__":
    unittest.main()
