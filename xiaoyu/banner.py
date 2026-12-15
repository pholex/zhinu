"""启动横幅：进 REPL 时的门面。零依赖纯 ANSI，窄终端自动降级。

宽终端是圆角框分栏：标题嵌在上边框，左栏居中展示图形，
右栏随系统语言用中文或英文展示上手提示、当前模型与工作目录。特别宽时左栏放 XIAOYU
块字，一般宽时放两片羽毛。字标使用真彩色渐变，兼容 256 色。一次性执行模式不打横幅，
不干扰管道输出。

降级四档：宽 = 圆角框分栏；中 = 块字 + 羽毛；窄 = 只保块字；再窄 = 单行。
"""

from __future__ import annotations

import locale
import os
import shutil
import subprocess
import sys
from functools import cache, partial
from pathlib import Path

from . import __version__, theme, ui

#  XIAOYU 字标，6 行 × 56 列。用上下半块画斜笔和圆角，行尾留白参与居中。
_ART = (
    "██    ██   ██    ▄████▄     ▄████▄   ██    ██   ██    ██",
    "▀██  ██▀   ██   ██▀  ▀██   ██▀  ▀██  ██    ██   ██    ██",
    " ▀████▀    ██   ██    ██   ██    ██  ▀██  ██▀   ██    ██",
    " ▄████▄    ██   ████████   ██    ██   ▀████▀    ██    ██",
    "▄██  ██▄   ██   ██    ██   ██▄  ▄██     ██      ██▄  ▄██",
    "██    ██   ██   ██    ██    ▀████▀      ██       ▀████▀ ",
)

#  两片羽毛（小羽的"羽"）：中档终端跟在块字后面退居背景，
#  圆角框模式则升格为左栏吉祥物（配渐变色）
_FEATHERS = (
    "  ,\\      ,\\   ",
    " / )\\    / )\\  ",
    "/ / )\\  / / )\\ ",
    "/ / / ) / / / )",
    "\\ \\/ /  \\ \\/ / ",
    " `--´    `--´  ",
)
_GAP = "  "

#  块字 56 列 + 少量余量；再窄就放不下，退到单行
_MIN_WIDTH = 60
#  块字 + 间隔 + 羽毛的总宽；不够就只舍羽毛，块字保留
_FULL_WIDTH = len(_ART[0]) + len(_GAP) + max(len(row) for row in _FEATHERS)
#  圆角框 + 左右两栏放得下的最小终端宽；再窄退回块字
_BOX_MIN = 80
#  羽毛版左栏内宽
_LEFT_INNER = 40


@cache
def _desktop_language() -> str:
    """桌面显示语言可能与终端区域设置不同。窗口缩放重绘时复用首次查询。"""
    if sys.platform == "darwin":
        try:
            languages = subprocess.check_output(
                ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
                stderr=subprocess.DEVNULL, timeout=1, encoding="utf-8", errors="replace",
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return languages.partition(",")[0].strip('() \t\r\n"')
    if sys.platform == "win32":
        try:
            import ctypes

            language_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return locale.windows_locale.get(language_id, "")
        except (ImportError, AttributeError, OSError):
            return ""
    return ""


def _chinese_messages() -> bool:
    language = _desktop_language()
    if not language:
        for key in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
            if language := os.environ.get(key):
                break
    if not language:
        try:
            language = locale.getlocale()[0] or ""
        except ValueError:
            return False
    # zh_CN、zh-Hant-TW 和 Windows 的 Chinese (Traditional)_Taiwan。
    name = language.lower().split(":")[0].split(".")[0].replace("-", "_")
    return name.split("_")[0] == "zh" or name.startswith("chinese")


def _english_model_label(model: str) -> str:
    """只处理启动横幅里内置的来源后缀，保留原始型号和自定义名称。"""
    if model.endswith("（网关）"):
        return model.removesuffix("（网关）") + " (gateway)"
    if model.endswith("（scripted 测试桩）"):
        return model.removesuffix("（scripted 测试桩）") + " (scripted)"
    name, marker, provider = model.rpartition("（直连 ")
    if marker and provider.endswith("）"):
        return f"{name} ({provider[:-1]} direct)"
    name, marker, region = model.rpartition("（Bedrock（IAM）")
    if marker and region.endswith("）"):
        return f"{name} (Bedrock IAM {region[:-1]})"
    return model


def _banner_color(token: str) -> int:
    """横幅专用取色：token 一定配的是 256 色号（见 theme 的 banner.* 各项）。"""
    code = theme.style(token).color
    assert code is not None, f"{token} 必须配 256 色号"
    return code


#  可见宽度：CJK 全角算 2 列（框对齐全靠它）。实现在 ui，按键帮助表也要用
_vis = ui.display_width


def _fit(text: str, width: int) -> str:
    """按可见宽度截断，截了补省略号。"""
    if _vis(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        w = _vis(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _tilde(path: str) -> str:
    """把 home 前缀缩成 ~，路径短一截更好看。"""
    home = str(Path.home())
    if path == home or path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _box_banner(model: str, workspace: str, width: int) -> str:
    #  留 1 列余量：部分终端整行写满会立刻换行，框就断了
    box = width - 1

    #  先用原始字形计算列宽，居中后再上色。
    art_inner = len(_ART[0]) + 2
    if box >= art_inner + 47:  # 右栏至少还剩 40 列，长句不用截
        left_w = art_inner
        mascot = [(row, partial(ui.wordmark_row, i), True) for i, row in enumerate(_ART)]
    else:
        left_w = _LEFT_INNER
        mascot = [(row, partial(ui.color256, c), True) for c, row in zip(theme.gradient(), _FEATHERS)]
    right_w = box - left_w - 7

    def cell(plain: str, w: int, style=None, center: bool = False) -> str:
        plain = _fit(plain, w)
        gap = w - _vis(plain)
        lead = gap // 2 if center else 0
        text = style(plain) if style and plain else plain
        return " " * lead + text + " " * (gap - lead)

    def heading(text: str) -> str:
        return ui.heading(ui.color256(_banner_color("banner.accent"), text))

    def frame(text: str) -> str:
        return ui.color256(_banner_color("banner.border"), text)

    def divider(text: str) -> str:
        return ui.color256(_banner_color("banner.divider"), text)

    #  每行一个 (文本, 上色函数, 是否居中)
    blank = ("", None, False)
    chinese = _chinese_messages()
    if chinese:
        commands = "输入任务后回车  /help 查看命令  /exit 退出"
        short_commands = "回车执行  /help 帮助  /exit 退出"
        rules = "把项目规范写进仓库的 AGENTS.md"
    else:
        commands = "Type a task and hit Enter  /help  /exit"
        short_commands = "Enter to run  /help  /exit"
        rules = "Add project rules to AGENTS.md"
        model = _english_model_label(model)
    if _vis(commands) > right_w:
        commands = short_commands
    right = [
        ("上手提示" if chinese else "Getting started", heading, False),
        (commands, None, False),
        (rules, None, False),
        blank,
        ("─" * right_w, divider, False),
        ("当前模型" if chinese else "Current model", heading, False),
        (model, None, False),
        blank,
        ("工作目录" if chinese else "Working directory", heading, False),
        (_tilde(workspace), None, False),
    ]

    gap = len(right) - len(mascot)
    above = gap // 2
    left = [blank] * above + mascot + [blank] * (gap - above)

    title = f" 小羽 · Xiaoyu v{__version__} "
    rule = "─" * (box - 3 - _vis(title))
    top = frame("╭─") + heading(title) + frame(rule + "╮")
    edge, mid = frame("│"), divider("│")
    rows = [
        f"{edge} {cell(lp, left_w, ls, lc)} {mid} {cell(rp, right_w, rs, rc)} {edge}"
        for (lp, ls, lc), (rp, rs, rc) in zip(left, right, strict=True)
    ]
    bottom = frame("╰" + "─" * (box - 2) + "╯")
    return "\n".join([top, *rows, bottom])


def build_banner(model: str, workspace: str, width: int | None = None) -> str:
    """返回完整横幅字符串；width 只在测试时显式传入。"""
    if width is None:
        width = shutil.get_terminal_size().columns
    if width >= _BOX_MIN:
        return f"\n{_box_banner(model, workspace, width)}\n"
    if width < _MIN_WIDTH:
        return f"{ui.heading('小羽 · Xiaoyu')} v{__version__}  {ui.secondary('/help 查看命令')}"

    with_feathers = width >= _FULL_WIDTH + 2
    rows = []
    for i, line in enumerate(_ART):
        row = ui.wordmark_row(i, line)
        if with_feathers:
            row += _GAP + ui.color256(_banner_color("banner.feather"), _FEATHERS[i])
        rows.append(row)
    art = "\n".join(rows)
    title = ui.heading(f"小羽 · Xiaoyu v{__version__}")
    meta = ui.secondary(f"模型 {model} · 工作区 {workspace} · /help 查看命令")
    return f"\n{art}\n\n{title}\n{meta}\n"
