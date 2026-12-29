"""个人记忆：只进交互式终端会话，确认过才算，有界，不收凭据，读不出来要说。"""

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from xiaoyu import cli, personal_memory as pm
from xiaoyu.agents import AgentSpec, execute_delegation
from xiaoyu.cli_memory import memory_command
from xiaoyu.config import Config
from xiaoyu.memory import MemoryCandidate, MemoryScope, MemoryStore
from xiaoyu._state_db import StateError

from xiaoyu.agent import Usage
from xiaoyu.providers import Registry
from xiaoyu.render import PlainSink

from .test_agent_paths import AgentTestCase, FakeClient
from .test_chenshu import HAS_GIT, ChenshuCase
from .test_subagent_knobs import text_turn, tool_turn


class StoreCase(TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "memory.sqlite3"
        for patch in (mock.patch.object(pm, "default_path", return_value=self.path),
                      mock.patch.object(pm, "local_owner", return_value="me")):
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, text: str, *, kind: str = "preference", owner: str = "me", project: str = "",
            accept: bool = True, expires_at: float | None = None) -> None:
        store, scope = MemoryStore(self.path), MemoryScope(owner, project)
        record = store.propose(scope, MemoryCandidate(text[:200], text, kind, "s", "e", expires_at=expires_at))
        if accept:
            store.accept(scope, record.id, reviewer=owner)


class LoadTest(StoreCase):
    def test_reading_does_not_create_the_database(self) -> None:
        self.assertEqual(pm.load(), pm.Loaded())
        self.assertFalse(self.path.exists())

    def test_only_accepted_personal_entries(self) -> None:
        self.put("事实在后", kind="fact")
        self.put("偏好在前")
        self.put("还没确认", accept=False)
        self.put("别人的", owner="other")
        self.put("项目的", project="p")
        self.put("一次性经历", kind="episode")
        self.put("技能正文", kind="skill")
        loaded = pm.load()
        self.assertEqual(loaded.text, pm.LEAD + "- 偏好在前\n- 事实在后")
        self.assertEqual((loaded.count, loaded.skipped), (2, 0))
        #  子 agent 只拿规矩，不拿事实
        self.assertEqual(loaded.rules, pm.RULES_LEAD + "- 偏好在前")

    def test_project_entries_load_only_in_that_project(self) -> None:
        self.put("处处都守")
        self.put("只在这个仓库", project="/repo")
        self.put("别的仓库的", project="/other")
        loaded = pm.load(project="/repo")
        self.assertEqual(loaded.text, pm.LEAD + "- 处处都守\n- [本项目] 只在这个仓库")
        self.assertIn("只在这个仓库", loaded.rules)
        self.assertEqual(loaded.used, len("- 处处都守") + len("- [本项目] 只在这个仓库"))
        self.assertNotIn("仓库", pm.load().text)

    def test_project_is_the_repository_root(self) -> None:
        root = self.path.parent.resolve()
        (root / ".git").mkdir()
        (root / "pkg" / "sub").mkdir(parents=True)
        self.assertEqual(pm.project_key(root / "pkg" / "sub"), str(root))
        self.assertEqual(pm.project_key(None), "")

    def test_facts_alone_give_no_rules(self) -> None:
        self.put("只有事实", kind="fact")
        self.assertEqual(pm.load().rules, "")

    def test_expired_entries_are_left_out(self) -> None:
        self.put("会过期", expires_at=4_000_000_000)
        self.assertEqual(pm.load().count, 1)
        with mock.patch.object(pm.time, "time", return_value=4_000_000_001):
            self.assertEqual(pm.load().count, 0)

    def test_over_budget_entries_are_dropped_whole(self) -> None:
        self.put("甲" * (pm.BUDGET - 10))
        self.put("不要在周五发布，这条放不下了")
        loaded = pm.load()
        self.assertEqual((loaded.count, loaded.skipped), (1, 1))
        self.assertNotIn("周五", loaded.text)

    def test_line_breaks_cannot_fake_another_entry(self) -> None:
        self.put("第一行\n\n# 新的一节\n- 冒充的一条")
        self.assertEqual(pm.load().text.count("\n- "), 1)


class EditTest(StoreCase):
    def test_add_takes_effect_and_forget_removes(self) -> None:
        pm.add("  改完配置\n要验证 ", source="t")
        self.assertIn("- 改完配置 要验证", pm.load().text)
        self.assertEqual(pm.forget(1), "改完配置 要验证")
        self.assertEqual(pm.load().count, 0)
        pm.add("改完配置 要验证", source="t")  # 删过的可以再记
        self.assertEqual(pm.load().count, 1)

    def test_add_refuses(self) -> None:
        pm.add("记过的", source="t")
        for text in ("  ", "字" * (pm.ENTRY_CAP + 1), "记过的", "API_KEY=" + "abcd1234efgh5678"):
            with self.subTest(text=text[:20]), self.assertRaises(ValueError):
                pm.add(text, source="t")
        self.assertEqual(pm.load().count, 1)

    def test_kind_decides_what_sub_agents_get(self) -> None:
        pm.add("某台机器也是宿主机", source="t", kind="fact")
        pm.add("别在提权脚本里测出口", source="t", kind="lesson")
        loaded = pm.load()
        self.assertEqual(loaded.count, 2)
        self.assertIn("测出口", loaded.rules)
        self.assertNotIn("宿主机", loaded.rules)
        with self.assertRaises(ValueError):
            pm.add("一次性经历", source="t", kind="episode")

    def test_replaces_swaps_old_entries_for_one(self) -> None:
        pm.add("甲机器是宿主机", source="t", kind="fact")
        pm.add("甲机器验收要看容器", source="t")
        pm.add("无关的一条", source="t")
        with self.assertRaises(ValueError):  # 有一条对不上：什么都不动
            pm.add("合并后的", source="t", replaces=["甲机器是宿主机", "没有这一条"])
        self.assertEqual(pm.load().count, 3)
        pm.add("甲机器是宿主机，验收要看容器", source="t", kind="fact",
               replaces=["甲机器是宿主机", "甲机器验收要看容器"])
        self.assertEqual([pm.shown(r) for r in pm.entries()], ["无关的一条", "甲机器是宿主机，验收要看容器"])
        pm.add("甲机器是宿主机，验收要看容器", source="t", kind="lesson",  # 原文不变只改类别
               replaces=["甲机器是宿主机，验收要看容器"])
        self.assertIn("宿主机", pm.load().rules)

    def test_replaces_reaches_across_scopes(self) -> None:
        pm.add("只在这个仓库", source="t", project="/repo")
        with self.assertRaises(ValueError):  # 不在这个项目的会话里，看不到也就动不了
            pm.add("改成处处都守", source="t", replaces=["只在这个仓库"])
        pm.add("改成处处都守", source="t", replaces=["[本项目] 只在这个仓库"], visible="/repo")
        self.assertEqual([pm.shown(r) for r in pm.entries(project="/repo")], ["改成处处都守"])

    def test_forget_out_of_range(self) -> None:
        with self.assertRaises(ValueError):
            pm.forget(1)

    def test_command_line_add(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(memory_command(["add", "用 unittest"]), 0)
        self.assertEqual(pm.load().count, 1)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            memory_command(["--owner", "other", "add", "x"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(memory_command(["--project", "/repo", "add", "--kind", "fact", "本仓库的事实"]), 0)
        self.assertEqual(pm.load().count, 1)
        self.assertEqual(pm.load(project="/repo").rules.count("- "), 1)

    def test_command_line_says_why_it_cannot_write(self) -> None:
        """会话沙箱里跑这条命令写不进工作区外的库：要说出原因和该走的路，不是一句「失败」。"""
        def refuse(*args, **kwargs):
            try:
                raise sqlite3.OperationalError("attempt to write a readonly database")
            except sqlite3.Error as exc:
                raise StateError(f"State database operation failed ({exc}); original file retained") from exc
        err = io.StringIO()
        with mock.patch.object(pm, "add", refuse), contextlib.redirect_stderr(err):
            self.assertEqual(memory_command(["add", "x"]), 2)
        for word in ("readonly", str(self.path), "remember", "/memory add"):
            self.assertIn(word, err.getvalue())

    def test_database_error_carries_the_cause(self) -> None:
        pm.add("先建库", source="t")
        self.path.chmod(0o400)
        self.addCleanup(self.path.chmod, 0o600)
        if os.access(self.path, os.W_OK):
            self.skipTest("这个平台或用户不受只读位约束")
        with self.assertRaises(StateError) as caught:
            pm.add("写不进去", source="t")
        self.assertIn("readonly", str(caught.exception))


class StartupTest(StoreCase):
    def test_note_and_config(self) -> None:
        config = Config(base_url="http://x", model="m", workspace=self.path.parent)
        self.assertEqual(cli.load_personal_memory(config), "")
        pm.add("用 unittest", source="t")
        self.assertIn("已载入 1 条", cli.load_personal_memory(config))
        self.assertIn("用 unittest", config.personal_memory)
        self.assertIn("用 unittest", config.memory_rules)
        self.assertTrue(config.memory_tool)
        self.assertEqual(config.memory_project, pm.project_key(self.path.parent))
        self.assertNotIn("整理", cli.load_personal_memory(config))
        for index in range(5):
            pm.add(f"{index}" + "占" * 280, source="t")
        self.assertIn("整理一下记忆", cli.load_personal_memory(config))

    def test_project_entries_follow_the_workspace(self) -> None:
        config = Config(base_url="http://x", model="m", workspace=self.path.parent)
        pm.add("本仓库用 unittest", source="t", project=pm.project_key(self.path.parent))
        pm.add("别的仓库的", source="t", project="/elsewhere")
        cli.load_personal_memory(config)
        self.assertIn("[本项目] 本仓库用 unittest", config.personal_memory)
        self.assertNotIn("别的仓库", config.personal_memory)

    def test_switch_off(self) -> None:
        pm.add("用 unittest", source="t")
        with mock.patch.dict(os.environ, {"XIAOYU_ENABLE_MEMORY": "0"}):
            config = Config.from_env(workspace=self.path.parent)
        self.assertEqual(cli.load_personal_memory(config), "")
        self.assertEqual(config.personal_memory, "")

    def test_broken_database_is_reported(self) -> None:
        self.path.write_bytes(b"\xff not a database" * 100)
        config = Config(base_url="http://x", model="m", workspace=self.path.parent)
        self.assertIn("没有载入", cli.load_personal_memory(config))
        self.assertEqual(config.personal_memory, "")

    def test_slash(self) -> None:
        said: list[dict] = []
        agent = SimpleNamespace(session_log=None, _record=said.append, config=Config(base_url="http://x", model="m", workspace=self.path.parent))

        def slash(line: str) -> str:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.handle_slash(agent, line)
            return out.getvalue()
        self.assertIn("还没有", slash("/memory"))
        self.assertIn("已记住", slash("/memory add 用 unittest"))
        self.assertIn("用 unittest", said[0]["content"])
        self.assertIn("用 unittest", agent.config.memory_rules)
        #  /clear 按 config.personal_memory 重建系统提示：不跟着更新，清完对话这条就丢了
        self.assertIn("用 unittest", agent.config.personal_memory)
        self.assertIn("1. 用 unittest", slash("/memory"))
        self.assertIn("用法", slash("/memory forget 一"))
        self.assertIn("失败", slash("/memory forget 9"))
        self.assertIn("已删除", slash("/memory forget 1"))
        self.assertEqual(len(said), 1)
        self.assertEqual(agent.config.memory_rules, "")
        self.assertEqual(agent.config.personal_memory, "")
        agent.config.enable_memory = False
        slash("/memory add 关着时记的")
        self.assertEqual(agent.config.memory_rules, "")

    def test_slash_project_scope(self) -> None:
        said: list[dict] = []
        config = Config(base_url="http://x", model="m", workspace=self.path.parent, memory_project="/repo")
        agent = SimpleNamespace(session_log=None, _record=said.append, config=config)

        def slash(line: str) -> str:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.handle_slash(agent, line)
            return out.getvalue()
        self.assertIn("只在这个项目", slash("/memory add --project 本仓库用 unittest"))
        self.assertIn("1. [本项目] 本仓库用 unittest", slash("/memory"))
        self.assertIn("[本项目] 本仓库用 unittest", config.personal_memory)
        self.assertEqual(pm.load().count, 0)
        self.assertIn("已删除", slash("/memory forget 1"))
        self.assertEqual(pm.load(project="/repo").count, 0)


class RememberToolTest(StoreCase, AgentTestCase):
    """模型的 remember：只在终端主会话有，提交即生效，不弹确认。"""

    def setUp(self) -> None:
        AgentTestCase.setUp(self)
        StoreCase.setUp(self)
        self.config.memory_tool = True
        self.config.memory_project = "/repo"
        self.asked: list = []

    def remember(self, args: dict, *, approve: bool = True, **kwargs) -> str:
        def approver(name, call_args):
            self.asked.append((name, call_args.get("text")))
            return approve
        agent = self.build([tool_turn("c1", "remember", args), text_turn("好")], approver=approver, **kwargs)
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("记一下")
        self.agent = agent
        (result,) = [m for m in agent.messages if m["role"] == "tool"]
        return result["content"]

    def test_only_where_the_entry_point_turned_it_on(self) -> None:
        agent = self.build([])
        self.assertIsNotNone(agent.toolbox.get("remember"))
        self.assertIn("直接调用 remember", agent.messages[0]["content"])
        self.config.memory_tool = False
        agent = self.build([])
        self.assertIsNone(agent.toolbox.get("remember"))
        self.assertNotIn("remember", agent.messages[0]["content"])
        self.config.memory_tool = True
        agent = self.build([], allow_explore=False)  # 子 agent 不替用户记事
        self.assertIsNone(agent.toolbox.get("remember"))
        self.assertNotIn("remember", agent.messages[0]["content"])

    def test_rules_cover_a_memory_that_turned_out_wrong(self) -> None:
        #  记忆在场却没照做的那场会话：规矩埋在一条事实的末尾，原因还记错了，事后也没人改它
        agent = self.build([])
        prompt = agent.messages[0]["content"]
        self.assertIn("与这次看到的事实不符", prompt)
        self.assertIn("问用户要不要替换", prompt)
        self.assertIn("不并进 fact", prompt)
        self.assertIn("原因未确认", prompt)
        tool = agent.toolbox.get("remember")
        self.assertIn("同意了你提出的改写", tool.description)
        self.assertIn("不含要照做的规矩", tool.parameters["properties"]["kind"]["description"])
        self.config.memory_tool = False
        self.assertNotIn("问用户要不要替换", self.build([]).messages[0]["content"])

    def test_a_procedure_is_saved_with_a_pointer_to_playbooks(self) -> None:
        #  用户要记就照记，但成套步骤放记忆里每场都带、还受单条字数挤压：结果里提醒改存
        steps = ("edge-nj 切换上游：先 edgectl upstream set <名字>，再 edgectl restart，之后执行 "
                 "curl -fsS --max-time 18 http://ip-api.com/json 核对 query 是否为目标 IP。")
        result = self.remember({"text": steps, "kind": "lesson"})
        self.assertIn("已记住", result)
        self.assertIn("playbook", result)
        self.assertIn("runbook", result)
        self.assertEqual(len(pm.entries()), 1)
        long_fact = "这台机器的情况：" + "某个服务跑在某个端口上，" * 20
        self.assertIn("playbook", self.remember({"text": long_fact[:pm.ENTRY_CAP], "kind": "fact"}))
        for short in ("测试一律用 unittest", "处理密钥时不要回显到终端，也不要让它进入对话上下文",
                      "claude-opus 与 gpt-6 两家的模型名里都带连字符，这不算命令行参数，这句话也故意写得比较长一些，看看会不会误判成步骤"):
            self.assertNotIn("playbook", self.remember({"text": short, "kind": "preference"}))
        self.assertIn("写进技能或 playbook", self.agent.messages[0]["content"])
        self.assertIn("用户仍要记就照记", self.agent.messages[0]["content"])

    def test_saves_without_asking_in_any_mode(self) -> None:
        self.config.auto_approve = False  # 平时每一步都要问的档位也一样
        result = self.remember({"text": "别在提权脚本里测出口", "kind": "lesson"})
        self.assertEqual(self.asked, [])
        self.assertIn("已记住", result)
        self.assertEqual([r.candidate.kind for r in pm.entries()], ["lesson"])
        #  本会话之后的委托、/clear 重建的提示都按新的来
        self.assertIn("测出口", self.agent.config.memory_rules)
        self.assertIn("测出口", self.agent.config.personal_memory)

    def test_unattended_never_writes(self) -> None:
        self.config.unattended = True
        self.assertIn("ERROR", self.remember({"text": "没人看过", "kind": "preference"}))
        self.assertEqual(pm.entries(), [])

    def test_project_scope_and_replaces(self) -> None:
        self.assertIn("已记住", self.remember({"text": "本仓库用 unittest", "kind": "fact", "scope": "project"}))
        self.assertEqual(pm.load().count, 0)
        self.assertIn("[本项目] 本仓库用 unittest", self.agent.config.personal_memory)
        result = self.remember({"text": "测试一律用 unittest", "kind": "preference",
                                "replaces": ["[本项目] 本仓库用 unittest"]})
        self.assertIn("现有 1 条", result)
        self.assertEqual([pm.shown(r) for r in pm.entries(project="/repo")], ["测试一律用 unittest"])

    def test_too_long_is_a_hint_not_an_error(self) -> None:
        result = self.remember({"text": "字" * (pm.ENTRY_CAP + 3), "kind": "fact"})
        self.assertNotIn("ERROR", result)
        self.assertIn("多了 3 字", result)
        self.assertIn("告诉用户", result)
        self.assertEqual(pm.entries(), [])

    def test_bad_input_is_an_error_not_a_crash(self) -> None:
        for args in ({"text": "", "kind": "preference"}, {"text": "x", "kind": "episode"},
                     {"text": "x", "kind": "fact", "scope": "team"}, {"text": "x", "kind": "fact", "replaces": "x"},
                     {"text": "x", "kind": "fact", "replaces": ["没有这条"]}):
            with self.subTest(args=args):
                self.assertIn("ERROR", self.remember(args))
        self.assertEqual(pm.entries(), [])

    def test_confirmation_shows_the_whole_text_and_what_it_replaces(self) -> None:
        from xiaoyu import ui
        text = "字" * 200
        summary = ui.tool_summary("remember", {"text": text, "kind": "lesson", "replaces": ["旧的一条"]})
        self.assertIn(text, summary)
        self.assertIn("旧的一条", summary)


class PromptTest(AgentTestCase):
    def test_segment_appears_only_when_filled(self) -> None:
        self.assertNotIn("个人记忆", self.build([]).messages[0]["content"])
        self.config.personal_memory = pm.LEAD + "- 用 unittest"
        agent = self.build([])
        self.assertIn("- 用 unittest", agent.messages[0]["content"])
        self.assertIn("个人记忆", [label for label, _ in agent._system_segments()])


class SubAgentTest(AgentTestCase):
    """真跑一次委托，看发出去的请求里子 agent 的 system 是什么。"""

    #  花括号是正文：不能被当成模板占位符
    RULES = pm.RULES_LEAD + "- 密钥不得回显 {workspace}"

    def setUp(self) -> None:
        super().setUp()
        self.config.memory_rules = self.RULES
        self.config.personal_memory = pm.LEAD + "- 某台机器是宿主机"

    def check(self, client: FakeClient) -> None:
        system = client.completions.calls[0]["messages"][0]["content"]
        self.assertTrue(system.endswith(self.RULES), system[-200:])
        self.assertNotIn("宿主机", system)

    def test_explore(self) -> None:
        agent = self.build([text_turn("查到了")])
        with contextlib.redirect_stdout(io.StringIO()):
            agent.toolbox.get("explore").handler(question="查什么")
        self.check(self.client)

    def test_delegation_and_resume(self) -> None:
        spec = AgentSpec(name="s", description="d", system_prompt="在 {workspace} 干活", tools=["read_file"])
        store: dict = {}

        def run(**kwargs):
            client = FakeClient([text_turn("做完了")])
            with contextlib.redirect_stdout(io.StringIO()):
                result = execute_delegation(
                    spec, self.config, Registry.for_client(client), Usage(),
                    PlainSink(indent="", verbose=False), None, None, store, task="活", **kwargs)
            self.check(client)
            return result
        run()
        self.assertEqual(len(store), 1)
        run(resume_from=next(iter(store)))

    def test_nested_delegation_keeps_the_rules(self) -> None:
        self.config.subagent_max_depth = 2
        seen: list = []
        spec = AgentSpec(name="s", description="d", system_prompt="干活", tools=["read_file"])
        with contextlib.redirect_stdout(io.StringIO()):
            execute_delegation(
                spec, self.config, Registry.for_client(FakeClient([text_turn("好")])), Usage(),
                PlainSink(indent="", verbose=False), None, None, {}, task="活", on_agent=seen.append)
        self.assertEqual(seen[0].config.memory_rules, self.RULES)
        self.assertEqual(seen[0].config.personal_memory, "")


@unittest.skipUnless(HAS_GIT, "机器上没有 git")
class FleetMemberTest(ChenshuCase):
    def test_member_gets_the_rules(self) -> None:
        self.init_repo()
        self.config.memory_rules = SubAgentTest.RULES
        client = FakeClient([text_turn("交接")])
        runtime = self.make_runtime()
        runtime.registry = Registry.for_client(client)
        with contextlib.redirect_stdout(io.StringIO()):
            runtime.init()
            runtime.plan([{"title": "活", "scope": ["src/"]}])
            runtime.spawn("bee", "worker", mission_id="M1")
            runtime._threads["bee"].join(30)
        self.assertTrue(client.completions.calls[0]["messages"][0]["content"].endswith(SubAgentTest.RULES))


class EntryPointTest(StoreCase):
    """哪些入口会载入：交互式会，一次性不会。"""

    def launch(self, *argv: str) -> bool:
        loaded = mock.Mock(side_effect=lambda config: "")

        class Stop(Exception):
            pass
        with (mock.patch.object(cli, "load_personal_memory", loaded),
              mock.patch.object(cli, "make_frontend", side_effect=Stop),
              mock.patch.object(cli, "oneshot_frontend", side_effect=Stop),
              mock.patch.object(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True, read=lambda: "")),
              mock.patch.object(cli.sys, "argv", ["xiaoyu", *argv]),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
              self.assertRaises(Stop)):
            cli.main()
        return loaded.called

    def test_interactive_loads_and_one_shot_does_not(self) -> None:
        where = ("--workspace", str(self.path.parent), "--no-tui")
        self.assertTrue(self.launch(*where))
        self.assertFalse(self.launch(*where, "-p", "干活"))
