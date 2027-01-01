"""权限规则的测试：解析、判定管线、bash/路径匹配、会话授权、持久化、Agent 集成。

不打网络。持久化路径全部打桩，不碰真实用户配置。
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu import permissions as perm_mod
from xiaoyu.permissions import (
    Permissions,
    Rule,
    banned_allow_reason,
    call_identity,
    parse_rule,
    rule_lint,
    suggest_allow_rule,
)

from .test_agent_paths import AgentTestCase


class ParseRuleTest(unittest.TestCase):
    def test_tool_only(self):
        self.assertEqual(parse_rule("allow write_file"), Rule("allow", "write_file", None))

    def test_with_spec(self):
        self.assertEqual(parse_rule("allow bash(git *)"), Rule("allow", "bash", "git *"))
        self.assertEqual(parse_rule("deny bash(curl *)"), Rule("deny", "bash", "curl *"))

    def test_bad_lines_fail_closed(self):
        for text in ("", "allow", "yolo bash", "allow bash()", "allow bash(git *", "随便写"):
            self.assertIsNone(parse_rule(text), text)

    def test_roundtrip_str(self):
        for text in ("allow bash(git *)", "deny write_file"):
            self.assertEqual(str(parse_rule(text)), text)

    def test_keyword_is_case_insensitive_but_tool_is_not(self):
        self.assertEqual(parse_rule("Deny bash(curl *)"), Rule("deny", "bash", "curl *"))
        self.assertEqual(parse_rule("ASK write_file"), Rule("ask", "write_file", None))
        self.assertEqual(parse_rule("deny Bash(curl *)"), Rule("deny", "Bash", "curl *"))

    def test_lint_names_rules_that_will_never_hit(self):
        self.assertIn("bash", rule_lint(Rule("deny", "Bash", "curl *")))
        self.assertIn("bash", rule_lint(Rule("deny", "shell", "curl *")))
        self.assertIn("一行只能写一条", rule_lint(parse_rule("deny bash(a *), bash(b *)")))
        for rule in ("deny bash(curl *)", "allow write_file", "deny mcp__GitHub__delete_repo",
                     "deny bash(echo (a), b)"):
            self.assertEqual(rule_lint(parse_rule(rule)), "", rule)


class RuleEvasionTest(unittest.TestCase):
    """写了 deny / ask 却拦不住的几类写法：每一类都曾是一条现成的绕法。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()

    def perms(self, *rules: str) -> Permissions:
        return Permissions(self.workspace, [parse_rule(rule) for rule in rules])

    def test_command_name_built_at_runtime_cannot_slip_past_deny(self):
        perms = self.perms("deny bash(curl *)")
        for command in (
            "c=curl; $c x.com", "${X:-curl} x.com", "$(printf curl) x.com", "`echo curl` x.com",
            "{curl,x.com}", "/usr/bin/cur? x.com", "echo x.com | xargs curl",
            "echo 'curl x.com' | xargs -I% sh -c %", "curl",
            "case a in a) curl x.com;; esac", "f(){ curl x.com; }; f", "curl<input",
        ):
            decision, rule = perms.explain("bash", {"command": command})
            self.assertEqual(decision, "deny", command)
            self.assertEqual(str(rule), "deny bash(curl *)")

    def test_unverified_tells_literal_hits_from_unverifiable_ones(self):
        perms = self.perms("deny bash(curl *)")
        rule = perms.rules[0]
        self.assertTrue(perms.unverified(rule, "bash", {"command": "c=curl; $c x.com"}))
        self.assertFalse(perms.unverified(rule, "bash", {"command": "curl x.com"}))

    def test_runtime_built_words_only_matter_where_the_rule_names_them(self):
        perms = self.perms("deny bash(git push*)")
        self.assertEqual(perms.decide("bash", {"command": "v=push; git $v origin"}), "deny")
        for command in ('git commit -m "$(cat msg)"', "echo $HOME", 'cd "$DIR" && ls',
                        '"$HOME/bin/tool" x', "cat > x.sh <<'EOF'\n$CC -o a\nEOF"):
            self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)

    def test_ask_rules_treat_unverifiable_commands_the_same_way(self):
        decision, rule = self.perms("ask bash(git push*)").explain(
            "bash", {"command": "c=git; $c push"})
        self.assertEqual((decision, str(rule)), ("ask", "ask bash(git push*)"))

    def test_no_bash_pattern_rule_means_runtime_built_names_are_left_alone(self):
        self.assertEqual(self.perms("deny write_file").decide("bash", {"command": "$c x"}), "ask")

    def test_path_deny_matches_across_slash_styles(self):
        """Windows 上规则写反斜杠、被比的路径是正斜杠：两边要先统一再比。"""
        import ntpath

        perms = self.perms("deny read_file(sub\\secret.txt)")
        with mock.patch("os.path.normcase", ntpath.normcase):
            self.assertEqual(perms.decide("read_file", {"path": "sub/secret.txt"}), "deny")
            self.assertEqual(perms.decide("read_file", {"path": "SUB/Secret.txt"}), "deny")

    def test_path_deny_ignores_case(self):
        perms = self.perms("deny read_file(~/.ssh/*)", "deny write_file(secrets/*)")
        home = Path.home()
        self.assertEqual(perms.decide("read_file", {"path": str(home / ".SSH" / "id_rsa")}), "deny")
        self.assertEqual(perms.decide("write_file", {"path": "SECRETS/x"}), "deny")

    def test_path_deny_matches_either_unicode_form(self):
        """同一个字的两种写法（一个码位 / 基字 + 组合符）：macOS 上打开的是同一个文件。"""
        import unicodedata

        composed = unicodedata.normalize("NFC", "机密café")
        decomposed = unicodedata.normalize("NFD", composed)
        self.assertNotEqual(composed, decomposed)
        for written, asked in ((composed, decomposed), (decomposed, composed)):
            perms = self.perms(f"deny read_file({written}/*)")
            self.assertEqual(perms.decide("read_file", {"path": f"{asked}/a.txt"}), "deny")

    def test_pattern_deny_on_pathless_tools_matches_either_unicode_form(self):
        import unicodedata

        composed = unicodedata.normalize("NFC", "café")
        decomposed = unicodedata.normalize("NFD", composed)
        perms = self.perms(f"deny mcp__db__query(*{composed}*)")
        self.assertEqual(perms.decide("mcp__db__query", {"q": f"select {decomposed}"}), "deny")

    def test_allow_still_compares_unicode_forms_literally(self):
        """allow 宁窄勿宽：分写法的文件系统上那是两个不同的文件。"""
        import unicodedata

        composed = unicodedata.normalize("NFC", "café")
        decomposed = unicodedata.normalize("NFD", composed)
        perms = self.perms(f"allow write_file({composed}/*)")
        self.assertEqual(perms.decide("write_file", {"path": f"{composed}/a.txt"}), "allow")
        self.assertEqual(perms.decide("write_file", {"path": f"{decomposed}/a.txt"}), "ask")

    def test_path_allow_stays_case_sensitive(self):
        perms = self.perms("allow write_file(docs/*)")
        self.assertEqual(perms.decide("write_file", {"path": "docs/a.md"}), "allow")
        if os.name != "nt":
            self.assertEqual(perms.decide("write_file", {"path": "DOCS/a.md"}), "ask")

    def test_pattern_rules_reach_tools_without_a_path(self):
        perms = self.perms("deny web_fetch(*evil.example*)", "deny mcp__gh__create_issue(*secret*)",
                           "allow web_fetch(https://docs.example/*)")
        self.assertEqual(perms.decide("web_fetch", {"url": "https://EVIL.example/a"}), "deny")
        self.assertEqual(perms.decide("web_fetch", {"url": "https://docs.example/a"}), "allow")
        self.assertEqual(perms.decide("web_fetch", {"url": "https://other.example/"}), "ask")
        self.assertEqual(
            perms.decide("mcp__gh__create_issue", {"title": "t", "labels": ["a", "top-secret"]}), "deny")
        self.assertEqual(perms.decide("mcp__gh__create_issue", {"title": "t"}), "ask")

    def test_pattern_rules_reach_nested_arguments(self):
        perms = self.perms("deny mcp__db__query(*prod*)", "ask mcp__db__export(*prod*)")
        for args in (
            {"database": "prod-main"},
            {"target": {"database": "PROD-main"}},
            {"targets": [{"database": "prod-main"}]},
            {"a": {"b": [{"c": ("x", {"d": "prod-main"})}]}},
        ):
            self.assertEqual(perms.decide("mcp__db__query", args), "deny", args)
        #  转发器调用拆开后，里层参数同样走到叶子
        forwarded = {"tool_name": "mcp__db__query", "tool_input": {"target": {"database": "prod-main"}}}
        self.assertEqual(perms.decide(perm_mod.FORWARDER_TOOL, forwarded), "deny")
        self.assertEqual(perms.decide("mcp__db__query", {"target": {"database": "staging"}}), "ask")
        #  只配值不配键：字段名里带这个词不算命中
        self.assertEqual(perms.decide("mcp__db__query", {"prod_flag": {"production": "no"}}), "ask")
        #  ask 规则同一套匹配：会话授权也盖不过它
        perms.grant_session("mcp__db__export")
        self.assertEqual(perms.decide("mcp__db__export", {"target": {"database": "staging"}}), "allow")
        self.assertEqual(perms.decide("mcp__db__export", {"target": {"database": "prod-main"}}), "ask")

    def test_arguments_too_large_to_inspect_count_as_a_match(self):
        perms = self.perms("deny mcp__db__query(*prod*)")
        deep: dict = {}
        node = deep
        for _ in range(5000):  # 递归实现会在这里打爆调用栈
            node["next"] = {}
            node = node["next"]
        node["database"] = "prod-main"
        self.assertEqual(perms.decide("mcp__db__query", deep), "deny")
        huge = {"rows": [{"n": index} for index in range(perm_mod._TEXT_ARGUMENT_NODES)]}
        self.assertEqual(perms.decide("mcp__db__query", huge), "deny")
        self.assertEqual(perms.decide("mcp__db__query", {"rows": [{"n": 1}] * 100}), "ask")

    def test_self_test_lines_can_name_a_url(self):
        perms = self.perms("deny web_fetch(*evil.example*)")
        test = perm_mod.RuleTest("deny", "web_fetch", "https://evil.example/x", "rules:1")
        self.assertEqual(perms.run_self_tests([test]), [])

    def test_fallback_path_refuses_grouping_outside_quotes(self):
        perms = self.perms("allow bash(git log*)", "allow bash(git commit*)")
        with mock.patch.object(perm_mod.os, "name", "nt"):
            for command in ("git log (Remove-Item -Recurse -Force C:/work)",
                            "git log @(Remove-Item x)", "git log {Remove-Item x}"):
                self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)
            for command in ("git log -1", "git commit -m 'fix (scope): x'",
                            'git commit -m "fix (scope): x"'):
                self.assertEqual(perms.decide("bash", {"command": command}), "allow", command)


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()

    def perms(self, *rules: str) -> Permissions:
        return Permissions(self.workspace, [parse_rule(rule) for rule in rules])

    def test_no_rules_means_ask(self):
        self.assertEqual(self.perms().decide("bash", {"command": "ls"}), "ask")

    def test_allow_whole_tool(self):
        self.assertEqual(
            self.perms("allow write_file").decide("write_file", {"path": "a.py"}), "allow"
        )

    def test_bash_prefix_allow(self):
        perms = self.perms("allow bash(git *)")
        self.assertEqual(perms.decide("bash", {"command": "git status"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "rm -rf x"}), "ask")

    def test_deny_beats_allow(self):
        perms = self.perms("allow bash(git *)", "deny bash(git push*)")
        self.assertEqual(perms.decide("bash", {"command": "git push origin main"}), "deny")

    def test_compound_command_needs_every_segment_allowed(self):
        perms = self.perms("allow bash(git *)")
        #  后半段不在允许列表：整条命令退回确认
        self.assertEqual(perms.decide("bash", {"command": "git add . && rm -rf /x"}), "ask")
        perms2 = self.perms("allow bash(git *)", "allow bash(ls*)")
        self.assertEqual(perms2.decide("bash", {"command": "git add . && ls"}), "allow")

    def test_deny_matches_any_segment(self):
        perms = self.perms("deny bash(curl *)")
        self.assertEqual(
            perms.decide("bash", {"command": "echo ok; curl http://evil"}), "deny"
        )

    def test_command_substitution_and_redirect_never_auto_allowed(self):
        perms = self.perms("allow bash(git *)", "allow bash(echo *)")
        #  命令替换能把任意命令藏进允许前缀里；重定向能借允许的命令写任意文件
        self.assertEqual(perms.decide("bash", {"command": 'git commit -m "$(rm -rf x)"'}), "ask")
        self.assertEqual(perms.decide("bash", {"command": "echo x > ~/.zshrc"}), "ask")
        self.assertEqual(perms.decide("bash", {"command": "git log `rm x`"}), "ask")

    def test_wrapper_cannot_launder_destructive_or_injected_commands(self):
        #  直接构造（绕过落盘校验）的过宽 wrapper 规则不放行任何东西
        wide = self.perms("allow bash(nice *)")
        for command in ("nice -n 5 rm -rf ~", "nice -n 5 bash -c evil", "nice -n 10 make"):
            self.assertEqual(wide.decide("bash", {"command": command}), "ask", command)
        #  窄规则放行本意的命令，但 wrapper 洗不白里面的注入口与破坏性操作
        narrow = self.perms("allow bash(timeout 60 git*)")
        self.assertEqual(narrow.decide("bash", {"command": "timeout 60 git status"}), "allow")
        for command in ("timeout 60 git -c core.pager=sh log", "timeout 60 git status && rm -rf ~"):
            self.assertEqual(narrow.decide("bash", {"command": command}), "ask", command)

    def test_path_glob_relative_to_workspace(self):
        perms = self.perms("allow write_file(src/*)")
        self.assertEqual(perms.decide("write_file", {"path": "src/a.py"}), "allow")
        self.assertEqual(perms.decide("write_file", {"path": "other/a.py"}), "ask")
        #  绝对路径写法也解析回工作区相对路径
        self.assertEqual(
            perms.decide("write_file", {"path": str(self.workspace / "src" / "b.py")}),
            "allow",
        )

    def test_path_outside_workspace_not_matched_by_relative_glob(self):
        perms = self.perms("allow write_file(*)")
        #  fnmatch 的 * 也能匹配到含 / 的路径，但工作区外的路径是绝对形式，
        #  以 / 开头，普通规则不该意外放行——用根锚定的规则才行
        self.assertEqual(perms.decide("write_file", {"path": "/etc/hosts"}), "allow")
        #  ↑ * 确实什么都匹配；关键场景是具体前缀不误放行：
        perms2 = self.perms("allow write_file(src/*)")
        self.assertEqual(perms2.decide("write_file", {"path": "/etc/hosts"}), "ask")

    def test_explain_returns_matched_deny_rule(self):
        perms = self.perms("deny bash(curl *)")
        decision, rule = perms.explain("bash", {"command": "curl http://x"})
        self.assertEqual(decision, "deny")
        self.assertEqual(str(rule), "deny bash(curl *)")
        #  allow / ask 没有单一出处，不带规则
        self.assertEqual(perms.explain("bash", {"command": "ls"}), ("ask", None))

    def test_session_grant(self):
        perms = self.perms()
        self.assertEqual(perms.decide("bash", {"command": "ls"}), "ask")
        perms.grant_session("bash")
        self.assertEqual(perms.decide("bash", {"command": "ls"}), "allow")
        #  但 deny 仍然压过会话授权
        perms.rules.append(parse_rule("deny bash(rm *)"))
        self.assertEqual(perms.decide("bash", {"command": "rm -rf x"}), "deny")


class CommandKeyGrantTest(unittest.TestCase):
    """bash 的"本会话允许"按命令头记，不按工具名：答一次 a 不交出整个 shell。"""

    def perms(self) -> Permissions:
        return Permissions(Path("/tmp"))

    def test_keys(self):
        from xiaoyu.permissions import command_keys

        self.assertEqual(command_keys("git status"), ("git status",))
        self.assertEqual(command_keys("git -C x status"), None)  # 参数注入口
        self.assertEqual(command_keys("rg foo src/"), ("rg",))
        self.assertEqual(command_keys("/usr/bin/rg foo"), ("rg",))
        #  只有选项、没有子命令：范围就是这一条命令本身，不是整个 npm
        self.assertEqual(command_keys("npm -v"), ("npm -v",))
        self.assertEqual(command_keys("git add . && git status | head"), ("git add", "git status", "head"))
        #  wrapper / shell -c / 批量执行器永远推不出键
        for command in ("sudo ls", "bash -c ls", "sh -c 'rm x'", "env FOO=1 ls", "xargs rm", "timeout 5 ls",
                        "nice -n 5 ls", "setsid ls", "flock /tmp/l ls", "eval ls"):
            self.assertIsNone(command_keys(command), command)
        #  危险命令、看不懂的形状也不给键
        self.assertIsNone(command_keys("rm -rf build"))
        self.assertIsNone(command_keys("ls $(cat x)"))
        self.assertIsNone(command_keys(""))

    def test_global_options_do_not_widen_the_key(self):
        """子命令前面带全局选项时，键仍然取到子命令——退回整个命令头会让
        批准一条只读查询变成放行该 CLI 的全部子命令。"""
        from xiaoyu.permissions import command_keys

        for command, key in (
            ("kubectl -n prod get pods", "kubectl get"),
            ("kubectl --context=other get pods", "kubectl get"),
            ("git --no-pager log -3", "git log"),
            ("docker --context prod ps", "docker ps"),
            ("gh -R a/b pr list", "gh pr list"),
            ("pnpm -F web run build", "pnpm run build"),
            ("make -j8 test", "make test"),
            ("cargo +nightly build", "cargo build"),
        ):
            self.assertEqual(command_keys(command), (key,), command)
        #  不认识的前导选项分不清后面哪个词是子命令：推不出范围，只能逐次批准
        for command in ("kubectl --kubeconfig x get pods", "docker -H tcp://h ps",
                        "npm --userconfig x install"):
            self.assertIsNone(command_keys(command), command)

    def test_option_prefixed_grant_stays_on_its_subcommand(self):
        perms = self.perms()
        self.assertEqual(
            perms.grant_session_call("bash", {"command": "kubectl -n prod get pods"}),
            "kubectl get",
        )
        self.assertEqual(perms.decide("bash", {"command": "kubectl get svc"}), "allow")
        for command in ("kubectl -n prod delete pod x", "kubectl --context other delete ns prod",
                        "kubectl apply -f x.yaml"):
            self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)
        perms = self.perms()
        perms.grant_session_call("bash", {"command": "git --no-pager log -3"})
        for command in ("git push --force", "git clean -fdx", "git checkout -- ."):
            self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)

    def test_noun_verb_subcommands_key_on_the_verb(self):
        from xiaoyu.permissions import command_keys

        self.assertEqual(command_keys("gh repo view a/b"), ("gh repo view",))
        self.assertEqual(command_keys("git stash list"), ("git stash list",))
        self.assertEqual(command_keys("docker compose up -d"), ("docker compose up",))
        self.assertEqual(command_keys("git remote -v"), ("git remote",))
        perms = self.perms()
        perms.grant_session_call("bash", {"command": "gh repo view a/b"})
        self.assertEqual(perms.decide("bash", {"command": "gh repo delete a/b"}), "ask")
        perms.grant_session_call("bash", {"command": "git stash list"})
        self.assertEqual(perms.decide("bash", {"command": "git stash drop"}), "ask")

    def test_interpreters_key_on_what_they_run(self):
        from xiaoyu.permissions import command_keys

        self.assertEqual(command_keys("python -m pytest tests/"), ("python -m pytest",))
        self.assertEqual(command_keys("python3.12 -u -m pytest"), ("python3.12 -m pytest",))
        self.assertEqual(command_keys("python -m pip list"), ("python -m pip list",))
        self.assertEqual(command_keys("python scripts/x.py --flag"), ("python scripts/x.py",))
        self.assertEqual(command_keys("node scripts/build.js"), ("node scripts/build.js",))
        self.assertEqual(command_keys("tsx src/build.ts"), ("tsx src/build.ts",))
        self.assertEqual(command_keys("tsx watch src/build.ts"), ("tsx src/build.ts",))
        self.assertEqual(command_keys("ts-node src/build.ts"), ("ts-node src/build.ts",))
        self.assertEqual(command_keys("python --version"), ("python --version",))
        #  把参数当代码跑的形态、从标准输入读代码的裸解释器：永远逐次确认。
        #  perl -E 是执行代码（python 的 -E 才是忽略环境变量），不能共用一张无害表
        for command in ("python -c 'print(1)'", "node -e 'x'", "perl -E 'x'", "perl -e 'x'",
                        "ruby -e 'x'", "php -r 'x'", "python", "node", "python -",
                        "node --require ./x.js app.js",
                        "tsx -e 'x'", "ts-node -e 'x'", "ts-node -p 'x'", "tsx watch"):
            self.assertIsNone(command_keys(command), command)
        perms = self.perms()
        perms.grant_session_call("bash", {"command": "python -m pytest tests/"})
        self.assertEqual(perms.decide("bash", {"command": "python -m pytest -k x"}), "allow")
        for command in ("python -c 'import os'", "python -m pip install evil", "python other.py"):
            self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)
        perms.grant_session_call("bash", {"command": "echo hi"})
        self.assertEqual(perms.decide("bash", {"command": "echo hi | python"}), "ask")

    def test_runners_key_on_the_inner_command(self):
        from xiaoyu.permissions import command_keys

        self.assertEqual(command_keys("uv run pytest -q"), ("uv run pytest",))
        self.assertEqual(command_keys("uv -q run pytest"), ("uv run pytest",))
        self.assertEqual(command_keys("uv run python -m pytest"), ("uv run python -m pytest",))
        self.assertEqual(command_keys("npx eslint ."), ("npx eslint",))
        self.assertEqual(command_keys("npm run build"), ("npm run build",))
        for command in ("uv run python -c 'x'", "uv run bash -c ls", "npx sudo ls",
                        "uv run --with x pytest", "npx -y pkg", "poetry run sh -c ls"):
            self.assertIsNone(command_keys(command), command)
        perms = self.perms()
        perms.grant_session_call("bash", {"command": "uv run pytest"})
        self.assertEqual(perms.decide("bash", {"command": "uv run pytest tests/"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "uv run python -c 'x'"}), "ask")
        self.assertEqual(perms.decide("bash", {"command": "uv run ruff check"}), "ask")
        perms.grant_session_call("bash", {"command": "npm run build"})
        self.assertEqual(perms.decide("bash", {"command": "npm run deploy"}), "ask")

    def test_session_scope_tiers(self):
        #  粗档位：浏览器桥一族按前缀一次放开；档位只认 session_grant_options 给出的，
        #  推不出细档就没有粗档，别的工具族不受牵连
        perms = self.perms()
        self.assertEqual(
            perms.session_grant_options("browser_click", {"ref": "e1"}),
            [("browser_click", "browser_click"), ("browser:*", "本会话全部浏览器操作")],
        )
        self.assertEqual(perms.session_grant_options("write_file", {"path": "a"}), [("write_file", "write_file")])
        self.assertEqual(perms.session_grant_options("bash", {"command": ""}), [])
        #  选了不在表里的档位：不记、返回 None
        self.assertIsNone(perms.grant_session_scope("write_file", {"path": "a"}, "browser:*"))
        self.assertIsNone(perms.grant_session_scope("browser_click", {"ref": "e1"}, "write:*"))
        self.assertEqual(perms.session_grants(), {"tools": [], "commands": [], "escalations": []})
        #  细档走原来的 grant_session_call
        self.assertEqual(perms.grant_session_scope("write_file", {"path": "a"}, "write_file"), "write_file")
        self.assertEqual(perms.decide("write_file", {"path": "b"}), "allow")
        #  粗档：同族全放，异族照问；能看、能收回
        self.assertEqual(perms.grant_session_scope("browser_click", {"ref": "e1"}, "browser:*"), "browser:*")
        self.assertEqual(perms.decide("browser_click", {"ref": "e9"}), "allow")
        self.assertEqual(perms.decide("browser_type", {"ref": "e9", "text": "x"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "ls"}), "ask")
        self.assertEqual(perms.session_grants()["tools"], ["browser:*", "write_file"])
        self.assertTrue(perms.revoke_session("browser:*"))
        self.assertEqual(perms.decide("browser_click", {"ref": "e9"}), "ask")

    def test_git_status_grant_is_narrow(self):
        perms = self.perms()
        self.assertEqual(perms.grant_session_call("bash", {"command": "git status"}), "git status")
        self.assertEqual(perms.decide("bash", {"command": "git status -s"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "git commit -m x"}), "ask")
        self.assertEqual(perms.decide("bash", {"command": "curl http://x"}), "ask")
        #  git status 放行过，但 git -c 带注入口的形态照问
        self.assertEqual(perms.decide("bash", {"command": "git -c core.pager=sh status"}), "ask")

    def test_pipeline_needs_every_segment(self):
        perms = self.perms()
        perms.grant_session_call("bash", {"command": "git status"})
        self.assertEqual(perms.decide("bash", {"command": "git status | head"}), "ask")
        self.assertEqual(perms.grant_session_call("bash", {"command": "head x"}), "head")
        self.assertEqual(perms.decide("bash", {"command": "git status | head"}), "allow")

    def test_shell_c_never_session_keyed(self):
        perms = self.perms()
        self.assertIsNone(perms.session_grant_label("bash", {"command": "bash -c 'ls'"}))
        self.assertIsNone(perms.grant_session_call("bash", {"command": "bash -c 'ls'"}))
        self.assertEqual(perms.session_commands, set())
        self.assertEqual(perms.decide("bash", {"command": "bash -c 'ls'"}), "ask")

    def test_escalation_offers_session_grant_but_never_a_persistent_rule(self):
        """升权确认框可以答「本会话都允许」：范围是（命令键, 档位），记在单独的表里。
        持久规则仍然推不出——跨会话的「不套沙箱」没有人在场点头。"""
        from xiaoyu.permissions import suggest_allow_rule, suggest_deny_rule

        perms = self.perms()
        full = {"command": "vercel login", "sandbox_permissions": "danger-full-access"}
        self.assertEqual(perms.session_grant_label("bash", full), "vercel 不套沙箱执行")
        self.assertIsNone(suggest_allow_rule("bash", full, perms.workspace))
        self.assertIsNotNone(suggest_deny_rule("bash", full, perms.workspace))
        self.assertFalse(perms.escalation_granted("bash", full))

        self.assertEqual(perms.grant_session_call("bash", full), "vercel 不套沙箱执行")
        #  升权的同意不是「这条命令免确认」的同意：普通会话授权表不动
        self.assertEqual(perms.session_commands, set())
        self.assertEqual(perms.decide("bash", {"command": "vercel ls"}), "ask")
        self.assertEqual(perms.session_grants()["escalations"], ["danger-full-access:vercel"])
        self.assertIn("danger-full-access:vercel", perms.describe())

        #  同一命令头、同一档位：覆盖；换档位、换命令、拼了别的命令：不覆盖
        same = {"command": "vercel ls --scope team", "sandbox_permissions": "danger-full-access"}
        self.assertTrue(perms.escalation_granted("bash", same))
        for command, tier in (
            ("vercel ls", "allow-network"),
            ("gh auth login", "danger-full-access"),
            ("vercel ls && open https://example.com", "danger-full-access"),
            ("vercel ls; rm -rf ~/x", "danger-full-access"),
        ):
            with self.subTest(command=command, tier=tier):
                args = {"command": command, "sandbox_permissions": tier}
                self.assertFalse(perms.escalation_granted("bash", args))
        self.assertFalse(perms.escalation_granted("bash", {"command": "vercel ls"}))

        self.assertTrue(perms.revoke_session("danger-full-access:vercel"))
        self.assertFalse(perms.escalation_granted("bash", same))

    def test_escalation_grant_sees_through_cd_and_output_trimming(self):
        """模型几乎从不发裸命令：前面套 `cd 目录 &&`，后面接 `2>&1 | tail -N`。
        这些不改变「谁在沙箱外跑」，升权的会话授权按中间那条真正的命令算——
        否则同一个 CLI 在一场会话里每次都要重新问。"""
        from xiaoyu import bash_ast

        if os.name == "nt" or not bash_ast.available():
            self.skipTest("没有语法树的回退路径只认单条简单命令（已知限制）")
        perms = self.perms()
        tier = "danger-full-access"
        first = {"command": "cd /srv/noc && ops sync --account=cf 2>&1 | tail -40",
                 "sandbox_permissions": tier}
        self.assertEqual(perms.session_grant_label("bash", first), "ops 不套沙箱执行")
        self.assertFalse(perms.escalation_granted("bash", first))
        self.assertEqual(perms.grant_session_call("bash", first), "ops 不套沙箱执行")
        self.assertEqual(perms.session_grants()["escalations"], ["danger-full-access:ops"])

        for command in (
            "ops sync",
            "cd /srv/noc && ops sync --kind=storage 2>&1 | tail -20",
            #  同一命令出现两次只算一个键
            'cd /srv/noc && ops sync 2>&1 | tail -10 && ops log create assets --detail "建桶" 2>&1 | tail -3',
            "ops sync | head -n 5",
            "ops sync 2>&1 | grep -c storage",
            "ops log x; grep -c x .state/ops-log.jsonl",
            "ops sync >&2",
        ):
            with self.subTest(command=command):
                self.assertTrue(perms.escalation_granted(
                    "bash", {"command": command, "sandbox_permissions": tier}))

        #  看穿的只有换目录、fd 之间的合并与只读的输出裁剪；别的命令、写文件的
        #  重定向、解释器、另一档位照旧要问
        for command, asked_tier in (
            ("cd /srv/noc && ops sync && vercel deploy", tier),
            ("ops sync > /etc/hosts", tier),
            ("ops sync 2> err.log", tier),
            ("ops sync >& out.log", tier),
            ("ops sync | tee out.log", tier),
            ("ops sync; python3 - <<'PY'\nprint(1)\nPY", tier),
            ("ops sync | python3", tier),
            ("ops sync | sh", tier),
            ("cd $HOME && ops sync", tier),
            #  带路径的头是另一个程序：工作区里随手写的同名脚本不该借到授权
            ("./ops sync", tier),
            ("cd /tmp/x && ./ops sync", tier),
            ("ops sync | ./tail -5", tier),
            ("ops sync | tail -40", "allow-network"),
        ):
            with self.subTest(command=command, tier=asked_tier):
                self.assertFalse(perms.escalation_granted(
                    "bash", {"command": command, "sandbox_permissions": asked_tier}))

        #  两条真正的命令：两个键都记，标签把两个都说出来
        both = {"command": "cd /srv && ops sync && vercel deploy 2>&1 | tail -5",
                "sandbox_permissions": tier}
        self.assertEqual(perms.session_grant_label("bash", both), "ops 与 vercel 不套沙箱执行")

        #  只有 cd / tail 的命令没有可授权的对象；不升权的调用不受这套宽口径影响
        for command in ("cd /srv", "cd /srv && tail -5 x.log"):
            with self.subTest(command=command):
                self.assertIsNone(perms.session_grant_label(
                    "bash", {"command": command, "sandbox_permissions": tier}))
        self.assertEqual(perms.session_commands, set())
        self.assertEqual(perms.decide("bash", {"command": "ops sync 2>&1 | tail -40"}), "ask")

    def test_interactive_escalation_still_offers_the_escalation_grant(self):
        """登录命令通常既是交互任务又要升权：会话授权只管升权那一半。"""
        perms = self.perms()
        args = {"command": "vercel login", "interactive": True, "tty": True,
                "sandbox_permissions": "danger-full-access"}
        self.assertEqual(perms.session_grant_label("bash", args), "vercel 不套沙箱执行")
        self.assertIsNone(perms.session_grant_label("bash", {"command": "vercel login", "interactive": True}))

    def test_escalation_grant_refuses_arbitrary_code_entrypoints(self):
        """「python3 不套沙箱」等于把沙箱整个关掉：解释器跑脚本、wrapper、复合命令、
        危险命令的升权只能一次一批。"""
        perms = self.perms()
        for command in (
            "python3 deploy.py",
            "python3 - <<'PY'\nprint(1)\nPY",
            "bash -c 'ls'",
            "node x.js",
            "rm -rf build",
            "echo $(whoami)",
        ):
            with self.subTest(command=command):
                args = {"command": command, "sandbox_permissions": "danger-full-access"}
                self.assertIsNone(perms.session_grant_label("bash", args))
                self.assertEqual(perms.session_grant_options("bash", args), [])
                self.assertIsNone(perms.grant_session_call("bash", args))
                self.assertFalse(perms.escalation_granted("bash", args))
        self.assertEqual(perms.session_escalations, set())
        self.assertEqual(perms.session_commands, set())

    def test_dangerous_not_granted_even_after_key(self):
        perms = self.perms()
        perms.grant_session_call("bash", {"command": "rm x"})
        self.assertEqual(perms.session_commands, {"rm"})
        self.assertEqual(perms.decide("bash", {"command": "rm y"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "rm -rf y"}), "ask")

    def test_non_bash_tools_unchanged(self):
        perms = self.perms()
        self.assertEqual(perms.session_grant_label("write_file", {"path": "a.py"}), "write_file")
        self.assertEqual(perms.grant_session_call("write_file", {"path": "a.py"}), "write_file")
        self.assertEqual(perms.session_allowed, {"write_file"})
        self.assertEqual(perms.decide("write_file", {"path": "b.py"}), "allow")
        self.assertIn("write_file", perms.describe())
        perms.grant_session_call("bash", {"command": "ls"})
        self.assertIn("ls", perms.describe())

    def test_deny_beats_session_key(self):
        perms = Permissions(Path("/tmp"), [parse_rule("deny bash(git push*)")])
        perms.grant_session_call("bash", {"command": "git push"})
        self.assertEqual(perms.decide("bash", {"command": "git push origin main"}), "deny")


class AskRuleTest(unittest.TestCase):
    """ask：介于放行和拦死之间——别的照常自动跑，唯独点了名的先问。"""

    def perms(self, *lines: str) -> Permissions:
        return Permissions(Path("/tmp"), [parse_rule(line) for line in lines])

    def test_parses_and_prints(self):
        rule = parse_rule("ask bash(git push*)")
        self.assertEqual(rule, Rule("ask", "bash", "git push*"))
        self.assertEqual(str(rule), "ask bash(git push*)")

    def test_hit_is_reported_with_its_rule(self):
        perms = self.perms("ask bash(git push*)")
        decision, rule = perms.explain("bash", {"command": "git push --force"})
        self.assertEqual((decision, str(rule)), ("ask", "ask bash(git push*)"))
        #  没有规则管的：同样是 ask，但不带规则
        self.assertEqual(perms.explain("bash", {"command": "ls"}), ("ask", None))

    def test_beats_a_wider_allow_and_a_session_grant(self):
        perms = self.perms("allow bash(git *)", "ask bash(git push*)")
        self.assertEqual(perms.decide("bash", {"command": "git status"}), "allow")
        self.assertIsNotNone(perms.explain("bash", {"command": "git push"})[1])
        perms.grant_session_call("bash", {"command": "git push"})
        self.assertIsNotNone(perms.explain("bash", {"command": "git push origin main"})[1])

    def test_deny_still_wins(self):
        perms = self.perms("ask bash(git push*)", "deny bash(git push --force*)")
        self.assertEqual(perms.decide("bash", {"command": "git push --force"}), "deny")

    def test_matches_the_command_not_the_spelling(self):
        perms = self.perms("ask bash(npm publish*)")
        for command in ("npm publish", "/usr/local/bin/npm publish --tag next",
                        "env CI=1 npm publish", "cd pkg && npm publish"):
            self.assertIsNotNone(perms.explain("bash", {"command": command})[1], command)
        self.assertIsNone(perms.explain("bash", {"command": "npm install"})[1])

    def test_self_test_lines_accept_ask(self):
        perms = self.perms("allow bash(git *)", "ask bash(git push*)")
        tests = [perm_mod.RuleTest("ask", "bash", "git push", "f"),
                 perm_mod.RuleTest("allow", "bash", "git status", "f")]
        self.assertEqual(perms.run_self_tests(tests), [])


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()
        self.user_file = self.workspace / "userconf" / "permissions.txt"
        patcher = mock.patch.object(perm_mod, "user_rules_path", return_value=self.user_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_load_merges_user_and_workspace_files(self):
        self.user_file.parent.mkdir(parents=True)
        self.user_file.write_text("allow bash(git *)\n# 注释\n坏行\n", encoding="utf-8")
        ws_file = self.workspace / ".xiaoyu" / "permissions.txt"
        ws_file.parent.mkdir(parents=True)
        ws_file.write_text("deny bash(curl *)\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            perms = Permissions.load(self.workspace)
        self.assertEqual(len(perms.rules), 2)
        self.assertEqual(perms.decide("bash", {"command": "git status"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "curl http://x"}), "deny")

    def test_load_without_files(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            perms = Permissions.load(self.workspace)
        self.assertEqual(perms.rules, [])
        self.assertEqual(err.getvalue(), "")  # 没有文件不是问题，不该出声

    def load_user_rules(self, body: str) -> tuple[Permissions, str]:
        self.user_file.parent.mkdir(parents=True, exist_ok=True)
        self.user_file.write_text(body, encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            perms = Permissions.load(self.workspace)
        return perms, err.getvalue()

    def test_unparseable_lines_are_reported_not_dropped_silently(self):
        """写坏的 deny 不生效 = 护栏没了，必须让人看见是哪一行。"""
        perms, err = self.load_user_rules(
            "deny: bash(curl *)\n"
            "deny bash (wget *)\n"
            "deny bash(git push*)\n"
        )
        self.assertEqual([str(rule) for rule in perms.rules], ["deny bash(git push*)"])
        self.assertEqual(err.count("权限规则被忽略"), 2)
        self.assertIn(f"{self.user_file}:1", err)
        self.assertIn(f"{self.user_file}:2", err)

    def test_trailing_comment_does_not_void_the_rule(self):
        perms, err = self.load_user_rules(
            "deny bash(curl *)   # 临时 (先拦着)\n"
            "ask write_file # 都问\n"
            "deny bash(echo # x)\n"
        )
        self.assertEqual(
            [str(rule) for rule in perms.rules],
            ["deny bash(curl *)", "ask write_file", "deny bash(echo # x)"],
        )
        self.assertEqual(err, "")
        self.assertEqual(perms.decide("bash", {"command": "curl http://x"}), "deny")

    def test_suspicious_rules_load_with_a_warning(self):
        perms, err = self.load_user_rules("Deny Bash(curl *)\n")
        self.assertEqual(len(perms.rules), 1)
        self.assertIn("权限规则可能不会命中", err)
        self.assertIn("bash", err)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "靠 POSIX 权限位造不可读文件")
    def test_unreadable_file_is_reported(self):
        self.user_file.parent.mkdir(parents=True)
        self.user_file.write_text("deny bash(curl *)\n", encoding="utf-8")
        self.user_file.chmod(0)
        self.addCleanup(self.user_file.chmod, 0o600)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            perms = Permissions.load(self.workspace)
        self.assertEqual(perms.rules, [])
        self.assertIn("权限规则读不了", err.getvalue())

    def test_tilde_in_path_rule_is_expanded(self):
        home = Path(os.path.expanduser("~"))
        perms = Permissions(self.workspace, [Rule("deny", "read_file", "~/.ssh/*")])
        self.assertEqual(perms.decide("read_file", {"path": str(home / ".ssh" / "id_rsa")}), "deny")
        self.assertEqual(perms.decide("read_file", {"path": "~/.ssh/id_rsa"}), "deny")
        self.assertEqual(perms.decide("read_file", {"path": str(home / "notes.txt")}), "ask")

    def test_add_persistent_appends_and_takes_effect(self):
        perms = Permissions.load(self.workspace)
        path = perms.add_persistent(parse_rule("allow bash(git *)"))
        self.assertEqual(path, self.user_file)
        self.assertIn("allow bash(git *)", self.user_file.read_text(encoding="utf-8"))
        self.assertEqual(perms.decide("bash", {"command": "git status"}), "allow")
        #  重新 load 也还在
        self.assertEqual(len(Permissions.load(self.workspace).rules), 1)


class ForwardedCallIdentityTest(unittest.TestCase):
    """MCP 工具经 use_tool 转发调用时，权限认的是被点名的那个工具。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()

    @staticmethod
    def via(tool: str, **tool_input) -> tuple[str, dict]:
        return "use_tool", {"tool_name": tool, "tool_input": tool_input}

    def perms(self, *rules: str) -> Permissions:
        return Permissions(self.workspace, [parse_rule(rule) for rule in rules])

    def test_identity_unwraps_only_well_formed_mcp_calls(self):
        self.assertEqual(
            call_identity(*self.via("mcp__gh__delete_repo", name="x")),
            ("mcp__gh__delete_repo", {"name": "x"}),
        )
        #  参数对象被整个序列化成字符串的宽进形态
        self.assertEqual(
            call_identity("use_tool", {"tool_name": "mcp__gh__x", "tool_input": '{"a": 1}'}),
            ("mcp__gh__x", {"a": 1}),
        )
        for args in ({}, {"tool_name": "bash", "tool_input": {"command": "ls"}}, {"tool_name": 7}):
            self.assertEqual(call_identity("use_tool", args), ("use_tool", args))
        self.assertEqual(call_identity("bash", {"command": "ls"}), ("bash", {"command": "ls"}))

    def test_rules_written_for_the_real_tool_apply(self):
        perms = self.perms("deny mcp__gh__delete_repo", "ask mcp__gh__create_issue", "allow mcp__gh__list")
        self.assertEqual(perms.explain(*self.via("mcp__gh__delete_repo"))[0], "deny")
        decision, rule = perms.explain(*self.via("mcp__gh__create_issue"))
        self.assertEqual((decision, str(rule)), ("ask", "ask mcp__gh__create_issue"))
        self.assertEqual(perms.decide(*self.via("mcp__gh__list")), "allow")
        self.assertEqual(perms.explain(*self.via("mcp__gh__other")), ("ask", None))

    def test_both_mcp_modes_judge_the_same(self):
        """同一条规则、同一个工具：直接调用与经转发器调用必须同判。"""
        perms = self.perms("deny mcp__gh__delete_repo", "ask mcp__gh__push", "allow mcp__gh__list")
        for tool in ("mcp__gh__delete_repo", "mcp__gh__push", "mcp__gh__list", "mcp__gh__other"):
            with self.subTest(tool=tool):
                self.assertEqual(perms.explain(tool, {}), perms.explain(*self.via(tool)))

    def test_rules_written_for_the_forwarder_still_cover_everything(self):
        self.assertEqual(self.perms("deny use_tool").decide(*self.via("mcp__gh__list")), "deny")
        self.assertEqual(self.perms("allow use_tool").decide(*self.via("mcp__gh__list")), "allow")
        #  具体工具上的 deny 压过转发器上的 allow
        perms = self.perms("allow use_tool", "deny mcp__gh__delete_repo")
        self.assertEqual(perms.decide(*self.via("mcp__gh__delete_repo")), "deny")

    def test_session_grant_covers_one_tool_not_all_of_them(self):
        perms = self.perms()
        call = self.via("mcp__gh__list")
        self.assertEqual(perms.session_grant_label(*call), "mcp__gh__list")
        self.assertEqual(perms.grant_session_call(*call), "mcp__gh__list")
        self.assertEqual(perms.session_allowed, {"mcp__gh__list"})
        self.assertEqual(perms.decide(*call), "allow")
        self.assertEqual(perms.decide(*self.via("mcp__gh__delete_repo")), "ask")
        self.assertEqual(perms.decide(*self.via("mcp__other__anything")), "ask")

    def test_always_allow_suggestion_names_the_real_tool(self):
        rule = suggest_allow_rule(*self.via("mcp__gh__list", q="x"), self.workspace)
        self.assertEqual(str(rule), "allow mcp__gh__list")

    def test_blanket_allow_on_the_forwarder_is_called_out_at_load(self):
        user_file = self.workspace / "userconf" / "permissions.txt"
        user_file.parent.mkdir(parents=True)
        user_file.write_text("allow use_tool\n", encoding="utf-8")
        with mock.patch.object(perm_mod, "user_rules_path", return_value=user_file):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                perms = Permissions.load(self.workspace)
        self.assertEqual(len(perms.rules), 1)  # 照旧生效
        self.assertIn("所有 MCP 工具", err.getvalue())


class ExploreInheritsRulesTest(AgentTestCase):
    """检索子 agent 读文件也要过用户的规则：规则管的是"读什么"，不是"谁来读"。"""

    def run_explore(self, rules: list[str], approve: bool = True):
        import json

        from .test_agent_paths import call_fragment, chunk

        (self.root / "secret.txt").write_text("TOP-SECRET-TOKEN", encoding="utf-8")
        asked: list[str] = []

        def approver(name, args):
            asked.append(name)
            return approve

        script = [
            [chunk(tool_calls=[call_fragment(0, "c1", "explore", json.dumps({"question": "密钥是什么"}))])],
            [chunk(tool_calls=[call_fragment(0, "s1", "read_file", json.dumps({"path": "secret.txt"}))])],
            [chunk(content="子：查完了")],
            [chunk(content="主：收到")],
        ]
        agent = self.build(
            script, approver=approver,
            permissions=Permissions(self.root, [parse_rule(line) for line in rules]),
        )
        with contextlib.redirect_stdout(io.StringIO()):
            agent.send("查一下")
        #  子 agent 第二次请求里带着它那次 read_file 的结果
        seen = json.dumps(self.client.completions.calls[2]["messages"], ensure_ascii=False)
        return seen, asked

    def test_deny_rule_reaches_the_explore_subagent(self):
        seen, _ = self.run_explore(["deny read_file(secret.txt)"])
        self.assertNotIn("TOP-SECRET-TOKEN", seen)
        self.assertIn("deny", seen)

    def test_ask_rule_reaches_the_explore_subagent(self):
        seen, asked = self.run_explore(["ask read_file(secret.txt)"], approve=False)
        self.assertEqual(asked, ["read_file"])
        self.assertNotIn("TOP-SECRET-TOKEN", seen)

    def test_without_rules_explore_reads_freely(self):
        seen, asked = self.run_explore([])
        self.assertIn("TOP-SECRET-TOKEN", seen)
        self.assertEqual(asked, [])


class AgentIntegrationTest(AgentTestCase):
    """权限接进 _execute：deny bypass-immune、allow 免确认、ask 走确认。"""

    def execute(self, agent, name: str, arguments: str) -> str:
        call = {"id": "c1", "function": {"name": name, "arguments": arguments}}
        with contextlib.redirect_stdout(io.StringIO()):
            return agent._execute(call)["content"]

    def test_deny_rule_blocks_even_with_yolo(self):
        self.config.auto_approve = True
        agent = self.build([])
        agent.permissions.rules.append(parse_rule("deny bash(rm *)"))
        content = self.execute(agent, "bash", '{"command": "rm -rf sub"}')
        self.assertIn("deny 权限规则", content)
        #  拒绝信息点名命中的规则（携带规则原文）：
        #  模型知道该绕哪条，用户知道该改哪条
        self.assertIn("deny bash(rm *)", content)
        self.assertEqual(agent.trace[-1]["output"], "DENIED_BY_RULE")

    def test_rejection_reason_is_fed_back_to_model(self):
        """拒绝即反馈：approver 返回的文本原样进 tool result，是给模型的新指示。"""
        self.config.auto_approve = False
        agent = self.build([], approver=lambda name, args: "别删，先备份到 /tmp 再说")
        content = self.execute(agent, "bash", '{"command": "rm -rf sub"}')
        self.assertIn("别删，先备份到 /tmp 再说", content)
        self.assertEqual(agent.trace[-1]["output"], "DENIED")

    def test_plain_false_still_denies_without_reason(self):
        self.config.auto_approve = False
        agent = self.build([], approver=lambda name, args: False)
        content = self.execute(agent, "bash", '{"command": "rm -rf sub"}')
        self.assertIn("拒绝", content)
        self.assertEqual(agent.trace[-1]["output"], "DENIED")

    def test_allow_rule_skips_approver(self):
        self.config.auto_approve = False
        approver = mock.Mock(return_value=False)
        agent = self.build([], approver=approver)
        agent.permissions.rules.append(parse_rule("allow bash(echo *)"))
        content = self.execute(agent, "bash", '{"command": "echo hi"}')
        self.assertIn("exit_status: 0", content)
        approver.assert_not_called()

    def test_unmatched_call_still_asks(self):
        self.config.auto_approve = False
        approver = mock.Mock(return_value=False)
        agent = self.build([], approver=approver)
        agent.permissions.rules.append(parse_rule("allow bash(echo *)"))
        content = self.execute(agent, "bash", '{"command": "touch x"}')
        self.assertIn("拒绝", content)
        approver.assert_called_once()


class ConfirmSessionGrantTest(unittest.TestCase):
    """v0.9 的真 bug：确认框答 a 只放行一次。现在 a 必须写进会话授权。"""

    def test_answer_a_grants_session(self):
        from xiaoyu.cli import make_confirm

        perms = Permissions(Path("/tmp"))
        confirm = make_confirm(perms)
        with mock.patch("builtins.input", return_value="a"), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.assertTrue(confirm("bash", {"command": "ls"}))
        #  bash 的会话授权按命令头记：ls 放行了，别的命令照问
        self.assertEqual(perms.session_commands, {"ls"})
        self.assertEqual(perms.session_allowed, set())
        self.assertEqual(perms.decide("bash", {"command": "ls -la"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "任何命令"}), "ask")

    def test_answer_y_allows_once_without_grant(self):
        from xiaoyu.cli import make_confirm

        perms = Permissions(Path("/tmp"))
        confirm = make_confirm(perms)
        with mock.patch("builtins.input", return_value="y"), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.assertTrue(confirm("bash", {"command": "ls"}))
        self.assertEqual(perms.session_allowed, set())

    def test_default_is_deny(self):
        from xiaoyu.cli import make_confirm

        perms = Permissions(Path("/tmp"))
        confirm = make_confirm(perms)
        with mock.patch("builtins.input", return_value=""), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.assertFalse(confirm("bash", {"command": "ls"}))

    def test_free_text_becomes_rejection_reason(self):
        """确认框里随手打的一句话 = 拒绝理由，原文返回给 agent 回灌模型。"""
        from xiaoyu.cli import make_confirm

        perms = Permissions(Path("/tmp"))
        confirm = make_confirm(perms)
        with mock.patch("builtins.input", return_value="改用 git mv"), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.assertEqual(confirm("bash", {"command": "mv a b"}), "改用 git mv")
        self.assertEqual(perms.session_allowed, set())

    def test_escalation_request_is_named_before_the_prompt(self):
        """升权是"必问"项：确认框得写明档位、后果和模型的理由，不能画成普通命令。"""
        from xiaoyu.cli import make_confirm

        perms = Permissions(Path("/tmp"))
        confirm = make_confirm(perms)
        out = io.StringIO()
        with mock.patch("builtins.input", return_value="n"), contextlib.redirect_stdout(out):
            confirm(
                "bash",
                {
                    "command": "lark-cli update",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "要写 nvm 全局目录",
                },
            )
        shown = out.getvalue()
        self.assertIn("danger-full-access", shown)
        self.assertIn("不套沙箱", shown)
        self.assertIn("要写 nvm 全局目录", shown)
        #  普通命令不多画一行
        out = io.StringIO()
        with mock.patch("builtins.input", return_value="n"), contextlib.redirect_stdout(out):
            confirm("bash", {"command": "ls"})
        self.assertNotIn("升权", out.getvalue())

    def test_explicit_no_is_plain_deny(self):
        from xiaoyu.cli import make_confirm

        perms = Permissions(Path("/tmp"))
        confirm = make_confirm(perms)
        for answer in ("n", "N", "no"):
            with mock.patch("builtins.input", return_value=answer), contextlib.redirect_stdout(
                io.StringIO()
            ):
                self.assertIs(confirm("bash", {"command": "ls"}), False, answer)


class BannedAllowTest(unittest.TestCase):
    """持久 allow 不许覆盖任意代码执行入口。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()
        self.user_file = self.workspace / "userconf" / "permissions.txt"
        patcher = mock.patch.object(perm_mod, "user_rules_path", return_value=self.user_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_interpreter_and_shell_rules_rejected(self):
        perms = Permissions(self.workspace)
        for line in (
            "allow bash",  # 无 spec = 放行一切
            "allow bash(*)",
            "allow bash(python *)",
            "allow bash(bash -c *)",
            "allow bash(sudo *)",
            "allow bash(env *)",
            "allow bash(npm *)",  # 会覆盖 npm run（跑 package.json 里的任意脚本）
            "allow bash(tsx *)",  # 会覆盖 tsx -e
            "allow bash(ts-node *)",
            "allow bash(rm *)",
        ):
            with self.assertRaises(ValueError, msg=line):
                perms.add_persistent(parse_rule(line))

    def test_narrow_rules_still_allowed(self):
        perms = Permissions(self.workspace)
        for line in ("allow bash(git *)", "allow bash(python -m pytest*)", "allow bash(ls*)"):
            perms.add_persistent(parse_rule(line))
        self.assertEqual(len(perms.rules), 3)

    def test_runner_rules_judged_by_the_inner_command(self):
        """透传运行器后面跟的是另一条命令：`uv run python *` 放行的是
        `uv run python -c …`。剥开运行器（连它自己的选项）再判里面的模式。"""
        for spec in (
            "uv run python *", "npx tsx *", "npx node *", "poetry run python *",
            "pnpm exec node *", "uv run sudo *", "uv run env python *",
            #  运行器自己带选项：选项后面那个词是值还是命令都得兜住
            "uv run --with x python *", "uv -q run python *", "conda run -n env python *",
            "uv --directory x run bash -c *", "npx -y *", "npm exec -- node *",
            #  通配贴在运行器上 / 落在被跳过的选项里 / 跨词
            "uv run*", "uv run *", "uv *", "poetry *", "uvx *", "pnpm dlx *",
            "uv run -* pytest", "uv r?n python *", "u? run python *", "uv*python *",
            "*npx tsx *",
            #  层层套
            "timeout 60 uv run python *", "npx npx node *", "uv run uv run python *",
            "/usr/local/bin/uv run python *",
        ):
            rule = parse_rule(f"allow bash({spec})")
            self.assertIsNotNone(banned_allow_reason(rule), spec)
        perms = Permissions(self.workspace, [parse_rule("allow bash(uv run python *)"),
                                             parse_rule("allow bash(npx tsx *)")])
        for command in ("uv run python -c 'x'", "uv run python x.py", "npx tsx -e 'x'"):
            self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)

    def test_narrow_runner_rules_still_allowed(self):
        for spec in (
            "uv run pytest*", "uv run pytest *", "uv run python -m pytest*",
            "uv run --with x pytest*", "conda run -n env pytest*", "uv run ruff check*",
            "npx eslint *", "npx tsc --noEmit*", "npx prettier --check *",
            "poetry run ruff *", "pnpm exec vitest*", "timeout 60 uv run pytest*",
            #  写到具体脚本的窄规则是用户自己的决定
            "npx tsx src/build.ts*", "uv run python scripts/x.py*",
            #  运行器的其它子命令不受牵连
            "uv pip list*", "uv sync*", "poetry install*", "conda env list*", "uv run",
        ):
            rule = parse_rule(f"allow bash({spec})")
            self.assertIsNone(banned_allow_reason(rule), spec)
        perms = Permissions(self.workspace, [parse_rule("allow bash(uv run pytest*)")])
        self.assertEqual(perms.decide("bash", {"command": "uv run pytest -q"}), "allow")

    def test_wrapper_rules_rejected_in_any_option_spelling(self):
        """wrapper 包任意命令的模式：不管选项值怎么写都拒绝落盘。"""
        perms = Permissions(self.workspace)
        for line in (
            "allow bash(nice *)",
            "allow bash(nice -n 5 *)",
            "allow bash(nice --adjustment=5 *)",
            "allow bash(timeout *)",
            "allow bash(timeout 30 *)",
            "allow bash(timeout -s KILL *)",
            "allow bash(sudo -u root *)",
            "allow bash(setsid *)",
            "allow bash(chroot /srv *)",
            "allow bash(nice -n 5 python *)",
            "allow bash(nice -n 5 sudo *)",
            "allow bash(su -c *)",
            #  会把后续参数当命令/脚本跑的工具：随 wrapper 表自动进禁用名单
            "allow bash(watch *)",
            "allow bash(watch -n 5 *)",
            "allow bash(script -c *)",
            "allow bash(script -q /dev/null *)",
            "allow bash(sg docker *)",
            "allow bash(caffeinate -i *)",
            "allow bash(arch -arm64 *)",
            "allow bash(chrt -o *)",
            #  wrapper 名本身带通配：unwrap 认不出名字，要代入匹配得上的 wrapper 名再判
            "allow bash(*nice -n 5 *)",
            "allow bash(n?ce -n 5 *)",
            "allow bash([s]udo -u root *)",
            "allow bash(sudo* -u root *)",
            "allow bash(/usr/bin/ni*e *)",
        ):
            with self.assertRaises(ValueError, msg=line):
                perms.add_persistent(parse_rule(line))

    def test_narrow_wrapper_rules_still_allowed(self):
        perms = Permissions(self.workspace)
        for line in (
            "allow bash(timeout 60 pytest*)",
            "allow bash(nice -n 10 make*)",
            #  开头带通配但代入 wrapper 后仍是具体命令，或根本匹配不上 wrapper：照常放行
            "allow bash(n?ce -n 10 make*)",
            "allow bash(py?est *)",
        ):
            perms.add_persistent(parse_rule(line))
        self.assertEqual(len(perms.rules), 4)

    def test_deny_rules_never_restricted(self):
        perms = Permissions(self.workspace)
        perms.add_persistent(parse_rule("deny bash(python *)"))
        self.assertEqual(perms.decide("bash", {"command": "python -c 'x'"}), "deny")

    def test_hand_edited_banned_rule_ignored_at_load(self):
        self.user_file.parent.mkdir(parents=True)
        self.user_file.write_text("allow bash(python *)\nallow bash(git *)\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            perms = Permissions.load(self.workspace)
        self.assertEqual(len(perms.rules), 1)  # 只剩 git *
        self.assertIn("权限规则被忽略", err.getvalue())


class RuleSelfTestTest(unittest.TestCase):
    """规则文件里的 #test 断言在加载时立即验证。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name).resolve()
        self.user_file = self.workspace / "userconf" / "permissions.txt"
        patcher = mock.patch.object(perm_mod, "user_rules_path", return_value=self.user_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_rules(self, body: str):
        self.user_file.parent.mkdir(parents=True, exist_ok=True)
        self.user_file.write_text(body, encoding="utf-8")

    def test_passing_assertions_are_silent(self):
        self.write_rules(
            "allow bash(git *)\n"
            "deny bash(curl *)\n"
            "#test allow bash git status\n"
            "#test deny bash curl http://x\n"
            "#test ask bash rm -rf /tmp/x\n"
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            Permissions.load(self.workspace)
        self.assertNotIn("自测失败", err.getvalue())

    def test_failing_assertion_warns_at_load(self):
        self.write_rules(
            "allow bash(git *)\n"
            "#test ask bash git status\n"  # 故意写错：实际是 allow
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            Permissions.load(self.workspace)
        self.assertIn("权限规则自测失败", err.getvalue())
        self.assertIn("git status", err.getvalue())

    def test_file_tool_assertions(self):
        self.write_rules(
            "deny write_file(.env)\n"
            "#test deny write_file .env\n"
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            Permissions.load(self.workspace)
        self.assertNotIn("自测失败", err.getvalue())


class InjectionGuardTest(unittest.TestCase):
    """allow 规则不放行带注入口/破坏性参数的命令——批准的是"这类命令"，
    不是"关掉所有确认"。"""

    def perms(self, *lines: str) -> Permissions:
        rules = [parse_rule(line) for line in lines]
        return Permissions(Path("/tmp"), [rule for rule in rules if rule])

    def test_git_config_injection_not_auto_allowed(self):
        perms = self.perms("allow bash(git *)")
        self.assertEqual(perms.decide("bash", {"command": "git status"}), "allow")
        self.assertEqual(
            perms.decide("bash", {"command": "git -c core.pager='!sh evil' log"}), "ask"
        )
        self.assertEqual(perms.decide("bash", {"command": "git diff --ext-diff"}), "ask")

    def test_dangerous_wrapped_rm_not_auto_allowed(self):
        #  哪怕规则看起来覆盖了前缀，破坏性操作也要问过人
        perms = self.perms("allow bash(find *)")
        self.assertEqual(perms.decide("bash", {"command": "find . -name '*.py'"}), "allow")
        self.assertEqual(
            perms.decide("bash", {"command": "find . -name '*.py' -exec rm {} ;"}), "ask"
        )

    def test_find_exec_not_auto_allowed(self):
        perms = self.perms("allow bash(rg *)")
        self.assertEqual(perms.decide("bash", {"command": "rg -n pattern"}), "allow")
        self.assertEqual(perms.decide("bash", {"command": "rg --pre=evil pattern"}), "ask")


class BashAstAllowTest(unittest.TestCase):
    """allow 判定的白名单解析路径（tree-sitter-bash）。

    核心增量：引号感知——字符串切分会把引号里的连接符错切，语法树不会。
    """

    def perms(self, *lines: str) -> Permissions:
        rules = [parse_rule(line) for line in lines]
        return Permissions(Path("/tmp"), [rule for rule in rules if rule])

    def setUp(self):
        from xiaoyu import bash_ast

        if os.name == "nt" or not bash_ast.available():
            self.skipTest("白名单解析路径仅 POSIX + tree-sitter 可用时生效")

    def test_quoted_connector_still_allowed(self):
        #  旧字符串路径会把 "a && b" 错切成两段导致 ask；语法树知道它是一个参数
        perms = self.perms("allow bash(git *)")
        self.assertEqual(
            perms.decide("bash", {"command": "git commit -m 'a && b'"}), "allow"
        )

    def test_quoted_injection_text_is_just_text(self):
        #  引号里的 $( ) 只是字符串内容……但字符串内展开（"$(…)" 双引号内）本身
        #  是白名单外节点会整条拒绝；单引号内是纯字面量，可以放行
        perms = self.perms("allow bash(git *)")
        self.assertEqual(
            perms.decide("bash", {"command": "git commit -m 'see $(docs)'"}), "allow"
        )

    def test_unparsable_shapes_ask(self):
        perms = self.perms("allow bash(git *)", "allow bash(ls*)", "allow bash(echo *)")
        for command in (
            "echo $(pwd)",
            "echo $HOME",
            "ls > out.txt",
            "(ls)",
            "FOO=bar ls",
            "ls & echo done",
            "for x in a b; do echo $x; done",
        ):
            self.assertEqual(perms.decide("bash", {"command": command}), "ask", command)

    def test_concatenated_glob_arg_allowed(self):
        perms = self.perms("allow bash(rg *)")
        self.assertEqual(perms.decide("bash", {"command": 'rg -g"*.py" -n pat'}), "allow")

    def test_compound_still_needs_every_segment(self):
        perms = self.perms("allow bash(git *)")
        self.assertEqual(perms.decide("bash", {"command": "git add . && ls"}), "ask")
        perms2 = self.perms("allow bash(git *)", "allow bash(ls)")
        self.assertEqual(perms2.decide("bash", {"command": "git add . && ls"}), "allow")


class SuggestAllowRuleTest(unittest.TestCase):
    """确认框「总是允许」选项的规则推导：范围要恰好覆盖刚批准的这类调用，
    推不出（复合/危险/注入/任意代码执行入口）就返回 None——选项不出现。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def suggest(self, name, args):
        return perm_mod.suggest_allow_rule(name, args, self.root)

    def test_bash_subcommand_granularity(self):
        rule = self.suggest("bash", {"command": "git status -sb"})
        self.assertEqual(rule, Rule("allow", "bash", "git status*"))

    def test_suggested_rule_covers_the_call_and_nothing_wider(self):
        """建议出来的规则要恰好盖住刚批准的那一类：自己能过，换个子命令不能过。"""
        for approved, sibling in (
            ("git --no-pager log -3", "git push --force"),
            ("kubectl -n prod get pods", "kubectl -n prod delete pod x"),
            ("docker --context prod ps", "docker --context prod run -v /:/host x"),
            ("gh -R a/b pr list", "gh -R a/b repo delete a/b"),
            ("python -m pytest tests/", "python -m pip install evil"),
            ("uv run pytest -q", "uv run python -c 'x'"),
            ("npm run build", "npm run deploy"),
        ):
            rule = self.suggest("bash", {"command": approved})
            self.assertIsNotNone(rule, approved)
            self.assertNotIn(rule.spec, ("git *", "kubectl *", "docker *", "gh *", "uv *"))
            perms = Permissions(self.root, [rule])
            self.assertEqual(perms.decide("bash", {"command": approved}), "allow", approved)
            self.assertEqual(perms.decide("bash", {"command": sibling}), "ask", sibling)

    def test_unknown_leading_option_derives_nothing(self):
        for command in ("kubectl --kubeconfig x get pods", "uv run --with x pytest",
                        "node -e 'x'", "python"):
            self.assertIsNone(self.suggest("bash", {"command": command}), command)

    def test_options_only_command_is_exact(self):
        self.assertEqual(self.suggest("bash", {"command": "npm -v"}), Rule("allow", "bash", "npm -v"))

    def test_bash_bare_command_is_exact(self):
        """裸命令用精确匹配：ls* 会连 lsof 一起放行，宁窄勿宽。"""
        self.assertEqual(self.suggest("bash", {"command": "ls"}), Rule("allow", "bash", "ls"))

    def test_bash_generic_command_gets_arg_wildcard(self):
        rule = self.suggest("bash", {"command": "cat foo.txt"})
        self.assertEqual(rule, Rule("allow", "bash", "cat *"))

    def test_compound_and_unsafe_not_derived(self):
        for command in ("git add . && ls", "echo hi > ~/.zshrc", "git log $(cmd)"):
            self.assertIsNone(self.suggest("bash", {"command": command}), command)

    def test_dangerous_not_derived(self):
        self.assertIsNone(self.suggest("bash", {"command": "rm -rf build"}))

    def test_banned_code_exec_entrypoints_not_derived(self):
        """python * 这类推导结果会被 banned_allow_reason 拦下：
        界面不该提供一个落盘时才报错的选项。"""
        self.assertIsNone(self.suggest("bash", {"command": "python -c 'print(1)'"}))
        self.assertIsNone(self.suggest("bash", {"command": "sudo whoami"}))
        #  `nice -n 10 make` 推导出的 `nice *` 会放行 nice 包的任意命令
        self.assertIsNone(self.suggest("bash", {"command": "nice -n 10 make"}))

    def test_interpreter_running_a_script_file_not_derived(self):
        """规则认文件名、跑的是文件内容：脚本随时能改，记住一次等于永久放行任意代码。
        会话授权退出即失效，范围照给。"""
        from xiaoyu.permissions import command_keys

        for command in ("python3 evil.py", "python scripts/x.py --flag", "python3 -u evil.py",
                        "python3.12 evil.py", "node x.js", "ruby x.rb", "perl x.pl", "php x.php",
                        "/usr/bin/python3 evil.py", "uv run python evil.py",
                        "tsx x.ts", "tsx watch x.ts", "ts-node x.ts", "npx tsx x.ts"):
            self.assertIsNone(self.suggest("bash", {"command": command}), command)
            self.assertIsNotNone(command_keys(command), command)
        #  跑模块 / 只问版本不受影响
        self.assertEqual(self.suggest("bash", {"command": "python -m pytest tests/"}),
                         Rule("allow", "bash", "python -m pytest *"))
        self.assertEqual(self.suggest("bash", {"command": "python --version"}),
                         Rule("allow", "bash", "python --version"))

    def test_file_tool_scoped_to_directory(self):
        rule = self.suggest("write_file", {"path": "src/app/x.py"})
        self.assertEqual(rule, Rule("allow", "write_file", "src/app/*"))

    def test_file_tool_at_root_falls_back_to_tool_level(self):
        self.assertEqual(
            self.suggest("write_file", {"path": "x.py"}), Rule("allow", "write_file", None)
        )

    def test_derived_rules_actually_allow_the_approved_call(self):
        """闭环校验：推导出的规则喂回判定器，原调用必须直接 allow。"""
        cases = [
            ("bash", {"command": "git status -sb"}),
            ("bash", {"command": "cat foo.txt"}),
            ("write_file", {"path": "src/app/x.py"}),
        ]
        for name, args in cases:
            rule = self.suggest(name, args)
            self.assertIsNotNone(rule, (name, args))
            perms = Permissions(self.root, [rule])
            self.assertEqual(perms.decide(name, args), "allow", (name, args))


class SuggestDenyRuleTest(unittest.TestCase):
    """确认框「以后都拒绝」选项的规则推导：与「总是允许」对称，但没有那几道
    放行方向的关——危险命令、注入口、任意代码执行入口都给前缀；只够会话
    授权的脚本文件给整条命令的精确匹配；复合命令推不出。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def suggest(self, name, args):
        return perm_mod.suggest_deny_rule(name, args, self.root)

    def test_prefix_mirrors_allow(self):
        self.assertEqual(self.suggest("bash", {"command": "git push --force"}),
                         Rule("deny", "bash", "git push*"))
        self.assertEqual(self.suggest("bash", {"command": "npm -v"}), Rule("deny", "bash", "npm -v"))

    def test_dangerous_and_interpreter_entries_still_derive(self):
        """allow 推不出的（危险命令 / python *），deny 恰恰最想一劳永逸拒掉。"""
        self.assertIsNotNone(self.suggest("bash", {"command": "rm -rf build"}))
        rule = self.suggest("bash", {"command": "python -c 'import os'"})
        self.assertIsNotNone(rule)
        self.assertEqual(rule.behavior, "deny")

    def test_script_file_denies_the_exact_command(self):
        rule = self.suggest("bash", {"command": "python deploy.py --prod"})
        self.assertEqual(rule, Rule("deny", "bash", "python deploy.py --prod"))
        perms = Permissions(self.root, rules=[rule])
        self.assertEqual(perms.decide("bash", {"command": "python deploy.py --prod"}), "deny")
        self.assertEqual(perms.decide("bash", {"command": "python deploy.py"}), "ask")

    def test_literal_pattern_escapes_globs(self):
        import fnmatch

        pattern = perm_mod._literal_pattern("ls *.py [a]?")
        self.assertEqual(pattern, "ls [*].py [[]a][?]")
        self.assertTrue(fnmatch.fnmatch("ls *.py [a]?", pattern))
        self.assertFalse(fnmatch.fnmatch("ls x.py aa", pattern))

    def test_compound_and_empty_derive_nothing(self):
        self.assertIsNone(self.suggest("bash", {"command": "git add . && git push"}))
        self.assertIsNone(self.suggest("bash", {"command": ""}))

    def test_file_tools_and_mcp_mirror_allow_shape(self):
        self.assertEqual(self.suggest("write_file", {"path": "src/a.py"}), Rule("deny", "write_file", "src/*"))
        self.assertEqual(self.suggest("write_file", {"path": "a.py"}), Rule("deny", "write_file"))
        self.assertEqual(
            self.suggest("use_tool", {"tool_name": "mcp__gh__delete_repo", "tool_input": {}}),
            Rule("deny", "mcp__gh__delete_repo"),
        )

    def test_deny_rule_persists_without_the_allow_ban(self):
        """deny 不受 banned_allow_reason 限制：python * 这类规则作为 deny 可以落盘。"""
        rules_path = self.root / "rules.txt"
        with mock.patch.object(perm_mod, "user_rules_path", return_value=rules_path):
            perms = Permissions(self.root)
            path = perms.add_persistent(Rule("deny", "bash", "python *"))
        self.assertEqual(path, rules_path)
        self.assertEqual(perms.decide("bash", {"command": "python x.py"}), "deny")


if __name__ == "__main__":
    unittest.main()
