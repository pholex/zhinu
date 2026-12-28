"""Vertex AI 快速模式的联网搜索：generateContent + 内置 googleSearch 工具。

**为什么是又一条通道**：Vertex 快速模式的 key（GOOGLE_API_KEY）与 Gemini API 的 key
（GEMINI_API_KEY）互不通用——前者只认 aiplatform.googleapis.com，在
generativelanguage.googleapis.com 上是 403；Vertex 上也没有 Interactions API（404）。
所以这把 key 的搜索走 Vertex 原生的 generateContent，与 gemini_search.py 并列。

快速模式不带项目与区域：端点是 `/v1/publishers/google/models/<型号>:generateContent`，
key 放 `x-goog-api-key` 头。2026-12-14 用真实 key 实测：gemini-3.8-flash 返回
`groundingMetadata`（webSearchQueries / groundingChunks / searchEntryPoint），
`usageMetadata` 里思考 token 单列在 thoughtsTokenCount、不含在 candidatesTokenCount 内。
2026-12-15 搜索型号换成 gemini-4-hydrogen，同一把 key 复测两次都返回带来源的结论。

⚠️ 来源地址是 vertexaisearch.cloud.google.com 的跳转链接，不是原始网址；每条只附带
站点域名，所以来源按「域名：跳转链接」列出。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import netproxy
from .mcp import _redact

ENDPOINT = "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent"
KEY_ENVS = ("GOOGLE_API_KEY",)
MAX_OUTPUT_TOKENS = 4096
#  来源是不透明的长跳转链接，多了只是挤占主上下文
MAX_SOURCES = 8

_STATUS_HINTS = {
    400: "请求无效",
    401: "GOOGLE_API_KEY 无效或已过期",
    402: "账户额度已用完，需要到 Google Cloud 开通或充值",
    403: "这个 key 不能调用 Vertex AI（需要 Vertex 快速模式的 key；Gemini API 的 key 请用 gemini 后端）",
    404: "搜索模型或接口不存在",
    429: "触发了速率或搜索配额限制",
}


@dataclass
class SearchResult:
    """一次搜索的结果。error 非空时其余字段只有 token 计数可信。"""

    answer: str = ""
    sources: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    error: str = ""


def search(api_key: str, model: str, query: str, instructions: str, timeout) -> SearchResult:
    """发一次带 googleSearch 的 generateContent。网络层异常原样抛出，由调用方兜文案。

    固定服务端点不跟重定向——带 key 的请求头不该被转发到别的主机。
    """
    payload = {
        "contents": [{"role": "user", "parts": [{"text": query}]}],
        "systemInstruction": {"parts": [{"text": instructions}]},
        "tools": [{"googleSearch": {}}],
        "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS},
    }
    with netproxy.http_client() as client:
        client.follow_redirects = False
        response = client.post(
            ENDPOINT.format(model=model),
            json=payload,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            timeout=timeout,
        )
    if response.status_code != 200:
        return SearchResult(error=_status_message(response))
    try:
        body = response.json()
    except ValueError:
        return SearchResult(error="Vertex 联网搜索返回了无法解析的响应，请稍后重试。")
    if not isinstance(body, dict):
        return SearchResult(error="Vertex 联网搜索返回了意外的响应形态，请稍后重试。")
    return parse(body)


def parse(body: dict) -> SearchResult:
    """从 generateContent 响应里取正文、来源与 token 数。

    只认真正搜过的结论：没有搜索词或没有来源的正文是模型凭记忆写的，
    不能当成已核实的搜索结论交给主模型。
    """
    result = SearchResult()
    usage = body.get("usageMetadata")
    if isinstance(usage, dict):
        result.input_tokens = _int(usage.get("promptTokenCount")) + _int(usage.get("toolUsePromptTokenCount"))
        result.output_tokens = _int(usage.get("candidatesTokenCount")) + _int(usage.get("thoughtsTokenCount"))

    candidates = _dicts(body.get("candidates"))
    candidate = candidates[0] if candidates else {}
    content = candidate.get("content")
    parts = _dicts(content.get("parts")) if isinstance(content, dict) else []
    #  thought 部件是思考摘要，不是结论
    result.answer = "".join(
        part["text"] for part in parts if isinstance(part.get("text"), str) and not part.get("thought")
    ).strip()

    grounding = candidate.get("groundingMetadata")
    grounding = grounding if isinstance(grounding, dict) else {}
    queries = grounding.get("webSearchQueries")
    searched = isinstance(queries, list) and any(isinstance(q, str) and q for q in queries)
    seen: set[str] = set()
    for chunk in _dicts(grounding.get("groundingChunks")):
        web = chunk.get("web")
        uri = web.get("uri") if isinstance(web, dict) else None
        if not isinstance(uri, str) or not uri or uri in seen:
            continue
        seen.add(uri)
        if len(result.sources) < MAX_SOURCES:
            label = web.get("domain") or web.get("title")
            result.sources.append(f"{label}：{uri}" if isinstance(label, str) and label else uri)

    finish = candidate.get("finishReason")
    if finish != "STOP":
        result.error = f"Vertex 联网搜索未完成（finishReason={finish!r}），请缩小查询范围重试。"
    elif not searched or not result.sources:
        result.error = "Vertex 未返回搜索调用与来源，不能把模型正文作为已核实的搜索结论。"
    return result


def _status_message(response) -> str:
    code = response.status_code
    hint = _STATUS_HINTS.get(code)
    if hint is None:
        hint = "Vertex 搜索服务暂时不可用" if code >= 500 else "搜索请求被拒绝"
    detail = ""
    try:
        body = response.json()
        #  Google 的错误正文有时是数组包着的 [{"error": …}]，有时是裸对象
        if isinstance(body, list) and body:
            body = body[0]
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            detail = error["message"]
    except (ValueError, AttributeError):
        detail = response.text
    detail = _redact(detail.strip())[:200] if isinstance(detail, str) else ""
    message = f"{hint}（HTTP {code}）。"
    if detail:
        message += f" 服务端说明：{detail}"
    if code in (408, 429) or code >= 500:
        message += " 这类错误可以等一会再试一次。"
    else:
        message += " 不要原样重试；请换个搜索后端或改用其它途径。"
    return message


def _int(value) -> int:
    return value if type(value) is int and value > 0 else 0


def _dicts(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
