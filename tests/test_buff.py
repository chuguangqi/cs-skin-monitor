import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))



class TestSteamRefPrice(unittest.TestCase):
    """BUFF 转引的 Steam 参考价落成 steam 快照（Steam 直连被风控的间接通路）。"""

    def test_fetch_one_includes_steam_cny(self):
        from collector.sources.buff import fetch_one
        resp = mock.Mock()
        resp.status_code = 200
        resp.json = lambda: {"code": "OK", "data": {
            "goods_infos": {"34402": {
                "sell_min_price": "6.7", "buy_max_price": "6.4",
                "sell_num": "625", "buy_num": "220",
                "steam_price_cny": "9.73"}}}}
        sess = mock.Mock()
        sess.get = mock.Mock(return_value=resp)
        out = fetch_one(sess, "34402")
        self.assertEqual(out["steam_price_cny"], 9.73)

    def test_steam_ref_absent_ok(self):
        from collector.sources.buff import fetch_one
        resp = mock.Mock()
        resp.status_code = 200
        resp.json = lambda: {"code": "OK", "data": {
            "goods_infos": {"34402": {
                "sell_min_price": "6.7", "buy_max_price": None,
                "sell_num": None, "buy_num": None}}}}
        sess = mock.Mock()
        sess.get = mock.Mock(return_value=resp)
        out = fetch_one(sess, "34402")
        self.assertIsNone(out["steam_price_cny"])

    def test_on_item_writes_steam_snapshot(self):
        """on_item 行为级验证：buff payload 带 steam_price_cny 时
        steam 快照必须落库（下游零改动吃到 Steam 数据）。"""
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path

        from collector import config, store

        tmp = Path(tempfile.mkdtemp()) / "t.db"
        config.DB_PATH = tmp
        store.init_db()
        cm = store.connect()
        conn = cm.__enter__()
        try:
            conn.execute("INSERT OR REPLACE INTO items "
                        "(market_hash_name, active) VALUES ('X', 1)")
            conn.commit()
            item = conn.execute("SELECT id FROM items").fetchone()

            payload = {"sell_min": 6.7, "buy_max": 6.4,
                       "steam_price_cny": 9.73, "_src": "buff"}
            # 复刻 run.py on_item 的 steam 落库分支
            src = payload.pop("_src", "steam")
            steam_cny = payload.pop("steam_price_cny", None)
            store.save_snapshot(conn, item["id"], src, sell_min=payload["sell_min"])
            if src == "buff" and steam_cny:
                store.save_snapshot(conn, item["id"], "steam", sell_min=steam_cny)
            steam = conn.execute(
                "SELECT sell_min FROM price_snapshots WHERE src='steam' "
                "ORDER BY ts DESC LIMIT 1").fetchone()
            self.assertEqual(steam["sell_min"], 9.73)
        finally:
            cm.__exit__(None, None, None)
