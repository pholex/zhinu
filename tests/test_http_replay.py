"""Gemini 并行工具回传的离线协议回归（2026-08-24 实测故障见 test_agent_paths）。

样本取自公开天气测试录制 gemini-parallel-tool-signatures.json（5b2875caf8）。
只保留请求契约和两段 SSE 正文；签名、调用和响应 ID 替换为测试值。
不保存请求头、账户信息或本机对话。这里没有录制模式，也不使用真实端点。
"""

import json
from pathlib import Path

import httpx2
import openai

from xiaoyu.agent import Agent
from xiaoyu.providers import Registry
from xiaoyu.responses import wrap
from xiaoyu.tools import Tool, Toolbox

from .test_agent_paths import AgentTestCase


FIXTURES = Path(__file__).parent / "fixtures" / "http_replay"


class TestGeminiHttpReplay(AgentTestCase):
    def test_indexless_calls_round_trip_with_one_signature(self):
        case = json.loads((FIXTURES / "gemini-requests.json").read_text(encoding="utf-8"))
        tool = case["tool"]
        toolbox = Toolbox(self.config)
        weather = {"Paris": '{"temperature":22,"condition":"sunny"}',
                   "Tokyo": '{"temperature":0,"condition":"unknown"}'}
        toolbox.register(Tool(tool["name"], tool["description"], tool["parameters"],
                              lambda city: weather[city], requires_approval=False))
        self.config.model = case["model"]
        served = 0
        mismatches = []

        def replay(request):
            nonlocal served
            body = json.loads(request.content)
            try:
                self.assertLess(served, 2, "录制耗尽后仍有请求")
                self.assertEqual((request.method, request.url.path), (case["method"], case["path"]))
                self.assertEqual(body["model"], case["model"])
                self.assertIs(body["stream"], case["stream"])
                self.assertIn(tool["name"], [t["function"]["name"] for t in body["tools"]])
                # system 和其他工具不属于这个协议契约，不把本机提示词录进夹具。
                messages = [m for m in body["messages"] if m["role"] != "system"]
                self.assertEqual(messages[:1], [{"role": "user", "content": case["prompt"]}])
                self.assertEqual(messages[1:], case["continuation"] if served else [])
            except AssertionError as exc:
                # SDK 会把传输层抛错包装为连接错误；用 400 拒绝，保留真正的断言。
                mismatches.append(exc)
                return httpx2.Response(400, json={"error": {"message": "请求不匹配录制"}})
            served += 1
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   content=(FIXTURES / f"gemini-{served}.sse").read_bytes())

        with openai.OpenAI(base_url="https://replay.invalid/v1beta/openai", api_key="fixture",
                           max_retries=0, http_client=httpx2.Client(trust_env=False,
                           transport=httpx2.MockTransport(replay))) as sdk:
            client = wrap(sdk, (), provider="gateway", signature_models=(case["model"],))
            agent = Agent(self.config, toolbox, registry=Registry.for_client(client), quiet=True)
            try:
                agent.send(case["prompt"])
            finally:
                if mismatches:
                    raise mismatches[0]
        self.assertEqual(served, 2, "未消费完整的两轮录制")
        self.assertEqual(agent.messages[-1]["content"],
                         "It is currently sunny and 22°C in Paris, while Tokyo is 0°C.")
