"""BUFF Cookie 这条路：结构校验、探测判定、.env 读写、端到端返回码。

这些断言存在的理由：这四步里每一步失败都是静默的 ——
Cookie 少一个字段、.env 没被读到、探测把 5xx 当失效、写 .env 时把别的键抹掉，
都不会抛异常，只会在几小时后表现为「看板一直是空的」。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import setup_buff as sb  # noqa: E402
from collector import config  # noqa: E402

GOOD = "session=AbCdEfGhIjKlMnOpQrStUv; csrf=1234567; _u=xyz"


class TestNormalize(unittest.TestCase):
    def test_strip_cookie_prefix(self):
        self.assertEqual(sb.normalize_cookie("Cookie: " + GOOD), GOOD)

    def test_strip_prefix_case_insensitive(self):
        self.assertTrue(sb.normalize_cookie("COOKIE:" + GOOD).startswith("session="))

    def test_multiline_from_copy_as_curl(self):
        raw = "session=AbCdEfGhIjKlMnOpQrStUv;\r\n\tcsrf=1234567"
        self.assertEqual(sb.normalize_cookie(raw),
                         "session=AbCdEfGhIjKlMnOpQrStUv; csrf=1234567")

    def test_surrounding_quotes(self):
        # set BUFF_COOKIE="..." 时引号会进值里，导致服务端判成无效
        self.assertEqual(sb.normalize_cookie('"' + GOOD + '"'), GOOD)

    def test_collapse_spaces_and_trailing_semicolon(self):
        self.assertEqual(sb.normalize_cookie("a = 1 ;  b=2 ;"),
                         "a=1; b=2")

    def test_empty(self):
        self.assertEqual(sb.normalize_cookie("   \n "), "")


class TestInspect(unittest.TestCase):
    def test_good(self):
        r = sb.inspect_cookie(GOOD)
        self.assertTrue(r["ok"])
        self.assertEqual(r["problems"], [])
        self.assertEqual(r["fields"], ["session", "csrf", "_u"])

    def test_missing_session(self):
        r = sb.inspect_cookie("csrf=1; _u=2")
        self.assertFalse(r["ok"])
        self.assertIn("session", r["problems"][0])

    def test_url_pasted(self):
        r = sb.inspect_cookie("https://buff.163.com/market/csgo")
        self.assertFalse(r["ok"])
        self.assertIn("网址", r["problems"][0])

    def test_other_header_pasted(self):
        r = sb.inspect_cookie("User-Agent: Mozilla; session=AbCdEfGhIjKlMnOpQrSt")
        self.assertFalse(r["ok"])
        self.assertIn("请求头", r["problems"][0])

    def test_truncated_session(self):
        r = sb.inspect_cookie("session=abc")
        self.assertFalse(r["ok"])
        self.assertTrue(any("截断" in p for p in r["problems"]))

    def test_no_csrf_is_warning_not_error(self):
        r = sb.inspect_cookie("session=AbCdEfGhIjKlMnOpQrStUv")
        self.assertTrue(r["ok"])
        self.assertTrue(any("csrf" in w for w in r["warnings"]))

    def test_empty(self):
        self.assertFalse(sb.inspect_cookie("")["ok"])


class TestDescribeHidesValue(unittest.TestCase):
    """描述里不能出现任何值片段——截图、日志、录屏都会外传。"""

    def test_no_value_leak(self):
        d = sb.describe(GOOD)
        self.assertIn("3 个字段", d)
        for chunk in ("AbCdEf", "MnOpQr", "1234567", "xyz"):
            self.assertNotIn(chunk, d)

    def test_empty(self):
        self.assertEqual(sb.describe(""), "空")

    def test_short_value_fully_masked(self):
        self.assertNotIn("abc", sb.mask("abcdefg"))


class TestUpsertEnv(unittest.TestCase):
    def test_replace_keeps_position_and_others(self):
        old = "DRY_RUN=1\nBUFF_COOKIE=session=OLD\nBUDGET_CNY=500\n"
        new = sb.upsert_env(old, "BUFF_COOKIE", "session=NEW")
        self.assertEqual(new, "DRY_RUN=1\nBUFF_COOKIE=session=NEW\nBUDGET_CNY=500\n")

    def test_append_when_absent(self):
        new = sb.upsert_env("DRY_RUN=1\n", "BUFF_COOKIE", "session=NEW")
        lines = new.strip().splitlines()
        self.assertEqual(lines[0], "DRY_RUN=1")
        self.assertEqual(lines[-1], "BUFF_COOKIE=session=NEW")

    def test_idempotent(self):
        once = sb.upsert_env("A=1\n", "BUFF_COOKIE", "s=1")
        self.assertEqual(sb.upsert_env(once, "BUFF_COOKIE", "s=1"), once)

    def test_does_not_match_similar_key(self):
        # BUFF_COOKIE_X 不能被当成 BUFF_COOKIE 覆盖掉
        old = "BUFF_COOKIE_OLD=keep\n"
        new = sb.upsert_env(old, "BUFF_COOKIE", "s=1")
        self.assertIn("BUFF_COOKIE_OLD=keep", new)
        self.assertIn("BUFF_COOKIE=s=1", new)

    def test_export_prefix_line_is_replaced(self):
        new = sb.upsert_env("export BUFF_COOKIE=old\n", "BUFF_COOKIE", "s=1")
        self.assertNotIn("old", new)
        self.assertIn("BUFF_COOKIE=s=1", new)


class TestClassifyProbe(unittest.TestCase):
    """只把明确的 Login Required 判成失效。"""

    def test_ok(self):
        self.assertEqual(sb.classify_probe(200, {"code": "OK"}), "ok")

    def test_login_required(self):
        self.assertEqual(sb.classify_probe(200, {"code": "Login Required"}),
                         "login_required")

    def test_server_error_is_unknown_not_invalid(self):
        self.assertEqual(sb.classify_probe(502, {}), "unknown")

    def test_unexpected_code_is_unknown(self):
        self.assertEqual(sb.classify_probe(200, {"code": "Risk Control"}), "unknown")

    def test_non_json_body_is_unknown(self):
        self.assertEqual(sb.classify_probe(200, {}), "unknown")


class TestLoadDotenv(unittest.TestCase):
    """缺口回归：.env 曾经完全不被读取，填了等于没填。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / ".env"
        self._saved = os.environ.get("BUFF_COOKIE")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("BUFF_COOKIE", None)
        else:
            os.environ["BUFF_COOKIE"] = self._saved

    def test_parses_comment_export_and_quotes(self):
        self.tmp.write_text(
            '# 注释\n\nexport BUFF_COOKIE="session=ABC; csrf=1"\n', encoding="utf-8")
        os.environ.pop("BUFF_COOKIE", None)
        n = config.load_dotenv(self.tmp, override=True)
        self.assertEqual(n, 1)
        self.assertEqual(os.environ["BUFF_COOKIE"], "session=ABC; csrf=1")

    def test_env_wins_by_default(self):
        """Actions 里 secrets 走 env 注入，必须压过仓库里的文件。"""
        self.tmp.write_text("BUFF_COOKIE=session=FROMFILE\n", encoding="utf-8")
        os.environ["BUFF_COOKIE"] = "session=FROMENV"
        config.load_dotenv(self.tmp)
        self.assertEqual(os.environ["BUFF_COOKIE"], "session=FROMENV")

    def test_missing_file_is_not_an_error(self):
        self.assertEqual(config.load_dotenv(self.tmp.parent / "nope.env"), 0)


class TestMainExitCodes(unittest.TestCase):
    def setUp(self):
        # 回填完成后本机 .env 里有真实 BUFF_COOKIE，config 在 import 时
        # 会把它读成模块常量——「无 Cookie」分支的测试必须显式清空，
        # 否则测试结果取决于宿主机有没有登录过（2026-12-01 实测踩坑）。
        p = mock.patch.object(config, "BUFF_COOKIE", "")
        p.start()
        self.addCleanup(p.stop)

    def test_check_only_ok(self):
        self.assertEqual(sb.main(["--check-only", "--cookie", GOOD]), 0)

    def test_bad_cookie_exit_2(self):
        self.assertEqual(sb.main(["--check-only", "--cookie", "csrf=1"]), 2)

    def test_no_cookie_exit_2(self):
        self.assertEqual(sb.main(["--check-only", "--cookie", ""]), 2)

    def test_check_only_writes_nothing(self):
        env = Path(tempfile.mkdtemp()) / ".env"
        sb.main(["--check-only", "--cookie", GOOD, "--write-env", "--env-path", str(env)])
        self.assertFalse(env.exists(), "check-only 不应写文件")


if __name__ == "__main__":
    unittest.main()
