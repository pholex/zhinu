"""把羽瞳打成独立安装版：一个不要求先装小羽的「Xiaoyu Live.app」，装进 DMG，签名并公证。

    python labs/live/macos/package.py                      # 组装、签名、打 DMG、本机自检
    python labs/live/macos/package.py --notarize <配置名>   # 再送公证并钉上票据

应用包里带四样东西：浮窗应用本身、一份独立的 Python 运行时（装好了这次提交的小羽核心）、
羽瞳的后台脚本、电脑操作的辅助应用。代码各带各的，状态只有一份——配置与密钥用小羽的
用户配置目录，辅助应用全机只装一份（见 Live.swift 的 Bundled / HelperInstall）。

公证要一个 Developer ID 签名身份和一份存在钥匙串里的公证凭证。凭证只需存一次：

    xcrun notarytool store-credentials <配置名> --apple-id <账号> --team-id <团队号>

产物在 labs/live/local-results/dist/（忽略入库）。只支持 Apple 芯片：运行时是按架构下载的。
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
import tarfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE))

import build as live_build  # noqa: E402

#  独立的、可挪位置的 Python 构建。钉死发布批次与摘要：换版本就两处一起改
PYTHON_VERSION = "3.13.18"
PYTHON_RELEASE = "20261215"
PYTHON_SHA256 = "d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8"
PYTHON_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/"
              f"{PYTHON_RELEASE}/cpython-{PYTHON_VERSION}%2B{PYTHON_RELEASE}-aarch64-apple-darwin-install_only_stripped.tar.gz")

BACKEND = ("live.py", "brain.py", "commands.py", "gate.py", "lang.py", "review.py", "safety.py", "setup.py")
HELPER_APP = "Xiaoyu Computer Use.app"
HELPER_ID = "app.xiaoyu.computer-use"
#  强化运行时下要用麦克风必须声明；别的权限（辅助功能、屏幕录制）不靠授权文件
ENTITLEMENTS = {"com.apple.security.device.audio-input": True}
#  运行时里用不上的东西：图形界面库、打包工具、头文件、测试。删掉省一半体积，也少签几百个文件
PRUNE = ("include", "share", "lib/pkgconfig", "lib/tcl*", "lib/tk*", "lib/itcl*", "lib/thread*", "lib/libtcl*", "lib/libtk*",
         "lib/python*/tkinter", "lib/python*/idlelib", "lib/python*/turtledemo", "lib/python*/ensurepip",
         "lib/python*/test", "lib/python*/lib-dynload/_tkinter*", "lib/python*/config-*",
         "lib/python*/site-packages/pip", "lib/python*/site-packages/pip-*")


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
    identity = requested or live_build.signing_identity(None)
    if not identity.startswith("Developer ID Application:") and identity != "-":
        raise SystemExit(f"签名身份是「{identity}」，不是 Developer ID Application：这样的包发不出去。"
                         "只想在本机试组装，加 --sign -")
    return identity


def fetch_python(cache: Path) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / f"cpython-{PYTHON_VERSION}-{PYTHON_RELEASE}-aarch64.tar.gz"
    if not archive.is_file() or sha256(archive) != PYTHON_SHA256:
        print(f"下载 Python {PYTHON_VERSION} 运行时…")
        with urllib.request.urlopen(PYTHON_URL, timeout=120) as response, archive.open("wb") as handle:
            shutil.copyfileobj(response, handle)
    if sha256(archive) != PYTHON_SHA256:
        archive.unlink()
        raise SystemExit("运行时压缩包的摘要对不上钉死的那个值，已删掉；不拿来路不明的东西打包")
    return archive


def add_runtime(resources: Path, cache: Path) -> dict:
    """解出运行时，装进这次提交的小羽核心和它的依赖，删掉用不上的部分，预先编好字节码。"""
    with tarfile.open(fetch_python(cache)) as archive:
        archive.extractall(resources, filter="tar")
    runtime = resources / "runtime"
    (resources / "python").rename(runtime)
    python = runtime / "bin" / "python3"
    #  先把仓库打成 wheel，再只许装现成的 wheel：不在打包机上现编第三方的原生扩展
    wheels = cache / "wheels"
    shutil.rmtree(wheels, ignore_errors=True)
    run([str(python), "-I", "-m", "pip", "wheel", "--quiet", "--no-deps", "--wheel-dir", str(wheels), str(REPO)])
    wheel = next(wheels.glob("xiaoyu_agent-*.whl"))
    run([str(python), "-I", "-m", "pip", "install", "--quiet", "--no-compile", "--no-warn-script-location",
         "--only-binary", ":all:", str(wheel)])
    packages = json.loads(text([str(python), "-I", "-m", "pip", "list", "--format", "json"]))
    for pattern in PRUNE:
        for item in runtime.glob(pattern):
            shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
    #  bin 里只留解释器：别的脚本的首行写着打包机上的绝对路径，带出去也跑不了
    for item in (runtime / "bin").iterdir():
        if not item.name.startswith("python3") or item.name.endswith("-config"):
            item.unlink()
    for item in runtime.rglob("__pycache__"):
        shutil.rmtree(item)
    return {"python": PYTHON_VERSION, "python_release": PYTHON_RELEASE,
            "packages": {p["name"]: p["version"] for p in packages if p["name"] != "pip"}}


def compile_bytecode(resources: Path) -> None:
    """装好的应用包是只读的，签了名之后更不能往里写：字节码现在编好，并且不看源文件的时间戳。"""
    python = resources / "runtime" / "bin" / "python3"
    run([str(python), "-I", "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash",
         str(resources / "runtime" / "lib"), str(resources / "backend")], stdout=subprocess.DEVNULL)


def is_macho(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    return magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")


def sign(target: Path, identity: str, *extra: str) -> None:
    command = ["codesign", "--force", "--sign", identity, *extra]
    if identity != "-":
        #  强化运行时与可信时间戳是公证的硬要求
        command += ["--options", "runtime", "--timestamp"]
    run(command + [str(target)], capture_output=True)


def sign_all(app: Path, identity: str, work: Path) -> int:
    """由里到外签：运行时里每个原生文件、辅助应用、最后是外面的应用包。"""
    runtime = app / "Contents" / "Resources" / "runtime"
    binaries = sorted(item for item in runtime.rglob("*") if item.is_file() and not item.is_symlink() and is_macho(item))
    for item in binaries:
        sign(item, identity)
    sign(app / "Contents" / "Helpers" / HELPER_APP, identity, "--identifier", HELPER_ID)
    entitlements = work / "entitlements.plist"
    entitlements.write_bytes(plistlib.dumps(ENTITLEMENTS))
    sign(app, identity, "--identifier", live_build.BUNDLE_ID, "--entitlements", str(entitlements))
    return len(binaries)


def assemble(out: Path, identity: str) -> tuple[Path, dict]:
    cache = out.parent / "cache"
    app = live_build.build(out, install=False, sign=identity)
    resources = app / "Contents" / "Resources"
    live_build.require_motion(resources)
    manifest = add_runtime(resources, cache)
    backend = resources / "backend"
    backend.mkdir()
    for name in BACKEND:
        shutil.copy(HERE.parent / name, backend / name)
    compile_bytecode(resources)
    run([sys.executable, str(REPO / "labs" / "computer-use" / "macos" / "build.py"), "--sign", identity],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    helper = REPO / "labs" / "computer-use" / "local-results" / HELPER_APP
    helpers = app / "Contents" / "Helpers"
    helpers.mkdir()
    shutil.copytree(helper, helpers / HELPER_APP, symlinks=True)
    helper_info = plistlib.loads((helper / "Contents" / "Info.plist").read_bytes())
    manifest.update({
        "version": live_build.VERSION, "build": live_build.BUILD, "arch": "arm64", "min_macos": live_build.MIN_MACOS,
        "source_sha": text(["git", "rev-parse", "HEAD"], cwd=REPO),
        "source_dirty": bool(text(["git", "status", "--porcelain"], cwd=REPO)),
        "core": manifest["packages"].get("xiaoyu-agent", ""),
        "helper": {"version": helper_info["CFBundleShortVersionString"], "build": helper_info["CFBundleVersion"]},
    })
    (resources / "build.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return app, manifest


def self_check(app: Path) -> None:
    run(["codesign", "--verify", "--deep", "--strict", str(app)])
    resources = app / "Contents" / "Resources"
    python = str(resources / "runtime" / "bin" / "python3")
    #  签完名的运行时真的跑得起来、后台真的导得进小羽：在别处另起一个目录跑，确认不靠源码仓
    run([python, "-I", "-B", str(resources / "backend" / "live.py"), "--help"], stdout=subprocess.DEVNULL, cwd="/")
    origin = text([python, "-I", "-B", "-c", "import xiaoyu, sys; print(xiaoyu.__file__)"], cwd=Path("/"))
    if not origin.startswith(str(resources)):
        raise SystemExit(f"自检失败：小羽核心是从应用包外面导进来的（{origin}）")
    print("自检通过：签名完整，自带的运行时能跑后台，小羽核心来自应用包内")


def make_dmg(app: Path, out: Path, identity: str) -> Path:
    staging = out / "dmg"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    shutil.copytree(app, staging / app.name, symlinks=True)
    (staging / "Applications").symlink_to("/Applications")
    dmg = out / f"Xiaoyu-Live-{live_build.VERSION}-arm64.dmg"
    dmg.unlink(missing_ok=True)
    run(["hdiutil", "create", "-quiet", "-volname", f"Xiaoyu Live {live_build.VERSION}", "-srcfolder", str(staging),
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
    if sys.platform != "darwin" or platform.machine() != "arm64":
        parser.error("独立安装版目前只在 Apple 芯片的 Mac 上打包")
    identity = release_identity(args.sign)
    if args.notarize and identity == "-":
        parser.error("ad-hoc 签名的包送不了公证")
    dirty = bool(text(["git", "status", "--porcelain"], cwd=REPO))
    if args.notarize and dirty and not args.allow_dirty:
        parser.error("工作区有未提交的改动：先提交，发出去的包要对得上一个提交")
    out = HERE.parent / "local-results" / "dist"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    app, manifest = assemble(out, identity)
    signed = sign_all(app, identity, out)
    print(f"签名身份：{identity}（运行时里的原生文件 {signed} 个）")
    self_check(app)
    dmg = make_dmg(app, out, identity)
    if args.notarize:
        notarize(dmg, args.notarize)
    digest = sha256(dmg)
    (out / (dmg.name + ".sha256")).write_text(f"{digest}  {dmg.name}\n", encoding="utf-8")
    manifest.update({"dmg": dmg.name, "sha256": digest, "notarized": bool(args.notarize)})
    (out / "release.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    size = dmg.stat().st_size / (1 << 20)
    print(f"{dmg}（{size:.0f} MB，{'已公证' if args.notarize else '未公证'}）")
    print(f"sha256 {digest}")


if __name__ == "__main__":
    main()
