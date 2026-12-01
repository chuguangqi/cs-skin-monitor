"""--only 过滤传导回归测试。

背景：cmd_fetch 先按 --only 过滤 watchlist，随后 store.active_items(conn)
会从库里重读全部活跃标的——修复前过滤在这里被丢掉，导致 watch 高频
采集（30 分钟一轮）名义上盯 1 个标的、实际把全池 41 个都打一遍 BUFF，
429 率随之上升。本测试钉住：buff.collect 收到的必须是过滤后的子集。
"""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collector import config, run, store

ITEMS = [
    {"cn_name": "沙漠之鹰 | 科林斯遗产（崭新出厂）",
     "market_hash_name": "Desert Eagle | Corinthian (Factory New)",
     "category": "手枪", "buff_goods_id": "34402"},
    {"cn_name": "AK-47 | 红线",
     "market_hash_name": "AK-47 | Redline (Field-Tested)",
     "category": "步枪", "buff_goods_id": "33960"},
    {"cn_name": "千瓦武器箱",
     "market_hash_name": "Kilowatt Case",
     "category": "箱子", "buff_goods_id": "956398"},
]


class TestOnlyReachesCollectors(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._old = (config.DB_PATH, config.WATCHLIST_PATH)
        config.DB_PATH = self.tmp / "test.db"
        wl = self.tmp / "watchlist.json"
        wl.write_text(json.dumps({"items": ITEMS}, ensure_ascii=False),
                      encoding="utf-8")
        config.WATCHLIST_PATH = wl

        store.init_db()
        self.captured = []

        # 捕获 buff.collect 收到的 rows；其余采集器与后续分析替换为空操作
        self._patches = [
            mock.patch.object(
                run.buff, "collect",
                lambda rows, on_item, on_health: (len(rows), 0)),
            mock.patch.object(
                run, "analyze_and_report", lambda *a, **k: 0),
            mock.patch.object(
                run.notify, "send", lambda *a, **k: "dry-run"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        config.DB_PATH, config.WATCHLIST_PATH = self._old

    def _run(self, only):
        self.captured.clear()
        orig = run.buff.collect

        def spy(rows, on_item, on_health):
            self.captured.extend(rows)
            return len(rows), 0

        run.buff.collect = spy  # noqa: B010 — patch.object 已在上面登记清理
        try:
            args = types.SimpleNamespace(
                only=only, sources=["buff"], steam_limit=0, limit=None)
            run.cmd_fetch(args)
        finally:
            run.buff.collect = orig
        return self.captured

    def test_only_filters_buff_rows(self):
        rows = self._run("科林斯遗产")
        names = [r["market_hash_name"] for r in rows]
        self.assertEqual(names, ["Desert Eagle | Corinthian (Factory New)"])

    def test_without_only_collects_full_pool(self):
        rows = self._run(None)
        self.assertEqual(len(rows), len(ITEMS))

    def test_only_multi_names(self):
        rows = self._run("科林斯遗产,千瓦")
        names = sorted(r["market_hash_name"] for r in rows)
        self.assertEqual(names,
                         ["Desert Eagle | Corinthian (Factory New)",
                          "Kilowatt Case"])

    def test_only_no_match_exits(self):
        args = types.SimpleNamespace(
            only="不存在的饰品xyz", sources=["buff"],
            steam_limit=0, limit=None)
        self.assertEqual(run.cmd_fetch(args), 2)


if __name__ == "__main__":
    unittest.main()
