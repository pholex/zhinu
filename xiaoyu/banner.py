"""启动横幅：进 REPL 时的门面。零依赖纯 ANSI，窄终端自动降级。

宽终端是圆角框分栏：标题嵌在上边框，左栏居中展示图形，
右栏随系统语言展示上手提示、当前模型与工作目录。特别宽时左栏放 XIAOYU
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
from dataclasses import dataclass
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
#  羽毛版左栏最多占 40 列，右栏为带直连来源的常用模型名留出 36 列。
_LEFT_INNER = 40
_MIN_RIGHT = 36


@dataclass(frozen=True)
class _BannerText:
    tips: str
    commands: str
    short_commands: str
    rules: str
    model: str
    directory: str
    help_hint: str
    direct: str
    gateway: str
    scripted: str


# 命令提示可切换为短句，其余静态文案应在最窄分栏直接放得下。
_TEXT = {
    "zh": _BannerText(
        tips="上手提示", commands="输入任务后回车  /help 查看命令  /exit 退出",
        short_commands="回车执行  /help 帮助  /exit 退出",
        rules="把项目规范写进仓库的 AGENTS.md",
        model="当前模型", directory="工作目录", help_hint="查看命令",
        direct="直连 {provider}", gateway="网关", scripted="scripted 测试桩",
    ),
    "en": _BannerText(
        tips="Getting started", commands="Type a task and hit Enter  /help  /exit",
        short_commands="Enter to run  /help  /exit",
        rules="Add project rules to AGENTS.md",
        model="Current model", directory="Working directory", help_hint="Help",
        direct="{provider} direct", gateway="gateway", scripted="scripted",
    ),
    "fr": _BannerText(
        tips="Premiers pas", commands="Saisissez une tâche puis appuyez sur Entrée  /help  /exit",
        short_commands="Entrée pour lancer  /help  /exit",
        rules="Règles du projet dans AGENTS.md",
        model="Modèle actuel", directory="Répertoire de travail", help_hint="Aide",
        direct="{provider} en direct", gateway="passerelle", scripted="simulation",
    ),
    "de": _BannerText(
        tips="Erste Schritte", commands="Aufgabe eingeben und Enter drücken  /help  /exit",
        short_commands="Mit Enter starten  /help  /exit",
        rules="Projektregeln in AGENTS.md festlegen",
        model="Aktuelles Modell", directory="Arbeitsverzeichnis", help_hint="Hilfe",
        direct="{provider} direkt", gateway="Gateway", scripted="Testmodus",
    ),
    "es": _BannerText(
        tips="Primeros pasos", commands="Escribe una tarea y pulsa Enter  /help  /exit",
        short_commands="Enter para ejecutar  /help  /exit",
        rules="Reglas del proyecto en AGENTS.md",
        model="Modelo actual", directory="Directorio de trabajo", help_hint="Ayuda",
        direct="{provider} directo", gateway="pasarela", scripted="simulación",
    ),
    "it": _BannerText(
        tips="Primi passi", commands="Scrivi un compito e premi Invio  /help  /exit",
        short_commands="Invio per eseguire  /help  /exit",
        rules="Regole del progetto in AGENTS.md",
        model="Modello attuale", directory="Cartella di lavoro", help_hint="Aiuto",
        direct="{provider} diretto", gateway="gateway", scripted="simulazione",
    ),
    "ru": _BannerText(
        tips="Начало работы", commands="Введите задачу и нажмите Enter  /help  /exit",
        short_commands="Enter для запуска  /help  /exit",
        rules="Правила проекта в AGENTS.md",
        model="Текущая модель", directory="Рабочий каталог", help_hint="Справка",
        direct="{provider} напрямую", gateway="шлюз", scripted="тестовый режим",
    ),
    "id": _BannerText(
        tips="Panduan awal", commands="Ketik tugas lalu tekan Enter  /help  /exit",
        short_commands="Enter untuk memulai  /help  /exit",
        rules="Tulis aturan proyek di AGENTS.md",
        model="Model saat ini", directory="Direktori kerja", help_hint="Bantuan",
        direct="{provider} langsung", gateway="gerbang", scripted="simulasi",
    ),
    "vi": _BannerText(
        tips="Bắt đầu", commands="Nhập yêu cầu rồi nhấn Enter  /help  /exit",
        short_commands="Nhấn Enter để chạy  /help  /exit",
        rules="Ghi quy tắc dự án vào AGENTS.md",
        model="Mô hình hiện tại", directory="Thư mục làm việc", help_hint="Trợ giúp",
        direct="{provider} trực tiếp", gateway="cổng", scripted="mô phỏng",
    ),
    "ja": _BannerText(
        tips="使い方", commands="タスクを入力して Enter  /help コマンド一覧  /exit 終了",
        short_commands="タスクを入力して Enter  /help  /exit",
        rules="開発ルールは AGENTS.md に記載",
        model="使用中のモデル", directory="作業ディレクトリ", help_hint="コマンド一覧",
        direct="{provider} に直接接続", gateway="ゲートウェイ", scripted="テスト用",
    ),
    "ko": _BannerText(
        tips="시작하기", commands="작업을 입력하고 Enter  /help 명령어 목록  /exit 종료",
        short_commands="작업을 입력하고 Enter  /help  /exit",
        rules="프로젝트 규칙은 AGENTS.md에 작성",
        model="사용 중인 모델", directory="작업 디렉터리", help_hint="명령어 목록",
        direct="{provider} 직접 연결", gateway="게이트웨이", scripted="테스트용",
    ),
    "th": _BannerText(
        tips="เริ่มต้นใช้งาน", commands="พิมพ์งานแล้วกด Enter  /help ดูคำสั่ง  /exit ออก",
        short_commands="พิมพ์งานแล้วกด Enter  /help  /exit",
        rules="เขียนกฎของโปรเจกต์ใน AGENTS.md",
        model="โมเดลที่ใช้งาน", directory="โฟลเดอร์ทำงาน", help_hint="ดูคำสั่ง",
        direct="{provider} โดยตรง", gateway="เกตเวย์", scripted="ทดสอบ",
    ),
}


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


def _banner_text() -> _BannerText:
    language = _desktop_language()
    if not language:
        for key in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
            if language := os.environ.get(key):
                break
    if not language:
        try:
            language = locale.getlocale()[0] or ""
        except ValueError:
            language = ""
    # 兼容 ja-JP、ko_KR.UTF-8 和 Windows 的 Chinese (Traditional)_Taiwan。
    name = language.lower().split(":")[0].split(".")[0].replace("-", "_")
    code = name.split("_")[0].split(" ")[0]
    aliases = {
        "chinese": "zh", "japanese": "ja", "korean": "ko", "thai": "th",
        "french": "fr", "german": "de", "spanish": "es", "italian": "it",
        "russian": "ru", "indonesian": "id", "vietnamese": "vi",
    }
    return _TEXT.get(aliases.get(code, code), _TEXT["en"])


def _model_label(model: str, text: _BannerText) -> str:
    """只处理启动横幅里内置的来源后缀，保留原始型号和自定义名称。"""
    if text is _TEXT["zh"]:
        return model
    if model.endswith("（网关）"):
        return model.removesuffix("（网关）") + f" ({text.gateway})"
    if model.endswith("（scripted 测试桩）"):
        return model.removesuffix("（scripted 测试桩）") + f" ({text.scripted})"
    name, marker, provider = model.rpartition("（直连 ")
    if marker and provider.endswith("）"):
        return f"{name} ({text.direct.format(provider=provider[:-1])})"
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


def _box_banner(model: str, workspace: str, width: int, text: _BannerText) -> str:
    #  留 1 列余量：部分终端整行写满会立刻换行，框就断了
    box = width - 1

    #  先用原始字形计算列宽，居中后再上色。
    art_inner = len(_ART[0]) + 2
    if box >= art_inner + 47:  # 字标版右栏至少还剩 40 列
        left_w = art_inner
        mascot = [(row, partial(ui.wordmark_row, i), True) for i, row in enumerate(_ART)]
    else:
        left_w = min(_LEFT_INNER, box - 7 - _MIN_RIGHT)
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
    commands = text.commands if _vis(text.commands) <= right_w else text.short_commands
    right = [
        (text.tips, heading, False),
        (commands, None, False),
        (text.rules, None, False),
        blank,
        ("─" * right_w, divider, False),
        (text.model, heading, False),
        (model, None, False),
        blank,
        (text.directory, heading, False),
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
    text = _banner_text()
    help_hint = f"/help {text.help_hint}"
    if width < _MIN_WIDTH:
        return f"{ui.heading('小羽 · Xiaoyu')} v{__version__}  {ui.secondary(help_hint)}"
    model = _model_label(model, text)
    if width >= _BOX_MIN:
        return f"\n{_box_banner(model, workspace, width, text)}\n"

    with_feathers = width >= _FULL_WIDTH + 2
    rows = []
    for i, line in enumerate(_ART):
        row = ui.wordmark_row(i, line)
        if with_feathers:
            row += _GAP + ui.color256(_banner_color("banner.feather"), _FEATHERS[i])
        rows.append(row)
    art = "\n".join(rows)
    title = ui.heading(f"小羽 · Xiaoyu v{__version__}")
    meta = ui.secondary(f"{text.model} {model} · {text.directory} {workspace} · {help_hint}")
    return f"\n{art}\n\n{title}\n{meta}\n"
