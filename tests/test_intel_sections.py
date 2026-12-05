"""intel 页面板块单测：四个板块的渲染纪律。

钉住的纪律：
1. 每个板块都有自己的 id（导航锚点一一对应，test_no_duplicate_targets 盯着）
2. #dir 警告条写明「幅度分布不是方向预测」与「只能排序不能报数」
3. #fc 必须有「成交是坏事」红条
4. #radar 必须有「这不是会涨的名单」红条 + 推送状态
5. 空库时各板块显示「本节暂不可用」而不是让整页 500
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config
from collector.intel import section_dir, section_fc, section_radar, section


def _dir_dict(rows=None):
    rows = rows if rows is not None else [{
        "item_id": 1, "name": "AK-47 | 红线", "ask": 100.0, "mom": 0.05,
        "med_net": 0.02, "band": [90.0, 100.0, 110.0], "span_pct": 20.0,
        "p_up5": 0.20, "p_drop5": 0.10, "p_up": 0.55, "long_med": 0.01,
        "trend": "上行", "score": 10.0, "src": "buff", "sigma_pct": 3.0,
    }]
    return {"ok": bool(rows), "rows": rows,
            "market": {"buff": 1, "uu": 0}, "coverage": {"n": len(rows)},
            "market_note": "悠悠 未接入，预测只跑 BUFF 单市场",
            "h_main": 7, "today": "2026-12-04", "z_n": len(rows),
            "pool_med_net": 0.02}


class TestSectionDir(unittest.TestCase):

    def test_renders_with_id_and_warnings(self):
        h = section_dir.render(_dir_dict())
        self.assertIn('id="dir"', h)
        self.assertIn("不是方向预测", h)
        self.assertIn("只能排序", h)
        self.assertIn("悠悠 未接入", h)          # 市场说明条
        self.assertIn("AK-47 | 红线", h)

    def test_regime_note_rendered(self):
        d = _dir_dict()
        d["regime_note"] = "近期 30 天普跌行情（跌超 5% 占比 58% vs 全历史 31%）：尾部概率按全历史校准，仅供参考。"
        h = section_dir.render(d)
        self.assertIn("普跌行情", h)
        self.assertIn("仅供参考", h)

    def test_score_table_skips_tiny_bins(self):
        """n<30 的分桶（如尾部 n=1）没有统计意义，不进成绩单。"""
        ev = {"n": 400, "cover": 0.8, "hit": 0.6, "ic": 0.03,
              "bins_drop5": [{"lo": 0, "hi": 16, "pred": 8, "act": 8, "n": 100},
                            {"lo": 62, "hi": 62, "pred": 62, "act": 100, "n": 1}]}
        h = section_dir.render(_dir_dict(), ev)
        self.assertNotIn("62%–62%", h)   # 极小桶不在表里
        self.assertIn("n=400", h)

    def test_empty_shows_unavailable(self):
        h = section_dir.render(_dir_dict(rows=[]))
        self.assertIn('id="dir"', h)
        self.assertIn("本节暂不可用", h)


class TestSectionFc(unittest.TestCase):

    def test_renders_with_id_and_bad_banner(self):
        d = _dir_dict()
        ev = {"n": 100, "gamma": 0.94,
              "k": {5: {"auc": 0.63, "pred": 0.18, "act": 0.20, "n": 100}}}
        preds = {1: {"fill": {5: 0.18}, "limit_price": 95.0,
                     "cond": "现价 ¥100.00 下方 5% 挂单", "action": "挂单等待"}}
        h = section_fc.render(d, ev, preds)
        self.assertIn('id="fc"', h)
        self.assertIn("成交是坏事", h)
        self.assertIn("−11.9%", h)               # 成交组实证数字必须写出来
        self.assertIn("95.00", h)

    def test_empty_shows_unavailable(self):
        h = section_fc.render({"rows": []})
        self.assertIn('id="fc"', h)
        self.assertIn("本节暂不可用", h)


class TestSectionRadar(unittest.TestCase):

    def test_renders_with_id_and_warning(self):
        s = {"mode": "up", "rows": [{
            "radar_rank": 1, "name": "AK-47 | 红线", "ask": 100.0,
            "med_net": 0.02, "band": [90.0, 100.0, 110.0], "span_pct": 20.0,
            "p_up5": 0.20, "p_drop5": 0.10, "limit_price": 95.0}],
            "eligible": 1, "pool": 5, "scanned": 5}
        h = section_radar.render(s, {"last_push": None, "today_pushed": False})
        self.assertIn('id="radar"', h)
        self.assertIn("这不是会涨的名单", h)
        self.assertIn("64.5%", h)
        self.assertIn("AK-47 | 红线", h)

    def test_relative_mode_note(self):
        s = {"mode": "relative", "rows": [{
            "radar_rank": 1, "name": "X", "ask": 100.0, "med_net": -0.01,
            "band": [95.0, 100.0, 105.0], "span_pct": 10.0,
            "p_up5": 0.05, "p_drop5": 0.30, "limit_price": None}],
            "eligible": 0, "pool": 5, "scanned": 5}
        h = section_radar.render(s, {"last_push": None, "today_pushed": False})
        self.assertIn("相对排序", h)
        self.assertIn("不是会涨的名单", h)


class TestSectionIntel(unittest.TestCase):

    def test_renders_degraded_title(self):
        rk = {"rows": [{
            "rank": 1, "name": "AK-47 | 红线", "score": 82.3, "px": 100.0,
            "friction_pct": 6.4, "parts": {"value": 80, "peer": 60, "demand": 70},
            "used": ["value", "peer", "demand"]}]}
        h = section.render(rk)
        self.assertIn('id="intel"', h)
        self.assertIn("已降级为参考", h)

    def test_empty_returns_blank(self):
        self.assertEqual(section.render({"rows": []}), '')


if __name__ == "__main__":
    unittest.main()
