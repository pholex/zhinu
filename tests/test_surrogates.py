"""孤立代理项不能把会话弄坏：进历史之前合回去或换掉，各个编码出口再兜一层。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.test_agent_paths import AgentTestCase, chunk, usage_chunk
from xiaoyu import surrogates
from xiaoyu.events import TextDelta
from xiaoyu.session_log import SessionLog

HIGH, LOW = "\ud83d", "\ude00"
EMOJI = "\U0001f600"


class ScrubTest(unittest.TestCase):
    def test_clean_text_is_returned_as_is(self) -> None:
        text = "普通文字 " + EMOJI
        self.assertIs(surrogates.scrub(text), text)

    def test_adjacent_halves_are_joined_and_strays_replaced(self) -> None:
        self.assertEqual(surrogates.scrub(f"a{HIGH}{LOW}b"), f"a{EMOJI}b")
        self.assertEqual(surrogates.scrub(f"a{HIGH}b"), "a�b")
        self.assertEqual(surrogates.scrub(f"a{LOW}{HIGH}b"), "a��b")
        surrogates.scrub(f"{LOW}x{HIGH}").encode("utf-8")

    def test_containers_are_cleaned_in_place_including_keys(self) -> None:
        inner = [f"x{HIGH}", {"k": LOW}]
        message = {"role": "tool", "content": f"{HIGH}{LOW}", "items": inner, f"k{HIGH}": 1, "n": 3}
        self.assertIs(surrogates.scrub_value(message), message)
        self.assertIs(message["items"], inner)
        json.dumps(message, ensure_ascii=False).encode("utf-8")
        self.assertEqual(message["content"], EMOJI)
        self.assertEqual(message["k�"], 1)

    def test_trailing_high_half_is_held_back(self) -> None:
        self.assertEqual(surrogates.split_trailing_high(f"ab{HIGH}"), ("ab", HIGH))
        self.assertEqual(surrogates.split_trailing_high(f"ab{LOW}"), (f"ab{LOW}", ""))
        self.assertEqual(surrogates.split_trailing_high(""), ("", ""))


class SessionTest(AgentTestCase):
    def test_a_character_split_across_two_chunks_does_not_break_the_session(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        log = SessionLog.create("m", str(self.root), directory=Path(folder))
        self.addCleanup(log.close)  # 先于临时目录清理：Windows 删不掉还开着的锁文件
        agent = self.build(
            [
                [chunk("好 "), chunk(HIGH), chunk(LOW), chunk(" 完"), usage_chunk(10, 5)],
                [chunk("第二轮"), usage_chunk(10, 5)],
            ],
            session_log=log,
        )
        shown: list[str] = []
        previous = agent.emit

        def emit(event):
            if isinstance(event, TextDelta):
                shown.append(event.text)
            return previous(event)

        agent.emit = emit
        agent.send("你好")
        agent.send("继续")

        self.assertEqual(agent.messages[2]["content"], f"好 {EMOJI} 完")
        json.dumps(agent.messages, ensure_ascii=False).encode("utf-8")
        self.assertTrue(log.complete)
        for piece in shown:
            piece.encode("utf-8")
        self.assertEqual("".join(shown[:3]), f"好 {EMOJI} 完")
        on_disk = Path(log.path).read_text(encoding="utf-8")
        self.assertIn(EMOJI, on_disk)
        self.assertIn("第二轮", on_disk)

    def test_a_stray_half_in_the_prompt_is_replaced_before_it_enters_history(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        log = SessionLog.create("m", str(self.root), directory=Path(folder))
        self.addCleanup(log.close)  # 先于临时目录清理：Windows 删不掉还开着的锁文件
        agent = self.build([[chunk("收到"), usage_chunk(10, 5)]], session_log=log)
        agent.send(json.loads('"前半个 \\ud83d 在这"'))
        json.dumps(agent.messages, ensure_ascii=False).encode("utf-8")
        self.assertTrue(log.complete)
        self.assertIn("�", Path(log.path).read_text(encoding="utf-8"))

    def test_log_events_with_a_stray_half_are_still_written(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        log = SessionLog.create("m", str(self.root), directory=Path(folder))
        self.addCleanup(log.close)  # 先于临时目录清理：Windows 删不掉还开着的锁文件
        log.event("error", detail=f"boom {HIGH}")
        self.assertTrue(log.complete)
        self.assertIn("boom �", Path(log.path).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
