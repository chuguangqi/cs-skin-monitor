"""eventcal 的算式与数据纪律。三条硬口径必须钉死：

- 锚点 = 事件日之后第一个采样点，不是事件前最后一价（公告可能盘中已消化）；
- 窗口不够 = 右删失返回 None，聚合时如实剔除，「没有数据」不能被中位数吞掉；
- 同类事件的 n 是事件数不是标的数，样本小必须写「仅供参考」。
"""
import json
import unittest
from pathlib import Path

from collector import eventcal

# 三天的价格序列：事件锚定 2026-01-10（事件日后第一个点）
P = [("2026-01-09T20:00:00+00:00", 100.0),   # 事件前最后一价，不得当锚点
     ("2026-01-10T02:00:00+00:00", 102.0),   # 事件后第一个点 = 锚点
     ("2026-01-24T02:00:00+00:00", 112.2)]   # 14 天后 = 出场价


class TestWindowReturn(unittest.TestCase):
    def test_uses_first_price_after_event_not_before(self):
        # 100 → 112.2 是事件前的价格；锚 102 → 112.2 = +10.0%
        r = eventcal.window_return(P, "2026-01-10", after_days=14)
        self.assertAlmostEqual(r, 10.0, places=4)

    def test_right_censored_when_window_incomplete(self):
        short = P[:2]                       # 没有 14 天后的数据
        self.assertIsNone(eventcal.window_return(short, "2026-01-10"),
                          "窗口不足必须删失，不能拿最后一个点凑数")

    def test_censored_when_no_data_after_event(self):
        self.assertIsNone(eventcal.window_return([], "2026-01-10"))

    def test_event_before_all_data_is_censored(self):
        # 事件远早于数据起点时，锚点和出场点会重合成同一个采样点，
        # 算出 0% 收益——那是把「没有窗口数据」伪装成「价格没动」，必须删失
        self.assertIsNone(eventcal.window_return(P, "2025-12-01", after_days=14))

    def test_rejects_bad_window(self):
        with self.assertRaises(ValueError):
            eventcal.window_return(P, "2026-01-10", after_days=0)


class TestAggregate(unittest.TestCase):
    def test_empty_is_explicit_zero(self):
        agg = eventcal.aggregate([])
        self.assertEqual(agg["n"], 0)
        self.assertIsNone(agg["median_pct"])
        self.assertIn("还没有可用实证", agg["note"])

    def test_censored_counted_as_censored_not_dropped_silently(self):
        agg = eventcal.aggregate([10.0, None, 20.0])
        self.assertEqual(agg["n"], 2)
        self.assertEqual(agg["censored"], 1)
        self.assertAlmostEqual(agg["median_pct"], 15.0, places=2)

    def test_small_sample_flagged(self):
        self.assertIn("仅供参考", eventcal.aggregate([10.0])["note"])
        self.assertIn("仅供参考",
                      eventcal.aggregate([10.0, 20.0])["note"])

    def test_enough_samples_no_flag(self):
        agg = eventcal.aggregate([10.0, 12.0, 14.0])
        self.assertNotIn("仅供参考", agg["note"])
        self.assertAlmostEqual(agg["median_pct"], 12.0, places=2)


class TestLoadEvents(unittest.TestCase):
    def setUp(self):
        self.dir = Path(__file__).parent / "_tmp_eventcal"
        self.dir.mkdir(exist_ok=True)

    def tearDown(self):
        for f in self.dir.iterdir():
            f.unlink()
        self.dir.rmdir()

    def _write(self, obj) -> Path:
        p = self.dir / "events.json"
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return p

    def test_missing_file_is_empty_not_error(self):
        self.assertEqual(eventcal.load_events(self.dir / "none.json"), [])

    def test_valid_file_passes(self):
        p = self._write([{"date": "2026-01-09", "type": "rare_pool_frozen"}])
        evs = eventcal.load_events(p)
        self.assertEqual(len(evs), 1)

    def test_bad_date_raises(self):
        p = self._write([{"date": "2026/01/09", "type": "rare_pool_frozen"}])
        with self.assertRaises(ValueError):
            eventcal.load_events(p)

    def test_unknown_type_raises_with_registered_types(self):
        p = self._write([{"date": "2026-01-09", "type": "hype"}])
        with self.assertRaises(ValueError) as ctx:
            eventcal.load_events(p)
        self.assertIn("rare_pool_frozen", str(ctx.exception),
                      "报错里要列出已登记类型，人工维护者才知道怎么改")

    def test_items_must_be_list(self):
        p = self._write([{"date": "2026-01-09", "type": "case_release",
                          "items": "千瓦武器箱"}])
        with self.assertRaises(ValueError):
            eventcal.load_events(p)

    def test_real_seed_file_loads(self):
        """仓库里的 events.json 必须能通过校验——种子文件自己先守规矩。"""
        root = Path(__file__).parent.parent
        evs = eventcal.load_events(root / "events.json")
        self.assertGreaterEqual(len(evs), 3)
        self.assertTrue(all(e["note"] for e in evs),
                        "每条事件都要带来源注记")


class TestDaysUntil(unittest.TestCase):
    def test_positive_negative_zero(self):
        self.assertEqual(eventcal.days_until("2027-01-01",
                         asof=__import__("datetime").datetime(2026, 12, 31,
                                 tzinfo=__import__("datetime").timezone.utc)), 1)
        self.assertEqual(eventcal.days_until("2026-01-01",
                         asof=__import__("datetime").datetime(2026, 1, 2,
                                 tzinfo=__import__("datetime").timezone.utc)), -1)
        self.assertEqual(eventcal.days_until("2026-01-02",
                         asof=__import__("datetime").datetime(2026, 1, 2,
                                 tzinfo=__import__("datetime").timezone.utc)), 0)


if __name__ == "__main__":
    unittest.main()
