"""手动报价源的解析边界。

文件就是最新价（全量替换）；单边报价有效；坏条目跳过不拖垮整批；
文件缺失不是异常。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collector.sources import manual  # noqa: E402


class TestLoadQuotes(unittest.TestCase):
    def _write(self, data):
        tmp = Path(tempfile.mkdtemp()) / "mq.json"
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return tmp

    def test_full_quote(self):
        p = self._write({"AK-47 | Redline (Field-Tested)": {
            "sell_min": 12.34, "buy_max": 11.8,
            "sell_cnt": 500, "buy_cnt": 120,
            "ts": "2026-12-02T11:30:00+08:00"}})
        q = manual.load_quotes(p)
        self.assertEqual(q["AK-47 | Redline (Field-Tested)"]["sell_min"], 12.34)
        self.assertEqual(q["AK-47 | Redline (Field-Tested)"]["buy_max"], 11.8)
        self.assertEqual(q["AK-47 | Redline (Field-Tested)"]["sell_cnt"], 500)

    def test_single_side_quote(self):
        p = self._write({"X": {"sell_min": 5.0}})
        q = manual.load_quotes(p)
        self.assertEqual(q["X"]["sell_min"], 5.0)
        self.assertIsNone(q["X"]["buy_max"])

    def test_default_ts(self):
        p = self._write({"X": {"sell_min": 5.0}})
        q = manual.load_quotes(p)
        self.assertIn("T", q["X"]["ts"])      # 缺 ts 用当前时间

    def test_bad_entries_skipped(self):
        p = self._write({
            "good": {"sell_min": 5.0},
            "zero": {"sell_min": 0, "buy_max": 0},
            "negative": {"sell_min": -1},
            "junk": "not-a-dict",
            "nan": {"sell_min": "abc"},
        })
        q = manual.load_quotes(p)
        self.assertEqual(list(q), ["good"])

    def test_missing_file_not_error(self):
        self.assertEqual(manual.load_quotes(Path(tempfile.mkdtemp()) / "none.json"), {})


class TestCollect(unittest.TestCase):
    def test_collect_matches_by_name(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "mq.json").write_text(json.dumps({
            "AK-47 | Redline (Field-Tested)": {"sell_min": 9.9, "buy_max": 9.0}}),
            encoding="utf-8")
        items = [{"market_hash_name": "AK-47 | Redline (Field-Tested)"},
                 {"market_hash_name": "M4A4 | Howl (Factory New)"}]
        health = []
        got = []
        manual.collect(items,
                       lambda it, p: got.append((it["market_hash_name"], p)),
                       lambda src, ok, fail, code, ms, msg: health.append((src, ok, fail)),
                       path=tmp / "mq.json")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1]["sell_min"], 9.9)
        self.assertEqual(got[0][1]["_src"], "manual")
        self.assertEqual(health[0][0], "manual")

    def test_collect_empty_file(self):
        tmp = Path(tempfile.mkdtemp())
        health = []
        manual.collect([{"market_hash_name": "X"}], lambda *_: None,
                       lambda *a: health.append(a))
        self.assertEqual(health[0][5], "manual_quotes.json 不存在或为空")


if __name__ == "__main__":
    unittest.main()
