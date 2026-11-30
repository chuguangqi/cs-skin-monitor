"""BUFF 响应解析：两种结构都要认，否则「Cookie 配好了却 ok=0」。

2026-11 实测：goods/info 的 goods_infos 变成空 dict，价格直接铺在 data 顶层。
旧代码只认 goods_infos，导致每个标的都被判「无有效价格」——
这个坏法最难查，因为 HTTP 200、code OK、日志只说「无有效价格」。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from collector.sources import buff  # noqa: E402

# 真实响应裁剪后的形状（2026-11，游客态，★ M9 Bayonet | Boreal Forest (Well-Worn)）
NEW_SHAPE = {
    "code": "OK",
    "data": {
        "id": 43071,
        "market_hash_name": "★ M9 Bayonet | Boreal Forest (Well-Worn)",
        "sell_min_price": "1400",
        "buy_max_price": "1250",
        "sell_num": 15,
        "buy_num": 4,
        "goods_infos": {},
    },
}

OLD_SHAPE = {
    "code": "OK",
    "data": {
        "goods_infos": {
            "43071": {
                "sell_min_price": "1400",
                "buy_max_price": "1250",
                "sell_num": "15",
                "buy_num": "4",
            }
        }
    },
}


class FakeResp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    def __init__(self, resp):
        self.resp, self.calls = resp, []
        self.headers = {}

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return self.resp


class TestPickInfo(unittest.TestCase):
    def test_new_shape_uses_top_level(self):
        info = buff._pick_info(NEW_SHAPE["data"], "43071")
        self.assertEqual(info["sell_min_price"], "1400")

    def test_old_shape_uses_goods_infos(self):
        info = buff._pick_info(OLD_SHAPE["data"], "43071")
        self.assertEqual(info["sell_min_price"], "1400")

    def test_goods_infos_without_price_falls_back(self):
        """goods_infos 有内容但没有价 → 回退顶层，不能返回空。"""
        data = {"goods_infos": {"1": {"name": "x"}}, "sell_min_price": "9"}
        self.assertEqual(buff._pick_info(data, "1")["sell_min_price"], "9")

    def test_goods_infos_keyed_by_other_id(self):
        data = {"goods_infos": {"999": {"sell_min_price": "5"}}}
        self.assertEqual(buff._pick_info(data, "43071")["sell_min_price"], "5")

    def test_empty(self):
        self.assertEqual(buff._pick_info({}, "1"), {})
        self.assertEqual(buff._pick_info(None, "1"), {})


class TestFetchOne(unittest.TestCase):
    def test_new_shape_parsed(self):
        out = buff.fetch_one(FakeSession(FakeResp(NEW_SHAPE)), "43071")
        self.assertEqual(out["sell_min"], 1400.0)
        self.assertEqual(out["buy_max"], 1250.0)
        self.assertEqual(out["sell_cnt"], 15)
        self.assertEqual(out["buy_cnt"], 4)

    def test_old_shape_parsed(self):
        out = buff.fetch_one(FakeSession(FakeResp(OLD_SHAPE)), "43071")
        self.assertEqual(out["sell_min"], 1400.0)

    def test_login_required(self):
        s = FakeSession(FakeResp({"code": "Login Required"}))
        with self.assertRaises(buff.BuffError) as cm:
            buff.fetch_one(s, "1")
        self.assertIn("Login Required", str(cm.exception))

    def test_invalid_argument_code(self):
        s = FakeSession(FakeResp({"code": "Invalid Argument"}))
        with self.assertRaises(buff.BuffError) as cm:
            buff.fetch_one(s, "999999999")
        self.assertIn("Invalid Argument", str(cm.exception))

    def test_http_error(self):
        with self.assertRaises(buff.BuffError):
            buff.fetch_one(FakeSession(FakeResp({}, status=502)), "1")

    def test_non_json(self):
        s = FakeSession(FakeResp(ValueError("not json")))
        with self.assertRaises(buff.BuffError) as cm:
            buff.fetch_one(s, "1")
        self.assertIn("非 JSON", str(cm.exception))

    def test_empty_data_is_an_error_not_none_price(self):
        """data 为空要报「没有商品数据」，不能返回 sell_min=None 混进采集。"""
        s = FakeSession(FakeResp({"code": "OK", "data": {}}))
        with self.assertRaises(buff.BuffError):
            buff.fetch_one(s, "1")


class TestNoCookieDependency(unittest.TestCase):
    """Cookie 是可选的：没有它也必须能采集（info 游客可读）。"""

    def test_fetch_without_cookie_succeeds(self):
        from collector import config
        saved = config.BUFF_COOKIE
        config.BUFF_COOKIE = ""
        try:
            out = buff.fetch_one(FakeSession(FakeResp(NEW_SHAPE)), "43071")
            self.assertEqual(out["sell_min"], 1400.0)
        finally:
            config.BUFF_COOKIE = saved

    def test_cookie_header_omitted_when_absent(self):
        from collector import config
        saved = config.BUFF_COOKIE
        config.BUFF_COOKIE = ""
        try:
            s = FakeSession(FakeResp(NEW_SHAPE))
            buff.fetch_one(s, "43071")
            headers = s.calls[0][1]["headers"]
            self.assertNotIn("Cookie", headers)
        finally:
            config.BUFF_COOKIE = saved

    def test_cookie_header_sent_when_present(self):
        from collector import config
        saved = config.BUFF_COOKIE
        config.BUFF_COOKIE = "session=ABC"
        try:
            s = FakeSession(FakeResp(NEW_SHAPE))
            buff.fetch_one(s, "43071")
            self.assertEqual(s.calls[0][1]["headers"]["Cookie"], "session=ABC")
        finally:
            config.BUFF_COOKIE = saved


if __name__ == "__main__":
    unittest.main()
