"""`xiaoyu serve` 核心端点的响应形状（只用于生成 OpenAPI schema）。

为什么单独一个模块：这些模型依赖 pydantic，它随可选额外 `[serve]` 才装得上。
serve.py 的顶层 import 不能带它（没装时 `xiaoyu serve` 要报一句怎么装再退出），
所以由 `create_app` 在确认 fastapi 可用之后才 import 本模块。

为什么只是文档、不做运行时校验：路由用 `responses={200: {"model": …}}` 挂模型，
FastAPI 只把它写进 schema，不拿它过滤或校验返回值。两条理由——
- /status 是编排器每几百毫秒打一次的端点，/events 一页可达 2000 条，逐次校验是
  纯开销；
- 模型写漏一个字段不该让线上请求变成 500。漂移由 tests/test_serve_models.py
  在测试里拦：真实响应逐个按模型校验，出现模型没声明的字段就失败。

所有模型 `extra="allow"`：服务端新增字段不算破坏性变更，客户端遇到不认识的
字段应当跳过。标了 `dict[str, Any]` 的位置是有意留开的（工具参数、模型给的
结构化结果、各类协作命令的载荷）。
"""

from __future__ import annotations

import dataclasses
import typing
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, RootModel, create_model

from . import events as kernel_events
from .artifacts import FileArtifact
from .questions import QuestionSnapshot


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow")


# ---------- 通用 ----------


class ErrorResponse(_Model):
    """4xx / 5xx 的统一形状。"""

    detail: str | dict[str, Any] = Field(
        description="出错原因。多数是一句话；个别情况是带 code / message 的对象"
        "（如 submission_recorded、execution_owner_unavailable）"
    )


class Budget(_Model):
    tokens: int | None = Field(default=None, description="累计 token 上限；null = 不限")
    usd: float | None = Field(default=None, description="累计美元上限；null = 不限。需要 agent 带 pricing")


class Spend(_Model):
    tokens: int = Field(description="到目前为止的累计 token")
    usd: float | None = Field(default=None, description="累计美元；null = 算不出来（没有定价，或没设美元预算）")
    unpriced: list[str] = Field(default_factory=list, description="用到了但没定价的模型")


class ModelUsage(_Model):
    calls: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int = Field(
        default=0, description="prompt_tokens 里命中服务端缓存的部分；端点不报就是 0"
    )


class Usage(_Model):
    turns: int = Field(description="模型调用次数（不是用户轮次）")
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int = Field(
        default=0, description="prompt_tokens 里命中服务端缓存的部分；按会话累计的用量才带"
    )
    by_model: dict[str, ModelUsage] = Field(
        default_factory=dict, description="按 provider/model 分列，含子 agent 与摘要调用"
    )


# ---------- system ----------


class HealthResponse(_Model):
    """存活探针。没带对 token 的调用方只拿到 ok 与 version，其余字段缺省。"""

    ok: bool
    version: str
    root: str | None = Field(default=None, description="服务的工作区根目录")
    instance_id: str | None = Field(default=None, description="本次进程的实例标识，重启即变")
    sessions: int | None = None
    agents: int | None = None
    approval: str | None = Field(default=None, description="ask / allow_all")
    environment: str | None = Field(default=None, description="host / sandbox")
    persist: bool | None = None
    state_dir: str | None = None
    recovery_errors: list[dict[str, str]] | None = Field(
        default=None, description="重启时没能接回来的会话"
    )
    shutdown_requires_process_exit: bool | None = None
    ownership_note: str | None = None
    #  各子协议的版本号：客户端据此判断服务端支不支持某一组端点，0 = 不支持
    desktop_protocol: int | None = None
    history_protocol: int | None = None
    catalog_protocol: int | None = None
    weave_protocol: int | None = None
    weave_control_protocol: int | None = None
    weave_command_protocol: int | None = None
    contest_protocol: int | None = None
    fleet_protocol: int | None = None
    fleet_control_protocol: int | None = None
    fleet_command_protocol: int | None = None
    fleet_review_protocol: int | None = None
    artifact_protocol: int | None = None
    artifact_image_protocol: int | None = None
    execution_owner_protocol: int | None = None


class ProcessInfo(_Model):
    pid: int
    rss_bytes: int | None = None
    threads: int | None = None
    open_fds: int | None = None


class DiagnosticsResponse(_Model):
    version: str
    process: ProcessInfo
    gauges: dict[str, float] = Field(description="各子系统的在册计量：会话、在途请求、MCP 连接、后台任务")
    uptime_s: float


# ---------- agent 对象 ----------


class AgentConfig(_Model):
    model: str = ""
    base_url: str = ""
    mode: str = Field(default="", description="default / auto / plan；空串 = 跟随服务端")
    append_system_prompt: str = ""
    effort: str = ""
    approval: str = Field(default="", description="ask / allow_all；空串 = 跟随服务端")
    sandbox: bool | None = None
    sandbox_network: bool | None = None
    budget: Budget | None = None
    pricing: dict[str, dict[str, float]] = Field(
        default_factory=dict, description="{模型: {input, output}}，美元 / 百万 token"
    )
    mcp_servers: dict[str, Any] | None = Field(default=None, description="同 .mcp.json 的 mcpServers")


class AgentVersion(_Model):
    version: int
    config: AgentConfig
    created_at: float


class Agent(_Model):
    agent_id: str
    name: str
    version: int = Field(description="当前版本号；每次更新 +1")
    archived: bool
    created_at: float
    updated_at: float
    config: AgentConfig
    versions: list[AgentVersion] | None = Field(
        default=None, description="全部历史版本；只在 GET /agent/{id}?versions=true 时给出"
    )


class AgentList(_Model):
    agents: list[Agent]


class AgentRef(_Model):
    """会话钉住的 agent 版本。"""

    id: str
    name: str
    version: int


# ---------- 审批 ----------


class SessionScope(_Model):
    scope: str = Field(description="回 allow_session 时可选的范围")
    label: str = Field(description="给人看的说明")


class PendingApproval(_Model):
    request_id: str
    tool: str
    args: dict[str, Any] = Field(description="这次调用的参数；超长字符串已截断")
    created_at: float
    waiting_seconds: float
    session_scope: str | None = Field(
        default=None, description="「本会话都允许」的最细一档；null = 推不出范围，只能 allow 或 deny"
    )
    session_scopes: list[SessionScope] = Field(default_factory=list, description="可选档位，从细到粗")
    notes: list[str] = Field(
        default_factory=list,
        description="为什么要问：沙箱升权、命令风险、命中的 ask 规则、写可执行配置等，给人看，一条一行；可能为空",
    )
    required: bool = Field(
        default=False, description="这一笔在任何自动放行模式下都必须有人点头；带自动批准的客户端不应替人回答"
    )
    identity: dict[str, str] | None = Field(default=None, description="协作成员发起的审批才有")
    allowed_decisions: list[str] | None = Field(default=None, description="成员审批只支持 allow / deny")


class SessionGrants(_Model):
    tools: list[str] = Field(default_factory=list)
    commands: list[str] = Field(default_factory=list)
    escalations: list[str] = Field(
        default_factory=list, description="会话内已放行的沙箱升权，形如 `档位:命令键`"
    )


class PermissionsView(_Model):
    pending: list[PendingApproval]
    granted: SessionGrants = Field(description="本会话已放开的范围，可经 DELETE …/granted/{name} 收回")
    rules: list[str] = Field(description="生效中的持久规则，只读")


class PermissionDecision(_Model):
    request_id: str
    decision: Literal["allow", "allow_session", "deny"]
    granted: str | None = Field(default=None, description="allow_session 实际落下的范围")


# ---------- 一轮的结果 ----------


class TurnResult(_Model):
    """一轮跑完的结算。这一轮抛了异常时只有 error，其余字段缺省。"""

    text: str | None = Field(default=None, description="最终正文")
    interrupted: bool | None = None
    duration_seconds: float | None = None
    usage: Usage | None = Field(default=None, description="本轮增量")
    context_tokens: int | None = None
    output: Any = Field(default=None, description="带 output_schema 跑时模型交回的结构化对象；否则 null")
    stopped: str | None = Field(default=None, description="这一轮是怎么停下的")
    output_status: str | None = Field(
        default=None, description="not_requested / valid / missing / invalid / …；只有 valid 表示已通过校验"
    )
    output_errors: list[Any] | None = None
    output_retries: int | None = None
    artifacts: list[FileArtifact] | None = Field(default=None, description="本轮交付的文件")
    error: str | None = Field(default=None, description="这一轮失败的原因")


class InFlight(_Model):
    """正在跑的那一轮。"""

    id: str
    turn: int = Field(description="第几轮；abort / steer 可带它来指定目标")
    started_at: float
    live_from_seq: int = Field(description="这一轮的事件从哪个游标开始")
    log_offset: int | None = None
    key: str | None = Field(default=None, description="提交时带的幂等键")
    command: dict[str, Any] | None = Field(default=None, description="结构化协作命令的载荷")


class Notification(_Model):
    key: str = Field(description="同一个 key 整个会话只告知一次")
    text: str = Field(description="模型将会看到的那段话")
    wake: bool = Field(description="true = 值得为它开一轮")


class BrowserInfo(_Model):
    connected: bool
    client: Any = None
    tools: list[str] = Field(default_factory=list)
    in_flight: int = 0


# ---------- 会话 ----------

_STATUS_NOTE = "idle / running / error"
_DETAIL_NOTE = (
    "idle / working / waiting_for_approval / finished / interrupted / budget_reached / "
    "recovered / interrupted_by_restart / failed"
)


class SessionStatus(_Model):
    session_id: str
    title: str
    fork_origin: dict[str, Any] | None = Field(default=None, description="从哪里分叉或收养来的")
    history_persisted: bool
    history_warning: str = ""
    writable: bool = Field(description="false 时写类操作会被拒，原因见 write_blocked_reason")
    write_blocked_reason: str = ""
    status: str = Field(description=_STATUS_NOTE)
    detail: str = Field(description=_DETAIL_NOTE)
    busy: bool
    error: str = ""
    turns: int
    usage: Usage
    spend: Spend
    budget: Budget | None = None
    budget_reason: str = Field(default="", description="非空 = 预算已耗尽，再提交会被拒")
    pending_approvals: list[PendingApproval]
    pending_notifications: list[Notification]
    browser: BrowserInfo | None = Field(default=None, description="浏览器桥；没连上为 null")
    next_seq: int = Field(description="下一条事件的序号")
    first_seq: int = Field(description="缓冲里最早一条事件的序号")
    dropped_events: int = Field(description="已被环形缓冲淘汰的事件数")
    last_result: TurnResult | None = None
    in_flight: InFlight | None = None
    lost_turn: dict[str, Any] | None = Field(
        default=None, description="上一个进程里没跑完就随进程一起没了的那一轮"
    )
    updated_at: float


class SessionInfo(SessionStatus):
    questions: dict[str, Any] | None = Field(default=None, description="持久化问答的配置；null = 未启用")
    workspace: str
    project_id: str | None = None
    project_folders: list[Any] | None = None
    model: str
    next_model: str = ""
    mode: str
    context_tokens: int
    agent: AgentRef | None = None
    session_log: str = ""
    created_at: float
    duplicate: bool | None = Field(default=None, description="true = 幂等键命中，返回的是已有会话")


class ModelOption(_Model):
    id: str = Field(description="建会话时填进 model 的名字")
    provider: str = Field(description="实际接这个名字的端点")
    provider_label: str = Field(description="端点的显示名")


class ModelList(_Model):
    """建会话时可选的模型。只列已声明的；不做网络探测。"""

    default: str = Field(description="不给 model 时新会话用的模型")
    models: list[ModelOption]
    accepts_any: bool = Field(
        description="true = 配了通配端点，清单外的名字也会被转发过去，建会话时不校验模型名"
    )


class SessionList(_Model):
    sessions: list[SessionInfo]


class SessionClosed(_Model):
    session_id: str
    closed: bool


class PromptResponse(SessionStatus):
    result: TurnResult
    duplicate: bool | None = Field(default=None, description="true = 幂等键命中，没有再跑一轮")
    turn: int | None = None


class PromptAccepted(SessionStatus):
    accepted: bool
    duplicate: bool | None = None
    turn: int | None = None


class AbortResponse(_Model):
    session_id: str
    aborted: bool = Field(description="false = 指定的那一轮已不在跑，什么都没做")
    running_turn: int | None = None
    detail: str | None = None


class SteerResponse(_Model):
    session_id: str
    steered: bool


# ---------- 事件 ----------
#
#  事件有两个来源，各用各的办法保持与代码一致：
#  - 内核事件（xiaoyu/events.py 的 UIEvent 子类）：模型直接从 dataclass 生成，
#    字段不手抄，加字段自动跟上；
#  - serve 自己 publish 的事件：手写在下面。
#  tests/test_serve_models.py 会核对「代码里发得出来的 kind」与这里完全一致。


class _EventBase(_Model):
    seq: int = Field(description="单调递增的序号，也是拉取游标")
    time: float


#  内核事件的关联 ID 只在 SDK 会话里才带，serve 的线上形态没有它们
_CORRELATION = ("session_id", "run_id", "request_id", "tool_call_id", "task_id")

#  serve 在转发时给内核事件补的字段
_SERVE_ADDED: dict[str, dict[str, Any]] = {
    "qixiang.updated": {
        "source_batch_id": (str | None, Field(default=None, description="续跑时的来源批次")),
        "source_item_ids": (list[str] | None, None),
    },
}


def _kernel_event_model(cls: type[kernel_events.UIEvent]) -> type[BaseModel]:
    hints = typing.get_type_hints(cls)
    kind: Any = Literal[cls.kind]  # type: ignore[valid-type]
    fields: dict[str, Any] = {"kind": (kind, ...)}
    for item in dataclasses.fields(cls):
        if item.name in _CORRELATION:
            continue
        if item.default is not dataclasses.MISSING:
            default: Any = item.default
        elif item.default_factory is not dataclasses.MISSING:
            default = Field(default_factory=item.default_factory)
        else:
            default = ...
        fields[item.name] = (hints[item.name], default)
    fields.update(_SERVE_ADDED.get(cls.kind, {}))
    summary = (cls.__doc__ or "").strip().splitlines()[0] if cls.__doc__ else ""
    return create_model(f"{cls.__name__}Event", __base__=_EventBase, __doc__=summary, **fields)


def _kernel_event_classes() -> list[type[kernel_events.UIEvent]]:
    found = [
        value for value in vars(kernel_events).values()
        if isinstance(value, type) and issubclass(value, kernel_events.UIEvent)
        and value is not kernel_events.UIEvent and value.kind
    ]
    return sorted(found, key=lambda cls: cls.kind)


KERNEL_EVENTS: tuple[type[BaseModel], ...] = tuple(_kernel_event_model(cls) for cls in _kernel_event_classes())


class RunStartedEvent(_EventBase):
    """一轮开跑。"""

    kind: Literal["run.started"]
    prompt: str = Field(description="这一轮的指令（超长会截断）")
    model: str
    previous_model: str = ""


class RunCompletedEvent(_EventBase):
    """一轮正常收尾，永远是这一轮的最后一个事件。"""

    kind: Literal["run.completed"]
    result: TurnResult


class RunFailedEvent(_EventBase):
    """一轮抛了异常。"""

    kind: Literal["run.failed"]
    error: str


class PermissionRequestedEvent(PendingApproval, _EventBase):
    """一次工具调用挂起等人放行；去回 POST /permissions。"""

    kind: Literal["permission.requested"]


class PermissionResolvedEvent(_EventBase):
    kind: Literal["permission.resolved"]
    request_id: str
    decision: str = Field(description="allow / allow_session / deny；没人回则是 timeout")
    granted: str | None = None
    identity: dict[str, str] | None = None


class BudgetReachedEvent(_EventBase):
    """预算耗尽，这一轮被打断。"""

    kind: Literal["budget.reached"]
    reason: str


class BudgetChangedEvent(_EventBase):
    kind: Literal["budget.changed"]
    budget: Budget | None = None


class NotificationPendingEvent(Notification, _EventBase):
    """有一条给模型的通知入队了。"""

    kind: Literal["notification.pending"]
    idle: bool = Field(description="true = 会话空闲，得有人再提交一轮它才送得到")


class BrowserConnectedEvent(_EventBase):
    kind: Literal["browser.connected"]
    client: Any = None
    tools: list[str] = Field(default_factory=list)


class BrowserDisconnectedEvent(_EventBase):
    kind: Literal["browser.disconnected"]


class SessionOriginEvent(_EventBase):
    """会话从别处分叉或收养而来。"""

    kind: Literal["session.forked", "session.adopted"]
    source: str = Field(description="来源会话 id 或终端会话的 catalog_id")
    messages: int = Field(description="接过来的消息条数")


class SessionRecoveredEvent(_EventBase):
    """serve 重启后从清单接回来的会话。"""

    kind: Literal["session.recovered"]
    messages: int
    lost_turn: dict[str, Any] | None = None


class QuestionEvent(_EventBase):
    """持久化问答的状态变化；按 question.version 去重。"""

    kind: Literal[
        "question.opened", "question.pending", "question.reply_queued",
        "question.answered", "question.cancelled",
    ]
    question: QuestionSnapshot


class DouqiaoSelectionEvent(_EventBase):
    kind: Literal["douqiao.selection"]
    contest_id: str
    selection: dict[str, Any]
    selection_revision: int


class ControlEvent(_EventBase):
    """对织造条目或宸枢成员的一次控制操作（递话、停止）的状态。"""

    kind: Literal["fleet.control", "weave.control"]
    operation: dict[str, Any]


SERVE_EVENTS: tuple[type[BaseModel], ...] = (
    RunStartedEvent, RunCompletedEvent, RunFailedEvent,
    PermissionRequestedEvent, PermissionResolvedEvent,
    BudgetReachedEvent, BudgetChangedEvent, NotificationPendingEvent,
    BrowserConnectedEvent, BrowserDisconnectedEvent,
    SessionOriginEvent, SessionRecoveredEvent, QuestionEvent,
    DouqiaoSelectionEvent, ControlEvent,
)

EVENT_MODELS: tuple[type[BaseModel], ...] = (*KERNEL_EVENTS, *SERVE_EVENTS)


def event_kinds() -> frozenset[str]:
    """有模型的全部事件 kind。"""
    return frozenset(
        kind for model in EVENT_MODELS for kind in typing.get_args(model.model_fields["kind"].annotation)
    )


class Event(RootModel[Annotated[Union[EVENT_MODELS], Field(discriminator="kind")]]):  # type: ignore[valid-type]
    """一条事件，按 `kind` 区分形状。

    前向兼容：服务端可能新增 kind，客户端遇到不认识的跳过即可。顶层字符串字段
    超长时会被截断，并多出 `<字段>_truncated: true` 与 `<字段>_chars: 原长度`
    两个兄弟字段；嵌套结构里的超长字符串就地截断并在值里注明。
    """


class EventPage(_Model):
    session_id: str
    events: list[Event]
    next: int = Field(description="下次拉取的 from")
    first_seq: int
    dropped_events: int
    status: str = Field(description=_STATUS_NOTE)
    detail: str = Field(description=_DETAIL_NOTE)


# ---------- 持久化问答 ----------


class QuestionList(_Model):
    session_id: str
    questions: list[QuestionSnapshot]
    next_seq: int = Field(description="取快照之前的事件游标；从它开始订阅不会漏掉状态变化")


class QuestionEnvelope(_Model):
    question: QuestionSnapshot


#  4xx 的统一说明：各端点具体会回哪些状态码见 docs/http-api.md
ERRORS: dict[int | str, dict[str, Any]] = {
    "4XX": {"model": ErrorResponse, "description": "请求被拒绝；detail 说明原因"},
}


def ok(model: type[BaseModel], status: int = 200) -> dict[int | str, dict[str, Any]]:
    """路由的 `responses=` 参数：成功响应挂 model，外加统一的 4xx 说明。"""
    return {status: {"model": model}, **ERRORS}


def tidy_openapi(schema: dict[str, Any]) -> dict[str, Any]:
    """把响应 schema 里与 `$ref` 并排的兄弟键去掉。

    路由的返回注解仍是 `dict[str, Any]`（运行期行为不变），FastAPI 会把它的
    `type` / `additionalProperties` / `title` 与 `responses=` 给的 `$ref` 合并到
    同一个对象里。多数代码生成器遇到 `$ref` 只认引用，少数会被兄弟键干扰，
    这里统一收成纯引用。就地修改并返回，重复调用无副作用。
    """
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            if not isinstance(operation, dict):
                continue
            for response in operation.get("responses", {}).values():
                for media in (response.get("content") or {}).values():
                    body = media.get("schema")
                    if isinstance(body, dict) and "$ref" in body and len(body) > 1:
                        media["schema"] = {"$ref": body["$ref"]}
    return schema
