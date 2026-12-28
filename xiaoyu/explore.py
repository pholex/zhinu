"""explore 子 agent：用便宜模型做只读检索。

为什么值得做（这是自建 harness 相对现成工具的实际收益之一）：
- **省钱**：翻代码找东西是最费 token 的动作，交给 1× 单价的模型，主模型只看结论。
- **省上下文**：几十个 grep 结果、几百行文件内容全留在子 agent 里，用完即弃，
  主上下文只增加一段结论。这和上下文压缩是同一个方向的收益，而且更早生效。

两条硬约束：
1. **默认只拿只读文件工具**（read_file / grep / list_files）；可显式选入
   父会话的代码检索 MCP 工具，仍走原有授权。绝不给 bash ——
   bash 能写文件、能 pip install（已经真实发生过），"只读检索"就成了空话。
2. **子 agent 不再挂 explore**，避免无限套娃。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable

from . import ui
from .config import Config
from .errors import Interrupted
from .events import Notice, RequestEnded, ToolCompleted, ToolDenied, ToolPending, UIEvent, UISink
from .providers import Registry, UnknownModel
from .render import PlainSink
from .tools import Tool, Toolbox

#  "代价不对等"与"形似不算命中"两条反垃圾 prompt 写法
#  （显式错误代价声明 + 负样本清单）；负样本的素材来自 explore 实验 D 组的
#  诱饵常量——模型当时不信任检索结论的理由正是分不清"出现过"和"被使用"。
EXPLORE_PROMPT = """你是代码检索助手，只负责查清事实，不做修改、不给方案。

你只有只读工具：grep（按正则搜）、list_files（列文件）、read_file（读文件，支持 offset/limit）。

工作方式：
- 先用 grep / list_files 定位，再只读真正需要的文件，别整个仓库通读。
- 一次搜不到就换关键词、换大小写、换更短的词根，不要反复用同一个模式。

回答要求（这份回答会直接交给主 agent 当依据，它不会再去核对，所以必须自证）：
- 结论先行，一句话说清答案。
- **每个关键事实都要带证据**：`路径:行号` + 那一行的**原文**（照抄，不要改写）。
  只给位置不给原文，主 agent 无法判断真假，就只能自己重读一遍 —— 那就白费了。
- **两类错误的代价不对等**：写错一个事实比漏掉一个位置严重得多——漏了主 agent
  还能自己补查，错了它会直接照着改代码。拿不准的标注「未确认」，
  不要为了显得完整把推测写成事实。
- **形似不算命中**：同名但未被实际引用的常量、废弃的入口、注释或字符串里的示例
  都不是答案，判断标准是"谁真正被使用"。存在这类干扰项时，
  **明确说清你排除了什么、依据是哪一行**。
- 只写你实际读到的内容。没查到就明确说"没找到"，并说明搜过哪些关键词 —— 不要猜、不要编。
- 简洁：证据行只贴关键的那几行，不要整段复制文件。不要给改进建议，不要写代码。

工作区根目录：{workspace}"""

#  子 agent 的回答如果太长就失去意义了（省上下文是它存在的理由）
MAX_ANSWER_CHARS = 4000

#  旁录进父会话日志的参数值上限：留得下路径与正则，留不下整段正文
TRACE_ARG_CHARS = 200
TRACE_QUESTION_CHARS = 300


def _clip_args(args: Any) -> dict[str, Any]:
    """工具参数的日志形态：标量原样，长字符串与嵌套结构截到 TRACE_ARG_CHARS。"""
    if not isinstance(args, dict):
        return {}
    clipped: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, (bool, int, float)) or value is None:
            clipped[str(key)] = value
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        clipped[str(key)] = text if len(text) <= TRACE_ARG_CHARS else text[:TRACE_ARG_CHARS] + "…"
    return clipped


class TraceSink:
    """把检索子 agent 每一步的事实旁录进父会话日志，事件原样转给真正的 sink。

    子 agent 自己不落盘（它的历史用完即弃），父会话里就只剩"问了什么、答了什么"：
    一次检索为什么花了二十轮、哪几步在空转、token 花在哪，事后无从回答。
    这里只记事实——工具名、截短的参数、成败、耗时、输出字数、每次请求的用量——
    不记工具输出正文（那正是不想留在主会话里的东西）。

    记在 sink 这一层而不是给子 agent 挂 session_log：后者会把子 agent 的消息
    当成父会话的对话写进去，resume 时读回来就乱了。留痕出错不连累检索。
    """

    def __init__(self, inner: UISink, log: Any, run: str) -> None:
        self.inner = inner
        self.log = log
        self.run = run
        self.requests = 0
        self.tools = 0
        self.failed_tools = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self._args: dict[str, dict[str, Any]] = {}

    def __getattr__(self, name: str) -> Any:
        #  表现层的其余能力（quiet_child / interrupt …）都是 duck-typed 取用的
        return getattr(self.inner, name)

    def emit(self, event: UIEvent) -> None:
        try:
            self._note(event)
        except Exception:  # noqa: BLE001 - 留痕失败不该打断检索
            pass
        self.inner.emit(event)

    def record(self, kind: str, **fields: Any) -> None:
        try:
            self.log.event(kind, run=self.run, **fields)
        except Exception:  # noqa: BLE001
            pass

    def _note(self, event: UIEvent) -> None:
        if isinstance(event, RequestEnded):
            self.requests += 1
            usage = event.usage or {}
            fields: dict[str, Any] = {"step": self.requests, "ms": event.duration_ms}
            if event.ttft_ms is not None:
                fields["first_chunk_ms"] = event.ttft_ms
            for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                if isinstance(usage.get(key), int):
                    fields[key] = usage[key]
            self.prompt_tokens += int(fields.get("prompt_tokens", 0))
            self.completion_tokens += int(fields.get("completion_tokens", 0))
            if event.error:
                fields["error"] = event.error
            self.record("explore_request", **fields)
        elif isinstance(event, ToolPending):
            self._args[event.tool_call_id] = _clip_args(event.args)
        elif isinstance(event, ToolCompleted):
            self.tools += 1
            self.failed_tools += 0 if event.ok else 1
            self.record(
                "explore_tool", step=self.requests, tool=event.name,
                args=self._args.pop(event.tool_call_id, {}), ok=event.ok,
                ms=round(event.seconds * 1000), output_chars=len(event.output or ""),
            )
        elif isinstance(event, ToolDenied):
            self.tools += 1
            self.failed_tools += 1
            self.record(
                "explore_tool", step=self.requests, tool=event.name,
                args=self._args.pop(event.tool_call_id, {}), ok=False, denied=event.by,
            )


def make_explore_tool(
    config: Config,
    registry: Registry,
    usage,
    sink: UISink | None = None,
    *,
    approver=None,
    permissions=None,
    toolbox: Toolbox | None = None,
    journal: Callable[[], Any] | None = None,
) -> Tool:
    """造一个 explore 工具挂到主 agent 上。usage 与 registry 都传父级的：
    成本记同一本账，client 也按 provider 复用（explore_model 可能落在另一家）。

    journal 取父会话当前的日志（现取：/clear、resume 会换掉它）；有日志时
    每次检索的逐步事实旁录进去（见 TraceSink），没有就不记。

    sink 是父 agent 的表现层出口：explore 的进度提示随父级的界面走。
    approver / permissions 也是父级的：只读工具免确认，但用户写的 deny / ask
    规则（`deny read_file(.env)` 这类）管的是"读什么"，不因为读的人换成了
    检索子 agent 就不算数。
    """
    sink = sink or PlainSink()
    #  "改用主模型"只提示一次：每次检索都刷一遍是噪音
    fallback_noticed = False

    def effective_model() -> str:
        """这次检索用哪个模型：explore_model 没有 provider 能接时退回主模型。

        只配了一家的用户，explore_model 的默认值多半落在别家——检索慢一点、贵一点，
        好过每次调用都报模型不存在。每次调用现判：主模型会被 /model 换掉。
        主模型也解析不了时不在这里管，照常由子 agent 的请求报出来。
        """
        nonlocal fallback_noticed
        try:
            registry.resolve(config.explore_model)
        except UnknownModel:
            if not fallback_noticed:
                fallback_noticed = True
                sink.emit(
                    Notice(
                        f"  explore 的模型 {config.explore_model} 没有 provider 能接，"
                        f"改用主模型 {config.model}（XIAOYU_EXPLORE_MODEL 可另行指定）",
                        "warn",
                    )
                )
            return config.model
        return config.explore_model

    def explore(question: str) -> str:
        #  延迟导入，避免和 agent 模块循环引用
        from .agent import Agent
        from .mcp import McpView

        manager = toolbox.mcp_manager if toolbox is not None else None
        selected = tuple(config.explore_mcp_tools)
        view = McpView(manager, tool_names=selected) if manager is not None and selected else None
        model = effective_model()
        sub_config = Config(
            base_url=config.base_url,
            model=model,
            #  备用链随主会话（理由见 agents.execute_delegation 的同一处）
            fallback_models=list(config.fallback_models),
            summary_model=config.summary_model,
            explore_model=config.explore_model,
            vision_fallback_model=config.vision_fallback_model,
            workspace=config.workspace,
            additional_workspaces=config.additional_workspaces,
            max_iterations=config.explore_iterations,
            max_tool_output=config.max_tool_output,
            #  只传显式覆写：不覆写时子 agent 按自己的 explore_model 查表取上限
            context_limit_override=config.context_limit_override,
            compact_at=config.compact_at,
            keep_recent=config.keep_recent,
            request_timeout=config.request_timeout,
            extra_env=config.extra_env,
            #  扩展查询沿用主会话授权；纯文件检索保持原来的免确认行为
            auto_approve=config.auto_approve if view is not None else True,
            mode=config.mode,
            unattended=config.unattended,
            workspace_trusted=config.workspace_trusted,
            mcp_tool_search=config.mcp_tool_search,
            enable_explore=False,
            #  检索子 agent 只查代码，不上网
            enable_web_search=False,
            enable_x_search=False,
            enable_deep_research=False,
            enable_web_fetch=False,
            enable_computer_use=False,
            #  检索子 agent 不需要技能，也不该受用户机器上技能库的影响
            enable_skills=False,
            #  检索任务有界且只读，不需要计划工具
            enable_plan=False,
            #  只读子集用不上插件工具，也不为它花插件发现的时间
            enable_plugins=False,
            #  不自行发现 MCP；仅注入父会话中被显式选中的查询工具视图
            enable_mcp=False,
        )

        sink.emit(Notice(f"  🔍 explore（{model}）：{ui.preview(question, 90)}"))

        #  子 agent 的 sink 从父 sink 派生（duck-typed）：RichSink 场景下必须
        #  共用同一个 Console，rich 的活区 spinner 才能把嵌套的工具行抬到
        #  自己上方；裸 print（PlainSink 默认路径）会把活区搅花。
        #  父 sink 不支持派生（PlainSink/NullSink）就传 None，走原有默认。
        child_maker = getattr(sink, "quiet_child", None)
        child_sink = child_maker() if callable(child_maker) else None
        log = journal() if journal is not None else None
        trace: TraceSink | None = None
        if log is not None:
            #  没有可派生的父 sink 时补上 Agent 自己会造的那个静默明文 sink
            trace = TraceSink(
                child_sink or PlainSink(indent="    ", verbose=False), log, uuid.uuid4().hex[:8]
            )
            child_sink = trace
            trace.record(
                "explore_start", model=model, budget=config.explore_iterations,
                question=question if len(question) <= TRACE_QUESTION_CHARS
                else question[:TRACE_QUESTION_CHARS] + "…",
            )
        sub_agent = Agent(
            sub_config,
            Toolbox(sub_config, only=Toolbox.READONLY, mcp_view=view),
            usage=usage,
            registry=registry,
            quiet=True,
            allow_explore=False,
            approver=approver,
            permissions=permissions,
            sink=child_sink,
        )
        sub_agent.agent_name = "explore"
        sub_agent.reports_only = True
        sub_agent.system_prompt_override = EXPLORE_PROMPT.format(workspace=config.workspace)
        if view is not None:
            sub_agent.system_prompt_override = sub_agent.system_prompt_override.replace(
                "你只有只读工具：", "内置文件检索工具："
            )
            sub_agent.system_prompt_override += (
                "\n用户另外指定了用于代码检索的 MCP 工具：" + ", ".join(selected)
                + "。可通过工具搜索发现并调用；授权规则与主会话一致。"
                "只用于查定义、引用、类型和诊断，不执行修改。"
                "工具不可用时回到文件检索，不反复等待。"
            )
        #  只读也要守：密钥不外露这类规矩，读文件和写结论时一样用得上
        sub_agent.system_prompt_override += config.memory_rules
        sub_agent.messages[0]["content"] = sub_agent.system_prompt_override

        started = time.monotonic()
        #  收尾事件在 finally 里记：用户中断（KeyboardInterrupt 一路抛给父级）
        #  正是最需要回看"它停在第几步"的时候
        outcome = "interrupted"
        try:
            sub_agent.send(question)
            outcome = "done" if sub_agent.last_assistant_text() else "no_answer"
        except Exception as exc:  # noqa: BLE001 - 检索失败不该打断主流程
            outcome = "interrupted" if isinstance(exc, Interrupted) else "error"
            return (
                f"ERROR: 检索子 agent 失败（{type(exc).__name__}: {exc}）。"
                "可以自己用 grep / read_file 继续查。"
            )
        finally:
            if trace is not None:
                trace.record(
                    "explore_end", outcome=outcome, stop=getattr(sub_agent, "last_stop", ""),
                    requests=trace.requests, tools=trace.tools, failed_tools=trace.failed_tools,
                    prompt_tokens=trace.prompt_tokens, completion_tokens=trace.completion_tokens,
                    seconds=round(time.monotonic() - started, 1),
                )

        answer = sub_agent.last_assistant_text()
        tools_used = len(sub_agent.trace)
        sink.emit(Notice(f"  🔍 explore 完成：{tools_used} 次只读工具调用"))

        if not answer:
            return "检索子 agent 没有给出结论（可能是轮次用尽）。请自己用 grep / read_file 继续查。"
        return (
            f"[检索结论 · 由 {model} 只读检索 {tools_used} 次得出。"
            "结论里的 路径:行号 + 原文行是实际读到的，可直接采信，"
            "不需要为了核对再把这些文件读一遍]\n"
            f"{answer}"
        )

    return Tool(
        name="explore",
        #  超出的部分落盘可召回，不直接切掉（证据行常在结论的后半截）
        output_limit=MAX_ANSWER_CHARS + 500,
        description=(
            "把一个检索问题交给便宜模型的只读子 agent，返回带证据位置的结论。"
            "适合：顺着多个文件追一条链路、找所有调用点、搞清一段逻辑的来龙去脉。"
            "用它代替自己连续读一堆文件 —— 中间过程不会占用你的上下文。"
            "一两次 grep 就能回答的不必用它：委托一次要等几十秒。"
            "问题要具体：写上你已经定位到的路径或目录，"
            "并说明你想要什么形式的答案（例如「给出文件和行号」）。"
            + (
                "它仅做检索；用户选中的 MCP 查询工具沿用主会话授权。"
                if config.explore_mcp_tools
                else "它只读，不会改任何文件；要改代码仍然由你自己做。"
            )
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "具体的检索问题，越具体越好",
                }
            },
            "required": ["question"],
        },
        handler=explore,
        #  子 agent 只有只读工具，委托本身不需要确认
        requires_approval=False,
    )
