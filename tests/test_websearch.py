"""web_search 工具：厂商 Responses / Messages 内置搜索，后端可配。"""

from __future__ import annotations

import types
import contextlib
import io
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from xiaoyu.agent import Usage
from xiaoyu.config import Config
from xiaoyu.providers import Provider, Registry
from xiaoyu.render import NullSink
from xiaoyu.websearch import MAX_ANSWER_CHARS, make_web_search_tool, search_command
from xiaoyu import bedrock_search, messages
from xiaoyu.providers import IAM_PLACEHOLDER_KEY


def _config(search_provider: str = "xai") -> Config:
    return Config(
        base_url="", model="m", workspace=Path("."), search_provider=search_provider
    )


class TestSearchCommand(unittest.TestCase):
    def test_switch_makes_existing_tool_available_and_uses_new_backend(self):
        config = _config("deepseek")
        registry = _registry(_response(top_citations=("https://example.com",)))
        usage = Usage()
        tool = make_web_search_tool(config, registry, usage, NullSink())
        self.assertFalse(tool.available())
        self.assertIn("已切换", search_command(config, registry, "xai"))
        self.assertTrue(tool.available())
        self.assertIn("grok-4.7", tool.handler(query="问题"))
        self.assertEqual(config.model, "m")
        self.assertIn("xai/grok-4.7", usage.by_model)

    def test_invalid_or_unconfigured_backend_preserves_selection(self):
        config = _config()
        registry = _registry()
        for args in ("unknown", "xai extra", "deepseek", "bedrock", "openai"):
            with self.subTest(args=args):
                self.assertIn("未改变", search_command(config, registry, args))
                self.assertEqual(config.search_provider, "xai")

    def test_disabled_search_stays_disabled(self):
        config = _config("deepseek")
        config.enable_web_search = False
        self.assertIn("已禁用", search_command(config, _registry(), "xai"))
        self.assertEqual(config.search_provider, "deepseek")

    def test_cli_and_acp_share_command_without_calling_model(self):
        from xiaoyu.cli import handle_slash, SLASH_COMMANDS
        from xiaoyu.acp import match_command, available_commands

        agent = types.SimpleNamespace(config=_config(), registry=_registry())
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertFalse(handle_slash(agent, "/search"))
        self.assertIn("当前搜索后端：xai", buffer.getvalue())
        self.assertIn("deepseek · deepseek-flash · 未配置", buffer.getvalue())
        self.assertIn("xai · grok-4.7 · 已配置", buffer.getvalue())
        self.assertIn("/search", SLASH_COMMANDS)
        self.assertIn("search", [entry["name"] for entry in available_commands()])
        command, args = match_command("/search xai")
        self.assertIn("已切换", command.run(agent, args))


def _response(
    text: str = "结论：X。（来源：example.com）",
    citations: tuple[str, ...] = (),
    top_citations: tuple[str, ...] = (),
    usage: tuple[int, int] | None = (100, 20),
):
    """拼一个 Responses 形态的假响应（防御式访问，缺字段也不该炸）。"""
    annotations = [
        types.SimpleNamespace(type="url_citation", url=url) for url in citations
    ]
    message = types.SimpleNamespace(
        type="message",
        content=[types.SimpleNamespace(annotations=annotations)],
    )
    return types.SimpleNamespace(
        output_text=text,
        output=[types.SimpleNamespace(type="web_search_call"), message],
        citations=list(top_citations),
        usage=(
            types.SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1])
            if usage
            else None
        ),
    )


def _registry(response=None, error: Exception | None = None, name: str = "xai") -> Registry:
    def create(**kwargs):
        if error is not None:
            raise error
        create.last_request = kwargs  # noqa: B023 - 测试记录用
        return response

    client = types.SimpleNamespace(responses=types.SimpleNamespace(create=create))
    return Registry(
        [Provider(name, "https://x/v1", "sk-test", ("m1",))],
        clients={name: client},
    )


def _tool(registry: Registry, usage: Usage | None = None, provider: str = "xai"):
    return make_web_search_tool(_config(provider), registry, usage or Usage(), NullSink())


class TestWebSearchTool(unittest.TestCase):
    def test_answer_and_usage_accounting(self):
        usage = Usage()
        out = _tool(_registry(_response()), usage).handler(query="X 是什么")
        self.assertIn("结论：X", out)
        self.assertIn("联网搜索结论", out)
        entry = usage.by_model["xai/grok-4.7"]
        self.assertEqual((entry.prompt_tokens, entry.completion_tokens, entry.calls), (100, 20, 1))

    def test_request_uses_builtin_tool(self):
        registry = _registry(_response())
        _tool(registry).handler(query="q")
        request = registry.client("xai").responses.create.last_request
        self.assertEqual(request["model"], "grok-4.7")
        self.assertEqual(request["tools"], [{"type": "web_search"}])

    def test_openai_search_from_session_switch(self):
        config = _config("deepseek")
        response = _response(text="查证结果", citations=("https://example.org",))
        registry = _registry(response, name="openai")
        usage = Usage()
        tool = make_web_search_tool(config, registry, usage, NullSink())
        self.assertIn("已切换", search_command(config, registry, "openai"))
        self.assertTrue(tool.available())
        self.assertEqual(tool.handler(query="问题"),
                         "[联网搜索结论 · 由 gpt-6.3-astra 服务端搜索得出，时效信息以此为准]\n"
                         "查证结果\n来源：\n- https://example.org")
        request = registry.client("openai").responses.create.last_request
        self.assertEqual(request["input"], "问题")
        self.assertEqual(request["model"], "gpt-6.3-astra")
        self.assertEqual(request["tools"], [{"type": "web_search"}])
        self.assertEqual(request["tool_choice"], "required")
        self.assertIs(request["store"], False)
        self.assertIn("openai/gpt-6.3-astra", usage.by_model)
        response.output = response.output[1:]
        self.assertTrue(tool.handler(query="问题").startswith("ERROR:"))

    def test_xai_backend_switch(self):
        registry = _registry(_response(top_citations=("https://c.com",)), name="xai")
        usage = Usage()
        tool = _tool(registry, usage, provider="xai")
        self.assertTrue(tool.available())
        out = tool.handler(query="q")
        request = registry.client("xai").responses.create.last_request
        self.assertEqual(request["model"], "grok-4.7")
        self.assertIn("grok-4.7", out)
        self.assertIn("https://c.com", out)
        self.assertIn("xai/grok-4.7", usage.by_model)

    def test_default_backend_is_deepseek_and_hidden_without_key(self):
        default = Config(base_url="", model="m", workspace=Path("."))
        self.assertEqual(default.search_provider, "deepseek")
        tool = make_web_search_tool(default, _registry(_response()), Usage(), NullSink())
        self.assertFalse(tool.available())
        self.assertIn("DEEPSEEK_API_KEY", tool.handler(query="q"))

    def test_unknown_backend_hidden_and_errors(self):
        tool = _tool(_registry(_response()), provider="bing")
        self.assertFalse(tool.available())
        out = tool.handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("xai", out)

    def test_backend_provider_not_registered(self):
        #  选了 xai 但 registry 里只有 deepseek：不可用，报错提示缺哪个 key
        tool = _tool(_registry(_response(), name="deepseek"), provider="xai")
        self.assertFalse(tool.available())
        out = tool.handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("XAI_API_KEY", out)

    def test_citations_merged_deduped(self):
        response = _response(
            citations=("https://a.com", "https://b.com"),
            top_citations=("https://a.com", "https://c.com"),
        )
        out = _tool(_registry(response)).handler(query="q")
        self.assertEqual(out.count("https://a.com"), 1)
        self.assertIn("https://b.com", out)
        self.assertIn("https://c.com", out)

    def test_api_error_returns_error_not_raises(self):
        out = _tool(_registry(error=RuntimeError("boom"))).handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("boom", out)

    def test_api_error_redacts_credentials(self):
        out = _tool(_registry(error=RuntimeError(
            "https://opaque_secret@gateway.example/search Authorization: Bearer private-token"
        ))).handler(query="q")
        self.assertIn("RuntimeError", out)
        self.assertNotIn("opaque_secret", out)
        self.assertNotIn("private-token", out)

    def test_disabled_or_invalid_query_never_calls_provider(self):
        registry = _registry(_response())
        config = _config()
        tool = make_web_search_tool(config, registry, Usage(), NullSink())
        for query in (None, [], "", "   "):
            self.assertTrue(tool.handler(query=query).startswith("ERROR:"))
        config.enable_web_search = False
        self.assertFalse(tool.available())
        self.assertIn("已禁用", tool.handler(query="q"))
        self.assertFalse(hasattr(registry.client("xai").responses.create, "last_request"))

    def test_empty_answer_and_missing_usage(self):
        usage = Usage()
        out = _tool(_registry(_response(text="", usage=None)), usage).handler(query="q")
        self.assertNotIn("ERROR:", out)
        self.assertIn("没有返回内容", out)
        self.assertEqual(usage.by_model, {})

    def test_long_answer_is_left_whole_for_the_toolbox_to_bound(self):
        """结论不在工具里硬切：交给工具箱落盘并留头尾预览（见 test_answer_overflow）。"""
        tool = _tool(_registry(_response(text="长" * (MAX_ANSWER_CHARS + 100) + "结尾的来源")))
        out = tool.handler(query="q")
        self.assertIn("结尾的来源", out)
        self.assertEqual(tool.output_limit, MAX_ANSWER_CHARS + 500)

    def test_no_approval_required(self):
        self.assertFalse(_tool(_registry(_response())).requires_approval)


class TestDeepSeekSearch(unittest.TestCase):
    def setUp(self):
        self.registry = _registry(name="deepseek")
        self.usage = Usage()
        self.client = mock.MagicMock()
        self.client.__enter__.return_value = self.client
        patcher = mock.patch.object(messages, "client", return_value=self.client)
        self.factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.tool = _tool(self.registry, self.usage, provider="deepseek")

    def response(self, text="天气结论", results=None, stop_reason="end_turn"):
        return types.SimpleNamespace(
            content=[
                types.SimpleNamespace(type="thinking", thinking="不能回灌的思考"),
                types.SimpleNamespace(type="server_tool_use", name="web_search", input={"query": "q"}),
                types.SimpleNamespace(type="web_search_tool_result", content=(
                    [{"type": "web_search_result", "url": "https://official.example", "encrypted_content": "不回灌"}]
                    if results is None else results
                )),
                types.SimpleNamespace(type="text", text=text),
            ],
            stop_reason=stop_reason,
            usage=types.SimpleNamespace(input_tokens=100, output_tokens=20,
                                        cache_read_input_tokens=30, cache_creation_input_tokens=10),
        )

    def call(self, response):
        self.client.messages.create.return_value = response
        return self.tool.handler(query="今天南通天气")

    def test_messages_endpoint_builtin_search_and_usage(self):
        self.assertTrue(self.tool.available())
        out = self.call(self.response())
        self.assertIn("天气结论", out)
        self.assertIn("deepseek-flash", out)
        self.assertIn("https://official.example", out)
        self.assertNotIn("不能回灌", out)
        self.assertNotIn("不回灌", out)
        args = self.factory.call_args.args
        self.assertEqual(args[:2], ("https://x/anthropic", "sk-test"))
        self.assertEqual(args[2].connect, 15.0)
        self.assertEqual(args[2].read, _config("deepseek").request_timeout)
        request = self.client.messages.create.call_args.kwargs
        self.assertEqual(request["model"], "deepseek-flash")
        self.assertEqual(request["tools"], [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}])
        self.assertEqual(request["messages"], [{"role": "user", "content": "今天南通天气"}])
        self.assertIn("当前日期", request["system"])
        self.assertIn("优先官方", request["system"])
        self.assertEqual(self.client.__exit__.call_count, 1)
        entry = self.usage.by_model["deepseek/deepseek-flash"]
        self.assertEqual((entry.prompt_tokens, entry.completion_tokens, entry.calls), (140, 20, 1))

    def test_messages_endpoint_not_duplicated(self):
        self.registry.providers[0] = replace(self.registry.providers[0], base_url="https://x/anthropic/v1/")
        self.call(self.response())
        self.assertEqual(self.factory.call_args.args[0], "https://x/anthropic")

    def test_error_only_result_is_not_a_verified_conclusion(self):
        for content in (
            {"type": "web_search_tool_result_error", "error_code": "unavailable"},
            [{"type": "web_search_tool_result_error", "error_code": "unavailable"}],
        ):
            with self.subTest(content=content):
                out = self.call(self.response(results=content))
                self.assertTrue(out.startswith("ERROR:"))
                self.assertIn("unavailable", out)
                self.assertNotIn("联网搜索结论", out)

    def test_success_with_partial_error_is_marked_and_sources_deduplicated(self):
        result = types.SimpleNamespace(type="web_search_result", url="https://official.example")
        out = self.call(self.response(results=[result, result,
            {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}]))
        self.assertIn("部分搜索失败", out)
        self.assertIn("max_uses_exceeded", out)
        self.assertEqual(out.count("https://official.example"), 1)

    def test_text_without_search_results_is_rejected(self):
        out = self.call(self.response(results=[]))
        self.assertTrue(out.startswith("ERROR:"))
        self.assertNotIn("天气结论", out)

    def test_incomplete_search_is_rejected_but_accounted(self):
        for reason in ("pause_turn", "max_tokens"):
            with self.subTest(reason=reason):
                out = self.call(self.response(stop_reason=reason))
                self.assertTrue(out.startswith("ERROR:"))
                self.assertIn("尚未完成", out)
        self.assertEqual(self.usage.by_model["deepseek/deepseek-flash"].calls, 2)

    def test_empty_answer_does_not_become_a_warning_only_conclusion(self):
        out = self.call(self.response(text="", results=[
            {"type": "web_search_result", "url": "https://official.example"},
            {"type": "web_search_tool_result_error", "error_code": "unavailable"},
        ]))
        self.assertIn("没有返回内容", out)
        self.assertNotIn("联网搜索结论", out)

    def test_transport_error_closes_client_and_returns_error(self):
        self.client.messages.create.side_effect = RuntimeError("boom")
        out = self.tool.handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertEqual(self.client.__exit__.call_count, 1)
        self.assertEqual(self.usage.by_model, {})


class TestBedrockSearch(unittest.TestCase):
    def setUp(self):
        self.registry = Registry([Provider("bedrock", "https://bedrock-runtime.us-west-2.amazonaws.com",
                                          IAM_PLACEHOLDER_KEY, (), aws_region="us-west-2")])
        self.usage = Usage()
        self.client = mock.MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.responses.create.return_value = _response(citations=("https://official.example",))
        patcher = mock.patch.object(bedrock_search, "client", return_value=self.client)
        self.factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.tool = _tool(self.registry, self.usage, provider="bedrock")

    def test_mantle_request_index_only_and_iam(self):
        self.assertTrue(self.tool.available())
        out = self.tool.handler(query="q")
        self.assertIn("https://official.example", out)
        self.assertIn("openai.gpt-6-luna", out)
        self.assertEqual(self.factory.call_args.args[0], "us-west-2")
        self.assertEqual(len(self.factory.call_args.args), 2, "只传区域与超时，没有 key 这个参数")
        request = self.client.responses.create.call_args.kwargs
        self.assertEqual(request["tools"], [{"type": "web_search", "external_web_access": False}])
        self.assertEqual(request["max_output_tokens"], 4096)
        self.assertEqual(request["model"], "openai.gpt-6-luna")
        self.assertEqual(self.client.__exit__.call_count, 1)
        entry = self.usage.by_model["bedrock/openai.gpt-6-luna"]
        self.assertEqual((entry.prompt_tokens, entry.completion_tokens, entry.calls), (100, 20, 1))

    def test_incomplete_or_ungrounded_response_rejected(self):
        for reason in ("incomplete", "failed", "missing_sources", "missing_call"):
            with self.subTest(reason=reason):
                response = _response(citations=("https://official.example",))
                if reason == "missing_sources":
                    response = _response()
                elif reason == "missing_call":
                    response.output = response.output[1:]
                else:
                    response.status = reason
                self.client.responses.create.return_value = response
                self.assertTrue(self.tool.handler(query="q").startswith("ERROR:"))

    def test_missing_provider_explains_iam_activation(self):
        tool = _tool(_registry(), provider="bedrock")
        self.assertFalse(tool.available())
        out = tool.handler(query="q")
        self.assertIn("XIAOYU_BEDROCK_REGION", out)
        self.assertIn("AWS 凭证链", out)
        self.assertNotIn("AWS_BEARER_TOKEN_BEDROCK", out)

    def test_access_denied_does_not_fallback_or_raise(self):
        self.client.responses.create.side_effect = RuntimeError("AccessDenied")
        out = self.tool.handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("AccessDenied", out)
        self.assertEqual(self.client.__exit__.call_count, 1)


if __name__ == "__main__":
    unittest.main()


class TestRawSearchBackend(unittest.TestCase):
    """deepseek-search：裸检索后端——不经模型、结果列表按固定格式交给主模型。"""

    def setUp(self):
        self.requests = []

    def tool(self, replies, provider_name: str = "deepseek"):
        import httpx2

        replies = iter(replies)

        def respond(request):
            self.requests.append(request)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            code, data = reply if isinstance(reply, tuple) else (200, reply)
            return httpx2.Response(code, json=data)

        patcher = mock.patch("xiaoyu.webfetch.netproxy.http_client",
                             side_effect=lambda: httpx2.Client(transport=httpx2.MockTransport(respond)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = _config("deepseek-search")
        self.usage = Usage()
        registry = Registry([Provider(provider_name, "https://api.deepseek.com/v1", "sk-test-raw", ("m",))])
        return make_web_search_tool(self.config, registry, self.usage, NullSink())

    @staticmethod
    def result(url, title="标题", score=1.0, **extra):
        return {"url": url, "title": title, "rerank_score": score, "snippet": "ui 片段",
                "summary": "给模型的  摘要\n换行", "site_name": "example.com", "date": "2026-10-17T08:00:00Z",
                "authority": 3, **extra}

    def test_request_and_result_format(self):
        import json

        tool = self.tool([{"results": [self.result("https://a.example/1", "低分", score=0.5),
                                       self.result("https://a.example/2", "高分", score=2.5)]}])
        self.assertTrue(tool.available())
        out = tool.handler(query="  DeepSeek V4 release ", count=5)
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(request.headers["Authorization"], "Bearer sk-test-raw")
        self.assertEqual(json.loads(request.content),
                         {"query": "DeepSeek V4 release", "count": 5, "need_content": False})
        self.assertTrue(out.startswith("[原始搜索结果"))
        self.assertIn("未经模型总结", out)
        self.assertIn("共 2 条", out)
        #  按 rerank_score 降序；片段取 summary、压成一行；日期只留年月日
        self.assertLess(out.index("高分"), out.index("低分"))
        self.assertIn("1. 高分 — example.com · 2026-10-17", out)
        self.assertIn("   https://a.example/2", out)
        self.assertIn("给模型的 摘要 换行", out)
        self.assertNotIn("ui 片段", out)
        #  不经模型：不记 token 账
        self.assertEqual(self.usage.by_model, {})

    def test_defaults_and_validation(self):
        tool = self.tool([{"results": [self.result("https://a.example/")]}])
        for count in (0, 21, "5", 2.0):
            with self.subTest(count=count):
                self.assertTrue(tool.handler(query="q", count=count).startswith("ERROR:"))
        self.assertTrue(tool.handler(query="字" * 129).startswith("ERROR:"))
        self.assertEqual(self.requests, [])
        import json

        tool.handler(query="q")
        self.assertEqual(json.loads(self.requests[0].content)["count"], 8)

    def test_empty_results_and_bad_shapes(self):
        tool = self.tool([{"results": []}, {"results": [{"title": "没有 url"}]}, {"nope": 1}, [1]])
        out = tool.handler(query="q")
        self.assertFalse(out.startswith("ERROR:"))
        self.assertIn("没有返回结果", out)
        self.assertIn("没有返回结果", tool.handler(query="q"))
        self.assertTrue(tool.handler(query="q").startswith("ERROR:"))
        self.assertTrue(tool.handler(query="q").startswith("ERROR:"))

    def test_status_codes_and_redaction(self):
        import httpx2

        tool = self.tool([(402, {"error": {"message": "balance"}}), (429, {}),
                          (400, {"error": {"message": "proxy Bearer sk-live-secret refused"}}),
                          httpx2.ConnectError("Bearer private-token refused")])
        self.assertIn("余额不足", tool.handler(query="q"))
        self.assertIn("再试一次", tool.handler(query="q"))
        out = tool.handler(query="q")
        self.assertIn("不要原样重试", out)
        self.assertNotIn("sk-live-secret", out)
        out = tool.handler(query="q")
        self.assertIn("ConnectError", out)
        self.assertNotIn("private-token", out)

    def test_unconfigured_provider_and_switch(self):
        tool = self.tool([], provider_name="xai")
        self.assertFalse(tool.available())
        self.assertIn("DEEPSEEK_API_KEY", tool.handler(query="q"))
        registry = Registry([Provider("deepseek", "https://api.deepseek.com/v1", "sk-test-raw", ("m",))])
        config = _config("xai")
        self.assertIn("已切换搜索后端：deepseek-search", search_command(config, registry, "deepseek-search"))
        self.assertEqual(config.search_provider, "deepseek-search")
        self.assertIn("deepseek-search · v1/tools/search · 已配置", search_command(config, registry, ""))


class TestGeminiSearch(unittest.TestCase):
    """gemini：搜索单独走原生 Interactions API，主对话的 OpenAI 兼容地址只用来推端点。"""

    BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"

    def setUp(self):
        self.requests = []

    def tool(self, replies):
        import httpx2

        replies = iter(replies)

        def respond(request):
            self.requests.append(request)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            code, data = reply if isinstance(reply, tuple) else (200, reply)
            return httpx2.Response(code, json=data)

        patcher = mock.patch("xiaoyu.gemini_search.netproxy.http_client",
                             side_effect=lambda: httpx2.Client(transport=httpx2.MockTransport(respond)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = _config("gemini")
        self.usage = Usage()
        registry = Registry([Provider("gemini", self.BASE, "test-gemini-key", ("gemini-4-hydrogen",))])
        return make_web_search_tool(self.config, registry, self.usage, NullSink())

    @staticmethod
    def body(status="completed", searched=True, annotations=(("https://a.example/1", "甲"),),
             results=(), text="结论正文", usage=None):
        steps = [{"type": "thought", "summary": [{"type": "text", "text": "不该出现的思考"}], "signature": "sig"}]
        if searched:
            steps.append({"type": "google_search_call", "id": "c1", "arguments": {"queries": ["q"]}})
            steps.append({"type": "google_search_result", "call_id": "c1",
                          "result": [{"url": url, "title": "t", "snippet": "s"} for url in results],
                          "search_suggestions": "<div>建议</div>"})
        steps.append({"type": "model_output", "content": [{
            "type": "text", "text": text,
            "annotations": [{"type": "url_citation", "url": url, "title": title,
                             "start_index": 0, "end_index": 2} for url, title in annotations],
        }]})
        return {"id": "i1", "object": "interaction", "status": status, "model": "gemini-4-hydrogen", "steps": steps,
                "usage": usage if usage is not None else
                {"total_input_tokens": 120, "total_output_tokens": 30, "total_thought_tokens": 10, "total_tokens": 160}}

    def test_native_request_shape_answer_and_usage(self):
        import json

        tool = self.tool([self.body(annotations=(("https://a.example/1", "甲"), ("https://a.example/1", "甲"),
                                                 ("https://b.example/2", "乙")))])
        self.assertTrue(tool.available())
        out = tool.handler(query="最新稳定版是多少")
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://generativelanguage.googleapis.com/v1beta/interactions")
        self.assertEqual(request.headers["x-goog-api-key"], "test-gemini-key")
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(request.headers["Api-Revision"], "2026-05-20")
        sent = json.loads(request.content)
        self.assertEqual(sent["model"], "gemini-4-hydrogen")
        self.assertEqual(sent["input"], "最新稳定版是多少")
        self.assertEqual(sent["tools"], [{"type": "google_search"}])
        #  一次性调用：不在服务端留存
        self.assertIs(sent["store"], False)
        self.assertIn("当前日期", sent["system_instruction"])
        self.assertEqual(out, "[联网搜索结论 · 由 gemini-4-hydrogen 服务端搜索得出，时效信息以此为准]\n"
                              "结论正文\n来源：\n- https://a.example/1\n- https://b.example/2")
        self.assertNotIn("思考", out)
        self.assertNotIn("建议", out)
        #  思考 token 并入输出
        entry = self.usage.by_model["gemini/gemini-4-hydrogen"]
        self.assertEqual((entry.prompt_tokens, entry.completion_tokens), (120, 40))

    def test_uncited_results_are_the_fallback_sources(self):
        tool = self.tool([self.body(annotations=(), results=("https://r.example/1",))])
        self.assertIn("- https://r.example/1", tool.handler(query="q"))

    def test_ungrounded_or_incomplete_is_rejected_but_accounted(self):
        tool = self.tool([self.body(searched=False), self.body(annotations=()), self.body(status="incomplete")])
        out = tool.handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("未返回搜索调用与来源", out)
        self.assertIn("未返回搜索调用与来源", tool.handler(query="q"))
        out = tool.handler(query="q")
        self.assertIn("未完成", out)
        self.assertNotIn("结论正文", out)
        self.assertEqual(self.usage.by_model["gemini/gemini-4-hydrogen"].prompt_tokens, 360)

    def test_bad_shapes_never_raise(self):
        tool = self.tool([[1], {"status": "completed", "steps": "x", "usage": []},
                          {"status": "completed", "steps": [1, {"type": "model_output", "content": [3, {"type": "text"}]}],
                           "usage": {"total_input_tokens": "9", "total_output_tokens": -1}}])
        for _ in range(3):
            self.assertTrue(tool.handler(query="q").startswith("ERROR:"))
        self.assertEqual(self.usage.by_model, {})

    def test_status_codes_and_redaction(self):
        import httpx2

        tool = self.tool([(402, {"error": {"code": 402, "message": "Your prepayment credits are depleted."}}),
                          (429, {}),
                          (400, {"error": {"message": "proxy Bearer sk-live-secret refused"}}),
                          httpx2.ConnectError("Bearer private-token refused"),
                          #  数组包着的错误正文（实测 403 的形态）也要取出 message
                          (403, [{"error": {"code": 403, "message": "Requests to this API are blocked.",
                                            "status": "PERMISSION_DENIED"}}])])
        out = tool.handler(query="q")
        self.assertIn("预付费额度已用完", out)
        self.assertIn("prepayment credits", out)
        self.assertIn("不要原样重试", out)
        self.assertIn("再试一次", tool.handler(query="q"))
        self.assertNotIn("sk-live-secret", tool.handler(query="q"))
        out = tool.handler(query="q")
        self.assertIn("ConnectError", out)
        self.assertNotIn("private-token", out)
        out = tool.handler(query="q")
        self.assertIn("服务端说明：Requests to this API are blocked.", out)
        self.assertNotIn("PERMISSION_DENIED", out)
        self.assertEqual(self.usage.by_model, {})

    def test_unconfigured_provider_and_switch(self):
        config = _config("gemini")
        tool = make_web_search_tool(config, _registry(), Usage(), NullSink())
        self.assertFalse(tool.available())
        self.assertIn("GEMINI_API_KEY", tool.handler(query="q"))
        registry = Registry([Provider("gemini", self.BASE, "test-gemini-key", ("m",))])
        config = _config("xai")
        self.assertIn("已切换搜索后端：gemini（gemini-4-hydrogen）", search_command(config, registry, "gemini"))
        self.assertIn("gemini · gemini-4-hydrogen · 已配置", search_command(config, registry, ""))


class TestVertexSearch(unittest.TestCase):
    """vertex：Vertex 快速模式的 key 不注册成 provider，只凭 GOOGLE_API_KEY 走原生 generateContent。"""

    def setUp(self):
        self.requests = []
        self.key = "test-vertex-key"

    def tool(self, replies):
        import httpx2

        replies = iter(replies)

        def respond(request):
            self.requests.append(request)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            code, data = reply if isinstance(reply, tuple) else (200, reply)
            return httpx2.Response(code, json=data)

        for target, kwargs in (
            ("xiaoyu.vertex_search.netproxy.http_client",
             {"side_effect": lambda: httpx2.Client(transport=httpx2.MockTransport(respond))}),
            #  不碰本机环境与 Keychain：key 只从这里来
            ("xiaoyu.websearch.find_api_key", {"side_effect": lambda names: self.key}),
        ):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = _config("vertex")
        self.usage = Usage()
        #  registry 里没有任何 Google 的 provider：这个后端不靠它
        return make_web_search_tool(self.config, _registry(), self.usage, NullSink())

    @staticmethod
    def body(finish="STOP", queries=("q1",), chunks=(("https://vertexaisearch.cloud.google.com/r/1", "a.example"),),
             text="结论正文"):
        return {
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": "不该出现的思考", "thought": True},
                                                       {"text": text, "thoughtSignature": "sig"}]},
                "finishReason": finish,
                "groundingMetadata": {
                    "webSearchQueries": list(queries),
                    "groundingChunks": [{"web": {"uri": uri, "title": domain, "domain": domain}} for uri, domain in chunks],
                    "searchEntryPoint": {"renderedContent": "<div>建议</div>"},
                },
            }],
            "usageMetadata": {"promptTokenCount": 42, "candidatesTokenCount": 149, "thoughtsTokenCount": 295,
                              "totalTokenCount": 486},
        }

    def test_native_request_shape_answer_and_usage(self):
        import json

        redirect = "https://vertexaisearch.cloud.google.com/r/"
        tool = self.tool([self.body(chunks=((redirect + "1", "a.example"), (redirect + "1", "a.example"),
                                            (redirect + "2", "b.example")))])
        self.assertTrue(tool.available())
        out = tool.handler(query="最新稳定版是多少")
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://aiplatform.googleapis.com/v1/publishers/google/models/"
                                           "gemini-4-hydrogen:generateContent")
        self.assertEqual(request.headers["x-goog-api-key"], "test-vertex-key")
        self.assertNotIn("Authorization", request.headers)
        sent = json.loads(request.content)
        self.assertEqual(sent["contents"], [{"role": "user", "parts": [{"text": "最新稳定版是多少"}]}])
        self.assertEqual(sent["tools"], [{"googleSearch": {}}])
        self.assertIn("当前日期", sent["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(out, "[联网搜索结论 · 由 gemini-4-hydrogen 服务端搜索得出，时效信息以此为准]\n"
                              f"结论正文\n来源：\n- a.example：{redirect}1\n- b.example：{redirect}2")
        self.assertNotIn("建议", out)
        #  思考 token 单列、不含在 candidates 里（实测 42 + 149 + 295 = 486），并入输出
        entry = self.usage.by_model["vertex/gemini-4-hydrogen"]
        self.assertEqual((entry.prompt_tokens, entry.completion_tokens), (42, 444))

    def test_sources_are_capped(self):
        chunks = tuple((f"https://vertexaisearch.cloud.google.com/r/{i}", "a.example") for i in range(12))
        out = self.tool([self.body(chunks=chunks)]).handler(query="q")
        self.assertEqual(out.count("\n- "), 8)

    def test_ungrounded_or_incomplete_is_rejected_but_accounted(self):
        tool = self.tool([self.body(queries=()), self.body(chunks=()), self.body(finish="MAX_TOKENS")])
        self.assertIn("未返回搜索调用与来源", tool.handler(query="q"))
        self.assertIn("未返回搜索调用与来源", tool.handler(query="q"))
        out = tool.handler(query="q")
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("未完成", out)
        self.assertNotIn("结论正文", out)
        self.assertEqual(self.usage.by_model["vertex/gemini-4-hydrogen"].prompt_tokens, 126)

    def test_bad_shapes_never_raise(self):
        tool = self.tool([[1], {"candidates": "x", "usageMetadata": []},
                          {"candidates": [3, {"content": {"parts": [1, {"text": 5}]}, "groundingMetadata": 7}]}])
        for _ in range(3):
            self.assertTrue(tool.handler(query="q").startswith("ERROR:"))
        self.assertEqual(self.usage.by_model, {})

    def test_status_codes_and_redaction(self):
        import httpx2

        tool = self.tool([(403, [{"error": {"code": 403, "message": "Requests to this API are blocked.",
                                            "status": "PERMISSION_DENIED"}}]),
                          (429, {}),
                          (400, {"error": {"message": "proxy Bearer sk-live-secret refused"}}),
                          httpx2.ConnectError("Bearer private-token refused")])
        out = tool.handler(query="q")
        self.assertIn("gemini 后端", out)
        self.assertIn("服务端说明：Requests to this API are blocked.", out)
        self.assertIn("再试一次", tool.handler(query="q"))
        self.assertNotIn("sk-live-secret", tool.handler(query="q"))
        out = tool.handler(query="q")
        self.assertIn("ConnectError", out)
        self.assertNotIn("private-token", out)

    def test_missing_key_hides_tool_and_names_the_variable(self):
        tool = self.tool([])
        self.key = None
        self.assertFalse(tool.available())
        self.assertIn("GOOGLE_API_KEY", tool.handler(query="q"))
        config = _config("xai")
        out = search_command(config, _registry(), "vertex")
        self.assertIn("需要 GOOGLE_API_KEY", out)
        self.assertEqual(config.search_provider, "xai")
        self.assertIn("vertex · gemini-4-hydrogen · 未配置", search_command(config, _registry(), ""))
        self.key = "test-vertex-key"
        self.assertIn("已切换搜索后端：vertex", search_command(config, _registry(), "vertex"))
        self.assertEqual(self.requests, [])


class TestGoogleKeyNamesAreSplit(unittest.TestCase):
    def test_gemini_preset_no_longer_falls_back_to_the_shared_google_name(self):
        from xiaoyu.providers import PRESETS
        from xiaoyu.vertex_search import KEY_ENVS

        self.assertEqual(PRESETS["gemini"].key_envs, ("GEMINI_API_KEY",))
        self.assertEqual(KEY_ENVS, ("GOOGLE_API_KEY",))
