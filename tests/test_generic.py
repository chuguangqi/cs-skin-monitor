"""通用采集器单测：字段路径解析与归一化。

这块的风险不在"能不能取到值"，而在"取错值时会不会静默接受"。
一个走错的路径取回 None 是安全的（会被判为无价格）；
但如果把成交量当成价格取回来，就会污染整条价格序列，而且看起来一切正常。
所以下面专门测：路径不存在、类型不符、脏字符串、字段白名单。
"""
import json
import unittest
from pathlib import Path

from collector.sources import generic

FIX = Path(__file__).parent / "fixtures"


class TestPick(unittest.TestCase):

    SAMPLE = {
        "data": {
            "items": [
                {"sell": {"price": 123.45}, "cnt": 7},
                {"sell": {"price": 99.0}, "cnt": 3},
            ],
            "total": 2,
        },
        "code": "OK",
    }

    def test_simple_path(self):
        self.assertEqual(generic.pick(self.SAMPLE, "code"), "OK")
        self.assertEqual(generic.pick(self.SAMPLE, "data.total"), 2)

    def test_array_index(self):
        self.assertEqual(generic.pick(self.SAMPLE, "data.items.0.cnt"), 7)
        self.assertEqual(generic.pick(self.SAMPLE, "data.items.1.sell.price"), 99.0)

    def test_missing_returns_none(self):
        for p in ("nope", "data.nope", "data.items.5.cnt", "data.items.x.cnt",
                  "data.total.deeper", "data.items.0.none"):
            with self.subTest(path=p):
                self.assertIsNone(generic.pick(self.SAMPLE, p))

    def test_empty_path_returns_root(self):
        self.assertIs(generic.pick(self.SAMPLE, ""), self.SAMPLE)
        self.assertIsNone(generic.pick(None, ""))

    def test_non_container_leaf(self):
        # code 是字符串，再往下取必为 None，不能抛错
        self.assertIsNone(generic.pick(self.SAMPLE, "code.0.x"))


class TestNormalize(unittest.TestCase):

    def test_basic_mapping(self):
        raw = {"d": {"p": "1,234.50", "b": 1200, "sc": "88", "bc": 12.9}}
        out = generic.normalize(raw, {
            "sell_min": "d.p", "buy_max": "d.b",
            "sell_cnt": "d.sc", "buy_cnt": "d.bc",
        })
        self.assertEqual(out["sell_min"], 1234.5)
        self.assertEqual(out["buy_max"], 1200.0)
        self.assertEqual(out["sell_cnt"], 88)
        self.assertEqual(out["buy_cnt"], 12)          # 12.9 → int → 12

    def test_dirty_strings(self):
        for raw_v, want in [("¥1,234.56", 1234.56), ("￥88", 88.0),
                            ("--", None), ("", None), ("null", None),
                            (None, None), ("abc", None)]:
            with self.subTest(v=raw_v):
                out = generic.normalize({"x": raw_v}, {"sell_min": "x"})
                self.assertEqual(out.get("sell_min"), want)

    def test_whitelist_blocks_unknown_fields(self):
        """未声明的字段名一律丢弃，防止脏字段写进库。"""
        out = generic.normalize({"a": 1, "b": 2}, {"price_typo": "a", "sell_min": "b"})
        self.assertEqual(set(out), {"sell_min"})

    def test_missing_path_omitted(self):
        """取不到就不写这个键，而不是写 None —— 让下游能区分"没有"和"是 0"。"""
        out = generic.normalize({"a": 1}, {"sell_min": "nothere", "buy_max": "a"})
        self.assertNotIn("sell_min", out)
        self.assertEqual(out["buy_max"], 1.0)

    def test_empty_mapping(self):
        self.assertEqual(generic.normalize({"a": 1}, {}), {})
        self.assertEqual(generic.normalize({"a": 1}, None), {})


class TestRender(unittest.TestCase):

    def test_placeholders(self):
        url = generic._render("https://x/{market_hash_name}?gid={buff_goods_id}",
                              {"market_hash_name": "AK-47 | Redline (FT)",
                               "buff_goods_id": "35153"})
        self.assertIn("AK-47 | Redline (FT)", url)
        self.assertIn("35153", url)

    def test_unknown_placeholder_raises(self):
        with self.assertRaises(generic.GenericError):
            generic._render("https://x/{nope}", {})


class TestLoadPlatforms(unittest.TestCase):

    def test_load_repo_config(self):
        rows = generic.load_platforms()
        self.assertGreaterEqual(len(rows), 3)
        keys = {r["key"] for r in rows}
        self.assertTrue({"c5", "igxe", "uu"} <= keys)
        for r in rows:
            self.assertIn("enabled", r)
            self.assertIn("map", r)
            self.assertIsInstance(r["interval"], float)

    def test_all_disabled_by_default(self):
        """默认必须是关闭的：填了猜的 url 又默认开启，会静默抓到错误数据。"""
        for r in generic.load_platforms():
            if not r["url"]:
                self.assertFalse(r["enabled"], f"{r['key']} 无 url 却默认开启")

    def test_missing_file_returns_empty(self):
        self.assertEqual(generic.load_platforms(Path("/tmp/nope-platforms.json")), [])

    def test_fixture_config(self):
        rows = generic.load_platforms(FIX / "platforms_demo.json")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], "demo")
        self.assertTrue(rows[0]["enabled"])

    def test_collect_skips_without_url(self):
        """无 url 的平台要明确跳过并记健康度，不能静默返回 0。"""
        health = []
        ok, fail = generic.collect(
            {"key": "x", "url": "", "map": {"sell_min": "a"}, "interval": 0},
            [{"market_hash_name": "A"}],
            lambda i, p: None,
            lambda *a: health.append(a),
        )
        self.assertEqual((ok, fail), (0, 0))
        self.assertEqual(len(health), 1)
        self.assertIn("url", health[0][-1])

    def test_collect_skips_without_map(self):
        health = []
        ok, fail = generic.collect(
            {"key": "x", "url": "https://x/{market_hash_name}", "map": {}, "interval": 0},
            [{"market_hash_name": "A"}],
            lambda i, p: None,
            lambda *a: health.append(a),
        )
        self.assertEqual((ok, fail), (0, 0))
        self.assertIn("map", health[0][-1])

    def test_budget_stops_long_run(self):
        """慢接口（如悠悠 300s/次）必须到预算就停，不能拖到 Actions 超时被杀。"""
        health = []
        items = [{"market_hash_name": f"X{i}"} for i in range(8)]
        ok, fail = generic.collect(
            {"key": "slow", "url": "http://127.0.0.1:9/{market_hash_name}",
             "map": {"sell_min": "a"}, "interval": 0.35, "max_seconds": 0.4},
            items,
            lambda i, p: None,
            lambda *a: health.append(a),
        )
        msg = health[0][-1]
        self.assertIn("未采", msg, f"应报告中止，实际: {msg}")
        self.assertEqual(ok, 0)
        # 未采的标的要计入 fail，否则健康度看起来像"只失败了 1 个"
        self.assertGreater(fail, 1)


class TestFixtureEndToEnd(unittest.TestCase):
    """用本地夹具验证 normalize 在真实形态的响应上也能正确取值。"""

    def test_realistic_payload(self):
        raw = json.loads((FIX / "c5_like.json").read_text(encoding="utf-8"))
        cfg = generic.load_platforms(FIX / "platforms_demo.json")[0]
        payload = generic.normalize(raw, cfg["map"])
        self.assertEqual(payload["sell_min"], 1234.5)
        self.assertEqual(payload["sell_cnt"], 87)
        self.assertNotIn("buy_max", payload)      # 夹具里该字段为 "--"


class TestSqliteRowCompat(unittest.TestCase):
    """回归用例：真实入口传给采集器的是 sqlite3.Row，它不支持 .get()。

    这条曾被漏掉——单测都传 dict，一跑真实 --fetch 就 AttributeError。
    所以这里用真的 Row 对象走一遍失败路径。
    """

    def setUp(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        self.conn = sqlite3.connect(Path(tempfile.mkdtemp()) / "r.db")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE t (market_hash_name TEXT, buff_goods_id TEXT, cn_name TEXT)")
        self.conn.execute(
            "INSERT INTO t VALUES ('AK-47 | Redline (Field-Tested)', NULL, '红线')")
        self.conn.commit()
        self.row = self.conn.execute("SELECT * FROM t").fetchone()

    def test_field_reader(self):
        self.assertEqual(generic._field(self.row, "cn_name"), "红线")
        self.assertIsNone(generic._field(self.row, "buff_goods_id"))   # NULL → default
        self.assertEqual(generic._field(self.row, "nope", "d"), "d")
        # dict 也要能走同一个入口
        self.assertEqual(generic._field({"a": 1}, "a"), 1)
        self.assertEqual(generic._field({"a": None}, "a", 5), 5)

    def test_collect_handles_row(self):
        health = []
        ok, fail = generic.collect(
            {"key": "x", "url": "http://127.0.0.1:9/{market_hash_name}",
             "map": {"sell_min": "a"}, "interval": 0, "max_seconds": 20},
            [self.row],
            lambda i, p: None,
            lambda *a: health.append(a),
        )
        self.assertEqual(ok, 0)
        self.assertEqual(fail, 1)
        # 名字必须被读出来放进消息里，否则说明 Row 取值路径没走通
        self.assertIn("Redline", health[0][-1])

    def test_render_with_row(self):
        url = generic._render("http://x/{market_hash_name}?g={buff_goods_id}", self.row)
        self.assertIn("Redline", url)
        self.assertIn("g=", url)


if __name__ == "__main__":
    unittest.main()
