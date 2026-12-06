"""一次性模式开跑之前就失败：要了 JSON 的调用方也得拿到一个能解析的对象。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from xiaoyu.cli import fail_before_run

ROOT = Path(__file__).resolve().parent.parent


class FailBeforeRunTest(unittest.TestCase):
    def call(self, output_format: str, **kwargs) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fail_before_run("没配 provider", output_format, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def test_text_mode_only_speaks_on_stderr(self) -> None:
        code, out, err = self.call("text")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("没配 provider", err)

    def test_json_mode_gets_the_same_closing_object_shape(self) -> None:
        code, out, err = self.call("json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out), {"result": "", "error": "没配 provider"})
        self.assertIn("没配 provider", err)

    def test_stream_json_closes_with_a_result_event(self) -> None:
        _, out, _ = self.call("stream-json", code=1)
        self.assertEqual(json.loads(out)["kind"], "result")


class CleanEnvironmentTest(unittest.TestCase):
    def test_missing_provider_config_still_yields_json_on_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            env = {
                "PATH": os.environ.get("PATH", ""), "HOME": home, "USERPROFILE": home,
                "PYTHONPATH": str(ROOT), "XIAOYU_UPDATE_CHECK": "0",
            }
            for key in ("SYSTEMROOT", "TEMP", "TMP"):  # Windows 上缺了连解释器都起不来
                if key in os.environ:
                    env[key] = os.environ[key]
            done = subprocess.run(
                [sys.executable, "-P", "-m", "xiaoyu", "-p", "hi", "--output-format", "json"],
                cwd=home, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
            )
        self.assertNotEqual(done.returncode, 0)
        payload = json.loads(done.stdout.decode("utf-8", errors="replace"))
        self.assertEqual(payload["result"], "")
        self.assertTrue(payload["error"])


if __name__ == "__main__":
    unittest.main()
