"""跨平台比价引擎单测。

核心要证明的一件事：**名义价差和真实价差可以差出一倍以上**，
所以只报"两个平台差 40%"是错的，必须报"扣费后剩 21.7%"。
另外要证明：报价过期、扣费后不够看、多平台三方比较、未知平台容错都按预期处理。
"""
import unittest
from datetime import datetime, timedelta, timezone

from collector import compare, fees


def _q(price, age_h=0.1):
    ts = (datetime.now(timezone.utc) - timedelta(hours=age_h)).replace(microsecond=0).isoformat()
    return {"price": price, "ts": ts, "age_h": age_h}


class TestCrossPlatform(unittest.TestCase):

    def test_gross_vs_net_shrink(self):
        """BUFF 1000 / Steam 1400：名义 40%，扣费后约 21.7%。"""
        cp = compare.cross_platform({"buff": _q(1000), "steam": _q(1400)})
        self.assertIsNotNone(cp)
        self.assertEqual(cp["buy_src"], "buff")
        self.assertEqual(cp["sell_src"], "steam")
        self.assertAlmostEqual(cp["gross_pct"], 40.0, places=2)
        # Steam 1400 → 实收 1217.39（÷1.15 后再按分修正）
        self.assertAlmostEqual(cp["revenue_net"], 1217.39, places=2)
        self.assertAlmostEqual(cp["net_pct"], 21.74, places=2)
        # 手续费吃掉 18.26 个百分点，这个数必须显式给出
        self.assertAlmostEqual(cp["fee_drag"], 18.26, places=2)

    def test_best_pair_selected(self):
        """三方比较时应选出净利最大的一对，而不是名义价差最大的一对。"""
        q = {"buff": _q(1000), "steam": _q(1400), "uu": _q(1030)}
        cp = compare.cross_platform(q)
        # 买 uu 1030 卖 steam 1400 净 +18.2%；买 buff 1000 卖 steam 净 +21.7% 最优
        self.assertEqual(cp["buy_src"], "buff")
        self.assertEqual(cp["sell_src"], "steam")
        self.assertEqual(len(cp["pairs"]), 6)          # 3 平台有序对 = 3×2
        # pairs 按净价差降序
        nets = [p["net_pct"] for p in cp["pairs"]]
        self.assertEqual(nets, sorted(nets, reverse=True))

    def test_negative_spread_flagged_not_realizable(self):
        """两个方向都亏的情况（手续费 > 价差）要如实报负值并判为不可行。"""
        cp = compare.cross_platform({"buff": _q(1000), "steam": _q(1010)})
        best = max(cp["pairs"], key=lambda p: p["net_pct"])
        self.assertLess(best["net_pct"], 0)
        self.assertFalse(cp["realizable"])
        # 两个方向都必须被枚举出来，不能只留好看的那个
        self.assertEqual(len(cp["pairs"]), 2)
        self.assertTrue(all(p["net_pct"] < 0 for p in cp["pairs"]))

    def test_single_platform_returns_none(self):
        self.assertIsNone(compare.cross_platform({"buff": _q(1000)}))
        self.assertIsNone(compare.cross_platform({}))
        self.assertIsNone(compare.cross_platform(None))

    def test_stale_quote_blocks_realizable(self):
        """报价过期 → 即使价差很大也标为不可实现。"""
        q = {"buff": _q(1000, age_h=0.1), "steam": _q(1400, age_h=12)}
        cp = compare.cross_platform(q)
        self.assertGreater(cp["net_pct"], 8)
        self.assertFalse(cp["fresh"])
        self.assertFalse(cp["realizable"])
        self.assertAlmostEqual(cp["max_age_h"], 12.0, places=1)

    def test_fee_drag_kills_thin_spread(self):
        """名义 5% 的价差，扣完 Steam 费后是负的 —— 这正是「看着有机会实为亏损」。"""
        q = {"buff": _q(1000), "steam": _q(1050)}
        cp = compare.cross_platform(q)
        # 找到「买 BUFF 卖 Steam」这一对：名义 +5%，实际 -8.7%
        pair = next(p for p in cp["pairs"]
                    if p["buy_src"] == "buff" and p["sell_src"] == "steam")
        self.assertAlmostEqual(pair["gross_pct"], 5.0, places=2)
        self.assertAlmostEqual(pair["net_pct"], -8.7, places=2)
        self.assertGreater(pair["fee_drag"], 13)
        # 结论必须是不可行
        self.assertFalse(cp["realizable"])

    def test_lock_days_present(self):
        """7 天冷却必须跟着结论一起返回，不能只写在文档里。"""
        cp = compare.cross_platform({"buff": _q(1000), "steam": _q(2000)})
        self.assertEqual(cp["lock_days"], 7)
        soon = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d")
        self.assertEqual(cp["earliest_exit"], soon)

    def test_unknown_platform_ignored(self):
        """未接入费率的平台（如手工录入的 taobao）应被跳过而不是抛错。"""
        q = {"buff": _q(1000), "steam": _q(1400), "taobao": _q(500)}
        cp = compare.cross_platform(q)
        self.assertIsNotNone(cp)
        self.assertNotIn("taobao", {cp["buy_src"], cp["sell_src"]})

    def test_zero_and_null_prices_ignored(self):
        q = {"buff": _q(1000), "steam": {"price": 0, "ts": None, "age_h": 0}}
        self.assertIsNone(compare.cross_platform(q))
        q2 = {"buff": _q(1000), "steam": None}
        self.assertIsNone(compare.cross_platform(q2))


class TestSteamSwap(unittest.TestCase):

    def test_discount_calc(self):
        """BUFF 750 / Steam 1000 → 实得余额 869.58，折扣 0.8625。"""
        s = compare.steam_swap("buff", 750, 1000)
        self.assertAlmostEqual(s["balance"], 869.58, places=2)
        self.assertAlmostEqual(s["discount"], 0.8625, places=4)
        self.assertAlmostEqual(s["gain_balance"], 119.58, places=2)
        self.assertFalse(s["is_deal"])                 # 86 折不达标

    def test_deal_threshold(self):
        """BUFF 650 / Steam 1000 → 折扣 0.747，低于 0.78 算机会。"""
        s = compare.steam_swap("buff", 650, 1000)
        self.assertAlmostEqual(s["discount"], 0.7475, places=4)
        self.assertTrue(s["is_deal"])

    def test_not_cashable_warning(self):
        """必须带「余额不可提现」提示，否则会被当成套现通道。"""
        s = compare.steam_swap("buff", 700, 1000)
        self.assertIn("不可提现", s["note"])

    def test_other_platform_as_buy_side(self):
        s = compare.steam_swap("uu", 700, 1000)
        self.assertAlmostEqual(s["cost"], 700.0, places=2)

    def test_invalid_input(self):
        self.assertIsNone(compare.steam_swap("buff", 0, 1000))
        self.assertIsNone(compare.steam_swap("buff", 700, 0))
        self.assertIsNone(compare.steam_swap("buff", None, 1000))
        # Steam 价太低，扣完手续费净额为 0
        self.assertIsNone(compare.steam_swap("buff", 700, 0.01))


class TestStats(unittest.TestCase):

    def test_stats_counts(self):
        rows = [
            {"net_pct": 21.7, "realizable": True, "fresh": True,
             "swap": {"is_deal": False, "discount": 0.86}},
            {"net_pct": 3.0, "realizable": False, "fresh": True,
             "swap": {"is_deal": True, "discount": 0.7}},
            {"net_pct": -2.0, "realizable": False, "fresh": False, "swap": None},
        ]
        s = compare.stats(rows)
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["realizable"], 1)
        self.assertEqual(s["fresh"], 2)
        self.assertEqual(s["swap_deals"], 1)
        self.assertAlmostEqual(s["best_swap"], 0.7, places=2)
        self.assertAlmostEqual(s["best_net_pct"], 21.7, places=2)

    def test_empty(self):
        s = compare.stats([])
        self.assertEqual(s["total"], 0)
        self.assertIsNone(s["best_net_pct"])
        self.assertIsNone(s["best_swap"])


class TestScanAgainstDb(unittest.TestCase):
    """端到端：从库里取报价 → 算价差 → 挂刀方向必须与本行方向一致。"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        from collector import config, store
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "t.db"
        store.init_db()
        self.store = store

    def tearDown(self):
        from collector import config
        config.DB_PATH = self._old

    def _seed(self, item_id, src, price, ts):
        with self.store.connect() as conn:
            self.store.save_snapshot(conn, item_id, src, sell_min=price, ts=ts)

    def test_swap_only_when_selling_on_steam(self):
        from datetime import datetime, timezone
        from collector import store
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "A | Cheap Buff (Factory New)", "cn_name": "A"},
                {"market_hash_name": "B | Cheap Steam (Factory New)", "cn_name": "B"},
            ])

        # A：BUFF 便宜 → 买 BUFF 卖 Steam → 应有挂刀
        self._seed(1, "buff", 1000.0, now)
        self._seed(1, "steam", 1400.0, now)
        # B：Steam 便宜 → 买 Steam 卖 BUFF → 不应有挂刀列
        self._seed(2, "buff", 1400.0, now)
        self._seed(2, "steam", 1000.0, now)

        with store.connect() as conn:
            rows = compare.scan(conn, store.active_items(conn))
        by_name = {r["name"]: r for r in rows}

        a = by_name["A"]
        self.assertEqual((a["buy_src"], a["sell_src"]), ("buff", "steam"))
        self.assertIsNotNone(a["swap"])
        self.assertEqual(a["swap"]["buy_src"], "buff")
        self.assertAlmostEqual(a["swap"]["cost"], a["buy_price"], places=2)

        b = by_name["B"]
        self.assertEqual((b["buy_src"], b["sell_src"]), ("steam", "buff"))
        self.assertIsNone(b["swap"], "卖出方不是 Steam 时不应给挂刀折扣")

    def test_quotes_picks_latest_per_platform(self):
        from datetime import datetime, timedelta, timezone
        from collector import store
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "X (Factory New)", "cn_name": "X"}])
        self._seed(1, "buff", 900.0, (now - timedelta(hours=5)).isoformat())
        self._seed(1, "buff", 950.0, (now - timedelta(hours=1)).isoformat())
        self._seed(1, "steam", 1200.0, now.isoformat())
        with store.connect() as conn:
            q = compare.quotes(conn, 1)
        self.assertAlmostEqual(q["buff"]["price"], 950.0, places=2)
        self.assertAlmostEqual(q["buff"]["age_h"], 1.0, places=1)
        self.assertAlmostEqual(q["steam"]["age_h"], 0.0, places=1)

    def test_quotes_falls_back_to_buy_max(self):
        """只有求购价时也要能用，不能因为缺在售价就丢掉整个平台。"""
        from datetime import datetime, timezone
        from collector import store
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "Y (Factory New)", "cn_name": "Y"}])
            store.save_snapshot(conn, 1, "buff", buy_max=800.0, ts=now)
            store.save_snapshot(conn, 1, "steam", sell_min=1200.0, ts=now)
        with store.connect() as conn:
            q = compare.quotes(conn, 1)
        self.assertAlmostEqual(q["buff"]["price"], 800.0, places=2)


if __name__ == "__main__":
    unittest.main()
