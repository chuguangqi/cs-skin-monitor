"""手续费模型单测。

重点：Steam 的反解必须与公开计算器的实测值逐分对齐。
用到的对照数据点来自 steamvaults.org / skinory.io 与 Steam 官方 FAQ
（5% Steam 费 + 10% CS2 费，各 floor 到分、各最低 1 分）。

若这些用例失败，说明 `fees.steam_net_cents` 的反解逻辑错了，
所有跨平台"真实价差"都会随之失真，不能拿去用。
"""
import unittest
from decimal import Decimal

from collector import fees


class TestSteamFee(unittest.TestCase):
    """买家支付 → 卖家实收，逐分核对公开数据。"""

    CASES = [
        # (买家支付 USD, 卖家实收 USD)，来源 skinory.io 的费率表
        (0.03, 0.01),
        (0.25, 0.22),
        (1.00, 0.88),
        (10.00, 8.70),
        (100.00, 86.97),
    ]

    def test_matches_published_values(self):
        for pay, expect in self.CASES:
            with self.subTest(pay=pay):
                got = fees.steam_net_from_buyer(pay)
                self.assertAlmostEqual(
                    got, expect, places=2,
                    msg=f"买家支付 {pay} 应得 {expect}，实得 {got}")

    def test_never_exceeds_buyer_payment(self):
        """净额 + 手续费 必须 <= 买家支付，且再加 1 分就会超（即取到最大值）。"""
        for pay in (0.03, 0.5, 1, 7.77, 33.3, 100, 999.99, 15000):
            p = fees._cents(pay)
            s = fees.steam_net_cents(p)
            self.assertLessEqual(s + fees.steam_fee_cents(s), p)
            # 最优性：s+1 分就装不下
            s2 = s + 1
            self.assertGreater(s2 + fees.steam_fee_cents(s2), p,
                               msg=f"{pay}: {s} 不是最大值")

    def test_effective_rate_is_not_15_percent(self):
        """关键陷阱：以买家支付价为分母是约 13%，不是 15%。"""
        r = fees.steam_effective_rate(100.0)
        self.assertAlmostEqual(r, 0.1303, places=3)
        self.assertNotAlmostEqual(r, 0.15, places=2)
        # 也不能用 0.85 直接乘（那会得到 85，真实是 86.97）
        self.assertGreater(fees.steam_net_from_buyer(100.0), 100 * 0.85)

    def test_roundtrip(self):
        """给定想实收的金额，正解出买家支付价，再反解应回到同一净额。"""
        for want in (1, 9.99, 50, 123.45, 2000):
            pay = fees.steam_buyer_pays(want)
            self.assertAlmostEqual(fees.steam_net_from_buyer(pay), want, places=2)

    def test_minimum_fee(self):
        """极低价时每项最低 1 分，合计 2 分，净额不能为负。"""
        self.assertEqual(fees.steam_fee_cents(1), 2)
        self.assertEqual(fees.steam_net_cents(2), 0)
        self.assertEqual(fees.steam_net_from_buyer(0.02), 0.0)


class TestPlatformFees(unittest.TestCase):

    def test_buff_15_percent_default(self):
        self.assertAlmostEqual(fees.net_proceeds("buff", 1000), 985.0, places=2)
        self.assertAlmostEqual(fees.net_proceeds("buff", 100), 98.5, places=2)

    def test_buff_cap_override(self):
        """费率可被环境变量覆盖：改回 2.5% 后净额应同步变化。"""
        import os
        os.environ["FEE_BUFF_RATE"] = "0.025"
        try:
            self.assertAlmostEqual(fees.net_proceeds("buff", 1000), 975.0, places=2)
        finally:
            del os.environ["FEE_BUFF_RATE"]
        # 恢复默认后不能再读到旧值（rule() 每次现算，不缓存）
        self.assertAlmostEqual(fees.net_proceeds("buff", 1000), 985.0, places=2)

    def test_c5_cap(self):
        """C5 2% 但单笔 100 元封顶：1000 元只扣 20，10 万也只扣 100。"""
        self.assertAlmostEqual(fees.net_proceeds("c5", 1000), 980.0, places=2)
        self.assertAlmostEqual(fees.net_proceeds("c5", 100000), 99900.0, places=2)
        # 封顶生效点：5000 元时 2% = 100
        self.assertAlmostEqual(fees.net_proceeds("c5", 5000), 4900.0, places=2)
        self.assertAlmostEqual(fees.net_proceeds("c5", 5001), 4901.0, places=2)

    def test_uu_and_igxe(self):
        self.assertAlmostEqual(fees.net_proceeds("uu", 1000), 990.0, places=2)
        self.assertAlmostEqual(fees.net_proceeds("igxe", 100), 97.5, places=2)
        # IGXE 也封顶 100
        self.assertAlmostEqual(fees.net_proceeds("igxe", 100000), 99900.0, places=2)

    def test_steam_withdraw_is_zero(self):
        """Steam 余额不可提现，扣提现后必须是 0，不能给出"能落袋"的假象。"""
        self.assertEqual(fees.net_after_withdraw("steam", 10000), 0.0)
        self.assertGreater(fees.net_after_withdraw("buff", 1000), 0)

    def test_buff_withdraw_1pct(self):
        net = fees.net_proceeds("buff", 1000)          # 985
        self.assertAlmostEqual(fees.net_after_withdraw("buff", 1000),
                               round(net * 0.99, 2), places=2)

    def test_unknown_platform_raises(self):
        """未知平台必须抛错，不能静默按 0 费率算出假价差。"""
        with self.assertRaises(KeyError):
            fees.net_proceeds("taobao", 100)

    def test_zero_and_none(self):
        for p in ("buff", "steam", "uu"):
            self.assertEqual(fees.net_proceeds(p, 0), 0.0)
            self.assertEqual(fees.net_proceeds(p, None), 0.0)

    def test_cost_to_buy_is_listed_price(self):
        """这几家买家 0 费，买入成本 = 挂单价。"""
        for p in fees.platforms():
            self.assertAlmostEqual(fees.cost_to_buy(p, 1234.56), 1234.56, places=2)

    def test_no_float_drift(self):
        """0.1 类浮点误差不应导致净额少一分。"""
        self.assertAlmostEqual(fees.net_proceeds("uu", 0.1), 0.1, places=2)
        self.assertAlmostEqual(fees.net_proceeds("buff", 3.33), 3.28, places=2)


class TestFeeTable(unittest.TestCase):

    def test_summary_table_shape(self):
        rows = fees.summary_table()
        self.assertEqual(len(rows), 5)
        keys = {r["key"] for r in rows}
        self.assertEqual(keys, {"steam", "buff", "uu", "c5", "igxe"})
        for r in rows:
            self.assertIn("note", r)
            self.assertTrue(r["note"], "每个费率必须写明来源/不确定性")

    def test_labels_chinese(self):
        for k in fees.platforms():
            self.assertTrue(fees.label(k))
        self.assertEqual(fees.label("nope"), "nope")


if __name__ == "__main__":
    unittest.main()
