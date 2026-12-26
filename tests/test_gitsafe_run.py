"""宿主侧 git 的统一执行入口：超时要连它起的子进程一起收掉。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu import gitsafe


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.addCleanup(self._folder.cleanup)
        self.folder = Path(self._folder.name)

    def test_returns_decoded_output_and_exit_code(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.folder)], check=True, capture_output=True)
        done = gitsafe.run(["rev-parse", "--is-inside-work-tree"], self.folder, timeout=20)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "true"))
        missing = gitsafe.run(["rev-parse", "--verify", "HEAD"], self.folder, timeout=20)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIsInstance(missing.stderr, str)

    @unittest.skipIf(os.name == "nt", "进程组语义只在 POSIX")
    def test_timeout_takes_down_what_git_started(self) -> None:
        #  用一个"起了孙进程又握着输出管道"的替身代替 git：只杀它自己的话，
        #  孙进程活着，管道也不会关
        marker = self.folder / "child.pid"
        script = f'sleep 60 & echo $! > "{marker}"; wait'
        with mock.patch.object(gitsafe, "prepare", return_value=(["/bin/sh", "-c", script], dict(os.environ))):
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                gitsafe.run(["status"], self.folder, timeout=1)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10)
        child = int(marker.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 5
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(_alive(child), "超时后孙进程还活着")

    def test_missing_program_still_raises_oserror(self) -> None:
        with mock.patch.object(gitsafe, "prepare",
                               return_value=([str(self.folder / "no-such-git"), "status"], dict(os.environ))):
            with self.assertRaises(OSError):
                gitsafe.run(["status"], self.folder, timeout=5)


if __name__ == "__main__":
    unittest.main()
