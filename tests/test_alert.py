"""推送链路单测。

这一层最容易出的问题不是「代码崩了」，而是**静默失效**：
token 过期、字段名写错、消息在静默时段被吞掉——表现全都是「你没收到消息」，
和「没有信号」在手机上完全一样。所以测试钉四件事：

1. 每个渠道的请求体字段名正确（写错就是 400，但 400 会被当成「发了」）
2. HTTP 200 不等于送达：各家都用 200 包一个失败码，必须读出来
3. 分级/静默/去重的时间窗边界（跨零点的静默窗口最容易写反）
4. 只认「推送成功」的去重：失败必须重试，否则一次抖动吃掉一条信号
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import channels, config, notify, store

BASE = datetime(2026, 1, 1, 4, 0, tzinfo=timezone.utc)   # UTC 04:00 = 北京 12:00


# 每家渠道的「成功」长得都不一样：Server酱是 code=0，PushPlus/Bark 是 code=200，
# Telegram 是 ok:true，飞书是 code=0。用一个统一的假响应去测，
# 只能证明「judge 把它们全判成失败」——所以按域名分别给。
OK_BODY = {
    "sctapi.ftqq.com": '{"code":0}',
    "pushplus.plus": '{"code":200}',
    "api.day.app": '{"code":200}',
    "api.telegram.org": '{"ok":true}',
    "open.feishu.cn": '{"code":0}',
}
ERR_BODY = {
    "sctapi.ftqq.com": '{"code":40001,"message":"bad key"}',
    "pushplus.plus": '{"code":903,"msg":"token invalid"}',
    "api.day.app": '{"code":400,"message":"bad key"}',
    "api.telegram.org": '{"ok":false,"description":"chat not found"}',
    "open.feishu.cn": '{"code":19001,"msg":"invalid webhook"}',
}


def fake_post(table, calls=None):
    """按 URL 域名返回对应的响应体，模拟真实渠道的成功/失败形状。"""
    def fn(req):
        body = "{}"
        for host, b in table.items():
            if host in req["url"]:
                body = b
                break

        class R:
            status_code = 200
            text = body
        if calls is not None:
            calls.append(req)
        return R()
    return fn


class _Chan(unittest.TestCase):
    def setUp(self):
        self._saved = {k: getattr(config, k) for k in (
            "BARK_URL", "SERVERCHAN_KEY", "PUSHPLUS_TOKEN", "FEISHU_WEBHOOK",
            "TG_BOT_TOKEN", "TG_CHAT_ID", "SMTP_HOST", "SMTP_USER", "SMTP_PASS",
            "SMTP_TO", "DRY_RUN", "PAGE_URL", "QUIET_FROM", "QUIET_TO",
            "QUIET_BLOCK_STRONG", "ALERT_DEDUPE_H", "ALERT_MAX_LINES",
            "ALERT_MAX_CHARS", "ALERT_DIGEST_HOUR", "ALERT_DIGEST_LOOKBACK_H")}
        for k in self._saved:
            setattr(config, k, "" if isinstance(self._saved[k], str) else 0)
        config.BARK_URL = "https://api.day.app/KEY"
        config.SERVERCHAN_KEY = "SCT123"
        config.PUSHPLUS_TOKEN = "PP456"
        config.FEISHU_WEBHOOK = "https://open.feishu.cn/hook/X"
        config.TG_BOT_TOKEN = "9:abc"
        config.TG_CHAT_ID = "42"
        config.DRY_RUN = False
        config.QUIET_FROM = 23
        config.QUIET_TO = 8
        config.QUIET_BLOCK_STRONG = False
        config.ALERT_DEDUPE_H = 18
        config.ALERT_MAX_LINES = 12
        config.ALERT_MAX_CHARS = 1500
        config.ALERT_DIGEST_HOUR = 12
        config.ALERT_DIGEST_LOOKBACK_H = 24

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)


class TestRequestShape(_Chan):
    def test_bark_posts_json_not_path(self):
        """正文里有 ¥ 和 / 时，拼进 GET 路径会 404——必须走 POST /push。"""
        req = channels.request_for(
            {"key": "bark", "target": "https://api.day.app/K/"}, "标题", "¥1,014.50 / 2")
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], "https://api.day.app/K/push")
        self.assertEqual(req["json"]["body"], "¥1,014.50 / 2")

    def test_serverchan_fields(self):
        req = channels.request_for({"key": "serverchan", "target": "SCT123"}, "t", "b")
        self.assertIn("SCT123.send", req["url"])
        self.assertEqual(set(req["data"]), {"title", "desp"})

    def test_pushplus_fields(self):
        req = channels.request_for({"key": "pushplus", "target": "PP456"}, "t", "b")
        self.assertEqual(req["json"]["token"], "PP456")
        self.assertEqual(req["json"]["template"], "markdown")

    def test_tg_splits_token_and_chat(self):
        req = channels.request_for({"key": "tg", "target": "9:abc|42"}, "t", "b")
        self.assertIn("/bot9:abc/sendMessage", req["url"])
        self.assertEqual(req["json"]["chat_id"], "42")

    def test_feishu_wraps_text(self):
        req = channels.request_for({"key": "feishu", "target": "https://x/y"}, "标题", "正文")
        self.assertEqual(req["json"]["msg_type"], "text")
        self.assertIn("标题", req["json"]["content"]["text"])

    def test_unknown_channel_raises(self):
        with self.assertRaises(ValueError):
            channels.request_for({"key": "nope", "target": "x"}, "t", "b")


class TestJudge(_Chan):
    def test_serverchan_200_with_error_code_is_failure(self):
        """200 + code=40001（key 失效）如果当成成功，你就永远等不到消息。"""
        ok, detail = channels._judge("serverchan", 200, '{"code":40001,"message":"bad key"}')
        self.assertFalse(ok)
        self.assertIn("40001", detail)

    def test_pushplus_error_code(self):
        ok, detail = channels._judge("pushplus", 200, '{"code":903,"msg":"token 无效"}')
        self.assertFalse(ok)
        self.assertIn("903", detail)

    def test_tg_ok_false(self):
        ok, detail = channels._judge("tg", 200, '{"ok":false,"description":"chat not found"}')
        self.assertFalse(ok)
        self.assertIn("chat not found", detail)

    def test_success_paths(self):
        self.assertTrue(channels._judge("serverchan", 200, '{"code":0}')[0])
        self.assertTrue(channels._judge("pushplus", 200, '{"code":200}')[0])
        self.assertTrue(channels._judge("bark", 200, '{"code":200}')[0])
        self.assertTrue(channels._judge("tg", 200, '{"ok":true}')[0])
        self.assertTrue(channels._judge("feishu", 200, '{"code":0}')[0])

    def test_http_error(self):
        ok, detail = channels._judge("bark", 404, "not found")
        self.assertFalse(ok)
        self.assertIn("404", detail)


class TestQuietHours(_Chan):
    def test_window_does_not_wrap(self):
        config.QUIET_FROM, config.QUIET_TO = 1, 6
        local = datetime.now().astimezone().tzinfo
        self.assertTrue(notify.in_quiet_hours(datetime(2026, 1, 1, 3, tzinfo=local)))
        self.assertFalse(notify.in_quiet_hours(datetime(2026, 1, 1, 6, tzinfo=local)))
        self.assertFalse(notify.in_quiet_hours(datetime(2026, 1, 1, 0, tzinfo=local)))

    def test_window_wraps_midnight(self):
        """23 → 8 跨零点。写成 a<=h<b 的话，凌晨 3 点会被判成「不静默」。"""
        config.QUIET_FROM, config.QUIET_TO = 23, 8
        # 用本地时区构造，避免测试机时区影响
        local = datetime.now().astimezone().tzinfo
        inside = [datetime(2026, 1, 1, h, tzinfo=local) for h in (23, 0, 3, 7)]
        outside = [datetime(2026, 1, 1, h, tzinfo=local) for h in (8, 12, 22)]
        for d in inside:
            self.assertTrue(notify.in_quiet_hours(d), d.hour)
        for d in outside:
            self.assertFalse(notify.in_quiet_hours(d), d.hour)

    def test_same_from_to_disables(self):
        config.QUIET_FROM = config.QUIET_TO = 0
        self.assertFalse(notify.in_quiet_hours(datetime.now(timezone.utc)))


class TestCompose(_Chan):
    def _sig(self, i, level="notice"):
        return {"item_id": i, "rule": "drop_24h", "level": level,
                "message": f"标的 {i} 触发"}

    def test_drops_and_counts_overflow(self):
        """超量必须写成「还有 N 条」，不能静默截断到用户不知道漏了什么。"""
        b = notify.compose("immediate", [self._sig(i) for i in range(30)], None)
        self.assertLessEqual(len(b.body.splitlines()), config.ALERT_MAX_LINES + 3)
        self.assertIn("还有", b.body)

    def test_char_limit_respected(self):
        big = [{"item_id": i, "rule": "r", "level": "notice",
                "message": "长" * 300} for i in range(5)]
        b = notify.compose("immediate", big, None)
        self.assertLess(len(b.body), config.ALERT_MAX_CHARS)

    def test_tail_has_url_and_breadth(self):
        config.PAGE_URL = "https://x.pages.dev"
        b = notify.compose("immediate", [self._sig(1, "strong")],
                           {"up": 3, "down": 18, "flat": 3, "down_ratio": 75.0})
        self.assertIn("https://x.pages.dev", b.body)
        self.assertIn("下跌占比 75%", b.body)
        self.assertIn("强 1", b.title)

    def test_no_url_when_unset(self):
        config.PAGE_URL = ""
        b = notify.compose("immediate", [self._sig(1)], None)
        self.assertNotIn("http", b.body)


class TestDecide(_Chan):
    def test_strong_goes_immediate(self):
        plan = notify.decide([{"item_id": 1, "rule": "r", "level": "strong",
                               "message": "m"}], now=BASE)
        self.assertEqual(len(plan["immediate"]), 1)
        self.assertEqual(plan["digest"], [])

    def test_notice_in_quiet_hours_is_held(self):
        quiet = datetime(2026, 1, 1, 3, tzinfo=datetime.now().astimezone().tzinfo)
        plan = notify.decide([{"item_id": 1, "rule": "r", "level": "notice",
                               "message": "m"}], now=quiet)
        self.assertTrue(plan["quiet"])
        self.assertEqual(plan["digest"], [])
        self.assertEqual(len(plan["held"]), 1)

    def test_strong_survives_quiet_by_default(self):
        quiet = datetime(2026, 1, 1, 3, tzinfo=datetime.now().astimezone().tzinfo)
        plan = notify.decide([{"item_id": 1, "rule": "r", "level": "strong",
                               "message": "m"}], now=quiet)
        self.assertEqual(len(plan["immediate"]), 1)

    def test_quiet_can_block_strong(self):
        config.QUIET_BLOCK_STRONG = True
        quiet = datetime(2026, 1, 1, 3, tzinfo=datetime.now().astimezone().tzinfo)
        plan = notify.decide([{"item_id": 1, "rule": "r", "level": "strong",
                               "message": "m"}], now=quiet)
        self.assertEqual(plan["immediate"], [])
        self.assertEqual(len(plan["held"]), 1)


class _Db(_Chan):
    def setUp(self):
        super().setUp()
        self._old = config.DB_PATH
        self._tmp = tempfile.mkdtemp()
        config.DB_PATH = Path(self._tmp) / "t.db"
        store.init_db()

    def tearDown(self):
        config.DB_PATH = self._old
        super().tearDown()


class TestDedupe(_Db):
    def test_successful_send_suppresses_repeat(self):
        sig = {"item_id": 7, "rule": "drop_24h", "level": "strong", "message": "m"}
        with store.connect() as c:
            first = notify.decide([sig], conn=c, now=BASE)
            self.assertEqual(len(first["immediate"]), 1)
            store.save_alert(c, kind="immediate", rule="drop_24h", level="strong",
                             channel="bark", ok=True, item_id=7,
                             ts=BASE.isoformat())
        with store.connect() as c:
            again = notify.decide([sig], conn=c, now=BASE)
        self.assertEqual(again["immediate"], [])

    def test_failed_send_is_retried(self):
        """只认 ok=1。否则一次网络抖动就让这条信号永久消失。"""
        with store.connect() as c:
            store.save_alert(c, kind="immediate", rule="drop_24h", level="strong",
                             channel="bark", ok=False, item_id=7,
                             ts=BASE.isoformat())
        with store.connect() as c:
            plan = notify.decide([{"item_id": 7, "rule": "drop_24h",
                                   "level": "strong", "message": "m"}],
                                 conn=c, now=BASE)
        self.assertEqual(len(plan["immediate"]), 1)

    def test_global_signal_dedupes_without_item(self):
        """「数据源全挂」这类信号不挂在标的上，也必须只推一次。"""
        sig = {"item_id": None, "rule": "source_down", "level": "strong",
               "message": "全部数据源采集失败"}
        with store.connect() as c:
            self.assertEqual(len(notify.decide([sig], conn=c, now=BASE)["immediate"]), 1)
            store.save_alert(c, kind="immediate", rule="source_down", level="strong",
                             channel="bark", ok=True, item_id=None, ts=BASE.isoformat())
        with store.connect() as c:
            self.assertEqual(notify.decide([sig], conn=c, now=BASE)["immediate"], [])

    def test_old_alert_outside_window_does_not_suppress(self):
        old = BASE - timedelta(hours=config.ALERT_DEDUPE_H + 1)
        with store.connect() as c:
            store.save_alert(c, kind="immediate", rule="drop_24h", level="strong",
                             channel="bark", ok=True, item_id=7, ts=old.isoformat())
        with store.connect() as c:
            plan = notify.decide([{"item_id": 7, "rule": "drop_24h",
                                   "level": "strong", "message": "m"}],
                                 conn=c, now=BASE)
        self.assertEqual(len(plan["immediate"]), 1)

    def test_digest_backlog_dedupes_and_sorts(self):
        with store.connect() as c:
            store.upsert_items(c, [{"market_hash_name": "A", "cn_name": "甲"}])
            iid = c.execute("SELECT id FROM items").fetchone()["id"]
            for level in ("watch", "strong", "notice"):
                store.save_signal(c, iid, f"r_{level}", level, f"{level} 消息", {})
            store.save_signal(c, iid, "r_watch", "watch", "重复的 watch", {})
        with store.connect() as c:
            back = notify.digest_backlog(c, now=datetime.now(timezone.utc))
        self.assertEqual(len(back), 3)                     # 同规则只留一条
        self.assertEqual(back[0]["level"], "strong")       # 强的排前面

class TestSend(_Db):
    def test_dry_run_when_no_channel(self):
        for k in ("BARK_URL", "SERVERCHAN_KEY", "PUSHPLUS_TOKEN",
                  "FEISHU_WEBHOOK", "TG_BOT_TOKEN"):
            setattr(config, k, "")
        with store.connect() as c:
            out = notify.send([{"item_id": 1, "rule": "r", "level": "strong",
                                "message": "m"}], conn=c, now=BASE)
        self.assertIn("dry-run", out)

    def test_delivers_and_logs(self):
        calls = []
        with store.connect() as c:
            out = notify.send([{"item_id": 1, "rule": "r", "level": "strong",
                                "message": "m"}], conn=c, now=BASE,
                              post=fake_post(OK_BODY, calls))
        self.assertEqual(len(calls), len(channels.configured()))
        self.assertIn("ok", out)
        with store.connect() as c:
            rows = c.execute("SELECT channel, ok FROM alert_log").fetchall()
        self.assertEqual(len(rows), len(channels.configured()))
        self.assertTrue(all(r["ok"] == 1 for r in rows))

    def test_failure_is_logged_as_not_ok(self):
        with store.connect() as c:
            notify.send([{"item_id": 1, "rule": "r", "level": "strong",
                          "message": "m"}], conn=c, now=BASE,
                        post=fake_post(ERR_BODY))
        with store.connect() as c:
            rows = c.execute("SELECT ok FROM alert_log").fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["ok"] == 0 for r in rows))

    def test_test_channel_reports_each(self):
        ok, lines = notify.test(post=fake_post(OK_BODY))
        self.assertTrue(ok)
        self.assertEqual(len(lines), len(channels.configured()))


if __name__ == "__main__":
    unittest.main()
