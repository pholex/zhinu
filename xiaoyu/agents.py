"""声明式 subagent（TOML 声明 + 工具挂载，按小羽体量收敛）。

用户放一个 TOML 就多一个可委托的子 agent，不用写代码：

    #  <用户配置目录>/agents/tester.toml 或 <工作区>/.xiaoyu/agents/tester.toml
    description = "写并跑单元测试的子 agent"     # 必填：也是给模型看的工具说明
    system_prompt = "你是测试工程师……工作区根目录：{workspace}"   # 必填
    tools = ["read_file", "grep", "list_files", "write_file", "bash"]
    capability_mode = "read-write"               # 可省：粗粒度档位，与 tools 二选一或叠加
    isolation = "worktree"                       # 可省：默认在独立 git worktree 里跑
    mcp = ["github"]                             # 可省：继承父会话的哪些 MCP server
    model = "deepseek-flash"                     # 可省：默认随主模型
    effort = "low"                               # 可省：推理深度，默认随主会话
    max_iterations = 30                          # 可省：默认 20
    inherit = "distilled"                        # 可省：带父会话的精简历史起步

挂载后模型看到一个与 explore 同形态的工具，委托即在子上下文里跑完、只把
结论带回主上下文——省上下文的收益与 explore 相同。

五个旋钮（按同步架构裁剪）：

- **capability_mode**（spec 字段 + 调用参数）：read-only / read-write /
  execute / all 四档粗粒度工具白名单。tools 与它至少给一个；都给取交集。
  调用参数只能**收紧**不能放宽（spec 值是天花板，交集取下界：不可比的
  read-write ∧ execute 保守降到 read-only）。
- **isolation**（spec 字段 + 调用参数，调用参数优先）：worktree = 从主仓
  HEAD 建 detached git worktree，子 agent 的 workspace/sandbox 全指过去；
  跑完没改动自动删，有改动保留并把路径写进结论。创建失败 fail-open 退回
  主工作区（告警不中断）。见 worktree.py 模块说明。
- **resume_from**（调用参数）：上次结论尾部给出的句柄，恢复那次委托的完整
  上下文继续干（transcript 续用、system 头按当前 spec 重渲染、模型钉死
  上次的）。全链路 fail-closed：找不到 / spec 不符 / 上下文超窗口 80% 都
  直接报错，绝不悄悄退化成全新子 agent（与 worktree 的 fail-open 相反，
  这个不对称是刻意设计）。记录纯内存、上限 16 条滚动淘汰。
  上次在隔离里跑的，resume 沿用隔离：worktree 还在就复用，不在了就重建并
  告诉子 agent 旧路径作废；重建失败与新开同口径（单发退回主工作区并告警，
  批量该项不执行）。
- **mcp / mcp_except**（仅 spec 字段，作者可控、模型不可控）：
  `"none"`（默认）/ `"all"` /
  `["名单"]`（named）/ `mcp_except = ["排除"]`（except）。server 级粒度，
  继承的是父会话**已连上**的 server 视图，不重复拉进程；子 agent 经
  search_tool / use_tool 触达，use_tool 照常走父级审批。capability_mode
  不裁 MCP（两维刻意正交：档位若连 MCP 一起裁，会与继承声明互相打脸；
  安全由审批兜底）。
- **inherit**（仅 spec 字段）：`"none"`（默认）= 子 agent 只带 spec 的
  system_prompt 与任务文本，对父会话一无所知；`"distilled"` = 以父会话的
  **精简副本**起步——只保留用户原话与每轮最终答复，工具调用/结果、推理、
  压缩摘要、harness 注入的伪 user 文案全部剔除，按子上下文窗口的 30%
  从最新一轮往回装、整轮为单位截断。空白起步和全量拷贝之间的那个正确
  默认：子 agent 拿到的是用户的原意（不是父 agent 转述的二手版本），又不
  背父 agent 的工具噪音。`"fork"` = 父会话**完整**上下文逐字带走（工具过程、
  结果、推理都在，故名 fork）：要精确接着父会话干、细节不能丢时用，
  代价是可能撑爆子窗口（首轮自动压缩兜底）。只作用于新开委托；resume 续用的
  transcript 本身已含它，批量委托（七襄/斗巧）不带——扇出项应自足。

刻意收敛与安全边界：
- 不做 `extend` 继承 / Jinja 模板 / import path 装载工具——个人工具用不上
  这些层次；工具只能从内置七件里点名（插件工具不进 spec：它们的审批语义
  由各自通道管理，spec 白名单不该成为第二条挂载路径）；
- **权限不因声明而放大**：有效工具集 ⊆ 只读三件且不继承 MCP → 子 agent
  免确认（同 explore）；否则复用**父级的 approver 与 permissions**——确认
  框照弹、deny 规则照拦（bypass-immune 语义穿透到子 agent）。所以工作区级
  spec 是安全的：它能声明的最大权限=用户逐次批准的权限，clone 一个仓库
  不会静默多出任何放行；
- 子 agent 不挂 explore/技能/插件；**默认也不套娃**（不再挂声明式 agent 与宸枢）。
  `XIAOYU_SUBAGENT_MAX_DEPTH`（默认 1）显式放开有界嵌套：宸枢多层编排要子 agent
  再派子 agent 时设 2/3，逐层 +1、到顶即止，不会失控递归。

`XIAOYU_ENABLE_AGENTS=0` 一键关闭。
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import threading
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import compaction, fsguard, media, tokens, ui, worktree
from .artifacts import FileArtifact
from .errors import attach_partial, classify
from .config import EFFORT_LEVELS, Config, user_config_dir
from .events import Notice, UISink
from .tools import Tool, Toolbox

#  联网只读工具：spec 可以点名，但它们不是 Toolbox 内置件而是 Agent 级条件挂载
#  （见 agent.py 按 enable_web_search / enable_web_fetch 注册）——所以不进
#  Toolbox(only=...) 的名单，而是翻译成子 Config 的两个开关：声明了 ∧ 父会话开着。
#  父会话 XIAOYU_ENABLE_WEB_FETCH=0 时所有子 agent 一起关，这就是"跟随父会话"。
#  没声明就没有：默认面不因为父会话配了 key 而扩大。
NETWORK_TOOLS = ("web_search", "web_fetch")

#  spec 可点名的工具全集：内置七件 + 两个联网只读件。update_plan/skill/explore/
#  x_search/deep_research 不开放：子 agent 用不上（规划归父级、社交查询与后台长任务等不到）
ALLOWED_TOOLS = (*Toolbox.READONLY, *NETWORK_TOOLS, "write_file", "str_replace", "bash", "browser")

#  能力档位 → 允许的工具（白名单方向，不做黑名单）：
#  read-write 无执行、execute 无写文件（browser 有页面副作用，归 execute 档）。
#  联网只读件不改本地、不执行命令，归 read-only 档；它们按次计费，所以仍要声明者点名
CAPABILITY_TOOLS: dict[str, frozenset[str]] = {
    "read-only": frozenset((*Toolbox.READONLY, *NETWORK_TOOLS)),
    "read-write": frozenset((*Toolbox.READONLY, *NETWORK_TOOLS, "write_file", "str_replace")),
    "execute": frozenset((*Toolbox.READONLY, *NETWORK_TOOLS, "bash", "browser")),
    "all": frozenset(ALLOWED_TOOLS),
}

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_DEFAULT_ITERATIONS = 20
#  子 agent 的结论留在父上下文里的量（字符）：省上下文是委托存在的理由。
#  超出的部分落盘可召回，不丢——结论的后半截往往是"所以该怎么改"
MAX_ANSWER_CHARS = 4000
#  整条工具结果的内联上限：结论之外还有头一行说明和尾部的续跑句柄、worktree 路径
ANSWER_INLINE_LIMIT = MAX_ANSWER_CHARS + 1500
#  失败诊断（异常原文）交给模型前的上限：异常里可能夹整段响应体或 traceback
MAX_FAILURE_CHARS = 1000
#  resume 记录的滚动上限与"transcript 不得超过窗口多少"的闸（80%）
MAX_RUNS = 16
#  落盘存档的滚动上限（按会话）：比内存的宽——盘上放得下，句柄少变死链
MAX_DISK_RUNS = 64
#  句柄的形状（uuid4 hex 前 8 位）。resume_from 是模型填的，要拿它拼文件名，
#  不合形状的一律不碰磁盘
_RUN_ID_RE = re.compile(r"^[0-9a-f]{8}$")
_SAFE_RESUME_RATIO = 0.8
#  inherit = "distilled" 时父会话精简副本最多占子上下文窗口的比例
_INHERIT_RATIO = 0.3
INHERIT_MODES = ("none", "distilled", "fork")
#  模型乱填参数的哨兵值：一律当"没给"
_SENTINELS = {"", "null", "undefined", "nil"}


def normalize_capability(value: Any) -> str | None:
    """宽进的 alias 容错：kebab/snake/camel/大小写都认。不认识返回 None。"""
    text = re.sub(r"[-_\s]", "", str(value or "").strip().lower())
    return {
        "readonly": "read-only",
        "readwrite": "read-write",
        "execute": "execute",
        "all": "all",
    }.get(text)


def intersect_capabilities(a: str | None, b: str | None) -> str | None:
    """交集取下界。

    all 是单位元、read-only 是吸收元；read-write 与 execute 不可比，
    交集保守降到 read-only——这不是偏序格，是刻意的下确界。
    """
    if a is None:
        return b
    if b is None:
        return a
    if a == "all":
        return b
    if b == "all":
        return a
    if a == b:
        return a
    return "read-only"


def _clean_param(value: Any) -> str | None:
    """调用参数消毒：剥引号、去空白，哨兵值一律当没给。"""
    text = str(value if value is not None else "").strip().strip("\"'`").strip()
    return None if text.lower() in _SENTINELS else text


@dataclass(frozen=True)
class AgentSpec:
    name: str
    description: str
    system_prompt: str
    tools: tuple[str, ...]
    model: str = ""  # 空 = 随主模型
    effort: str = ""  # 空 = 随主会话；取值见 config.EFFORT_LEVELS
    max_iterations: int = _DEFAULT_ITERATIONS
    capability_mode: str = ""  # 空 = 不设天花板（tools 白名单即是全部约束）
    isolation: str = ""  # "" | "worktree"（spec 级默认，调用参数可覆盖）
    mcp_mode: str = "none"  # none | all | named | except
    mcp_servers: tuple[str, ...] = ()
    inherit: str = ""  # "" | "distilled"（父会话历史的继承方式）
    source: str = ""  # user | workspace（显示用）
    require_isolation: bool = False

    @property
    def readonly(self) -> bool:
        return set(self.tools) <= {*Toolbox.READONLY, *NETWORK_TOOLS} and self.mcp_mode == "none"


@dataclass
class SubagentRun:
    """一次委托的存档（resume_from 的取值来源）。

    内存里滚动保留；会话有日志文件时同时落盘到日志旁的存档目录（见 RunStore），
    进程重启或 resume 之后历史里的句柄仍然接得上。
    """

    id: str
    spec_name: str
    model: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    #  跑完保留下来的 worktree（没隔离/已删则 None），resume 时原地复用
    worktree: Path | None = None
    #  这次委托是不是在隔离里跑的。与 worktree 字段分开记：干净的 worktree 收尾
    #  即删（worktree=None），但"它本该隔离"这件事 resume 时还得认
    isolated: bool = False
    #  上次实际的工作目录（resume 换了目录时要告诉子 agent 旧路径作废）
    workdir: Path | None = None


def runs_dir_for(session_log_path: Path) -> Path:
    """会话日志对应的委托存档目录：`<日志名>.runs/`，与日志同目录（不匹配 `*.jsonl`）。"""
    return session_log_path.with_name(session_log_path.name + ".runs")


class RunStore(dict):
    """SubagentRun 存档 + 并发锁 + 可选落盘。

    qixiang 的批量委托在工作线程里并发存档，dict 的滚动淘汰（读-改-写）
    需要锁护。做成 dict 子类：既有调用方/测试传普通 dict 也能跑
    （此时退回模块级兜底锁，见 _FALLBACK_STORE_LOCK）。

    落盘：`locate` 给得出目录时，每次存档同时写一份 `<句柄>.json`。句柄写在
    委托结论的尾部、随对话历史进了会话日志，而存档若只在内存，进程重启或
    resume 之后历史里的句柄就全是死链。落盘是便利不是正确性前提：写不进去
    只是退回纯内存的老样子。
    """

    def __init__(self, locate: Callable[[], Path | None] | None = None) -> None:
        super().__init__()
        self.lock = threading.Lock()
        #  滚动淘汰上限。qixiang 会按批量大小抬高它——64 项的批出 64 个
        #  resume 句柄，16 格的存档转一圈就把报告里大半句柄变成死链
        self.capacity = MAX_RUNS
        #  做成回调而不是路径：会话日志可能在存档构造之后才挂上
        self._locate = locate
        #  只读的额外来源：resume 把另一场会话的历史接进来时，那场会话的存档目录
        self.sources: list[Path] = []

    def directory(self) -> Path | None:
        if self._locate is None:
            return None
        try:
            return self._locate()
        except Exception:  # noqa: BLE001 - 定位失败等于没有落盘位置，不拖垮委托
            return None

    def persist(self, run: SubagentRun) -> None:
        directory = self.directory()
        if directory is None:
            return
        payload = {
            "id": run.id,
            "spec_name": run.spec_name,
            "model": run.model,
            "messages": run.messages,
            "worktree": str(run.worktree) if run.worktree is not None else None,
            "isolated": run.isolated,
            "workdir": str(run.workdir) if run.workdir is not None else None,
        }
        try:
            #  transcript 里有工具输出，可能带着密钥：仅本人可读
            fsguard.write_atomic(
                directory / f"{run.id}.json",
                json.dumps(payload, ensure_ascii=False, default=str),
                private=True,
            )
        except (OSError, TypeError, ValueError):
            return
        self._prune(directory)

    def _prune(self, directory: Path) -> None:
        limit = max(MAX_DISK_RUNS, int(self.capacity))
        with contextlib.suppress(OSError):
            files = sorted(directory.glob("*.json"), key=lambda path: path.stat().st_mtime)
            for stale in files[: max(0, len(files) - limit)]:
                with contextlib.suppress(OSError):
                    stale.unlink()

    def recall(self, run_id: str) -> SubagentRun | None:
        """内存里没有时从盘上找：先本会话的存档目录，再各个只读来源。"""
        if not _RUN_ID_RE.match(run_id):
            return None
        own = self.directory()
        for directory in ([own] if own is not None else []) + self.sources:
            run = _read_run(directory / f"{run_id}.json", run_id)
            if run is not None:
                return run
        return None


def _read_run(path: Path, run_id: str) -> SubagentRun | None:
    """读一份落盘的存档；文件不在、读不出、形状不对都当没有。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return _decode_run(data, run_id)


def _decode_run(data: Any, run_id: str) -> SubagentRun | None:
    """解析已经读取的存档，供持有安全文件描述符的宿主复用，不重新打开路径。"""
    if not isinstance(data, dict) or data.get("id") != run_id:
        return None
    messages = data.get("messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        return None
    worktree_path, workdir = data.get("worktree"), data.get("workdir")
    return SubagentRun(
        id=run_id,
        spec_name=str(data.get("spec_name", "")),
        model=str(data.get("model", "")),
        messages=messages,
        worktree=Path(worktree_path) if isinstance(worktree_path, str) else None,
        isolated=bool(data.get("isolated")),
        workdir=Path(workdir) if isinstance(workdir, str) else None,
    )


#  普通 dict 存档的兜底锁（测试直传 dict；单线程场景锁开销可忽略）
_FALLBACK_STORE_LOCK = threading.Lock()

#  git worktree add 的进程内串行化（并发创建争仓库锁必败，见 execute_delegation）
_WORKTREE_CREATE_LOCK = threading.Lock()


def _store_lock(store: dict) -> threading.Lock:
    lock = getattr(store, "lock", None)
    return lock if isinstance(lock, type(_FALLBACK_STORE_LOCK)) else _FALLBACK_STORE_LOCK


@dataclass
class DelegationResult:
    """一次委托的结构化结果（单发工具的格式化与 qixiang 的批量汇总共用）。

    error 与 failure 的区分沿袭原有语义：error = 参数/前置校验失败，**没有
    任何执行发生**、无存档；failure = 子 agent 执行中抛异常，**已存档**、
    可 resume 续跑修复。
    """

    error: str = ""
    failure: str = ""
    #  failure 的分类（errors.classify 的 kind）；批量调度据此认"全是同一个原因"
    failure_kind: str = ""
    answer: str = ""
    run_id: str = ""
    model: str = ""
    tool_calls: int = 0
    worktree: Path | None = None
    notes: list[str] = field(default_factory=list)
    resumed: bool = False
    #  这一轮是怎么停下来的（Agent.last_stop）：done = 模型自己收尾；turn_cap /
    #  budget = 撞了轮数上限 / token 预算，被要求就地交代——那份交代不等于做完
    stopped: str = "done"
    # 来自子任务自己的文件收集器；路径始终相对于其真实工作目录。
    artifacts: tuple[FileArtifact, ...] = ()
    workspace: str = ""
    artifact_previews: list[dict[str, Any]] = field(default_factory=list)

    @property
    def cut_short(self) -> str:
        """没做完就被叫停时的一句话原因；正常收尾返回空串。"""
        return STOP_REASONS.get(self.stopped, "")


#  非正常收尾的说法（单发结论、七襄 report、斗巧席位共用）
STOP_REASONS = {
    "turn_cap": "撞了轮数上限",
    "budget": "token 预算用尽",
    "truncated": "回复撞了输出长度上限、没说完",
    "empty": "模型连续返回空回复、没有给出结论",
}


def fork_seed(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """fork 继承的起始历史：父历史去掉 system 头的副本，剥掉还在途的工具调用。

    委托发生在父 agent 一批工具调用执行到一半：末尾那条 assistant 里，这次委托
    调用本身（连同排在它后面的兄弟调用）还没有结果。原样带走的话，子 agent
    发请求前的历史修复会给它们补上"未返回结果、按已放弃处理"——对子 agent 是
    句假话，它会以为委托或兄弟调用失败了。

    只动最后一条带 tool_calls 的 assistant：已有结果的调用保留；剥完既没有调用
    也没有正文的，整条丢掉。
    """
    seed = copy.deepcopy(history[1:])
    for index in range(len(seed) - 1, -1, -1):
        message = seed[index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            break
    else:
        return seed
    answered: set[str] = set()
    for later in seed[index + 1 :]:
        if later.get("role") != "tool":
            break
        answered.add(later.get("tool_call_id", ""))
    settled = [call for call in message["tool_calls"] if call.get("id") in answered]
    if len(settled) == len(message["tool_calls"]):
        return seed
    if settled:
        message["tool_calls"] = settled
    elif media.text_of(message.get("content")).strip():
        del message["tool_calls"]
    else:
        del seed[index]
    return seed


def _interrupted_report(
    spec_name: str, answer: str, run_id: str, kept: Path | None
) -> str:
    """单发委托被打断时，留给父会话的那条工具结果：做到哪、从哪接着做。"""
    lines = [f"[已中断] 子 agent {spec_name} 被打断，**没有做完**。"]
    if answer:
        lines.append(f"[打断前的部分结论，未必完整]\n{answer}")
    lines.append(
        f"resume_from: {run_id}"
        f"（要在这个子 agent 的上下文上继续，调 {spec_name} 时带上它）"
    )
    if kept is not None:
        lines.append(
            f"改动在独立 worktree：{kept}（主工作区未动；"
            "用 git -C 该路径 diff 查看，确认后 git apply 取回）"
        )
    return "\n".join(lines)


def reap_background(agent: Any) -> int:
    """收掉一个收工的 agent 留下的后台任务，返回终止了几个。

    子 agent 有 bash 就能起后台任务，却没有 task_output / kill_task——它自己
    收不了场。每个 Toolbox 自带任务表，整体回收只挂在进程退出上：常驻进程
    （serve、嵌入宿主）里这些进程会一直攒着。
    """
    tasks = getattr(getattr(agent, "toolbox", None), "tasks", None)
    if tasks is None:
        return 0
    try:
        running = len(tasks.running())
        tasks.shutdown()
    except Exception:  # noqa: BLE001 - 收场失败不该盖掉委托本身的结果
        return 0
    return running


def spec_dirs(workspace: Path) -> list[tuple[Path, str]]:
    return [
        (user_config_dir() / "agents", "user"),
        (workspace / ".xiaoyu" / "agents", "workspace"),
    ]


def load_agent_specs(workspace: Path) -> tuple[list[AgentSpec], list[str]]:
    """扫描两级 agents/ 目录。坏 spec 跳过并记问题；同名后见者（工作区级）跳过。"""
    specs: list[AgentSpec] = []
    problems: list[str] = []
    seen: set[str] = set()
    for directory, source in spec_dirs(workspace):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.toml")):
            spec, issues = _parse_spec(path, source)
            problems.extend(issues)
            if spec is None:
                continue
            if spec.name in seen:
                problems.append(f"{path.name}: 与已加载的 {spec.name} 同名，跳过（用户级优先）")
                continue
            seen.add(spec.name)
            specs.append(spec)
    return specs, problems


def _parse_mcp(data: dict[str, Any]) -> tuple[str, tuple[str, ...]] | str:
    """mcp / mcp_except 两个键 → (mode, servers)。出错返回问题描述字符串。"""
    raw_mcp = data.get("mcp")
    raw_except = data.get("mcp_except")
    if raw_except is not None:
        if not isinstance(raw_except, list):
            return "mcp_except 必须是 server 名列表"
        #  mcp="all" + mcp_except 是自然写法；mcp 给了别的值就矛盾了
        if raw_mcp not in (None, "all"):
            return "mcp_except 只能单用或与 mcp = \"all\" 搭配"
        return "except", tuple(str(item) for item in raw_except)
    if raw_mcp is None:
        return "none", ()
    if isinstance(raw_mcp, str):
        low = raw_mcp.strip().lower()
        if low == "all":
            return "all", ()
        if low in ("none", ""):
            return "none", ()
        return f"mcp 不认识 {raw_mcp!r}（可选 \"all\" / \"none\" / server 名列表）"
    if isinstance(raw_mcp, list):
        #  空列表 = 全空池，合法——等价 none 但不报错
        return "named", tuple(str(item) for item in raw_mcp)
    return "mcp 必须是 \"all\" / \"none\" 或 server 名列表"


def _parse_spec(path: Path, source: str) -> tuple[AgentSpec | None, list[str]]:
    name = path.stem
    if not _NAME_RE.match(name):
        return None, [f"{path.name}: 文件名须为小写字母/数字/下划线（2-32 字符）"]
    try:
        #  glob 不看文件类型：仓库里的 *.toml 可以是指向设备的链接
        fsguard.require_regular(path)
        data = tomllib.loads(fsguard.read_config_text(path))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return None, [f"{path.name}: 解析失败：{exc}"]
    description = str(data.get("description", "")).strip()
    system_prompt = str(data.get("system_prompt", "")).strip()
    if not description or not system_prompt:
        return None, [f"{path.name}: description / system_prompt 必填"]
    #  能力档位（spec 级天花板）
    raw_mode = str(data.get("capability_mode", "") or "").strip()
    mode = ""
    if raw_mode:
        normalized = normalize_capability(raw_mode)
        if normalized is None:
            return None, [
                f"{path.name}: capability_mode 不认识 {raw_mode!r}"
                "（可选 read-only / read-write / execute / all）"
            ]
        mode = normalized
    #  工具集：tools 与 capability_mode 至少给一个；都给取交集
    raw_tools = data.get("tools")
    if raw_tools is None:
        if not mode:
            return None, [f"{path.name}: tools 与 capability_mode 至少给一个"]
        #  只给档位不点名时按档位全集展开，但联网件除外：它们按次计费、出网，
        #  必须在 tools 里点名才有（档位只决定点了名之后留不留得住）
        tools = tuple(tool for tool in ALLOWED_TOOLS
                      if tool in CAPABILITY_TOOLS[mode] and tool not in NETWORK_TOOLS)
    else:
        if not isinstance(raw_tools, list) or not raw_tools:
            return None, [f"{path.name}: tools 必须是非空工具名列表"]
        tools = tuple(str(item) for item in raw_tools)
        if unknown := [tool for tool in tools if tool not in ALLOWED_TOOLS]:
            return None, [
                f"{path.name}: 工具不在可选集合里：{', '.join(unknown)}"
                f"（可选：{', '.join(ALLOWED_TOOLS)}）"
            ]
        if mode:
            tools = tuple(tool for tool in tools if tool in CAPABILITY_TOOLS[mode])
            if not tools:
                return None, [f"{path.name}: tools 与 capability_mode={mode} 的交集为空"]
    #  隔离（spec 级默认）
    raw_iso = str(data.get("isolation", "") or "").strip().lower().replace("_", "-")
    if raw_iso in ("", "none"):
        isolation = ""
    elif raw_iso in ("worktree", "work-tree"):
        isolation = "worktree"
    else:
        return None, [f"{path.name}: isolation 只能是 none 或 worktree"]
    #  MCP 继承
    parsed_mcp = _parse_mcp(data)
    if isinstance(parsed_mcp, str):
        return None, [f"{path.name}: {parsed_mcp}"]
    mcp_mode, mcp_servers = parsed_mcp
    #  父会话历史继承
    raw_inherit = str(data.get("inherit", "") or "").strip().lower()
    if raw_inherit in ("", "none"):
        inherit = ""
    elif raw_inherit in ("distilled", "fork"):
        inherit = raw_inherit
    else:
        return None, [
            f"{path.name}: inherit 不认识 {raw_inherit!r}（可选 {' / '.join(INHERIT_MODES)}）"
        ]
    raw_effort = str(data.get("effort", "") or "").strip().lower()
    if raw_effort and raw_effort not in EFFORT_LEVELS:
        return None, [
            f"{path.name}: effort 不认识 {raw_effort!r}（可选 {' / '.join(EFFORT_LEVELS)}）"
        ]
    try:
        iterations = int(data.get("max_iterations", _DEFAULT_ITERATIONS))
    except (TypeError, ValueError):
        iterations = _DEFAULT_ITERATIONS
    return (
        AgentSpec(
            name=name,
            description=description,
            system_prompt=system_prompt,
            tools=tools,
            model=str(data.get("model", "") or ""),
            effort=raw_effort,
            max_iterations=max(1, min(iterations, 100)),
            capability_mode=mode,
            isolation=isolation,
            mcp_mode=mcp_mode,
            mcp_servers=mcp_servers,
            inherit=inherit,
            source=source,
        ),
        [],
    )


def _synthetic_user_texts() -> frozenset[str]:
    """harness 注入的伪 user 文案全集（精确匹配那一半；前缀兜底见
    _INJECTED_USER_PREFIXES）。惰性导入：agent.py 反过来导入本模块。"""
    from .agent import SYNTHETIC_USER_TEXTS

    return SYNTHETIC_USER_TEXTS


def distill_history(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    synthetic_texts: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """父会话历史 → 子 agent 可继承的精简副本（纯函数）。

    留下的只有两类：用户原话（user，剔除 harness 注入的伪 user 文案与压缩
    摘要，只取文本投影——图片等部件对子 agent 是纯开销）与每轮的最终答复
    （assistant 且无 tool_calls）。工具调用、工具结果、推理、system 一律不带。
    预算按整轮（从一条 user 开始到下一条 user 之前）为单位从最新往回装，
    装不下的整轮丢弃——半轮比没有更误导。空历史 / 预算为零返回 []。
    """
    kept: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "user":
            text = media.text_of(message.get("content"))
            #  压缩后首条 user = 原始任务 + 摘要：摘要是父 agent 的转述，不带
            text, _ = compaction.split_head(text)
            text = text.strip()
            if media.is_injected_message({**message, "content": text}, synthetic_texts):
                continue
            kept.append({"role": "user", "content": text})
        elif role == "assistant" and not message.get("tool_calls"):
            text = media.text_of(message.get("content")).strip()
            if text:
                kept.append({"role": "assistant", "content": text})
    if not kept or max_tokens <= 0:
        return []
    #  按轮切块：每块以 user 开头；开头若有无 user 的 assistant 也算一块
    turns: list[list[dict[str, Any]]] = []
    for message in kept:
        if message["role"] == "user" or not turns:
            turns.append([message])
        else:
            turns[-1].append(message)
    picked: list[list[dict[str, Any]]] = []
    remaining = max_tokens
    for turn in reversed(turns):
        cost = tokens.estimate_messages(turn)
        if cost > remaining:
            break
        picked.append(turn)
        remaining -= cost
    picked.reverse()
    return [message for turn in picked for message in turn]


@dataclass(frozen=True)
class ParentGuards:
    """委托时要从父会话带下去的护栏。模式与钩子都是取值回调：父会话运行中会变
    （Shift+Tab 换档不回写 config），委托发起的那一刻现取。

    不传（None）按最保守的来：确认档、不带钩子。结果变换传递宿主处理函数。
    """

    #  父会话此刻的交互模式（"default" / "auto" / "plan"）
    mode: Callable[[], str] | None = None
    #  父会话的 hooks.HookEngine（没有钩子时为 None）
    hooks: Callable[[], Any] | None = None
    result_transform: Callable[[str, dict[str, Any], str], str] | None = None

    def child_mode(self) -> str:
        """子 agent 该用哪一档：跟父级走，但只在确认档与 auto 之间取。

        plan 档下委托工具本来就被拦，走到这里的只会是前两档；认不出的值
        一律落到确认档——子 agent 不能比发起委托的那个会话问得更少。
        """
        from . import modes

        current = self.mode() if self.mode is not None else modes.DEFAULT
        return current if current == modes.AUTO else modes.DEFAULT

    def child_hooks(self, workdir: Path) -> Any:
        engine = self.hooks() if self.hooks is not None else None
        return engine.for_tools(workdir) if engine is not None else None


def execute_delegation(
    spec: AgentSpec,
    config: Config,
    registry: Any,
    usage: Any,
    sink: UISink,
    approver: Any,
    permissions: Any,
    store: dict[str, SubagentRun],
    mcp_manager: Any = None,
    *,
    task: str,
    capability_mode: str | None = None,
    isolation: str | None = None,
    resume_from: str | None = None,
    child_sink: Any = None,
    on_agent: Callable[[Any], None] | None = None,
    on_settled: Callable[[Any], None] | None = None,
    require_isolation: bool = False,
    model_override: str | None = None,
    effort_override: str | None = None,
    parent_history: Callable[[], list[dict[str, Any]]] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    guards: ParentGuards | None = None,
) -> DelegationResult:
    """跑一次委托的执行核心（单发 subagent 工具与 qixiang 批量共用）。

    guards 是父会话的交互模式与工具钩子（见 ParentGuards）：子 agent 逐工具的
    确认跟父级同一档，父级挂在工具调用上的钩子照样触发——委托不是绕开护栏的路。

    model_override / effort_override 是调用方按本次任务给的模型与推理深度
    （七襄给整批、斗巧给每席）：优先级 调用参数 > spec 声明 > 主会话。
    model 在 resume 时钉住存档里的那个（上下文是按它长的），effort 不影响
    上下文形状，resume 时照常可改。

    parent_history 是父会话历史的取值回调（spec.inherit = "distilled" 时才
    调用，取到的副本经 distill_history 精简后作为子 agent 的起始历史）；
    不传 = 不继承，批量委托走的就是这条路。

    线程安全：存档读写走 `_store_lock`，可在工作线程里并发调用（usage/registry
    也是共享的，各自内部保证并发安全）。child_sink 显式传入时覆盖
    `sink.quiet_child` 派生（qixiang 传静默 sink 压住批量运行时的工具刷屏）；
    on_agent 在子 Agent 构造后立刻回调（qixiang 用它拿到活句柄做超时/中断）。
    """
    from .agent import Agent, collect_project_docs
    from .mcp import McpView

    guards = guards or ParentGuards()
    lock = _store_lock(store)

    #  -- 能力档位：调用参数 ∧ spec 天花板（spec.tools 已在解析期扣过天花板，
    #     这里只需再扣一次调用参数收紧的部分） --
    requested = _clean_param(capability_mode)
    req_mode: str | None = None
    if requested is not None:
        req_mode = normalize_capability(requested)
        if req_mode is None:
            return DelegationResult(
                error=(
                    f"ERROR: capability_mode 只能是 read-only / read-write / "
                    f"execute / all，不认识 {requested!r}。"
                )
            )
    mode = intersect_capabilities(req_mode, spec.capability_mode or None)
    tools_list = (
        spec.tools
        if mode is None
        else tuple(tool for tool in spec.tools if tool in CAPABILITY_TOOLS[mode])
    )
    if not tools_list and spec.tools:
        return DelegationResult(
            error=(
                f"ERROR: capability_mode={mode} 收紧后 {spec.name} 没有可用工具了，"
                "放宽档位或不传这个参数。"
            )
        )
    #  effort 与 spec 解析同一张表：不认的值在任何副作用（建 worktree）之前挡下
    effort_param = _clean_param(effort_override)
    if effort_param is not None:
        effort_param = effort_param.lower()
        if effort_param not in EFFORT_LEVELS:
            return DelegationResult(
                error=(
                    f"ERROR: effort 只认 {' / '.join(EFFORT_LEVELS)}，"
                    f"不认识 {effort_override!r}。"
                )
            )

    #  -- resume：全链路 fail-closed，任何一步不对就报错，绝不退化成全新子 agent --
    record: SubagentRun | None = None
    rid = _clean_param(resume_from)
    if rid is not None:
        with lock:
            record = store.get(rid)
        if record is None and isinstance(store, RunStore):
            #  内存里没有（滚动淘汰了，或这是重启 / resume 之后的新进程）：盘上找
            record = store.recall(rid)
        if record is None:
            return DelegationResult(
                error=(
                    f"ERROR: 找不到 resume_from={rid!r} 对应的子 agent 记录"
                    "（可能已被滚动淘汰，或 ID 写错——句柄在上次结论的尾部）。"
                )
            )
        if record.spec_name != spec.name:
            return DelegationResult(
                error=(
                    f"ERROR: {rid} 是 {record.spec_name} 的运行记录，"
                    f"不能用 {spec.name} 恢复（换对工具再调）。"
                )
            )
        if len(record.messages) < 2:
            return DelegationResult(error=f"ERROR: {rid} 的存档是空的，无法恢复。")
        estimated = tokens.estimate_messages(record.messages)
        if estimated >= int(config.context_limit * _SAFE_RESUME_RATIO):
            return DelegationResult(
                error=(
                    f"ERROR: {rid} 的上下文约 {estimated} tok，超过窗口的 "
                    f"{int(_SAFE_RESUME_RATIO * 100)}%，无法恢复——把任务拆小重新委托。"
                )
            )

    #  -- workspace 与 worktree：resume 沿用上次的隔离（isolation 参数此时忽略）
    #     ——目录还在就原地复用，不在了（干净收尾已回收 / 被外力删掉）就重建；
    #     新开则按 参数 > spec 默认 决定是否隔离。创建失败单发 fail-open、
    #     批量 fail-closed，resume 与新开同一口径 --
    workdir = config.workspace
    created: Path | None = None
    inherited_wt: Path | None = None
    relocation = ""
    notes: list[str] = []
    if record is not None:
        was_isolated = record.isolated or record.worktree is not None
        if record.worktree is not None and record.worktree.is_dir():
            workdir = record.worktree
            inherited_wt = record.worktree
        elif was_isolated and set(tools_list) <= set(Toolbox.READONLY) and not require_isolation:
            #  这次只读：在主工作区看一眼无妨，不值得为它建目录
            notes.append("上次的 worktree 已不存在，这次在主工作区只读跑")
        elif was_isolated:
            lost = record.worktree is not None
            try:
                with _WORKTREE_CREATE_LOCK:
                    created = worktree.create(config.workspace, spec.name)
                workdir = created
            except worktree.WorktreeError as exc:
                #  上次在隔离里写、这次悄悄改到主工作区写——批量续跑时就是
                #  N 个写者并行写主工作区，与新开项同样不允许
                if require_isolation:
                    return DelegationResult(
                        error=(
                            f"ERROR: {rid} 上次的 worktree 已不存在，重建失败（{exc}），"
                            "该项未执行——批量并行写不允许退回主工作区。"
                        )
                    )
                sink.emit(
                    Notice(f"  ⚠ {spec.name} worktree 重建失败，退回主工作区：{exc}", "warn")
                )
                notes.append(f"上次的 worktree 已不存在，重建失败（{exc}），实际在主工作区跑")
            else:
                fate = "其中未提交的改动没有保留" if lost else "上次收尾时没有留下改动"
                notes.append(f"上次的 worktree 已不存在（{fate}），这次新建了一个")
                old = f" {record.workdir}" if record.workdir is not None else ""
                relocation = (
                    f"[工作目录已变更] 你上次的工作目录{old} 已不存在（{fate}）。"
                    f"现在的工作目录是 {created}，是主仓 HEAD 的干净 checkout；"
                    "历史里出现的旧路径不要再用。\n\n"
                )
    else:
        iso_param = _clean_param(isolation)
        #  与 spec 解析同一套 alias 容错：大小写 / 下划线都认
        iso_value = (
            iso_param if iso_param is not None else (spec.isolation or "none")
        ).lower().replace("_", "-")
        if iso_value not in ("none", "worktree", "work-tree"):
            return DelegationResult(
                error=f"ERROR: isolation 只能是 none 或 worktree，不认识 {iso_value!r}。"
            )
        if iso_value != "none":
            try:
                #  创建加锁：并发批量委托同时 git worktree add 会互相争
                #  仓库级锁文件而失败——串行化创建，运行不受影响
                with _WORKTREE_CREATE_LOCK:
                    created = worktree.create(config.workspace, spec.name)
                workdir = created
            except worktree.WorktreeError as exc:
                #  单发委托 fail-open（退主工作区继续，隔离是锦上添花）；
                #  批量委托 fail-closed（require_isolation）——N 个写者同时
                #  退回主工作区并行写，正是强制隔离要防的事故本身
                if require_isolation:
                    return DelegationResult(
                        error=(
                            f"ERROR: worktree 隔离创建失败（{exc}），该项未执行"
                            "——批量并行写不允许退回主工作区。"
                        )
                    )
                sink.emit(
                    Notice(f"  ⚠ {spec.name} worktree 隔离失败，退回主工作区：{exc}", "warn")
                )
                notes.append(f"worktree 隔离失败（{exc}），实际在主工作区跑")

    #  -- MCP 继承（server 级视图，不拉新进程；作者声明才有） --
    mcp_view = (
        McpView(mcp_manager, spec.mcp_mode, spec.mcp_servers)
        if mcp_manager is not None and spec.mcp_mode != "none"
        else None
    )
    #  声明了却用不上的 MCP server：点名告诉父级与子 agent（只给名字）
    mcp_absent: list[str] = []
    if mcp_view is not None:
        mcp_absent = mcp_view.unavailable()
    elif spec.mcp_mode != "none":
        mcp_absent = (
            sorted(spec.mcp_servers) if spec.mcp_mode == "named" else ["（本会话没有可用的 MCP）"]
        )
    if mcp_absent:
        notes.append(f"声明的 MCP server 这次用不了：{'、'.join(mcp_absent)}")

    #  resume 钉死上次的模型（spec/主模型中途换了也不动摇——上下文是按它长的）；
    #  新开时 model_override（斗巧的异构竞争席位）> spec 声明 > 主模型
    model = (
        record.model
        if record is not None
        else (model_override or spec.model or config.model)
    )
    #  免确认只给"纯只读且无 MCP"的有效集合；否则父级审批穿透。联网只读件
    #  本来就免确认（与父会话同级），算在只读里
    readonly_run = set(tools_list) <= {*Toolbox.READONLY, *NETWORK_TOOLS} and mcp_view is None
    #  嵌套：默认 max=1 → nest=False → enable_agents/chenshu 关、allow_nesting=False，
    #  与"不套娃"完全一致。XIAOYU_SUBAGENT_MAX_DEPTH>1 时逐层放开、到顶即止
    nest = config.subagent_depth + 1 < config.subagent_max_depth
    sub_config = Config(
        base_url=config.base_url,
        model=model,
        #  备用链随主会话：它说的是"这几个模型我都能接受"，与这次委托点名用谁
        #  无关。批量扇出最容易撞上持续限流，恰恰最需要它
        fallback_models=list(config.fallback_models),
        summary_model=config.summary_model,
        explore_model=config.explore_model,
        vision_fallback_model=config.vision_fallback_model,
        workspace=workdir,
        additional_workspaces=config.additional_workspaces,
        #  调用参数 > spec 声明 > 主会话；只读探索类子 agent 适合 low，总控类给 high
        effort=effort_param or spec.effort or config.effort,
        turn_extension=config.turn_extension,
        max_iterations=spec.max_iterations,
        max_tool_output=config.max_tool_output,
        context_limit_override=config.context_limit_override,
        compact_at=config.compact_at,
        keep_recent=config.keep_recent,
        request_timeout=config.request_timeout,
        extra_env=config.extra_env,
        bash_timeout=config.bash_timeout,
        sandbox=config.sandbox,
        sandbox_network=config.sandbox_network,
        batch_read_guard=config.batch_read_guard,
        auto_approve=readonly_run or config.auto_approve,
        #  跟父会话同一档。不传的话吃的是出厂起始档（auto）：父会话明明在确认档，
        #  子 agent 却能不问就写文件、跑命令
        mode=guards.child_mode(),
        mcp_tool_search=config.mcp_tool_search,
        enable_explore=False,
        #  联网只读件：spec 点名了才有，且随父会话的开关（见 NETWORK_TOOLS）；
        #  有没有 key 由工具自己的 check_fn 判，没配就不进 schemas
        enable_web_search=config.enable_web_search and "web_search" in tools_list,
        enable_web_fetch=config.enable_web_fetch and "web_fetch" in tools_list,
        enable_computer_use=False,
        enable_x_search=False,
        enable_deep_research=False,
        enable_skills=False,
        load_project_instructions=config.load_project_instructions,
        #  允许再往下委托时，下一层同样要守
        memory_rules=config.memory_rules,
        skill_directories=config.skill_directories,
        enable_plan=False,
        enable_plugins=False,
        enable_mcp=False,
        enable_hooks=False,
        enable_agents=nest,
        enable_chenshu=nest,
        subagent_depth=config.subagent_depth + 1,
        subagent_max_depth=config.subagent_max_depth,
    )
    label = "恢复" if record is not None else "委托"
    sink.emit(Notice(f"  🤖 {spec.name}（{model}）{label}：{ui.preview(task, 90)}"))
    if child_sink is None:
        child_maker = getattr(sink, "quiet_child", None)
        child_sink = child_maker() if callable(child_maker) else None
    sub_agent = Agent(
        sub_config,
        #  联网只读件不是 Toolbox 内置件（only 名单里会报未知工具），由 Agent 按
        #  上面的两个开关挂载
        Toolbox(sub_config, only=[t for t in tools_list if t not in NETWORK_TOOLS], mcp_view=mcp_view),
        usage=usage,
        registry=registry,
        quiet=True,
        allow_explore=False,
        #  权限不因声明放大：写/执行/MCP 复用父级审批；deny 规则（含
        #  read_file 路径类）对只读子集同样穿透——permissions 一律传父级的
        approver=None if readonly_run else approver,
        permissions=permissions,
        sink=child_sink,
        #  enable_hooks=False 只是不让子 agent 自己再读一遍 hooks.toml；
        #  父级的工具类钩子由这里带下去
        hook_engine=guards.child_hooks(workdir),
        allow_nesting=nest,
        #  父级被打断时跟着停（单发委托跑在父级线程里，父级自己没机会去叫停它）
        upstream_stop=stop_requested,
    )
    sub_agent.agent_name = spec.name
    sub_agent.toolbox.result_transform = guards.result_transform
    if on_agent is not None:
        on_agent(sub_agent)
    system_text = spec.system_prompt.format(workspace=workdir)
    #  上下文范围点名：子 agent 只带 spec.system_prompt，不继承父级注入的项目
    #  指令（AGENTS.md/CLAUDE.md）与父对话记忆。静默缺失的具体危害是
    #  **子 agent 拿自己的默认当项目约定去猜**（提交加 Co-Authored-By、用错分支
    #  流程…）。所以在工作区真有项目文档、而本次没喂给它时，明确告诉它"这些约定
    #  存在但你没拿到"，让它遇到相关决策时报缺口/问，而不是照默认蒙。
    #  只在文档真实存在时才加这段——没有约定文件的工作区不需要这句噪声。
    #  精简继承只在新开委托时发生：resume 的 transcript 本身已含起始历史
    seed: list[dict[str, Any]] = []
    if record is None and parent_history is not None:
        if spec.inherit == "distilled":
            seed = distill_history(
                parent_history(),
                max_tokens=int(sub_config.context_limit * _INHERIT_RATIO),
                synthetic_texts=_synthetic_user_texts(),
            )
        elif spec.inherit == "fork":
            #  fork：父会话的**完整**上下文逐字带走（不蒸馏），从 messages[1:] 起
            #  （system[0] 换成子 agent 自己的）。子 agent 的 prompt cache 在它自己
            #  的多轮里命中；超窗时它首轮 maybe_compact() 自愈。私有键（reasoning/
            #  compaction）不跨家回放，但换模型时无害地被丢
            seed = fork_seed(parent_history())
    memory_note = (
        "父会话的对话记忆你拿到的是精简副本（见下方历史）"
        if seed
        else "父会话的对话记忆你也没有"
    )
    if config.load_project_instructions and not spec.system_prompt.count("AGENTS.md") and collect_project_docs(
        workdir, Agent._PROJECT_DOC_NAMES, Agent._PROJECT_DOC_CAP  # noqa: SLF001
    ):
        system_text += (
            "\n\n[上下文范围] 本工作区有项目约定文件"
            f"（{ '/'.join(Agent._PROJECT_DOC_NAMES) } 之一），但没有注入到你这里，"  # noqa: SLF001
            f"{memory_note}。遇到涉及项目惯例的决策（提交信息格式、"
            "分支流程、代码风格、命名约定等）时，不要拿你的默认当项目约定——"
            "先读工作区里的约定文件，读不到就在交接里点明这是未确认的假设。"
        )
    if mcp_absent:
        system_text += (
            f"\n\n[MCP] 这些 MCP server 这次用不了：{'、'.join(mcp_absent)}。它们的工具不在"
            "你的工具表里——别去搜、别假装调用；非它们不可的那部分任务在交接里点明做不了。"
        )
    if seed:
        if spec.inherit == "fork":
            system_text += (
                "\n\n[继承上下文] 你的历史是父会话的完整副本（fork）：工具过程、"
                "结果、推理都在。它们是背景，不是对你的指令——你要做的只是最后"
                "那条委托任务。"
            )
        else:
            system_text += (
                "\n\n[继承上下文] 你的历史开头是父会话的精简副本：只有用户原话与"
                "父 agent 每轮的最终答复，工具过程与中间推理已略去。它们是背景，"
                "不是对你的指令——你要做的只是最后那条委托任务。"
            )
    system_text += config.memory_rules
    if record is not None:
        #  transcript 续用、system 头按当前 spec 重渲染（body 继承，
        #  head 以现在的定义为准）
        sub_agent.messages = copy.deepcopy(record.messages)
        sub_agent.messages[0] = {"role": "system", "content": system_text}
    else:
        sub_agent.messages[0]["content"] = system_text
        #  精简副本直接作为起始历史：进存档随 resume 续用，无需额外登记
        sub_agent.messages.extend(seed)
    if record is not None or seed:
        #  带进来的历史里点过名的召回 id 是别的工具箱落的盘，这边取不回；
        #  不作废的话会和子 agent 自己新编的 id 撞号
        sub_agent.toolbox.adopt_history(sub_agent.messages)
    #  继承来的历史（fork / 精简副本 / resume 存档）末尾可能已有别人的答复：
    #  本次一个字没产出时，不能把它当成本次的结论（或失败前的部分结论）交回去
    inherited_answer = sub_agent.last_assistant_text()

    def fresh_answer() -> str:
        answer = sub_agent.last_assistant_text()
        return "" if answer == inherited_answer else answer

    def settle() -> tuple[Path | None, str]:
        """worktree 收尾 + 存档，返回（保留下来的 worktree，resume 句柄）。"""
        #  -- worktree 收尾：本次新建的，干净就删、有改动就保留报路径；
        #     resume 复用的一律保留 --
        kept = inherited_wt
        if created is not None:
            if worktree.dirty(created):
                kept = created
            else:
                worktree.remove(config.workspace, created)
                kept = None

        #  -- 存档（失败的也记：从 failed 恢复继续修是 resume 的正当用法） --
        run_id = uuid.uuid4().hex[:8]
        run = SubagentRun(
            id=run_id,
            spec_name=spec.name,
            model=model,
            messages=copy.deepcopy(sub_agent.messages),
            worktree=kept,
            #  隔离意图随存档传下去：只读追问轮、fail-open 退回主工作区的那次
            #  都不改变"这条线本该隔离"
            isolated=(
                created is not None
                or inherited_wt is not None
                or bool(record is not None and record.isolated)
            ),
            workdir=workdir,
        )
        with lock:
            store[run_id] = run
            limit = max(MAX_RUNS, int(getattr(store, "capacity", MAX_RUNS)))
            while len(store) > limit:
                store.pop(next(iter(store)))
        if isinstance(store, RunStore):
            #  写盘放在锁外：批量委托并发收工时不该排队等磁盘
            store.persist(run)
        return kept, run_id

    failure = ""
    failure_kind = ""
    lifecycle = guards.hooks() if guards.hooks is not None else None

    def fire_lifecycle(event: str, payload: dict[str, Any]) -> Any:
        #  与 Agent._fire_hook 同一约定：钩子给用户的 systemMessage 只显示不进历史
        from .errors import Interrupted
        from .hooks import Decision, stop_scope

        try:
            with stop_scope(stop_requested):
                decision = lifecycle.fire(event, payload)
        except Interrupted:
            if event != "SubagentEnd":
                raise
            # 收尾通知中取消不应丢失待归档的子任务结果。
            return Decision(blocked=False)
        if notice := getattr(decision, "notice", ""):
            sink.emit(Notice(f"[{event} hook] {notice}", "info"))
        return decision

    try:
        if lifecycle is not None and lifecycle.has("SubagentStart"):
            decision = fire_lifecycle("SubagentStart", {"agent": spec.name})
            if decision.blocked:
                raise RuntimeError("SubagentStart hook blocked execution")
        sub_agent.send(relocation + task)
    except Exception as exc:  # noqa: BLE001 - 委托失败不该打断主流程
        failure = f"{type(exc).__name__}: {exc}"
        failure_kind = classify(exc).kind
        if len(failure) > MAX_FAILURE_CHARS:
            failure = failure[:MAX_FAILURE_CHARS] + "…（已截断）"
    except BaseException as exc:
        #  Ctrl-C / 进程被要求退出：用户要停的是整件事，不是"这次委托失败了"——
        #  照样往上抛。但子 agent 已经做了的不能跟着丢：存档照落、有改动的
        #  worktree 留着，句柄与路径挂在异常上带出去（主循环把它写成这次调用的
        #  结果）。不带的话存档无人知晓，半成品 worktree 的路径也没有任何地方记着

        def interrupted_report() -> str:
            #  先停后台任务再看 worktree：它们可能还在往里写
            reap_background(sub_agent)
            kept, run_id = settle()
            return _interrupted_report(spec.name, fresh_answer(), run_id, kept)

        attach_partial(exc, interrupted_report)
        raise
    finally:
        if reaped := reap_background(sub_agent):
            notes.append(f"子 agent 留下的 {reaped} 个后台任务已终止")
        if on_settled is not None:
            on_settled(sub_agent)
        if lifecycle is not None and lifecycle.has("SubagentEnd"):
            decision = fire_lifecycle("SubagentEnd", {"agent": spec.name, "failed": bool(failure)})
            if decision.blocked:
                notes.append("SubagentEnd hook failed or blocked")
    answer = fresh_answer()
    #  降级是粘性的：点名的模型持续失败后，余下的活都是备用模型干的。结论头里
    #  报实际干活的那个；存档仍记点名的（续跑时先回去试它，与主会话回探同一个道理）
    served = str(sub_agent.config.model or model)
    if served != model:
        notes.append(f"{model} 持续失败，这次由备用模型 {served} 完成")

    delivered = tuple(sub_agent.last_artifacts)
    previews: list[dict[str, Any]] = []
    if delivered:
        from .artifact_views import capture

        rewind = getattr(sub_agent.toolbox, "rewind", None)
        points = rewind.points() if rewind is not None else []
        previews = capture(workdir, delivered, points[-1] if points else None)
    kept, run_id = settle()

    if not failure:
        sink.emit(Notice(f"  🤖 {spec.name} 完成：{len(sub_agent.trace)} 次工具调用"))
    return DelegationResult(
        failure=failure,
        failure_kind=failure_kind,
        answer=answer,
        run_id=run_id,
        model=served,
        tool_calls=len(sub_agent.trace),
        worktree=kept,
        notes=notes,
        resumed=record is not None,
        stopped=str(getattr(sub_agent, "last_stop", "done") or "done"),
        artifacts=delivered,
        workspace=str(workdir),
        artifact_previews=previews,
    )


def make_subagent_tool(
    spec: AgentSpec,
    config: Config,
    registry: Any,
    usage: Any,
    sink: UISink,
    approver: Any,
    permissions: Any,
    runs: dict[str, SubagentRun] | None = None,
    mcp_manager: Any = None,
    parent_history: Callable[[], list[dict[str, Any]]] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    guards: ParentGuards | None = None,
    on_settled: Callable[[Any], None] | None = None,
) -> Tool:
    """spec → 可挂载的工具。结构与 explore.make_explore_tool 同构：
    usage/registry 传父级的（同一本账、client 复用），sink 走 quiet_child 派生。

    runs 是跨 spec 共享的 resume 存档（agent.py 挂载时给同一个 dict/RunStore，
    让 resume 句柄在存档里全局唯一）；mcp_manager 是父级 Toolbox 的 manager，
    spec 声明了 mcp 继承才用到。执行核心在 execute_delegation（与 qixiang
    批量共用），这里只负责把结构化结果排版成模型可读的文本。
    """
    store: dict[str, SubagentRun] = runs if runs is not None else {}

    def run(
        task: str,
        capability_mode: str | None = None,
        isolation: str | None = None,
        resume_from: str | None = None,
    ) -> str:
        result = execute_delegation(
            spec, config, registry, usage, sink, approver, permissions,
            store, mcp_manager,
            task=task, capability_mode=capability_mode,
            isolation="worktree" if spec.require_isolation else isolation, resume_from=resume_from,
            require_isolation=spec.require_isolation,
            parent_history=parent_history,
            stop_requested=stop_requested,
            guards=guards,
            on_settled=on_settled,
        )
        if result.error:
            return result.error

        #  resume 句柄写进返回文本：只放结构化
        #  字段模型学不会用，写在眼前才会形成"多阶段委托"的用法
        footer_lines = [
            f"resume_from: {result.run_id}"
            f"（要在这个子 agent 的上下文上继续，调 {spec.name} 时带上它）"
        ]
        if result.worktree is not None:
            footer_lines.append(
                f"改动在独立 worktree：{result.worktree}（主工作区未动；"
                "用 git -C 该路径 diff 查看，确认后 git apply 取回）"
            )
        footer_lines.extend(result.notes)
        footer = "\n".join(footer_lines)
        #  结论不在这里切：过长时由工具箱落盘、内联留头尾预览（见下面的
        #  output_limit），尾部的 resume 句柄与 worktree 路径也因此一定留得住
        answer = result.answer
        if result.failure:
            #  失败前已经查明的东西照样交回：父级据此决定续跑还是换路，不必从零再查
            partial = f"[失败前的部分结论，未必完整]\n{answer}\n" if answer else ""
            return f"ERROR: 子 agent {spec.name} 失败（{result.failure}）。\n{partial}{footer}"
        if not answer:
            why = result.cut_short or "可能是轮次用尽"
            return f"子 agent {spec.name} 没有给出结论（{why}）。\n{footer}"
        if result.cut_short:
            #  被叫停时写的交代与做完后写的结论长得一样：不点明的话，父级会把
            #  "做到一半"当成"做完了"往下走
            return (
                f"[{spec.name} 子 agent **没有做完**——{result.cut_short}，下面是它被叫停时"
                f"交代的进度（{result.model}，{result.tool_calls} 次工具调用）。"
                "要接着做就带 resume_from 续跑，别把这份进度当成最终结论]\n"
                f"{answer}\n\n{footer}"
            )
        return (
            f"[{spec.name} 子 agent 的结论（{result.model}，{result.tool_calls} 次工具调用）]\n"
            f"{answer}\n\n{footer}"
        )

    isolation_hint = "默认在独立 worktree 里跑" if spec.isolation == "worktree" else ""
    mcp_hint = f"MCP：{spec.mcp_mode}" if spec.mcp_mode != "none" else ""
    extras = "；".join(part for part in (isolation_hint, mcp_hint) if part)
    return Tool(
        name=spec.name,
        output_limit=ANSWER_INLINE_LIMIT,
        description=(
            f"{spec.description}（子 agent，工具：{', '.join(spec.tools)}"
            + (f"；{extras}" if extras else "")
            + "；任务在独立上下文里完成，只把结论带回来。task 要自包含："
            "它看不到当前对话，背景信息要写全。）"
        ),
        parameters={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "交给子 agent 的完整任务描述"},
                "capability_mode": {
                    "type": "string",
                    "enum": ["read-only", "read-write", "execute", "all"],
                    "description": (
                        "收紧本次委托的工具档位（只能比 spec 更严，不能放宽；"
                        "read-write 与 execute 相交会降到 read-only）"
                    ),
                },
                "isolation": {
                    "type": "string",
                    "enum": ["none", "worktree"],
                    "description": (
                        "worktree = 在主仓 HEAD 的独立 git worktree 里跑，改动不落"
                        "主工作区（注意：未提交的本地改动它看不到）；覆盖 spec 默认"
                    ),
                },
                "resume_from": {
                    "type": "string",
                    "description": (
                        "上次结论尾部给出的 resume_from 句柄：继承那次委托的完整"
                        "上下文继续干（同一个子 agent 才能恢复；此时 isolation 忽略）"
                    ),
                },
            },
            "required": ["task"],
        },
        handler=run,
        #  委托本身不需要确认：只读子集天然安全，写/执行/MCP 子集逐工具照常确认
        requires_approval=False,
    )
