"""`xiaoyu sessions review`：复盘历史会话，出一份改进清单。流程见 session_review.py。"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import sys
import threading

from . import folder_trust, providers, session_review, ui
from .config import Config, MissingConfig, load_dotenv, user_config_dir
from .diagnostics import write_private
from .session_log import find_session


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("必须大于 0")
    return value


def _fail(text: str) -> int:
    from .mcp import _redact

    print(ui.error(_redact(text)), file=sys.stderr)
    return 2


def review_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="xiaoyu sessions review",
        description=(
            "复盘历史会话：从你的追问与纠正里找出小羽做得不好的地方，对着原会话复核后出一份清单。"
            "只出清单，不改代码、不写记忆。对话内容会遮盖后发给模型，发送前先确认。"
        ),
    )
    parser.add_argument("refs", nargs="*", metavar="会话", help="只看这几场（会话 id 或名字）；不给就挑最近的")
    parser.add_argument("--all", action="store_true", help="不按当前工作区过滤")
    parser.add_argument("--days", type=_positive, default=30, help="挑最近多少天内的，默认 30")
    parser.add_argument("--limit", type=_positive, default=20, help="最多挑多少场，默认 20")
    parser.add_argument("--model", help="用哪个模型，默认主模型")
    parser.add_argument("-o", "--out", help="清单写到这个文件（默认在用户配置目录的 reviews/ 下）")
    parser.add_argument("--dry-run", action="store_true", help="只把将要发送的内容写成文件，不发请求")
    parser.add_argument("--yes", action="store_true", help="不再确认，直接发送（脚本里用）")
    args = parser.parse_args(argv)

    workspace = None if args.all else str(Path.cwd().resolve())
    if args.refs:
        infos = []
        for ref in args.refs:
            info = find_session(ref, workspace)
            if info is None:
                return _fail(f"找不到会话 {ref!r}（--all 不按当前工作区过滤）")
            infos.append(info)
        try:
            materials = session_review.load(infos)
        except (OSError, ValueError) as exc:
            return _fail(f"读会话失败：{exc}")
    else:
        materials = session_review.select(workspace=workspace, days=args.days, limit=args.limit)
    if not materials:
        print(ui.secondary("没有可复盘的会话" + ("。" if args.all else "（--all 看全部工作区，--days 放宽时间）。")))
        return 0

    now = datetime.now()
    folder = user_config_dir() / "reviews"
    stem = now.strftime("%Y%m%d-%H%M%S")
    target = Path(args.out).expanduser() if args.out else folder / f"{stem}{'-material' if args.dry_run else ''}.md"

    def save(text: str) -> None:
        if not args.out:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(target, text)

    if args.dry_run:
        try:
            save(session_review.render_material(materials))
        except (OSError, ValueError) as exc:
            return _fail(f"写文件失败：{exc}")
        print(f"将要发送的内容（{len(materials)} 场）已写到 {target}，没有发出请求。")
        return 0

    #  子命令在 main 读 .env 之前就分发走了，这里自己读，否则只写在 .env 里的型号与端点
    #  不生效，材料会发给默认端点。工作区 .env 能改写端点，没过 folder trust 门的不读；
    #  这里只查已有的信任记录，不弹询问
    cwd = Path.cwd()
    load_dotenv(untrusted_dir=None if folder_trust.evaluate(cwd, False).trusted else cwd)
    try:
        config = Config.from_env()
        route = providers.build(config).resolve(args.model or config.model)
    except (MissingConfig, providers.UnknownModel, ValueError) as exc:
        return _fail(str(exc))

    messages = sum(len(item.users) for item in materials)
    print(f"将复盘 {len(materials)} 场会话、{messages} 条用户消息，发给 {ui.accent(route.qualified)}。")
    print(ui.secondary(
        "会发送：你的消息、小羽的回复正文、工具名与参数摘要；不发工具输出。"
        "凭据、IP、网址等已遮盖，但不保证干净，可先用 --dry-run 看原样材料。"
    ))
    if not args.yes:
        if not sys.stdin.isatty():
            return _fail("没有终端可以确认；确定要发送就加 --yes。")
        try:
            answer = input("发送吗？[y/N] ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("没有发送。")
            return 0

    lock = threading.Lock()
    used = [0, 0]

    def ask(payload: list[dict[str, str]]) -> str:
        response = route.client.chat.completions.create(model=route.model, messages=payload)
        if usage := getattr(response, "usage", None):
            with lock:
                used[0] += usage.prompt_tokens or 0
                used[1] += usage.completion_tokens or 0
        choices = getattr(response, "choices", None) or []
        return (choices[0].message.content if choices else "") or ""

    try:
        result = session_review.review(
            materials, ask, lambda text: print(ui.secondary(f"  已看完 {text}"), file=sys.stderr, flush=True))
    except KeyboardInterrupt:
        print(ui.warning("已中断，没有写出清单。"), file=sys.stderr)
        return 130
    try:
        save(session_review.render(result, model=route.qualified, created=now.strftime("%Y-%m-%d %H:%M")))
    except (OSError, ValueError) as exc:
        return _fail(f"写清单失败：{exc}")

    groups = session_review.recurring(result.findings)
    held = sum(len(items) for _, _, items in groups)
    print(f"找到 {len(result.findings)} 条，复核成立 {held} 条。")
    for key, sessions, items in groups:
        print(f"  {session_review.CATEGORIES[key]}：{len(items)} 条，{sessions} 场")
    if layers := session_review.layer_counts(result.findings):
        print("落点：" + "，".join(f"{session_review.LAYERS[key]} {count}" for key, count in layers if count))
    if result.errors:
        print(ui.warning(f"有 {len(result.errors)} 场没有跑成，见清单末尾。"))
    print(ui.secondary(f"用量：in {used[0]:,} / out {used[1]:,} tokens"))
    print(f"清单：{target}")
    return 1 if len(result.errors) == len(materials) else 0
