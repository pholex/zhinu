"""一次性模式读 stdin：指令已在参数里时，不能卡死在一根没人写的线上。"""

from __future__ import annotations

import os
import socket
import threading
import time
import unittest
from unittest import mock

from xiaoyu import cli


class _Stdin:
    """最小的 sys.stdin 替身：只有文件描述符是真的。"""

    encoding = "utf-8"

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def isatty(self) -> bool:
        return False

    def read(self) -> str:
        chunks = []
        while data := os.read(self._fd, 65536):
            chunks.append(data)
        return b"".join(chunks).decode("utf-8")


@unittest.skipIf(os.name == "nt", "用 socketpair 造非管道的 stdin")
class StdinGraceTest(unittest.TestCase):
    def setUp(self):
        self.ours, self.theirs = socket.socketpair()
        self.addCleanup(self.ours.close)
        self.addCleanup(self.theirs.close)
        grace = mock.patch.object(cli, "_STDIN_GRACE", 0.2)
        grace.start()
        self.addCleanup(grace.stop)

    def read(self, have_prompt: bool) -> str:
        with mock.patch.object(cli.sys, "stdin", _Stdin(self.ours.fileno())):
            return cli.read_piped_stdin(have_prompt=have_prompt)

    def test_silent_non_pipe_stdin_is_given_up_on(self):
        started = time.monotonic()
        self.assertEqual(self.read(have_prompt=True), "")
        #  宽限到了就走，而不是一直等到对端关闭
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        #  放弃之后把对端关掉，卡着的读线程才收得了场
        self.theirs.close()

    def test_material_that_arrives_in_time_is_read_to_the_end(self):
        def feed():
            self.theirs.sendall("第一段".encode())
            time.sleep(0.4)  # 比宽限长：开了头就读到底
            self.theirs.sendall("第二段".encode())
            self.theirs.close()

        threading.Thread(target=feed, daemon=True).start()
        self.assertEqual(self.read(have_prompt=True), "第一段第二段")

    def test_without_a_prompt_stdin_is_the_instruction_and_is_awaited(self):
        def feed():
            time.sleep(0.4)
            self.theirs.sendall("迟到的指令".encode())
            self.theirs.close()

        threading.Thread(target=feed, daemon=True).start()
        self.assertEqual(self.read(have_prompt=False), "迟到的指令")

    def test_a_shell_pipe_is_awaited_however_slow_the_writer(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)

        def feed():
            time.sleep(0.4)
            os.write(writer, "上游慢慢出的材料".encode())
            os.close(writer)

        threading.Thread(target=feed, daemon=True).start()
        with mock.patch.object(cli.sys, "stdin", _Stdin(reader)):
            self.assertEqual(cli.read_piped_stdin(have_prompt=True), "上游慢慢出的材料")


if __name__ == "__main__":
    unittest.main()
