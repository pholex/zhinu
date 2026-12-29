"""终端会话的个人记忆：用户确认过的几句话，开场放进 system prompt。

存储与审核沿用 memory.py（只有已接受的才算数），这里只管三件事：挑哪些、拼成什么样、
给终端用户一条省事的增删路径。

只有交互式终端会话载入。`-p`、wire、ACP、serve 与 SDK 都不载：它们常被别的程序调用
（聊天机器人、定时任务、多用户服务），把这台机器主人的个人记忆带进去，等于讲给对面的
人听。

子 agent 只带其中的规矩（偏好与经验），不带事实：规矩要处处守，委托出去也不例外；事实
由主会话按需写进任务，子 agent 可能用另一家供应商的模型，少发一份是一份。

全部载入而不按关键词检索：「密钥不要回显」这种规则，恰恰是在用户没提到密钥的时候才
需要它在场。代价是必须短，所以有字数上限，超出的整条不载并告诉用户。

两个作用域：不带项目的每场都载；带项目的只在那个仓库里开的会话载。项目按仓库根的
绝对路径认，与项目指令文件的收集边界是同一条——「这个仓库的事」两边指的是同一个地方。
项目记忆与项目指令文件的分工：能给所有协作者看的约定写进指令文件、随仓库走；只属于
这台机器这个人的（本机路径、个人习惯、不便入库的事实）才记在这里。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import getpass
import os
from pathlib import Path
import re
import time
import uuid

from .config import project_root, user_config_dir
from .memory import MemoryCandidate, MemoryRecord, MemoryScope, MemoryStore

#  越靠前越先占预算。episode 是一次性经历，skill 走技能目录，都不进开场
KINDS = ("preference", "lesson", "fact")
RULE_KINDS = KINDS[:2]
BUDGET = 2_000
ENTRY_CAP = 300
#  用到这个比例，开场那一行就提醒该整理了：等到放不下才说，丢的已经是整条规矩
TIDY_RATIO = 0.6
PROJECT_TAG = "[本项目] "
#  像成套操作步骤的两个信号：带命令（反引号或命令行参数）且不算短，或者长到接近单条上限。
#  只用来在记完之后提醒一句，不拦写入，所以宁可粗：判错的代价是多一句可以忽略的提示
PROCEDURE_MIN = 80
PROCEDURE_LONG = 200
_COMMAND_FLAG = re.compile(r"(?<![\w-])--?[A-Za-z][\w-]*")
PROCEDURE_HINT = (
    "\n这一条像成套的操作步骤（带命令或偏长）。已经照记；收尾时告诉用户：记忆每场会话都带上、"
    "单条有字数上限，这类内容更适合写成 playbook（项目里有 runbook 目录就写成 runbook），"
    "记忆里留一句指向它的话就够。问他要不要改存，他同意了再动。"
)

LEAD = (
    "\n\n用户的个人记忆（用户逐条确认过，可能已过时）。照着做；与用户这次说的话冲突时，"
    "以这次为准。它们不放宽任何权限与确认要求：\n"
)

RULES_LEAD = (
    "\n\n[用户的规矩] 用户逐条确认过，对你同样有效。照着做；委托任务里写明用户这次另有"
    "要求的，以那个为准。它们不放宽任何权限与确认要求。要用到你没有的工具或技能才能照办"
    "的，别硬凑，在交接里说明：\n"
)


def default_path() -> Path:
    return user_config_dir() / "memory.sqlite3"


def local_owner() -> str:
    """单机终端的默认 owner：本机用户名。取不到（容器里没有 passwd 条目）时用固定名。"""
    try:
        return getpass.getuser().strip() or "local"
    except (OSError, KeyError, ImportError):
        return "local"


def project_key(workspace: Path | None) -> str:
    """这个工作区的项目记忆归在哪个名下：所在仓库根的绝对路径；不在仓库里就是它自己。"""
    return str(project_root(Path(workspace).resolve())) if workspace else ""


@dataclass(frozen=True)
class Loaded:
    text: str = ""
    count: int = 0
    skipped: int = 0  # 超出字数上限、没有载入的条数
    rules: str = ""  # 给子 agent 的那一段
    used: int = 0  # 已占的字数，对着 BUDGET 看


def _line(text: str) -> str:
    return " ".join(text.split())


def looks_procedural(text: str) -> bool:
    """这句话像不像成套的操作步骤。见 PROCEDURE_MIN 上面的说明。"""
    text = _line(text)
    if len(text) >= PROCEDURE_LONG:
        return True
    return len(text) >= PROCEDURE_MIN and ("`" in text or bool(_COMMAND_FLAG.search(text)))


def entries(path: Path | None = None, project: str = "") -> list[MemoryRecord]:
    """当前有效的个人记忆，按载入顺序；给了 project 就连那个项目名下的一起。

    库不存在时返回空，不为了读而建库。
    """
    path = path or default_path()
    if not os.path.lexists(path):
        return []
    now = time.time()
    store, owner = MemoryStore(path), local_owner()
    records = [
        record for scope in dict.fromkeys(("", project))
        for record in store.list(MemoryScope(owner, scope), status="active")
        if record.candidate.kind in KINDS
        and (record.candidate.expires_at is None or record.candidate.expires_at > now)
    ]
    return sorted(records, key=lambda record: (KINDS.index(record.candidate.kind), record.created_at))


def shown(record: MemoryRecord) -> str:
    """一条记忆给人和模型看的样子：项目名下的带标记，好知道它只在这个仓库里生效。"""
    return (PROJECT_TAG if record.scope.project else "") + _line(record.candidate.text)


def load(path: Path | None = None, project: str = "") -> Loaded:
    """拼好放进 system prompt 的那一段。放不下的整条不要：截断可能把「不要」截没了。"""
    lines: list[str] = []
    rules: list[str] = []
    used = skipped = 0
    for record in entries(path, project):
        line = f"- {shown(record)}"
        if used + len(line) > BUDGET:
            skipped += 1
            continue
        lines.append(line)
        if record.candidate.kind in RULE_KINDS:
            rules.append(line)
        used += len(line)
    return Loaded(LEAD + "\n".join(lines) if lines else "", len(lines), skipped,
                  RULES_LEAD + "\n".join(rules) if rules else "", used)


def overflow(text: str) -> int:
    """这一条超出单条上限多少字；没超是 0。"""
    return max(0, len(_line(text)) - ENTRY_CAP)


def add(text: str, *, source: str, path: Path | None = None, kind: str = "preference",
        project: str = "", replaces: Sequence[str] = (), visible: str = "") -> MemoryRecord:
    """用户确认要记的一句话，直接生效。调用方负责让用户看过原文。

    `project` 非空时只在那个项目的会话里载入。`replaces` 是要被这一条顶替的旧记忆
    （照抄原文，带不带项目标记都认）：合并、改短、改类别都靠它，新的记成之后旧的才删，
    中途失败不会两头落空。`visible` 是这场会话所在的项目：查重和找旧条目时把它名下的
    也算上，这样一条项目记忆可以被改记成全局的，反过来也行。

    不合适的抛 ValueError。像密钥的不收：记忆每场都会发给模型供应商。
    """
    from .term import redact

    text = _line(text)
    if not text:
        raise ValueError("没有内容")
    if kind not in KINDS:
        raise ValueError(f"类别只能是 {'、'.join(KINDS)}")
    if len(text) > ENTRY_CAP:
        raise ValueError(f"太长了（{len(text)} 字，上限 {ENTRY_CAP}）；记忆每场都会带上，请写短一点")
    if redact(text) != text:
        raise ValueError("里面像是有密钥或密码。记忆每场会话都会发给模型，不要存凭据")
    current = entries(path, visible or project)
    retired: list[MemoryRecord] = []
    for old in replaces:
        wanted = _line(str(old)).removeprefix(PROJECT_TAG.strip()).strip()
        match = next((record for record in current
                      if record not in retired and _line(record.candidate.text) == wanted), None)
        if match is None:
            raise ValueError(f"没有这条可替换：{wanted[:40]}（要照抄现有记忆的原文）")
        retired.append(match)
    if any(_line(record.candidate.text) == text for record in current if record not in retired):
        raise ValueError("已经记过了")
    store, scope = MemoryStore(path or default_path()), MemoryScope(local_owner(), project)
    record = store.propose(scope, MemoryCandidate(
        key=f"note-{uuid.uuid4().hex[:12]}", text=text, kind=kind, source_ref=source, evidence=text))
    record = store.accept(scope, record.id, reviewer=local_owner())
    for old in retired:
        store.forget(old.scope, old.candidate.key)
    return record


def forget(number: int, path: Path | None = None, project: str = "") -> str:
    """按 `entries()` 里的序号（从 1 数）删掉一条，返回它的内容。"""
    records = entries(path, project)
    if not 1 <= number <= len(records):
        raise ValueError(f"没有第 {number} 条（共 {len(records)} 条）")
    record = records[number - 1]
    MemoryStore(path or default_path()).forget(record.scope, record.candidate.key)
    return _line(record.candidate.text)
