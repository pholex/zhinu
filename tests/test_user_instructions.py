"""全局指令文件：只认用户配置目录下那一份，只进交互式终端会话，有界，载入了什么要说。"""

import contextlib
import io
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from xiaoyu import cli, user_instructions as ui_doc
from xiaoyu.config import Config

from .test_agent_paths import AgentTestCase


class FileCase(TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.path = self.home / "config" / "AGENTS.md"
        patch = mock.patch.object(ui_doc, "default_path", return_value=self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def config(self) -> Config:
        return Config(base_url="http://x", model="m", workspace=self.home)


class LoadTest(FileCase):
    def test_missing_or_empty_file_loads_nothing_and_creates_nothing(self) -> None:
        self.assertEqual(ui_doc.load(), ui_doc.Loaded())
        self.assertFalse(self.path.parent.exists())
        self.write("  \n\n")
        self.assertEqual(ui_doc.load(), ui_doc.Loaded())

    def test_body_is_kept_verbatim_after_the_lead(self) -> None:
        self.write("# 我的规范\n- 提交不加 trailer {name}\n")
        loaded = ui_doc.load()
        self.assertTrue(loaded.text.endswith("# 我的规范\n- 提交不加 trailer {name}"))
        self.assertIn(str(self.path), loaded.text)
        self.assertEqual(loaded.included, loaded.total)

    def test_over_the_cap_is_cut_and_says_so(self) -> None:
        self.write("字" * (ui_doc.CAP + 30) + "尾巴")
        loaded = ui_doc.load()
        self.assertEqual((loaded.included, loaded.total), (ui_doc.CAP, ui_doc.CAP + 32))
        self.assertNotIn("尾巴", loaded.text)
        self.assertIn("还有 32 字没有载入", loaded.text)

    def test_invisible_characters_are_stripped(self) -> None:
        self.write("照做\U000e0041\U000e0042这一条")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(ui_doc.load().text.endswith("照做这一条"))

    def test_undecodable_bytes_do_not_raise(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"\xff\xfe ok")
        self.assertIn("ok", ui_doc.load().text)

    def test_default_location_is_the_user_config_directory(self) -> None:
        mock.patch.stopall()
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home), "APPDATA": str(self.home)}):
            self.assertEqual(ui_doc.default_path(), self.home / "xiaoyu" / "AGENTS.md")


class StartupTest(FileCase):
    def test_note_and_config(self) -> None:
        config = self.config()
        self.assertEqual(cli.load_user_instructions(config), "")
        self.assertEqual(config.user_instructions, "")
        self.write("提交不加 trailer")
        note = cli.load_user_instructions(config)
        self.assertIn(str(self.path), note)
        self.assertIn("12 字", note)
        self.assertNotIn("上限", note)
        self.assertIn("提交不加 trailer", config.user_instructions)

    def test_truncation_is_announced(self) -> None:
        self.write("字" * (ui_doc.CAP + 5))
        self.assertIn("5 字没有载入", cli.load_user_instructions(self.config()))

    def test_switch_off(self) -> None:
        self.write("提交不加 trailer")
        with mock.patch.dict(os.environ, {"XIAOYU_ENABLE_USER_INSTRUCTIONS": "0"}):
            config = Config.from_env(workspace=self.home)
        self.assertEqual(cli.load_user_instructions(config), "")
        self.assertEqual(config.user_instructions, "")

    def test_unreadable_file_is_reported_not_silently_skipped(self) -> None:
        self.write("x")
        config = self.config()
        with mock.patch.object(ui_doc, "load", side_effect=PermissionError("denied")):
            self.assertIn("没有载入", cli.load_user_instructions(config))
        self.assertEqual(config.user_instructions, "")

    def test_interactive_loads_and_one_shot_does_not(self) -> None:
        self.write("提交不加 trailer")
        seen: list[str] = []

        class Stop(Exception):
            pass

        def frontend(*args, **kwargs):
            raise Stop

        def launch(*argv: str) -> None:
            real = cli.load_user_instructions

            def spy(config):
                note = real(config)
                seen.append(config.user_instructions)
                return note
            with (mock.patch.object(cli, "load_user_instructions", spy),
                  mock.patch.object(cli, "load_personal_memory", return_value=""),
                  mock.patch.object(cli, "make_frontend", frontend),
                  mock.patch.object(cli, "oneshot_frontend", frontend),
                  mock.patch.object(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True, read=lambda: "")),
                  mock.patch.object(cli.sys, "argv", ["xiaoyu", *argv]),
                  contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
                  self.assertRaises(Stop)):
                cli.main()
        where = ("--workspace", str(self.home), "--no-tui")
        launch(*where, "-p", "干活")
        self.assertEqual(seen, [])
        launch(*where)
        self.assertEqual(len(seen), 1)
        self.assertIn("提交不加 trailer", seen[0])


class PromptTest(AgentTestCase):
    def test_segment_only_when_filled_and_before_the_more_specific_ones(self) -> None:
        (self.root / "AGENTS.md").write_text("项目自己的约定", encoding="utf-8")
        self.assertNotIn("全局指令", [label for label, _ in self.build([])._system_segments()])
        self.config.user_instructions = ui_doc.LEAD.format(path="/x/AGENTS.md") + "提交不加 trailer"
        self.config.personal_memory = "\n\n记忆段"
        agent = self.build([])
        labels = [label for label, _ in agent._system_segments()]
        self.assertLess(labels.index("全局指令"), labels.index("个人记忆"))
        self.assertLess(labels.index("个人记忆"), labels.index("项目指令"))
        self.assertIn("提交不加 trailer", agent.messages[0]["content"])

    def test_precedence_is_stated_only_when_sources_can_disagree(self) -> None:
        from xiaoyu.agent import INSTRUCTION_PRECEDENCE

        def stated() -> bool:
            agent = self.build([])
            self.assertEqual(INSTRUCTION_PRECEDENCE in agent.messages[0]["content"],
                             "指令先后" in [label for label, _ in agent._system_segments()])
            return INSTRUCTION_PRECEDENCE in agent.messages[0]["content"]
        self.assertFalse(stated())
        (self.root / "AGENTS.md").write_text("项目自己的约定", encoding="utf-8")
        self.assertFalse(stated())  # 只有项目指令：别的入口的提示一个字不变
        self.config.personal_memory = "\n\n记忆段"
        self.assertTrue(stated())
        (self.root / "AGENTS.md").unlink()
        self.assertFalse(stated())
        self.config.user_instructions = "\n\n全局段"
        self.assertTrue(stated())
        for word in ("用户这次说的话最先", "项目级", "全局级", "向用户确认"):
            self.assertIn(word, INSTRUCTION_PRECEDENCE)

    def test_sub_agents_do_not_get_it(self) -> None:
        self.config.user_instructions = "\n\n只给主会话看的规范"
        agent = self.build([[__import__("tests.test_agent_paths", fromlist=["chunk"]).chunk(content="查到了")]])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.toolbox.get("explore").handler(question="查什么")
        system = self.client.completions.calls[0]["messages"][0]["content"]
        self.assertNotIn("只给主会话看的规范", system)
