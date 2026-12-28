"""只读工具（grep / list_files）与 explore 子 agent 的隔离约束测试。不打网络。"""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu.config import Config
from xiaoyu.tools import Toolbox, _locate_grep


class ReadonlyToolsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.config = Config(base_url="x", model="x", workspace=self.root, enable_plugins=False)
        self.box = Toolbox(self.config)

        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "core.py").write_text(
            "def fetch_user(uid):\n    return uid\n\n\nTIMEOUT = 30\n", encoding="utf-8"
        )
        (self.root / "pkg" / "api.py").write_text(
            "from pkg.core import fetch_user\n\n\ndef view():\n    return fetch_user(1)\n",
            encoding="utf-8",
        )
        (self.root / "notes.md").write_text("fetch_user 是入口\n", encoding="utf-8")
        #  噪声目录：必须被跳过
        noise = self.root / "node_modules" / "junk"
        noise.mkdir(parents=True)
        (noise / "index.js").write_text("fetch_user();\n", encoding="utf-8")
        cache = self.root / "__pycache__"
        cache.mkdir()
        (cache / "core.pyc").write_text("fetch_user\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()


class TestGrep(ReadonlyToolsTestCase):
    def test_finds_matches_with_line_numbers(self) -> None:
        result = self.box.run("grep", {"pattern": "def fetch_user"})
        self.assertIn("pkg/core.py:1", result)

    def test_skips_noise_directories(self) -> None:
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertNotIn("node_modules", result)
        self.assertNotIn("__pycache__", result)

    def test_glob_filter(self) -> None:
        result = self.box.run("grep", {"pattern": "fetch_user", "glob": "*.md"})
        self.assertIn("notes.md", result)
        self.assertNotIn("core.py", result)

    def test_no_match_is_not_an_error(self) -> None:
        result = self.box.run("grep", {"pattern": "绝对不存在的符号XYZ"})
        self.assertIn("没有匹配", result)
        self.assertFalse(result.startswith("ERROR"))

    def test_paths_are_workspace_relative(self) -> None:
        result = self.box.run("grep", {"pattern": "TIMEOUT"})
        self.assertNotIn(str(self.root), result)

    def test_max_matches_truncates(self) -> None:
        (self.root / "many.py").write_text("x = 1\n" * 50, encoding="utf-8")
        result = self.box.run("grep", {"pattern": "x = 1", "max_matches": 5})
        self.assertIn("未显示", result)


class TestGrepWithoutRipgrep(ReadonlyToolsTestCase):
    """模拟 Windows：机器上既没有 rg 也没有 grep.exe。

    以前这条路直接抛 [WinError 2] 变成 `ERROR: 无法搜索`，模型每搜一次白烧一轮，
    只能退化成一个个 read_file——explore 的 12 轮上限就是这么烧光的。
    """

    def setUp(self) -> None:
        super().setUp()
        #  两条都要掐死：which 挡掉 rg，_locate_grep 挡掉 grep。只 patch which
        #  是不够的——真在 Windows 上跑时 _locate_grep 会探到 runner/开发机预装的
        #  Git 自带 grep，这组用例就悄悄测了另一条分支（CI 上真这么翻过车）。
        for target, value in (
            ("xiaoyu.sandbox.shutil.which", None),
            ("xiaoyu.tools._locate_grep", None),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_finds_matches_with_line_numbers(self) -> None:
        result = self.box.run("grep", {"pattern": "def fetch_user"})
        self.assertNotIn("ERROR", result)
        self.assertIn("pkg/core.py:1", result)

    def test_skips_noise_directories(self) -> None:
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertNotIn("node_modules", result)
        self.assertNotIn("__pycache__", result)

    def test_glob_filter(self) -> None:
        result = self.box.run("grep", {"pattern": "fetch_user", "glob": "*.md"})
        self.assertIn("notes.md", result)
        self.assertNotIn("core.py", result)

    def test_path_glob_filter(self) -> None:
        result = self.box.run("grep", {"pattern": "fetch_user", "glob": "pkg/*.py"})
        self.assertIn("pkg/api.py", result)
        self.assertNotIn("notes.md", result)

    def test_no_match_is_not_an_error(self) -> None:
        result = self.box.run("grep", {"pattern": "绝对不存在的符号XYZ"})
        self.assertIn("没有匹配", result)
        self.assertFalse(result.startswith("ERROR"))

    def test_paths_are_workspace_relative(self) -> None:
        result = self.box.run("grep", {"pattern": "TIMEOUT"})
        self.assertNotIn(str(self.root), result)

    def test_max_matches_truncates(self) -> None:
        (self.root / "many.py").write_text("x = 1\n" * 50, encoding="utf-8")
        result = self.box.run("grep", {"pattern": "x = 1", "max_matches": 5})
        self.assertIn("未显示", result)

    def test_skips_binary_files(self) -> None:
        (self.root / "blob.bin").write_bytes(b"fetch_user\x00\x01\x02")
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertNotIn("blob.bin", result)

    def test_hints_to_install_ripgrep(self) -> None:
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertIn("ripgrep", result)

    def test_bad_regex_is_reported(self) -> None:
        result = self.box.run("grep", {"pattern": "(unclosed"})
        self.assertIn("正则不合法", result)

    def test_missing_path_still_errors(self) -> None:
        result = self.box.run("grep", {"pattern": "x", "path": "没有这个目录"})
        self.assertIn("路径不存在", result)


class TestLocateGrep(unittest.TestCase):
    """PATH 上没有 grep 时，Windows 要能捡起 Git for Windows 自带的那个 GNU grep。

    它就躺在 Git\\usr\\bin\\grep.exe，但只有 Git\\cmd 进 PATH——同一台机器上
    Git Bash 里 which 找得到、cmd/PowerShell 里找不到，正是用户遇到的那半边。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def _fake_git_install(self, base: Path) -> Path:
        """造一棵假的 Git for Windows 目录树，返回其中的 grep.exe。"""
        grep = base / "Git" / "usr" / "bin" / "grep.exe"
        grep.parent.mkdir(parents=True)
        grep.write_text("", encoding="utf-8")
        git = base / "Git" / "cmd" / "git.exe"
        git.parent.mkdir(parents=True)
        git.write_text("", encoding="utf-8")
        return grep

    def _which(self, **answers: str):
        """钉住 which 的回答。这组用例验的是探测顺序，不是"哪些目录可信"——
        假的 Git 安装落在临时目录里，得先让临时目录算可信（可信判定另测）。"""
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch("xiaoyu.sandbox.shutil.which", side_effect=lambda name: answers.get(name))
        )
        stack.enter_context(mock.patch("xiaoyu.sandbox._untrusted_roots", return_value=()))
        return stack

    def _env(self, **overrides: str):
        """把所有会被探测的 Windows 目录变量指到一个空目录，只留本用例要验的那个。

        不这么做，在真 Windows 上（CI runner、用户开发机）会探到**真实**的
        Git 安装，"没装 Git 时返回 None"这类断言必然假阳性——v0.30.5 第一次发版
        就是栽在这上面（Windows job 红、publish 被跳过）。也不能用 clear=True 清
        整个 env：那会抹掉 SYSTEMROOT/USERPROFILE 之类，Windows 上另有一串连坐。
        """
        blank = str(self.root / "没有这个目录")
        env = {
            key: blank
            for key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA")
        }
        env.update(overrides)
        return mock.patch.dict(os.environ, env)

    def test_path_grep_wins(self) -> None:
        #  返回的是绝对路径：Windows 上没带盘符的路径会被补上当前盘
        with self._which(grep="/usr/bin/grep"):
            self.assertEqual(_locate_grep(), os.path.abspath("/usr/bin/grep"))

    def test_posix_does_not_probe(self) -> None:
        """非 Windows 上 PATH 没有就是没有，不去乱猜路径。"""
        with self._which(), mock.patch("xiaoyu.tools.os.name", "posix"):
            self.assertIsNone(_locate_grep())

    def test_windows_finds_grep_next_to_git_exe(self) -> None:
        grep = self._fake_git_install(self.root)
        git = str(self.root / "Git" / "cmd" / "git.exe")
        with (
            self._which(git=git),
            mock.patch("xiaoyu.tools.os.name", "nt"),
            self._env(),
        ):
            self.assertEqual(_locate_grep(), str(grep))

    def test_windows_probes_program_files_without_git_on_path(self) -> None:
        grep = self._fake_git_install(self.root)
        with (
            self._which(),
            mock.patch("xiaoyu.tools.os.name", "nt"),
            self._env(ProgramFiles=str(self.root)),
        ):
            self.assertEqual(_locate_grep(), str(grep))

    def test_windows_probes_user_scope_install(self) -> None:
        grep = self._fake_git_install(self.root / "Programs")
        with (
            self._which(),
            mock.patch("xiaoyu.tools.os.name", "nt"),
            self._env(LOCALAPPDATA=str(self.root)),
        ):
            self.assertEqual(_locate_grep(), str(grep))

    def test_windows_without_git_returns_none(self) -> None:
        with (
            self._which(),
            mock.patch("xiaoyu.tools.os.name", "nt"),
            self._env(),
        ):
            self.assertIsNone(_locate_grep())


class TestListFiles(ReadonlyToolsTestCase):
    def test_lists_python_files(self) -> None:
        result = self.box.run("list_files", {"pattern": "**/*.py"})
        self.assertIn("pkg/core.py", result)
        self.assertIn("pkg/api.py", result)

    def test_skips_noise(self) -> None:
        result = self.box.run("list_files", {})
        self.assertNotIn("node_modules", result)
        self.assertNotIn("__pycache__", result)

    def test_no_match(self) -> None:
        self.assertIn("没有匹配", self.box.run("list_files", {"pattern": "**/*.rs"}))


class TestReadonlySubset(ReadonlyToolsTestCase):
    def test_readonly_toolbox_excludes_mutating_tools(self) -> None:
        box = Toolbox(self.config, only=Toolbox.READONLY)
        self.assertEqual(sorted(box.names()), ["grep", "list_files", "read_file"])
        #  这是 explore 子 agent 的安全边界：给了 bash 就等于给了写权限
        for forbidden in ("bash", "write_file", "str_replace", "explore"):
            self.assertIsNone(box.get(forbidden), f"只读子集里不该有 {forbidden}")

    def test_readonly_tools_never_require_approval(self) -> None:
        box = Toolbox(self.config, only=Toolbox.READONLY)
        for name in box.names():
            tool = box.get(name)
            self.assertFalse(tool.requires_approval, f"{name} 不该需要确认")

    def test_readonly_subset_cannot_modify_anything(self) -> None:
        box = Toolbox(self.config, only=Toolbox.READONLY)
        before = {
            path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()
        }
        box.run("grep", {"pattern": "fetch_user"})
        box.run("list_files", {"pattern": "**/*.py"})
        box.run("read_file", {"path": "pkg/core.py"})
        after = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(before, after, "只读工具改动了文件")

    def test_unknown_tool_in_subset_raises(self) -> None:
        with self.assertRaises(ValueError):
            Toolbox(self.config, only=["read_file", "不存在的工具"])

    def test_full_toolbox_has_explore_absent_until_agent_registers(self) -> None:
        #  explore 由 Agent 挂载（它需要 client 和 usage），Toolbox 本身不含
        self.assertIsNone(self.box.get("explore"))
        self.assertEqual(
            sorted(self.box.names()),
            [
                "apply_patch", "bash", "browser", "grep", "kill_task", "list_files", "monitor",
                "read_document", "read_file", "read_spreadsheet", "recall", "str_replace", "task_input", "task_output", "view_image", "write_file",
            ],
        )


class TestExploreToolShape(unittest.TestCase):
    def test_tool_schema_is_wellformed(self) -> None:
        from xiaoyu.explore import make_explore_tool

        config = Config(base_url="x", model="x", workspace=Path.cwd())
        tool = make_explore_tool(config, registry=None, usage=None)
        schema = tool.schema()
        self.assertEqual(schema["function"]["name"], "explore")
        self.assertIn("question", schema["function"]["parameters"]["properties"])
        self.assertFalse(tool.requires_approval, "只读检索不需要人工确认")

    def test_sub_agent_config_disables_nesting(self) -> None:
        """子 agent 必须关掉 explore，否则会无限套娃。"""
        from xiaoyu.config import Config as C

        sub = C(base_url="x", model="x", workspace=Path.cwd(), enable_explore=False)
        self.assertFalse(sub.enable_explore)

    def test_prompt_locks_key_elements(self) -> None:
        """锁住 explore prompt 的关键要素（证据自证 + 代价声明 + 负样本）。"""
        from xiaoyu.explore import EXPLORE_PROMPT

        self.assertIn("路径:行号", EXPLORE_PROMPT)
        #  错误代价声明（反垃圾 prompt 要素）：写错比漏掉严重
        self.assertIn("代价不对等", EXPLORE_PROMPT)
        self.assertIn("未确认", EXPLORE_PROMPT)
        #  负样本清单：分清"出现过"和"被使用"（D 组实验的诱饵常量）
        self.assertIn("形似不算命中", EXPLORE_PROMPT)


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(os.name == "nt", "用例用 sh 脚本伪装搜索后端")
class TestGrepBackendBounds(ReadonlyToolsTestCase):
    """grep 后端的输出与时长有界：伪装一个 rg，吐超量输出 / 干等，都得被收住。"""

    def _fake_rg(self, body: str) -> None:
        script = self.root / "fake-rg"
        script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        script.chmod(0o755)
        patcher = mock.patch(
            "xiaoyu.tools.sandbox.host_which",
            side_effect=lambda name: str(script) if name == "rg" else None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_oversized_output_is_cut_with_a_hint(self) -> None:
        #  有界的大输出：yes 由 head 截在 300 KB，绝不会无限
        self._fake_rg("yes 'pkg/core.py:1:fetch_user padding padding padding' | head -c 300000")
        with mock.patch("xiaoyu.tools._GREP_STDOUT_CAP", 100_000):
            result = self.box.run("grep", {"pattern": "fetch_user", "max_matches": 5})
        self.assertIn("结果过多", result)
        self.assertIn("收窄", result)
        self.assertIn("pkg/core.py:1:fetch_user", result)
        self.assertLess(len(result), 5000)

    def test_timeout_kills_the_backend(self) -> None:
        import time

        self._fake_rg("sleep 20; echo pkg/core.py:1:late")
        started = time.monotonic()
        with mock.patch("xiaoyu.tools._GREP_TIMEOUT", 0.5):
            result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertIn("搜索超时", result)
        self.assertNotIn("late", result)
        self.assertLess(time.monotonic() - started, 10)

    def test_backend_error_still_reported(self) -> None:
        self._fake_rg("echo boom >&2; exit 2")
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertIn("搜索失败", result)
        self.assertIn("boom", result)

    def test_unreadable_places_do_not_discard_found_matches(self) -> None:
        """后端搜完了其余部分、只因有地方读不了而退出 2：匹配照给，另说明没搜到哪里。"""
        self._fake_rg(
            "echo pkg/core.py:1:def fetch_user; "
            "echo 'rg: ./pgdata: Permission denied (os error 13)' >&2; exit 2"
        )
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertFalse(result.startswith("ERROR"), result)
        self.assertIn("pkg/core.py:1:def fetch_user", result)
        self.assertIn("有 1 处读不了", result)
        self.assertIn("pgdata", result)

    def test_unreadable_places_with_no_match_is_not_an_error(self) -> None:
        self._fake_rg("echo 'rg: ./pgdata: Permission denied (os error 13)' >&2; exit 2")
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertIn("没有匹配", result)
        self.assertIn("有 1 处读不了", result)

    def test_unreadable_mixed_with_a_real_error_is_still_a_failure(self) -> None:
        self._fake_rg(
            "echo pkg/core.py:1:def fetch_user; "
            "echo 'rg: ./pgdata: Permission denied (os error 13)' >&2; "
            "echo 'rg: regex parse error:' >&2; exit 2"
        )
        self.assertIn("搜索失败", self.box.run("grep", {"pattern": "fetch_user"}))

    def test_long_backend_error_keeps_its_last_line(self) -> None:
        """写错的长正则被后端整条回显在前面，原因在最后一行：不能只留开头。"""
        echoed = "x" * 600
        self._fake_rg(f"echo 'rg: regex parse error: {echoed}' >&2; echo 'error: unclosed group' >&2; exit 2")
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertIn("搜索失败", result)
        self.assertIn("regex parse error", result)
        self.assertIn("unclosed group", result)
        self.assertLess(len(result), 600)

    def test_ripgrep_gets_max_filesize(self) -> None:
        self._fake_rg('printf "%s\\n" "$@" > "$(dirname "$0")/argv.txt"')
        self.box.run("grep", {"pattern": "fetch_user"})
        argv = (self.root / "argv.txt").read_text(encoding="utf-8").split("\n")
        self.assertIn("--max-filesize", argv)
        self.assertEqual(argv[argv.index("--max-filesize") + 1], str(1024 * 1024))


class TestPythonFallbackSkipsHugeFiles(ReadonlyToolsTestCase):
    def test_file_over_cap_is_skipped(self) -> None:
        from xiaoyu import tools

        (self.root / "huge.log").write_text(
            "fetch_user\n" + "x" * (tools._GREP_MAX_FILESIZE + 10), encoding="utf-8"
        )
        for target in ("xiaoyu.sandbox.shutil.which", "xiaoyu.tools._locate_grep"):
            patcher = mock.patch(target, return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)
        result = self.box.run("grep", {"pattern": "fetch_user"})
        self.assertIn("pkg/core.py", result)
        self.assertNotIn("huge.log", result)
