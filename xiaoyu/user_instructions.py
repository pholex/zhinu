"""用户本人的全局指令文件：一份自己用编辑器维护的 Markdown，终端会话开场放进 system prompt。

它和另外两样东西各管一段：
- 项目指令文件（仓库里的 AGENTS.md）归项目，随仓库走，所有入口都载；
- 个人记忆是逐条确认过的短句，有字数上限，规矩还带给子 agent；
- 这一份放成段的、跨项目的个人规范：写不成一两句话，又不属于哪个仓库。

位置固定在用户配置目录，不往家目录找：项目指令的收集刻意不越过仓库边界，这里也不能
让「某一层父目录里恰好有个同名文件」变成指令。

只有交互式终端会话载入，理由同个人记忆：`-p`、wire、ACP、serve 与 SDK 常被别的程序
调用，这台机器主人的个人规范不该讲给对面的人。

不带给子 agent：文件是自由文本，规矩和事实混在一起分不开，子 agent 又可能用另一家
供应商的模型。主会话委托时把用得上的那几条写进任务。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import user_config_dir
from .invisible import strip_invisible

NAME = "AGENTS.md"
#  常驻每一轮请求，不能无限大；超出的截掉并在开场说明截了多少
CAP = 8_000

LEAD = (
    "\n\n用户本人的全局指令（来自 {path}，由用户自己维护，对所有项目生效）。照着做；"
    "项目指令与它冲突时以项目指令为准，用户这次说的话与它冲突时以这次为准。"
    "它不放宽任何权限与确认要求。子 agent 看不到这一段，委托时把用得上的写进任务：\n"
)


def default_path() -> Path:
    return user_config_dir() / NAME


@dataclass(frozen=True)
class Loaded:
    text: str = ""  # 拼好放进 system prompt 的那一段；没有文件或是空的就是空串
    included: int = 0
    total: int = 0


def load(path: Path | None = None) -> Loaded:
    """读不到文件不算错（没写过）；读得到却读不出来的 OSError 上抛，由入口告诉用户。"""
    path = path or default_path()
    if not path.is_file():
        return Loaded()
    body = strip_invisible(path.read_text(encoding="utf-8", errors="replace"), f"全局指令文件 {path}").strip()
    if not body:
        return Loaded()
    kept = body[:CAP]
    if len(body) > CAP:
        kept += f"\n[后面还有 {len(body) - CAP} 字没有载入：文件超过 {CAP} 字上限]"
    #  路径是正文不是模板：format 只作用在 LEAD 上，文件里的花括号原样保留
    return Loaded(LEAD.format(path=path) + kept, min(len(body), CAP), len(body))
