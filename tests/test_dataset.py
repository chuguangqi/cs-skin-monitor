"""数据地基单测。

要钉死的是「这张面板能不能被信任」，不是「它长什么样」：

1. **无前视**：加未来数据不改变历史特征。用逐字段比对证明，不看代码像不像。
2. **摩擦口径**：往返摩擦必须等于「买卖价差 + 双边手续费」。少算这一项，
   1.5% 费率下会把 6 个点的成本当成 0，所有"预测上涨"的结论都会失真。
3. **Steam 基准**：必须用扣费后的净额反解，不能拿两个挂单价直接相除。
4. **波动率按日重采样**：2 小时一条的源和日频源必须算出同一个数，否则
   跨标的比较是在比采样频率。
5. **质量闸门真的会报警**：空档、交叉盘口、锚点重叠、泄漏，逐项造出来必须被检出。
"""
import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from collector import config, dataset, fees, store

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def _row(ts, sell, buy=None, cnt=None):
    return {"ts": ts, "sell_min": sell, "buy_max": buy, "sell_cnt": cnt,
            "buy_cnt": None, "volume": None}


def _days(n, sell=100.0, buy=95.0, step=0.0):
    return [_row((BASE + timedelta(days=i)).isoformat(), sell + i * step, buy) for i in range(n)]


class _DbCase(unittest.TestCase):
    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "d.db"
        store.init_db()
        with store.connect() as conn:
            store.upsert_items(conn, [{"market_hash_name": "T | A (Factory New)",
                                       "cn_name": "A"}])
            self.item = conn.execute("SELECT id FROM items").fetchone()["id"]

    def tearDown(self):
        config.DB_PATH = self._old


class TestFeatures(_DbCase):

    def test_momentum_uses_point_at_window_not_first(self):
        """mom_7d 的参照点必须是 asof-7d 附近的那个点，不是序列第一个点。"""
        rows = _days(20, step=1.0)                     # 100 → 119
        asof = rows[-1]["ts"]
        f = dataset.features(rows, [], asof)
        # 最后一天 119，7 天前是 112
        self.assertAlmostEqual(f["mom_7d"], (119 / 112 - 1) * 100, places=4)
        self.assertAlmostEqual(f["mom_1d"], (119 / 118 - 1) * 100, places=4)

    def test_future_rows_cannot_change_features(self):
        """把未来行乘以 10，asof 时点的特征必须一字不变。"""
        rows = _days(30, step=0.5)
        asof = rows[19]["ts"]
        before = dataset.features(rows, [], asof)
        poisoned = rows[:20] + [
            {**r, "sell_min": r["sell_min"] * 10} for r in rows[20:]
        ]
        after = dataset.features(poisoned, [], asof)
        self.assertEqual(before, after)
        self.assertAlmostEqual(before["px"], 100 + 19 * 0.5, places=6)

    def test_flat_series_has_no_zscore(self):
        """价格恒定时 z 无定义，必须给 None，不能给 0 或除零崩掉。"""
        rows = _days(30, sell=100.0)
        f = dataset.features(rows, [], rows[-1]["ts"])
        self.assertIsNone(f["z_30d"])
        self.assertEqual(f["vol_14d"], 0.0)
        self.assertEqual(f["mom_1d"], 0.0)

    def test_friction_equals_spread_plus_fee(self):
        """ask 100 / bid 95，BUFF 1.5%：往返亏 6.43 个点 = 5 个点价差 + 1.43 个点手续费。

        这就是「价格要走多远才不亏」的门槛，必须比价差大，且差额正好是手续费。
        手续费按分位四舍五入（1.425 → 1.43），所以不能用不取整的 6.425 当期望值。
        """
        rows = _days(20, sell=100.0, buy=95.0)
        f = dataset.features(rows, [], rows[-1]["ts"], platform="buff")
        expect = (1 - fees.net_proceeds("buff", 95) / 100) * 100
        self.assertAlmostEqual(f["spread_pct"], 5.0, places=3)
        self.assertAlmostEqual(f["friction_pct"], expect, places=6)
        self.assertAlmostEqual(f["friction_pct"], 6.43, places=2)
        # 摩擦必须严格大于价差，差额 = 费率作用在买一价上：0.015 × 95 = 1.425 → 1.43
        self.assertAlmostEqual(f["friction_pct"] - f["spread_pct"],
                               fees.rule("buff").rate * 95, places=1)

    def test_steam_basis_uses_net_proceeds(self):
        """Buff 100 买、Steam 100 卖 → 扣 15% 后约 -13.03%，不是 0%。"""
        rows = _days(20, sell=100.0, buy=95.0)
        steam = _days(20, sell=100.0)
        f = dataset.features(rows, steam, rows[-1]["ts"], platform="buff")
        self.assertAlmostEqual(f["steam_basis_pct"],
                               (fees.steam_net_from_buyer(100) / 100 - 1) * 100, places=4)
        self.assertLess(f["steam_basis_pct"], -13.0)

    def test_vol_is_resampled_to_daily(self):
        """同一组日收盘，2 小时一条与每天一条必须算出同一个波动率。"""
        daily = [_row((BASE + timedelta(days=i)).isoformat(), 100 * (1.01 ** i), 95.0)
                 for i in range(20)]
        intraday = []
        for i in range(20):
            px = 100 * (1.01 ** i)
            for h in (0, 6, 12, 18):
                intraday.append(_row(
                    (BASE + timedelta(days=i, hours=h)).isoformat(), px, 95.0))
        asof = daily[-1]["ts"]
        a = dataset.features(daily, [], asof)
        b = dataset.features(intraday, [], asof)
        self.assertAlmostEqual(a["vol_14d"], b["vol_14d"], places=6)
        self.assertAlmostEqual(a["mom_7d"], b["mom_7d"], places=6)
        # 密度字段如实反映采样频率：日频 15 个点，2 小时频 57 个点
        # （day5 00:00 起的 14 天窗口，intraday 当日 06/12/18 点尚未发生，被排除）
        self.assertEqual(a["n_pts_14d"], 15)
        self.assertEqual(b["n_pts_14d"], 57)

    def test_no_data_before_asof_returns_none(self):
        rows = _days(5)
        self.assertIsNone(dataset.features(rows, [], (BASE - timedelta(days=1)).isoformat()))


class TestPanel(_DbCase):

    def _seed(self, n_days=20, n_items=1):
        with store.connect() as conn:
            if n_items > 1:
                store.upsert_items(conn, [
                    {"market_hash_name": f"T | B{i} (Factory New)"} for i in range(n_items - 1)
                ])
            for it in store.active_items(conn):
                for i in range(n_days):
                    ts = (BASE + timedelta(days=i)).isoformat()
                    store.save_snapshot(conn, it["id"], "buff", sell_min=100.0 + i,
                                        buy_max=95.0 + i, sell_cnt=100, ts=ts)

    def test_panel_is_one_row_per_item_per_ts(self):
        self._seed(n_days=10, n_items=3)
        with store.connect() as conn:
            rows = dataset.panel(conn, "buff", "buff")
        self.assertEqual(len(rows), 30)
        self.assertEqual({r["item_id"] for r in rows}, {1, 2, 3})

    def test_labels_attach_only_on_exact_asof(self):
        self._seed(n_days=20)
        with store.connect() as conn:
            rows = dataset.panel(conn, "buff", "buff")
            conn.execute(
                "INSERT INTO labels (item_id, asof_ts, horizon_days, entry_price,"
                " exit_price, ret_net, ret_excess) VALUES (?,?,?,?,?,?,?)",
                (self.item, rows[5]["asof_ts"], 14, 105.0, 110.0, 0.05, 0.02))
            lab = store.labels(conn, 14)
        n = dataset.attach_labels(rows, lab, 14)
        self.assertEqual(n, 1)
        hit = [r for r in rows if r["ret_net"] is not None]
        self.assertEqual(len(hit), 1)
        self.assertAlmostEqual(hit[0]["excess_bps_day"], 0.02 * 10000 / 14, places=3)
        self.assertEqual(hit[0]["entry_price"], 105.0)

    def test_csv_header_matches_declared_columns(self):
        self._seed(n_days=5)
        with store.connect() as conn:
            rows = dataset.panel(conn, "buff", "buff")
        p = dataset.write_csv(rows, Path(self._tmp) / "panel.csv")
        with p.open(encoding="utf-8") as fh:
            header = next(csv.reader(fh))
        self.assertEqual(tuple(header), dataset.PANEL_COLUMNS)
        with p.open(encoding="utf-8") as fh:
            self.assertEqual(len(list(csv.reader(fh))) - 1, len(rows))


class TestQualityGate(_DbCase):

    def test_gap_is_detected(self):
        with store.connect() as conn:
            for i in list(range(8)) + list(range(11, 20)):      # 断了 3 天
                ts = (BASE + timedelta(days=i)).isoformat()
                store.save_snapshot(conn, self.item, "buff", sell_min=100.0, buy_max=95.0,
                                    ts=ts)
        with store.connect() as conn:
            prof = dataset.src_profile(conn, "buff")
        self.assertEqual(prof["gap_count"], 1)
        self.assertGreater(prof["gaps"][0]["gap_h"], 36)

    def test_crossed_book_is_detected(self):
        with store.connect() as conn:
            store.save_snapshot(conn, self.item, "buff", sell_min=100.0, buy_max=101.0,
                                ts=BASE.isoformat())
            prof = dataset.src_profile(conn, "buff")
        self.assertEqual(prof["crossed_book"], 1)

    def test_overlapping_anchors_are_fatal(self):
        with store.connect() as conn:
            for i in (0, 3, 6):
                conn.execute(
                    "INSERT INTO labels (item_id, asof_ts, horizon_days, entry_price,"
                    " exit_price, ret_net, ret_excess) VALUES (?,?,?,?,?,?,?)",
                    (self.item, (BASE + timedelta(days=i)).isoformat(), 14,
                     100.0, 100.0, 0.0, 0.0))
            qual = dataset.quality(conn, [], "buff", 14, "buff")
        self.assertFalse(qual["ok"])
        self.assertIn("锚点不重叠", qual["fatal"])

    def test_leaky_implementation_is_caught(self):
        """把 features 换成「无视 asof、直接取最后一行」的版本，自检必须报错。"""
        with store.connect() as conn:
            for i in range(20):
                ts = (BASE + timedelta(days=i)).isoformat()
                store.save_snapshot(conn, self.item, "buff", sell_min=100.0 + i,
                                    buy_max=95.0 + i, ts=ts)

        def leaky(rows, steam_rows, asof, platform="buff"):
            return {"px": float(rows[-1]["sell_min"])}

        with store.connect() as conn:
            with mock.patch.object(dataset, "features", leaky):
                audit = dataset.no_lookahead_audit(conn, "buff", "buff",
                                                   sample_every=1)
        self.assertGreater(audit["mismatch_count"], 0)
        self.assertIn("px", audit["mismatches"][0]["fields"])

    def test_label_from_other_source_is_caught(self):
        """标签进场价与面板卖一价不一致 → 说明两边不是同一个源，必须报错。"""
        same = [{"item_id": 1, "asof_ts": "t", "px": 100.0, "entry_price": 100.0}]
        other = [{"item_id": 1, "asof_ts": "t", "px": 100.0, "entry_price": 130.0}]
        self.assertEqual(dataset.label_consistency(same)["bad_count"], 0)
        self.assertEqual(dataset.label_consistency(other)["bad_count"], 1)
        # 差 0.5% 属于取整误差，不算错位
        near = [{"item_id": 1, "asof_ts": "t", "px": 100.0, "entry_price": 100.5}]
        self.assertEqual(dataset.label_consistency(near)["bad_count"], 0)

    def test_clean_data_passes_audit(self):
        with store.connect() as conn:
            for i in range(25):
                ts = (BASE + timedelta(days=i)).isoformat()
                store.save_snapshot(conn, self.item, "buff", sell_min=100.0 + i,
                                    buy_max=95.0 + i, sell_cnt=50, ts=ts)
            audit = dataset.no_lookahead_audit(conn, "buff", "buff", sample_every=1)
        self.assertGreater(audit["checked"], 0)
        self.assertEqual(audit["mismatch_count"], 0)


if __name__ == "__main__":
    unittest.main()
