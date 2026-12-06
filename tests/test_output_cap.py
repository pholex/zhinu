"""输出上限随窗口余量收缩：输入加上请求的输出超过窗口时，端点会直接拒收。"""

from __future__ import annotations

import contextlib
import io

from xiaoyu.responses import STREAM_MAX_TOKENS

from .test_agent_paths import AgentTestCase, chunk, usage_chunk


def text_turn(prompt_tokens: int) -> list:
    return [chunk(content="ok"), usage_chunk(prompt_tokens, 10)]


class FittedOutputCapTest(AgentTestCase):
    def send(self, agent, text: str) -> dict:
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send(text)
        return self.client.completions.calls[-1]

    def build_capped(self, script: list, window: int = 200_000):
        self.config.context_limit_override = window
        self.config.max_output_tokens = STREAM_MAX_TOKENS
        return self.build(script)

    def test_small_input_leaves_the_default_alone(self):
        agent = self.build_capped([text_turn(1_000)])
        self.assertNotIn("max_tokens", self.send(agent, "hi"))

    def test_cap_shrinks_to_what_the_window_has_left(self):
        #  第一轮回报 150K 输入：加上默认 64K 已经超过 200K 窗口
        agent = self.build_capped([text_turn(150_000), text_turn(150_100)])
        self.send(agent, "一")
        request = self.send(agent, "二")
        cap = request["max_tokens"]
        self.assertLess(cap, STREAM_MAX_TOKENS)
        self.assertLessEqual(agent.context_tokens() + cap, 200_000)
        self.assertGreater(cap, 40_000)

    def test_cap_never_drops_below_the_floor(self):
        agent = self.build_capped([text_turn(199_500), text_turn(199_600)])
        self.send(agent, "一")
        self.assertEqual(self.send(agent, "二")["max_tokens"], agent._MIN_OUTPUT_TOKENS)

    def test_routes_that_send_no_cap_are_left_to_the_upstream(self):
        self.config.context_limit_override = 200_000
        agent = self.build([text_turn(150_000), text_turn(150_100)])
        self.send(agent, "一")
        self.assertNotIn("max_tokens", self.send(agent, "二"))
