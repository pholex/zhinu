"""启动横幅的测试。"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import xiaoyu
from xiaoyu import theme, ui
from xiaoyu.banner import (
    _ART,
    _BOX_MIN,
    _FEATHERS,
    _FULL_WIDTH,
    _MIN_WIDTH,
    _vis,
    build_banner,
)


class BoxBannerTest(unittest.TestCase):
    """宽终端：圆角框分栏。"""

    @patch("xiaoyu.banner._desktop_language", lambda: "zh-Hans-CN")
    def test_box_has_title_meta_and_panels(self):
        out = build_banner("deepseek-flash", "/tmp/ws", width=100)
        self.assertIn("╭─", out)
        self.assertIn("╰", out)
        self.assertNotIn("新特性", out)
        self.assertNotIn("README", out)
        lines = out.strip("\n").splitlines()
        self.assertEqual(len(lines), 12)
        self.assertNotIn("欢迎回来", out)
        self.assertTrue(lines[0].startswith(f"╭─ 小羽 · Xiaoyu v{xiaoyu.__version__} ─"))
        right = [line.split("│")[2].strip() for line in lines[1:-1]]
        self.assertEqual(right[0], "上手提示")
        self.assertEqual(right[1:4], [
            "输入任务后回车  /help 查看命令  /exit 退出",
            "把项目规范写进仓库的 AGENTS.md",
            "",
        ])
        self.assertEqual(right[5:], ["当前模型", "deepseek-flash", "", "工作目录", "/tmp/ws"])

    def test_box_lines_align(self):
        #  非 tty 下 ui 不加 ANSI，可见宽度必须整齐一致（CJK 按 2 列算）
        out = build_banner("m", "/tmp/ws", width=100)
        widths = {_vis(line) for line in out.strip("\n").splitlines()}
        self.assertEqual(widths, {99})  # width - 1，留一列防终端提前换行

    def test_box_normal_width_uses_feather_mascot(self):
        out = build_banner("m", "/tmp/ws", width=90)
        self.assertNotIn("██", out)
        self.assertIn(_FEATHERS[1], out)

    def test_box_very_wide_uses_block_art(self):
        out = build_banner("m", "/tmp/ws", width=140)
        left = [line.split("│")[1].strip() for line in out.strip("\n").splitlines()[1:-1]]
        self.assertEqual(left, ["", "", *[row.strip() for row in _ART], "", ""])

    @patch("xiaoyu.banner._desktop_language", lambda: "zh-Hant-TW")
    def test_box_starts_at_min_width(self):
        out = build_banner("m", "/tmp/ws", width=_BOX_MIN)
        self.assertIn("╭─", out)
        self.assertIn("回车执行  /help 帮助  /exit 退出", out)
        self.assertIn("把项目规范写进仓库的 AGENTS.md", out)
        widths = {_vis(line) for line in out.strip("\n").splitlines()}
        self.assertEqual(widths, {_BOX_MIN - 1})

    @patch("xiaoyu.banner._desktop_language", lambda: "ja-JP")
    def test_english_box_keeps_brand_and_workspace(self):
        for width in (_BOX_MIN, 106, 168):
            with self.subTest(width=width):
                out = build_banner("deepseek-flash（直连 deepseek）", "/tmp/项目", width=width)
                lines = out.strip("\n").splitlines()
                self.assertEqual(len(lines), 12)
                self.assertEqual({_vis(line) for line in lines}, {width - 1})
                self.assertTrue(lines[0].startswith(f"╭─ 小羽 · Xiaoyu v{xiaoyu.__version__} ─"))
                right = [line.split("│")[2].strip() for line in lines[1:-1]]
                self.assertEqual(right[0], "Getting started")
                self.assertIn("/help", right[1])
                self.assertIn("/exit", right[1])
                self.assertIn("AGENTS.md", right[2])
                self.assertEqual(right[5:], [
                    "Current model", "deepseek-flash (deepseek direct)", "",
                    "Working directory", "/tmp/项目",
                ])

    @patch("xiaoyu.banner._desktop_language", lambda: "")
    @patch.dict(os.environ, LC_ALL="", LC_MESSAGES="", LANGUAGE="")
    def test_message_locale(self):
        for language in ("zh_CN.UTF-8", "zh_TW", "zh-HK", "zh-Hant", "Chinese (Simplified)_China"):
            with self.subTest(language=language), patch.dict(os.environ, LANG=language):
                self.assertIn("当前模型", build_banner("m", "/ws", width=120))
        with patch.dict(os.environ, LC_MESSAGES="fr_FR", LANG="zh_CN"):
            self.assertIn("m (gateway)", build_banner("m（网关）", "/ws", width=120))
            with patch.dict(os.environ, LC_ALL="zh_HK.UTF-8"):
                self.assertIn("当前模型", build_banner("m", "/ws", width=120))


class WordmarkColorTest(unittest.TestCase):
    @patch.dict("os.environ", COLORTERM="truecolor")
    @patch.object(ui, "_ENABLED", True)
    def test_half_pixels_in_both_layouts(self):
        self.addCleanup(theme.set_mode, theme.mode())
        theme.set_mode("dark")
        for width in (60, 140):
            out = build_banner("m", "/ws", width=width)
            self.assertIn("\033[38;2;175;255;242;48;2;164;254;240m▀\033[0m", out)
            self.assertIn("48;2;246;147;189m▀", out)

    @patch.dict("os.environ", COLORTERM="")
    @patch.object(ui, "_ENABLED", True)
    def test_palette_fallback(self):
        out = build_banner("m", "/ws", width=140)
        self.assertIn(";48;5;", out)
        self.assertNotIn("38;2;", out)


class LegacyTiersTest(unittest.TestCase):
    """中窄终端：逐级降级到块字、单行。"""

    def test_medium_terminal_block_art_with_feathers(self):
        out = build_banner("deepseek-flash", "/tmp/ws", width=_BOX_MIN - 2)
        self.assertNotIn("╭", out)
        self.assertIn(_ART[0], out)
        self.assertIn(_FEATHERS[0], out)
        self.assertIn(f"小羽 · Xiaoyu v{xiaoyu.__version__}", out.splitlines())
        self.assertIn("deepseek-flash", out)
        self.assertIn("/tmp/ws", out)
        self.assertIn("/help", out)

    def test_medium_terminal_drops_feathers_keeps_art(self):
        out = build_banner("m", "/ws", width=_FULL_WIDTH)  # 差 2 列余量，舍羽毛
        self.assertIn(_ART[0], out)
        for feather in _FEATHERS:
            self.assertNotIn(feather, out)

    def test_narrow_terminal_degrades_to_one_line(self):
        out = build_banner("m", "/ws", width=_MIN_WIDTH - 1)
        self.assertNotIn("██", out)
        self.assertIn("小羽", out)
        self.assertIn(xiaoyu.__version__, out)
        self.assertEqual(len(out.splitlines()), 1)

    def test_full_banner_lines_fit_declared_min_width(self):
        #  非 tty 下 ui 不加 ANSI，行宽即可见宽；块字必须放得进最小宽度
        out = build_banner("m", "/ws", width=_MIN_WIDTH)
        for line in _ART:
            self.assertLessEqual(len(line), _MIN_WIDTH)
        self.assertIn(_ART[0], out)

    def test_wordmark_layout(self):
        # 每一列只要有一行落笔就算占用，检查六个字母的宽度和留白。
        out = build_banner("m", "/ws", width=_MIN_WIDTH)
        rows = out.strip("\n").splitlines()[:6]
        self.assertEqual([_vis(row) for row in rows], [56] * 6)
        columns = "".join(" " if all(c == " " for c in col) else "#" for col in zip(*rows))
        self.assertEqual(columns, "########   ##   ########   ########  ########   ########")


if __name__ == "__main__":
    unittest.main()
