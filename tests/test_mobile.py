"""看板与图标的单测。

「手机上能看」这件事没法用断言证明好不好看，但能钉住几件会立刻破掉体验的事：

1. 每个 td 都带 data-label——少一个，那个字段在窄屏上就只剩一个光标秃的数字
2. media query 存在且断点覆盖主流手机宽度（390 / 430）
3. viewport / manifest / apple-touch-icon 三件套齐全，否则「加到主屏」不成立
4. 数据过期时必须红条——没有它，「没消息」和「没情况」在用户眼里一样
5. 图标是合法 PNG 且渲染确定（同样的输入两次出来一模一样）
"""
import json
import re
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, icons, report, store


class TestIcons(unittest.TestCase):

    def test_png_is_wellformed(self):
        data = icons.render(64)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(data[12:16], b"IHDR")
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        self.assertEqual((width, height), (64, 64))
        self.assertIn(b"IDAT", data)
        self.assertTrue(data.endswith(b"IEND\xaeB`\x82"))

    def test_render_is_deterministic(self):
        """同样尺寸两次渲染必须字节一致，否则每次跑 CI 都会产生假变更。"""
        self.assertEqual(icons.render(32), icons.render(32))

    def test_not_blank(self):
        data = icons.render(48)
        raw = zlib.decompress(data[data.index(b"IDAT") + 4:-12])
        # 解开后是「每行 1 字节 filter + 48*4 字节 RGBA」
        self.assertEqual(len(raw), 48 * (1 + 48 * 4))
        colors = {raw[1 + y * (1 + 48 * 4) + 1 + x * 4: 1 + y * (1 + 48 * 4) + 4 + x * 4]
                  for y in range(0, 48, 7) for x in range(0, 48, 7)}
        self.assertGreater(len(colors), 1)          # 不是一张纯色图

    def test_write_caches(self):
        tmp = tempfile.mkdtemp()
        first = icons.write(tmp, sizes=(32,))
        stamp = first["32"].stat().st_mtime_ns
        second = icons.write(tmp, sizes=(32,))
        self.assertEqual(first["32"], second["32"])
        self.assertEqual(stamp, second["32"].stat().st_mtime_ns)

    def test_manifest_parses_and_matches_files(self):
        tmp = Path(tempfile.mkdtemp())
        made = icons.write(tmp, sizes=(180, 512))
        path = icons.write_manifest(tmp)
        m = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(m["display"], "standalone")
        self.assertTrue(m["start_url"].endswith(".html"))
        srcs = {i["src"] for i in m["icons"]}
        for size, p in made.items():
            self.assertIn(p.name, srcs)
            self.assertTrue((tmp / p.name).exists())


class _Db(unittest.TestCase):
    def setUp(self):
        self._old_db, self._old_docs = config.DB_PATH, config.DOCS_DIR
        tmp = Path(tempfile.mkdtemp())
        config.DB_PATH = tmp / "r.db"
        config.DOCS_DIR = tmp / "docs"
        store.init_db()

    def tearDown(self):
        config.DB_PATH, config.DOCS_DIR = self._old_db, self._old_docs

    def seed(self, n=3, days=20, price=100.0, fresh=True, hours_ago=0):
        items = [{"market_hash_name": f"T | {i} (Factory New)", "cn_name": f"标的{i}",
                  "category": "步枪"} for i in range(n)]
        now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours_ago)
        with store.connect() as c:
            store.upsert_items(c, items)
            for it in store.active_items(c):
                for d in range(days * 4, -1, -1):
                    ts = (now - timedelta(hours=6 * d)).isoformat()
                    store.save_snapshot(c, it["id"], "buff", sell_min=price,
                                        buy_max=price * 0.95, sell_cnt=100,
                                        buy_cnt=30, ts=ts)
                    store.save_snapshot(c, it["id"], "steam", sell_min=price * 1.03,
                                        sell_cnt=100, ts=ts)
        if fresh:
            with store.connect() as c:
                store.log_health(c, "buff", ok=5, fail=0, http_code=200,
                                 elapsed_ms=300, msg="ok")


class TestReportStructure(_Db):

    def _html(self, **kw):
        self.seed(**kw)
        with store.connect() as c:
            return report.build(c)

    def test_every_cell_has_label(self):
        """少一个 data-label，那个字段在窄屏上就只剩一个秃数字，没有字段名。"""
        html = self._html()
        cells = re.findall(r"<td[^>]*>", html)
        self.assertGreater(len(cells), 10)
        missing = [c for c in cells if "data-label=" not in c]
        self.assertEqual(missing, [])

    def test_mobile_shell(self):
        html = self._html()
        # HTML 内的 meta/link 壳
        for token in ('name="viewport"', "width=device-width", 'rel="manifest"',
                      'rel="apple-touch-icon"', "theme-color",
                      "apple-mobile-web-app-capable"):
            self.assertIn(token, html, token)
        # CSS 已外移到 style.css（单一事实源）
        css = Path(__file__).resolve().parents[1] / "docs" / "style.css"
        self.assertIn("@media (max-width:680px)", css.read_text(encoding="utf-8"))

    def test_anchors_for_deeplink(self):
        """推送消息里带的锚点要能跳转，否则点开还得自己找。"""
        html = self._html()
        for anchor in ('id="rank"', 'id="arb"', 'id="sig-all"', 'id="prices"'):
            self.assertIn(anchor, html)
        # 样式已外移到 docs/style.css（单一事实源）——锚点留白在那里
        css = Path(__file__).resolve().parents[1] / "docs" / "style.css"
        self.assertIn("scroll-margin-top", css.read_text(encoding="utf-8"))

    def test_lead_summary_present(self):
        html = self._html()
        self.assertIn('class="lead"', html)
        self.assertIn("今日相对最便宜", html)

    def test_no_template_leak(self):
        html = self._html()
        for bad in ("None", "nan", "{{", "}}"):
            self.assertNotIn(bad, html, bad)

    def test_stale_banner_when_no_health(self):
        """数据停在 10 小时前 → 必须红条，不能安静地把旧价当最新价。"""
        html = self._html(fresh=False, hours_ago=10)
        self.assertIn("banner bad", html)
        self.assertIn("不是最新的", html)

    def test_no_banner_when_fresh(self):
        html = self._html(fresh=True)
        self.assertNotIn("banner bad", html)

    def test_empty_db_renders(self):
        with store.connect() as c:
            html = report.build(c)
        self.assertIn("CS 饰品价格监控", html)
        self.assertIn("banner bad", html)      # 空库同样是「数据不新鲜」

    def test_indicators_render_with_steam(self):
        """主表读 steam 源，只造 buff 数据会全变「数据不足」，这条守住夹具本身。"""
        html = self._html()
        self.assertNotIn("数据不足", html)

    def test_old_db_without_migration_is_migrated(self):
        """老库没跑过 v3 时不能抛 no such table: alert_log。"""
        with store.connect() as c:
            c.execute("DROP TABLE IF EXISTS alert_log")
            c.execute("DELETE FROM _migrations WHERE version = 3")
        store.init_db()
        self.seed()
        with store.connect() as c:
            html = report.build(c)
        self.assertIn("推送状态", html)


class TestWrite(_Db):

    def test_write_emits_page_manifest_icons(self):
        self.seed()
        with store.connect() as c:
            path = report.write(c)
        out = Path(path).parent
        self.assertTrue((out / "index.html").exists())
        self.assertTrue((out / "manifest.json").exists())
        self.assertTrue((out / "icon-180.png").exists())
        self.assertTrue((out / "icon-512.png").exists())
        self.assertTrue((out / ".nojekyll").exists())


if __name__ == "__main__":
    unittest.main()
