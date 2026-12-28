"""会话聚合只出计数：计划占比、并行批次、缓存未命中、回答长度、放行与护栏。"""

import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from xiaoyu.cli import sessions_command
from xiaoyu.session_analyze import analyze_session, render_analysis


def _call(call_id: str, name: str, arguments: str = "{}") -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": arguments}}


def _request(ts: str, prompt: int, cached: int | None, completion: int = 10, **extra) -> dict:
    record = {"ts": ts, "event": "request", "provider": "p", "model": "m", "attempt": 1,
              "outcome": "ok", "total_ms": 2000, "prompt_tokens": prompt, "completion_tokens": completion}
    if cached is not None:
        record["cached_tokens"] = cached
    return {**record, **extra}


class AnalyzeTest(TestCase):
    def write(self, records: list[dict]) -> Path:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "session.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
        return path

    def sample(self) -> Path:
        return self.write([
            {"ts": "2026-01-01T10:00:00", "event": "meta", "format": 2},
            {"ts": "2026-01-01T10:00:00", "role": "user", "content": "把密码 hunter2 写进配置"},
            _request("2026-01-01T10:00:05", 30000, 0),
            {"role": "assistant", "tool_calls": [_call("p1", "update_plan")]},
            {"role": "tool", "tool_call_id": "p1", "content": "已更新计划"},
            _request("2026-01-01T10:00:10", 30100, 30000),
            {"role": "assistant", "tool_calls": [
                _call("b1", "bash", '{"command": "cat /etc/secret"}'), _call("r1", "read_file")]},
            {"event": "approval", "tool_call_id": "b1", "tool": "bash", "via": "auto_mode"},
            {"role": "tool", "tool_call_id": "b1", "content": "exit_status: 1\nstderr:\nboom"},
            {"role": "tool", "tool_call_id": "r1", "content": "x" * 900},
            _request("2026-01-01T10:00:20", 31000, 30100, completion=400),
            {"role": "assistant", "content": "改好了。"},
            {"event": "phantom_edit_claim", "paths": ["a.py"], "nudged": False},
            #  空闲一小时后的下一轮：整段没命中
            {"ts": "2026-01-01T11:00:30", "role": "user", "content": "再看看"},
            _request("2026-01-01T11:00:40", 31500, 0, completion=60),
            {"ts": "2026-01-01T11:00:40", "role": "assistant", "content": "没问题。"},
            {"event": "phantom_edit_claim", "paths": ["b.py"], "nudged": True},
        ])

    def test_counts(self) -> None:
        report = analyze_session(self.sample())
        self.assertEqual((report["turns"], report["requests"]["total"]), (2, 4))
        self.assertEqual(report["plan"], {"updates": 1, "plan_only_requests": 1, "share_of_requests": 0.25})
        self.assertEqual(report["tools"]["parallel_messages"], 1)
        self.assertEqual(report["tools"]["failed_results"], 1)
        self.assertEqual(report["tools"]["largest_results"][0], {"tool": "read_file", "chars": 900})
        self.assertEqual(report["answers"]["count"], 2)
        self.assertEqual((report["answers"]["completion_tokens"], report["answers"]["max_tokens"]), (460, 400))
        self.assertEqual(report["approvals"], {"auto_mode": 1})
        self.assertEqual(report["claims"], {"nudged": 1, "recap_only": 1})
        self.assertEqual(report["context"]["last_prompt_tokens"], 31500)

    def test_cold_requests_carry_the_idle_gap(self) -> None:
        cold = analyze_session(self.sample())["cache"]["cold_requests"]
        self.assertEqual([item["request"] for item in cold], [1, 4])
        self.assertIsNone(cold[0]["idle_s"])
        #  10:00:20 结束 → 11:00:40 结束、耗时 2 秒：空闲 3618 秒
        self.assertEqual(cold[1]["idle_s"], 3618)

    def test_no_content_leaks_into_the_report(self) -> None:
        report = analyze_session(self.sample())
        dumped = json.dumps(report, ensure_ascii=False) + render_analysis(report)
        for secret in ("hunter2", "/etc/secret", "boom", "改好了", "a.py"):
            self.assertNotIn(secret, dumped.replace(str(report["path"]), ""))

    def test_old_logs_say_unrecorded_instead_of_guessing(self) -> None:
        path = self.write([
            {"role": "user", "content": "嗨"},
            _request("2026-01-01T10:00:05", 30000, None),
            {"role": "assistant", "content": "好"},
            {"event": "phantom_edit_claim", "paths": ["a.py"]},
        ])
        report = analyze_session(path)
        self.assertFalse(report["cache"]["recorded"])
        self.assertEqual(report["cache"]["cold_requests"], [])
        self.assertEqual(report["claims"], {"nudged": 1, "recap_only": 0})
        text = render_analysis(report)
        self.assertIn("逐请求命中未记录", text)
        self.assertIn("放行原因未记录", text)

    def test_an_endpoint_that_never_reports_cache_hits_has_no_cold_list(self) -> None:
        path = self.write([
            {"role": "user", "content": "嗨"},
            _request("2026-01-01T10:00:05", 30000, 0),
            {"role": "assistant", "content": "好"},
        ])
        report = analyze_session(path)
        self.assertTrue(report["cache"]["recorded"])
        self.assertEqual(report["cache"]["cold_requests"], [])
        self.assertIn("分不清", render_analysis(report))

    def test_cli_reads_a_path_and_emits_json(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = sessions_command(["analyze", str(self.sample()), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["requests"]["total"], 4)

    def test_broken_lines_are_counted_not_fatal(self) -> None:
        path = self.sample()
        with path.open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        self.assertEqual(analyze_session(path)["corrupt_lines"], 1)
