#!/usr/bin/env python3
"""把「一羽初醒」的原始视频处理成应用里用的三段素材。

    python3 labs/live/macos/wake/make.py Xiaoyu-Wake-v4.mp4 [输出目录]
    python3 labs/live/macos/wake/make.py --4k Xiaoyu-Wake-v5-4K.mp4 [输出目录]

两套原片均为 5.4 秒、60 帧、深色底、带音轨。1080p 默认写入 wake/，4K 默认写入
wake/4k/，两套共用 wake/ready.wav。应用要跟着真实的接通进度走，所以切成三段：

    opening  0 → 3.75 秒   星光聚成羽毛，羽毛化开，人物成形，闭着眼
    waiting  3.75 → 3.25 → 3.75 秒   闭眼等待；倒着放再正着放，首尾是同一帧，可以无缝循环
    ready    3.75 → 5.4 秒   微微抬头，目光从下方移到正前方，随后微笑

三段的接缝都是 3.75 秒那一帧，怎么接都不跳。

画面本身不动：融进桌面靠应用里的一张渐变蒙版（试过给视频做透明通道，压缩后边缘有台阶，不如蒙版干净）；
中文母片内的状态提示由应用在原处覆盖。英文母片不含文字，状态提示完全由应用绘制。

声音：opening 带原来的轻柔底噪；ready 的提示音和同语言的问候单独存成 wav，由应用经对话的
放音通道播（回声消除认得它，不会被麦克风收回去）。

需要 ffprobe 和带 libx265 的 ffmpeg。请始终从原始视频转码，避免反复压缩损失发丝和眼睛的细节。
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

CUT = 3.75          # 三段的接缝
LOOP_FROM = 3.25    # 等待那一段往回放到哪
FPS = 60


def run(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--4k", dest="uhd", action="store_true", help="生成可选的 3840×2160 素材")
    parser.add_argument("--lang", choices=("zh", "en"), default="zh", help="英文母片需包含英文口型和问候音，默认输出到 en/")
    parser.add_argument("source", type=Path)
    parser.add_argument("out", type=Path, nargs="?", help="替代默认输出目录")
    args = parser.parse_args()
    source = args.source.expanduser()
    if not source.is_file():
        parser.error(f"找不到母片 {source}")
    expected = "3840x2160" if args.uhd else "1920x1080"
    probe = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,avg_frame_rate,nb_frames",
         "-of", "json", str(source)], text=True)
    streams = json.loads(probe)["streams"]
    if not streams:
        parser.error("母片没有视频轨道")
    video = streams[0]
    size = f"{video['width']}x{video['height']}"
    if size != expected:
        parser.error(f"当前模式需要 {expected} 母片，实际是 {size}")
    if args.uhd and (video.get("avg_frame_rate") != "60/1" or video.get("nb_frames") != "324"):
        parser.error("4K 母片应为每秒 60 帧，共 324 帧，以便与现有问候音同步")
    root = Path(__file__).resolve().parent
    if args.lang == "en":
        root = root / "en"
    out = args.out.expanduser() if args.out else (root / "4k" if args.uhd else root)
    if (args.uhd and out.resolve() == root) or (not args.uhd and out.resolve() == root / "4k"):
        parser.error("请将两档素材分别保存在 wake/ 和 wake/4k/")
    out.mkdir(parents=True, exist_ok=True)
    encode = ["-c:v", "libx265", "-preset", "medium", "-crf", "18" if args.uhd else "16",
              "-x265-params", "pools=4:log-level=error", "-tag:v", "hvc1", "-pix_fmt", "yuv420p",
              "-g", "30", "-r", str(FPS), "-movflags", "+faststart"]
    #  opening：带原来的底噪，收尾淡出
    run("-i", str(source), "-filter_complex",
        f"[0:v]trim=0:{CUT},setpts=PTS-STARTPTS[v];"
        f"[0:a]atrim=0:{CUT},asetpts=PTS-STARTPTS,afade=t=in:d=0.08,afade=t=out:st={CUT - 0.35}:d=0.35[a]",
        "-map", "[v]", "-map", "[a]", *encode, "-c:a", "aac", "-b:a", "128k", str(out / "opening.mov"))
    #  waiting：倒放接正放。接缝那一帧只出现一次，免得顿一下
    frame = 1 / FPS
    run("-i", str(source), "-filter_complex",
        f"[0:v]trim={LOOP_FROM}:{CUT},setpts=PTS-STARTPTS,split[a][b];"
        f"[a]reverse[back];[b]trim=start={frame},setpts=PTS-STARTPTS[forth];"
        "[back][forth]concat=n=2:v=1[v]",
        "-map", "[v]", "-an", *encode, str(out / "waiting.mov"))
    #  ready
    run("-i", str(source), "-filter_complex", f"[0:v]trim=start={CUT},setpts=PTS-STARTPTS[v]",
        "-map", "[v]", "-an", *encode, str(out / "ready.mov"))
    names = ["opening.mov", "waiting.mov", "ready.mov", "first.png"]
    if not args.uhd:
        # 两套画面共用 1080p 母片的问候音（24 kHz 单声道）。
        run("-i", str(source), "-vn", "-af", f"atrim=start={CUT},asetpts=PTS-STARTPTS,afade=t=in:d=0.02",
            "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(out / "ready.wav"))
        names.append("ready.wav")
    #  开场先显示无损首帧，等播放器真正就绪再换回同一幅画面
    run("-i", str(out / "opening.mov"), "-frames:v", "1", "-pix_fmt", "rgb24", str(out / "first.png"))
    for name in names:
        print(f"{name}  {(out / name).stat().st_size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
