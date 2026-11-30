"""长期可用性回归：这套免费方案会在哪里先断。

用户问的是「能不能长期用」，所以这里钉的不是功能好不好，而是**什么时候会停**。
四个会静默失效的点，全部用断言固定住：

1. BUFF Cookie 过期必须单独告警。它是标签源，挂了之后 Steam 还活着，
   总 ok 不为 0；旧逻辑只在「全部源挂掉」时才推消息，于是 Cookie 过期
   可以瞒好几周——而断掉期间的标签事后补不回来。
2. 库体积到线要提醒。GitHub 单文件 100 MB 拒收，届时采集照跑、push 全失败，
   表现是「看板停在几天前」，日志里只有一行 push 错误。
3. prune 必须先试算再删，试算数与实删数一致（否则删数据这件事不可信）。
4. 看板不许有加载类外链。一个 CDN 或字体服务挂掉，手机上就是白屏。
"""
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, run, store


class TestFaultSignals(unittest.TestCase):
    """采集健康度 → 该不该打扰用户。纯函数，不联网。"""

    def test_healthy_run_is_silent(self):
        out = run.fault_signals([("steam", 15, 0, ""), ("buff", 40, 0, "")])
        self.assertEqual(out, [])

    def test_all_down_emits_single_alert(self):
        out = run.fault_signals([("steam", 0, 15, "HTTP 429"),
                                 ("buff", 0, 40, "HTTP 500")])
        self.assertEqual(len(out), 1, "全挂时不该再追加单源告警")
        rule, level, msg = out[0]
        self.assertEqual((rule, level), ("source_down", "strong"))
        self.assertIn("55", msg)

    def test_cookie_expired_alerted_even_when_steam_alive(self):
        """本文件最重要的一条：Cookie 过期不能被「部分成功」掩盖。"""
        out = run.fault_signals([
            ("steam", 15, 0, ""),
            ("buff", 0, 40, "某某皮肤: Login Required：Cookie 失效或未配置"),
        ])
        rules = [r for r, _, _ in out]
        self.assertEqual(rules, ["buff_cookie"])
        self.assertIn("BUFF_COOKIE", out[0][2], "要告诉人具体去改哪个 Secret")
        self.assertEqual(out[0][1], "strong", "断供必须立刻发，不能进日报")

    def test_buff_down_without_login_error_is_distinguished(self):
        """Cookie 过期和接口抽风要分开说，否则每次都去换 Cookie，白折腾。"""
        out = run.fault_signals([("steam", 15, 0, ""),
                                 ("buff", 0, 40, "某某皮肤: HTTP 502")])
        self.assertEqual(out[0][0], "buff_down")
        self.assertNotIn("BUFF_COOKIE", out[0][2])

    def test_partial_failure_is_watch_not_strong(self):
        out = run.fault_signals([("steam", 15, 0, ""),
                                 ("buff", 10, 30, "某某皮肤: 无有效价格")])
        self.assertEqual(out[0][0], "buff_flaky")
        self.assertEqual(out[0][1], "watch", "半数失败进日报，不该半夜叫醒")

    def test_db_size_threshold(self):
        out = run.fault_signals([("buff", 40, 0, "")], db_mb=41, db_warn_mb=40)
        self.assertEqual(out[0][0], "db_size")
        self.assertEqual(out[0][1], "notice")
        self.assertIn("100 MB", out[0][2])
        # 到线以下、或不传体积，都不该报
        self.assertEqual(run.fault_signals([("buff", 40, 0, "")], db_mb=39,
                                           db_warn_mb=40), [])
        self.assertEqual(run.fault_signals([("buff", 40, 0, "")]), [])

    def test_db_alert_does_not_hide_source_faults(self):
        """体积告警和源故障是两件事，不能因为报了体积就不报 Cookie。"""
        out = run.fault_signals([("buff", 0, 40, "Login Required")],
                                db_mb=60, db_warn_mb=40)
        self.assertEqual({r for r, _, _ in out}, {"buff_cookie", "db_size"})


class TestPrune(unittest.TestCase):

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "p.db"
        store.init_db()
        with store.connect() as conn:
            old = (datetime.now(timezone.utc) - timedelta(days=500)).replace(
                microsecond=0).isoformat()
            new = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            # 主键是 (item_id, ts, src)，同一标的同一时刻只能有一行，
            # 所以用两个标的各一条旧行 + 一条新行
            conn.execute(
                """INSERT OR REPLACE INTO price_snapshots
                   (item_id, ts, src, sell_min) VALUES (1, ?, 'buff', 100)""",
                (old,))
            conn.execute(
                """INSERT OR REPLACE INTO price_snapshots
                   (item_id, ts, src, sell_min) VALUES (2, ?, 'buff', 200)""",
                (old,))
            conn.execute(
                """INSERT OR REPLACE INTO price_snapshots
                   (item_id, ts, src, sell_min) VALUES (1, ?, 'buff', 110)""",
                (new,))
            conn.execute("INSERT INTO source_health (ts, src, ok_cnt, fail_cnt)"
                         " VALUES (?, 'buff', 1, 0)", (old,))
        self.old_rows, self.total_rows = 2, 3

    def tearDown(self):
        config.DB_PATH = self._old

    def test_dry_run_counts_without_deleting(self):
        with store.connect() as conn:
            res = store.prune_snapshots(conn, 400, dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["rows"]["price_snapshots"], self.old_rows)
            self.assertEqual(res["rows"]["source_health"], 1)
            left = conn.execute("SELECT COUNT(*) FROM price_snapshots").fetchone()[0]
        self.assertEqual(left, self.total_rows, "试算不许动数据")

    def test_apply_deletes_exactly_what_was_counted(self):
        with store.connect() as conn:
            preview = store.prune_snapshots(conn, 400, dry_run=True)
            real = store.prune_snapshots(conn, 400, dry_run=False)
            left = conn.execute("SELECT COUNT(*) FROM price_snapshots").fetchone()[0]
        self.assertEqual(preview["rows"], real["rows"], "试算数与实删数必须一致")
        self.assertEqual(left, self.total_rows - self.old_rows)

    def test_recent_data_is_never_touched(self):
        with store.connect() as conn:
            store.prune_snapshots(conn, 400, dry_run=False)
            newest = conn.execute(
                "SELECT COUNT(*) FROM price_snapshots").fetchone()[0]
        self.assertEqual(newest, 1, "窗口内的数据一行都不能少")

    def test_rejects_nonsense_window(self):
        with store.connect() as conn:
            with self.assertRaises(ValueError):
                store.prune_snapshots(conn, 0)

    def test_stats_match_table(self):
        with store.connect() as conn:
            st = store.snapshot_stats(conn)
        self.assertEqual(st["rows"], self.total_rows)
        self.assertIsNotNone(st["oldest"])
        self.assertLess(st["oldest"], st["newest"])


class TestEmptyStateBanner(unittest.TestCase):
    """空看板必须自解释：手机上看到空表的人没法去翻 Actions 日志。

    实际部署时最常见的「看板一直空」不是 Actions 挂了，而是 40 个标的都没填
    buff_goods_id——采集器会整批跳过，日志里只有一行，页面上却什么都不说。
    """

    def setUp(self):
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "e.db"
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old

    def _build(self, with_ids: bool):
        from collector import report
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "AK-47 | Redline (Field-Tested)",
                 "cn_name": "AK-47 | 红线", "category": "步枪",
                 "buff_goods_id": "12345" if with_ids else None},
            ])
            return report.build(conn)

    def test_banner_names_missing_ids_as_root_cause(self):
        html = self._build(with_ids=False)
        self.assertIn("buff_goods_id", html)
        self.assertIn("resolve_buff_ids", html, "要给出下一步，而不是只说没数据")

    def test_banner_falls_back_when_ids_present(self):
        """填了 ID 还是没数据时，不该继续怪 ID，要指向 Actions 日志。"""
        html = self._build(with_ids=True)
        self.assertNotIn("都还没有 <code>buff_goods_id", html)
        self.assertIn("Actions", html)


class TestPageSelfContained(unittest.TestCase):
    """手机端长期可用的技术前提：页面自己就是全部，不借任何外部东西。"""

    def setUp(self):
        self.html = (config.DOCS_DIR / "index.html").read_text(encoding="utf-8")

    def test_no_external_loaded_resources(self):
        """加载类外链必须为零。字体 / CDN / 图标库任何一个停服，手机上白屏。

        <a href> 是跳转，不算依赖，所以不查；只查浏览器会主动去拉的。
        """
        refs = re.findall(r'<(?:script|img|iframe|video|audio)[^>]*\ssrc\s*=\s*["\']([^"\']+)',
                          self.html, re.I)
        refs += re.findall(
            r'<link[^>]+href\s*=\s*["\']([^"\']+)["\'][^>]*>', self.html, re.I)
        refs += re.findall(r'@import\s+(?:url\()?\s*["\']([^"\']+)', self.html)
        external = [u for u in refs if u.startswith(("http://", "https://", "//"))]
        self.assertEqual(external, [], f"页面出现加载类外链：{external}")

    def test_no_runtime_network_calls(self):
        """页面不在运行时去请求接口：静态表格，离线也能看。"""
        self.assertNotIn("fetch(", self.html)
        self.assertNotIn("XMLHttpRequest", self.html)

    def test_pwa_entry_files_exist(self):
        """「加到主屏」的两个文件必须真实存在于 docs/，缺一个 iOS 就没有图标。"""
        self.assertTrue((config.DOCS_DIR / "manifest.json").exists())
        self.assertTrue((config.DOCS_DIR / "icon-180.png").exists())
        self.assertTrue((config.DOCS_DIR / ".nojekyll").exists(),
                        "缺 .nojekyll 时 GitHub Pages 会走 Jekyll，下划线开头文件 404")


if __name__ == "__main__":
    unittest.main()
