"""需要审批的调用被放行时，会话日志记下凭什么放行；请求事件带每次的缓存命中数。"""

import contextlib
import io
import json
import types

from xiaoyu.permissions import Permissions, parse_rule
from xiaoyu.session_log import SessionLog

from .test_agent_paths import AgentTestCase, call_fragment, chunk, usage_chunk


def _records(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class ApprovalLogTest(AgentTestCase):
    def run_call(self, name: str, args: dict, **kwargs) -> list[dict]:
        path = self.root / "session.jsonl"
        log = SessionLog(path)
        self.addCleanup(log.release)
        script = [
            [chunk(tool_calls=[call_fragment(0, "c1", name, json.dumps(args))]), usage_chunk(10, 5)],
            [chunk("完"), usage_chunk(10, 1)],
        ]
        agent = self.build(script, session_log=log, **kwargs)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("干活")
        return [record for record in _records(path) if record.get("event") == "approval"]

    def test_a_call_the_user_approved_is_logged_as_such(self) -> None:
        self.config.auto_approve = False
        (record,) = self.run_call("bash", {"command": "touch a.txt"}, approver=lambda name, args: True)
        self.assertEqual((record["tool"], record["via"], record["tool_call_id"]), ("bash", "user", "c1"))
        self.assertNotIn("command", record)

    def test_blanket_auto_approval_is_logged(self) -> None:
        (record,) = self.run_call("bash", {"command": "touch a.txt"})
        self.assertEqual(record["via"], "auto_approve")

    def test_an_allow_rule_is_logged_as_rule(self) -> None:
        self.config.auto_approve = False
        asked: list = []
        (record,) = self.run_call(
            "bash", {"command": "touch a.txt"},
            approver=lambda name, args: asked.append(name) or False,
            permissions=Permissions(self.root, [parse_rule("allow bash(touch *)")]),
        )
        self.assertEqual(asked, [])
        self.assertEqual(record["via"], "rule")

    def test_a_refused_call_leaves_no_approval_record(self) -> None:
        self.config.auto_approve = False
        self.assertEqual(self.run_call("bash", {"command": "touch a.txt"}, approver=lambda name, args: False), [])

    def test_tools_that_never_ask_are_not_logged(self) -> None:
        self.assertEqual(self.run_call("read_file", {"path": "calc.py"}), [])


class RequestCacheFieldTest(AgentTestCase):
    def test_each_request_records_its_own_cache_hit(self) -> None:
        path = self.root / "session.jsonl"
        log = SessionLog(path)
        self.addCleanup(log.release)
        usage = types.SimpleNamespace(
            prompt_tokens=1000, completion_tokens=5,
            prompt_tokens_details=types.SimpleNamespace(cached_tokens=800),
        )
        agent = self.build([[chunk("好"), types.SimpleNamespace(choices=[], usage=usage)]], session_log=log)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("嗨")
        (request,) = [record for record in _records(path) if record.get("event") == "request"]
        self.assertEqual((request["prompt_tokens"], request["cached_tokens"]), (1000, 800))
