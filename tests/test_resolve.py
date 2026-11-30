"""离线验证 BUFF ID 解析：匹配、歧义、未找到、Cookie 失效四条路径。"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import resolve_buff_ids as rbi  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "watchlist.json"
        shutil.copy(ROOT / "watchlist.json", self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp.parent, ignore_errors=True)

    def test_norm_and_score(self):
        item = {"market_hash_name": "★ Karambit | Doppler (Factory New)"}
        self.assertEqual(rbi.norm("★  Karambit ｜ Doppler （Factory New）"),
                         "karambit | doppler (factory new)")
        self.assertEqual(rbi.score(item, {
            "market_hash_name": "Karambit | Doppler (Factory New)"}), 1.0)
        self.assertEqual(rbi.score(item, {
            "market_hash_name": "★ Karambit | Doppler (Minimal Wear)"}), 0.0)

    def test_fill_ambiguous_and_missing(self):
        rc = rbi.main(["--watchlist", str(self.tmp),
                       "--fixture", str(FIXTURES / "buff_ok.json")])
        data = json.loads(self.tmp.read_text(encoding="utf-8"))
        by_name = {i["market_hash_name"]: i for i in data["items"]}

        # 唯一匹配 → 写入
        self.assertEqual(by_name["AK-47 | Redline (Field-Tested)"]["buff_goods_id"], "35153")
        self.assertEqual(by_name["AWP | Dragon Lore (Factory New)"]["buff_goods_id"], "48901")
        # 同标准名多商品 → 判歧义，不写入（宁可空着也不写错）
        self.assertIsNone(by_name["★ Karambit | Doppler (Factory New)"]["buff_goods_id"])
        # 夹具里没有 → 保持为空
        self.assertIsNone(by_name["AK-47 | Asiimov (Field-Tested)"]["buff_goods_id"])
        # 存在未完成项时返回非 0，便于当"未完成"信号
        self.assertEqual(rc, 1)

    def test_dry_run_does_not_write(self):
        before = self.tmp.read_text(encoding="utf-8")
        rc = rbi.main(["--watchlist", str(self.tmp), "--dry-run",
                       "--fixture", str(FIXTURES / "buff_ok.json")])
        self.assertEqual(self.tmp.read_text(encoding="utf-8"), before)
        self.assertEqual(rc, 1)

    def test_login_required_aborts_cleanly(self):
        before = self.tmp.read_text(encoding="utf-8")
        rc = rbi.main(["--watchlist", str(self.tmp),
                       "--fixture", str(FIXTURES / "buff_login_required.json")])
        self.assertEqual(rc, 3)                      # 明确的退出码，不是崩栈
        self.assertEqual(self.tmp.read_text(encoding="utf-8"), before)

    def test_missing_watchlist_is_friendly(self):
        """路径写错要给人话，不能甩异常栈。"""
        rc = rbi.main(["--watchlist", str(self.tmp.parent / "nope.json")])
        self.assertEqual(rc, 2)

    def test_roundtrip_format(self):
        """写回后文件仍是合法 JSON，且一个标的占一行。"""
        rbi.main(["--watchlist", str(self.tmp),
                  "--fixture", str(FIXTURES / "buff_ok.json")])
        text = self.tmp.read_text(encoding="utf-8")
        json.loads(text)
        item_lines = [ln for ln in text.splitlines() if ln.strip().startswith('{"cn_name"')]
        self.assertEqual(len(item_lines), 24)


if __name__ == "__main__":
    unittest.main(verbosity=2)
