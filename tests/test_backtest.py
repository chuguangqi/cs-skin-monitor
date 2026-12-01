"""预测实证回测的分支边界。

回测的价值全在诚实：样本不足就报 0，未来没发生就跳过，
命中只算方向一致——这四条必须离线钉死，防止回测数字美化。
"""
import math
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector import backtest  # noqa: E402

T0 = datetime(2026, 6, 1, tzinfo=timezone.utc)


def daily(prices: list[float]) -> list[tuple]:
    """日线序列 [(ts, price)]，每天一个点。"""
    return [(T0 + timedelta(days=i), p) for i, p in enumerate(prices)]


class TestAtOrAfter(unittest.TestCase):
    def test_first_at_or_after(self):
        pts = daily([100.0, 101.0])
        self.assertEqual(backtest._at_or_after(pts, T0 + timedelta(days=1))[1], 101.0)

    def test_none_when_beyond(self):
        pts = daily([100.0])
        self.assertIsNone(backtest._at_or_after(pts, T0 + timedelta(days=5)))


class TestEvaluate(unittest.TestCase):
    def test_up_hit(self):
        # i=11 时点：动量 +2.97%（vs 前一日 101→104），位置 66.7%（区间中部，
        # 均值回归不生效）→ 总分 +1 → 预测看涨；之后 7 天 104→106 真涨 → 命中
        prices = [100, 110, 95, 108, 92, 105, 98, 103, 99, 102, 101, 104,
                  103, 105, 102, 104, 103, 105, 106]
        st = backtest.evaluate(daily(prices))
        self.assertGreaterEqual(st["n"], 1)
        self.assertGreaterEqual(st["n_up"], 1)
        self.assertGreaterEqual(st["hit_up"], 1)
        self.assertIsNotNone(st["hit_up_pct"])

    def test_down_hit(self):
        # i=11 时点：动量 -3.96%（101→97），位置 38.9%（中部）→ 预测看跌；
        # 之后 7 天 97→93 真跌 → 命中
        prices = [100, 90, 105, 92, 108, 95, 102, 94, 107, 96, 101, 97,
                  99, 96, 98, 95, 97, 95, 93]
        st = backtest.evaluate(daily(prices))
        self.assertGreaterEqual(st["n_down"], 1)
        self.assertGreaterEqual(st["hit_down"], 1)

    def test_flat_counted_not_hit(self):
        # 窄幅震荡：动量 <2%、位置中部 → 预测横盘；计入 flat_pct，不进命中分母
        # （18 点保证 i=10 有 +7 天未来可评估）
        prices = [100, 101, 99, 100, 101, 99, 100, 101, 99, 100, 100, 99,
                  100, 101, 99, 100, 101, 99]
        st = backtest.evaluate(daily(prices))
        self.assertGreater(st["n_flat"], 0)
        self.assertEqual(st["hit_up"], 0)
        self.assertEqual(st["hit_down"], 0)
        self.assertIsNone(st["hit_up_pct"])

    def test_insufficient_history(self):
        st = backtest.evaluate(daily([100, 101, 102, 103, 104]))
        self.assertEqual(st["n"], 0)
        self.assertIn("历史不足", st["note"])

    def test_all_future_missing(self):
        # 12 个日线点：可回测时点是 i≥10，但它们的 +7 天未来都不存在
        # → 全部跳过，n=0。不拿现价充数、不倒推。
        prices = [100, 110, 95, 108, 92, 105, 98, 103, 99, 102, 101, 104]
        st = backtest.evaluate(daily(prices))
        self.assertEqual(st["n"], 0)

    def test_avg_return_is_real_pct(self):
        prices = [100, 110, 95, 108, 92, 105, 98, 103, 99, 102, 101, 104,
                  103, 105, 102, 104, 103, 105, 108]   # 末段续涨
        st = backtest.evaluate(daily(prices))
        self.assertIsNotNone(st["avg_ret_pct"])
        self.assertGreater(st["avg_ret_pct"], 0)

    def test_supply_factor_inactive_on_history(self):
        # 历史回补没有挂单量 → 供给因子不生效，活跃因子均值必须 <3（如实）
        prices = [100, 110, 95, 108, 92, 105, 98, 103, 99, 102, 101, 104,
                  103, 105, 102, 104, 103, 105, 106]
        st = backtest.evaluate(daily(prices))
        self.assertLess(st["avg_active_factors"], 3)


class TestAggregate(unittest.TestCase):
    def test_pool_weighted(self):
        rows = [
            {"n": 10, "n_up": 4, "hit_up": 3, "hit_up_pct": 75,
             "n_down": 2, "hit_down": 1, "hit_down_pct": 50,
             "n_flat": 4, "flat_pct": 40, "avg_ret_pct": 1.2,
             "avg_active_factors": 1.5},
            {"n": 30, "n_up": 10, "hit_up": 5, "hit_up_pct": 50,
             "n_down": 10, "hit_down": 4, "hit_down_pct": 40,
             "n_flat": 10, "flat_pct": 33, "avg_ret_pct": -0.4,
             "avg_active_factors": 1.0},
        ]
        agg = backtest.aggregate(rows)
        self.assertEqual(agg["n"], 40)
        self.assertEqual(agg["hit_up"], 8)
        self.assertEqual(agg["hit_up_pct"], 57)     # 8/14（n_up 4+10）加权
        # 平均收益按 n 加权：(1.2*10 + (-0.4)*30)/40 = 0
        self.assertAlmostEqual(agg["avg_ret_pct"], 0.0, places=1)

    def test_empty_pool(self):
        agg = backtest.aggregate([])
        self.assertEqual(agg["n"], 0)
        self.assertIn("样本不足", agg["note"])


if __name__ == "__main__":
    unittest.main()


class TestVerdictBacktest(unittest.TestCase):
    """K 线买入判定回测：判定词 × 命中 × 平均收益，同一 walk-forward 机器。"""

    def test_lean_active_mapping(self):
        for w in ("可买入", "偏多·观望", "偏空·观望", "不建议买入"):
            self.assertTrue(backtest.lean_active(w))
        for w in ("观望", "样本不足", "不存在"):
            self.assertFalse(backtest.lean_active(w))

    def test_topping_series_gives_bearish_bucket(self):
        # 冲顶回落：close 落在区间顶部 83% → 偏空·观望（score -2）
        prices = [50, 60, 70, 80, 90, 100, 110, 108, 106, 104, 102, 100,
                  98, 96, 94, 92, 90, 88, 86, 84]
        st = backtest.evaluate_verdict(daily(prices))
        # 顶部回落序列实测出「不建议买入」（score -5：顶部-2 + 均线下移-1 + 连跌-1 + 破位-1）
        self.assertIn("不建议买入", st["by_verdict"])
        b = st["by_verdict"]["不建议买入"]
        self.assertGreater(b["n"], 0)
        self.assertLessEqual(b["hit"], b["n"])
        self.assertIsNotNone(b["hit_pct"])

    def test_v_bottom_gives_some_bucket(self):
        # V 底反弹：至少出判定，且全部落在桶里（观望也算如实记录）
        prices = [100, 96, 92, 88, 84, 80, 76, 72, 68, 64, 60, 56, 52, 48,
                  44, 40, 44, 48, 52, 56]
        st = backtest.evaluate_verdict(daily(prices))
        self.assertGreater(st["n"], 0)
        self.assertTrue(all(w in backtest.VERDICT_LEAN for w in st["by_verdict"]))

    def test_insufficient_history(self):
        st = backtest.evaluate_verdict(daily([100, 101, 102]))
        self.assertEqual(st["n"], 0)
        self.assertIn("历史不足", st["note"])

    def test_hit_pct_none_for_flat_word(self):
        # 观望词无方向：hit_pct 必须为 None（不算命中分母）；
        # 方向型判定词 hit_pct 必须有值
        prices = [50, 60, 70, 80, 90, 100, 110, 108, 106, 104, 102, 100,
                  98, 96, 94, 92, 90, 88, 86, 84, 82, 80, 78, 76, 74]
        st = backtest.evaluate_verdict(daily(prices))
        for w, b in st["by_verdict"].items():
            if not backtest.lean_active(w):
                self.assertIsNone(b["hit_pct"])
            else:
                self.assertIsNotNone(b["hit_pct"])


class TestVerdictTableRender(unittest.TestCase):
    """看板 #backtest 节必须渲染 K 线判定回测表（合成数据）。"""

    def test_vtable_renders(self):
        import json
        import tempfile
        from datetime import datetime, timedelta, timezone
        from pathlib import Path

        from collector import config, report, store

        tmp = Path(tempfile.mkdtemp()) / "t.db"
        config.DB_PATH = tmp
        store.init_db()
        wl = json.loads(Path("watchlist.json").read_text(encoding="utf-8"))["items"][:2]
        base = datetime(2026, 9, 1, tzinfo=timezone.utc)
        with store.connect() as conn:
            store.upsert_items(conn, wl)
            rows = store.active_items(conn)
            for i in range(200):        # 200 天日线，足够回测
                ts = (base + timedelta(days=i)).isoformat()
                p = 50 + 30 * math.sin(i / 20) + i * 0.05
                for it in rows:
                    store.save_snapshot(conn, it["id"], "buff",
                                    sell_min=round(p, 2), ts=ts)
            html = report.build(conn)
        self.assertIn("K 线买入判定回测", html)
        self.assertIn("判定词", html)
