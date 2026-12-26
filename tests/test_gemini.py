"""Google 原生 generateContent 翻译层（xiaoyu/gemini.py）：不打网络。"""

from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx2

from xiaoyu import errors, gemini, providers, responses
from xiaoyu.errors import ContentFiltered, StreamFailed
from xiaoyu.responses import REASONING_KEY

MODEL = "gemini-4-carbon"
VERTEX_MODEL = "gemini-4-hydrogen"
TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}]


def _call(call_id: str, city: str) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": "get_weather", "arguments": json.dumps({"city": city})}}


def _collect(chunks):
    text, calls, reasoning, usage, finish = "", {}, [], None, None
    for chunk in chunks:
        usage = chunk.usage or usage
        reasoning.extend(chunk.reasoning or [])
        for choice in chunk.choices:
            finish = choice.finish_reason or finish
            text += choice.delta.content or ""
            for fragment in choice.delta.tool_calls or []:
                calls[fragment.index] = (fragment.id, fragment.function.name, fragment.function.arguments)
    return text, [calls[key] for key in sorted(calls)], reasoning, usage, finish


class TestRequest(unittest.TestCase):
    def test_system_tools_and_generation_config(self):
        request = gemini.to_request(
            MODEL,
            [{"role": "system", "content": "简短回答"}, {"role": "user", "content": "你好"}],
            TOOLS, True,
            {"reasoning_effort": "high", "tool_choice": "required", "_compaction": {"trigger": 1},
             "prompt_cache_key": "k", "temperature": 0.2},
        )
        self.assertEqual(request["systemInstruction"], {"parts": [{"text": "简短回答"}]})
        self.assertEqual(request["contents"], [{"role": "user", "parts": [{"text": "你好"}]}])
        declaration = request["tools"][0]["functionDeclarations"][0]
        self.assertEqual(declaration["name"], "get_weather")
        self.assertEqual(declaration["parametersJsonSchema"], TOOLS[0]["function"]["parameters"])
        self.assertEqual(request["toolConfig"], {"functionCallingConfig": {"mode": "ANY"}})
        self.assertEqual(request["generationConfig"], {
            "maxOutputTokens": responses.STREAM_MAX_TOKENS,
            "thinkingConfig": {"thinkingLevel": "high"},
        })
        #  认不得的参数与内核私有键没有出口：这个接口对未知字段是 400
        self.assertEqual(set(request), {"contents", "systemInstruction", "tools", "toolConfig", "generationConfig"})

    def test_sync_default_cap_and_explicit_cap(self):
        messages = [{"role": "user", "content": "hi"}]
        self.assertEqual(gemini.to_request(MODEL, messages, None, False, {})["generationConfig"],
                         {"maxOutputTokens": responses.SYNC_MAX_TOKENS})
        self.assertEqual(
            gemini.to_request(MODEL, messages, None, True, {"max_tokens": 99})["generationConfig"]["maxOutputTokens"], 99)

    def test_effort_none_maps_to_low(self):
        request = gemini.to_request(MODEL, [{"role": "user", "content": "hi"}], None, True, {"reasoning_effort": "none"})
        self.assertEqual(request["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low"})

    def test_image_parts(self):
        content = [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
            {"type": "text", "text": "看图"},
        ]
        parts = gemini.to_request(MODEL, [{"role": "user", "content": content}], None, True, {})["contents"][0]["parts"]
        self.assertEqual(parts, [
            {"inlineData": {"mimeType": "image/png", "data": "QUJD"}},
            {"fileData": {"fileUri": "https://example.com/a.png"}},
            {"text": "看图"},
        ])

    def _round(self, assistant: dict, provider: str = "vertex") -> list[dict]:
        messages = [
            {"role": "user", "content": "两地天气"},
            assistant,
            {"role": "tool", "tool_call_id": "c1", "content": "巴黎 18 度"},
            {"role": "tool", "tool_call_id": "c2", "content": "东京 20 度"},
        ]
        return gemini.to_request(MODEL, messages, TOOLS, True, {}, provider)["contents"]

    def test_tool_results_merge_into_one_user_turn_with_names(self):
        contents = self._round({"role": "assistant", "content": None,
                                "tool_calls": [_call("c1", "巴黎"), _call("c2", "东京")]})
        self.assertEqual([item["role"] for item in contents], ["user", "model", "user"])
        self.assertEqual(contents[2]["parts"], [
            {"functionResponse": {"name": "get_weather", "response": {"result": "巴黎 18 度"}, "id": "c1"}},
            {"functionResponse": {"name": "get_weather", "response": {"result": "东京 20 度"}, "id": "c2"}},
        ])
        self.assertEqual(contents[1]["parts"][0]["functionCall"],
                         {"name": "get_weather", "args": {"city": "巴黎"}, "id": "c1"})

    def test_signature_replayed_only_on_same_route(self):
        reasoning = {"model": MODEL, "provider": "vertex",
                     "items": [{"type": gemini.SIGNATURE_ITEM, "id": "c1", "signature": "REAL"}]}
        assistant = {"role": "assistant", "content": "查一下", REASONING_KEY: reasoning,
                     "tool_calls": [_call("c1", "巴黎"), _call("c2", "东京")]}
        parts = self._round(assistant)[1]["parts"]
        self.assertEqual(parts[0], {"text": "查一下"})
        self.assertEqual(parts[1]["thoughtSignature"], "REAL")
        #  并行调用只有第一路带签名是上游的原始形状，其余原样留白
        self.assertNotIn("thoughtSignature", parts[2])
        for other in ({**reasoning, "model": "gemini-3.8-flash"}, {**reasoning, "provider": "gateway"}):
            parts = self._round({**assistant, REASONING_KEY: other})[1]["parts"]
            self.assertEqual(parts[1]["thoughtSignature"], gemini.PLACEHOLDER_SIGNATURE)

    def test_foreign_history_gets_placeholder_on_first_call_only(self):
        parts = self._round({"role": "assistant", "content": None,
                             "tool_calls": [_call("c1", "巴黎"), _call("c2", "东京")]})[1]["parts"]
        self.assertEqual(parts[0]["thoughtSignature"], gemini.PLACEHOLDER_SIGNATURE)
        self.assertNotIn("thoughtSignature", parts[1])

    def test_signature_with_drifted_ids_falls_back_to_placeholder(self):
        reasoning = {"model": MODEL, "provider": "vertex",
                     "items": [{"type": gemini.SIGNATURE_ITEM, "id": "gone", "signature": "REAL"}]}
        parts = self._round({"role": "assistant", "content": None, REASONING_KEY: reasoning,
                             "tool_calls": [_call("c1", "巴黎"), _call("c2", "东京")]})[1]["parts"]
        self.assertEqual(parts[0]["thoughtSignature"], gemini.PLACEHOLDER_SIGNATURE)

    def test_bad_arguments_and_blank_messages(self):
        messages = [
            {"role": "user", "content": "   "},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": "{半截"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": ""},
        ]
        contents = gemini.to_request(MODEL, messages, TOOLS, True, {})["contents"]
        self.assertEqual([item["role"] for item in contents], ["model", "user"])
        self.assertEqual(contents[0]["parts"][0]["functionCall"]["args"], {})


class TestStream(unittest.TestCase):
    EVENTS = [
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "内部推理", "thought": True}]}}]},
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "先查"}]}}]},
        {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "get_weather", "args": {"city": "巴黎"}, "id": "srv1"}, "thoughtSignature": "SIG"}]}}]},
        {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "get_weather", "args": {}}}]}}]},
        {"candidates": [{"content": {"role": "model", "parts": [{"text": ""}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 52, "candidatesTokenCount": 40, "thoughtsTokenCount": 7,
                           "cachedContentTokenCount": 12, "totalTokenCount": 99}},
    ]

    def test_text_calls_signature_usage(self):
        text, calls, reasoning, usage, finish = _collect(gemini.stream_chunks(iter(self.EVENTS)))
        self.assertEqual(text, "先查")
        self.assertEqual(calls[0], ("srv1", "get_weather", '{"city": "巴黎"}'))
        #  上游没给 id 的调用补一个，参数为空也是合法 JSON
        self.assertTrue(calls[1][0].startswith("call_"))
        self.assertEqual(calls[1][2], "{}")
        self.assertEqual(reasoning, [{"type": gemini.SIGNATURE_ITEM, "id": "srv1", "signature": "SIG"}])
        self.assertEqual((usage.prompt_tokens, usage.completion_tokens, usage.reported), (52, 47, True))
        self.assertEqual(usage.prompt_tokens_details.cached_tokens, 12)
        self.assertIsNone(finish)

    def test_signature_round_trips_through_request(self):
        _, calls, reasoning, _, _ = _collect(gemini.stream_chunks(iter(self.EVENTS)))
        assistant = {"role": "assistant", "content": "先查",
                     REASONING_KEY: {"model": MODEL, "provider": "vertex", "items": reasoning},
                     "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": args}}
                                    for cid, name, args in calls]}
        parts = gemini.to_request(MODEL, [assistant], TOOLS, True, {}, "vertex")["contents"][0]["parts"]
        self.assertEqual(parts[1]["thoughtSignature"], "SIG")

    def test_truncation_becomes_length(self):
        events = [{"candidates": [{"content": {"parts": [{"text": "半截"}]}, "finishReason": "MAX_TOKENS"}],
                   "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2}}]
        text, _, _, usage, finish = _collect(gemini.stream_chunks(iter(events)))
        self.assertEqual((text, finish, usage.completion_tokens), ("半截", "length", 2))

    def test_stream_without_finish_reason_fails(self):
        with self.assertRaises(StreamFailed):
            list(gemini.stream_chunks(iter(self.EVENTS[:2])))

    def test_blocked_content_is_filtered(self):
        with self.assertRaises(ContentFiltered):
            list(gemini.stream_chunks(iter([{"candidates": [{"finishReason": "SAFETY"}]}])))
        with self.assertRaises(ContentFiltered):
            list(gemini.stream_chunks(iter([{"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}])))

    def test_malformed_call_is_retryable_failure(self):
        with self.assertRaises(StreamFailed) as caught:
            list(gemini.stream_chunks(iter([{"candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL"}]}])))
        self.assertTrue(errors.classify(caught.exception).retryable)

    def test_missing_usage_is_marked_unreported(self):
        events = [{"candidates": [{"content": {"parts": [{"text": "好"}]}, "finishReason": "STOP"}]}]
        *_, usage, _ = _collect(gemini.stream_chunks(iter(events)))
        self.assertFalse(usage.reported)


class TestCompletion(unittest.TestCase):
    def test_text_and_usage(self):
        body = {"candidates": [{"content": {"parts": [{"text": "想", "thought": True}, {"text": "摘要"}]},
                                "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2, "thoughtsTokenCount": 5}}
        completion = gemini.to_completion(body)
        self.assertEqual(completion.choices[0].message.content, "摘要")
        self.assertIsNone(completion.choices[0].finish_reason)
        self.assertEqual((completion.usage.prompt_tokens, completion.usage.completion_tokens), (9, 7))

    def test_truncated_and_blocked(self):
        body = {"candidates": [{"content": {"parts": [{"text": "半"}]}, "finishReason": "MAX_TOKENS"}]}
        self.assertEqual(gemini.to_completion(body).choices[0].finish_reason, "length")
        with self.assertRaises(ContentFiltered):
            gemini.to_completion({"candidates": [{"finishReason": "RECITATION"}]})


def _sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(event)}\r\n\r\n" for event in events).encode()


class TestClient(unittest.TestCase):
    """真 HTTP 栈、假传输：地址、鉴权头、错误形状与资源收尾。"""

    def _client(self, handler):
        self.seen: list[httpx2.Request] = []
        self.opened: list[httpx2.Client] = []

        def recording(request: httpx2.Request) -> httpx2.Response:
            request.read()
            self.seen.append(request)
            return handler(request)

        def factory(*_args, **_kwargs):
            http = httpx2.Client(transport=httpx2.MockTransport(recording))
            self.opened.append(http)
            return http

        patcher = mock.patch("xiaoyu.netproxy.http_client", factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        fake_key = "AQ." + "x" * 8
        return gemini.Client("https://aiplatform.googleapis.com/v1/publishers/google/", fake_key, 30.0), fake_key

    def test_stream_request_shape_and_cleanup(self):
        final = {"candidates": [{"content": {"parts": [{"text": "好"}]}, "finishReason": "STOP"}],
                 "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}
        client, key = self._client(lambda request: httpx2.Response(
            200, content=_sse(final), headers={"content-type": "text/event-stream"}))
        stream = gemini.create(client, MODEL, [{"role": "user", "content": "hi"}], None, True, {})
        text, *_ = _collect(stream)
        self.assertEqual(text, "好")
        request = self.seen[0]
        self.assertEqual(str(request.url),
                         f"https://aiplatform.googleapis.com/v1/publishers/google/models/{MODEL}:streamGenerateContent?alt=sse")
        self.assertEqual(request.headers["x-goog-api-key"], key)
        self.assertNotIn("authorization", request.headers)
        self.assertFalse(self.opened[0].follow_redirects)
        stream.close()
        self.assertTrue(self.opened[0].is_closed)

    def test_sync_request(self):
        body = {"candidates": [{"content": {"parts": [{"text": "摘要"}]}, "finishReason": "STOP"}]}
        client, _ = self._client(lambda request: httpx2.Response(200, json=body))
        completion = gemini.create(client, MODEL, [{"role": "user", "content": "hi"}], None, False, {})
        self.assertEqual(completion.choices[0].message.content, "摘要")
        self.assertTrue(str(self.seen[0].url).endswith(f"/models/{MODEL}:generateContent"))
        self.assertTrue(self.opened[0].is_closed)

    def test_error_carries_status_and_closes(self):
        cases = (
            (403, {"error": {"code": 403, "message": "billing", "status": "PERMISSION_DENIED"}}, "auth"),
            (429, [{"error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}}], "rate_limit"),
            (503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}}, "transient"),
        )
        for status, payload, kind in cases:
            for stream in (True, False):
                with self.subTest(status=status, stream=stream):
                    client, key = self._client(lambda request, s=status, p=payload: httpx2.Response(s, json=p))
                    with self.assertRaises(gemini.GeminiError) as caught:
                        gemini.create(client, MODEL, [{"role": "user", "content": "hi"}], None, stream, {})
                    self.assertEqual(caught.exception.status_code, status)
                    self.assertEqual(errors.classify(caught.exception).kind, kind)
                    self.assertNotIn(key, str(caught.exception))
                    self.assertTrue(self.opened[-1].is_closed)

    def test_unparseable_event_fails_the_stream(self):
        client, _ = self._client(lambda request: httpx2.Response(200, content=b"data: {oops\r\n\r\n"))
        with self.assertRaises(StreamFailed):
            list(gemini.create(client, MODEL, [{"role": "user", "content": "hi"}], None, True, {}))


class _FakeGoogle:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    def generate(self, model: str, request: dict) -> dict:
        self.requests.append((model, request))
        return {"candidates": [{"content": {"parts": [{"text": "好"}]}, "finishReason": "STOP"}]}


class TestWiring(unittest.TestCase):
    def test_transport_dispatches_google_models(self):
        fake = _FakeGoogle()
        inner = mock.Mock()
        transport = responses.wrap(inner, (), provider="vertex", google_models=("*",), google_factory=lambda: fake)
        self.assertEqual(transport.protocol_for(MODEL), responses.GOOGLE)
        completion = transport.chat.completions.create(
            model=MODEL, messages=[{"role": "user", "content": "hi", "_private": 1}])
        self.assertEqual(completion.choices[0].message.content, "好")
        self.assertEqual(fake.requests[0][0], MODEL)
        self.assertNotIn("_private", json.dumps(fake.requests[0][1]))
        inner.chat.completions.create.assert_not_called()
        #  with_options 的副本仍走原生协议，工厂要带走
        copy = transport.with_options(timeout=1)
        self.assertEqual(copy.protocol_for(MODEL), responses.GOOGLE)

    def test_preset_registers_with_google_api_key_only(self):
        preset = providers.PRESETS["vertex"]
        self.assertEqual(preset.models, (VERTEX_MODEL,))
        self.assertEqual(preset.key_envs, ("GOOGLE_API_KEY",))
        self.assertEqual(preset.google_models, ("*",))
        self.assertNotIn("GOOGLE_API_KEY", providers.PRESETS["gemini"].key_envs)

    def test_gemini_preset_speaks_native_protocol(self):
        preset = providers.PRESETS["gemini"]
        self.assertEqual(preset.models, (MODEL,))
        self.assertEqual(preset.key_envs, ("GEMINI_API_KEY",))
        self.assertEqual(preset.google_models, ("*",))
        #  签名由原生层自己存取，chat 一路的签名管线不该再对它生效
        self.assertEqual(preset.signature_models, ())
        self.assertFalse(preset.base_url.rstrip("/").endswith("/openai"))

    def test_bare_names_resolve_to_their_own_provider(self):
        from tests.test_providers import config, isolated_env

        with isolated_env({"GEMINI_API_KEY": "g-" + "k" * 6, "GOOGLE_API_KEY": "v-" + "k" * 6}):
            registry = providers.build(config(base_url=""))
            route = registry.resolve(MODEL)
            self.assertEqual((route.provider, route.client.protocol_for(MODEL)), ("gemini", responses.GOOGLE))
            #  两家在册型号不同名：谁也不是谁的兜底
            self.assertEqual(registry.backups(MODEL), [])
            route = registry.resolve(VERTEX_MODEL)
            self.assertEqual((route.provider, route.client.protocol_for(VERTEX_MODEL)),
                             ("vertex", responses.GOOGLE))
            self.assertEqual(registry.backups(VERTEX_MODEL), [])
            #  不在册的型号仍可按前缀点名走 Vertex
            self.assertEqual(registry.resolve("vertex/" + MODEL).provider, "vertex")
        self.assertEqual(providers.accepted_efforts("vertex", VERTEX_MODEL),
                         ("low", "medium", "high", "xhigh", "max"))
        order = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
        #  实测不认的档位就近换成认的，别换来一个 400
        self.assertEqual(providers.effort_for("gemini", MODEL, "xhigh", order), "max")
        self.assertEqual(providers.effort_for("gemini", MODEL, "minimal", order), "low")

    def test_shared_key_name_is_not_stripped_from_subprocesses(self):
        from xiaoyu import tools

        self.assertNotIn("GOOGLE_API_KEY", tools.non_inheritable_env_names())
        self.assertIn("GEMINI_API_KEY", tools.non_inheritable_env_names())


if __name__ == "__main__":
    unittest.main()
