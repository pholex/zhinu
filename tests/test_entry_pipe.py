"""读端先关掉的管道（`xiaoyu … | head -1`）：安静退出，不留回溯。"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ClosedStdoutTest(unittest.TestCase):
    def run_with_closed_stdout(self, *args: str, unbuffered: bool = False) -> tuple[int, str]:
        #  缓冲与否决定写失败在哪一步冒出来，不能跟着外面的环境走（CI 设了无缓冲）
        env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
        env["PYTHONPATH"] = str(ROOT)
        if unbuffered:
            env["PYTHONUNBUFFERED"] = "1"
        #  读端在子进程启动之前就关掉：启动后再关是在和子进程赛跑，这边慢一拍
        #  （CI 机器忙的时候）它就已经把内容写进管道缓冲、照常以 0 退出了
        reader, writer = os.pipe()
        os.close(reader)
        try:
            proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "xiaoyu", *args],
                stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.PIPE, env=env,
            )
        finally:
            os.close(writer)
        assert proc.stderr is not None
        err = proc.stderr.read().decode("utf-8", errors="replace")
        proc.stderr.close()
        return proc.wait(timeout=60), err

    @unittest.skipIf(os.name == "nt", "Windows 上关掉读端的表现不同")
    def test_help_and_version_exit_quietly(self) -> None:
        #  --version 很短，必然留在缓冲里、由入口收尾时冲出去，退出码确定是 141。
        #  --help 比 3.12 的输出缓冲（8192 字节）长：写到一半就冲、失败被 argparse
        #  自己咽掉，于是以 0 退出；缓冲更大的版本上才是 141。两种都算安静退出
        for args, codes in ((("--help",), (0, 141)), (("--version",), (141,))):
            code, err = self.run_with_closed_stdout(*args)
            self.assertIn(code, codes, (args, err))
            self.assertNotIn("BrokenPipeError", err, args)
            self.assertNotIn("Traceback", err, args)

    @unittest.skipIf(os.name == "nt", "Windows 上关掉读端的表现不同")
    def test_unbuffered_output_also_exits_quietly(self) -> None:
        #  无缓冲时写失败当场发生在 argparse 里，被它自己咽掉，于是照常以 0 退出；
        #  哪种退出码都行，要守的是不留回溯
        for args in (("--help",), ("--version",)):
            code, err = self.run_with_closed_stdout(*args, unbuffered=True)
            self.assertIn(code, (0, 141), (args, err))
            self.assertNotIn("BrokenPipeError", err, args)
            self.assertNotIn("Traceback", err, args)

    def test_normal_exit_is_unchanged(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        done = subprocess.run([sys.executable, "-P", "-m", "xiaoyu", "--version"],
                              stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertTrue(done.stdout.startswith(b"xiaoyu "))

    def test_broken_pipe_elsewhere_is_not_swallowed(self) -> None:
        from unittest import mock

        from xiaoyu import __main__ as entry

        with mock.patch.object(entry, "_dispatch", side_effect=BrokenPipeError(32, "别处的管道")):
            with self.assertRaises(BrokenPipeError):
                entry.main([])


if __name__ == "__main__":
    unittest.main()
