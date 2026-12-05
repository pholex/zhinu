"""! 先记录，只有用户显式接手才起模型轮；stderr 不是失败判据。"""

import contextlib
import io
import subprocess
from unittest import mock, skipUnless

from xiaoyu import keys
from xiaoyu.cli import _repl_loop

from .test_agent_paths import AgentTestCase
from .test_tui import HAS_TUI


class ShellHandoffTest(AgentTestCase):
    def test_plain_handoff(self):
        agent = self.build([])
        output = io.StringIO()
        steps = iter(["!example", "!", "!", "/exit"])
        done = subprocess.CompletedProcess("example", 0, "", "Switched to branch 'main'\n")
        with (contextlib.redirect_stdout(output),
              mock.patch("builtins.input", side_effect=lambda _: next(steps)),
              mock.patch("xiaoyu.cli.subprocess.run", return_value=done) as run,
              mock.patch("xiaoyu.cli.ui.error", side_effect=lambda s: f"ERROR_STYLE:{s}"),
              mock.patch.object(agent, "send") as send):
            _repl_loop(agent)
        run.assert_called_once()
        send.assert_called_once_with(keys.SHELL_CONTINUE)
        text = output.getvalue()
        self.assertIn("Switched to branch 'main'", text)
        self.assertNotIn("ERROR_STYLE:Switched", text)
        self.assertIn("命令执行成功（退出码 0）", text)
        self.assertIn("等待你输入", text)
        self.assertIn("用法：! 命令，如 ! git status", text)  # 第二个裸 ! 已失效

    @skipUnless(HAS_TUI, "未安装 tui 可选依赖")
    def test_live_status_and_explicit_turn(self):
        from rich.console import Console
        from xiaoyu.tui_live import LiveTui

        for code in (0, 3):
            with self.subTest(code=code):
                agent = self.build([])
                front = LiveTui(agent.permissions, console=Console(file=io.StringIO(), width=120))
                front.agent, front._screen = agent, mock.MagicMock()
                done = subprocess.CompletedProcess("example", code, "", "diagnostic\n")
                with (mock.patch("xiaoyu.cli.subprocess.run", return_value=done) as run,
                      mock.patch.object(front.console, "print") as display,
                      mock.patch.object(front, "_turn") as turn):
                    front._handle("!example", False)
                    turn.assert_not_called()
                    shown = {call.args[0].plain: call.args[0].style for call in display.call_args_list}
                    self.assertNotEqual(shown["diagnostic"], "status.error")
                    status = next(line for line in shown if f"退出码 {code}" in line)
                    self.assertEqual(shown[status], "status.error" if code else "status.success")
                    self.assertIn("执行失败" if code else "执行成功", status)
                    self.assertIn("diagnostic", agent.messages[-1]["content"])
                    front._handle("!", False)
                    front._handle("!", False)
                    turn.assert_called_once_with(keys.SHELL_CONTINUE)
                    run.assert_called_once()

    def test_literal_bang_is_not_handoff(self):
        self.assertEqual(keys.classify_input("!", literal=True, after_shell=True), keys.InputAction("send", "!"))
