"""正文收尾时内核代为把计划里进行中的最后一步标成完成。"""

import contextlib
import io
import json

from xiaoyu.events import PlanUpdated

from .test_agent_paths import AgentTestCase, call_fragment, chunk, usage_chunk


def _plan_call(call_id: str, *steps: tuple[str, str]) -> list:
    plan = [{"step": step, "status": status} for step, status in steps]
    return [
        chunk(tool_calls=[call_fragment(0, call_id, "update_plan", json.dumps({"plan": plan}))]),
        usage_chunk(10, 5),
    ]


def _bash_call(call_id: str, command: str) -> list:
    return [
        chunk(tool_calls=[call_fragment(0, call_id, "bash", json.dumps({"command": command}))]),
        usage_chunk(10, 5),
    ]


class PlanWrapupTest(AgentTestCase):
    def run_turn(self, script: list):
        agent = self.build(script)
        seen: list = []
        emit = agent.emit
        agent.emit = lambda event: (seen.append(event), emit(event))[1]
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("干活")
        return agent, [event for event in seen if isinstance(event, PlanUpdated)]

    def test_last_step_is_closed_when_the_turn_ends_with_text(self) -> None:
        agent, updates = self.run_turn([
            _plan_call("p1", ("读配置", "completed"), ("改端口映射", "in_progress")),
            [chunk("端口已改好。"), usage_chunk(10, 5)],
        ])
        self.assertEqual([item["status"] for item in agent.plan], ["completed", "completed"])
        self.assertTrue(updates[-1].closing)
        #  模型没有为了打最后一个勾再发一次请求
        self.assertEqual(len(self.client.completions.calls), 2)

    def test_pending_steps_are_left_alone(self) -> None:
        agent, updates = self.run_turn([
            _plan_call("p1", ("读配置", "in_progress"), ("改端口映射", "pending")),
            [chunk("先做到这里。"), usage_chunk(10, 5)],
        ])
        self.assertEqual([item["status"] for item in agent.plan], ["in_progress", "pending"])
        self.assertFalse(any(event.closing for event in updates))

    def test_verification_step_without_any_command_stays_open(self) -> None:
        agent, updates = self.run_turn([
            _plan_call("p1", ("改端口映射", "completed"), ("验证面板可访问", "in_progress")),
            [chunk("应该没问题了。"), usage_chunk(10, 5)],
        ])
        self.assertEqual(agent.plan[-1]["status"], "in_progress")
        self.assertFalse(any(event.closing for event in updates))

    def test_verification_step_backed_by_a_command_is_closed(self) -> None:
        agent, _ = self.run_turn([
            _plan_call("p1", ("改端口映射", "completed"), ("验证面板可访问", "in_progress")),
            _bash_call("b1", "echo ok"),
            [chunk("面板返回 200。"), usage_chunk(10, 5)],
        ])
        self.assertEqual(agent.plan[-1]["status"], "completed")

    def test_history_rebuild_agrees_with_the_live_plan(self) -> None:
        from xiaoyu.compaction import plan_from_history

        for script in (
            [_plan_call("p1", ("读配置", "completed"), ("改端口映射", "in_progress")),
             [chunk("端口已改好。"), usage_chunk(10, 5)]],
            [_plan_call("p1", ("改端口映射", "completed"), ("验证面板可访问", "in_progress")),
             [chunk("应该没问题了。"), usage_chunk(10, 5)]],
            [_plan_call("p1", ("改端口映射", "completed"), ("验证面板可访问", "in_progress")),
             _bash_call("b1", "echo ok"),
             [chunk("面板返回 200。"), usage_chunk(10, 5)]],
        ):
            agent, _ = self.run_turn(script)
            self.assertEqual(plan_from_history(agent.messages), agent.plan)
