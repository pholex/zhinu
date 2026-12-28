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


class OutsideWorkspaceReasonTest(AgentTestCase):
    """越界的路径要人点头时，确认框得说出为什么问。"""

    def ask(self, name: str, args: dict, mode: str) -> tuple[list, str]:
        self.config.auto_approve = False
        seen: list = []

        def approver(tool: str, tool_args: dict) -> bool:
            seen.append(agent.approval_context)
            return False

        script = [
            [chunk(tool_calls=[call_fragment(0, "c1", name, json.dumps(args))]), usage_chunk(10, 5)],
            [chunk("完"), usage_chunk(10, 1)],
        ]
        agent = self.build(script, approver=approver)
        agent.mode = mode
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            agent.send("干活")
        return seen, out.getvalue()

    def outside_edit(self) -> dict:
        import tempfile

        elsewhere = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, elsewhere, True)
        target = __import__("pathlib").Path(elsewhere) / "rc"
        target.write_text("alias a=b\n", encoding="utf-8")
        return {"path": str(target), "old_str": "alias a=b", "new_str": "alias a=c"}

    def test_auto_mode_says_the_path_left_the_workspace(self) -> None:
        from xiaoyu import modes

        (context,), printed = self.ask("str_replace", self.outside_edit(), modes.AUTO)
        self.assertEqual(context.notes, ("路径在工作区之外——自动档只对工作区内的改动免确认",))
        self.assertFalse(context.required)
        self.assertIn("路径在工作区之外", printed)

    def test_confirm_mode_names_the_path_without_the_auto_clause(self) -> None:
        from xiaoyu import modes

        (context,), _printed = self.ask("str_replace", self.outside_edit(), modes.DEFAULT)
        self.assertEqual(context.notes, ("路径在工作区之外",))

    def test_an_edit_inside_the_workspace_gets_no_such_note(self) -> None:
        from xiaoyu import modes

        args = {"path": "calc.py", "old_str": "x", "new_str": "y"}
        (context,), printed = self.ask("str_replace", args, modes.DEFAULT)
        self.assertEqual(context.notes, ())
        self.assertNotIn("工作区之外", printed)


class AutoApproveTraceTest(AgentTestCase):
    """全放行在会话文件里留痕，接回时据此提醒开关变了。"""

    def session(self, auto_approve: bool):
        from xiaoyu.session_log import ran_auto_approved

        self.config.auto_approve = auto_approve
        path = self.root / f"session-{auto_approve}.jsonl"
        log = SessionLog(path)
        self.addCleanup(log.release)
        agent = self.build([[chunk("好"), usage_chunk(10, 1)]], session_log=log)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("嗨")
        return path, ran_auto_approved(path)

    def test_a_yolo_session_is_recognised_before_any_tool_ran(self) -> None:
        path, ran = self.session(True)
        self.assertTrue(ran)
        self.assertEqual([r["event"] for r in _records(path) if r.get("event") == "auto_approve"], ["auto_approve"])

    def test_an_ordinary_session_is_not(self) -> None:
        _path, ran = self.session(False)
        self.assertFalse(ran)

    def test_older_files_are_recognised_by_an_approval_that_rode_on_it(self) -> None:
        from xiaoyu.session_log import ran_auto_approved

        path = self.root / "old.jsonl"
        path.write_text(
            json.dumps({"event": "approval", "tool": "str_replace", "via": "auto_approve"}) + "\n"
            + "坏行 auto_approve\n",
            encoding="utf-8",
        )
        self.assertTrue(ran_auto_approved(path))
        path.write_text(json.dumps({"role": "user", "content": "聊聊 auto_approve"}) + "\n", encoding="utf-8")
        self.assertFalse(ran_auto_approved(path))
        self.assertFalse(ran_auto_approved(self.root / "没有这个文件.jsonl"))

    def test_resume_mentions_the_dropped_switch_only_when_it_changed(self) -> None:
        from xiaoyu import cli

        path, _ran = self.session(True)
        self.config.auto_approve = False
        notice = cli.yolo_dropped_notice(path, self.config)
        self.assertIn("--yolo", notice)
        #  不带原会话的 id：接回后写的是新文件，要接的是上一行提示里的那一份
        self.assertNotIn(path.stem, notice)
        self.config.auto_approve = True
        self.assertEqual(cli.yolo_dropped_notice(path, self.config), "")
        plain, _ran = self.session(False)
        self.assertEqual(cli.yolo_dropped_notice(plain, self.config), "")
