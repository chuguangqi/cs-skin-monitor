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
        wl = json.loads((ROOT / "watchlist.json").read_text(encoding="utf-8"))
        # 真实 watchlist 的 buff_goods_id 已于 2026-11-30 全量回填，而本类
        # 测的是「解析空 id」的行为（写入/跳过/歧义/未完成信号）——拷贝后
        # 统一清零恢复待解析状态，否则测试结果取决于宿主机是否回填过
        # （2026-12-01 实测：回填后 5 个用例误绿/误红）。
        for it in wl.get("items", []):
            if isinstance(it, dict) and "buff_goods_id" in it:
                it["buff_goods_id"] = 0
        self.tmp.write_text(json.dumps(wl, ensure_ascii=False, indent=2),
                            encoding="utf-8")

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
        # 分节注释行没有 market_hash_name，建索引时要跳过
        by_name = {i["market_hash_name"]: i for i in data["items"]
                   if (i.get("market_hash_name") or "").strip()}

        # 唯一匹配 → 写入
        self.assertEqual(by_name["AK-47 | Redline (Field-Tested)"]["buff_goods_id"], "35153")
        self.assertEqual(by_name["AWP | Dragon Lore (Factory New)"]["buff_goods_id"], "48901")
        # 同标准名多商品 → 判歧义，不写入（宁可空着也不写错；0=setUp 清零的待解析态）
        self.assertEqual(by_name["★ Karambit | Doppler (Factory New)"]["buff_goods_id"], 0)
        # 夹具里没有 → 保持待解析态
        self.assertEqual(by_name["AK-47 | Asiimov (Field-Tested)"]["buff_goods_id"], 0)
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
        before = json.loads(self.tmp.read_text(encoding="utf-8"))
        rbi.main(["--watchlist", str(self.tmp),
                  "--fixture", str(FIXTURES / "buff_ok.json")])
        text = self.tmp.read_text(encoding="utf-8")
        json.loads(text)
        item_lines = [ln for ln in text.splitlines()
                      if ln.strip().startswith('{"')]
        # 行数跟文件里的条目数对齐，而不是写死一个数字——
        # 写死的话每次扩池都要改这个用例，改的人会顺手把断言调成「现在多少就多少」，
        # 它就从守卫退化成复述。
        self.assertEqual(len(item_lines), len(before["items"]))

    def test_comment_row_survives_and_does_not_abort(self):
        """注释行要跳过解析、写回时原样保留，不能中断整批也不能被删掉。"""
        data = json.loads(self.tmp.read_text(encoding="utf-8"))
        data["items"].insert(0, {"_comment": "分节说明"})
        self.tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        rc = rbi.main(["--watchlist", str(self.tmp),
                       "--fixture", str(FIXTURES / "buff_ok.json")])
        self.assertEqual(rc, 1)                       # 与不含注释行时一致
        after = json.loads(self.tmp.read_text(encoding="utf-8"))
        self.assertEqual(after["items"][0], {"_comment": "分节说明"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
