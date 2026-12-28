"""system prompt 只讲这场会话用得上的工具。"""

from __future__ import annotations

from xiaoyu.agent import SYSTEM_HARNESS_RULES, TOOL_BOUND_RULES, Agent, fit_rules
from xiaoyu.providers import Registry
from xiaoyu.tools import Toolbox

from .test_agent_paths import AgentTestCase, FakeClient


class PromptFitTest(AgentTestCase):
    def prompt(self, **kwargs) -> str:
        return self.build([], **kwargs).messages[0]["content"]

    def test_fragments_are_verbatim_and_unique(self) -> None:
        """片段对不上原文时 replace 悄悄不生效：裁剪就成了摆设。"""
        for tool, fragment in TOOL_BOUND_RULES:
            self.assertEqual(SYSTEM_HARNESS_RULES.count(fragment), 1, f"{tool}: {fragment[:30]!r}")

    def test_everything_available_changes_nothing(self) -> None:
        self.assertEqual(fit_rules(SYSTEM_HARNESS_RULES, lambda name: True), SYSTEM_HARNESS_RULES)

    def test_default_session_keeps_every_rule(self) -> None:
        text = self.prompt()
        for word in ("交给 explore", "str_replace", "用 bash 做验证", "update_plan", "<system-reminder>"):
            self.assertIn(word, text)

    def test_explore_guidance_goes_with_the_tool(self) -> None:
        self.config.enable_explore = False
        text = self.prompt()
        self.assertNotIn("explore", text)
        self.assertNotIn("委托", text)
        #  同一条里与 explore 无关的那半句还在，句子是完整的
        self.assertIn("自己读完直接答。\n", text)
        self.assertNotIn("explore", self.prompt(allow_explore=False))

    def test_plan_section_goes_with_the_tool(self) -> None:
        self.config.enable_plan = False
        text = self.prompt()
        self.assertNotIn("update_plan", text)
        self.assertIn("环境约束：", text)

    def test_read_only_toolbox_is_not_told_to_edit_or_run(self) -> None:
        toolbox = Toolbox(self.config)
        for name in ("bash", "str_replace", "write_file", "apply_patch"):
            toolbox.unregister(name)
        agent = Agent(self.config, toolbox, registry=Registry.for_client(FakeClient([])))
        text = agent.messages[0]["content"]
        for word in ("str_replace", "用 bash 做验证", "git push"):
            self.assertNotIn(word, text)
        self.assertIn("找东西先自己定位", text)

    def test_locating_advice_goes_with_grep(self) -> None:
        toolbox = Toolbox(self.config)
        toolbox.unregister("grep")
        agent = Agent(self.config, toolbox, registry=Registry.for_client(FakeClient([])))
        text = agent.messages[0]["content"]
        self.assertNotIn("找东西先自己定位", text)
        self.assertNotIn("委托一次要等几十秒", text)
        self.assertIn("工作方式：\n- **顺着多个文件追一条链路才交给 explore**", text)

    def test_without_builtin_tools_the_machine_is_not_described(self) -> None:
        """模型碰不到这台机器时，路径、系统、装了什么都不进提示（也就不外发）。"""
        self.config.enable_explore = self.config.enable_plan = False
        toolbox = Toolbox(self.config, only=[])
        self.assertFalse(toolbox.has_builtin_tools())
        agent = Agent(self.config, toolbox, registry=Registry.for_client(FakeClient([])))
        text = agent.messages[0]["content"]
        for word in ("环境约束", str(self.root), "环境画像", "extending.md", "输入框"):
            self.assertNotIn(word, text)
        self.assertIn("<untrusted_content>", text)
        self.assertIn("今天是", text)
        #  默认会话原样保留
        self.assertTrue(Toolbox(self.config).has_builtin_tools())
        for word in ("环境约束：", f"工作区根目录：{self.root}", "extending.md", "输入框"):
            self.assertIn(word, self.prompt())

    def test_runtime_tools_follow_the_config(self) -> None:
        from xiaoyu.agent import RUNTIME_TOOLS

        self.assertTrue(all(self.build([]).toolbox.get(name) for name in RUNTIME_TOOLS))
        self.config.runtime_tools = ("wait_for_event",)
        toolbox = self.build([]).toolbox
        self.assertEqual([name for name in RUNTIME_TOOLS if toolbox.get(name)], ["wait_for_event"])

    def test_custom_prompt_gets_the_fitted_rules_too(self) -> None:
        self.config.system_prompt = "你是别的角色。"
        self.config.enable_explore = False
        text = self.prompt()
        self.assertIn("你是别的角色。", text)
        self.assertNotIn("explore", text)

    def test_tools_registered_later_match_what_the_prompt_assumed(self) -> None:
        """prompt 定稿早于内核挂工具：预判要和实际登记一致。"""
        for explore, plan in ((True, True), (False, False)):
            self.config.enable_explore, self.config.enable_plan = explore, plan
            agent = self.build([])
            self.assertEqual(agent.toolbox.get("explore") is not None, explore)
            self.assertEqual(agent.toolbox.get("update_plan") is not None, plan)
