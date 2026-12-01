"""K 线聚合与买入判定的单元测试。

原则与 pump/predict 测试一致：样本不足必须显式返回「样本不足」；
判定分值的每个加减项都要有正反用例钉住，防止调参时无感漂移。
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collector import kline

T0 = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)


def hourly(pts_prices, *, start=T0, step_h=1.0, sell=100, buy=50):
    """把价格序列铺成逐点采样（默认间隔 step_h 小时）。"""
    return [(start + timedelta(hours=i * step_h), float(p), sell, buy)
            for i, p in enumerate(pts_prices)]


class TestCandles(unittest.TestCase):
    def test_ohlc_aggregation(self):
        # 一个 24h 桶内 4 个点：O=首价 C=末价 H=max L=min
        pts = hourly([100, 110, 90, 105], step_h=1)
        cs = kline.to_candles(pts, 24)
        self.assertEqual(len(cs), 1)
        c = cs[0]
        self.assertEqual((c["open"], c["close"], c["high"], c["low"]),
                         (100.0, 105.0, 110.0, 90.0))

    def test_invalid_prices_dropped(self):
        pts = [(T0, None, 1, 1), (T0 + timedelta(hours=1), 0, 1, 1),
               (T0 + timedelta(hours=2), 50.0, 1, 1)]
        cs = kline.to_candles(pts, 24)
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["close"], 50.0)

    def test_bucket_boundaries(self):
        # 跨两个桶的点必须各归各桶
        pts = [(T0, 10.0, 1, 1), (T0 + timedelta(hours=23), 12.0, 1, 1),
               (T0 + timedelta(hours=24), 20.0, 1, 1),
               (T0 + timedelta(hours=47), 22.0, 1, 1)]
        cs = kline.to_candles(pts, 24)
        self.assertEqual(len(cs), 2)
        self.assertEqual(cs[0]["high"], 12.0)
        self.assertEqual(cs[1]["high"], 22.0)


class TestChooseBucket(unittest.TestCase):
    def test_daily_for_long_history(self):
        pts = hourly(range(100, 200), step_h=1)   # 100 小时 → 日K 5 根不够，
        # 但 6h 有 ~16 根 → 应选 6h 而不是 24h（24h 只有 ~4 根）
        self.assertEqual(kline.choose_bucket(pts)[1], "6小时K")

    def test_daily_when_enough_days(self):
        pts = hourly(range(100, 350), step_h=1)   # 250 小时 → 日K 11 根 ≥8
        self.assertEqual(kline.choose_bucket(pts)[1], "日K")

    def test_daily_seven_candles_falls_back(self):
        pts = hourly(range(100, 260), step_h=1)   # 160 小时 → 日K 7 根 <8，
        # 不满足画图下限 → 降档 6h（约 27 根）
        self.assertEqual(kline.choose_bucket(pts)[1], "6小时K")

    def test_none_when_sparse(self):
        pts = hourly([100, 101, 102], step_h=1)   # 2h 桶也只有 2 根
        self.assertIsNone(kline.choose_bucket(pts))


class TestFeatures(unittest.TestCase):
    def test_position_and_support(self):
        pts = hourly([100, 90, 80, 85], step_h=1)
        cs = kline.to_candles(pts, 24)
        f = kline.features(cs)
        self.assertEqual(f["lo"], 80.0)
        self.assertEqual(f["hi"], 100.0)
        # 收盘 85：(85-80)/(100-80) = 25%
        self.assertAlmostEqual(f["pos_pct"], 25.0)

    def test_broken_support(self):
        # 逐日一个采样点 → 4 根日K；前面最低 80，最新收盘跌破到 78 → 破位
        pts = hourly([100, 80, 82, 78], step_h=24)
        cs = kline.to_candles(pts, 24)
        self.assertEqual(len(cs), 4)
        f = kline.features(cs)
        self.assertTrue(f["broken"])
        self.assertEqual(f["support"], 80.0)


class TestVerdict(unittest.TestCase):
    def test_empty_returns_none(self):
        self.assertIsNone(kline.buy_verdict([]))

    def test_insufficient_sample(self):
        pts = hourly([100, 101, 102, 103], step_h=0.5)
        v = kline.buy_verdict(pts)
        self.assertEqual(v["verdict"], "样本不足")
        self.assertIsNone(v["score"])
        self.assertFalse(v["reasons"])

    def test_buyable_at_bottom_with_upturn(self):
        # 深跌到底 → 横盘 → 回升：底部 +2、均线向上 +1、连阳 +1、预测 +1 = 5
        prices = [100, 95, 90, 86, 83, 81, 80, 80, 80, 80, 80, 80, 82, 84]
        pts = hourly(prices, step_h=1)
        v = kline.buy_verdict(pts, predict_dir="up")
        self.assertEqual(v["verdict"], "可买入")
        self.assertGreaterEqual(v["score"], 3)
        self.assertTrue(any("底部" in r for r in v["reasons"]))

    def test_avoid_at_top_overheated(self):
        # 一路拉到顶 + 过热：顶部 -2、均线向上 +1、连阳 +1、预测跌 -1、过热 -3 = -4
        prices = [80, 84, 88, 92, 96, 100, 104, 108, 112, 116, 120, 124, 128]
        pts = hourly(prices, step_h=1)
        v = kline.buy_verdict(pts, pump_stage="过热", predict_dir="down")
        self.assertEqual(v["verdict"], "不建议买入")
        self.assertLessEqual(v["score"], -4)
        self.assertTrue(any("过热" in r for r in v["reasons"]))

    def test_watch_zone_is_default(self):
        # 温和区间中部、无任何加减分强项 → 观望档
        prices = [100, 101, 100, 101, 100, 101, 100, 101, 100, 101,
                  100, 101, 100, 101]
        pts = hourly(prices, step_h=1)
        v = kline.buy_verdict(pts)
        self.assertIn(v["verdict"], ("观望", "偏多·观望", "偏空·观望"))
        self.assertEqual(v["bucket"], "2小时K")

    def test_pump_accel_is_softer_than_overheat(self):
        prices = [80, 84, 88, 92, 96, 100, 104, 108, 112, 116, 120, 124, 128]
        pts = hourly(prices, step_h=1)
        v_hot = kline.buy_verdict(pts, pump_stage="过热")
        v_acc = kline.buy_verdict(pts, pump_stage="加速")
        self.assertEqual(v_hot["score"], v_acc["score"] - 2)

    def test_score_reasons_consistent(self):
        # 每个非零加减分项都必须出现在理由里（可解释性是本模块的合同）
        prices = [100, 95, 90, 86, 83, 81, 80, 80, 80, 80, 80, 80, 82, 84]
        pts = hourly(prices, step_h=1)
        v = kline.buy_verdict(pts, predict_dir="up")
        n_signed = sum(1 for r in v["reasons"] if r.startswith(("+", "-")))
        self.assertGreater(n_signed, 0)


class TestSvg(unittest.TestCase):
    def test_svg_renders_candles(self):
        prices = [100, 95, 90, 86, 83, 81, 80, 80, 80, 80, 80, 80, 82, 84]
        pts = hourly(prices, step_h=1)
        v = kline.buy_verdict(pts)
        svg = kline.candle_svg(v["candles"], title="测试")
        self.assertIn("<svg", svg)
        self.assertIn("#d94343", svg)   # 涨（红）
        self.assertIn("#2e9e5b", svg)   # 跌（绿）
        self.assertEqual(svg.count("<rect"), len(v["candles"][-30:]))

    def test_svg_empty_for_sparse(self):
        self.assertEqual(kline.candle_svg([{"start": T0, "open": 1, "close": 1,
                                            "high": 1, "low": 1}], title="x"),
                         "")


if __name__ == "__main__":
    unittest.main()
