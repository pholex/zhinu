"""把 Live.swift 编成「Xiaoyu Live.app」：按住说话的快捷键、听写、屏幕上的卡片。

只用系统自带的 Swift 编译器与框架。产物在 labs/live/local-results/ 下（忽略入库）；
`--install` 复制到 ~/Applications。签名身份的挑法与电脑操作的辅助进程一致：有开发者
证书就用它（重建不丢「麦克风」「语音识别」授权），没有才退回 ad-hoc。
"""
from __future__ import annotations

import argparse
import hashlib
import platform
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

BUNDLE_ID = "app.xiaoyu.live"
APP_NAME = "Xiaoyu Live"
EXECUTABLE = "XiaoyuLive"
MIN_MACOS = "14.0"
#  羽瞳自己的版本，与小羽核心的版本各走各的。打包脚本（package.py）也从这里读
VERSION = "0.2.1"
BUILD = "15"


def signing_identity(requested: str | None) -> str:
    if requested:
        return requested
    out = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"],
                         capture_output=True, text=True, check=False).stdout
    for prefix in ("Developer ID Application:", "Apple Development:", "Mac Developer:"):
        for line in out.splitlines():
            if prefix in line and '"' in line:
                return line.split('"')[1]
    return "-"


def check_assets(folder: Path, files: list[Path]) -> None:
    """过场的素材不入库（唤醒的视频、监控开关的图片序列，合起来几十 MB），库里各留一份摘要清单。
    打包前逐个对账，免得带上一份旧的或截断的素材还不自知。清单里没有的文件、对不上的摘要都算错。"""
    manifest = folder / "assets.sha256"
    expected = {}
    for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
        digest, _, name = line.strip().partition("  ")
        if digest and name:
            expected[name] = digest
    for item in files:
        name = item.relative_to(folder).as_posix()
        actual = hashlib.sha256(item.read_bytes()).hexdigest()
        if expected.get(name) != actual:
            raise SystemExit(f"素材 {folder.name}/{name} 与 {manifest.name} 里的摘要对不上：换了素材就同步更新清单，"
                             "否则取回清单对应的那一份再构建")


# 中文素材沿用原目录，英文素材在 en 子目录。两种语言共享三枚无字的角标。
MOTION_FOLDERS = ("", "en")
WATCH_SHEETS = tuple(f"{clip}-{group}.png" for clip in ("open", "close") for group in range(6))
WAKE_CLIPS = ("opening.mov", "waiting.mov", "ready.mov")


def copy_motion(here: Path, resources: Path) -> None:
    """按语言和分辨率整组校验、复制。缺少一组时允许开发版使用同语言的低分辨率或静态提示。"""
    (resources / "watch").mkdir()
    for name in ("idle.png", "active.png", "off.png"):
        shutil.copy(here / "watch" / name, resources / "watch" / name)

    def copy_group(folder: Path, names: tuple[str, ...]) -> bool:
        source = here / folder
        files = [source / name for name in names]
        if not all(item.is_file() and item.stat().st_size for item in files):
            return False
        check_assets(source, files)
        for item in files:
            target = resources / item.relative_to(here)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(item, target)
        return True

    for lang in MOTION_FOLDERS:
        watch = Path("watch") / lang
        wake = Path("wake") / lang
        if not copy_group(watch, WATCH_SHEETS):
            print(f"缺少 {watch} 的监控过场，应用将只切换角标。")
        # 旧的 1080p 包可缺首帧。4K 只在同语言的基础包完整时启用。
        hd = (*WAKE_CLIPS, "ready.wav")
        if (here / wake / "first.png").is_file():
            hd += ("first.png",)
        if copy_group(wake, hd):
            copy_group(wake, tuple("4k/" + name for name in (*WAKE_CLIPS, "first.png")))
        else:
            print(f"缺少 {wake} 的唤醒过场，应用将显示状态卡片。")


def require_motion(resources: Path) -> None:
    """独立安装版必须有中英文唤醒视频、配套语音和监控开关，4K 仍为可选。"""
    for lang in MOTION_FOLDERS:
        for kind, names in (("watch", WATCH_SHEETS), ("wake", (*WAKE_CLIPS, "ready.wav", "first.png"))):
            for name in names:
                item = Path(kind) / lang / name
                if not (resources / item).is_file():
                    raise SystemExit(f"安装包缺少 {item}，请按摘要清单恢复 labs/live/macos/ 的对应素材。")


#  系统授权弹窗里的那两句话，两种语言各一份
USAGE = {
    "zh": {
        "NSMicrophoneUsageDescription": "按住快捷键说话时，羽瞳用麦克风听你要小羽做什么。",
        "NSSpeechRecognitionUsageDescription": "羽瞳把你说的话转成文字交给小羽；这台 Mac 支持时只在本机识别。",
    },
    "en": {
        "NSMicrophoneUsageDescription": "Xiaoyu Live uses the microphone to hear what you ask Xiaoyu to do.",
        "NSSpeechRecognitionUsageDescription": "Xiaoyu Live turns what you say into text for Xiaoyu; on Macs that support it, recognition stays on this Mac.",
    },
}


def build(out_dir: Path, install: bool, sign: str | None = None) -> Path:
    here = Path(__file__).resolve().parent
    app = out_dir / f"{APP_NAME}.app"
    if app.exists():
        shutil.rmtree(app)
    macos = app / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    info = {
        "CFBundleExecutable": EXECUTABLE,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": BUILD,
        "LSMinimumSystemVersion": MIN_MACOS,
        "CFBundleIconFile": "AppIcon",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        #  系统的授权弹窗按系统语言挑文字：这里是英文底稿，中文在下面的 zh-Hans.lproj / zh-Hant.lproj
        "CFBundleDevelopmentRegion": "en",
        "CFBundleLocalizations": ["en", "zh-Hans", "zh-Hant"],
        **USAGE["en"],
    }
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
    (app / "Contents" / "PkgInfo").write_text("APPL????")
    #  图标：AppIcon.svg——小羽这一系的标准羽毛（feather.svg，用户定的，调淡）衬底，上面是他画的箭头（arrow.svg）。
    #  icns 由它预先转好入库：rsvg-convert -w 1024 → 各尺寸 → iconutil
    resources = app / "Contents" / "Resources"
    resources.mkdir()
    shutil.copy(here / "AppIcon.icns", resources / "AppIcon.icns")
    for folder, texts in (("en", USAGE["en"]), ("zh-Hans", USAGE["zh"]), ("zh-Hant", USAGE["zh"])):
        (resources / f"{folder}.lproj").mkdir()
        lines = [f'{key} = "{value}";' for key, value in texts.items()]
        (resources / f"{folder}.lproj" / "InfoPlist.strings").write_text("\n".join(lines) + "\n", encoding="utf-16")
    copy_motion(here, resources)
    arch = "arm64" if platform.machine() == "arm64" else "x86_64"
    subprocess.run(
        ["xcrun", "swiftc", "-swift-version", "5", "-O", "-module-cache-path", str(out_dir / "swift-module-cache"),
         "-target", f"{arch}-apple-macos{MIN_MACOS}",
         "-framework", "AppKit", "-framework", "Carbon", "-framework", "AVFoundation", "-framework", "Speech",
         str(here / "Live.swift"), "-o", str(macos / EXECUTABLE)],
        check=True,
    )
    identity = signing_identity(sign)
    subprocess.run(["codesign", "--force", "--sign", identity, "--identifier", BUNDLE_ID, str(app)], check=True)
    print(f"签名身份：{identity}")
    if install:
        dest = Path.home() / "Applications" / app.name
        dest.parent.mkdir(exist_ok=True)
        if dest.exists():
            subprocess.run(["pkill", "-x", EXECUTABLE], check=False)
            shutil.rmtree(dest)
        shutil.copytree(app, dest, symlinks=True)
        #  应用自己拉起后台用的命令：现在跑构建的这个解释器、这份源码里的 live.py。
        #  应用不知道源码在哪，所以装的时候写下来；源码挪了位置就重装一次
        live = here.parent / "live.py"
        subprocess.run(["defaults", "write", BUNDLE_ID, "backend", "-array", sys.executable, "-P", str(live)], check=True)
        subprocess.run(["defaults", "write", BUNDLE_ID, "backendDir", "-string", str(here.parents[2])], check=True)
        print(f"后台命令：{sys.executable} -P {live}")
        return dest
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--install", action="store_true", help="构建后复制到 ~/Applications（会先停掉在跑的旧实例）")
    parser.add_argument("--sign", default=None, help="codesign 身份（默认自动挑钥匙串里的开发者证书；`-` 为 ad-hoc）")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("此构建仅支持 macOS")
    out = Path(__file__).resolve().parents[1] / "local-results"
    out.mkdir(exist_ok=True)
    print(build(out, args.install, args.sign))


if __name__ == "__main__":
    main()
