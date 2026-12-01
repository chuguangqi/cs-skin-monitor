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

    def test_does_not_double_with_drop(self):
        # 同一 st 不可能既满足大涨又满足急跌，但规则函数应各自独立可判
        up = rules.evaluate(None, ITEM, _st(25.0))
        self.assertEqual(len([s for s in up if s.rule == "big_move_up"]), 1)
        down = rules.evaluate(None, ITEM, _st(-25.0))
        self.assertEqual(len([s for s in down if s.rule == "drop_24h"]), 1)


if __name__ == "__main__":
    unittest.main()
