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
"""

from __future__ import annotations

from dataclasses import dataclass
import getpass
import os
from pathlib import Path
import time
import uuid

from .config import user_config_dir
from .memory import MemoryCandidate, MemoryRecord, MemoryScope, MemoryStore

#  越靠前越先占预算。episode 是一次性经历，skill 走技能目录，都不进开场
KINDS = ("preference", "lesson", "fact")
RULE_KINDS = KINDS[:2]
BUDGET = 2_000
ENTRY_CAP = 300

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


@dataclass(frozen=True)
class Loaded:
    text: str = ""
    count: int = 0
    skipped: int = 0  # 超出字数上限、没有载入的条数
    rules: str = ""  # 给子 agent 的那一段


def _line(text: str) -> str:
    return " ".join(text.split())


def entries(path: Path | None = None) -> list[MemoryRecord]:
    """当前有效的个人记忆，按载入顺序。库不存在时返回空，不为了读而建库。"""
    path = path or default_path()
    if not os.path.lexists(path):
        return []
    now = time.time()
    records = [
        record for record in MemoryStore(path).list(MemoryScope(local_owner()), status="active")
        if record.candidate.kind in KINDS
        and (record.candidate.expires_at is None or record.candidate.expires_at > now)
    ]
    return sorted(records, key=lambda record: (KINDS.index(record.candidate.kind), record.created_at))


def load(path: Path | None = None) -> Loaded:
    """拼好放进 system prompt 的那一段。放不下的整条不要：截断可能把「不要」截没了。"""
    lines: list[str] = []
    rules: list[str] = []
    used = skipped = 0
    for record in entries(path):
        line = f"- {_line(record.candidate.text)}"
        if used + len(line) > BUDGET:
            skipped += 1
            continue
        lines.append(line)
        if record.candidate.kind in RULE_KINDS:
            rules.append(line)
        used += len(line)
    return Loaded(LEAD + "\n".join(lines) if lines else "", len(lines), skipped,
                  RULES_LEAD + "\n".join(rules) if rules else "")


def add(text: str, *, source: str, path: Path | None = None) -> MemoryRecord:
    """用户亲口要记的一句话：自己写的就是自己确认的，直接生效。

    不合适的抛 ValueError。像密钥的不收：记忆每场都会发给模型供应商。
    """
    from .term import redact

    text = _line(text)
    if not text:
        raise ValueError("没有内容")
    if len(text) > ENTRY_CAP:
        raise ValueError(f"太长了（{len(text)} 字，上限 {ENTRY_CAP}）；记忆每场都会带上，请写短一点")
    if redact(text) != text:
        raise ValueError("里面像是有密钥或密码。记忆每场会话都会发给模型，不要存凭据")
    if any(_line(record.candidate.text) == text for record in entries(path)):
        raise ValueError("已经记过了")
    store, scope = MemoryStore(path or default_path()), MemoryScope(local_owner())
    record = store.propose(scope, MemoryCandidate(
        key=f"note-{uuid.uuid4().hex[:12]}", text=text, kind="preference", source_ref=source, evidence=text))
    return store.accept(scope, record.id, reviewer=local_owner())


def forget(number: int, path: Path | None = None) -> str:
    """按 `entries()` 里的序号（从 1 数）删掉一条，返回它的内容。"""
    records = entries(path)
    if not 1 <= number <= len(records):
        raise ValueError(f"没有第 {number} 条（共 {len(records)} 条）")
    record = records[number - 1]
    MemoryStore(path or default_path()).forget(record.scope, record.candidate.key)
    return _line(record.candidate.text)
