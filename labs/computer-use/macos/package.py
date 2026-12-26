"""把「Xiaoyu Computer Use.app」打成可以直接下载安装的 DMG，签名并公证。

    python labs/computer-use/macos/package.py                      # 构建、签名、打 DMG、本机自检
    python labs/computer-use/macos/package.py --notarize <配置名>   # 再送公证并钉上票据

给只装了 `pip install xiaoyu-agent`、没有源码和 Swift 编译器的人用：把应用拖进「应用程序」，
小羽的 computer_use 工具就能找到它（查找顺序见 xiaoyu/computer_use.py 的 app_path）。

公证要一个 Developer ID 签名身份和一份存在钥匙串里的公证凭证。凭证只需存一次：

    xcrun notarytool store-credentials <配置名> --apple-id <账号> --team-id <团队号>

产物在 labs/computer-use/local-results/dist/（忽略入库）：DMG、它的 SHA-256、一份 release.json。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE))

import build as helper_build  # noqa: E402


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, **kwargs)


def text(command: list[str], cwd: Path | None = None) -> str:
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, cwd=cwd)
    return done.stdout.strip()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def release_identity(requested: str | None) -> str:
    """分发出去的包只能用 Developer ID 签：开发证书和 ad-hoc 签的过不了公证，别人也打不开。"""
    identity = requested or helper_build.signing_identity(None)
    if not identity.startswith("Developer ID Application:") and identity != "-":
        raise SystemExit(f"签名身份是「{identity}」，不是 Developer ID Application：这样的包发不出去。"
                         "只想在本机试组装，加 --sign -")
    return identity


def sign(app: Path, identity: str) -> None:
    command = ["codesign", "--force", "--sign", identity, "--identifier", helper_build.BUNDLE_ID]
    if identity != "-":
        #  强化运行时与可信时间戳是公证的硬要求。不带授权文件：辅助功能与屏幕录制由用户在
        #  系统设置里勾，不靠授权文件声明
        command += ["--options", "runtime", "--timestamp"]
    run(command + [str(app)], capture_output=True)


def self_check(app: Path, identity: str) -> None:
    run(["codesign", "--verify", "--deep", "--strict", str(app)])
    if identity != "-":
        #  codesign 把签名信息打在标准错误上
        details = subprocess.run(["codesign", "-dv", str(app)], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", check=True).stderr
        if "(runtime)" not in details:
            raise SystemExit("自检失败：签名里没有强化运行时，这样的包过不了公证")
    #  带参数启动是命令行客户端：只打印用法，不拉起服务、不碰授权。在别处另起目录跑，确认不靠源码仓
    run([str(app / "Contents" / "MacOS" / helper_build.EXECUTABLE), "--help"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/")
    print("自检通过：签名完整，可执行文件能跑")


def make_dmg(app: Path, out: Path, identity: str, version: str, arch: str) -> Path:
    staging = out / "dmg"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    shutil.copytree(app, staging / app.name, symlinks=True)
    (staging / "Applications").symlink_to("/Applications")
    dmg = out / f"Xiaoyu-Computer-Use-{version}-{arch}.dmg"
    dmg.unlink(missing_ok=True)
    run(["hdiutil", "create", "-quiet", "-volname", f"Xiaoyu Computer Use {version}", "-srcfolder", str(staging),
         "-fs", "HFS+", "-format", "UDZO", str(dmg)])
    shutil.rmtree(staging)
    if identity != "-":
        run(["codesign", "--force", "--sign", identity, "--timestamp", str(dmg)], capture_output=True)
    return dmg


def notarize(dmg: Path, profile: str) -> None:
    print("送公证（把安装包上传给苹果，通常几分钟）…")
    run(["xcrun", "notarytool", "submit", str(dmg), "--keychain-profile", profile, "--wait", "--timeout", "30m"])
    run(["xcrun", "stapler", "staple", str(dmg)])
    run(["spctl", "--assess", "--type", "open", "--context", "context:primary-signature", "--verbose=2", str(dmg)])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--sign", default=None, help="codesign 身份（默认取钥匙串里的 Developer ID Application；`-` 只为本机试组装）")
    parser.add_argument("--notarize", metavar="配置名", help="送公证并钉票据；值是 notarytool store-credentials 存的配置名")
    parser.add_argument("--allow-dirty", action="store_true", help="工作区有未提交改动也送公证（默认拒绝：发出去的包要对得上一个提交）")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("此打包仅支持 macOS")
    identity = release_identity(args.sign)
    if args.notarize and identity == "-":
        parser.error("ad-hoc 签名的包送不了公证")
    dirty = bool(text(["git", "status", "--porcelain"], cwd=REPO))
    if args.notarize and dirty and not args.allow_dirty:
        parser.error("工作区有未提交的改动：先提交，发出去的包要对得上一个提交")
    out = HERE.parent / "local-results" / "dist"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    app = helper_build.build(out, install=False, sign=identity)
    #  build 的签名不带强化运行时（本机开发用不着），这里按发布要求重签一遍
    sign(app, identity)
    self_check(app, identity)
    info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    version, arch = info["CFBundleShortVersionString"], platform.machine()
    dmg = make_dmg(app, out, identity, version, arch)
    if args.notarize:
        notarize(dmg, args.notarize)
    digest = sha256(dmg)
    (out / (dmg.name + ".sha256")).write_text(f"{digest}  {dmg.name}\n", encoding="utf-8")
    manifest = {
        "version": version, "build": info["CFBundleVersion"], "bundle_id": helper_build.BUNDLE_ID,
        "arch": arch, "min_macos": helper_build.MIN_MACOS,
        "source_sha": text(["git", "rev-parse", "HEAD"], cwd=REPO), "source_dirty": dirty,
        "dmg": dmg.name, "sha256": digest, "notarized": bool(args.notarize),
    }
    (out / "release.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    size = dmg.stat().st_size / (1 << 20)
    print(f"{dmg}（{size:.1f} MB，{'已公证' if args.notarize else '未公证'}）")
    print(f"sha256 {digest}")


if __name__ == "__main__":
    main()
