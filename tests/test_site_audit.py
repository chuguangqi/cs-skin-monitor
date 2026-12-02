"""站点查漏补缺：把「页面上看着对、实际已经坏了」的东西钉成断言。

这一批不是功能测试，是体检项。每一条都对应一次真实发现的缺陷或一个
会静默失败的坑，共同点是：**坏了页面照样能打开，只是信息错了或入口没了。**

- 顶栏时间：把「页面生成时间」和「数据年龄」并排写，读者会读成一句话
- 过期横幅：指向一个与实测相反的病因（Cookie 过期），会把人引去换 Cookie
- 页内导航：锚点存在但没有入口，长页面等于没有锚点
- 表头 scope：「综合分 82.3」在无障碍读屏里会退化成两个孤立数字
- manifest：缺 192 档，安卓「添加到主屏幕」用不上；乱标 maskable 会被裁角
- 安全区：viewport-fit=cover 却不补 top/bottom，加主屏后顶栏压在刘海下
"""
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import config, report, store

SKILL_TEMPLATE = "scope=\"col\"ead"       # 模板被误改的痕迹，见 test_template_not_mangled


def _png_size(path: Path) -> tuple[int, int]:
    head = path.read_bytes()[:24]
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


class _StaleDb(unittest.TestCase):
    """统一造一份「有数据、但已过期」的库。

    过期横幅只在「采集过、但最近没成功」时出现。空库走的是另一条分支
    （让你去补 buff_goods_id），拿空库测老化的文案会测不到点上。
    """

    AGE_H = 9

    def setUp(self):
        self._old = config.DB_PATH
        config.DB_PATH = Path(tempfile.mkdtemp()) / "a.db"
        store.init_db()
        old = (datetime.now(timezone.utc) - timedelta(hours=self.AGE_H))
        ts = old.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "AK-47 | Redline (Field-Tested)",
                 "cn_name": "AK-47 | 红线", "category": "步枪",
                 "buff_goods_id": "12345"},
            ])
            conn.execute(
                "INSERT INTO price_snapshots (item_id, ts, src, sell_min, buy_max,"
                " sell_cnt, buy_cnt) VALUES (1, ?, 'buff', 100, 92, 12, 5)", (ts,))
            conn.execute(
                "INSERT INTO source_health (ts, src, ok_cnt, fail_cnt) VALUES (?, 'buff', 1, 0)",
                (ts,))
            self.html = report.build(conn)

    def tearDown(self):
        config.DB_PATH = self._old


class TestTopBarSemantics(_StaleDb):
    """顶栏那两个时间必须能被区分开，而不是连成一句话。"""

    def setUp(self):
        super().setUp()
        m = re.search(r'<div class="stamp">(.*?)</div>', self.html, re.S)
        self.stamp = m.group(1) if m else ""

    def test_stamp_labels_both_times(self):
        self.assertIn("页面", self.stamp, "必须说明前一个时间是页面生成时间")
        self.assertIn("数据", self.stamp, "必须说明后一个时间是数据年龄")

    def test_stamp_not_ambiguous_wording(self):
        """「更新于 22:13 · 4.1 小时前」读起来像同一件事，禁止再出现。"""
        self.assertNotIn("更新于", self.stamp)

    def test_stamp_has_no_negative_age(self):
        """未来时间戳不能渲染成「−0.5 小时前」。

        只查「数据」之后的年龄段：页面生成时间里的日期（2026-11-30）
        本身就带连字符，整段匹配会把日期误判成负数。
        """
        age = self.stamp.split("数据", 1)[-1]
        self.assertNotRegex(age, r"-\d")


class TestStaleBannerDiagnosis(_StaleDb):
    """过期横幅给的是排查方向，方向错了比不给更费时间。"""

    def test_cookie_is_not_blamed_for_staleness(self):
        # 实测：BUFF 详情接口游客可读，Cookie 只影响解析 goods_id
        self.assertNotIn("常见原因：Actions 被停用 / BUFF Cookie 过期", self.html)
        self.assertIn("Cookie 过期不会造成这个现象", self.html)

    def test_banner_points_at_a_command(self):
        self.assertIn("--buff-check", self.html)


class TestInPageNavigation(_StaleDb):
    """锚点没有入口就是死代码；入口指向不存在的锚点就是死链。"""

    def setUp(self):
        super().setUp()
        self.ids = set(re.findall(r'\bid="([^"]+)"', self.html))
        self.links = re.findall(r'<a href="#([^"]+)"', self.html)

    def test_has_navigation(self):
        self.assertGreaterEqual(len(self.links), 5, "长页面必须有一排跳转")

    def test_no_dead_anchor(self):
        self.assertEqual([x for x in self.links if x not in self.ids], [])

    def test_no_duplicate_targets(self):
        self.assertEqual(len(self.links), len(set(self.links)))

    def test_nav_covers_every_section(self):
        h2 = set(re.findall(r'<h2[^>]*id="([^"]+)"', self.html))
        self.assertEqual(h2 - set(self.links), set(), "每个章节都该能从导航到达")


class TestTableSemantics(_StaleDb):
    def test_every_th_has_scope(self):
        ths = re.findall(r'<th\b[^>]*>', self.html)
        bare = [t for t in ths if 'scope="col"' not in t]
        self.assertEqual(bare, [])

    def test_every_td_has_data_label(self):
        tds = re.findall(r'<td\b[^>]*>', self.html)
        bare = [t for t in tds if "data-label" not in t]
        self.assertEqual(bare, [])

    def test_template_not_mangled(self):
        """thead 曾经被批量替换成 <th scope="col"ead，页面看着正常但结构坏了。"""
        self.assertNotIn(SKILL_TEMPLATE, self.html)
        self.assertIn("<thead>", self.html)


class TestManifest(unittest.TestCase):
    def setUp(self):
        path = config.DOCS_DIR / "manifest.json"
        self.raw = path.read_text(encoding="utf-8")
        self.m = json.loads(self.raw)

    def test_is_json_not_webmanifest(self):
        self.assertIsInstance(self.m, dict)

    def test_required_fields(self):
        for k in ("name", "short_name", "start_url", "display", "icons"):
            self.assertIn(k, self.m)

    def test_icons_cover_install_sizes(self):
        """安卓要 192，iOS 要 180，高清要 512。缺 192 会装不上。"""
        sizes = {i["sizes"] for i in self.m["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)

    def test_icon_files_exist_and_match_declared_size(self):
        for ic in self.m["icons"]:
            p = config.DOCS_DIR / ic["src"]
            self.assertTrue(p.exists(), f"{ic['src']} 不存在，主屏图标会 404")
            want = ic["sizes"].split("x")
            self.assertEqual(_png_size(p), (int(want[0]), int(want[1])),
                             f"{ic['src']} 实际尺寸与声明不一致")

    def test_no_maskable_claim_without_padding(self):
        """满幅圆角图声明 maskable，安卓会按安全圆裁掉四角。"""
        for ic in self.m["icons"]:
            self.assertNotIn("maskable", ic.get("purpose", ""))


class TestSafeArea(_StaleDb):
    """viewport-fit=cover 是双刃剑：背景铺满，内容也会被刘海压住。"""

    def test_viewport_uses_cover(self):
        self.assertIn("viewport-fit=cover", self.html)

    def test_all_four_edges_padded(self):
        # 样式外移到 docs/style.css（单一事实源）
        css = Path(__file__).resolve().parents[1] / "docs" / "style.css"
        css_txt = css.read_text(encoding="utf-8")
        for side in ("left", "right", "top", "bottom"):
            self.assertIn(f"env(safe-area-inset-{side})", css_txt,
                          f"{side} 方向没补安全区")

    def test_sticky_header_pads_itself(self):
        """顶栏自己补 top：它是 sticky 且带背景，要让背景盖住刘海区。"""
        css = Path(__file__).resolve().parents[1] / "docs" / "style.css"
        m = re.search(r"\.top \{(.*?)\}", css.read_text(encoding="utf-8"), re.S)
        self.assertIsNotNone(m, ".top 规则在 style.css 里找不到")
        self.assertIn("safe-area-inset-top", m.group(1))


class TestFrictionCaveat(_StaleDb):
    """「摩擦 6.43pt / 回本要涨 6.87%」是一个假设下的数，必须写出假设。

    直接用父类的过期库：哪怕库空、横截面出不了表，
    摩擦口径也必须常驻页面——免责说明不能挑数据好的时候才出现。
    """

    def test_exit_assumption_is_stated(self):
        self.assertIn("砸盘出场", self.html)
        self.assertIn("1.5%", self.html, "要给出挂单出场时的对照口径")


if __name__ == "__main__":
    unittest.main()


class TestItemPicker(unittest.TestCase):
    """自选分析节：收藏夹全套块 + 全池精简行 + 锚点（零 JS）。"""

    def setUp(self):
        self._old_db = config.DB_PATH
        config.DB_PATH = Path(tempfile.mkdtemp()) / "a.db"
        store.init_db()
        # watchlist favorites 指向临时文件
        self._old_wl = config.WATCHLIST_PATH
        self.wl = Path(tempfile.mkdtemp()) / "wl.json"
        self.wl.write_text(json.dumps(
            {"items": [], "favorites": ["AK-47 | 红线"]}), encoding="utf-8")
        config.WATCHLIST_PATH = self.wl
        with store.connect() as conn:
            store.upsert_items(conn, [
                {"market_hash_name": "AK-47 | Redline (Field-Tested)",
                 "cn_name": "AK-47 | 红线", "category": "步枪",
                 "buff_goods_id": "12345", "watch": True},
                {"market_hash_name": "M4A4 | Howl (Factory New)",
                 "cn_name": "M4A4 | 咆哮", "category": "步枪",
                 "buff_goods_id": "67890"},
            ])
            now = datetime.now(timezone.utc)
            for i, (pid, price) in enumerate(
                    [(1, 100), (2, 200)]):
                for h in range(30):
                    store.save_snapshot(conn, pid, src="buff",
                                     sell_min=price + h * 0.5,
                                     buy_max=price * 0.9,
                                     sell_cnt=100 + i * 10,
                                     buy_cnt=20 + i * 5,
                                     ts=(now - timedelta(hours=30 - h)).isoformat())
            self.picker = report._item_picker_section(conn)

    def tearDown(self):
        config.DB_PATH = self._old_db
        config.WATCHLIST_PATH = self._old_wl

    def test_section_renders(self):
        self.assertIn("自选分析", self.picker)
        self.assertIn("item-detail-", self.picker)     # 锚点存在

    def test_favorite_block_rendered(self):
        # favorites 里的 AK-47 | 红线（watch=true 也进收藏夹）
        self.assertIn("<details open>", self.picker)
        self.assertIn("AK-47 | 红线", self.picker)

    def test_pool_rows_have_labels(self):
        # 手机端红线：td 必带 data-label
        tds = re.findall(r"<td\b[^>]*>", self.picker)
        bare = [t for t in tds if 'data-label=' not in t]
        self.assertEqual(bare, [])

    def test_th_all_have_scope(self):
        ths = re.findall(r"<th\b[^>]*>", self.picker)
        bare = [t for t in ths if 'scope="col"' not in t]
        self.assertEqual(bare, [])

    def test_build_item_page(self):
        with store.connect() as conn:
            row = conn.execute(
                "SELECT id FROM items WHERE cn_name = 'AK-47 | 红线'").fetchone()
            page = report.build_item(conn, row["id"])
        self.assertIn("深析页", page)
        self.assertIn("K线判定", page)
