"""长时间空闲后的第一轮开头清理旧工具输出；没空闲够、省不下多少、关掉时都不动。"""

import contextlib
import io
import json
import time

from xiaoyu.session_log import SessionLog

from .test_agent_paths import AgentTestCase, chunk, usage_chunk
from .test_microcompact import tool_exchange

_MARKER = "[结果已清理"


class IdleTrimTest(AgentTestCase):
    def prepared(self, *, output_chars: int = 6000, exchanges: int = 6, **kwargs):
        agent = self.build([[chunk("好"), usage_chunk(10, 5)]], **kwargs)
        agent.messages.append({"role": "user", "content": "查一下南京那台机器"})
        for index in range(exchanges):
            agent.messages.extend(tool_exchange(f"c{index}", "bash", "x" * output_chars))
        agent.messages.append({"role": "assistant", "content": "查完了。"})
        #  垫几条短消息，让上面的工具输出落到受保护的最近几条之外
        for index in range(5):
            agent.messages.append({"role": "user", "content": f"问 {index}"})
            agent.messages.append({"role": "assistant", "content": f"答 {index}"})
        return agent

    def send(self, agent) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("换个话题")
        return sum(
            1 for message in agent.messages
            if message.get("role") == "tool" and str(message.get("content")).startswith(_MARKER)
        )

    def test_old_tool_output_is_cleared_after_a_long_idle(self) -> None:
        path = self.root / "session.jsonl"
        log = SessionLog(path)
        self.addCleanup(log.release)
        agent = self.prepared(session_log=log)
        agent._last_turn_end = time.time() - 31 * 60
        self.assertEqual(self.send(agent), 6)
        #  瘦身发生在请求之前：发给模型的历史里已经是占位符
        sent = json.dumps(self.client.completions.calls[0]["messages"], ensure_ascii=False)
        self.assertIn(_MARKER, sent)
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        (event,) = [e for e in events if e.get("event") == "microcompact"]
        self.assertEqual((event["reason"], event["cleared"]), ("idle", 6))
        self.assertGreaterEqual(event["idle_s"], 31 * 60)

    def test_a_short_pause_leaves_history_alone(self) -> None:
        agent = self.prepared()
        agent._last_turn_end = time.time() - 5 * 60
        self.assertEqual(self.send(agent), 0)

    def test_a_first_turn_or_resumed_history_is_left_alone(self) -> None:
        agent = self.prepared()
        self.assertIsNone(agent._last_turn_end)
        self.assertEqual(self.send(agent), 0)

    def test_small_savings_are_not_worth_rewriting_history(self) -> None:
        agent = self.prepared(output_chars=1000)
        agent._last_turn_end = time.time() - 31 * 60
        self.assertEqual(self.send(agent), 0)

    def test_zero_minutes_turns_it_off(self) -> None:
        self.config.idle_trim_minutes = 0
        agent = self.prepared()
        agent._last_turn_end = time.time() - 24 * 3600
        self.assertEqual(self.send(agent), 0)

    def test_the_end_of_a_turn_is_recorded(self) -> None:
        agent = self.prepared()
        before = time.time()
        self.send(agent)
        self.assertGreaterEqual(agent._last_turn_end, before)

    def test_env_switch_is_read(self) -> None:
        from unittest import mock

        from xiaoyu.config import Config

        with mock.patch.dict("os.environ", {"XIAOYU_IDLE_TRIM_MINUTES": "0"}):
            self.assertEqual(Config.from_env().idle_trim_minutes, 0)
