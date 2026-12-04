"""radar 模块单测：涨幅雷达的筛选、排序、闸门与消息文案。

钉住的纪律：
1. scan 门槛：p_up5 / med_net / 区间宽 / 价格带全部生效
2. p_up5 封顶（§3.2 短期补丁）：超 RADAR_P_CAP 的按上限计分
3. limit_price：现价下方 0.4σ√7，不低于区间下界
4. push 闸门顺序（坑 #22）：今天推过 → 冷却 → 到点 → 才算
5. message 必须带「这不是会涨的名单」警告条
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, store
from collector.intel import radar


def _row(name="A", ask=100.0, sigma=3.0, p_up5=0.20, p_drop5=0.10,
         med_net=0.02, span=20.0, mom=0.05):
    return {"name": name, "ask": ask, "sigma_pct": sigma,
            "p_up5": p_up5, "p_drop5": p_drop5, "med_net": med_net,
            "span_pct": span, "band": [ask * 0.9, ask, ask * 1.1], "mom": mom}


class TestRankScore(unittest.TestCase):

    def test_cap_applied(self):
        """p_up5 超 RADAR_P_CAP 按上限计分——最高档校准崩了，不能偏向噪声标的。"""
        r = _row(p_up5=0.99)
        self.assertEqual(radar.rank_score(r),
                         round((config.RADAR_P_CAP / 100.0 - 0.10) * 100, 1))

    def test_normal(self):
        r = _row(p_up5=0.12, p_drop5=0.02)   # 低于封顶线
        self.assertEqual(radar.rank_score(r), 10.0)


class TestLimitPrice(unittest.TestCase):

    def test_below_ask(self):
        r = _row(ask=100.0, sigma=3.0)
        lp = radar.limit_price(r, 7)
        self.assertAlmostEqual(lp, 100 * (1 - 0.4 * 3.0 * 7 ** 0.5 / 100), places=1)

    def test_floored_at_band(self):
        r = _row(ask=100.0, sigma=30.0, )   # σ 极大时 0.4σ√7 会跌破区间下界
        lp = radar.limit_price(r, 7)
        self.assertGreaterEqual(lp, r["band"][0])

    def test_missing_sigma(self):
        self.assertIsNone(radar.limit_price({"ask": 100.0, "sigma_pct": None}))


class TestScan(unittest.TestCase):

    def setUp(self):
        self.d = {"rows": [
            _row("达标", ask=100.0, p_up5=0.20),
            _row("概率不足", ask=100.0, p_up5=0.05),
            _row("中位为负", ask=100.0, p_up5=0.20, med_net=-0.01),
            _row("区间过宽", ask=100.0, p_up5=0.20, span=50.0),
            _row("价格越界", ask=0.5, p_up5=0.20),
        ], "coverage": {"n": 5}}

    def test_filters(self):
        s = radar.scan(self.d)
        self.assertEqual(s["mode"], radar.MODE_UP)
        self.assertEqual(s["eligible"], 1)
        self.assertEqual([r["name"] for r in s["rows"]], ["达标"])

    def test_relative_fallback(self):
        """绝对达标没有时给相对模式 3 只（§10 P4），且必须可区分。"""
        d = {"rows": [_row(f"s{i}", ask=100 + i, span=30 + i, p_up5=0.05)
                      for i in range(5)],
             "coverage": {"n": 5}}
        s = radar.scan(d)
        self.assertEqual(s["mode"], radar.MODE_RELATIVE)
        self.assertEqual(len(s["rows"]), 3)

    def test_none_mode(self):
        s = radar.scan({"rows": [], "coverage": {"n": 0}})
        self.assertEqual(s["mode"], radar.MODE_NONE)


class TestMessage(unittest.TestCase):

    def test_warning_present(self):
        s = {"mode": radar.MODE_UP, "rows": [_row()], "today": "2026-12-04"}
        title, body = radar.message(s)
        self.assertIn("不是会涨的名单", body)
        self.assertIn("成交是坏事", body)
        self.assertIn("64.5%", body)          # 方向证伪证据要写出来
        self.assertIn("¥", body)

    def test_relative_warning(self):
        s = {"mode": radar.MODE_RELATIVE, "rows": [_row()], "today": "2026-12-04"}
        _, body = radar.message(s)
        self.assertIn("相对排序", body)


class _PushDb(unittest.TestCase):
    def setUp(self):
        self._old = config.DB_PATH
        config.DB_PATH = Path(tempfile.mkdtemp()) / "x.db"
        from collector import store
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def _push_env(self, hour=10, day_offset=0):
        """构造一个本地时区 hour 点整的 now，并清空 alert_log。"""
        from collector import store
        now = (datetime.now(timezone.utc).astimezone()
               + timedelta(days=day_offset)).replace(hour=hour, minute=0,
                                                     second=0, microsecond=0)
        with store.connect() as conn:
            conn.execute("DELETE FROM alert_log")
        return now

    def _seed_items(self):
        from collector import store
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "AK-47 | Redline", "cn_name": "AK-47 | 红线",
                 "category": "步枪"}])
            return [dict(r) for r in store.active_items(conn)]


class TestPushGates(_PushDb):
    """坑 #22：先判闸门再算全池。四个闸门各一条用例。"""

    def test_already_pushed_today(self):
        from collector import store
        now = self._push_env(hour=10)
        items = self._seed_items()
        with store.connect() as conn:
            store.save_alert(conn, kind="radar", rule="radar", level="notice",
                            channel="serverchan", ok=True, detail="", ts=now.isoformat())
            r = radar.push(conn, items, now=now)
        self.assertEqual(r["reason"], "今天已推过")

    def test_before_hour(self):
        now = self._push_env(hour=8)   # 未到 9 点
        items = self._seed_items()
        with store.connect() as conn:
            r = radar.push(conn, items, now=now)
        self.assertIn("未到", r["reason"])

    def test_cooldown(self):
        from collector import store
        now = self._push_env(hour=10)
        items = self._seed_items()
        with store.connect() as conn:
            # 30 小时前推过：不是今天（避开「今天已推过」闸门），但仍在 48h 冷却内
            store.save_alert(conn, kind="radar", rule="radar", level="notice",
                            channel="serverchan", ok=True, detail="",
                            ts=(now - timedelta(hours=30)).isoformat())
            r = radar.push(conn, items, now=now)
        self.assertEqual(r["reason"], "冷却中")

    def test_force_bypasses_gates(self):
        now = self._push_env(hour=8)   # 未到点也强制
        items = self._seed_items()
        with store.connect() as conn:
            r = radar.push(conn, items, now=now, force=True)
        self.assertNotEqual(r["reason"], "未到 9 点")


if __name__ == "__main__":
    unittest.main()
