"""普通续聊应保留可复用的请求前缀；不模拟服务商的缓存命中。"""
from __future__ import annotations

import contextlib
from copy import deepcopy
import io
from unittest.mock import patch

from .test_agent_paths import AgentTestCase, chunk


class RequestPrefixTest(AgentTestCase):
    def test_plain_followup_preserves_messages_and_tool_order(self):
        agent = self.build([[chunk("第一轮答复")], [chunk("第二轮答复")]])
        requests = []
        create = self.client.completions.create

        def record(**request):
            # 取发送当时的值，防止后续原地修改让两份记录一起变，掩盖回归。
            requests.append(deepcopy((request["messages"], request["tools"])))
            return create(**request)

        with patch.object(self.client.completions, "create", record), contextlib.redirect_stdout(io.StringIO()):
            agent.send("第一轮提问")
            agent.send("第二轮提问")

        self.assertEqual(len(requests), 2)
        (first, first_tools), (second, second_tools) = requests
        self.assertEqual(first[0]["role"], "system")
        self.assertIn({"role": "user", "content": "第一轮提问"}, first)
        self.assertGreaterEqual(len(first_tools), 2)  # 单个工具无法检验顺序。
        self.assertEqual(second_tools, first_tools)
        self.assertEqual(second[:len(first)], first)
        self.assertEqual([(m["role"], m["content"]) for m in second[len(first):]],
                         [("assistant", "第一轮答复"), ("user", "第二轮提问")])
