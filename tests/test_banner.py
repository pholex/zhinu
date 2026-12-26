"""启动横幅的测试。"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

import xiaoyu
from xiaoyu import theme, ui
from xiaoyu.banner import (
    _ART,
    _ART_FULL,
    _BOX_MIN,
    _FEATHERS,
    _FULL_MIN,
    _MIN_WIDTH,
    _TEXT,
    _model_label,
    _vis,
    build_banner,
)
from xiaoyu.providers import PRESETS


class BoxBannerTest(unittest.TestCase):
    """宽终端：圆角框分栏。"""

    @patch("xiaoyu.banner._desktop_language", lambda: "zh-Hans-CN")
    def test_box_has_title_meta_and_panels(self):
        out = build_banner("deepseek-flash", "/tmp/ws", width=120)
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
        out = build_banner("m", "/tmp/ws", width=120)
        widths = {_vis(line) for line in out.strip("\n").splitlines()}
        self.assertEqual(widths, {119})  # width - 1，留一列防终端提前换行

    def test_box_shortens_wordmark_only_when_narrow(self):
        self.assertEqual(_FULL_MIN, 118)
        for width, art in ((_BOX_MIN, _ART), (_FULL_MIN - 1, _ART), (_FULL_MIN, _ART_FULL), (200, _ART_FULL)):
            with self.subTest(width=width):
                lines = build_banner("m", "/tmp/ws", width=width).strip("\n").splitlines()
                left = [line.split("│")[1].strip() for line in lines[1:-1]]
                self.assertEqual(left, ["", "", *[row.strip() for row in art], "", ""])
                self.assertEqual({_vis(line) for line in lines}, {width - 1})

    @patch("xiaoyu.banner._desktop_language", lambda: "zh-Hant-TW")
    def test_box_starts_at_min_width(self):
        out = build_banner("m", "/tmp/ws", width=_BOX_MIN)
        self.assertIn("╭─", out)
        self.assertIn("输入任务后回车  /help 查看命令  /exit 退出", out)
        self.assertIn("把项目规范写进仓库的 AGENTS.md", out)
        widths = {_vis(line) for line in out.strip("\n").splitlines()}
        self.assertEqual(widths, {_BOX_MIN - 1})

    @patch("xiaoyu.banner._desktop_language", lambda: "en-US")
    def test_english_box_keeps_brand_and_workspace(self):
        for width in (_BOX_MIN, 128, 168):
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
            self.assertIn("m (passerelle)", build_banner("m（网关）", "/ws", width=120))
            with patch.dict(os.environ, LC_ALL="zh_HK.UTF-8"):
                self.assertIn("当前模型", build_banner("m", "/ws", width=120))


class LocalizedBannerTest(unittest.TestCase):
    def test_localized_box(self):
        cases = [
            ("fr-CA", "Premiers pas", "Modèle actuel", "Répertoire de travail", "en direct"),
            ("de_DE.UTF-8", "Erste Schritte", "Aktuelles Modell", "Arbeitsverzeichnis", "direkt"),
            ("es-MX", "Primeros pasos", "Modelo actual", "Directorio de trabajo", "directo"),
            ("it-IT", "Primi passi", "Modello attuale", "Cartella di lavoro", "diretto"),
            ("ru_RU", "Начало работы", "Текущая модель", "Рабочий каталог", "напрямую"),
            ("id-ID", "Panduan awal", "Model saat ini", "Direktori kerja", "langsung"),
            ("vi_VN", "Bắt đầu", "Mô hình hiện tại", "Thư mục làm việc", "trực tiếp"),
            ("ja-JP", "使い方", "使用中のモデル", "作業ディレクトリ", "直接接続"),
            ("ko_KR.UTF-8", "시작하기", "사용 중인 모델", "작업 디렉터리", "직접 연결"),
            ("th-TH", "เริ่มต้นใช้งาน", "โมเดลที่ใช้งาน", "โฟลเดอร์ทำงาน", "โดยตรง"),
        ]
        for language, tips, model, directory, direct in cases:
            with self.subTest(language=language), patch("xiaoyu.banner._desktop_language", return_value=language):
                for width in (_BOX_MIN, _FULL_MIN - 1, _FULL_MIN, 128):
                    out = build_banner("deepseek-flash（直连 deepseek）", "/tmp/项目", width=width)
                    lines = out.strip("\n").splitlines()
                    self.assertEqual(len(lines), 12)
                    self.assertEqual({_vis(line) for line in lines}, {width - 1})
                    self.assertIn(f"小羽 · Xiaoyu v{xiaoyu.__version__}", lines[0])
                    right = [line.split("│")[2].strip() for line in lines[1:-1]]
                    self.assertEqual([right[0], right[5], right[8]], [tips, model, directory])
                    self.assertIn("/help", right[1])
                    self.assertIn("/exit", right[1])
                    self.assertIn("AGENTS.md", right[2])
                    self.assertIn(direct, right[6])
                    self.assertEqual(right[9], "/tmp/项目")
                    self.assertNotIn("…", out)

    @patch("xiaoyu.banner._desktop_language", lambda: "fr-FR")
    def test_french_wide_panel(self):
        lines = build_banner("m（scripted 测试桩）", "/tmp/ws", width=140).strip().splitlines()
        self.assertEqual([line.split("│")[2].strip() for line in lines[1:-1]], [
            "Premiers pas", "Saisissez une tâche puis appuyez sur Entrée  /help  /exit",
            "Règles du projet dans AGENTS.md", "", "─" * 76,
            "Modèle actuel", "m (simulation)", "", "Répertoire de travail", "/tmp/ws",
        ])

    def test_thai_marks_do_not_take_an_extra_column(self):
        self.assertEqual(_vis("เริ่มต้นใช้งาน"), 10)

    @patch("xiaoyu.banner._desktop_language", lambda: "")
    @patch.dict(os.environ, LC_ALL="", LC_MESSAGES="", LANGUAGE="")
    def test_compact_and_single_line_messages(self):
        cases = [
            ("Japanese_Japan", "コマンド一覧"),
            ("Korean_Korea", "명령어 목록"),
            ("Thai_Thailand", "ดูคำสั่ง"),
            ("German_Germany", "Hilfe"),
            ("French_France", "Aide"),
            ("Spanish_Spain", "Ayuda"),
            ("Italian_Italy", "Aiuto"),
            ("Russian_Russia", "Справка"),
            ("Indonesian_Indonesia", "Bantuan"),
            ("Vietnamese_Vietnam", "Trợ giúp"),
            ("pt-BR", "Help"),
            ("ar", "Help"),
            ("hi-IN", "Help"),
        ]
        for language, hint in cases:
            with self.subTest(language=language), patch.dict(os.environ, LANG=language):
                for width in (50, 70):
                    out = build_banner("m", "/ws", width=width)
                    self.assertIn(f"/help {hint}", out)


class WordmarkColorTest(unittest.TestCase):
    @patch.dict("os.environ", COLORTERM="truecolor")
    @patch.object(ui, "_ENABLED", True)
    def test_half_pixels_in_both_layouts(self):
        self.addCleanup(theme.set_mode, theme.mode())
        theme.set_mode("dark")
        for width, last in ((60, "216;136;250"), (_BOX_MIN, "216;136;250"), (140, "246;147;189")):
            out = build_banner("m", "/ws", width=width)
            self.assertIn("\033[38;2;175;255;242;48;2;164;254;240m▀\033[0m", out)
            self.assertIn(f"48;2;{last}m▀", out)

    @patch.dict("os.environ", COLORTERM="")
    @patch.object(ui, "_ENABLED", True)
    def test_palette_fallback(self):
        out = build_banner("m", "/ws", width=140)
        self.assertIn(";48;5;", out)
        self.assertNotIn("38;2;", out)


class LegacyTiersTest(unittest.TestCase):
    """中窄终端：逐级降级到块字、单行。"""

    def test_builtin_model_source_is_never_cut(self):
        #  来源后缀告诉用户请求走了哪家，任何语言、任何不低于块字档的宽度都要完整。
        labels = [
            f"{model}（{preset.label}）" for preset in PRESETS.values() for model in preset.models
        ]
        labels.append("global.amazon.ergo-1.0（Bedrock（IAM）ap-northeast-1）")
        for language, text in _TEXT.items():
            with patch("xiaoyu.banner._desktop_language", return_value=language):
                for width in (_MIN_WIDTH, _BOX_MIN - 1, _BOX_MIN, _FULL_MIN - 1, _FULL_MIN):
                    for label in labels:
                        with self.subTest(language=language, width=width, label=label):
                            self.assertIn(_model_label(label, text), build_banner(label, "/ws", width=width))

    def test_compact_meta_keeps_long_path_and_shortens_home(self):
        path = "/w/" + "a" * 80 + "/proj"
        self.assertIn(path, build_banner("m", path, width=_BOX_MIN - 1))
        with patch("xiaoyu.banner.Path.home", return_value=Path("/home/u")):
            out = build_banner("m", os.path.join(str(Path("/home/u")), "proj"), width=_BOX_MIN - 1)
        self.assertIn(os.path.join("~", "proj"), out)
        self.assertNotIn("home", out)

    def test_medium_terminal_block_art_with_feathers(self):
        out = build_banner("deepseek-flash", "/tmp/ws", width=_BOX_MIN - 2)
        self.assertNotIn("╭", out)
        self.assertIn(_ART[0], out)
        self.assertIn(_FEATHERS[0], out)
        self.assertIn(f"小羽 · Xiaoyu v{xiaoyu.__version__}", out.splitlines())
        self.assertIn("deepseek-flash", out)
        self.assertIn("/tmp/ws", out)
        self.assertIn("/help", out)

    def test_narrow_terminal_degrades_to_one_line(self):
        out = build_banner("m", "/ws", width=_MIN_WIDTH - 1)
        self.assertNotIn("██", out)
        self.assertIn("小羽", out)
        self.assertIn(xiaoyu.__version__, out)
        self.assertEqual(len(out.splitlines()), 1)

    def test_box_fits_standard_80_columns(self):
        self.assertEqual(_BOX_MIN, 80)

    def test_wordmark_layout(self):
        # 每一列只要有一行落笔就算占用，检查每个字母的宽度和留白。
        for art, expected in (
            (_ART, "########  ########"),
            (_ART_FULL, "########   ##   ########   ########  ########   ########"),
        ):
            self.assertEqual([_vis(row) for row in art], [len(expected)] * 6)
            columns = "".join(" " if all(c == " " for c in col) else "#" for col in zip(*art))
            self.assertEqual(columns, expected)


if __name__ == "__main__":
    unittest.main()
