"""本轮执行记录的有界副本：缺失不是成功，裁剪要留痕，收尾声明不改写证据。"""
from __future__ import annotations

import json
import unittest

from xiaoyu.events import ToolCompleted, ToolRunning
from xiaoyu.stop_snapshot import StopSnapshot, TOOL_LIMIT, UPDATE_LIMIT


def call(ident="c1", arguments="{}"):
    return {"id": ident, "function": {"name": "read_file", "arguments": arguments}}


class SnapshotUnitTest(unittest.TestCase):
    def test_missing_result_is_explicit_despite_success_claim(self):
        capture = StopSnapshot("生成文件并验证", 3)
        capture.requested([call()])
        data = capture.payload("所有文件已经生成且验证成功", "")
        self.assertEqual(data["coverage"]["missing_result_sequences"], [1])
        self.assertIsNone(data["tool_calls"][0]["ok"])
        self.assertIsNone(data["tool_calls"][0]["result"])
        self.assertIsNone(data["goal"])
        self.assertIn("artifact_verification", data["coverage"]["not_included"])

    def test_bounded_batch_does_not_assign_omitted_results_to_retained_calls(self):
        capture = StopSnapshot("HEAD" + "x" * 20000 + "TAIL", 1)
        capture.requested([call("reused") for _ in range(TOOL_LIMIT + 5)])
        for i in range(TOOL_LIMIT + 5):
            capture.begin()
            capture.observe(ToolCompleted("read_file", str(i), True, 0))
            capture.finish({"content": str(i)})
        for i in range(UPDATE_LIMIT + 3):
            capture.steer(str(i))
        data = capture.payload("done", "")
        self.assertEqual(data["coverage"]["tool_calls_omitted"], 5)
        self.assertEqual(data["coverage"]["user_updates_omitted"], 3)
        self.assertEqual(data["coverage"]["missing_result_sequences"], [])
        self.assertEqual(data["tool_calls"][0]["result"]["text"], "5")
        self.assertTrue(data["request"]["truncated"])
        self.assertTrue(data["request"]["text"].startswith("HEAD"))
        self.assertTrue(data["request"]["text"].endswith("TAIL"))

    def test_runtime_args_clipped_results_and_payload_are_independent_copies(self):
        capture = StopSnapshot("work", 1)
        capture.requested([call(arguments='{"path":"old"}')])
        capture.begin()
        args = {"path": "approved"}
        capture.observe(ToolRunning("read_file", args))
        args["path"] = "later mutation"
        capture.observe(ToolCompleted("read_file", "FIRST" + "x" * 20000 + "LAST", True, 0))
        capture.finish({"content": "untrusted feedback"})
        data = capture.payload("done", "verify")
        row = data["tool_calls"][0]
        self.assertEqual(json.loads(row["arguments"]["text"]), {"path": "approved"})
        self.assertEqual(row["arguments_source"], "runtime")
        self.assertTrue(row["result"]["truncated"])
        self.assertEqual(row["result"]["original_chars"], 20009)
        self.assertTrue(row["result"]["text"].endswith("LAST"))
        row["ok"] = False
        self.assertTrue(capture.payload("done", "")["tool_calls"][0]["ok"])

    def test_nontext_is_omitted_and_exception_is_not_a_success(self):
        capture = StopSnapshot([{"type": "text", "text": "check"},
                                {"type": "image_url", "image_url": {"url": "private-image"}}], 1)
        capture.requested([call()])
        capture.begin()
        capture.observe(ToolCompleted("read_file", "interrupted", False, 0))
        capture.interrupted()
        data = capture.payload("done", "")
        self.assertTrue(data["coverage"]["nontext_input_omitted"])
        self.assertNotIn("private-image", json.dumps(data))
        self.assertEqual(data["tool_calls"][0]["execution"], "interrupted")
        self.assertIsNone(data["tool_calls"][0]["ok"])



if __name__ == "__main__":
    unittest.main()
