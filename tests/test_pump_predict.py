"""拉高/囤积检测与方向预测的单元测试。

核心原则：样本不足必须返回 None（不是 0、不是「正常」）；
阈值边界用精确构造的数据钉住，防止调参时无感漂移。
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collector import pump
from collector.forecast import predict

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def series(n, *, price=None, sell=None, buy=None, step_h=1.0, start=T0):
    """构造 n 个采样点。price/sell/buy 传列表则逐点取值（不够则重复最后一个）。"""
    price = price or [100.0] * n
    sell = sell if sell is not None else [100] * n
    buy = buy if buy is not None else [50] * n
    out = []
    for i in range(n):
        p = price[i] if i < len(price) else price[-1]
        s = sell[i] if i < len(sell) else sell[-1]
        b = buy[i] if i < len(buy) else buy[-1]
        out.append((start + timedelta(hours=i * step_h), p, s, b))
    return out


class TestCensoring(unittest.TestCase):
    """数据不足必须显式返回 None——「不知道」≠ 0。"""

    def test_pump_needs_3_points(self):
        self.assertIsNone(pump.detect_pump(series(2)))

    def test_hoard_needs_3_points(self):
        self.assertIsNone(pump.detect_hoard(series(2)))

    def test_predict_needs_3_points(self):
        self.assertIsNone(predict.predict(series(2)))

    def test_pump_with_flat_prices_is_none_stage(self):
        r = pump.detect_pump(series(6))
        self.assertIsNotNone(r)
        self.assertIsNone(r["stage"], "价格横盘不能判拉高")

    def test_window_ref_missing_returns_none(self):
        # 只有 3 个点但跨度不足 3 小时 → 3h 窗口无参照点 → 速率为 None
        pts = series(3, step_h=0.5, price=[100, 110, 120])
        self.assertIsNone(pump.detect_pump(pts))


class TestPump(unittest.TestCase):
    """拉高三段：初起 / 加速 / 过热。"""

    def test_pump_early(self):
        # 3h 涨 3.3% → 1.1%/h ≥ 初起阈值 1.0，未达加速 2.5
        pts = series(6, price=[100, 100, 100, 100, 100, 103.3, 103.3][:6])
        r = pump.detect_pump(pts)
        self.assertEqual(r["stage"], "初起")

    def test_pump_accelerating(self):
        # 3h 涨 8% → 2.67%/h ≥ 加速阈值 2.5
        pts = series(6, price=[100, 100, 100, 100, 100, 108, 108][:6])
        r = pump.detect_pump(pts)
        self.assertEqual(r["stage"], "加速")

    def test_pump_overheat_needs_sell_drop(self):
        # 6h 涨 9% 但在售量不减 → 不是过热（无量能证据）
        pts = series(7, price=[100, 100, 100, 100, 100, 105, 109, 109][:7],
                     sell=[100] * 7)
        r = pump.detect_pump(pts)
        self.assertEqual(r["stage"], "加速", "只有价格证据时不过热")
        # 同样价格 + 在售量 6h 内骤降 25% → 过热
        pts2 = series(7, price=[100, 100, 100, 100, 100, 105, 109, 109][:7],
                      sell=[100, 100, 100, 100, 95, 80, 75, 75][:7])
        r2 = pump.detect_pump(pts2)
        self.assertEqual(r2["stage"], "过热")

    def test_rise_with_sell_rising_is_not_pump(self):
        # 价格缓涨 + 在售量还在增加 = 普通波动/卖家上移，不是拉高
        pts = series(6, price=[100, 100.5, 101, 101.5, 102, 102.5],
                     sell=[100, 105, 110, 115, 120, 125])
        r = pump.detect_pump(pts)
        self.assertIsNone(r["stage"], "3h 涨幅 2.5%/3h=0.83%/h 未达阈值")


class TestHoard(unittest.TestCase):
    """囤积：价格不跌 + 在售收缩 + 求购上升，三证据定档。"""

    def test_full_hoard(self):
        pts = series(25, step_h=1.0,
                     price=[100.0] * 25,                      # 价格纹丝不动
                     sell=[100, 90, 80, 75, 70, 65, 60] + [60] * 18,  # 24h 降 40%
                     buy=[50] * 20 + [70, 70, 70, 70, 70])    # 求购升 40%
        r = pump.detect_hoard(pts)
        self.assertEqual(r["stage"], "囤积特征明显")
        self.assertEqual(r["evidence"], 3)

    def test_two_evidence_is_suspect(self):
        # 价格不跌 + 在售降，但求购没升
        pts = series(25, step_h=1.0, price=[100.0] * 25,
                     sell=[100, 90, 80, 75, 70, 65, 60] + [60] * 18)
        r = pump.detect_hoard(pts)
        self.assertEqual(r["stage"], "疑似囤积")

    def test_price_falling_kills_hoard(self):
        # 在售大降 + 求购大升，但价格跌 5% → 出货不是囤积
        pts = series(25, step_h=1.0, price=[100 - i * 0.2 for i in range(25)],
                     sell=[100, 90, 80, 75, 70, 65, 60] + [60] * 18,
                     buy=[50] * 20 + [70, 70, 70, 70, 70])
        r = pump.detect_hoard(pts)
        self.assertIsNone(r["stage"], "价格下跌时在售收缩是出货不是囤积")

    def test_natural_turnover_not_hoard(self):
        # 在售量缓降 5%（自然成交）、价格横盘 → 不判定
        pts = series(25, step_h=1.0, price=[100.0] * 25,
                     sell=[100 - i * 0.2 for i in range(25)])
        r = pump.detect_hoard(pts)
        self.assertIsNone(r["stage"])


class TestPredict(unittest.TestCase):
    """三因子方向预测。"""

    def test_bottom_reversion_up(self):
        # 60 天区间 [90,110]，当前价 92（底部 10%）→ 回归因子 +1
        pts = series(30, step_h=12.0,
                     price=[110, 105, 100, 95, 92, 92, 92] + [92] * 23)
        r = predict.predict(pts)
        self.assertEqual(r["direction"], "up")
        self.assertEqual(r["factor_scores"]["revert"], 1.0)

    def test_top_reversion_down(self):
        pts = series(30, step_h=12.0,
                     price=[90, 95, 100, 105, 109, 109, 109] + [109] * 23)
        r = predict.predict(pts)
        self.assertEqual(r["direction"], "down")

    def test_supply_squeeze_pushes_up(self):
        # 价格横盘 + 在售量骤降 → 供给因子 +1 → up
        pts = series(25, step_h=1.0, price=[100.0] * 25,
                     sell=[100, 95, 88, 80, 75, 70] + [70] * 19)
        r = predict.predict(pts)
        self.assertEqual(r["direction"], "up")
        self.assertEqual(r["factor_scores"]["supply"], 1.0)

    def test_flat_when_no_factor_fires(self):
        pts = series(25, step_h=1.0, price=[100.0] * 25, sell=[100] * 25)
        r = predict.predict(pts)
        self.assertEqual(r["direction"], "flat")
        self.assertEqual(r["confidence"], "无有效信号")

    def test_conflicting_factors_are_flat(self):
        # 区间底部(+1 回归) 与 24h 明显下跌(-1 动量) 对冲 → flat
        # 价格表：前 11 步缓降 110→105，再 7 步降 105→87（多天前），
        # 最后 2 步（最后 24h）89→87 = -2.25% 达动量阈值；区间 [87,110]
        # 位置 0% → 回归 +1；在售量恒定 → 供给 0
        price = ([110, 109.5, 109, 108.5, 108, 107.5, 107, 106.5, 106, 105.5, 105]
                 + [103, 101, 99, 97, 95, 93, 91]
                 + [90.5, 90, 89.8, 89, 88.5, 88, 87.5, 87.2]
                 + [87, 86, 85])   # 最后 24h（2 步）：87→85 = -2.30% 达动量阈值
        pts = series(len(price), step_h=12.0, price=price)
        r = predict.predict(pts)
        self.assertEqual(r["factor_scores"]["momentum"], -1.0, "24h 跌幅必须过阈值")
        self.assertEqual(r["factor_scores"]["revert"], 1.0)
        self.assertEqual(r["direction"], "flat",
                         "动量向下与回归向上对冲时不出方向")
        self.assertEqual(r["confidence"], "多因子但方向分歧")

    def test_horizon_stated(self):
        r = predict.predict(series(5))
        self.assertEqual(r["horizon_days"], 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
