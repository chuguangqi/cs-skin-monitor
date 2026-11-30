"""悠悠采集器单测（离线）。

签名算法本身无法离线验证对错（只有服务端知道），但可以验证三件事：
1. 待签名串的构造规则正确（排序、跳过 sign 与空值）
2. 签名函数是确定性的、格式正确
3. 探测结果的归类逻辑正确 —— 这决定 probe 脚本会不会给错结论
4. 缺凭据/缺路径/缺映射时必须干净跳过，不能崩、更不能静默返回 0 条
"""
import unittest

from collector import config
from collector.sources import uu


class TestSignedQuery(unittest.TestCase):

    def test_sorted_by_ascii(self):
        q = uu.sorted_query({"b": 2, "a": 1, "c": 3})
        self.assertEqual(q, "a=1&b=2&c=3")

    def test_skips_sign_and_empty(self):
        q = uu.sorted_query({"a": 1, "sign": "xxx", "b": None, "c": ""})
        self.assertEqual(q, "a=1")

    def test_case_sensitive_ordering(self):
        """大写字母 ASCII 小于小写，排序必须按原始字节而不是忽略大小写。"""
        q = uu.sorted_query({"appKey": "K", "timestamp": "T"})
        self.assertEqual(q, "appKey=K&timestamp=T")

    def test_empty(self):
        self.assertEqual(uu.sorted_query({}), "")


class TestSign(unittest.TestCase):

    def test_md5_deterministic_uppercase(self):
        s1 = uu.sign_md5("secret", "a=1&b=2")
        s2 = uu.sign_md5("secret", "a=1&b=2")
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 32)
        self.assertEqual(s1, s1.upper())

    def test_md5_secret_wraps_both_ends(self):
        """secret 必须拼在首尾两侧，只拼一侧是常见实现错误。"""
        both = uu.sign_md5("s", "a=1")
        left = __import__("hashlib").md5(b"sa=1").hexdigest().upper()
        right = __import__("hashlib").md5(b"a=1s").hexdigest().upper()
        self.assertNotEqual(both, left)
        self.assertNotEqual(both, right)

    def test_make_sign_requires_credential(self):
        with self.assertRaises(uu.UUError):
            uu.make_sign({"a": 1}, scheme="md5", app_secret=None)
        with self.assertRaises(uu.UUError):
            uu.make_sign({"a": 1}, scheme="rsa", private_key=None)

    def test_timestamp_format(self):
        ts = uu.uu_timestamp()
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class TestClassify(unittest.TestCase):
    """这四个分支决定 probe 会不会给出错误结论。"""

    def test_success(self):
        self.assertEqual(uu.classify({"code": 0, "msg": "ok"}), "sign_ok")

    def test_sign_rejected(self):
        self.assertEqual(uu.classify({"code": 1001, "msg": "签名校验失败"}), "sign_bad")
        self.assertEqual(uu.classify({"code": 401, "msg": "invalid sign"}), "sign_bad")

    def test_real_response_from_probe(self):
        """2026-11-30 实测：假 appKey 打不存在的路径，服务端真实返回这个。

        它不是 404 而是 4001 —— 证明服务端先验签后解析路径，
        也证明「用假凭据跑探测」不会误判成 sign_ok。
        """
        real = {"code": 4001, "msg": "验签失败", "timestamp": 1796028813963}
        self.assertEqual(uu.classify(real), "sign_bad")

    def test_path_error_means_sign_passed(self):
        """路径不存在说明签名已经过了 —— 这是整个探测策略的依据。"""
        self.assertEqual(uu.classify({"code": 404, "msg": "接口不存在"}), "sign_ok")

    def test_http_404_is_unknown(self):
        self.assertEqual(uu.classify(None, "HTTP 404: not found"), "unknown")

    def test_network_error(self):
        self.assertEqual(uu.classify(None, "Connection refused"), "error")

    def test_garbage_is_unknown(self):
        self.assertEqual(uu.classify(None), "unknown")
        self.assertEqual(uu.classify({"code": 999, "msg": "???"}), "unknown")


class TestParseMarket(unittest.TestCase):

    def test_standard_fields(self):
        raw = {"code": 0, "data": {"marketPrice": "1234.5", "purchasePrice": 1100,
                                   "dailyRent": "12.5", "onSaleCount": 87}}
        p = uu.parse_market(raw)
        self.assertEqual(p["sell_min"], 1234.5)
        self.assertEqual(p["buy_max"], 1100.0)
        self.assertEqual(p["rent_daily"], 12.5)
        self.assertEqual(p["sell_cnt"], 87)

    def test_list_payload(self):
        raw = {"code": 0, "data": [{"sellPrice": 100}]}
        self.assertEqual(uu.parse_market(raw)["sell_min"], 100.0)

    def test_dirty_values_are_dropped_not_zeroed(self):
        """脏值必须丢掉，不能返回 0 —— 0 会被当成真实价格污染所有统计。"""
        p = uu.parse_market({"code": 0, "data": {"marketPrice": "--",
                                                 "purchasePrice": "",
                                                 "dailyRent": None}})
        self.assertEqual(p, {})

    def test_missing_data_key(self):
        self.assertEqual(uu.parse_market({"code": 0}), {})


class TestCollectSkips(unittest.TestCase):
    """缺条件时必须干净跳过并写清原因，不能崩、也不能假装成功。"""

    def setUp(self):
        # 除 test_no_app_key 外，其余用例默认凭据齐全，才能测到后面的分支
        self._old_key = config.UU_APP_KEY
        config.UU_APP_KEY = "test-key"

    def tearDown(self):
        config.UU_APP_KEY = self._old_key

    def _run(self, **kw):
        health, items = [], []
        ok, fail = uu.collect([{"id": 1, "market_hash_name": "A", "cn_name": "a"}],
                              lambda i, p: items.append(p),
                              lambda *a: health.append(a), **kw)
        return ok, fail, health, items

    def test_no_path(self):
        ok, fail, health, items = self._run(ids={1: "t1"})
        self.assertEqual((ok, fail), (0, 0))
        self.assertIn("路径", health[0][-1])
        self.assertEqual(items, [])

    def test_no_ids(self):
        ok, fail, health, items = self._run(path="/open/v1/api/x", ids={})
        self.assertEqual((ok, fail), (0, 0))
        self.assertIn("item_ids", health[0][-1])

    def test_no_app_key(self):
        config.UU_APP_KEY = ""
        ok, fail, health, items = self._run(path="/open/v1/api/x", ids={1: "t1"})
        self.assertEqual((ok, fail), (0, 0))
        self.assertIn("UU_APP_KEY", health[0][-1])

    def test_ids_without_overlap(self):
        ok, fail, health, items = self._run(path="/open/v1/api/x", ids={999: "t"})
        self.assertEqual((ok, fail), (0, 0))
        self.assertIn("无交集", health[0][-1])


if __name__ == "__main__":
    unittest.main()
