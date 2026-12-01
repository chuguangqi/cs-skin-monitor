"""C5 批量价格采集的解析边界。

接口契约钉死：success/errorCode 判定、price 字符串/数字兼容、
零价丢弃、401110 套餐错误单独提示。纯函数离线可测。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector.sources.c5 import C5Error, fetch_batch, parse_batch  # noqa: E402


class TestParseBatch(unittest.TestCase):
    def test_ok_digital_price(self):
        payload = {"success": True, "errorCode": 0,
                   "data": {"AK-47 | Redline (Field-Tested)": {
                       "itemId": "123", "price": 391, "count": 104}}}
        out = parse_batch(payload)
        self.assertEqual(out, {"AK-47 | Redline (Field-Tested)":
                              {"sell_min": 391.0, "sell_cnt": 104}})

    def test_string_price_compatible(self):
        payload = {"success": True, "errorCode": 0,
                   "data": {"X": {"price": "6.71", "count": "623"}}}
        out = parse_batch(payload)
        self.assertEqual(out["X"]["sell_min"], 6.71)
        self.assertEqual(out["X"]["sell_cnt"], 623)

    def test_zero_price_dropped(self):
        payload = {"success": True, "errorCode": 0,
                   "data": {"X": {"price": 0, "count": 5},
                            "Y": {"price": None, "count": 5},
                            "Z": {"price": 8.0, "count": 0}}}
        out = parse_batch(payload)
        self.assertEqual(out, {"Z": {"sell_min": 8.0, "sell_cnt": 0}})

    def test_error_code_raises(self):
        payload = {"success": False, "errorCode": 401110,
                   "errorMsg": "当前没有生效的API套餐"}
        with self.assertRaises(C5Error) as ctx:
            parse_batch(payload)
        self.assertIn("401110", str(ctx.exception))
        self.assertIn("套餐", str(ctx.exception))

    def test_generic_error_raises(self):
        payload = {"success": False, "errorCode": 400001,
                   "errorMsg": "请输入正确的 app-Key"}
        with self.assertRaises(C5Error):
            parse_batch(payload)

    def test_missing_data_raises(self):
        with self.assertRaises(C5Error):
            parse_batch({"success": True, "errorCode": 0})


class TestFetchBatch(unittest.TestCase):
    def _fake(self, payload, status=200):
        resp = mock.Mock()
        resp.status_code = status
        resp.json = lambda: payload
        sess = mock.Mock()
        sess.post = mock.Mock(return_value=resp)
        return sess

    def test_ok_path_and_params(self):
        payload = {"success": True, "errorCode": 0,
                   "data": {"M4A4 | Howl (Factory New)": {"price": 3000, "count": 12}}}
        sess = self._fake(payload)
        out = fetch_batch(sess, "k" * 32, ["M4A4 | Howl (Factory New)"])
        self.assertEqual(out["M4A4 | Howl (Factory New)"]["sell_min"], 3000.0)
        _, kw = sess.post.call_args
        self.assertEqual(kw["params"]["app-key"], "k" * 32)
        self.assertEqual(kw["json"]["appId"], "730")

    def test_missing_key_raises_before_request(self):
        sess = mock.Mock()
        sess.post = mock.Mock()          # 若被调用即失败
        with self.assertRaises(C5Error):
            fetch_batch(sess, "", ["X"])
        sess.post.assert_not_called()

    def test_http_error_raises(self):
        sess = self._fake({}, status=403)
        with self.assertRaises(C5Error):
            fetch_batch(sess, "k", ["X"])


if __name__ == "__main__":
    unittest.main()
