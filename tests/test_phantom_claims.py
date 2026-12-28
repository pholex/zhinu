"""产物对账护栏的三处收紧：祈使句不算宣称、回顾早先改动不追问、只读 bash 不算证据。

样本来自一场真实运维会话：安装教程和"改了哪里"的回顾各被追问了一次，都是误报。
"""

import contextlib
import io
import json

from xiaoyu.agent import PHANTOM_EDIT_NUDGE, claims_seen_in_history, phantom_claims

from .test_agent_paths import AgentTestCase, call_fragment, chunk, usage_chunk


def _bash(call_id: str, command: str) -> list:
    return [
        chunk(tool_calls=[call_fragment(0, call_id, "bash", json.dumps({"command": command}))]),
        usage_chunk(10, 5),
    ]


class ClaimWordingTest(AgentTestCase):
    def test_tutorial_imperatives_are_not_claims(self) -> None:
        for text in (
            "创建一个配置文件 `erp-sync.yaml`，内容如下。",
            "然后修改 docker-compose.yml 里的端口映射。",
            "第三步：新建 `~/.sling/env.yaml`。",
        ):
            self.assertEqual(phantom_claims(text), [], text)

    def test_completed_wording_is_still_a_claim(self) -> None:
        for text, path in (
            ("已创建 `foo.py`。", "foo.py"),
            ("我修改了 bar.md。", "bar.md"),
            ("写好 `notes/a.txt` 了。", "notes/a.txt"),
            ("刚更新 config.toml", "config.toml"),
            ("生成好 report.md", "report.md"),
        ):
            self.assertEqual(phantom_claims(text), [path], text)

    def test_negations_are_still_excluded(self) -> None:
        self.assertEqual(phantom_claims("这次没有修改了 calc.py 之外的文件。"), [])


class RecapTest(AgentTestCase):
    def _nudges(self, agent) -> list[dict]:
        return [m for m in agent.messages if m.get("role") == "user" and m.get("content") == PHANTOM_EDIT_NUDGE]

    def test_recap_of_an_earlier_turn_is_not_challenged(self) -> None:
        script = [
            _bash("b1", "cd sub && cp docker-compose.yaml docker-compose.yaml.bak"),
            [chunk("备份好了。"), usage_chunk(10, 5)],
            #  第二轮零工具，回顾时用的是绝对路径
            [chunk("修改了 `/opt/app/docker-compose.yaml`，给 sidekiq 加了挂载。"), usage_chunk(10, 5)],
        ]
        agent = self.build(script)
        (self.root / "sub").mkdir()
        (self.root / "sub" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("备份一下")
            agent.send("修改了哪里？")
        self.assertEqual(self._nudges(agent), [])
        self.assertEqual(len(self.client.completions.calls), 3)

    def test_a_file_never_touched_is_still_challenged(self) -> None:
        script = [
            _bash("b1", "cp calc.py calc.py.bak"),
            [chunk("备份好了。"), usage_chunk(10, 5)],
            [chunk("已创建 `other.py`。"), usage_chunk(10, 5)],
            [chunk("抱歉，还没有创建。"), usage_chunk(10, 5)],
        ]
        agent = self.build(script)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("备份一下")
            agent.send("再建个文件")
        self.assertEqual(len(self._nudges(agent)), 1)

    def test_reading_a_file_earlier_does_not_vouch_for_editing_it(self) -> None:
        messages = [
            {"role": "assistant", "tool_calls": [
                {"id": "r1", "function": {"name": "read_file", "arguments": '{"path": "calc.py"}'}}]},
            {"role": "tool", "tool_call_id": "r1", "content": "def add(a, b): ..."},
        ]
        self.assertFalse(claims_seen_in_history(["calc.py"], messages))

    def test_a_failed_call_does_not_vouch(self) -> None:
        messages = [
            {"role": "assistant", "tool_calls": [
                {"id": "w1", "function": {"name": "write_file", "arguments": '{"path": "a.py", "content": ""}'}}]},
            {"role": "tool", "tool_call_id": "w1", "content": "ERROR: 路径越界"},
        ]
        self.assertFalse(claims_seen_in_history(["a.py"], messages))


class ReadOnlyBashTest(AgentTestCase):
    def test_a_listing_command_is_not_evidence_of_an_edit(self) -> None:
        script = [
            _bash("b1", "ls -la"),
            [chunk("已创建 `foo.py`。"), usage_chunk(10, 5)],
            [chunk("抱歉，实际还没有创建。"), usage_chunk(10, 5)],
        ]
        agent = self.build(script)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("建个文件")
        nudges = [m for m in agent.messages if m.get("content") == PHANTOM_EDIT_NUDGE]
        self.assertEqual(len(nudges), 1)

    def test_a_writing_command_is_evidence(self) -> None:
        script = [
            _bash("b1", "echo 'x = 1' > foo.py"),
            [chunk("已创建 `foo.py`。"), usage_chunk(10, 5)],
        ]
        agent = self.build(script)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("建个文件")
        self.assertEqual([m for m in agent.messages if m.get("content") == PHANTOM_EDIT_NUDGE], [])
