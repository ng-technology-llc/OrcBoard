"""orc/base/screen.py：底座认屏幕上的固定画面（#125）。

覆盖目录信任弹窗识别、屏幕指纹归一化以及 roles.py / watch.py 的转引用同一对象校验。
所有测试屏幕文本均由代码现拼。
"""

import hashlib
import importlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"

PLAIN_LINES = ("build started", "waiting for input", "")
PLAIN_TEXT = "\n".join(PLAIN_LINES)
PLAIN_SHA256 = "6ed3238b12efcee57a8579b78cc7e535bfd370183c801cff9da35e79a5af1f5e"


def load_screen():
    """加载被测底座模块；未创建时返回 None，避免收集阶段中断。"""
    try:
        return importlib.import_module("orc.base.screen")
    except ModuleNotFoundError as error:
        if error.name not in ("orc", "orc.base", "orc.base.screen"):
            raise
        return None


def make_trust_screen(*lines: str) -> str:
    """用代码拼出包含任意多行的屏幕文本。"""
    return "\n".join(("claude session ready", *lines, "Esc to cancel"))


def make_status_screen(body: str, *, countdown: str, reset_at: str, ctx: str) -> str:
    """用代码拼出带状态栏字段的屏幕文本。"""
    status_line = f"model-a  {ctx}  {countdown}  {reset_at}"
    return "\n".join(("session header", body, status_line))


class ScreenModuleTest(unittest.TestCase):
    def setUp(self):
        self.screen = load_screen()
        if self.screen is None:
            self.fail("orc/base/screen.py 未创建")

    def test_trust_folder_dialog_both_lines_present(self):
        """同一屏同时包含提示语与同意选项时返回真。"""
        pane = make_trust_screen(
            "Do you trust the contents of this project?",
            "1. Yes, I trust this folder",
            "2. No, exit",
        )
        self.assertTrue(self.screen.find_trust_folder_dialog(pane))

    def test_trust_folder_dialog_requires_both_lines(self):
        """提示语与选项只出现一句或为空时返回假。"""
        cases = (
            ("only_prompt", make_trust_screen("Do you trust the contents of this project?")),
            ("only_choice", make_trust_screen("1. Trust and continue")),
            ("only_short_prompt", make_trust_screen("Please trust this folder")),
            ("empty", ""),
        )
        for label, pane in cases:
            with self.subTest(label=label):
                self.assertFalse(self.screen.find_trust_folder_dialog(pane))

    def test_trust_folder_dialog_case_insensitive_uppercase(self):
        """全大写屏幕文本仍能识别出目录信任弹窗。"""
        pane = make_trust_screen(
            "Do you trust the contents of this project?",
            "Yes, I trust this folder",
        ).upper()
        self.assertTrue(self.screen.find_trust_folder_dialog(pane))

    def test_screen_fingerprint_ignores_status_bar_fields(self):
        """两屏只差状态栏的倒计时、重置时间、上下文时，指纹完全一致。"""
        base_kwargs = {
            "body": "implementing step 1",
            "countdown": "in 2h 5m",
            "reset_at": "resets at 3pm",
            "ctx": "ctx 45%",
        }
        base_fp = self.screen.screen_fingerprint(make_status_screen(**base_kwargs))

        variants = (
            ("all_three", {"countdown": "in 1h 40m", "reset_at": "resets at 5pm", "ctx": "ctx 82%"}),
            ("countdown_only", {"countdown": "in 12m"}),
            ("reset_only", {"reset_at": "reset at 9:30am"}),
            ("ctx_only", {"ctx": "ctx 91%"}),
        )
        for label, overrides in variants:
            with self.subTest(label=label):
                other = {**base_kwargs, **overrides}
                self.assertEqual(
                    self.screen.screen_fingerprint(make_status_screen(**other)),
                    base_fp,
                )

    def test_screen_fingerprint_changes_on_body_diff(self):
        """正文仅差一个字符时，指纹不同。"""
        screen_a = make_status_screen(
            "step 1 ok", countdown="in 2h 5m", reset_at="resets at 3pm", ctx="ctx 45%"
        )
        screen_b = make_status_screen(
            "step 2 ok", countdown="in 2h 5m", reset_at="resets at 3pm", ctx="ctx 45%"
        )
        self.assertNotEqual(
            self.screen.screen_fingerprint(screen_a),
            self.screen.screen_fingerprint(screen_b),
        )

    def test_screen_fingerprint_plain_screen_matches_sha256(self):
        """不含状态栏字段的屏幕文本，指纹等于原文 UTF-8 的 sha256 十六进制值。"""
        expected = hashlib.sha256(PLAIN_TEXT.encode("utf-8")).hexdigest()
        self.assertEqual(expected, PLAIN_SHA256)
        self.assertEqual(self.screen.screen_fingerprint(PLAIN_TEXT), PLAIN_SHA256)

    def test_reexport_same_object_in_lead_scripts(self):
        """roles.py 与 watch.py 各自用到的函数，是 orc.base.screen 里的同一个对象。"""
        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))
        import roles
        import watch

        self.assertIs(roles.find_trust_folder_dialog, self.screen.find_trust_folder_dialog)

        self.assertIs(watch.screen_fingerprint, self.screen.screen_fingerprint)


class DomainScreenTokenTest(unittest.TestCase):
    """domain/screen.py 的 token 用量解析与 320k 交接阈值判定（#248）。"""

    def test_parse_token_count_and_context_ratio(self):
        import domain.screen as ds

        self.assertEqual(ds.HANDOVER_CONTEXT_TOKENS, 320_000)
        self.assertEqual(ds.parse_token_count("331k"), 331_000)
        self.assertEqual(ds.parse_token_count("319.9k"), 319_900)
        self.assertEqual(ds.parse_token_count("1.2M"), 1_200_000)
        self.assertEqual(ds.parse_token_count("320,000"), 320_000)
        self.assertIsNone(ds.parse_token_count(True))
        self.assertIsNone(ds.parse_token_count("-5k"))
        self.assertIsNone(ds.parse_token_count("not-a-number"))

        self.assertEqual(ds.parse_context_used_tokens("331k/1M"), 331_000)
        self.assertEqual(ds.parse_context_used_tokens("320k/1M"), 320_000)
        self.assertIsNone(ds.parse_context_used_tokens(None))

    def test_parse_context_tokens_and_threshold(self):
        import domain.screen as ds

        screen = "\n".join([
            "Opus 5.5 · effort high │ repo │ main",
            "ctx █████░  33% · 331k/1M",
        ])
        self.assertEqual(ds.parse_context_used("claude", screen), "331k/1M")
        self.assertEqual(ds.parse_context_tokens("claude", screen), 331_000)
        self.assertTrue(ds.is_context_over_limit("320k/1M"))
        self.assertTrue(ds.is_context_over_limit("331k/1M"))
        self.assertFalse(ds.is_context_over_limit("319.9k/1M"))
        self.assertTrue(ds.is_context_over_limit(None, transcript_tokens=325_000))
        self.assertFalse(ds.is_context_over_limit("310k/1M", transcript_tokens=350_000))
        self.assertFalse(ds.is_context_over_limit(None, transcript_tokens=None))
