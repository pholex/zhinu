"""sudo 密码通道（askpass.py）与 bash 工具的接线。

真 sudo 不进测试：helper 是 sudo 要执行的那个程序，测试直接起它、扮演 sudo。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from xiaoyu import askpass
from xiaoyu.config import Config
from xiaoyu.tools import Toolbox, _wait_bounded

POSIX = os.name == "posix"


def _drive(bridge: askpass.AskpassBridge, proc: subprocess.Popen, prompt) -> None:
    """扮演等待循环：helper 还活着就反复 service，直到它退出。"""
    deadline = time.monotonic() + 20
    while proc.poll() is None and time.monotonic() < deadline:
        if bridge.service(prompt) == 0:
            time.sleep(0.02)


@unittest.skipUnless(POSIX, "askpass 只在 posix 上有（Windows 没有 sudo）")
class TestBridge(unittest.TestCase):
    def setUp(self) -> None:
        bridge = askpass.AskpassBridge.create()
        self.assertIsNotNone(bridge, "本机建不起 unix socket 通道")
        self.bridge = bridge
        self.addCleanup(self.bridge.close)

    def test_helper_round_trip(self) -> None:
        """helper 把 sudo 的提示交过来、把前端给的密码原样打到 stdout（带换行给 sudo 读行）。"""
        seen: list[str] = []

        def prompt(text: str) -> str | None:
            seen.append(text)
            return "s3cret"

        proc = subprocess.Popen(
            [self.bridge.helper, "[sudo] password for me:"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        _drive(self.bridge, proc, prompt)
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out, b"s3cret\n")
        self.assertEqual(seen, ["[sudo] password for me:"])

    def test_cancel_makes_helper_fail_without_output(self) -> None:
        """前端返回 None（用户取消）：什么都不发，helper 非零退出，sudo 那头拿不到密码。"""
        proc = subprocess.Popen(
            [self.bridge.helper, "Password:"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        _drive(self.bridge, proc, lambda _text: None)
        out, _err = proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(out, b"")

    def test_prompt_text_is_bounded_and_printable(self) -> None:
        """提示文案来自外部进程：控制字符剥掉、超长截断，上屏前就得是干净的。"""
        seen: list[str] = []
        proc = subprocess.Popen(
            [self.bridge.helper, "a\x1b[31mb\x07" + "x" * 10000],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        _drive(self.bridge, proc, lambda text: seen.append(text) or "p")
        proc.communicate(timeout=5)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("\x1b", seen[0])
        self.assertNotIn("\x07", seen[0])
        self.assertTrue(seen[0].startswith("a[31mb"))
        self.assertLessEqual(len(seen[0]), askpass._MAX_PROMPT_BYTES)

    def test_service_without_request_returns_immediately(self) -> None:
        started = time.monotonic()
        self.assertEqual(self.bridge.service(lambda _t: "never"), 0.0)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_env_sets_askpass_and_display_placeholder(self) -> None:
        env = self.bridge.env({"PATH": "/bin"})
        self.assertEqual(env["SUDO_ASKPASS"], self.bridge.helper)
        #  sudo 没有 tty 时只在 DISPLAY 非空才走 askpass；用户自己设了就不动
        self.assertTrue(env["DISPLAY"])
        self.assertEqual(self.bridge.env({"DISPLAY": ":1"})["DISPLAY"], ":1")

    def test_private_directory_and_cleanup(self) -> None:
        helper = Path(self.bridge.helper)
        self.assertEqual(helper.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(helper.stat().st_mode & 0o777, 0o700)
        self.bridge.close()
        self.assertFalse(helper.parent.exists())
        #  关了之后 service 是空操作，不炸
        self.assertEqual(self.bridge.service(lambda _t: "x"), 0.0)


@unittest.skipUnless(POSIX, "askpass 只在 posix 上有（Windows 没有 sudo）")
class TestCache(unittest.TestCase):
    """记住密码：只答给 sudo 亲自起的 helper，空闲到点就丢，被拒就重问。

    真 sudo 不进测试：要"这次请求来自 sudo"就把 `sudo_requester` 换成替身；
    不换的用例里 helper 是测试自己起的——正好是"不是 sudo"的那种连接。
    """

    def setUp(self) -> None:
        bridge = askpass.AskpassBridge.create()
        self.assertIsNotNone(bridge, "本机建不起 unix socket 通道")
        self.bridge = bridge
        self.bridge.cache_seconds = 900.0
        self.addCleanup(self.bridge.close)
        self.asked: list[str] = []
        self.answer: str | None = "hunter2"

    def _prompt(self, text: str) -> str | None:
        self.asked.append(text)
        return self.answer

    def _sudo_asks(self, sudo_pid: int | None = None) -> bytes:
        """扮演一次 sudo 起 helper；sudo_pid 给了就让通道认它是 sudo 亲自起的。"""
        from unittest import mock

        proc = subprocess.Popen(
            [self.bridge.helper, "Password:"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        if sudo_pid is None:
            _drive(self.bridge, proc, self._prompt)
        else:
            with mock.patch.object(askpass, "sudo_requester", return_value=sudo_pid):
                _drive(self.bridge, proc, self._prompt)
        out, _err = proc.communicate(timeout=5)
        return out

    def test_second_sudo_is_answered_without_asking(self) -> None:
        self.assertEqual(self._sudo_asks(sudo_pid=101), b"hunter2\n")
        self.assertEqual(self._sudo_asks(sudo_pid=102), b"hunter2\n")
        self.assertEqual(self._sudo_asks(sudo_pid=103), b"hunter2\n")
        self.assertEqual(len(self.asked), 1, "记住之后不该再问")

    def test_request_not_from_sudo_never_gets_the_remembered_password(self) -> None:
        """记着密码时，不是 sudo 起的连接（沙箱里的命令直接跑 helper）只换来一个密码框。"""
        self._sudo_asks(sudo_pid=101)
        self.assertTrue(self.bridge.remembering)
        self.answer = None  # 用户看到来历不明的密码框，取消
        self.assertEqual(self._sudo_asks(), b"")
        self.assertEqual(len(self.asked), 2)
        self.assertTrue(self.bridge.remembering, "别人来问不该把记着的冲掉")

    def test_answer_to_a_request_not_from_sudo_is_not_remembered(self) -> None:
        self.assertEqual(self._sudo_asks(), b"hunter2\n")
        self.assertFalse(self.bridge.remembering)
        self.assertEqual(self._sudo_asks(), b"hunter2\n")
        self.assertEqual(len(self.asked), 2)

    def test_same_sudo_asking_again_means_rejected_so_ask_afresh(self) -> None:
        """sudo 密码错了会在同一个进程里再要一次：记着的那份作废，重新问人。"""
        self.answer = "typo"
        self._sudo_asks(sudo_pid=101)
        self.answer = "hunter2"
        self.assertEqual(self._sudo_asks(sudo_pid=101), b"hunter2\n")
        self.assertEqual(len(self.asked), 2)
        #  改对之后的这份照常记住
        self.assertEqual(self._sudo_asks(sudo_pid=102), b"hunter2\n")
        self.assertEqual(len(self.asked), 2)

    def test_remembered_password_rejected_later_is_dropped(self) -> None:
        """记着的密码后来不对了（用户改过密码）：答出去被拒，同一个 sudo 再来就重问。"""
        self._sudo_asks(sudo_pid=101)
        self._sudo_asks(sudo_pid=102)  # 用缓存答的
        self.answer = "new-password"
        self.assertEqual(self._sudo_asks(sudo_pid=102), b"new-password\n")
        self.assertEqual(len(self.asked), 2)

    def test_idle_expiry_and_renewal_on_use(self) -> None:
        self._sudo_asks(sudo_pid=101)
        #  空闲 14 分钟后用一次：续期
        self.bridge._used_at -= 840
        self._sudo_asks(sudo_pid=102)
        self.assertEqual(len(self.asked), 1)
        self.assertLess(time.monotonic() - self.bridge._used_at, 60, "用一次该续一次")
        #  再空闲满 15 分钟：到点就丢，不等下一次 sudo
        self.bridge._used_at -= 900
        self.bridge.expire()
        self.assertFalse(self.bridge.remembering)
        self._sudo_asks(sudo_pid=103)
        self.assertEqual(len(self.asked), 2)

    def test_expired_password_is_not_served_even_without_expire_call(self) -> None:
        self._sudo_asks(sudo_pid=101)
        self.bridge._used_at -= 901
        self._sudo_asks(sudo_pid=102)
        self.assertEqual(len(self.asked), 2)

    def test_zero_means_ask_every_time(self) -> None:
        self.bridge.cache_seconds = 0.0
        self._sudo_asks(sudo_pid=101)
        self._sudo_asks(sudo_pid=102)
        self.assertEqual(len(self.asked), 2)
        self.assertFalse(self.bridge.remembering)

    def test_cancel_remembers_nothing(self) -> None:
        self.answer = None
        self.assertEqual(self._sudo_asks(sudo_pid=101), b"")
        self.assertFalse(self.bridge.remembering)

    def test_forget_wipes_in_place_and_close_forgets(self) -> None:
        self._sudo_asks(sudo_pid=101)
        held = self.bridge._secret
        self.assertEqual(bytes(held), b"hunter2")
        self.bridge.close()
        self.assertFalse(self.bridge.remembering)
        self.assertEqual(bytes(held), b"\x00" * 7, "丢的时候该就地抹零")

    def test_will_remember_tells_the_front_the_truth(self) -> None:
        seen: list[bool] = []
        self._prompt = lambda _text: seen.append(self.bridge.will_remember) or "p"  # type: ignore[method-assign]
        self._sudo_asks()
        self._sudo_asks(sudo_pid=101)
        self.assertEqual(seen, [False, True])
        self.assertFalse(self.bridge.will_remember)

    def test_process_lookup_reads_parent_and_name(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        self.addCleanup(proc.wait, 5)
        self.addCleanup(proc.kill)
        facts = askpass._process(proc.pid)
        self.assertIsNotNone(facts)
        self.assertEqual(facts.ppid, os.getpid())
        if os.geteuid():
            self.assertNotIn(0, facts.uids)
        self.assertIsNone(askpass._process(2**22 + 12345), "不存在的进程查不到")

    def test_real_check_rejects_a_helper_we_started_ourselves(self) -> None:
        """不换替身走真实判定：对端 pid 取得到，它的父进程是测试自己，不是 sudo。"""
        from unittest import mock

        peers: list[int | None] = []
        verdicts: list[int | None] = []
        real_peer, real_check = askpass._peer_pid, askpass.sudo_requester

        def spy_peer(conn):
            peers.append(real_peer(conn))
            return peers[-1]

        def spy_check(conn):
            verdicts.append(real_check(conn))
            return verdicts[-1]

        proc = subprocess.Popen(
            [self.bridge.helper, "Password:"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        with mock.patch.object(askpass, "_peer_pid", spy_peer), mock.patch.object(
            askpass, "sudo_requester", spy_check
        ):
            _drive(self.bridge, proc, self._prompt)
        proc.communicate(timeout=5)
        self.assertEqual(verdicts, [None])
        if sys.platform == "darwin" or sys.platform.startswith("linux"):
            self.assertEqual(peers, [proc.pid], "helper 经 /bin/sh exec 成解释器，pid 不变")

    def test_parent_must_be_named_sudo_and_hold_root(self) -> None:
        from unittest import mock

        def check(parent: askpass._Process) -> int | None:
            table = {50: askpass._Process(40, frozenset({501}), "python3"), 40: parent}
            with mock.patch.object(askpass, "_peer_pid", return_value=50), mock.patch.object(
                askpass, "_process", side_effect=table.get
            ):
                return askpass.sudo_requester(mock.Mock())

        self.assertEqual(check(askpass._Process(1, frozenset({0}), "sudo")), 40)
        self.assertEqual(check(askpass._Process(1, frozenset({501, 0}), "/usr/bin/sudo")), 40)
        #  沙箱里起不来 root 身份的 sudo、同名的普通程序、带 root 身份的别的程序：都不算
        self.assertIsNone(check(askpass._Process(1, frozenset({501}), "sudo")))
        self.assertIsNone(check(askpass._Process(1, frozenset({0}), "login")))
        self.assertIsNone(check(askpass._Process(1, frozenset({0}), "/tmp/notsudo")))


@unittest.skipUnless(POSIX, "askpass 只在 posix 上有（Windows 没有 sudo）")
class TestBashWiring(unittest.TestCase):
    """bash 工具只在"有人能问 + 开关开着 + 命令里有提权入口"时装通道。"""

    #  `true || sudo x`：sudo 永远不会真跑（短路），但命令扫描认得出提权入口；
    #  后半段直接起 helper，扮演 sudo 拿密码
    PRIVILEGED = 'true || sudo x; "${SUDO_ASKPASS:-false}" "Password:"; echo "display=${DISPLAY:-unset}"'
    PLAIN = 'echo "askpass=${SUDO_ASKPASS:-unset} display=${DISPLAY:-unset}"'

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(
            base_url="http://unused",
            model="unused",
            workspace=Path(self.tmp.name).resolve(),
            enable_plugins=False,
            #  通道只在沙箱外有意义（沙箱里 sudo 起不来）；测试断言的是接线，不是沙箱
            sandbox=False,
        )
        self.box = Toolbox(self.config)
        self.prompts: list[tuple[str, str]] = []

    def _prompt(self, text: str, command: str) -> str | None:
        self.prompts.append((text, command))
        return "hunter2"

    def _env_without_display(self) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        return env

    def test_privileged_command_gets_channel_and_prompt_reaches_front(self) -> None:
        from unittest import mock

        self.box.secret_prompt = self._prompt
        with mock.patch.dict(os.environ, self._env_without_display(), clear=True):
            out = self.box.run("bash", {"command": self.PRIVILEGED})
        self.assertIn("exit_status: 0", out)
        self.assertIn("hunter2", out, "helper 该把前端给的密码打出来（这里扮演 sudo 读它）")
        self.assertIn("display=xiaoyu-askpass", out)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.prompts[0][0], "Password:")
        self.assertEqual(self.prompts[0][1], self.PRIVILEGED)

    def test_plain_command_is_untouched(self) -> None:
        from unittest import mock

        self.box.secret_prompt = self._prompt
        with mock.patch.dict(os.environ, self._env_without_display(), clear=True):
            out = self.box.run("bash", {"command": self.PLAIN})
        self.assertIn("askpass=unset display=unset", out)
        self.assertEqual(self.prompts, [])

    def test_no_front_means_no_channel(self) -> None:
        """无人值守（-p / serve / ACP / 子 agent）：secret_prompt 为 None，sudo 照旧没有通道。"""
        from unittest import mock

        with mock.patch.dict(os.environ, self._env_without_display(), clear=True):
            out = self.box.run("bash", {"command": self.PRIVILEGED})
        #  "${SUDO_ASKPASS:-false}" 退化成 false：没有密码，DISPLAY 也没被动过
        self.assertNotIn("hunter2", out)
        self.assertIn("display=unset", out)
        self.assertIsNone(self.box._askpass_bridge)

    def test_switch_off(self) -> None:
        from unittest import mock

        self.config.enable_askpass = False
        self.box.secret_prompt = self._prompt
        with mock.patch.dict(os.environ, self._env_without_display(), clear=True):
            out = self.box.run("bash", {"command": self.PRIVILEGED})
        self.assertNotIn("hunter2", out)
        self.assertEqual(self.prompts, [])

    def test_background_task_has_no_channel(self) -> None:
        """后台任务没人在等：helper 连上来无人应答只会挂住，所以根本不装。"""
        from unittest import mock

        self.box.secret_prompt = self._prompt
        with mock.patch.dict(os.environ, self._env_without_display(), clear=True):
            out = self.box.run(
                "bash",
                {"command": 'true || sudo x; echo "askpass=${SUDO_ASKPASS:-unset}"', "run_in_background": True},
            )
            match = re.search(r"后台任务已启动：([\w-]+)", out)
            self.assertIsNotNone(match, out)
            result = self.box.run("task_output", {"task_ids": [match.group(1)], "timeout": 10})
        self.assertIn("askpass=unset", result)
        self.assertEqual(self.prompts, [])

    def test_remembered_across_bash_calls_and_front_is_told(self) -> None:
        """同一场会话里第二条 sudo 不再问；第一次问的时候把"会记多久"告诉用户。"""
        from unittest import mock

        notes: list[tuple[str, ...]] = []

        def prompt(text: str, command: str, *note: str) -> str | None:
            notes.append(note)
            return "hunter2"

        self.box.secret_prompt = prompt
        pids = iter(range(500, 600))
        with mock.patch.dict(os.environ, self._env_without_display(), clear=True), mock.patch.object(
            askpass, "sudo_requester", side_effect=lambda _conn: next(pids)
        ):
            first = self.box.run("bash", {"command": self.PRIVILEGED})
            second = self.box.run("bash", {"command": self.PRIVILEGED})
            self.assertIn("hunter2", first)
            self.assertIn("hunter2", second)
            self.assertEqual(len(notes), 1, "第二条不该再问")
            self.assertEqual(len(notes[0]), 1)
            self.assertIn("15 分钟", notes[0][0])
            #  空闲到点：下一条命令开跑前就丢（哪怕它不是 sudo）
            self.box._askpass_bridge._used_at -= 15 * 60
            self.box.run("bash", {"command": self.PLAIN})
            self.assertFalse(self.box._askpass_bridge.remembering)
            self.box.run("bash", {"command": self.PRIVILEGED})
            self.assertEqual(len(notes), 2)
            #  会话中途把通道关掉：记着的一并丢
            self.config.enable_askpass = False
            self.box.run("bash", {"command": self.PLAIN})
            self.assertFalse(self.box._askpass_bridge.remembering)

    def test_not_remembered_keeps_two_argument_prompt(self) -> None:
        """这次不会记住（请求不是 sudo 起的）：不说"会记住"，前端照旧只收两个参数。"""
        from unittest import mock

        self.box.secret_prompt = self._prompt
        with mock.patch.dict(os.environ, self._env_without_display(), clear=True):
            self.box.run("bash", {"command": self.PRIVILEGED})
            self.box.run("bash", {"command": self.PRIVILEGED})
        self.assertEqual(len(self.prompts), 2)

    def test_cache_minutes_env(self) -> None:
        from unittest import mock

        workspace = Path(self.tmp.name)
        self.assertEqual(Config.from_env(workspace).askpass_cache_minutes, 15.0)
        with mock.patch.dict(os.environ, {"XIAOYU_ASKPASS_CACHE_MINUTES": "5"}):
            self.assertEqual(Config.from_env(workspace).askpass_cache_minutes, 5.0)
        with mock.patch.dict(os.environ, {"XIAOYU_ASKPASS_CACHE_MINUTES": "0"}):
            self.assertEqual(Config.from_env(workspace).askpass_cache_minutes, 0.0)
        with mock.patch.dict(os.environ, {"XIAOYU_ASKPASS_CACHE_MINUTES": "-3"}):
            self.assertEqual(Config.from_env(workspace).askpass_cache_minutes, 15.0)

    def test_config_env_switch(self) -> None:
        from unittest import mock

        workspace = Path(self.tmp.name)
        with mock.patch.dict(os.environ, {"XIAOYU_ENABLE_ASKPASS": "0"}):
            self.assertFalse(Config.from_env(workspace).enable_askpass)
        with mock.patch.dict(os.environ, {"XIAOYU_ENABLE_ASKPASS": "1"}):
            self.assertTrue(Config.from_env(workspace).enable_askpass)


class TestWaitBoundedService(unittest.TestCase):
    @staticmethod
    def _reap(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)

    def test_service_time_is_not_charged_to_the_command(self) -> None:
        """问密码的那段时间加回 deadline：命令本身跑得完就不该被判超时。"""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.6)"])
        self.addCleanup(self._reap, proc)
        calls = 0

        def service() -> float:
            nonlocal calls
            calls += 1
            #  第一片就"问了 0.5 秒"（这里不真睡：返回值才是协议）
            return 0.5 if calls == 1 else 0.0

        #  0.4 秒的预算本来不够 0.6 秒的命令；加回 0.5 秒后够了
        self.assertTrue(_wait_bounded(proc, [], time.monotonic() + 0.4, None, service))
        self.assertGreaterEqual(calls, 1)

    def test_without_service_timeout_still_bites(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        self.addCleanup(self._reap, proc)
        self.assertFalse(_wait_bounded(proc, [], time.monotonic() + 0.3, None, lambda: 0.0))


if __name__ == "__main__":
    unittest.main()
