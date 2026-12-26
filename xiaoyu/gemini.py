"""把 Google 原生的 generateContent 包成 chat completions 的形状（第四只鸭子）。

同一套协议挂在两个主机上，key 互不通用，翻译是同一份（base_url 不同而已）：
- Gemini API（generativelanguage.googleapis.com/v1beta，GEMINI_API_KEY）
- Vertex AI 快速模式（aiplatform.googleapis.com/v1/publishers/google，GOOGLE_API_KEY）

**为什么必须有这一层**：Vertex 快速模式的 key 只认原生接口。2026-12-14 实测：Vertex
的 OpenAI 兼容端点带这把 key 是 400（要项目路径）、当 Bearer 是 401（只认 OAuth）；
generateContent / streamGenerateContent 则直接可用。Gemini API 那边原先走官方的
OpenAI 兼容端点，思考签名要从 tool_calls[].extra_content 里绕一道；走原生之后签名是
part 上的一等字段，两个主机共用一份实现与一份实测。

**为什么不动内核**：与 responses.py、messages.py 同一套路——外面看是
chat completions，里面说 generateContent。翻译发生在发出去的那一刻，历史仍是
chat-completions 形态，压缩 / 落盘 / resume / 跨协议切模型全部照旧。

**不走 SDK**：协议面只有两个 POST，用内核已有的 HTTP 栈直接发，不为它加依赖。

**思考签名**（2026-12-14 在 Vertex 的 gemini-3.8-flash 上逐条实测，同日在 Gemini API 的
gemini-4-carbon 上复测真签名回放与占位两条）：
- 工具调用的 part 带 `thoughtSignature`，并行调用只有第一路有；重放时缺了
  当前轮直接 400。签名走 `_reasoning` 私有键（与 thinking 回传同一条管线）存下来，
  按调用 id 对回去，只回给产出它的同一路由（provider + model）。
- 别家模型产的历史没有签名：每个带工具调用的 model 轮，在第一路调用上补官方的
  占位串（见 PLACEHOLDER_SIGNATURE），实测通过。
- 调用 id 可以用自己的、也可以不带；同一轮的工具结果必须并进同一条 user 内容、
  数量与调用对齐，拆开发是 400。

**依赖的内核不变量**：孤儿工具结果靠 `agent._repair_history` 在每次请求前清理，
这里不再兜。
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterator

import httpx2

from .errors import ContentFiltered, StreamFailed
from .responses import (
    OPERATOR_KEY,
    REASONING_KEY,
    STREAM_MAX_TOKENS,
    SYNC_MAX_TOKENS,
    Choice,
    Chunk,
    Completion,
    Delta,
    Function,
    Message,
    NonStreamChoice,
    PromptTokenDetails,
    Usage,
    _text_chunk,
    _tool_chunk,
)

#  官方给的校验逃生舱：历史里别家产的工具调用没有签名时用它占位
PLACEHOLDER_SIGNATURE = "skip_thought_signature_validator"
#  `_reasoning` items 里存签名的条目类型
SIGNATURE_ITEM = "thought_signature"

#  chat 的推理档位 → thinkingLevel。接口的枚举没有 none（实测 400）；none 落到 low
#  而不是枚举里更低的 minimal——gemini-3.8-flash 与 gemini-4-carbon 实测都不认 minimal
#  （400），low 是实测收得下的最低档。各型号实际认哪几档由 providers 的 effort_levels 按实测钳制
_THINKING_LEVELS = {
    "none": "low", "minimal": "minimal", "low": "low", "medium": "medium",
    "high": "high", "xhigh": "xhigh", "max": "max",
}

#  这几种停止原因是内容被拦，不是断流：重发多半同样被拦
_BLOCKED_REASONS = frozenset({
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT", "LANGUAGE", "MODEL_ARMOR",
})
#  模型把工具调用写坏了：这一轮作废，重发一次通常就好
_RETRYABLE_REASONS = frozenset({"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "OTHER"})


class GeminiError(Exception):
    """非 200 响应。带 `.status_code` / `.response` / `.body`：errors.classify 按这些
    鸭子属性分类（限流、额度、鉴权、超限…），不需要认识这个类。"""

    def __init__(self, response: httpx2.Response, body: Any) -> None:
        self.status_code = response.status_code
        self.response = response
        self.body = body if isinstance(body, dict) else {}
        error = self.body.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        if not isinstance(message, str) or not message:
            message = (response.text or "")[:500]
        status = error.get("status") if isinstance(error, dict) else None
        suffix = f" [{status}]" if isinstance(status, str) and status else ""
        super().__init__(f"Error code: {self.status_code} - {message}{suffix}")


# ---------- 请求方向：chat completions → generateContent ----------


def _split_system(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """摘出 system 文本：generateContent 只认顶层 systemInstruction。"""
    from . import media

    texts: list[str] = []
    rest: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "system":
            if text := media.text_of(message.get("content")):
                texts.append(text)
        else:
            rest.append(message)
    return "\n\n".join(texts), rest


def _load_arguments(raw: Any) -> dict[str, Any]:
    """tool_calls 的 arguments 是 JSON 字符串，functionCall.args 要对象；坏的一律 {}。"""
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _image_part(url: str) -> dict[str, Any] | None:
    """chat 的 image_url（media.inline 之后是 data URL 或外链）→ inlineData / fileData。"""
    if url.startswith("data:"):
        header, sep, payload = url.partition(";base64,")
        if sep:
            return {"inlineData": {"mimeType": header[len("data:"):], "data": payload}}
        return None
    return {"fileData": {"fileUri": url}} if url else None


def _to_parts(content: Any) -> list[dict[str, Any]]:
    """user / assistant 的内容 → parts。空文本不发（接口不收空 part）。"""
    if isinstance(content, str):
        return [{"text": content}] if content.strip() else []
    parts: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "image_url":
            if image := _image_part((part.get("image_url") or {}).get("url", "")):
                parts.append(image)
        elif (text := str(part.get("text") or "")).strip():
            parts.append({"text": text})
    return parts


def _signatures(message: dict[str, Any], model: str, provider: str) -> dict[str, str]:
    """这条 assistant 消息上可回放的签名（调用 id → 签名）。只认产出它的同一路由。"""
    reasoning = message.get(REASONING_KEY) or {}
    if reasoning.get("model") != model or (reasoning.get("provider") or "") != provider:
        return {}
    found: dict[str, str] = {}
    for item in reasoning.get("items") or []:
        if isinstance(item, dict) and item.get("type") == SIGNATURE_ITEM:
            if isinstance(item.get("id"), str) and isinstance(item.get("signature"), str):
                found[item["id"]] = item["signature"]
    return found


def _model_parts(message: dict[str, Any], model: str, provider: str) -> list[dict[str, Any]]:
    """assistant 消息 → model 轮的 parts：正文在前，工具调用在后。"""
    parts = _to_parts(message.get("content"))
    calls = message.get("tool_calls") or []
    signatures = _signatures(message, model, provider)
    #  "有签名可还原"以盖到这条消息的调用 id 为准：一个都对不上就等于没有，
    #  走占位——否则当前轮整条不带签名出网，正好撞上 400
    restorable = any(call.get("id") in signatures for call in calls)
    for position, call in enumerate(calls):
        function = call.get("function") or {}
        call_id = call.get("id")
        body: dict[str, Any] = {
            "name": function.get("name", ""),
            "args": _load_arguments(function.get("arguments")),
        }
        if isinstance(call_id, str) and call_id:
            body["id"] = call_id
        part: dict[str, Any] = {"functionCall": body}
        if restorable:
            if call_id in signatures:
                part["thoughtSignature"] = signatures[call_id]
        elif position == 0:
            #  上游的原始形状就是只有第一路带签名，占位也只补第一路
            part["thoughtSignature"] = PLACEHOLDER_SIGNATURE
        parts.append(part)
    return parts


def _to_contents(messages: list[dict[str, Any]], model: str, provider: str) -> list[dict[str, Any]]:
    """（已摘掉 system 的）消息列表 → contents。

    `role: tool` 在这里是 user 轮里的 functionResponse；同一轮的结果必须并进同一条
    user 内容（拆开发是 400）——内核是一次调用一条 tool 消息，这里把连续的合并。
    functionResponse 要带函数名，从它前面的工具调用里按 id 找回来。
    翻空了的消息整条丢弃；相邻同角色的内容合法。
    """
    contents: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    previous_was_tool = False
    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            response: dict[str, Any] = {
                "name": names.get(call_id, "") or "tool",
                #  response 必须是对象；内核的工具结果一定是纯字符串
                "response": {"result": message.get("content") or ""},
            }
            if isinstance(call_id, str) and call_id:
                response["id"] = call_id
            part = {"functionResponse": response}
            if previous_was_tool and contents:
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})
            previous_was_tool = True
            continue
        previous_was_tool = False
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                if isinstance(call.get("id"), str):
                    names[call["id"]] = (call.get("function") or {}).get("name", "")
            if parts := _model_parts(message, model, provider):
                contents.append({"role": "model", "parts": parts})
            continue
        content = message.get("content")
        if message.get(OPERATOR_KEY) and isinstance(content, str) and content:
            #  没有会话中的 system 角色：operator 条目作为 user 文本发，与不支持
            #  中途 system 的 Claude 型号同一处理
            contents.append({"role": "user", "parts": [{"text": content}]})
        elif parts := _to_parts(content):
            contents.append({"role": "user", "parts": parts})
    return contents


def to_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """工具 schema：chat 的 `{"function": {...}}` → 一组 functionDeclarations。

    参数走 parametersJsonSchema（收标准 JSON Schema，实测通过），不走只认 OpenAPI
    子集的 parameters——内核与 MCP 工具的 schema 都是标准 JSON Schema。
    """
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        if tool.get("type") != "function" or "function" not in tool:
            continue
        function = tool["function"]
        declaration: dict[str, Any] = {
            "name": function.get("name", ""),
            "description": function.get("description", ""),
        }
        if parameters := function.get("parameters"):
            declaration["parametersJsonSchema"] = parameters
        declarations.append(declaration)
    return [{"functionDeclarations": declarations}] if declarations else []


def _tool_config(value: Any) -> dict[str, Any] | None:
    """chat 的 tool_choice → toolConfig.functionCallingConfig。"""
    if isinstance(value, dict):
        name = (value.get("function") or {}).get("name") or value.get("name")
        if isinstance(name, str) and name:
            return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}
        return None
    mode = {"auto": "AUTO", "none": "NONE", "required": "ANY", "any": "ANY"}.get(value)
    return {"functionCallingConfig": {"mode": mode}} if mode else None


def to_request(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    stream: bool,
    extra: dict[str, Any],
    provider: str = "",
) -> dict[str, Any]:
    """拼出 generateContent 的请求体。认得的参数逐个翻译，其余一律不发——
    这个接口对未知字段是 400，内核私有键与别家协议的参数都不该漏出去。"""
    system_text, rest = _split_system(messages)
    request: dict[str, Any] = {"contents": _to_contents(rest, model, provider)}
    if system_text:
        request["systemInstruction"] = {"parts": [{"text": system_text}]}
    if tools and (converted := to_tools(tools)):
        request["tools"] = converted
        if config := _tool_config(extra.get("tool_choice")):
            request["toolConfig"] = config

    generation: dict[str, Any] = {
        "maxOutputTokens": (
            extra.get("max_tokens") or extra.get("max_completion_tokens")
            or (STREAM_MAX_TOKENS if stream else SYNC_MAX_TOKENS)
        ),
    }
    if level := _THINKING_LEVELS.get(extra.get("reasoning_effort") or ""):
        generation["thinkingConfig"] = {"thinkingLevel": level}
    if isinstance(stop := extra.get("stop"), (list, tuple)) and stop:
        generation["stopSequences"] = list(stop)
    elif isinstance(stop, str) and stop:
        generation["stopSequences"] = [stop]
    response_format = extra.get("response_format")
    if isinstance(response_format, dict):
        if response_format.get("type") == "json_object":
            generation["responseMimeType"] = "application/json"
        elif response_format.get("type") == "json_schema":
            schema = (response_format.get("json_schema") or {}).get("schema")
            if isinstance(schema, dict):
                generation["responseMimeType"] = "application/json"
                generation["responseJsonSchema"] = schema
    request["generationConfig"] = generation
    return request


# ---------- 响应方向：generateContent → chat completions ----------


def _usage(raw: Any) -> Usage | None:
    """usageMetadata → chat 的 usage。

    promptTokenCount 已含缓存命中的部分；思考 token 单列在 thoughtsTokenCount、
    不含在 candidatesTokenCount 内（实测 42 + 149 + 295 = 486），并入输出。
    """
    if not isinstance(raw, dict):
        return None
    count = lambda key: raw[key] if type(raw.get(key)) is int and raw[key] > 0 else 0  # noqa: E731
    return Usage(
        prompt_tokens=count("promptTokenCount") + count("toolUsePromptTokenCount"),
        completion_tokens=count("candidatesTokenCount") + count("thoughtsTokenCount"),
        prompt_tokens_details=PromptTokenDetails(count("cachedContentTokenCount"), 0),
        reported=type(raw.get("promptTokenCount")) is int,
    )


def _blocked(body: dict[str, Any]) -> str:
    """整个请求在生成前就被拦时的原因；没被拦返回空串。"""
    feedback = body.get("promptFeedback")
    reason = feedback.get("blockReason") if isinstance(feedback, dict) else None
    if isinstance(reason, str) and reason and reason != "BLOCK_REASON_UNSPECIFIED":
        detail = feedback.get("blockReasonMessage")
        return f"{reason}：{detail}" if isinstance(detail, str) and detail else reason
    return ""


def _candidate(body: dict[str, Any]) -> dict[str, Any]:
    candidates = body.get("candidates")
    first = candidates[0] if isinstance(candidates, list) and candidates else None
    return first if isinstance(first, dict) else {}


def _parts(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    return [part for part in parts if isinstance(part, dict)] if isinstance(parts, list) else []


def _call_fields(part: dict[str, Any]) -> tuple[str, str, str] | None:
    """functionCall part → (id, name, JSON 参数)。没给 id 的补一个（内核靠 id 配对结果）。"""
    call = part.get("functionCall")
    if not isinstance(call, dict):
        return None
    call_id = call.get("id")
    if not isinstance(call_id, str) or not call_id:
        call_id = "call_" + uuid.uuid4().hex[:24]
    args = call.get("args")
    return call_id, str(call.get("name") or ""), json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False)


def _finish(reason: Any) -> None:
    """按停止原因抛出该抛的；正常结束与截断不抛。"""
    if reason in _BLOCKED_REASONS:
        raise ContentFiltered(f"Google 拒绝了这次请求：{reason}")
    if reason in _RETRYABLE_REASONS:
        raise StreamFailed(f"Google 这一轮生成作废（finishReason={reason}）")


def stream_chunks(events: Iterator[Any]) -> Iterator[Chunk]:
    """SSE 事件流（每条是一份 GenerateContentResponse）→ chat completions chunk 流。

    工具调用是整块到的（不像别家按参数分片），一个 part 就是一次完整调用；
    分片下标按出现顺序自己编。收尾事件带 finishReason 与完整的 usageMetadata——
    没等到 finishReason 的流不算完成，半截正文不能悄悄当成完整回复。
    """
    usage: Usage | None = None
    finished = False
    calls = 0
    for body in events:
        if not isinstance(body, dict):
            continue
        if reason := _blocked(body):
            raise ContentFiltered(f"Google 拒绝了这次请求：{reason}")
        if isinstance(error := body.get("error"), dict):
            raise StreamFailed(f"Google 流中途报错：{error.get('message') or error}")
        candidate = _candidate(body)
        for part in _parts(candidate):
            if part.get("thought"):
                continue
            if fields := _call_fields(part):
                call_id, name, arguments = fields
                yield _tool_chunk(calls, id=call_id, function=Function(name=name, arguments=arguments))
                calls += 1
                if isinstance(signature := part.get("thoughtSignature"), str) and signature:
                    yield Chunk(reasoning=[{"type": SIGNATURE_ITEM, "id": call_id, "signature": signature}])
            elif isinstance(text := part.get("text"), str) and text:
                yield _text_chunk(text)
        usage = _usage(body.get("usageMetadata")) or usage
        if reason := candidate.get("finishReason"):
            _finish(reason)
            finished = True
            if reason == "MAX_TOKENS":
                yield Chunk(choices=[Choice(Delta(), finish_reason="length")])
    if not finished:
        raise StreamFailed("Google stream ended before finishReason")
    #  usage 收尾 chunk：choices 留空，与 OpenAI chat 流最后那个纯 usage chunk 同形
    yield Chunk(usage=usage or Usage(reported=False))


def to_completion(body: Any) -> Completion:
    """非流式响应 → chat completions 形状（摘要、标题这类同步调用走这条路）。"""
    body = body if isinstance(body, dict) else {}
    if reason := _blocked(body):
        raise ContentFiltered(f"Google 拒绝了这次请求：{reason}")
    candidate = _candidate(body)
    reason = candidate.get("finishReason")
    _finish(reason)
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for part in _parts(candidate):
        if part.get("thought"):
            continue
        if fields := _call_fields(part):
            call_id, name, arguments = fields
            tool_calls.append({"id": call_id, "type": "function",
                               "function": {"name": name, "arguments": arguments}})
        elif isinstance(text := part.get("text"), str):
            texts.append(text)
    return Completion(
        choices=[NonStreamChoice(Message(content="".join(texts), tool_calls=tool_calls or None),
                                 finish_reason="length" if reason == "MAX_TOKENS" else None)],
        usage=_usage(body.get("usageMetadata")),
    )


# ---------- client ----------


class _EventStream:
    """持有一次流式请求的 HTTP 资源：迭代产出解析好的事件，close 关流也关 client。

    streaming._Stream 在出错、读完或被打断时都会调 close——连接不会留给垃圾回收。
    """

    def __init__(self, http: httpx2.Client, response: httpx2.Response) -> None:
        self._http = http
        self._response = response

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for line in self._response.iter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                yield json.loads(payload)
            except (ValueError, RecursionError) as exc:
                raise StreamFailed("Google 流里出现了无法解析的事件") from exc

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._http.close()


def _error(response: httpx2.Response) -> GeminiError:
    try:
        body = response.json()
    except ValueError:
        body = None
    #  错误正文有时是数组包着的 [{"error": …}]（实测 403 如此），有时是裸对象
    if isinstance(body, list) and body:
        body = body[0]
    return GeminiError(response, body)


class Client:
    """Google 原生接口的最小 client：一个同步 POST，一个流式 POST。

    每次请求新建 HTTP client、用完关闭（流式的由 _EventStream.close 关）；固定服务
    端点不跟重定向——带 key 的请求头不该被转发到别的主机。重试不在这一层做，
    全部收归 agent._stream_with_recovery。
    """

    def __init__(self, base_url: str, api_key: str, timeout: Any,
                 headers: dict[str, str] | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._timeout = timeout
        self._headers = dict(headers or {})

    def _open(self) -> httpx2.Client:
        from . import netproxy

        http = netproxy.http_client()
        http.follow_redirects = False
        return http

    def _request_headers(self) -> dict[str, str]:
        return {**self._headers, "x-goog-api-key": self._key, "Content-Type": "application/json"}

    def generate(self, model: str, request: dict[str, Any]) -> dict[str, Any]:
        with self._open() as http:
            response = http.post(f"{self._base}/models/{model}:generateContent", json=request,
                                 headers=self._request_headers(), timeout=self._timeout)
            if response.status_code != 200:
                raise _error(response)
            try:
                body = response.json()
            except ValueError as exc:
                raise StreamFailed("Google 返回了无法解析的响应") from exc
        return body if isinstance(body, dict) else {}

    def stream(self, model: str, request: dict[str, Any]) -> _EventStream:
        http = self._open()
        try:
            response = http.send(
                http.build_request("POST", f"{self._base}/models/{model}:streamGenerateContent",
                                   params={"alt": "sse"}, json=request,
                                   headers=self._request_headers(), timeout=self._timeout),
                stream=True,
            )
            if response.status_code != 200:
                response.read()
                error = _error(response)
                response.close()
                raise error
        except BaseException:
            http.close()
            raise
        return _EventStream(http, response)


def create(client: Client, model: str, messages: list[dict[str, Any]],
           tools: list[dict[str, Any]] | None, stream: bool, extra: dict[str, Any],
           provider: str = "") -> Any:
    """Transport 的分派入口：翻译、发出、把响应翻回 chat 的形状。"""
    request = to_request(model, messages, tools, stream, extra, provider)
    if not stream:
        return to_completion(client.generate(model, request))
    from .streaming import translate_stream

    return translate_stream(client.stream(model, request), stream_chunks)
