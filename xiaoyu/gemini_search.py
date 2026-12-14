"""Gemini 的联网搜索：Interactions API + 内置 google_search 工具。

**为什么单独一条通道**：主对话走 Google 的 OpenAI 兼容端点（见 providers.py 的
gemini 条目），那条路的官方文档没有承诺内置搜索可用；搜索能力挂在原生的
Interactions API 上。所以搜索单独发一次原生请求，主对话协议不变——与 DeepSeek
搜索单独走 Messages 是同一个取舍。

一次性调用：`store=false`，不在服务端留会话，也不续接上一轮。

响应形态（官方文档，Api-Revision 2026-05-20）：顶层 `status` / `steps` / `usage`；
`steps` 里 `google_search_call` 是搜索调用，`google_search_result` 是结果，
`model_output.content[]` 的 text 项带正文与 `url_citation` 注解。
字段全部防御式读取。2026-12-14 / 12-15 用真实 key 实测（gemini-3.8-flash、gemini-4-hydrogen）：
正文、来源与用量都按这份形态解析出来，未见出入。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import netproxy
from .mcp import _redact

API_REVISION = "2026-05-20"
MAX_OUTPUT_TOKENS = 4096
#  搜索是有界辅助任务：思考压到最低档，把输出预算留给带来源的结论
THINKING_LEVEL = "low"

_STATUS_HINTS = {
    400: "请求无效",
    401: "GEMINI_API_KEY 无效或已过期",
    402: "Gemini 账户的预付费额度已用完，需要到 AI Studio 充值",
    403: "这个 key 没有使用 Google 搜索的权限，或所在地区不可用",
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


def endpoint(base_url: str) -> str:
    """从 provider 的 OpenAI 兼容地址推出 Interactions 地址（同一主机、同一版本段）。"""
    return base_url.rstrip("/").removesuffix("/openai") + "/interactions"


def search(provider, model: str, query: str, instructions: str, timeout) -> SearchResult:
    """发一次带 google_search 的 interaction。网络层异常原样抛出，由调用方兜文案。

    固定服务端点不跟重定向——带 key 的请求头不该被转发到别的主机。
    """
    payload = {
        "model": model,
        "input": query,
        "system_instruction": instructions,
        "tools": [{"type": "google_search"}],
        "generation_config": {
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "thinking_level": THINKING_LEVEL,
        },
        "store": False,
    }
    with netproxy.http_client() as client:
        client.follow_redirects = False
        response = client.post(
            endpoint(provider.base_url),
            json=payload,
            headers={
                "x-goog-api-key": provider.api_key,
                "Content-Type": "application/json",
                "Api-Revision": API_REVISION,
            },
            timeout=timeout,
        )
    if response.status_code != 200:
        return SearchResult(error=_status_message(response))
    try:
        body = response.json()
    except ValueError:
        return SearchResult(error="Gemini 联网搜索返回了无法解析的响应，请稍后重试。")
    if not isinstance(body, dict):
        return SearchResult(error="Gemini 联网搜索返回了意外的响应形态，请稍后重试。")
    return parse(body)


def parse(body: dict) -> SearchResult:
    """从 interaction 响应里取正文、来源与 token 数。

    只认真正搜过的结论：没有搜索调用或没有来源的正文是模型凭记忆写的，
    不能当成已核实的搜索结论交给主模型。
    """
    result = SearchResult()
    usage = body.get("usage")
    if isinstance(usage, dict):
        result.input_tokens = _int(usage.get("total_input_tokens"))
        #  思考 token 单列在 total_thought_tokens，按输出价计，一并记进输出
        result.output_tokens = _int(usage.get("total_output_tokens")) + _int(usage.get("total_thought_tokens"))

    steps = body.get("steps")
    steps = [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    texts: list[str] = []
    cited: list[str] = []
    returned: list[str] = []
    searched = False
    for step in steps:
        kind = step.get("type")
        if kind == "google_search_call":
            searched = True
        elif kind == "google_search_result":
            for item in _dicts(step.get("result")):
                _add(returned, item.get("url"))
        elif kind == "model_output":
            for part in _dicts(step.get("content")):
                if part.get("type") != "text":
                    continue
                if isinstance(part.get("text"), str) and part["text"]:
                    texts.append(part["text"])
                for annotation in _dicts(part.get("annotations")):
                    if annotation.get("type") == "url_citation":
                        _add(cited, annotation.get("url"))
    #  正文引用的排前面；结果里有但正文没引用的不算来源
    result.sources = cited or returned
    result.answer = "\n".join(texts).strip()

    status = body.get("status")
    if status != "completed":
        result.error = f"Gemini 联网搜索未完成（status={status!r}），请缩小查询范围重试。"
    elif not searched or not result.sources:
        result.error = "Gemini 未返回搜索调用与来源，不能把模型正文作为已核实的搜索结论。"
    return result


def _status_message(response) -> str:
    code = response.status_code
    hint = _STATUS_HINTS.get(code)
    if hint is None:
        hint = "Gemini 搜索服务暂时不可用" if code >= 500 else "搜索请求被拒绝"
    detail = ""
    try:
        body = response.json()
        #  Google 的错误正文有时是数组包着的 [{"error": …}]（实测 403 如此），有时是裸对象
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


def _add(found: list[str], url) -> None:
    if isinstance(url, str) and url and url not in found:
        found.append(url)
