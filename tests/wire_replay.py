"""按网络字节回放模型端点的响应：真 SDK 解析、真传输层翻译，只把网络换掉。

脚本桩（scripted）和快照回放都接在传输层之上，喂给内核的是已经翻译好的
chunk——SDK 怎么解析 SSE、三条协议各自怎么翻成内核词汇，那一层它们测不到。
这里把录好的响应正文原样交给 SDK，从 HTTP 这一层往上全是真代码。

一份录制（cassette）是 tests/fixtures/http_replay/ 下的一个 JSON：

    {"exchanges": [
        {"request": {"method": "POST", "path": "/v1/chat/completions",
                     "body": {"model": "m", "stream": true}},
         "response": {"status": 200, "content_type": "text/event-stream",
                      "body_file": "x-1.sse"}}
    ]}

纪律：
- 每段响应只用一次、按顺序用；录制用完后还有请求、或测试结束时还有没用掉的，
  都算失败——多发一次请求和少发一次请求都是行为变化。
- request.body 是"至少要有这些"的子集比对，不是全等：system prompt、工具清单
  这类与协议契约无关的内容不进录制，改提示词不必重录。
- 录制里不存请求头，也就不可能存进密钥；正文落盘前再扫一遍（见 scan_secrets）。
- 没有覆盖已有录制的模式：要重录就先删旧文件，让 diff 看得见。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import httpx2

FIXTURES = Path(__file__).parent / "fixtures" / "http_replay"

#  长得像凭据的东西：带厂商前缀的 key、Bearer 头、AWS 访问键、JWT
_SECRET_SHAPES = (
    re.compile(r"\b(?:sk|pk|rk|xai|gsk)-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
)


def scan_secrets(text: str) -> list[str]:
    """正文里长得像凭据的片段（只回开头几个字符，报错信息里不把原文再印一遍）。"""
    return [match.group(0)[:8] + "…" for shape in _SECRET_SHAPES for match in shape.finditer(text)]


def _missing(expected: Any, actual: Any, where: str = "body") -> str | None:
    """expected 是不是 actual 的子集；不是就说出第一处对不上的位置。"""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{where}：应为对象，实际 {type(actual).__name__}"
        for key, value in expected.items():
            if key not in actual:
                return f"{where}.{key}：缺失"
            if (problem := _missing(value, actual[key], f"{where}.{key}")) is not None:
                return problem
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return f"{where}：列表长度应为 {len(expected)}"
        for index, value in enumerate(expected):
            if (problem := _missing(value, actual[index], f"{where}[{index}]")) is not None:
                return problem
        return None
    return None if expected == actual else f"{where}：应为 {expected!r}，实际 {actual!r}"


class Cassette:
    """一份录制的回放器。用作 httpx2.MockTransport 的 handler。"""

    def __init__(self, name: str, directory: Path = FIXTURES) -> None:
        self.directory = directory
        self.name = name
        document = json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))
        self.exchanges: list[dict[str, Any]] = document["exchanges"]
        self.served = 0
        self.problems: list[str] = []
        self.requests: list[dict[str, Any]] = []

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def http_client(self) -> httpx2.Client:
        return httpx2.Client(trust_env=False, transport=self.transport())

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = None
        self.requests.append({"method": request.method, "path": request.url.path, "body": body})
        if self.served >= len(self.exchanges):
            return self._refuse(f"录制只有 {len(self.exchanges)} 段，第 {self.served + 1} 个请求没有可用的响应")
        exchange = self.exchanges[self.served]
        expected = exchange.get("request", {})
        index = self.served + 1
        for key, actual in (("method", request.method), ("path", request.url.path)):
            if key in expected and expected[key] != actual:
                return self._refuse(f"第 {index} 个请求的 {key} 应为 {expected[key]!r}，实际 {actual!r}")
        if "body" in expected and (problem := _missing(expected["body"], body)) is not None:
            return self._refuse(f"第 {index} 个请求与录制不符——{problem}")
        self.served += 1
        response = exchange["response"]
        if "body_file" in response:
            content = (self.directory / response["body_file"]).read_bytes()
        else:
            content = str(response.get("body", "")).encode("utf-8")
        headers = {"content-type": response.get("content_type", "application/json")}
        headers.update(response.get("headers", {}))
        return httpx2.Response(int(response.get("status", 200)), headers=headers, content=content)

    def _refuse(self, problem: str) -> httpx2.Response:
        #  在 handler 里抛断言会被 SDK 包成连接错误再重试；记下来、回 400，
        #  由 verify() 把真正的原因抛给测试
        self.problems.append(problem)
        return httpx2.Response(400, json={"error": {"message": f"与录制不符：{problem}"}})

    def verify(self) -> None:
        """请求都对得上、录制恰好用完。测试收尾时必须调。"""
        if self.problems:
            raise AssertionError("；".join(self.problems))
        if self.served != len(self.exchanges):
            raise AssertionError(
                f"录制 {self.name} 有 {len(self.exchanges)} 段，只用掉 {self.served} 段"
            )


class Recorder:
    """把一次真实往返录成 cassette：包在真传输外面，原样放行、旁路留底。

    只在人手动跑的时候用（要真密钥、真花钱），CI 里拒绝工作。录下来的
    request.body 只留 keep 点名的顶层键——system prompt、工具清单和本机对话
    不进仓库。
    """

    def __init__(
        self, name: str, inner: httpx2.BaseTransport, *, directory: Path = FIXTURES,
        keep: tuple[str, ...] = ("model", "stream"),
    ) -> None:
        if os.environ.get("CI"):
            raise RuntimeError("CI 里不录制：录制要真端点，结果也不该由流水线悄悄改写")
        if (directory / f"{name}.json").exists():
            raise FileExistsError(f"{name}.json 已存在：要重录先删掉旧录制")
        self.name, self.inner, self.directory, self.keep = name, inner, directory, keep
        self.exchanges: list[dict[str, Any]] = []
        self.bodies: list[bytes] = []

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        response = self.inner.handle_request(request)
        content = response.read()
        try:
            sent = json.loads(request.content) if request.content else {}
        except ValueError:
            sent = {}
        index = len(self.exchanges) + 1
        streamed = "event-stream" in response.headers.get("content-type", "")
        suffix = "sse" if streamed else "txt"
        self.exchanges.append({
            "request": {
                "method": request.method, "path": request.url.path,
                "body": {key: sent[key] for key in self.keep if key in sent},
            },
            "response": {
                "status": response.status_code,
                "content_type": response.headers.get("content-type", "application/json"),
                "body_file": f"{self.name}-{index}.{suffix}",
            },
        })
        self.bodies.append(content)
        return httpx2.Response(
            response.status_code,
            headers={"content-type": response.headers.get("content-type", "application/json")},
            content=content,
        )

    def save(self) -> Path:
        """落盘。任何一段正文里有长得像凭据的东西就整份不写。"""
        document = json.dumps({"exchanges": self.exchanges}, ensure_ascii=False, indent=2) + "\n"
        texts = [document] + [body.decode("utf-8", errors="replace") for body in self.bodies]
        if found := [hit for text in texts for hit in scan_secrets(text)]:
            raise ValueError(f"录制里有疑似凭据（{', '.join(found)}），没有写盘")
        self.directory.mkdir(parents=True, exist_ok=True)
        for exchange, body in zip(self.exchanges, self.bodies):
            (self.directory / exchange["response"]["body_file"]).write_bytes(body)
        path = self.directory / f"{self.name}.json"
        path.write_text(document, encoding="utf-8")
        return path
