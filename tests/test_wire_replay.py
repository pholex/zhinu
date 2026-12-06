"""三条协议的字节级回放：真 SDK 解析 + 真传输层翻译，网络换成录好的响应正文。

这里的录制是照各协议公开的线上格式手写的最小样本（不含任何真实账户数据），
用来锁住"SDK 之上、内核之下"那一层，以及流在各种位置断掉时的处理。
回放器本身的纪律见 tests/wire_replay.py。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import anthropic
import httpx2
import openai

from xiaoyu.agent import Agent
from xiaoyu.providers import Registry
from xiaoyu.responses import WILDCARD, wrap
from xiaoyu.tools import Tool, Toolbox

from .test_agent_paths import AgentTestCase
from .wire_replay import Cassette, Recorder, scan_secrets

BASE = "https://replay.invalid"


class WireCase(AgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.config.model = "wire-model"

    def agent_for(self, cassette: Cassette, protocol: str, toolbox: Toolbox | None = None) -> Agent:
        http = cassette.http_client()
        self.addCleanup(http.close)
        sdk = openai.OpenAI(base_url=f"{BASE}/v1", api_key="fixture", max_retries=0, http_client=http)
        if protocol == "anthropic":
            client = wrap(
                sdk, (), (WILDCARD,),
                lambda: anthropic.Anthropic(
                    base_url=BASE, api_key="fixture", max_retries=0, http_client=http
                ),
                provider="anthropic",
            )
        elif protocol == "responses":
            client = wrap(sdk, (WILDCARD,), provider="openai")
        else:
            client = wrap(sdk, (), provider="gateway")
        return Agent(
            self.config, toolbox or Toolbox(self.config),
            registry=Registry.for_client(client), quiet=True,
        )

    def send(self, agent: Agent, text: str = "巴黎天气怎么样") -> str:
        buffer = io.StringIO()
        with mock.patch("xiaoyu.agent.Agent._sleep"), contextlib.redirect_stdout(buffer):
            agent.send(text)
        return buffer.getvalue()


class EveryProtocolTest(WireCase):
    def test_a_plain_answer_arrives_whole_on_each_protocol(self) -> None:
        for protocol, name in (
            ("chat", "chat-text"), ("anthropic", "messages-text"), ("responses", "responses-text"),
        ):
            with self.subTest(protocol=protocol):
                cassette = Cassette(name)
                agent = self.agent_for(cassette, protocol)
                screen = self.send(agent)
                cassette.verify()
                self.assertEqual(agent.last_assistant_text(), "巴黎晴。")
                self.assertNotIn("不完整", screen)
                self.assertEqual(agent.usage.prompt_tokens, 20)

    def test_a_stream_cut_before_its_terminal_event_is_resent(self) -> None:
        """这两条协议一定有收尾事件：没等到就是断流，半截话不能当完整回答收下。"""
        for protocol, name in (
            ("anthropic", "messages-cut-then-complete"),
            ("responses", "responses-cut-then-complete"),
        ):
            with self.subTest(protocol=protocol):
                cassette = Cassette(name)
                agent = self.agent_for(cassette, protocol)
                self.send(agent)
                cassette.verify()
                self.assertEqual(agent.last_assistant_text(), "巴黎晴。")
                answers = [m for m in agent.messages if m.get("role") == "assistant"]
                self.assertEqual(len(answers), 1, "断掉的那半截不该进历史")


class ChatWireTest(WireCase):
    def test_tool_call_fragments_round_trip(self) -> None:
        toolbox = Toolbox(self.config)
        asked: list[str] = []
        toolbox.register(Tool(
            "lookup_weather", "查天气",
            {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
            lambda city: asked.append(city) or "sunny, 22C", requires_approval=False,
        ))
        cassette = Cassette("chat-tool-round-trip")
        agent = self.agent_for(cassette, "chat", toolbox)
        self.send(agent)
        cassette.verify()
        self.assertEqual(asked, ["Paris"])
        self.assertEqual(agent.last_assistant_text(), "巴黎晴。")
        #  第二次请求把调用和结果按 chat 的线上形状带了回去
        replayed = cassette.requests[1]["body"]["messages"]
        call = next(m for m in replayed if m.get("tool_calls"))
        self.assertEqual(call["tool_calls"][0]["id"], "call_fixture_1")
        self.assertEqual(json.loads(call["tool_calls"][0]["function"]["arguments"]), {"city": "Paris"})
        result = next(m for m in replayed if m["role"] == "tool")
        self.assertEqual(result["tool_call_id"], "call_fixture_1")
        self.assertIn("sunny", result["content"])

    def test_a_null_keepalive_frame_is_skipped(self) -> None:
        cassette = Cassette("chat-null-frame")
        agent = self.agent_for(cassette, "chat")
        self.send(agent)
        cassette.verify()
        self.assertEqual(agent.last_assistant_text(), "巴黎晴。")

    def test_text_cut_without_a_finish_signal_is_flagged(self) -> None:
        """chat 没有必到的收尾事件，纯文本断流不重发，但要让用户知道。"""
        cassette = Cassette("chat-cut-mid-text")
        agent = self.agent_for(cassette, "chat")
        screen = self.send(agent)
        cassette.verify()
        self.assertEqual(agent.last_assistant_text(), "巴黎今天的天气是")
        self.assertIn("回答可能不完整", screen)

    def test_a_call_cut_mid_arguments_is_resent_not_executed(self) -> None:
        toolbox = Toolbox(self.config)
        asked: list[str] = []
        toolbox.register(Tool(
            "lookup_weather", "查天气",
            {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
            lambda city: asked.append(city) or "sunny", requires_approval=False,
        ))
        #  第一段在参数写到一半时断掉，第二段是完整的调用；之后脚本用完，
        #  工具结果回传的那次请求会被回放器拒掉——这里只关心前两步
        cassette = Cassette("chat-cut-mid-arguments")
        agent = self.agent_for(cassette, "chat", toolbox)
        with self.assertRaises(Exception):
            self.send(agent)
        self.assertEqual(asked, ["Paris"], "残缺的调用没有执行，重发后的完整调用执行了一次")
        self.assertEqual(cassette.served, 2)


class RefusalAndUsageTest(WireCase):
    def test_a_refusal_is_shown_once_instead_of_resent_as_an_empty_reply(self) -> None:
        """模型的拒绝走单独的字段：不收就是空补全，会被重发、轻推好几轮。"""
        for protocol, name in (("chat", "chat-refusal"), ("responses", "responses-refusal")):
            with self.subTest(protocol=protocol):
                cassette = Cassette(name)
                agent = self.agent_for(cassette, protocol)
                screen = self.send(agent)
                cassette.verify()  # 恰好一次请求
                self.assertEqual(agent.last_assistant_text(), "这个请求我帮不了。")
                self.assertNotIn("空补全", screen)

    def test_usage_reported_inside_the_last_choice_is_counted(self) -> None:
        cassette = Cassette("chat-usage-in-choice")
        agent = self.agent_for(cassette, "chat")
        self.send(agent)
        cassette.verify()
        self.assertEqual(agent.usage.prompt_tokens, 20)
        self.assertEqual(agent.usage.completion_tokens, 5)


class ReplayDisciplineTest(WireCase):
    def test_a_request_beyond_the_recording_fails_the_test(self) -> None:
        cassette = Cassette("chat-text")
        agent = self.agent_for(cassette, "chat")
        self.send(agent)
        with self.assertRaises(Exception):
            self.send(agent, "再问一次")
        with self.assertRaisesRegex(AssertionError, "没有可用的响应"):
            cassette.verify()

    def test_an_unused_exchange_fails_the_test(self) -> None:
        with self.assertRaisesRegex(AssertionError, "只用掉 0 段"):
            Cassette("chat-text").verify()

    def test_a_request_that_differs_from_the_recording_is_named(self) -> None:
        self.config.model = "another-model"
        cassette = Cassette("chat-text")
        agent = self.agent_for(cassette, "chat")
        with self.assertRaises(Exception):
            self.send(agent)
        with self.assertRaisesRegex(AssertionError, r"body\.model"):
            cassette.verify()


class RecorderTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CI", None)

    def upstream(self, body: str) -> httpx2.MockTransport:
        return httpx2.MockTransport(lambda request: httpx2.Response(
            200, headers={"content-type": "text/event-stream", "x-request-id": "req_1"},
            content=body.encode("utf-8"),
        ))

    def record(self, name: str, body: str) -> Recorder:
        recorder = Recorder(name, self.upstream(body), directory=self.directory)
        with httpx2.Client(trust_env=False, transport=recorder.transport()) as http:
            response = http.post(
                f"{BASE}/v1/chat/completions",
                headers={"authorization": "Bearer " + "x" * 24},
                json={"model": "m", "stream": True, "messages": [{"role": "system", "content": "本机提示词"}]},
            )
            self.assertEqual(response.text, body)
        return recorder

    def test_recorded_cassette_replays_and_keeps_no_headers_or_prompt(self) -> None:
        body = 'data: {"x": 1}\n\ndata: [DONE]\n\n'
        path = self.record("demo", body).save()
        saved = path.read_text(encoding="utf-8")
        self.assertNotIn("authorization", saved.lower())
        self.assertNotIn("本机提示词", saved)
        cassette = Cassette("demo", self.directory)
        with cassette.http_client() as http:
            replayed = http.post(f"{BASE}/v1/chat/completions", json={"model": "m", "stream": True})
        self.assertEqual(replayed.text, body)
        cassette.verify()

    def test_existing_recordings_are_never_overwritten(self) -> None:
        self.record("demo", "data: 1\n\n").save()
        with self.assertRaises(FileExistsError):
            Recorder("demo", self.upstream(""), directory=self.directory)

    def test_recording_is_refused_in_ci(self) -> None:
        os.environ["CI"] = "true"
        with self.assertRaises(RuntimeError):
            Recorder("demo", self.upstream(""), directory=self.directory)

    def test_a_body_that_echoes_a_credential_is_not_written(self) -> None:
        leaked = "sk-" + "a1B2" * 8
        recorder = self.record("demo", f'data: {{"echo": "{leaked}"}}\n\n')
        with self.assertRaisesRegex(ValueError, "疑似凭据"):
            recorder.save()
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(scan_secrets("普通正文 sk-short"), [])


if __name__ == "__main__":
    unittest.main()
