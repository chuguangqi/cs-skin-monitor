"""brief 模块单测：AI 调用总闸（provider 判定 / JSON 提取 / 事实校验 / 降级）。

钉住的纪律：
1. provider 三级判定：custom key → github token → none
2. _extract_json：容忍 markdown 代码块与前后废话
3. _verify：编造标的与越界百分比一律拦下（AI 会编数）
4. 无 key 时 review_radar 返回规则文案（设计，不是故障）
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collector import config
from collector.intel import brief


class TestProvider(unittest.TestCase):

    def test_none_without_credentials(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_API_KEY", None)
            os.environ.pop("GITHUB_TOKEN", None)
            config.AI_API_KEY = ""
            config.AI_PROVIDER = ""
            p = brief.provider()
            self.assertEqual(p["provider"], "none")
            self.assertFalse(p["ok"])

    def test_custom_with_key(self):
        config.AI_API_KEY = "sk-test"
        config.AI_PROVIDER = "custom"
        p = brief.provider()
        self.assertEqual(p["provider"], "custom")
        self.assertTrue(p["ok"])

    def test_github_with_token(self):
        config.AI_API_KEY = ""
        config.AI_PROVIDER = ""
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_x"}, clear=False):
            p = brief.provider()
            self.assertEqual(p["provider"], "github")
            self.assertTrue(p["ok"])


class TestExtractJson(unittest.TestCase):

    def test_plain(self):
        self.assertEqual(brief._extract_json('{"a": 1}'), {"a": 1})

    def test_markdown_fenced(self):
        got = brief._extract_json('```json\n{"a": 1}\n```')
        self.assertEqual(got, {"a": 1})

    def test_surrounding_text(self):
        got = brief._extract_json('好的，如下：{"a": 1} 以上。')
        self.assertEqual(got, {"a": 1})

    def test_invalid(self):
        self.assertIsNone(brief._extract_json("完全不是 JSON"))
        self.assertIsNone(brief._extract_json(""))


class TestVerify(unittest.TestCase):

    def _items(self):
        return [{"name": "AK-47 | 红线", "p_up5": 0.2, "p_drop5": 0.1, "med_net": 0.02},
                {"name": "M4A4 | 咆哮", "p_up5": 0.1, "p_drop5": 0.2, "med_net": -0.01}]

    def test_valid_pass(self):
        got = {"items": [{"name": "AK-47 | 红线", "up5": 0.2}]}
        ok, why = brief._verify(self._items(), got)
        self.assertTrue(ok, why)

    def test_fabricated_item_blocked(self):
        got = {"items": [{"name": "根本不存在的刀", "up5": 0.9}]}
        ok, why = brief._verify(self._items(), got)
        self.assertFalse(ok)
        self.assertIn("编造标的", why)

    def test_out_of_range_pct_blocked(self):
        got = {"items": [{"name": "AK-47 | 红线", "up5": 99.0}]}
        ok, why = brief._verify(self._items(), got)
        self.assertFalse(ok)
        self.assertIn("越界", why)


class TestReviewRadar(unittest.TestCase):

    def test_rule_fallback_without_key(self):
        config.AI_API_KEY = ""
        config.AI_PROVIDER = ""
        s = {"rows": [{"name": "X", "p_up5": 0.2, "med_net": 0.01}]}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_API_KEY", None)
            os.environ.pop("GITHUB_TOKEN", None)
            # provider none → ask_json 返回 None → review_radar 也返回 None
            # （调用方 radar.push 里 ai=None，消息不带 AI 复核行）
            got = brief.review_radar(s)
        self.assertIsNone(got)

    def test_fallback_helper(self):
        fb = brief._fallback()
        self.assertEqual(fb["source"], "rule")
        self.assertIn("规则文案", fb["note"])


if __name__ == "__main__":
    unittest.main()
