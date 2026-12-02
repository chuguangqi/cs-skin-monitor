"""大涨提醒规则（big_move_up）的分支边界。

用户点名需求：关注的饰品 24h 涨超 20% 就提醒，全池生效。
与急跌对称，阈值走环境变量（BIGMOVE_PCT），冷却去重复用 apply 的机制。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector import config, rules  # noqa: E402


def _st(chg_24h, last=10.0, base=None):
    if base is None and chg_24h is not None:
        base = last / (1 + chg_24h / 100)
    return {
        "last": last, "ts": "2026-12-01T00:00:00+00:00",
        "chg_24h": chg_24h, "base_24h": base,
        "chg_7d": None, "zscore": 0.0, "mean_30d": 10.0, "std_30d": 1.0,
        "sell_cnt": None, "buy_cnt": None, "cnt_chg_24h": None,
        "volume": None, "spark": [], "points": 10,
    }


ITEM = {"id": 1, "cn_name": "科林斯遗产", "market_hash_name": "x"}


class TestBigMoveUp(unittest.TestCase):
    def test_fires_at_threshold(self):
        sigs = rules.evaluate(None, ITEM, _st(20.0))
        names = [s.rule for s in sigs]
        self.assertIn("big_move_up", names)
        sig = next(s for s in sigs if s.rule == "big_move_up")
        self.assertEqual(sig.level, "strong")
        self.assertIn("科林斯遗产", sig.message)
        self.assertIn("20%", sig.message)
        self.assertIn("¥8.33 → ¥10.00", sig.message)   # 基数 = 现价/(1+涨幅)

    def test_fires_above_threshold(self):
        sigs = rules.evaluate(None, ITEM, _st(35.5))
        self.assertTrue(any(s.rule == "big_move_up" for s in sigs))

    def test_below_threshold_no_fire(self):
        sigs = rules.evaluate(None, ITEM, _st(19.9))
        self.assertFalse(any(s.rule == "big_move_up" for s in sigs))

    def test_none_chg_no_fire(self):
        sigs = rules.evaluate(None, ITEM, _st(None))
        self.assertFalse(any(s.rule == "big_move_up" for s in sigs))

    def test_threshold_is_configurable(self):
        old = config.BIGMOVE_PCT
        try:
            config.BIGMOVE_PCT = 10.0
            sigs = rules.evaluate(None, ITEM, _st(15.0))
            self.assertTrue(any(s.rule == "big_move_up" for s in sigs))
        finally:
            config.BIGMOVE_PCT = old

    def test_up_and_down_independent(self):
        # 大涨与大跌各自独立判定，互不干扰
        up = rules.evaluate(None, ITEM, _st(25.0))
        self.assertEqual(len([s for s in up if s.rule == "big_move_up"]), 1)
        self.assertFalse(any(s.rule == "big_move_down" for s in up))
        down = rules.evaluate(None, ITEM, _st(-25.0))
        self.assertEqual(len([s for s in down if s.rule == "big_move_down"]), 1)
        self.assertFalse(any(s.rule == "big_move_up" for s in down))


if __name__ == "__main__":
    unittest.main()


class TestBigMoveDown(unittest.TestCase):
    """大跌提醒：≥20% 升级为 big_move_down，8%~20% 仍走 drop_24h，同一事件不双响。"""

    def test_big_drop_fires_big_move_down(self):
        sigs = rules.evaluate(None, ITEM, _st(-25.0))
        self.assertTrue(any(s.rule == "big_move_down" for s in sigs))
        self.assertFalse(any(s.rule == "drop_24h" for s in sigs))

    def test_big_drop_message(self):
        sig = next(s for s in rules.evaluate(None, ITEM, _st(-22.0))
                   if s.rule == "big_move_down")
        self.assertEqual(sig.level, "strong")
        self.assertIn("22.0%", sig.message)
        self.assertIn("¥12.82 → ¥10.00", sig.message)

    def test_mid_drop_still_drop_24h(self):
        sigs = rules.evaluate(None, ITEM, _st(-12.0))
        self.assertTrue(any(s.rule == "drop_24h" for s in sigs))
        self.assertFalse(any(s.rule == "big_move_down" for s in sigs))

    def test_below_drop_threshold_no_fire(self):
        sigs = rules.evaluate(None, ITEM, _st(-7.9))
        self.assertFalse(any(s.rule in ("drop_24h", "big_move_down") for s in sigs))


class TestSupplyShock(unittest.TestCase):
    """在售数量异动：±30% 触发 watch 级监测信号，带价格语境。"""

    def _st_cnt(self, cnt_chg, chg_24h=0.0):
        st = _st(chg_24h)
        st["cnt_chg_24h"] = cnt_chg
        st["chg_7d"] = None
        return st

    def test_shrink_fires(self):
        sigs = rules.evaluate(None, ITEM, self._st_cnt(-35.0, 3.0))
        sig = next(s for s in sigs if s.rule == "supply_shrink")
        self.assertEqual(sig.level, "watch")
        self.assertIn("骤降", sig.message)
        self.assertIn("疑似资金进场", sig.message)

    def test_shrink_flat_price_context(self):
        sigs = rules.evaluate(None, ITEM, self._st_cnt(-40.0, None))
        sig = next(s for s in sigs if s.rule == "supply_shrink")
        self.assertIn("量在价先异动", sig.message)

    def test_surge_fires(self):
        sigs = rules.evaluate(None, ITEM, self._st_cnt(31.0))
        self.assertTrue(any(s.rule == "supply_surge" for s in sigs))
        sig = next(s for s in sigs if s.rule == "supply_surge")
        self.assertIn("抛压", sig.message)

    def test_below_threshold_no_fire(self):
        sigs = rules.evaluate(None, ITEM, self._st_cnt(-29.0))
        self.assertFalse(any(s.rule in ("supply_shrink", "supply_surge")
                            for s in sigs))


class TestPositionProfitTake(unittest.TestCase):
    """持仓止盈：浮盈 ≥20% 时推「考虑卖出」，冷却期内不推。"""

    def _st(self, last=10.0):
        return {
            "last": last, "ts": "2026-12-02T00:00:00+00:00",
            "chg_24h": None, "base_24h": None, "chg_7d": None,
            "zscore": 0.0, "mean_30d": 10.0, "std_30d": 1.0,
            "sell_cnt": 500, "buy_cnt": 100, "cnt_chg_24h": None,
            "volume": 1000, "spark": [], "points": 10,
            "liquidity_score": 80.0, "liquidity_flag": "充足",
        }

    def test_profit_take_fires(self):
        pos = {"buy_price": 8.0, "trade_lock_until": None}
        sigs = rules.evaluate(None, ITEM, self._st(10.0), pos)
        names = [s.rule for s in sigs]
        self.assertIn("position_profit_take", names)
        sig = next(s for s in sigs if s.rule == "position_profit_take")
        self.assertEqual(sig.level, "strong")
        self.assertIn("25.0%", sig.message)

    def test_no_position_no_fire(self):
        sigs = rules.evaluate(None, ITEM, self._st(10.0), None)
        self.assertFalse(any(s.rule == "position_profit_take" for s in sigs))

    def test_below_threshold_no_fire(self):
        pos = {"buy_price": 9.0, "trade_lock_until": None}
        sigs = rules.evaluate(None, ITEM, self._st(10.0), pos)
        self.assertFalse(any(s.rule == "position_profit_take" for s in sigs))

    def test_locked_no_fire(self):
        pos = {"buy_price": 8.0,
               "trade_lock_until": "2026-12-10T00:00:00+00:00"}
        sigs = rules.evaluate(None, ITEM, self._st(10.0), pos)
        self.assertFalse(any(s.rule == "position_profit_take" for s in sigs))


class TestLowPointBuy(unittest.TestCase):
    """低点买入：zscore < -1.5 + 流动性达标时推 watch 级信号。"""

    def _st(self, zscore=-2.0, sell_cnt=200, liq_flag="充足"):
        return {
            "last": 5.0, "ts": "2026-12-02T00:00:00+00:00",
            "chg_24h": None, "base_24h": None, "chg_7d": None,
            "zscore": zscore, "mean_30d": 10.0, "std_30d": 2.0,
            "sell_cnt": sell_cnt, "buy_cnt": 50, "cnt_chg_24h": None,
            "volume": 500, "spark": [], "points": 10,
            "liquidity_score": 70.0, "liquidity_flag": liq_flag,
        }

    def test_low_point_fires(self):
        sigs = rules.evaluate(None, ITEM, self._st(-2.0, 200, "充足"))
        self.assertTrue(any(s.rule == "low_point_buy" for s in sigs))
        sig = next(s for s in sigs if s.rule == "low_point_buy")
        self.assertEqual(sig.level, "watch")
        self.assertIn("低点", sig.message)

    def test_very_low_liquidity_no_fire(self):
        sigs = rules.evaluate(None, ITEM, self._st(-2.0, 5, "极低"))
        self.assertFalse(any(s.rule == "low_point_buy" for s in sigs))

    def test_insufficient_sell_cnt_no_fire(self):
        sigs = rules.evaluate(None, ITEM, self._st(-2.0, 30, "偏低"))
        self.assertFalse(any(s.rule == "low_point_buy" for s in sigs))

    def test_not_low_zscore_no_fire(self):
        sigs = rules.evaluate(None, ITEM, self._st(-0.5, 200, "充足"))
        self.assertFalse(any(s.rule == "low_point_buy" for s in sigs))
