"""serve 响应模型与真实响应的对账。不打网络。

xiaoyu/serve_models.py 只用于生成 OpenAPI schema，运行期不校验返回值，所以
模型与代码之间没有任何东西自动对齐——这里补上：
① 每个操作要么挂了模型、要么登记在「待补」名单里，新端点不许悄悄溜过去；
② 真 app 跑一遍核心流程，每个响应按模型校验，出现模型没声明的字段即失败。
"""

from __future__ import annotations

import dataclasses
import unittest
from typing import Any

from tests.test_serve import HAS_FASTAPI, ServeCase

#  挂了响应模型的操作 → 成功状态码与模型名
TYPED: dict[str, tuple[str, str]] = {
    "health": ("200", "HealthResponse"),
    "diagnostics": ("200", "DiagnosticsResponse"),
    "list_models": ("200", "ModelList"),
    "create_agent": ("200", "Agent"),
    "list_agents": ("200", "AgentList"),
    "get_agent": ("200", "Agent"),
    "update_agent": ("200", "Agent"),
    "archive_agent": ("200", "Agent"),
    "create_session": ("200", "SessionInfo"),
    "list_sessions": ("200", "SessionList"),
    "get_session": ("200", "SessionInfo"),
    "close_session": ("200", "SessionClosed"),
    "prompt": ("200", "PromptResponse"),
    "prompt_async": ("202", "PromptAccepted"),
    "get_status": ("200", "SessionStatus"),
    "get_events": ("200", "EventPage"),
    "list_permissions": ("200", "PermissionsView"),
    "respond_permission": ("200", "PermissionDecision"),
    "set_budget": ("200", "SessionStatus"),
    "abort": ("200", "AbortResponse"),
    "steer": ("200", "SteerResponse"),
    "list_questions": ("200", "QuestionList"),
    "get_question": ("200", "QuestionEnvelope"),
    "answer_question": ("200", "QuestionEnvelope"),
}

#  没有 JSON 响应体的操作：SSE 流、204
NO_BODY = {"stream_events", "cancel_question", "revoke_session_grant"}

#  还没补模型的操作（桌面端用的目录、历史、成果、织造、竞织、宸枢）。
#  补一个就从这里挪到 TYPED；新增端点必须进三张表之一，否则下面的用例失败。
BACKLOG = {
    "list_catalog_sessions", "get_catalog_history", "get_session_history", "get_session_runs",
    "inspect_session_artifact", "locate_session_artifact",
    "get_session_contests", "start_contest", "get_contest_capabilities", "preview_contest",
    "select_contest_candidate",
    "get_session_fleets", "message_fleet_member", "stop_fleet_member", "get_fleet_operation",
    "get_fleet_mission_changes", "get_fleet_command_capabilities", "preview_fleet_command",
    "start_fleet_command",
    "get_weave_capabilities", "preview_weave", "start_weave", "get_session_weaves",
    "message_weave_item", "stop_weave_item", "get_weave_operation",
}


def undeclared(value: Any, where: str = "") -> list[str]:
    """递归找出模型实例里没声明的字段（pydantic 把它们收在 model_extra）。"""
    from pydantic import BaseModel, RootModel

    found: list[str] = []
    if isinstance(value, RootModel):
        return undeclared(value.root, where)
    if isinstance(value, BaseModel):
        #  超长字符串被截断时多出的 <字段>_truncated / <字段>_chars 是约定好的兄弟字段
        found += [f"{where}.{key}" for key in (value.model_extra or {})
                  if not key.endswith(("_truncated", "_chars"))]
        for name in type(value).model_fields:
            found += undeclared(getattr(value, name), f"{where}.{name}")
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for item in dataclasses.fields(value):
            found += undeclared(getattr(value, item.name), f"{where}.{item.name}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found += undeclared(item, f"{where}[{index}]")
    return found


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class SchemaCoverageTest(ServeCase):
    def setUp(self) -> None:
        super().setUp()
        self.spec = self.start("text: 无所谓\n").get("/openapi.json").json()
        self.operations = {
            operation["operationId"]: operation
            for path in self.spec["paths"].values()
            for operation in path.values()
        }

    def test_every_operation_is_classified(self):
        known = set(TYPED) | NO_BODY | BACKLOG
        self.assertEqual(set(self.operations) - known, set(), "新端点没有登记：挂上响应模型，或写进 BACKLOG")
        self.assertEqual(known - set(self.operations), set(), "名单里有已不存在的操作")
        self.assertEqual(len(known), len(TYPED) + len(NO_BODY) + len(BACKLOG), "同一个操作登记了两次")

    def test_typed_operations_reference_their_model(self):
        for name, (status, model) in TYPED.items():
            with self.subTest(operation=name):
                body = self.operations[name]["responses"][status]["content"]["application/json"]["schema"]
                #  纯引用：没有与 $ref 并排的兄弟键
                self.assertEqual(body, {"$ref": f"#/components/schemas/{model}"})
                self.assertIn(model, self.spec["components"]["schemas"])

    def test_answer_question_documents_both_outcomes(self):
        responses = self.operations["answer_question"]["responses"]
        for status in ("200", "202"):
            self.assertEqual(
                responses[status]["content"]["application/json"]["schema"],
                {"$ref": "#/components/schemas/QuestionEnvelope"},
            )

    def test_typed_operations_document_the_error_shape(self):
        for name in TYPED:
            if name == "health":  # 探针不设 token 门，也没有会被拒绝的输入
                continue
            with self.subTest(operation=name):
                body = self.operations[name]["responses"]["4XX"]["content"]["application/json"]["schema"]
                self.assertEqual(body, {"$ref": "#/components/schemas/ErrorResponse"})

    def test_backlog_is_really_untyped(self):
        """BACKLOG 里的操作一旦挂了模型就该挪走，名单不许虚报。"""
        for name in BACKLOG:
            with self.subTest(operation=name):
                responses = self.operations[name]["responses"]
                text = str({code: body for code, body in responses.items() if code != "422"})
                self.assertNotIn("$ref", text)

    def test_print_openapi_carries_the_same_models(self):
        import contextlib
        import io
        import json

        from xiaoyu.serve import ServeConfig, print_openapi

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            print_openapi(ServeConfig(root=self.root))
        printed = json.loads(buffer.getvalue())
        self.assertEqual(
            printed["paths"]["/session/{session_id}/status"]["get"]["responses"]["200"]["content"]
            ["application/json"]["schema"],
            {"$ref": "#/components/schemas/SessionStatus"},
        )


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class EventKindCoverageTest(unittest.TestCase):
    """代码里发得出来的事件 kind，与有模型的 kind 必须完全一致。"""

    def emitted_kinds(self) -> set[str]:
        import re
        import typing
        from pathlib import Path

        import xiaoyu.embedding  # noqa: F401 - 让 RunCompleted 登记进 UIEvent 的子类表
        from xiaoyu.events import UIEvent
        from xiaoyu.questions import QuestionEvent

        def subclasses(cls: type) -> set[type]:
            return {sub for direct in cls.__subclasses__() for sub in (direct, *subclasses(direct))}

        #  只算内核自己的事件：测试里临时定义的子类不算
        kinds = {cls.kind for cls in subclasses(UIEvent) if cls.__module__.startswith("xiaoyu.") and cls.kind}
        #  serve 各模块里 publish("…") 的字面量
        package = Path(xiaoyu.embedding.__file__).parent
        for source in package.glob("serve*.py"):
            text = source.read_text(encoding="utf-8", errors="replace")
            kinds.update(re.findall(r'\.publish\(\s*"([a-z_.]+)"', text))
        #  持久化问答的事件 kind 以变量形式传给 publish，从类型注解里取
        kinds.update(typing.get_args(typing.get_type_hints(QuestionEvent)["kind"]))
        return kinds

    def test_every_emitted_kind_has_a_model_and_no_model_is_stale(self):
        from xiaoyu import serve_models

        self.assertEqual(self.emitted_kinds(), set(serve_models.event_kinds()))

    def test_kernel_event_models_follow_their_dataclasses(self):
        """内核事件的模型是从 dataclass 生成的：字段集合必须逐一对上。"""
        import dataclasses as dc

        from xiaoyu import events, serve_models

        correlation = {"session_id", "run_id", "request_id", "tool_call_id", "task_id"}
        for model in serve_models.KERNEL_EVENTS:
            source = getattr(events, model.__name__.removesuffix("Event"))
            expected = {item.name for item in dc.fields(source)} - correlation | {"seq", "time", "kind"}
            with self.subTest(event=source.kind):
                self.assertLessEqual(expected, set(model.model_fields))

    def test_unknown_kind_is_rejected_by_the_union(self):
        from pydantic import ValidationError

        from xiaoyu import serve_models

        with self.assertRaises(ValidationError):
            serve_models.Event.model_validate({"seq": 1, "time": 0.0, "kind": "not.a.kind"})

    def test_event_union_is_published_in_the_schema(self):
        from xiaoyu import serve_models

        schema = serve_models.EventPage.model_json_schema()
        mapping = schema["$defs"]["Event"]["discriminator"]["mapping"]
        self.assertEqual(set(mapping), set(serve_models.event_kinds()))


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class PayloadContractTest(ServeCase):
    """真实响应逐个按模型校验。"""

    def check(self, model_name: str, response, status: int = 200) -> dict[str, Any]:
        from xiaoyu import serve_models

        self.assertEqual(response.status_code, status, response.text)
        body = response.json()
        instance = getattr(serve_models, model_name).model_validate(body)
        self.assertEqual(undeclared(instance, model_name), [], "响应里有模型没声明的字段")
        return body

    def test_core_flow_matches_the_models(self):
        client = self.start(
            'tool_call: {"name": "write_file", "arguments": {"path": "a.txt", "content": "x"}}\n'
            "---\ntext: done\n",
            persist=True,
        )
        self.check("HealthResponse", client.get("/health"))
        self.check("DiagnosticsResponse", client.get("/diagnostics"))
        self.check("ModelList", client.get("/models"))

        agent = self.check("Agent", client.post(
            "/agent", json={"name": "审查员", "config": {"mode": "default", "budget": {"tokens": 900000}}}
        ))
        agent_id = agent["agent_id"]
        self.check("AgentList", client.get("/agent"))
        self.check("Agent", client.post(f"/agent/{agent_id}", json={"config": {"effort": "low"}}))
        with_versions = self.check("Agent", client.get(f"/agent/{agent_id}", params={"versions": True}))
        self.assertEqual(len(with_versions["versions"]), 2)

        session = self.check("SessionInfo", client.post("/session", json={"agent": agent_id}))
        session_id = session["session_id"]
        self.check("SessionList", client.get("/session"))
        self.check("SessionInfo", client.get(f"/session/{session_id}"))

        self.check("PromptAccepted", client.post(
            f"/session/{session_id}/prompt_async", json={"text": "写个文件"},
            headers={"Idempotency-Key": "k1"},
        ), 202)
        self._wait_for(session_id, "waiting_for_approval")
        waiting = self.check("SessionStatus", client.get(f"/session/{session_id}/status"))
        self.assertEqual(len(waiting["pending_approvals"]), 1)
        self.assertIsNotNone(waiting["in_flight"])
        pending = self.check("PermissionsView", client.get(f"/session/{session_id}/permissions"))
        self.check("SteerResponse", client.post(f"/session/{session_id}/steer", json={"text": "快一点"}))
        decision = self.check("PermissionDecision", client.post(
            f"/session/{session_id}/permissions",
            json={"request_id": pending["pending"][0]["request_id"], "decision": "allow_session"},
        ))
        self.assertTrue(decision["granted"])

        self._wait_for(session_id, "finished")
        finished = self.check("SessionStatus", client.get(f"/session/{session_id}/status"))
        self.assertEqual(finished["last_result"]["artifacts"][0]["path"], "a.txt")
        self.check("PermissionsView", client.get(f"/session/{session_id}/permissions"))
        duplicate = self.check("PromptAccepted", client.post(
            f"/session/{session_id}/prompt_async", json={"text": "写个文件"},
            headers={"Idempotency-Key": "k1"},
        ), 202)
        self.assertTrue(duplicate["duplicate"])

        page = self.check("EventPage", client.get(
            f"/session/{session_id}/events", params={"from": 1, "limit": 2000}
        ))
        self.assertEqual(page["events"][-1]["kind"], "run.completed")

        self.check("SessionStatus", client.post(
            f"/session/{session_id}/budget", json={"budget": {"tokens": 5000000}}
        ))
        self.check("AbortResponse", client.post(f"/session/{session_id}/abort", json={}))
        late = self.check("AbortResponse", client.post(f"/session/{session_id}/abort", json={"turn": 99}))
        self.assertFalse(late["aborted"])

        self.check("ErrorResponse", client.get("/session/nope/status"), 404)
        self.check("SessionClosed", client.delete(f"/session/{session_id}"))
        self.check("Agent", client.delete(f"/agent/{agent_id}"))

    def test_sync_prompt_success_and_failure_match_the_model(self):
        #  脚本只够一轮：第二轮模型调用失败，result 里只有 error
        client = self.start("text: 干完了\n")
        session_id = self.new_session()
        done = self.check("PromptResponse", client.post(f"/session/{session_id}/prompt", json={"text": "干活"}))
        self.assertEqual(done["result"]["text"], "干完了")
        failed = self.check("PromptResponse", client.post(f"/session/{session_id}/prompt", json={"text": "再来"}))
        self.assertTrue(failed["result"]["error"])
        self.check("SessionStatus", client.get(f"/session/{session_id}/status"))
        page = self.check("EventPage", client.get(f"/session/{session_id}/events", params={"limit": 2000}))
        self.assertIn("run.failed", [item["kind"] for item in page["events"]])

    def test_questions_flow_matches_the_models(self):
        client = self.start(
            'tool_call: {"name":"ask_user","arguments":{"questions":'
            '[{"question":"Which color?","options":["Blue","Green"]}]}}\n'
            "---\ntext: Waiting for your answer.\n---\ntext: Answer received.\n",
            persist=True,
        )
        session = self.check("SessionInfo", client.post("/session", json={"questions": {}}))
        session_id = session["session_id"]
        self.assertIsNotNone(session["questions"])
        self.check("PromptResponse", client.post(f"/session/{session_id}/prompt", json={"text": "Ask"}))
        listed = self.check("QuestionList", client.get(f"/session/{session_id}/questions"))
        question = listed["questions"][0]
        path = f"/session/{session_id}/questions/{question['question_id']}"
        self.check("QuestionEnvelope", client.get(path))
        body = {"answers": [{"item_id": question["items"][0]["item_id"], "selected": ["Blue"]}],
                "idempotency_key": "answer"}
        queued = self.check("QuestionEnvelope", client.post(f"{path}/answers", json=body), 202)
        self.assertEqual(queued["question"]["state"], "queued")
        client.post(f"/session/{session_id}/prompt", json={"text": "Continue"})
        answered = self.check("QuestionEnvelope", client.post(f"{path}/answers", json=body))
        self.assertEqual(answered["question"]["state"], "answered")
        page = self.check("EventPage", client.get(f"/session/{session_id}/events", params={"limit": 2000}))
        kinds = {item["kind"] for item in page["events"]}
        self.assertLessEqual({"question.pending", "question.reply_queued", "question.answered"}, kinds)
        self.check("ErrorResponse", client.get(f"/session/{session_id}/questions/nope"), 404)

    def test_anonymous_health_matches_the_model(self):
        self.token = "s3cret"
        client = self.start("text: 无所谓\n")
        body = self.check("HealthResponse", client.get("/health"))
        self.assertEqual(set(body), {"ok", "version"})

    def test_structured_error_detail_matches_the_model(self):
        from xiaoyu import serve_models

        serve_models.ErrorResponse.model_validate(
            {"detail": {"code": "submission_recorded", "turn": 1, "message": "…"}}
        )


if __name__ == "__main__":
    unittest.main()
