"""预算节奏：token 软预算（倒计时 + 到线前收尾 + Anthropic 原生 task_budget）与
轮数预算可申请延期（extend_turns 只在撞顶那一步可见，池子有上限）。"""

from __future__ import annotations

import contextlib
import io
import json
import re
import unittest

from xiaoyu import messages as msgs
from xiaoyu.agent import (
    BUDGET_WRAPUP_INSTRUCTION,
    EXTEND_TURNS_TOOL,
    TURN_EXTENSION_OFFER,
    WRAPUP_INSTRUCTION,
)
from xiaoyu.embedding import measured_send
from xiaoyu.messages import TASK_BUDGET_BETA, TASK_BUDGET_KEY, supports_task_budget
from xiaoyu.responses import OPERATOR_KEY

from .test_agent_paths import AgentTestCase, call_fragment, chunk, usage_chunk
from .test_server_compaction import FakeAnthropicRouteClient

USER = [{"role": "user", "content": "hi"}]


def read_call(n: int) -> list:
    return [chunk(tool_calls=[call_fragment(0, f"c{n}", "read_file", '{"path": "calc.py"}')]),
            usage_chunk(1000, 50)]


def extend_call(turns: int, reason: str = "还差一步") -> list:
    args = json.dumps({"turns": turns, "reason": reason})
    return [chunk(tool_calls=[call_fragment(0, "ext", EXTEND_TURNS_TOOL, args)]), usage_chunk(1000, 20)]


def text(content: str, prompt: int = 1000) -> list:
    return [chunk(content=content), usage_chunk(prompt, 30)]


class TaskBudgetTranslationTest(unittest.TestCase):
    def test_total_only(self):
        request = msgs.to_request("m", USER, None, True, {TASK_BUDGET_KEY: {"total": 64_000}})
        self.assertEqual(request["output_config"]["task_budget"], {"type": "tokens", "total": 64_000})
        self.assertEqual(request["betas"], [TASK_BUDGET_BETA])
        self.assertNotIn(TASK_BUDGET_KEY, request)

    def test_remaining_passed_when_given(self):
        request = msgs.to_request(
            "m", USER, None, True, {TASK_BUDGET_KEY: {"total": 64_000, "remaining": 12_345}}
        )
        self.assertEqual(request["output_config"]["task_budget"]["remaining"], 12_345)

    def test_below_server_minimum_is_dropped(self):
        """官方下限 20k：更小的预算不发（发了是 400），本地倒计时照旧管用。"""
        request = msgs.to_request("m", USER, None, True, {TASK_BUDGET_KEY: {"total": 5_000}})
        self.assertNotIn("output_config", request)
        self.assertNotIn("betas", request)

    def test_model_gate(self):
        for name in ("claude-opus-5", "claude-sonnet-5", "claude-opus-4-7", "claude-fable-5",
                     "claude-fable-5-2", "claude-haiku-5-5"):
            self.assertTrue(supports_task_budget(name), name)
        for name in ("claude-sonnet-4-6", "claude-haiku-4-5", "gpt-5.6"):
            self.assertFalse(supports_task_budget(name), name)


class TurnExtensionTest(AgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.config.max_iterations = 2
        self.config.turn_extension = 1.0  # 池子 = 2 轮

    def _send(self, agent):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            agent.send("干活")
        return buffer.getvalue()

    def test_model_requests_and_gets_extension_then_finishes(self):
        agent = self.build([read_call(0), read_call(1), extend_call(2), read_call(2), text("完成")])
        out = self._send(agent)
        self.assertIn("批准 2 轮", out)
        self.assertEqual(agent.last_assistant_text(), "完成")
        self.assertEqual(agent.last_stop, "done")
        #  邀约那一步只开 extend_turns 一个工具
        offer_call = self.client.completions.calls[2]
        self.assertEqual([t["function"]["name"] for t in offer_call["tools"]], [EXTEND_TURNS_TOOL])
        #  邀约文案走 operator 通道
        offers = [m for m in agent.messages if m.get("content") == TURN_EXTENSION_OFFER]
        self.assertTrue(offers and offers[0].get(OPERATOR_KEY))

    def test_grant_is_clamped_to_pool(self):
        agent = self.build([read_call(0), read_call(1), extend_call(50), read_call(2), text("完成")])
        out = self._send(agent)
        self.assertIn("申请追加 50 轮", out)
        self.assertIn("批准 2 轮", out)
        tool_msgs = [m for m in agent.messages if m.get("role") == "tool" and "已批准" in m["content"]]
        self.assertIn("申请 50，剩余可追加 0", tool_msgs[0]["content"])

    def test_pool_exhausted_falls_back_to_wrapup(self):
        """池子用完再撞顶：不再邀约，直接要总结（带旧的收尾指令）。"""
        agent = self.build([
            read_call(0), read_call(1), extend_call(2),
            read_call(2), read_call(3),          # 追加的 2 轮也用光
            text("总结：做到一半"),               # 收尾
        ])
        out = self._send(agent)
        self.assertIn("已达到单轮工具调用上限 4", out)
        self.assertEqual(agent.last_stop, "turn_cap")
        self.assertTrue(any(m.get("content") == WRAPUP_INSTRUCTION for m in agent.messages))
        #  收尾步的工具表与前一步相同（前缀缓存接得上），不再是把表拿掉
        calls = self.client.completions.calls
        self.assertEqual(calls[-1]["tools"], calls[-2]["tools"])

    def test_model_declines_extension_by_summarising(self):
        """邀约那步模型直接给正文 = 已收尾，不再追加收尾调用。"""
        agent = self.build([read_call(0), read_call(1), text("不用了，已完成")])
        self._send(agent)
        self.assertEqual(len(self.client.completions.calls), 3)
        self.assertEqual(agent.last_stop, "turn_cap")
        self.assertEqual(agent.last_assistant_text(), "不用了，已完成")

    def test_extension_disabled(self):
        self.config.turn_extension = 0
        agent = self.build([read_call(0), read_call(1), text("总结")])
        out = self._send(agent)
        self.assertIn("已达到单轮工具调用上限 2", out)
        self.assertNotIn("询问模型", out)


class TokenBudgetTest(AgentTestCase):
    def _send(self, agent, prompt="干活"):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            agent.send(prompt)
        return buffer.getvalue()

    def test_countdown_notices_once_per_threshold(self):
        self.config.budget_tokens = 10_000
        #  每次调用 prompt 3000：第 2 次后 60%（过 50%）、第 3 次后 90%（过 80%，随即到线收尾）
        agent = self.build([
            [chunk(tool_calls=[call_fragment(0, f"c{n}", "read_file", '{"path": "calc.py"}')]),
             usage_chunk(3000, 0)] for n in range(3)
        ] + [text("完成", prompt=100)])
        out = self._send(agent)
        notes = [m for m in agent.messages if m.get(OPERATOR_KEY) and "[预算]" in str(m.get("content"))]
        ratios = [n["content"].split("（")[1].split("%")[0] for n in notes]
        self.assertEqual(ratios, ["60", "90"])
        self.assertIn("预算 60%", out)
        self.assertIn("预算 90%", out)

    def test_exhaustion_wraps_up_before_hard_line(self):
        """还剩的钱不够再付一次上下文：停下来交代现场，而不是开工到一半被砍。"""
        self.config.budget_tokens = 7_000
        self.client_script = [
            [chunk(tool_calls=[call_fragment(0, "c0", "read_file", '{"path": "calc.py"}')]), usage_chunk(3000, 0)],
            [chunk(tool_calls=[call_fragment(0, "c1", "read_file", '{"path": "calc.py"}')]), usage_chunk(3000, 0)],
            text("已完成 A，剩 B", prompt=500),
        ]
        agent = self.build(self.client_script)
        #  上下文大小钉死：真实估值含系统提示与工具表，各平台不一样大——估出来
        #  超过预算的机器上一步没走就收尾，脚本里的两步工具调用成了收尾步的回复，
        #  这个用例测的就不是它写的那件事了
        agent.context_tokens = lambda: 3000  # type: ignore[method-assign]
        out = self._send(agent)
        self.assertIn("token 预算即将用尽", out)
        self.assertEqual(agent.last_stop, "budget")
        self.assertTrue(any(m.get("content") == BUDGET_WRAPUP_INSTRUCTION for m in agent.messages))
        #  走了两步工具调用，第三次是收尾：已花 6000，再付一次 3000 的上下文就越线
        calls = self.client.completions.calls
        self.assertEqual(len(calls), 3)
        self.assertEqual(agent.last_assistant_text(), "已完成 A，剩 B")
        #  收尾步只说话：收尾指令之后没有再执行过工具。工具表照发（前缀缓存接得上）
        wrapup = next(i for i, m in enumerate(agent.messages) if m.get("content") == BUDGET_WRAPUP_INSTRUCTION)
        self.assertFalse([m for m in agent.messages[wrapup:] if m.get("role") == "tool" or m.get("tool_calls")])
        self.assertEqual(calls[-1]["tools"], calls[-2]["tools"])

    def test_run_result_reports_stopped(self):
        self.config.turn_extension = 0
        self.config.max_iterations = 1
        agent = self.build([read_call(0), text("总结")])
        with contextlib.redirect_stdout(io.StringIO()):
            result = measured_send(agent, "干活")
        self.assertEqual(result.stopped, "turn_cap")

    def test_set_budget_resets_notices(self):
        agent = self.build([])
        agent._budget_notified.add(0.5)  # noqa: SLF001
        agent.set_budget_tokens(50_000)
        self.assertEqual(agent.config.budget_tokens, 50_000)
        self.assertEqual(agent._budget_notified, set())  # noqa: SLF001
        agent.set_budget_tokens(None)
        self.assertIsNone(agent.config.budget_tokens)


class NativeTaskBudgetTest(AgentTestCase):
    def build(self, script, **kwargs):
        from xiaoyu.agent import Agent
        from xiaoyu.providers import Registry
        from xiaoyu.tools import Toolbox

        client = FakeAnthropicRouteClient(script)
        self.client = client
        return Agent(self.config, Toolbox(self.config), registry=Registry.for_client(client), **kwargs)

    def test_hint_total_only_then_remaining_after_rewrite(self):
        self.config.model = "claude-opus-5"
        self.config.budget_tokens = 64_000
        agent = self.build([text("ok"), text("ok")])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("hi")
        self.assertEqual(self.client.chat.completions.calls[-1][TASK_BUDGET_KEY], {"total": 64_000})
        #  历史被改写（压缩等）后补 remaining
        agent.history_version += 1
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("hi")
        hint = self.client.chat.completions.calls[-1][TASK_BUDGET_KEY]
        self.assertEqual(hint["total"], 64_000)
        self.assertIn("remaining", hint)

    def test_no_budget_no_hint(self):
        self.config.model = "claude-opus-5"
        agent = self.build([text("ok")])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("hi")
        self.assertNotIn(TASK_BUDGET_KEY, self.client.chat.completions.calls[-1])


if __name__ == "__main__":
    unittest.main()


def read_call_with_prompt(n: int, prompt: int) -> list:
    return [chunk(tool_calls=[call_fragment(0, f"c{n}", "read_file", '{"path": "calc.py"}')]),
            usage_chunk(prompt, 50)]


class HeadroomNoticeTest(AgentTestCase):
    """上下文余量 / 轮数余量的主动提示：跨线各报一次、走 operator 通道、不碰 system prompt。"""

    def _send(self, agent, prompt="干活"):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            agent.send(prompt)
        return buffer.getvalue()

    @staticmethod
    def _notes(agent) -> list[str]:
        return [
            str(m.get("content")) for m in agent.messages
            if m.get(OPERATOR_KEY) and str(m.get("content")).startswith("[余量]")
        ]

    def test_context_notices_at_half_and_four_fifths_of_threshold(self):
        #  窗口 40k × 阈值 0.7 = 28k。首步没有锚点，system prompt + 工具 schema 的
        #  本地估算约 5k（18%，不过线）；之后锚点 16000 → 约 57%（过 50%）、
        #  23500 → 约 84%（过 80%）。数值离阈值与提示线都留了余量：锚点之后的
        #  增量估算浮动不会把判定推过线，也不会碰到压缩阈值
        self.config.context_limit = 40_000
        self.config.compact_at = 0.7
        agent = self.build([
            read_call_with_prompt(0, 16_000),
            read_call_with_prompt(1, 23_500),
            read_call_with_prompt(2, 23_600),
            text("完成", prompt=23_700),
        ])
        out = self._send(agent)
        notes = self._notes(agent)
        self.assertEqual(len(notes), 2, notes)
        self.assertIn("距压缩阈值（28k）", notes[0])
        #  百分比按锚点 + 增量估算得出，只断言落在各自的区间里，不押具体数值
        percents = [int(re.search(r"（(\d+)%）", note).group(1)) for note in notes]
        self.assertTrue(50 <= percents[0] < 80, percents)
        self.assertTrue(80 <= percents[1] < 100, percents)
        #  屏幕上只有 80% 那一次，且是给用户看的说法，不念给模型的指令
        self.assertEqual(out.count("[余量]"), 1, out)
        self.assertIn("接近压缩阈值（28k）", out)
        self.assertIn("无需你操作", out)
        self.assertNotIn("重要结论请先落到", out)
        #  system prompt 一个字不动：它是 prompt cache 的前缀资产
        self.assertEqual(agent.messages[0]["content"], agent._system_prompt())
        #  提示文案进了合成文本集合，压缩时不会被当成用户原话
        self.assertTrue(all(note in agent.compactor.synthetic_user_texts for note in notes))

    def test_context_notice_rebases_after_history_rewrite(self):
        """历史被改写（压缩/回滚/翻篇）后按现状重定基线：已越过的线不回头再报。"""
        self.config.context_limit = 40_000
        self.config.compact_at = 0.7
        agent = self.build([read_call_with_prompt(0, 16_000), text("完成", prompt=16_100)])
        out = self._send(agent)
        self.assertEqual(len(self._notes(agent)), 1)
        self.assertNotIn("[余量]", out)  # 只过 50%：模型知情，不上屏
        #  模拟一次改写：锚点作废、版本 +1，用量仍在 50% 以上
        agent._history_rewritten()
        agent._anchor = (16_500, len(agent.messages))
        self.client.completions.script.extend([text("再来", prompt=16_600)])
        self._send(agent, "继续")
        self.assertEqual(len(self._notes(agent)), 1)

    def test_turn_notices_once_per_threshold_per_turn(self):
        self.config.max_iterations = 5
        self.config.turn_extension = 0
        agent = self.build([
            read_call(0), read_call(1), read_call(2), read_call(3), text("完成"),
        ])
        self._send(agent)
        notes = self._notes(agent)
        #  第 3 步前（已用 2/5 = 40%）不报；第 4 步前 3/5 = 60% 过 50%；第 5 步前 4/5 = 80%
        self.assertEqual(len(notes), 2, notes)
        self.assertIn("轮数已用 3 / 5", notes[0])
        self.assertIn("轮数已用 4 / 5", notes[1])
        #  新的一轮按轮归零，再次跨线再报
        self.client.completions.script.extend([read_call(4), read_call(5), read_call(6), text("好")])
        self._send(agent, "继续")
        self.assertEqual(len(self._notes(agent)), 3)

    def test_turn_notice_reaches_screen_only_near_limit_in_user_wording(self):
        """50% 只告诉模型；80% 才上屏，且不是把给模型的指令原样念给用户。"""
        self.config.max_iterations = 5
        self.config.turn_extension = 0
        agent = self.build([read_call(0), read_call(1), read_call(2), text("完成")])
        out = self._send(agent)
        self.assertEqual(len(self._notes(agent)), 1)  # 3/5 过 50%，模型知情
        self.assertNotIn("[余量]", out)
        self.client.completions.script.extend([
            read_call(3), read_call(4), read_call(5), read_call(6), text("好"),
        ])
        out = self._send(agent, "继续")
        self.assertEqual(out.count("[余量]"), 1, out)
        self.assertIn("本轮已用 4 / 5 轮工具调用", out)
        self.assertIn("模型会直接收尾", out)
        self.assertNotIn("只能申请有限的延期", out)
        #  允许延期时说法跟着变
        self.config.turn_extension = 1.0
        self.assertIn("自行申请延期或收尾", agent._turn_screen_line(4, 5))

    def test_quiet_sub_agent_keeps_notice_off_screen(self):
        """子 agent 的余量只给模型看：operator 通道照记，不上用户的屏。"""
        self.config.max_iterations = 5
        self.config.turn_extension = 0
        agent = self.build([
            read_call(0), read_call(1), read_call(2), read_call(3), text("完成"),
        ])
        agent.quiet = True
        out = self._send(agent)
        self.assertEqual(len(self._notes(agent)), 2)
        self.assertNotIn("[余量]", out)

    def test_no_notice_when_far_from_limits(self):
        agent = self.build([read_call(0), text("完成")])
        self._send(agent)
        self.assertEqual(self._notes(agent), [])
