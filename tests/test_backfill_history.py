"""回补历史日线的解析与写入边界。

历史端点一次给全年日线，是 K 线判定立刻生效的数据来源——
解析规则（毫秒时间戳、丢无效价、去重、升序）必须离线钉死。
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector.sources.buff import (BuffError, fetch_price_history,  # noqa: E402
                                    parse_history_points)


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


class TestParseHistoryPoints(unittest.TestCase):
    def test_basic_sorted_and_tz(self):
        pts = [[ms("2026-11-01T08:00:00+00:00"), 6.2],
               [ms("2026-10-30T08:00:00+00:00"), 6.5]]
        out = parse_history_points(pts)
        self.assertEqual(len(out), 2)
        # 升序：更早的在前
        self.assertEqual(out[0][0], datetime(2026, 10, 30, 8, tzinfo=timezone.utc))
        self.assertEqual(out[0][1], 6.5)
        self.assertEqual(out[1][1], 6.2)

    def test_drops_invalid(self):
        pts = [[ms("2026-11-01T08:00:00+00:00"), 6.2],
               [ms("2026-11-02T08:00:00+00:00"), None],
               [ms("2026-11-03T08:00:00+00:00"), 0],
               [ms("2026-11-04T08:00:00+00:00"), -1],
               ["bad", 5.0],
               [None, 5.0],
               [ms("2026-11-05T08:00:00+00:00"), "not-a-number"],
               [1, 2, 3],          # 点位格式不对
               "junk"]             # 根本不是列表
        out = parse_history_points(pts)
        self.assertEqual(out, [(datetime(2026, 11, 1, 8, tzinfo=timezone.utc), 6.2)])

    def test_dedupe_same_ts_keeps_last(self):
        t = ms("2026-11-01T08:00:00+00:00")
        out = parse_history_points([[t, 6.0], [t, 6.1]])
        self.assertEqual(out, [(datetime(2026, 11, 1, 8, tzinfo=timezone.utc), 6.1)])

    def test_empty(self):
        self.assertEqual(parse_history_points([]), [])
        self.assertEqual(parse_history_points(None), [])


class TestFetchPriceHistory(unittest.TestCase):
    def _fake_session(self, payload, status=200):
        resp = mock.Mock()
        resp.status_code = status
        resp.json = lambda: payload
        sess = mock.Mock()
        sess.get = mock.Mock(return_value=resp)
        return sess

    def _payload(self, points, buy=None, cnt=None):
        lines = [
            {"key": "buy_point", "name": "购买价格", "points": []},
            {"key": "sell_min_price_history", "name": "在售最低",
             "points": points},
        ]
        if buy is not None:
            lines.append({"key": "buy_max_price_history", "name": "求购最高",
                         "points": buy})
        if cnt is not None:
            lines.append({"key": "sell_num_history", "name": "在售数量",
                         "points": cnt})
        return {"code": "OK", "data": {"currency": "人民币", "days": 365,
                                       "lines": lines}}

    def test_ok_path(self):
        pts = [[ms("2026-06-01T00:00:00+00:00"), 5.5],
               [ms("2026-06-02T00:00:00+00:00"), 5.7]]
        out = fetch_price_history(self._fake_session(self._payload(pts)), "34402")
        # 返回三条线（sell_min 主线索引，buy_max/sell_cnt 缺失时为空）
        self.assertEqual(len(out["sell_min"]), 2)
        self.assertEqual(out["buy_max"], [])
        self.assertEqual(out["sell_cnt"], [])
        sess = self._fake_session(self._payload(pts))
        fetch_price_history(sess, "34402")
        # 必须带上 days/currency/game 参数（端点契约）
        _, kw = sess.get.call_args
        self.assertEqual(kw["params"]["days"], 365)
        self.assertEqual(kw["params"]["currency"], "CNY")

    def test_buy_max_and_cnt_lines_parsed(self):
        pts = [[ms("2026-06-01T00:00:00+00:00"), 5.5],
               [ms("2026-06-02T00:00:00+00:00"), 5.7]]
        buy = [[ms("2026-06-01T00:00:00+00:00"), 5.2],
               [ms("2026-06-02T00:00:00+00:00"), 5.4]]
        cnt = [[ms("2026-06-01T00:00:00+00:00"), 500],
               [ms("2026-06-02T00:00:00+00:00"), 520]]
        out = fetch_price_history(self._fake_session(
            self._payload(pts, buy=buy, cnt=cnt)), "34402")
        self.assertEqual(len(out["buy_max"]), 2)
        self.assertEqual(out["buy_max"][0][1], 5.2)
        self.assertEqual(len(out["sell_cnt"]), 2)
        self.assertEqual(out["sell_cnt"][1][1], 520)

    def test_login_required_raises(self):
        sess = self._fake_session({"code": "Login Required", "data": None})
        with self.assertRaises(BuffError) as ctx:
            fetch_price_history(sess, "34402")
        self.assertIn("Cookie", str(ctx.exception))

    def test_missing_line_raises(self):
        payload = {"code": "OK", "data": {"lines": [
            {"key": "other", "points": [[1, 1]]}]}}
        with self.assertRaises(BuffError):
            fetch_price_history(self._fake_session(payload), "34402")

    def test_http_error_raises(self):
        sess = self._fake_session({}, status=403)
        with self.assertRaises(BuffError):
            fetch_price_history(sess, "34402")


if __name__ == "__main__":
    unittest.main()
