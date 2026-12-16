"""读端先关掉的管道（`xiaoyu … | head -1`）：安静退出，不留回溯。"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ClosedStdoutTest(unittest.TestCase):
    def run_with_closed_stdout(self, *args: str) -> tuple[int, str]:
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        proc = subprocess.Popen(
            [sys.executable, "-P", "-m", "xiaoyu", *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        assert proc.stdout is not None and proc.stderr is not None
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", errors="replace")
        proc.stderr.close()
        return proc.wait(timeout=60), err

    @unittest.skipIf(os.name == "nt", "Windows 上关掉读端的表现不同")
    def test_help_and_version_exit_quietly(self) -> None:
        for args in (("--help",), ("--version",)):
            code, err = self.run_with_closed_stdout(*args)
            self.assertEqual(code, 141, (args, err))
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
