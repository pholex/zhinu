"""本轮 Stop 证据的有界副本；不从模型声明推断执行或验收结论。"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import json
from typing import Any

from . import media
from .events import ToolCompleted, ToolDenied, ToolPending, ToolRunning

TOOL_LIMIT = 32
UPDATE_LIMIT = 8
TEXT_LIMIT = 8_000
OUTPUT_LIMIT = 4_000
ARGUMENT_LIMIT = 2_000


def excerpt(text: str, limit: int) -> dict[str, Any]:
    """同时保住开头和末尾；元数据标记省略，不把片段冒充完整证据。"""
    size = len(text)
    if size > limit:
        head = limit // 2
        text = text[:head] + "\n…\n" + text[-(limit - head):]
    return {"text": text, "original_chars": size, "truncated": size > limit}


class StopSnapshot:
    def __init__(self, user_input: str | list[dict[str, Any]], turn: int) -> None:
        self.turn = turn
        self.request = excerpt(media.text_of(user_input), TEXT_LIMIT)
        self.nontext_input = isinstance(user_input, list) and any(
            part.get("type") != "text" for part in user_input
        )
        self.updates: deque[dict[str, Any]] = deque(maxlen=UPDATE_LIMIT)
        self.tools: deque[dict[str, Any]] = deque(maxlen=TOOL_LIMIT)
        self.update_count = 0
        self.tool_count = 0
        self.started_count = 0
        self.active: dict[str, Any] | None = None

    def steer(self, text: str) -> None:
        self.update_count += 1
        self.updates.append({"sequence": self.update_count, **excerpt(text, ARGUMENT_LIMIT)})

    def requested(self, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            self.tool_count += 1
            function = call.get("function", {})
            self.tools.append({
                "sequence": self.tool_count,
                "call_id": excerpt(str(call.get("id", "")), 256),
                "tool": excerpt(str(function.get("name", "")), 256),
                "arguments": excerpt(str(function.get("arguments") or "{}"), ARGUMENT_LIMIT),
                "arguments_source": "model_request",
                "execution": "not_started", "ok": None, "denied_by": None,
                "result": None, "result_source": None,
            })

    def begin(self) -> None:
        # 执行器逐个按请求顺序调用。用序号而不是 call_id 配对，容忍跨步重用 id；
        # 大批次前面的条目被裁剪后，也不能把它们的结果错配给保留下来的调用。
        self.started_count += 1
        self.active = next((row for row in self.tools
                            if row["sequence"] == self.started_count), None)

    def observe(self, event: Any) -> None:
        row = self.active
        if row is None:
            return
        if isinstance(event, (ToolPending, ToolRunning)):
            self.update_arguments(event.name, event.args)
            if isinstance(event, ToolRunning):
                row["execution"] = "running"
        elif isinstance(event, ToolDenied):
            row["execution"] = "denied"
            row["denied_by"] = event.by
        elif isinstance(event, ToolCompleted):
            row["execution"] = "returned"
            row["ok"] = event.ok
            row["result"] = excerpt(event.output, OUTPUT_LIMIT)
            row["result_source"] = "tool_completed_event"

    def update_arguments(self, name: str, args: dict[str, Any]) -> None:
        if self.active is not None:
            self.active["tool"] = excerpt(name, 256)
            self.active["arguments"] = excerpt(
                json.dumps(args, ensure_ascii=False, default=str), ARGUMENT_LIMIT
            )
            self.active["arguments_source"] = "runtime"

    def finish(self, message: dict[str, Any], *, handled: bool = False) -> None:
        # 包括无合法参数、工具不存在、审批拒绝等没有 ToolCompleted 的路径。
        if handled and self.active is not None:
            self.active["execution"] = "returned"
        if self.active is not None and self.active["result"] is None:
            self.active["result"] = excerpt(media.text_of(message.get("content")), OUTPUT_LIMIT)
            self.active["result_source"] = "runtime_response"
        self.active = None

    def interrupted(self) -> None:
        if self.active is not None:
            self.active["execution"] = "interrupted"
            # 异常路径可能发出诊断性的 ToolCompleted，并不证明动作已回滚。
            self.active["ok"] = None
        self.active = None

    def payload(self, last_text: str, goal: str) -> dict[str, Any]:
        tools = list(self.tools)
        result = {
            "version": 1, "scope": "current_turn", "turn": self.turn,
            "request": self.request, "user_updates": list(self.updates),
            "goal": excerpt(goal, ARGUMENT_LIMIT) if goal else None,
            "final_response": excerpt(last_text, TEXT_LIMIT), "tool_calls": tools,
            "coverage": {
                "tool_calls_seen": self.tool_count,
                "tool_calls_omitted": self.tool_count - len(tools),
                "user_updates_omitted": self.update_count - len(self.updates),
                "missing_result_sequences": [row["sequence"] for row in tools if row["result"] is None],
                "nontext_input_omitted": self.nontext_input,
                "tool_output_completeness": "unknown",
                "not_included": ["prior_turns", "injected_context", "artifact_verification",
                                 "background_task_state"],
            },
        }
        # SDK hook 可以修改收到的字典，不能污染下一次记录或 Agent 历史。
        return deepcopy(result)
