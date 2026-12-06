"""环境差量播报：变了才说、一步一条、恢复会话先全量说一次。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu import modes, session_log, world_state
from xiaoyu.agents import distill_history

from tests.test_agent_paths import AgentTestCase, chunk, usage_chunk
from tests.test_new_context import RecordingLog


def text_turn(text: str = "ok") -> list:
    return [chunk(content=text), usage_chunk(100, 10)]


def notes(agent) -> list[str]:
    return [
        m["content"]
        for m in agent.messages
        if m.get("role") == "user" and world_state.is_world_state_note(m.get("content"))
    ]


class WorldStateTest(AgentTestCase):
    def test_unchanged_environment_is_silent(self) -> None:
        agent = self.build([text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.send("二")
        self.assertEqual(notes(agent), [])

    def test_model_switch_left_to_request_layer(self) -> None:
        """会话内换模型不走环境播报（请求层的切换交代负责），一次切换只说一遍。"""
        agent = self.build([text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.switch_model("other-model")
            agent.send("二")
        self.assertEqual(notes(agent), [])
        switched = [m["content"] for m in agent.messages if "模型已切换" in str(m.get("content"))]
        self.assertEqual(len(switched), 1)

    def test_mode_change_reports_only_mode(self) -> None:
        agent = self.build([text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.AUTO)
            agent.send("二")
        found = notes(agent)
        self.assertEqual(len(found), 1)
        self.assertIn("档位", found[0])
        self.assertNotIn("当前模型", found[0])
        self.assertNotIn("工作目录", found[0])
        #  播报排在本轮用户输入之后、模型回复之前
        roles = [m["role"] for m in agent.messages]
        idx = [i for i, m in enumerate(agent.messages) if m["content"] == found[0]][0]
        self.assertEqual(roles[idx - 1 : idx + 2], ["user", "user", "assistant"])

    def test_two_changes_one_note(self) -> None:
        agent = self.build([text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.AUTO)
            agent.config.workspace = agent.config.workspace / "sub"
            agent.send("二")
        found = notes(agent)
        self.assertEqual(len(found), 1)
        self.assertIn("档位", found[0])
        self.assertIn("工作目录", found[0])

    def test_unknown_baseline_reports_full_block_once(self) -> None:
        agent = self.build([text_turn(), text_turn()])
        agent.world_state.baseline = None
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.send("二")
        found = notes(agent)
        self.assertEqual(len(found), 1)
        self.assertIn("此前的环境说明已不在上下文里", found[0])
        self.assertIn("当前模型：main-model", found[0])
        self.assertIn("当前工作目录", found[0])
        self.assertIn("工具：", found[0])
        self.assertNotIn("上下文窗口", found[0])

    def test_note_lost_to_a_history_rewrite_is_restated_in_full(self) -> None:
        """播报被压缩摘掉或被回滚截掉：模型不再知道环境变过，下一步完整重述。"""
        agent = self.build([text_turn(), text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.AUTO)
            agent.send("二")
            first = notes(agent)
            self.assertEqual(len(first), 1)
            #  把带着播报的那一轮整段拿掉（回滚、拒答清理、压缩都是这个效果）
            start = next(i for i, m in enumerate(agent.messages) if m["content"] == "二")
            agent.drop_from(start, "test")
            self.assertEqual(notes(agent), [])
            agent.send("三")
        found = notes(agent)
        self.assertEqual(len(found), 1)
        self.assertIn("此前的环境说明已不在上下文里", found[0])
        self.assertIn("档位", found[0])

    def test_untouched_notes_are_not_restated(self) -> None:
        agent = self.build([text_turn(), text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.AUTO)
            agent.send("二")
            #  改写了历史、但播报还在：不重述
            agent._history_rewritten()
            agent.send("三")
        self.assertEqual(len(notes(agent)), 1)

    def test_reset_does_not_trigger_a_restatement(self) -> None:
        """清空对话时 system prompt 重建过，环境已经从头说了一遍。"""
        agent = self.build([text_turn(), text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.AUTO)
            agent.send("二")
            agent.reset()
            agent.send("三")
        self.assertEqual(notes(agent), [])

    def test_plan_entry_note_is_replayed_when_it_falls_out_of_history(self) -> None:
        agent = self.build([text_turn(), text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.PLAN)
            agent.send("二")
            entry = agent._plan_enter_note
            self.assertEqual(sum(m["content"] == entry for m in agent.messages), 1)
            start = next(i for i, m in enumerate(agent.messages) if m["content"] == entry)
            agent.drop_from(start, "test")
            self.assertTrue(agent.plan_mode)
            agent.send("三")
        self.assertEqual(sum(m["content"] == entry for m in agent.messages), 1)

    def test_note_is_skipped_by_compaction_and_distill(self) -> None:
        agent = self.build([text_turn(), text_turn()])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.set_mode(modes.AUTO)
            #  切换交代同为 harness 注入：数轮次 / 蒸馏一样要跳过
            agent.switch_model("other-model")
            agent.send("二")
        note = notes(agent)[0]
        self.assertIn(note, agent.compactor.synthetic_user_texts)
        starts = session_log.turn_starts(agent.messages, agent.compactor.synthetic_user_texts)
        self.assertEqual([agent.messages[i]["content"] for i in starts], ["一", "二"])
        distilled = distill_history(agent.messages, max_tokens=10_000, synthetic_texts=frozenset())
        self.assertFalse(any(world_state.is_world_state_note(m["content"]) for m in distilled))
        self.assertFalse(any("模型已切换" in str(m["content"]) for m in distilled))

    def test_baseline_logged_and_restored(self) -> None:
        log = RecordingLog()
        agent = self.build([text_turn(), text_turn()], session_log=log)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("一")
            agent.switch_model("other-model")
            agent.send("二")
        baselines = [fields["baseline"] for kind, fields in log.events if kind == "world_state"]
        self.assertEqual(baselines[-1]["model"], {"value": "other-model"})
        #  临时字段不落盘
        self.assertNotIn("_text", baselines[-1]["project_instructions"])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            lines = [json.dumps({"event": "meta", "format": 2})]
            lines += [
                json.dumps({"event": "world_state", "baseline": b}, ensure_ascii=False)
                for b in baselines
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertEqual(session_log.last_world_state(path), baselines[-1])
            self.assertIsNone(session_log.last_world_state(Path(tmp) / "missing.jsonl"))

            #  restore 接上基线：模型与日志一致则下一步不播报
            fresh = self.build([text_turn()])
            fresh.switch_model("other-model")
            fresh.restore([{"role": "user", "content": "旧"}, {"role": "assistant", "content": "旧答"}], source=str(path))
            self.assertEqual(fresh.world_state.baseline, baselines[-1])
            with contextlib.redirect_stdout(io.StringIO()):
                fresh.send("三")
            self.assertEqual(notes(fresh), [])

    def test_restore_without_log_marks_unknown(self) -> None:
        agent = self.build([text_turn()])
        agent.restore([{"role": "user", "content": "旧"}, {"role": "assistant", "content": "旧答"}])
        self.assertIsNone(agent.world_state.baseline)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("三")
        self.assertEqual(len(notes(agent)), 1)


class DateTest(AgentTestCase):
    """模型不知道今天几号，而它自己意识不到该去查。"""

    def test_session_starts_knowing_the_date_without_an_extra_message(self) -> None:
        with mock.patch.object(world_state, "today", return_value="2026-09-29（星期二）"):
            agent = self.build([text_turn()])
            with contextlib.redirect_stdout(io.StringIO()):
                agent.send("一")
        self.assertIn("今天是 2026-09-29（星期二）", agent.messages[0]["content"])
        self.assertEqual(notes(agent), [])

    def test_crossing_midnight_is_announced_once(self) -> None:
        with mock.patch.object(world_state, "today", return_value="2026-09-29（星期二）"):
            agent = self.build([text_turn(), text_turn(), text_turn()])
            with contextlib.redirect_stdout(io.StringIO()):
                agent.send("一")
        system_before = agent.messages[0]["content"]
        with mock.patch.object(world_state, "today", return_value="2026-09-30（星期三）"):
            with contextlib.redirect_stdout(io.StringIO()):
                agent.send("二")
                agent.send("三")
        (note,) = notes(agent)
        self.assertIn("今天是 2026-09-30（星期三）", note)
        #  system prompt 是缓存前缀，会话内不动
        self.assertEqual(agent.messages[0]["content"], system_before)

    def test_today_names_the_weekday(self) -> None:
        from datetime import date

        text = world_state.today()
        self.assertTrue(text.startswith(date.today().isoformat()))
        self.assertRegex(text, r"（星期[一二三四五六日]）$")


class SectionUnitTest(unittest.TestCase):
    def test_names_section_diff(self) -> None:
        section = world_state.NamesSection("tools", lambda a: [], "工具")
        self.assertIsNone(section.render({"names": ["a", "b"]}, {"names": ["a", "b"]}))
        text = section.render({"names": ["a", "b"]}, {"names": ["a", "c"]})
        self.assertIn("新增 c", text)
        self.assertIn("移除 b", text)
        self.assertIn("当前可用工具：a、b", section.render(None, {"names": ["a", "b"]}))

    def test_project_instructions_section(self) -> None:
        section = world_state.ProjectInstructionsSection()
        self.assertIsNone(section.render(None, {"digest": "x", "_text": "t"}))
        self.assertIsNone(section.render({"digest": "x"}, {"digest": "x", "_text": "t"}))
        self.assertIn("新版", section.render({"digest": "x"}, {"digest": "y", "_text": "规则 A"}))
        self.assertIn("已移除", section.render({"digest": "x"}, {"digest": "", "_text": ""}))
        long = "很长" * world_state.PROJECT_TEXT_CAP
        self.assertIn("未随本条附带", section.render({"digest": "x"}, {"digest": "y", "_text": long}))

    def test_render_cap(self) -> None:
        ws = world_state.WorldState(sections=[])
        ws.sections = [
            world_state.ValueSection("big", lambda a: "x" * 5000, lambda v: v),
        ]
        ws.baseline = {"big": {"value": "y"}}
        text = ws.diff(None)  # type: ignore[arg-type]
        self.assertLessEqual(len(text), world_state.RENDER_CAP)
        self.assertTrue(text.endswith(world_state.TAG_CLOSE))


if __name__ == "__main__":
    unittest.main()
