"""只读会话聚合：一场会话把请求花在了哪里。只出计数与用量，不含任何正文。

`sessions inspect` 回答"第几行发生了什么"，这里回答"整场下来比例如何"：
多少请求只是在改计划、有没有并行发过调用、哪几次请求整段没命中缓存、
回答写了多长、护栏各触发了几次。旧日志缺的字段显示为未记录，不猜。
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
import statistics
from typing import Any

from . import fsguard, media, ui

#  每场会话都有、与"会话怎么跑的"无关的记账事件：不进事件计数
_BOOKKEEPING = frozenset({
    "meta", "request", "usage", "checkpoint", "suggestions", "world_state", "notify",
    "model", "exit", "approval", "system_prompt",
})
#  整段没命中缓存才值得点名：小请求没命中不说明什么
COLD_MIN_PROMPT = 20_000
_PLAN_TOOL = "update_plan"


def _when(record: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str(record.get("ts") or ""))
    except ValueError:
        return None


def analyze_session(path: Path) -> dict[str, Any]:
    """扫一遍会话日志，返回聚合结果（全是数字和工具名，可直接转 JSON）。"""
    fsguard.require_regular(path)
    turns = corrupt = 0
    first_at: datetime | None = None
    last_at: datetime | None = None
    requests: list[dict[str, Any]] = []
    models: dict[str, Counter] = {}
    tools: Counter = Counter()
    events: Counter = Counter()
    approvals: Counter = Counter()
    tool_messages = parallel_messages = plan_only_requests = 0
    failed_results = denied_results = 0
    answer_tokens: list[int] = []
    result_sizes: list[tuple[int, str]] = []
    call_names: dict[str, str] = {}
    phantom_nudged = phantom_silent = 0
    usage: dict[str, Any] | None = None
    current: dict[str, Any] | None = None

    with path.open("rb") as handle:
        remaining = handle.seek(0, 2)
        handle.seek(0)
        while remaining:
            line = handle.readline(remaining)
            if not line:
                break
            remaining -= len(line)
            try:
                record = json.loads(line.decode("utf-8", errors="replace"))
                if not isinstance(record, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                corrupt += 1
                continue
            at = _when(record)
            if at is not None:
                first_at = first_at or at
                last_at = at
            role, event = record.get("role"), record.get("event")
            if role == "user":
                if not media.is_injected_message(record):
                    turns += 1
            elif role == "assistant":
                calls = [
                    str((call.get("function") or {}).get("name") or "tool")
                    for call in record.get("tool_calls") or []
                    if isinstance(call, dict) and isinstance(call.get("function") or {}, dict)
                ]
                for call, name in zip(record.get("tool_calls") or [], calls):
                    if isinstance(call, dict):
                        call_names[str(call.get("id") or "")] = name
                tools.update(calls)
                if calls:
                    tool_messages += 1
                    parallel_messages += len(calls) > 1
                    plan_only_requests += all(name == _PLAN_TOOL for name in calls)
                elif current is not None and isinstance(current.get("completion_tokens"), int):
                    if media.text_of(record.get("content")).strip():
                        answer_tokens.append(current["completion_tokens"])
            elif role == "tool":
                text = media.text_of(record.get("content"))
                name = call_names.get(str(record.get("tool_call_id") or ""), "tool")
                result_sizes.append((len(text), name))
                denied = text.startswith("用户拒绝了这次工具调用") or (
                    text.startswith("ERROR:") and any(w in text for w in ("已拦截", "按拒绝处理", "hook 拦截"))
                )
                exit_match = re.match(r"exit_status:\s*(-?\d+)", text)
                denied_results += denied
                failed_results += (not denied) and (
                    text.startswith("ERROR") or bool(exit_match and int(exit_match[1]) != 0)
                )
            elif event == "request":
                current = {**record, "at": at}
                requests.append(current)
                key = f"{record.get('provider', '')}/{record.get('model', '')}"
                bucket = models.setdefault(key, Counter())
                bucket["requests"] += 1
                for field in ("total_ms", "prompt_tokens", "completion_tokens", "cached_tokens"):
                    if isinstance(record.get(field), int):
                        bucket[field] += record[field]
            elif event == "usage":
                usage = record
            elif event == "approval":
                approvals[str(record.get("via") or "unknown")] += 1
            elif event == "phantom_edit_claim":
                if record.get("nudged") is False:
                    phantom_silent += 1
                else:
                    phantom_nudged += 1
                events["phantom_edit_claim"] += 1
            elif event and event not in _BOOKKEEPING:
                events[str(event)] += 1

    ok = [r for r in requests if r.get("outcome") == "ok"]
    prompts = [r["prompt_tokens"] for r in ok if isinstance(r.get("prompt_tokens"), int)]
    #  端点报不报缓存命中：有任何一次请求带正数才算报了；全是 0 分不清"没命中"与"不报"
    cache_recorded = any(isinstance(r.get("cached_tokens"), int) for r in ok)
    cache_reported = any((r.get("cached_tokens") or 0) > 0 for r in ok)
    cold: list[dict[str, Any]] = []
    if cache_reported:
        previous: datetime | None = None
        for index, record in enumerate(requests, start=1):
            at = record.get("at")
            if (
                record.get("outcome") == "ok"
                and record.get("cached_tokens") == 0
                and (record.get("prompt_tokens") or 0) >= COLD_MIN_PROMPT
            ):
                idle = None
                if previous is not None and at is not None:
                    started = at.timestamp() - (record.get("total_ms") or 0) / 1000
                    idle = max(0, round(started - previous.timestamp()))
                cold.append({"request": index, "prompt_tokens": record["prompt_tokens"], "idle_s": idle})
            if at is not None:
                previous = at
    total_calls = sum(tools.values())
    largest = sorted(result_sizes, reverse=True)[:5]
    return {
        "path": str(path),
        "started": first_at.isoformat() if first_at else None,
        "ended": last_at.isoformat() if last_at else None,
        "span_s": round((last_at - first_at).total_seconds()) if first_at and last_at else None,
        "turns": turns,
        "corrupt_lines": corrupt,
        "requests": {
            "total": len(requests),
            "failed": sum(1 for r in requests if r.get("outcome") in ("error", "empty")),
            "retries": sum(1 for r in requests if (r.get("attempt") or 1) > 1),
            "total_ms": sum(r.get("total_ms") or 0 for r in requests),
            "by_model": {key: dict(value) for key, value in sorted(models.items())},
        },
        "context": {
            "first_prompt_tokens": prompts[0] if prompts else None,
            "last_prompt_tokens": prompts[-1] if prompts else None,
            "max_prompt_tokens": max(prompts) if prompts else None,
        },
        "cache": {
            "recorded": cache_recorded,
            "reported": cache_reported,
            "prompt_tokens": sum(prompts) if cache_reported else None,
            "cached_tokens": sum(r.get("cached_tokens") or 0 for r in ok) if cache_reported else None,
            "cold_requests": cold,
        },
        "tools": {
            "calls": total_calls,
            "by_name": dict(tools.most_common()),
            "messages_with_calls": tool_messages,
            "parallel_messages": parallel_messages,
            "failed_results": failed_results,
            "denied_results": denied_results,
            "largest_results": [{"tool": name, "chars": size} for size, name in largest],
        },
        "plan": {
            "updates": tools.get(_PLAN_TOOL, 0),
            "plan_only_requests": plan_only_requests,
            "share_of_requests": round(plan_only_requests / len(requests), 4) if requests else None,
        },
        "answers": {
            "count": len(answer_tokens),
            "completion_tokens": sum(answer_tokens),
            "median_tokens": round(statistics.median(answer_tokens)) if answer_tokens else None,
            "max_tokens": max(answer_tokens) if answer_tokens else None,
        },
        "approvals": dict(approvals),
        "claims": {"nudged": phantom_nudged, "recap_only": phantom_silent},
        "events": dict(sorted(events.items())),
        "usage": {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "cached_tokens") if k in usage}
        if usage else None,
    }


def _n(value: Any) -> str:
    return f"{value:,}" if isinstance(value, int) else "未记录"


def _duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "未记录"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分 {secs} 秒" if minutes else f"{secs} 秒"


def _share(part: int, whole: int) -> str:
    return f"{part / whole:.1%}" if whole else "—"


def render_analysis(report: dict[str, Any]) -> str:
    requests, tools, plan = report["requests"], report["tools"], report["plan"]
    cache, answers, context = report["cache"], report["answers"], report["context"]
    lines = [
        f"会话聚合：{ui.strip_sequences(report['path'])}",
        f"{report['turns']} 个用户输入段 · {requests['total']} 次请求 · 跨度 {_duration(report['span_s'])}"
        f" · 请求耗时合计 {_duration(requests['total_ms'] / 1000)}",
        "",
        "请求",
    ]
    for key, value in requests["by_model"].items():
        lines.append(
            f"  {ui.strip_sequences(key)}：{value.get('requests', 0)} 次 · 输入 {_n(value.get('prompt_tokens'))}"
            f" · 输出 {_n(value.get('completion_tokens'))}"
        )
    lines.append(f"  失败 {requests['failed']} · 重试 {requests['retries']}")
    lines.append(
        f"  上下文：首次 {_n(context['first_prompt_tokens'])} · 最后 {_n(context['last_prompt_tokens'])}"
        f" · 最大 {_n(context['max_prompt_tokens'])} tokens"
    )
    lines += ["", "缓存"]
    if not cache["recorded"]:
        lines.append("  逐请求命中未记录（旧日志）")
    elif not cache["reported"]:
        lines.append("  端点没有报过缓存命中，分不清没命中还是不报")
    else:
        lines.append(
            f"  命中 {_n(cache['cached_tokens'])} / {_n(cache['prompt_tokens'])}"
            f"（{_share(cache['cached_tokens'], cache['prompt_tokens'])}）"
            f" · 整段没命中的请求 {len(cache['cold_requests'])} 次"
        )
        for item in cache["cold_requests"][:10]:
            lines.append(
                f"    R{item['request']}：{_n(item['prompt_tokens'])} tokens，距上次请求 {_duration(item['idle_s'])}"
            )
    lines += ["", "工具"]
    lines.append(
        f"  {tools['calls']} 次调用 · {tools['messages_with_calls']} 条带调用的回复"
        f" · 其中一条里发多个调用的 {tools['parallel_messages']} 条"
    )
    names = " · ".join(f"{ui.strip_sequences(name)} {count}" for name, count in list(tools["by_name"].items())[:8])
    if names:
        lines.append(f"  {names}")
    lines.append(f"  结果异常 {tools['failed_results']} · 被拒 {tools['denied_results']}")
    if tools["largest_results"]:
        biggest = " · ".join(f"{ui.strip_sequences(i['tool'])} {i['chars']:,}" for i in tools["largest_results"])
        lines.append(f"  最大的几条结果（字符）：{biggest}")
    lines += ["", "计划"]
    lines.append(
        f"  update_plan {plan['updates']} 次 · 只改计划的请求 {plan['plan_only_requests']} 次"
        f"（占请求 {_share(plan['plan_only_requests'], requests['total'])}）"
    )
    lines += ["", "回答"]
    lines.append(
        f"  {answers['count']} 条正文收尾 · 输出 {_n(answers['completion_tokens'])} tokens"
        f" · 中位 {_n(answers['median_tokens'])} · 最长 {_n(answers['max_tokens'])}"
    )
    lines += ["", "放行与护栏"]
    if report["approvals"]:
        lines.append("  放行：" + " · ".join(f"{via} {count}" for via, count in sorted(report["approvals"].items())))
    else:
        lines.append("  放行原因未记录（旧日志，或没有需要审批的调用）")
    claims = report["claims"]
    lines.append(f"  产物对账：追问 {claims['nudged']} · 认作回顾 {claims['recap_only']}")
    others = {k: v for k, v in report["events"].items() if k != "phantom_edit_claim"}
    if others:
        lines.append("  其他事件：" + " · ".join(f"{ui.strip_sequences(k)} {v}" for k, v in others.items()))
    if report["corrupt_lines"]:
        lines.append(f"\n损坏的日志行：{report['corrupt_lines']}")
    return "\n".join(lines) + "\n"
