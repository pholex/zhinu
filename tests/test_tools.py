"""工具层测试。跑法：.venv/bin/python -m unittest discover -s tests"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu.config import Config
from xiaoyu import tools
from xiaoyu.tools import PURPOSE_PARAM, Tool, Toolbox

SAMPLE = """def add(a, b):
    return a + b


def div(a, b):
    return a / b
"""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    """孙进程被 SIGKILL 后由 init 回收，给它一点时间。"""
    import time as time_module

    deadline = time_module.monotonic() + timeout
    while time_module.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time_module.sleep(0.05)
    return False


def _force_kill(pid: int) -> None:
    """用例失败时别把 sleep 60 留在机器上。"""
    import signal

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class ToolboxTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.config = Config(
            base_url="http://unused",
            model="unused",
            workspace=self.root,
            #  测试必须与跑测试机器上装的插件隔离
            enable_plugins=False,
        )
        self.box = Toolbox(self.config)
        self.sample = self.root / "calc.py"
        self.sample.write_text(SAMPLE, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def read(self) -> str:
        return self.sample.read_text(encoding="utf-8")


class TestReadWrite(ToolboxTestCase):
    def test_read_missing(self) -> None:
        self.assertIn("文件不存在", self.box.run("read_file", {"path": "nope.py"}))

    def test_read_dir(self) -> None:
        self.assertIn("是目录", self.box.run("read_file", {"path": "."}))

    def test_read_with_offset_and_limit(self) -> None:
        result = self.box.run("read_file", {"path": "calc.py", "offset": 5, "limit": 2})
        self.assertIn("第 5-6 行", result)
        self.assertIn("def div(a, b):", result)
        self.assertNotIn("def add", result)

    def test_offset_beyond_end_is_an_error(self) -> None:
        self.assertIn("超出范围", self.box.run("read_file", {"path": "calc.py", "offset": 999}))

    def _run_bounded(self, name: str, args: dict, fifo: Path) -> str:
        """子线程里跑工具并限时 join：修复失效时读 FIFO 会永久阻塞，
        不能让它拖垮整个套件。超时后以非阻塞方式开写端再关掉，给读者送 EOF。"""
        import threading

        box: dict[str, str] = {}
        worker = threading.Thread(
            target=lambda: box.setdefault("result", self.box.run(name, args)), daemon=True
        )
        worker.start()
        worker.join(timeout=3.0)
        if worker.is_alive():
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            worker.join(timeout=3.0)
            self.fail(f"{name} 读 FIFO 挂住了")
        return box["result"]

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO 仅 POSIX")
    def test_read_fifo_returns_error_immediately(self) -> None:
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        result = self._run_bounded("read_file", {"path": "pipe"}, fifo)
        self.assertTrue(result.startswith("ERROR:"), result)
        self.assertIn("FIFO", result)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO 仅 POSIX")
    def test_read_symlink_to_fifo_is_blocked(self) -> None:
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        (self.root / "link").symlink_to(fifo)
        result = self._run_bounded("read_file", {"path": "link"}, fifo)
        self.assertIn("FIFO", result)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO 仅 POSIX")
    def test_str_replace_on_fifo_does_not_hang(self) -> None:
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        #  假装读过（比如读完之后路径被换成了 FIFO），闸门之后的读取也不能挂
        self.box._mark_read(fifo)
        result = self._run_bounded(
            "str_replace", {"path": "pipe", "old_str": "a", "new_str": "b"}, fifo
        )
        self.assertIn("FIFO", result)

    @unittest.skipUnless(os.path.exists("/dev/null"), "字符设备用例依赖 /dev/null")
    def test_read_device_is_refused(self) -> None:
        result = self.box.run("read_file", {"path": "/dev/null"})
        self.assertTrue(result.startswith("ERROR:"), result)
        self.assertIn("字符设备", result)

    def test_oversized_file_is_refused(self) -> None:
        from xiaoyu import tools

        with mock.patch.object(tools, "_READ_MAX_BYTES", 16):
            result = self.box.run("read_file", {"path": "calc.py"})
            self.assertTrue(result.startswith("ERROR:"), result)
            self.assertIn("grep", result)
            edit = self.box.run(
                "str_replace", {"path": "calc.py", "old_str": "a + b", "new_str": "a - b"}
            )
            self.assertTrue(edit.startswith("ERROR:"), edit)
        self.assertEqual(self.read(), SAMPLE)

    def test_partial_read_does_not_authorize_overwrite(self) -> None:
        """只读了一段就允许覆盖整个文件，会丢掉没读到的部分。"""
        self.box.run("read_file", {"path": "calc.py", "offset": 1, "limit": 2})
        result = self.box.run("write_file", {"path": "calc.py", "content": "wiped"})
        self.assertIn("只读过一部分", result)
        self.assertIn("str_replace", result)
        self.assertEqual(self.read(), SAMPLE)

    def test_partial_read_authorizes_a_local_edit(self) -> None:
        """局部替换的 old_str 得逐字对上、且在全文里唯一——这本身就证明模型知道
        要改的那一段。为改大文件里的一处先整读一遍，是白付一次全文的上下文。"""
        self.box.run("read_file", {"path": "calc.py", "offset": 1, "limit": 2})
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": "a + b", "new_str": "a - b"}
        )
        self.assertIn("已替换", result)

    def test_local_edit_after_partial_read_still_checks_the_whole_file(self) -> None:
        (self.root / "dup.py").write_text("x = 1\n" * 3 + "y = 2\n", encoding="utf-8")
        self.box.run("read_file", {"path": "dup.py", "offset": 4, "limit": 1})
        result = self.box.run(
            "str_replace", {"path": "dup.py", "old_str": "x = 1", "new_str": "x = 9"}
        )
        self.assertTrue(result.startswith("ERROR"), result)
        self.assertEqual((self.root / "dup.py").read_text(encoding="utf-8").count("x = 1"), 3)

    def test_reading_every_segment_adds_up_to_a_full_read(self) -> None:
        total = len(SAMPLE.splitlines())
        self.box.run("read_file", {"path": "calc.py", "offset": 1, "limit": 2})
        blocked = self.box.run("write_file", {"path": "calc.py", "content": "x = 1\n"})
        self.assertIn("只读过一部分", blocked)
        self.box.run("read_file", {"path": "calc.py", "offset": 3, "limit": total})
        result = self.box.run("write_file", {"path": "calc.py", "content": "x = 1\n"})
        self.assertIn("已覆盖", result)

    def test_gaps_between_segments_do_not_count(self) -> None:
        total = len(SAMPLE.splitlines())
        self.assertGreaterEqual(total, 4)
        self.box.run("read_file", {"path": "calc.py", "offset": 1, "limit": 1})
        self.box.run("read_file", {"path": "calc.py", "offset": 3, "limit": total})
        result = self.box.run("write_file", {"path": "calc.py", "content": "wiped"})
        self.assertIn("只读过一部分", result)
        self.assertEqual(self.read(), SAMPLE)

    def test_partial_read_never_downgrades_a_full_read(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        self.box.run("read_file", {"path": "calc.py", "offset": 1, "limit": 1})
        result = self.box.run("write_file", {"path": "calc.py", "content": "x = 1\n"})
        self.assertIn("已覆盖", result)

    def test_truncated_whole_read_does_not_authorize_overwrite(self) -> None:
        """整读但装不下：模型拿到的只有头尾预览，中段它没看见。"""
        big = self.root / "big.txt"
        body = "".join(f"第 {n} 行 " + "x" * 40 + "\n" for n in range(2000))
        big.write_text(body, encoding="utf-8")
        self.assertGreater(len(body), self.box.config.max_tool_output)
        shown = self.box.run("read_file", {"path": "big.txt"})
        self.assertIn("分段读", shown)
        result = self.box.run("write_file", {"path": "big.txt", "content": "wiped"})
        self.assertIn("只读过一部分", result)
        self.assertEqual(big.read_text(encoding="utf-8"), body)
        edit = self.box.run(
            "str_replace",
            {"path": "big.txt", "old_str": "第 1000 行 ", "new_str": "第一千行 "},
        )
        self.assertIn("已替换", edit)
        #  局部改过之后仍然只算读过一部分
        again = self.box.run("write_file", {"path": "big.txt", "content": "wiped"})
        self.assertIn("只读过一部分", again)

    def test_swapping_in_an_older_copy_is_noticed(self) -> None:
        """换回一份更旧的文件（git checkout、从备份恢复）mtime 是往回走的。"""
        target = self.root / "calc.py"
        self.box.run("read_file", {"path": "calc.py"})
        stamp = target.stat().st_mtime
        target.write_text(SAMPLE.replace("a + b", "a * b"), encoding="utf-8")
        os.utime(target, (stamp - 100, stamp - 100))
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": "a * b", "new_str": "a - b"}
        )
        self.assertIn("被改动过", result)

    def test_same_mtime_different_size_is_noticed(self) -> None:
        target = self.root / "calc.py"
        self.box.run("read_file", {"path": "calc.py"})
        stamp = target.stat().st_mtime
        target.write_text(SAMPLE + "# 追加\n", encoding="utf-8")
        os.utime(target, (stamp, stamp))
        result = self.box.run("write_file", {"path": "calc.py", "content": "x = 1\n"})
        self.assertIn("被改动过", result)

    def test_full_read_authorizes_edit(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": "a + b", "new_str": "a - b"}
        )
        self.assertIn("已替换", result)

    def test_write_new_file_needs_no_prior_read(self) -> None:
        result = self.box.run("write_file", {"path": "fresh.py", "content": "x = 1\n"})
        self.assertIn("已创建", result)
        self.assertEqual((self.root / "fresh.py").read_text(encoding="utf-8"), "x = 1\n")

    def test_overwrite_without_read_is_blocked(self) -> None:
        result = self.box.run("write_file", {"path": "calc.py", "content": "wiped"})
        self.assertIn("还没读过", result)
        self.assertEqual(self.read(), SAMPLE)

    def test_overwrite_after_read_is_allowed(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run("write_file", {"path": "calc.py", "content": "x = 1\n"})
        self.assertIn("已覆盖", result)


#  1×1 的 PNG：够让图片入口认出类型
_TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


class TestSubprocessStreamEncoding(ToolboxTestCase):
    def test_python_children_print_utf8_by_default(self) -> None:
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            self.assertEqual(tools._hardened_env()["PYTHONIOENCODING"], "utf-8")

    def test_the_users_own_choice_wins(self) -> None:
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "gbk"}):
            self.assertEqual(tools._hardened_env()["PYTHONIOENCODING"], "gbk")
        self.assertEqual(
            tools._hardened_env({"PYTHONIOENCODING": "latin-1"})["PYTHONIOENCODING"], "latin-1"
        )


    def test_noninteractive_defaults_override_inherited_values_but_not_the_host(self):
        inherited = {"GIT_EDITOR": "code --wait", "TERM": "xterm-256color", "PAGER": "less"}
        with mock.patch.dict(os.environ, inherited):
            plain = tools._hardened_env()
            self.assertEqual(plain["GIT_EDITOR"], "code --wait")  # 不点名就原样继承
            env = tools._hardened_env(noninteractive=True)
            for key, value in tools.NONINTERACTIVE_ENV.items():
                self.assertEqual(env[key], value, key)
            #  宿主经 extra_env 点了名的照宿主的
            hosted = tools._hardened_env({"TERM": "xterm"}, noninteractive=True)
            self.assertEqual(hosted["TERM"], "xterm")
            self.assertEqual(hosted["GIT_EDITOR"], "true")

    @unittest.skipIf(os.name == "nt", "用例依赖 POSIX shell")
    def test_bash_commands_see_the_noninteractive_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(base_url="x", model="m", workspace=Path(tmp).resolve(),
                            enable_plugins=False, sandbox=False)
            probe = 'echo "$GIT_EDITOR|$TERM|$PAGER|$GIT_TERMINAL_PROMPT"'
            with mock.patch.dict(os.environ, {"GIT_EDITOR": "code --wait", "TERM": "xterm-256color"}):
                self.assertIn("true|dumb|cat|0", Toolbox(config).run("bash", {"command": probe}))
                config.bash_noninteractive_env = False
                self.assertIn("code --wait|xterm-256color|", Toolbox(config).run("bash", {"command": probe}))

    def test_switch_is_read_from_the_environment(self):
        with mock.patch.dict(os.environ, {"XIAOYU_BASH_NONINTERACTIVE_ENV": "0"}):
            self.assertFalse(Config.from_env().bash_noninteractive_env)
        with mock.patch.dict(os.environ, {"XIAOYU_BASH_NONINTERACTIVE_ENV": "1"}):
            self.assertTrue(Config.from_env().bash_noninteractive_env)

    def test_a_script_printing_symbols_survives_a_non_utf8_locale(self) -> None:
        if self.box.get("bash") is None or os.name == "nt":
            self.skipTest("需要 POSIX bash")
        import sys as _sys

        script = self.root / "say.py"
        script.write_text("print('完成 \u2713 \U0001f389')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C"}):
            os.environ.pop("PYTHONIOENCODING", None)
            os.environ.pop("PYTHONUTF8", None)
            result = self.box.run(
                "bash", {"command": f"PYTHONUTF8=0 {_sys.executable} -X utf8=0 say.py"}
            )
        self.assertIn("完成 \u2713", result)
        self.assertNotIn("UnicodeEncodeError", result)


class TestGrepBackendsAgree(ToolboxTestCase):
    """同一个问题在不同机器上答案要一样：三个后端搜的范围相同。"""

    def setUp(self) -> None:
        super().setUp()
        workflows = self.root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("run: make release-check\n", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("release-check\n", encoding="utf-8")
        (self.root / "opts.txt").write_text("pass --verbose here\n", encoding="utf-8")

    def backends(self):
        from xiaoyu import sandbox

        real_which = sandbox.host_which
        if real_which("rg"):
            yield "rg", contextlib.nullcontext()
        if tools._locate_grep():
            yield "grep", mock.patch.object(sandbox, "host_which", return_value=None)
        yield "python", contextlib.ExitStack()

    def search(self, name: str, guard, **args) -> str:
        with guard:
            if name == "python":
                with mock.patch.object(tools.sandbox, "host_which", return_value=None), \
                        mock.patch.object(tools, "_locate_grep", return_value=None):
                    return self.box.run("grep", args)
            return self.box.run("grep", args)

    def test_hidden_directories_are_searched_everywhere(self) -> None:
        for name, guard in self.backends():
            result = self.search(name, guard, pattern="release-check")
            self.assertIn(".github/workflows/ci.yml", result, name)
            self.assertNotIn(".git/config", result, name)

    def test_pattern_starting_with_a_dash_is_a_pattern(self) -> None:
        for name, guard in self.backends():
            result = self.search(name, guard, pattern="--verbose")
            self.assertIn("opts.txt", result, name)
            self.assertNotIn("ERROR", result, name)

    def test_user_ripgrep_config_is_ignored(self) -> None:
        if not tools.sandbox.host_which("rg"):
            self.skipTest("没有 ripgrep")
        config = self.root / "rgrc"
        config.write_text("--files-with-matches\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"RIPGREP_CONFIG_PATH": str(config)}):
            result = self.box.run("grep", {"pattern": "release-check"})
        self.assertIn("make release-check", result)


class TestWriteBackFidelity(ToolboxTestCase):
    """改一处不该顺手把整份文件的换行、BOM、编码换掉。"""

    def setUp(self) -> None:
        super().setUp()
        #  候选编码里有一项是本机代码页：西文 Windows 上它是 cp1252，几乎什么字节
        #  都解得开，排在 GBK 前面就把 GBK 文件认成了它。钉住才测得到要测的东西
        patcher = mock.patch("xiaoyu.tools.locale.getpreferredencoding", return_value="UTF-8")
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, name: str, data: bytes) -> Path:
        target = self.root / name
        target.write_bytes(data)
        return target

    def test_crlf_survives_a_local_edit(self) -> None:
        target = self.put("win.txt", b"alpha\r\nbeta\r\ngamma\r\n")
        self.box.run("read_file", {"path": "win.txt"})
        result = self.box.run(
            "str_replace", {"path": "win.txt", "old_str": "beta", "new_str": "BETA\nextra"}
        )
        self.assertIn("已替换", result)
        self.assertEqual(target.read_bytes(), b"alpha\r\nBETA\r\nextra\r\ngamma\r\n")

    def test_lf_stays_lf(self) -> None:
        target = self.put("unix.txt", b"alpha\nbeta\n")
        self.box.run("read_file", {"path": "unix.txt"})
        self.box.run("str_replace", {"path": "unix.txt", "old_str": "beta", "new_str": "BETA"})
        self.assertEqual(target.read_bytes(), b"alpha\nBETA\n")

    def test_crlf_survives_a_fuzzy_edit(self) -> None:
        target = self.put("win.py", b"def f():\r\n    return 1  \r\n")
        self.box.run("read_file", {"path": "win.py"})
        result = self.box.run(
            "str_replace", {"path": "win.py", "old_str": "    return 1", "new_str": "    return 2"}
        )
        self.assertNotIn("ERROR", result)
        self.assertNotIn(b"\n", target.read_bytes().replace(b"\r\n", b""))
        self.assertIn(b"return 2", target.read_bytes())

    def test_bom_is_hidden_from_the_model_and_kept_on_disk(self) -> None:
        target = self.put("bom.cs", b"\xef\xbb\xbfusing System;\r\nclass A {}\r\n")
        shown = self.box.run("read_file", {"path": "bom.cs"})
        self.assertTrue(shown.startswith("using System;"), repr(shown[:20]))
        #  照抄首行做多行替换：BOM 留在文本里的话，匹配会落在第 1 个字符之后被误拒
        result = self.box.run(
            "str_replace",
            {"path": "bom.cs", "old_str": "using System;", "new_str": "using System;\nusing System.IO;"},
        )
        self.assertIn("已替换", result)
        self.assertEqual(
            target.read_bytes(),
            b"\xef\xbb\xbfusing System;\r\nusing System.IO;\r\nclass A {}\r\n",
        )

    def test_overwrite_keeps_encoding_and_newlines(self) -> None:
        target = self.put("gbk.txt", "第一行\r\n第二行\r\n".encode("gbk"))
        self.box.run("read_file", {"path": "gbk.txt"})
        result = self.box.run("write_file", {"path": "gbk.txt", "content": "全新内容\n第二行\n"})
        self.assertIn("已覆盖", result)
        self.assertEqual(target.read_bytes(), "全新内容\r\n第二行\r\n".encode("gbk"))

    def test_overwrite_says_so_when_it_has_to_change_the_encoding(self) -> None:
        target = self.put("gbk.txt", "第一行\n".encode("gbk"))
        self.box.run("read_file", {"path": "gbk.txt"})
        result = self.box.run("write_file", {"path": "gbk.txt", "content": "表情 \U0001f600\n"})
        self.assertIn("已改用 UTF-8", result)
        self.assertEqual(target.read_bytes(), "表情 \U0001f600\n".encode("utf-8"))

    def test_mixed_newlines_follow_the_majority(self) -> None:
        self.assertEqual(tools._newline_of(b"a\r\nb\r\nc\n"), "\r\n")
        self.assertEqual(tools._newline_of(b"a\nb\nc\r\n"), "\n")
        self.assertEqual(tools._newline_of(b"a\rb\rc"), "\r")
        self.assertEqual(tools._newline_of(b"no newline"), "\n")

    def test_rewind_still_restores_the_exact_bytes(self) -> None:
        original = b"\xef\xbb\xbfalpha\r\nbeta\r\n"
        target = self.put("win.txt", original)
        self.box.rewind.begin("改")
        self.box.run("read_file", {"path": "win.txt"})
        self.box.run("str_replace", {"path": "win.txt", "old_str": "beta", "new_str": "BETA"})
        self.box.rewind.finish()
        ok, _ = self.box.rewind.rewind_files(1)
        self.assertTrue(ok)
        self.assertEqual(target.read_bytes(), original)


class TestBinaryAndImages(ToolboxTestCase):
    def test_binary_file_is_refused_with_directions(self) -> None:
        """有损解码硬读二进制，回给模型的是几万字符的乱码。"""
        blob = self.root / "app.bin"
        blob.write_bytes(b"\x7fELF\x02\x01\x01\x00" + bytes(range(256)) * 200)
        result = self.box.run("read_file", {"path": "app.bin"})
        self.assertTrue(result.startswith("ERROR"), result[:80])
        self.assertIn("二进制", result)
        self.assertIn("file app.bin", result)
        self.assertLess(len(result), 400)
        self.assertNotIn("\x00", result)
        #  拒读的文件不算读过
        edit = self.box.run("write_file", {"path": "app.bin", "content": "x"})
        self.assertIn("还没读过", edit)

    def test_pdf_is_refused(self) -> None:
        (self.root / "doc.pdf").write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\x00\x00stream")
        result = self.box.run("read_file", {"path": "doc.pdf"})
        self.assertIn("read_document", result)

    def test_utf16_text_gets_a_conversion_hint(self) -> None:
        (self.root / "wide.txt").write_bytes("你好\n".encode("utf-16"))
        result = self.box.run("read_file", {"path": "wide.txt"})
        self.assertIn("UTF-16", result)
        self.assertIn("iconv", result)

    def test_ordinary_text_is_untouched(self) -> None:
        self.assertEqual(self.box.run("read_file", {"path": "calc.py"}), SAMPLE)
        (self.root / "gbk.txt").write_bytes("中文内容\n".encode("gbk"))
        #  钉住本机代码页，理由同 TestWriteBackFidelity.setUp
        with mock.patch("xiaoyu.tools.locale.getpreferredencoding", return_value="UTF-8"):
            self.assertIn("中文内容", self.box.run("read_file", {"path": "gbk.txt"}))

    def test_image_is_handed_to_the_model_instead_of_decoded(self) -> None:
        (self.root / "shot.png").write_bytes(_TINY_PNG)
        result = self.box.run("read_file", {"path": "shot.png"})
        self.assertIn("是图片", result)
        self.assertNotIn("IHDR", result)
        (part,) = self.box.take_media()
        self.assertEqual(part["type"], "image_url")
        self.assertEqual(self.box.take_media(), [])

    def test_image_that_is_not_an_image_says_so(self) -> None:
        (self.root / "fake.png").write_text("其实是文本", encoding="utf-8")
        result = self.box.run("read_file", {"path": "fake.png"})
        self.assertTrue(result.startswith("ERROR"), result)
        self.assertEqual(self.box.take_media(), [])


class TestArgumentCoercion(ToolboxTestCase):
    """模型把数字 / 布尔 / 数组写成字符串传进来：按 schema 声明的类型还原。"""

    def probe(self, **properties):
        seen: dict = {}

        def handler(**kwargs) -> str:
            seen.update(kwargs)
            return "ok"

        self.box.register(Tool(
            name="probe", description="d",
            parameters={"type": "object", "properties": properties},
            handler=handler, requires_approval=False,
        ))
        return seen

    def test_string_false_is_not_truthy(self) -> None:
        """"false" 是非空字符串，直接判真假恰好是反的——静默错行为，最糟的一种。"""
        seen = self.probe(background={"type": "boolean"}, force={"type": "boolean"})
        self.box.run("probe", {"background": "false", "force": "TRUE"})
        self.assertIs(seen["background"], False)
        self.assertIs(seen["force"], True)

    def test_numbers_written_as_strings(self) -> None:
        seen = self.probe(timeout={"type": "integer"}, ratio={"type": "number"},
                          whole={"type": "integer"})
        self.box.run("probe", {"timeout": " 300 ", "ratio": "0.5", "whole": 5.0})
        self.assertEqual(seen, {"timeout": 300, "ratio": 0.5, "whole": 5})
        self.assertIsInstance(seen["timeout"], int)
        self.assertIsInstance(seen["whole"], int)

    def test_json_encoded_containers_including_nested_fields(self) -> None:
        seen = self.probe(
            items={"type": "array", "items": {"type": "integer"}},
            options={"type": "object", "properties": {"deep": {"type": "boolean"}}},
        )
        self.box.run("probe", {"items": '["1", 2]', "options": '{"deep": "true", "x": "1"}'})
        self.assertEqual(seen["items"], [1, 2])
        self.assertEqual(seen["options"], {"deep": True, "x": "1"})

    def test_unconvertible_value_names_the_field(self) -> None:
        seen = self.probe(timeout={"type": "integer"})
        result = self.box.run("probe", {"timeout": "五秒"})
        self.assertTrue(result.startswith("ERROR"), result)
        self.assertIn("timeout", result)
        self.assertIn("整数", result)
        self.assertEqual(seen, {})

    def test_strings_stay_strings_and_unions_are_not_guessed(self) -> None:
        seen = self.probe(
            pattern={"type": "string"}, either={"type": ["string", "integer"]}, loose={},
        )
        self.box.run("probe", {"pattern": "42", "either": "7", "loose": "true", "extra": "1"})
        self.assertEqual(seen, {"pattern": "42", "either": "7", "loose": "true", "extra": "1"})

    def test_callers_dict_is_left_alone(self) -> None:
        self.probe(timeout={"type": "integer"})
        args = {"timeout": "5"}
        self.box.run("probe", args)
        self.assertEqual(args, {"timeout": "5"})

    def test_builtin_tools_accept_stringly_numbers(self) -> None:
        result = self.box.run("read_file", {"path": "calc.py", "offset": "2", "limit": "1"})
        self.assertIn("第 2-2 行", result)

    def test_background_flag_as_string_does_not_start_a_background_task(self) -> None:
        if self.box.get("bash") is None:
            self.skipTest("没有 bash 工具")
        result = self.box.run("bash", {"command": "echo 前台", "run_in_background": "false"})
        self.assertIn("前台", result)


class TestStrReplace(ToolboxTestCase):
    def test_requires_prior_read(self) -> None:
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": "return a / b", "new_str": "return 0"},
        )
        self.assertIn("还没读过", result)
        self.assertEqual(self.read(), SAMPLE)

    def test_happy_path(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {
                "path": "calc.py",
                "old_str": "    return a / b",
                "new_str": "    if b == 0:\n        raise ZeroDivisionError\n    return a / b",
            },
        )
        self.assertIn("已替换", result)
        self.assertIn("ZeroDivisionError", self.read())
        #  返回里带行号上下文，方便模型自查
        self.assertIn("|", result)

    def test_other_unicode_form_matches_and_keeps_the_files_form(self) -> None:
        """文件里是「基字 + 组合符」，模型照着抄出来的是一个码位：肉眼无差别，照样要能改。

        行中间的片段也要接得住（按行的容错匹配只认整行）；写回去的用文件里那种
        写法，不留下两种写法混排的一行。
        """
        import unicodedata

        composed = unicodedata.normalize("NFC", "café")
        decomposed = unicodedata.normalize("NFD", composed)
        self.sample.write_text(f"name = '{decomposed} au lait'\n", encoding="utf-8")
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": f"{composed} au", "new_str": f"{composed} sans"},
        )
        self.assertIn("已替换", result)
        self.assertIn("Unicode 写法", result)
        self.assertEqual(self.read(), f"name = '{decomposed} sans lait'\n")

    def test_other_unicode_form_still_refuses_ambiguous_matches(self) -> None:
        import unicodedata

        composed = unicodedata.normalize("NFC", "café")
        decomposed = unicodedata.normalize("NFD", composed)
        self.sample.write_text(f"{decomposed}\n{decomposed}\n", encoding="utf-8")
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": composed, "new_str": "tea"}
        )
        self.assertIn("出现了 2 次", result)
        self.assertEqual(self.read(), f"{decomposed}\n{decomposed}\n")

    def test_whitespace_mismatch_fuzzy_matches(self) -> None:
        """制表符缩进 vs 文件里的空格：精确匹配落空后由容错匹配接住。

        写进文件的必须是**原文的缩进**，不能把模型抄错的 tab 带进去。
        """
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": "\treturn a / b", "new_str": "\treturn 0"},
        )
        self.assertIn("已替换", result)
        self.assertIn("容错匹配", result)
        self.assertIn("    return 0", self.read())
        self.assertNotIn("\t", self.read())

    def test_totally_absent_old_str_echoes_input(self) -> None:
        """连容错也匹配不上时报错，并回显模型给的 old_str 帮它自查。"""
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": "def multiply(a, b):", "new_str": "def mul(a, b):"},
        )
        self.assertIn("找不到 old_str", result)
        self.assertIn("def multiply(a, b):", result)  # 回显原文
        self.assertEqual(self.read(), SAMPLE)

    def test_fuzzy_ambiguity_still_refused(self) -> None:
        """容错匹配多处命中必须打回——唯一性护栏不因容错而放松。"""
        (self.root / "dup.py").write_text("x = 1 \nx = 1  \n", encoding="utf-8")
        self.box.run("read_file", {"path": "dup.py"})
        #  行尾带 tab：精确匹配不上（两行都是空格结尾），rstrip 级容错两处命中
        result = self.box.run(
            "str_replace", {"path": "dup.py", "old_str": "x = 1\t", "new_str": "x = 2"}
        )
        self.assertIn("多处近似命中", result)
        self.assertEqual((self.root / "dup.py").read_text(encoding="utf-8"), "x = 1 \nx = 1  \n")

    def test_midline_start_with_multiline_new_str_refused(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {
                "path": "calc.py",
                "old_str": "return a / b",
                "new_str": "if b == 0:\n    raise ZeroDivisionError\nreturn a / b",
            },
        )
        self.assertIn("从行中间开始", result)
        self.assertEqual(self.read(), SAMPLE)

    def test_midline_single_line_replacement_allowed(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": "a / b", "new_str": "a // b"},
        )
        self.assertIn("已替换", result)
        self.assertIn("return a // b", self.read())

    def test_ambiguous_match_is_refused(self) -> None:
        self.sample.write_text("x = 1\nx = 1\n", encoding="utf-8")
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": "x = 1", "new_str": "x = 2"}
        )
        self.assertIn("出现了 2 次", result)
        self.assertEqual(self.read(), "x = 1\nx = 1\n")

    def test_deletion_with_empty_new_str(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": "\n\ndef div(a, b):\n    return a / b\n", "new_str": ""},
        )
        self.assertIn("已删除", result)
        self.assertNotIn("div", self.read())

    def test_empty_old_str_refused(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": "", "new_str": "x"}
        )
        self.assertIn("不能为空", result)

    def test_identical_strings_refused(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        result = self.box.run(
            "str_replace", {"path": "calc.py", "old_str": "a + b", "new_str": "a + b"}
        )
        self.assertIn("完全相同", result)

    def test_stale_read_is_refused(self) -> None:
        self.box.run("read_file", {"path": "calc.py"})
        #  模拟外部改动：内容变了，mtime 也往后推
        self.sample.write_text(SAMPLE.replace("a + b", "a - b"), encoding="utf-8")
        stat = self.sample.stat()
        os.utime(self.sample, (stat.st_atime + 10, stat.st_mtime + 10))
        result = self.box.run(
            "str_replace",
            {"path": "calc.py", "old_str": "    return a / b", "new_str": "    return 0"},
        )
        self.assertIn("被改动过", result)


class TestReadStreakGuard(ToolboxTestCase):
    """连续读文件的引导与拦截。

    背景：实测靠 prompt 引导用 explore 的采用率只有 1/3（3 次运行里 1 次），
    而 explore 用起来能省一半主模型上下文。措辞劝不动，就在 harness 层面卡。
    """

    def setUp(self) -> None:
        super().setUp()
        for index in range(8):
            (self.root / f"m{index}.py").write_text(f"VALUE = {index}\n", encoding="utf-8")
        #  只有挂了 explore 才谈得上引导它去用
        self.box.register(
            Tool(
                name="explore",
                description="假的 explore，仅用于测试",
                parameters={"type": "object", "properties": {}},
                handler=lambda: "结论",
            )
        )

    def read(self, index: int) -> str:
        return self.box.run("read_file", {"path": f"m{index}.py"})

    def test_no_note_before_threshold(self) -> None:
        for index in range(2):
            self.assertNotIn("[提示]", self.read(index))

    def test_note_appears_at_threshold(self) -> None:
        outputs = [self.read(index) for index in range(3)]
        self.assertIn("[提示]", outputs[2])
        self.assertIn("explore", outputs[2])
        #  提示是追加的，原始内容不能被吞掉
        self.assertIn("VALUE = 2", outputs[2])

    def test_blocked_after_five(self) -> None:
        outputs = [self.read(index) for index in range(5)]
        self.assertTrue(outputs[4].startswith("ERROR:"))
        self.assertIn("explore", outputs[4])
        #  被拦截时不该返回文件内容
        self.assertNotIn("VALUE = 4", outputs[4])

    def test_other_tool_resets_the_streak(self) -> None:
        for index in range(4):
            self.read(index)
        self.box.run("grep", {"pattern": "VALUE"})
        result = self.read(5)
        self.assertFalse(result.startswith("ERROR:"), "用了别的工具后应该允许继续读")
        self.assertIn("VALUE = 5", result)

    def test_explore_call_also_resets(self) -> None:
        for index in range(4):
            self.read(index)
        self.box.run("explore", {})
        self.assertIn("VALUE = 5", self.read(5))

    def test_no_guard_when_explore_unavailable(self) -> None:
        """没有 explore 可用时，引导它去用 explore 是荒谬的 —— 必须完全不触发。"""
        box = Toolbox(self.config)
        self.assertIsNone(box.get("explore"))
        for index in range(8):
            result = box.run("read_file", {"path": f"m{index}.py"})
            self.assertFalse(result.startswith("ERROR:"), f"第 {index + 1} 次读被误拦")
            self.assertNotIn("[提示]", result)

    def test_thresholds_are_configurable(self) -> None:
        self.config.read_streak_warn = 1
        self.config.read_streak_block = 2
        self.assertIn("[提示]", self.read(0))
        self.assertTrue(self.read(1).startswith("ERROR:"))


class TestBashAndSafety(ToolboxTestCase):
    def test_bash_runs_in_workspace(self) -> None:
        result = self.box.run("bash", {"command": "pwd"})
        self.assertIn("exit_status: 0", result)
        self.assertIn(str(self.root), result)

    def test_bash_reports_failure(self) -> None:
        result = self.box.run("bash", {"command": "exit 3"})
        self.assertIn("exit_status: 3", result)
        self.assertNotIn("信号", result)

    @unittest.skipIf(os.name == "nt", "信号退出码是 POSIX 语义")
    def test_bash_killed_by_signal_is_explained(self) -> None:
        result = self.box.run("bash", {"command": "kill -9 $$"})
        self.assertIn("SIGKILL", result)
        self.assertIn("内存不足", result)

    @unittest.skipIf(os.name == "nt", "信号退出码是 POSIX 语义")
    def test_signal_exit_hints(self) -> None:
        from xiaoyu.tools import _signal_exit_hint

        #  负数 = Popen 确知被信号杀：措辞确定
        hint = _signal_exit_hint(-9)
        self.assertIn("被 SIGKILL(9) 终止", hint)
        self.assertIn("内存不足", hint)
        self.assertNotIn("通常", hint)
        #  128+N = shell 转述：程序也可能自己 exit 137，措辞留余地
        hint = _signal_exit_hint(137)
        self.assertIn("通常表示", hint)
        self.assertIn("SIGKILL(9)", hint)
        self.assertIn("SIGSEGV(11)", _signal_exit_hint(139))
        #  SIGINT 是用户中断，正常退出码与普通失败都不加释义
        for code in (130, -2, 1, 0, 3, 255):
            self.assertEqual(_signal_exit_hint(code), "", code)

    def test_signal_exit_hints_skipped_on_windows(self) -> None:
        from xiaoyu import tools

        with mock.patch.object(tools.os, "name", "nt"):
            self.assertEqual(tools._signal_exit_hint(-9), "")
            self.assertEqual(tools._signal_exit_hint(137), "")

    def test_bash_timeout(self) -> None:
        result = self.box.run("bash", {"command": "sleep 5", "timeout": 1})
        self.assertIn("超时", result)

    def test_bash_timeout_is_capped(self) -> None:
        """模型自己把 timeout 调大去 sleep 等后台事件（实测调到 330s 把整轮卡死）：
        前台命令封顶，超限时告诉它该用 run_in_background、等通知而不是 sleep。"""
        from xiaoyu import tools as tools_module

        with mock.patch.object(tools_module, "BASH_TIMEOUT_CAP", 1), \
                mock.patch.object(self.box.config, "bash_timeout", 1):
            result = self.box.run("bash", {"command": "sleep 5", "timeout": 300})
        self.assertIn("命令超时（1s）", result)
        self.assertIn("timeout=300s 超过上限 1s", result)
        self.assertIn("run_in_background", result)
        self.assertIn("不要 sleep", result)
        #  用户配置的默认值比上限大时以配置为准（显式要的）
        with mock.patch.object(tools_module, "BASH_TIMEOUT_CAP", 1), \
                mock.patch.object(self.box.config, "bash_timeout", 2):
            result = self.box.run("bash", {"command": "sleep 5", "timeout": 2})
        self.assertIn("命令超时（2s）", result)
        self.assertNotIn("超过上限", result)
        schema = next(s for s in self.box.schemas() if s["function"]["name"] == "bash")
        self.assertIn("上限 600", schema["function"]["parameters"]["properties"]["timeout"]["description"])

    def test_outside_workspace_needs_approval(self) -> None:
        self.assertTrue(self.box.needs_approval("read_file", {"path": "/etc/hosts"}))
        self.assertFalse(self.box.needs_approval("read_file", {"path": "calc.py"}))

    def test_unknown_tool(self) -> None:
        self.assertIn("未知工具", self.box.run("nope", {}))

    def test_bad_arguments(self) -> None:
        self.assertIn("参数不对", self.box.run("read_file", {"wrong": 1}))

    def test_hardline_blocks_destructive_commands(self) -> None:
        """不可撤销的破坏性命令必须被拦，且不因 auto_approve 放行。"""
        from xiaoyu.tools import hardline_violation

        blocked = [
            "rm -rf /",
            "rm -rf /*",
            "rm -rf ~",
            "sudo rm -fr $HOME",
            "echo hi && rm -rf / ",
            ":(){ :|:& };:",
            "mkfs.ext4 /dev/sda1",
            "dd if=/dev/zero of=/dev/sda",
            "cat garbage > /dev/sda",
            "diskutil eraseDisk free X disk0",
            "format c:",
            "rd /s /q C:\\",
            "Remove-Item -Recurse -Force C:\\",
        ]
        for command in blocked:
            self.assertIsNotNone(hardline_violation(command), msg=command)

        allowed = [
            "rm -rf ./build",
            "rm -rf /tmp/xiaoyu-test",
            "rm file.txt",
            "dd if=/dev/zero of=./disk.img bs=1M count=10",
            "echo '> /dev/null'",
            "git status",
            "Remove-Item -Recurse -Force .\\build",
        ]
        for command in allowed:
            self.assertIsNone(hardline_violation(command), msg=command)

    def test_hardline_sees_every_line_of_a_script(self) -> None:
        """多行命令的每一行各是一条命令：红线不能只看最后一行。"""
        from xiaoyu.tools import hardline_violation

        blocked = [
            "rm -rf /\necho done",
            "echo a\nrm -rf ~\necho b",
            "set -e\ndd if=/dev/zero \\\n  of=/dev/sda",
            "rm -rf \\\n /",
            "Remove-Item -Recurse -Force C:\\\nWrite-Host ok",
        ]
        for command in blocked:
            self.assertIsNotNone(hardline_violation(command), msg=repr(command))

        allowed = [
            "rm -rf\n/usr/bin/true",
            "rm -rf ./build\nls /",
            "dd if=a of=./img\necho of=/dev/null",
        ]
        for command in allowed:
            self.assertIsNone(hardline_violation(command), msg=repr(command))

    def test_hardline_is_linear_on_long_commands(self) -> None:
        """几 KB 的重复词不许把红线检查拖到秒级（持 GIL，会拖住所有会话）。"""
        import time as time_module

        from xiaoyu.tools import hardline_violation

        probes = [
            "Remove-Item -Recurse " * 6000,
            "rm -r a " * 16000,
            "dd if=a " * 16000,
            "rd /s x " * 16000,
            "rm -r" + " " * 200_000 + "x",
        ]
        for command in probes:
            started = time_module.perf_counter()
            self.assertIsNone(hardline_violation(command))
            elapsed = time_module.perf_counter() - started
            self.assertLess(elapsed, 1.0, f"{command[:24]!r}… 用了 {elapsed:.2f}s")
        #  拉长不等于躲过：重复词的末尾接上真目标照样命中
        self.assertIsNotNone(hardline_violation("rm -r a " * 16000 + "/"))

    def test_hardline_blocks_even_with_auto_approve(self) -> None:
        self.config.auto_approve = True
        result = self.box.run("bash", {"command": "rm -rf /"})
        self.assertIn("硬性拦截", result)
        self.assertTrue(result.startswith("ERROR:"))

    def test_shell_argv_per_platform(self) -> None:
        """Windows 上没有 /bin/bash：必须分派到 PowerShell，否则所有命令 WinError 2。

        没装 pwsh 的机器退回 PS 5.1，且必须带 UTF-8 前缀——否则中文 Windows 的
        报错全按 GBK 输出、Python 侧解成一串 �，模型只能盲猜。
        """
        from unittest import mock

        from xiaoyu import tools as tools_module

        with mock.patch.object(tools_module.os, "name", "nt"), mock.patch.object(
            tools_module, "_pwsh_path", return_value=None
        ):
            argv = tools_module._shell_argv("Get-Date")
            self.assertEqual(argv[0], "powershell")
            self.assertIn("-NoProfile", argv)
            self.assertIn("Get-Date", argv[-1])
            self.assertIn("UTF8", argv[-1])
        with mock.patch.object(tools_module.os, "name", "nt"), mock.patch.object(
            tools_module, "_pwsh_path", return_value="C:\\pwsh\\pwsh.exe"
        ):
            argv = tools_module._shell_argv("Get-Date")
            #  pwsh 默认就是 UTF-8，命令原样传、不加前缀
            self.assertEqual(argv[0], "C:\\pwsh\\pwsh.exe")
            self.assertEqual(argv[-1], "Get-Date")
        with mock.patch.object(tools_module.os, "name", "posix"):
            self.assertEqual(tools_module._shell_argv("pwd"), ["/bin/bash", "-lc", "pwd"])

    def test_bash_description_matches_platform(self) -> None:
        """工具描述里的平台提示必须和实际执行的 shell 一致，别再教 Windows 用户 BSD sed。"""
        from unittest import mock

        from xiaoyu import tools as tools_module

        with mock.patch.object(tools_module.os, "name", "nt"):
            note = tools_module._platform_shell_note()
            self.assertIn("PowerShell", note)
            self.assertNotIn("macOS", note)
        with mock.patch.object(tools_module.os, "name", "posix"), mock.patch.object(
            tools_module.sys, "platform", "darwin"
        ):
            self.assertIn("macOS", tools_module._platform_shell_note())
        with mock.patch.object(tools_module.os, "name", "posix"), mock.patch.object(
            tools_module.sys, "platform", "linux"
        ):
            self.assertIn("Linux", tools_module._platform_shell_note())

    def test_bash_receives_extra_env(self) -> None:
        """eval 靠 extra_env 挡住"pip install 到系统 Python"，这条链路不能断。"""
        self.config.extra_env = {"XIAOYU_PROBE": "ok", "PIP_REQUIRE_VIRTUALENV": "true"}
        #  Windows 上命令由 PowerShell 执行，环境变量语法不同
        command = (
            "echo $env:XIAOYU_PROBE-$env:PIP_REQUIRE_VIRTUALENV"
            if os.name == "nt"
            else "echo $XIAOYU_PROBE-$PIP_REQUIRE_VIRTUALENV"
        )
        result = self.box.run("bash", {"command": command})
        self.assertIn("ok-true", result)

    def test_output_truncation(self) -> None:
        """超长输出走 spill：完整落盘 + 内联留预览和短召回 id。"""
        self.config.max_tool_output = 50
        result = self.box.run("bash", {"command": "python3 -c \"print('x' * 500)\""})
        self.assertIn("召回 id: 1", result)
        #  完整内容真的落盘了
        spilled = self.box._spills["1"]["path"]  # noqa: SLF001
        self.assertTrue(spilled.is_file())
        self.assertIn("x" * 500, spilled.read_text(encoding="utf-8"))
        #  召回不该再弹确认：spill 文件按工作区内对待
        self.assertFalse(self.box.outside_workspace({"path": str(spilled)}))
        self.assertFalse(self.box.needs_approval("read_file", {"path": str(spilled)}))
        #  recall 按 id 取回中段
        self.config.max_tool_output = 5000
        retrieved = self.box.run("recall", {"id": "1", "pattern": "xxx"})
        self.assertIn("xxx", retrieved)
        #  read_file(path) 仍可直读、不带"工作区之外"标注（power-user 通道）
        direct = self.box.run("read_file", {"path": str(spilled), "offset": 1, "limit": 1})
        self.assertNotIn("工作区之外", direct)

    def test_spill_write_failure_falls_back_to_truncate(self) -> None:
        """落盘失败（磁盘满等）退回纯截断，工具本身不能受影响。"""
        self.config.max_tool_output = 50
        with mock.patch.object(self.box, "_spill", return_value=None):
            result = self.box.run("bash", {"command": "python3 -c \"print('x' * 500)\""})
        self.assertIn("已截断", result)

    def test_truncation_keeps_head_and_tail(self) -> None:
        """超长输出保头保尾砍中段：测试失败汇总、构建错误都在结尾。"""
        self.config.max_tool_output = 200
        text = "HEAD_MARK\n" + "x" * 2000 + "\nTAIL_MARK"
        result = self.box._truncate(text)
        self.assertIn("HEAD_MARK", result)
        self.assertIn("TAIL_MARK", result)
        self.assertIn("中间已截断", result)
        #  顶部声明原始规模，模型才能决定要不要换姿势重取
        self.assertIn(str(len(text)), result)

    @unittest.skipIf(os.name == "nt", "POSIX 专属：partial output 行为")
    def test_bash_timeout_returns_partial_output(self) -> None:
        """超时不当 error：超时前的输出往往已经包含答案。"""
        result = self.box.run(
            "bash", {"command": "echo before_timeout; sleep 5", "timeout": 1}
        )
        self.assertIn("超时", result)
        self.assertIn("124", result)
        self.assertIn("before_timeout", result)
        self.assertFalse(result.startswith("ERROR:"))

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_bash_timeout_kills_whole_process_tree(self) -> None:
        """孙进程握着管道时超时必须仍然按时返回。

        真实 Windows 会话里"15s 超时"实际挂了 18~29 分钟：只杀 shell、
        后台子进程继承的管道让 communicate 一直阻塞。POSIX 上用
        `sleep 30 &` 复现同一形态——修复后整组被杀，秒级返回。
        """
        import time as time_module

        started = time_module.monotonic()
        result = self.box.run(
            "bash", {"command": "sleep 30 & echo spawned; sleep 30", "timeout": 1}
        )
        elapsed = time_module.monotonic() - started
        self.assertLess(elapsed, 10, f"超时未整树生效，等了 {elapsed:.0f}s")
        self.assertIn("超时", result)
        self.assertIn("进程树", result)
        self.assertIn("spawned", result)

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_bash_timeout_kills_orphans_after_shell_exited(self) -> None:
        """shell 自己先退、只剩后台孙进程握着管道：超时必须真的杀到孙进程。

        与上一条的区别在于 shell 不留下来等——它一退就被 wait() 收割，
        之后再按它的 pid 查进程组是查不到的，整组信号根本发不出去，
        而结果文案照样写着"已终止整个进程树"。

        关沙箱跑：Linux 沙箱里 shell 一退 PID 命名空间就整体收场，孙进程被内核
        带走、命令正常返回，走不到超时这条路；`$!` 也是命名空间内的编号。
        """
        self._without_sandbox()
        result = self.box.run("bash", {"command": "sleep 60 & echo pid=$!", "timeout": 1})
        match = re.search(r"pid=(\d+)", result)
        self.assertIsNotNone(match, result)
        pid = int(match.group(1))
        self.addCleanup(_force_kill, pid)
        self.assertIn("进程树", result)
        self.assertTrue(_wait_dead(pid), f"孙进程 {pid} 在超时终止后仍然活着")

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_finished_command_is_not_reported_as_a_timeout(self) -> None:
        """命令已经退出、留下的子进程握着管道：按命令自己的结果报，不等到超时。"""
        import time as time_module

        self._without_sandbox()
        started = time_module.monotonic()
        result = self.box.run("bash", {"command": "sleep 60 & echo pid=$!", "timeout": 30})
        elapsed = time_module.monotonic() - started
        match = re.search(r"pid=(\d+)", result)
        self.assertIsNotNone(match, result)
        pid = int(match.group(1))
        self.addCleanup(_force_kill, pid)
        self.assertLess(elapsed, 10, f"等了 {elapsed:.0f}s，仍在等被占着的管道")
        self.assertTrue(result.startswith("exit_status: 0"), result)
        self.assertNotIn("超时", result)
        self.assertIn("run_in_background", result)
        self.assertTrue(_wait_dead(pid), f"留下的子进程 {pid} 没有被收掉")

    def test_grep_shows_the_match_on_a_very_long_line(self) -> None:
        """压缩过的单行文件：匹配在几千列之后，结果里也得看得到它。"""
        (self.root / "bundle.min.js").write_text(
            "var a=1;" * 600 + "function needleHere(){return 42}" + "var b=2;" * 600 + "\n",
            encoding="utf-8",
        )
        result = self.box.run("grep", {"pattern": "needleHere", "path": "bundle.min.js"})
        (line,) = [row for row in result.splitlines() if "bundle" in row or "needle" in row]
        self.assertIn("needleHere", line)
        self.assertLessEqual(len(line), 300)
        self.assertIn("…", line)

    def test_grep_clipping_keeps_the_location_prefix_and_marks_the_cut(self) -> None:
        from xiaoyu.tools import _clip_match_line

        long_line = "src/a.js:7:" + "x" * 1000 + "TARGET" + "y" * 1000
        clipped = _clip_match_line(long_line, re.compile("TARGET"))
        self.assertTrue(clipped.startswith("src/a.js:7:…"))
        self.assertTrue(clipped.endswith("…"))
        self.assertIn("TARGET", clipped)
        self.assertLessEqual(len(clipped), 300)
        #  匹配就在开头：只标尾部被裁
        head = _clip_match_line("src/a.js:7:TARGET" + "y" * 1000, re.compile("TARGET"))
        self.assertTrue(head.startswith("src/a.js:7:TARGET"))
        self.assertTrue(head.endswith("…"))
        #  模式在 Python 里编不过（后端方言更宽）：退回留开头，仍标明截断
        self.assertTrue(_clip_match_line("src/a.js:7:" + "z" * 1000, None).endswith("…"))
        self.assertEqual(_clip_match_line("src/a.js:7:short", re.compile("short")), "src/a.js:7:short")

    def test_missing_file_names_the_lookalike_with_a_special_space(self) -> None:
        """系统截图的默认文件名带不换行窄空格：模型写的是普通空格，怎么试都打不开。"""
        real = "Screenshot at 9.41.12\u202fAM.txt"
        (self.root / real).write_text("x", encoding="utf-8")
        result = self.box.run("read_file", {"path": "Screenshot at 9.41.12 AM.txt"})
        self.assertTrue(result.startswith("ERROR: 文件不存在"))
        self.assertIn(repr(real), result)
        self.assertIn("特殊空格", result)

    def test_missing_file_suggests_close_spellings_but_never_sensitive_ones(self) -> None:
        (self.root / "settings.toml").write_text("x", encoding="utf-8")
        (self.root / ".env").write_text("x", encoding="utf-8")
        result = self.box.run("read_file", {"path": "setings.toml"})
        self.assertIn("settings.toml", result)
        self.assertNotIn(".env", self.box.run("read_file", {"path": ".evn"}))
        #  没有相近的：就是一句不存在，不硬凑提示
        self.assertEqual(
            self.box.run("read_file", {"path": "zzz-nothing-like-it.bin"}),
            "ERROR: 文件不存在：zzz-nothing-like-it.bin",
        )
        edit = self.box.run("str_replace", {"path": "setings.toml", "old_str": "x", "new_str": "y"})
        self.assertIn("settings.toml", edit)

    def test_ordinary_command_carries_no_held_pipe_note(self) -> None:
        result = self.box.run("bash", {"command": "echo hi"})
        self.assertNotIn("占着输出管道", result)

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_interrupted_command_keeps_the_output_it_had_produced(self) -> None:
        """打断前已经打出来的内容挂在异常上带回去，不随打断一起丢掉。"""
        from xiaoyu import errors as errors_module

        marker = self.root / "started"
        box = Toolbox(self.config)
        box.stop_requested = marker.exists
        with self.assertRaises(errors_module.Interrupted) as caught:
            box.run("bash", {"command": "echo first-line; echo oops >&2; touch started; sleep 30"})
        partial = getattr(caught.exception, errors_module.PARTIAL_OUTPUT, "")
        self.assertIn("命令被打断", partial)
        self.assertIn("first-line", partial)
        self.assertIn("oops", partial)

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_interrupt_before_any_output_attaches_nothing(self) -> None:
        from xiaoyu import errors as errors_module

        box = Toolbox(self.config)
        box.stop_requested = lambda: True
        with self.assertRaises(errors_module.Interrupted) as caught:
            box.run("bash", {"command": "sleep 30"})
        self.assertFalse(getattr(caught.exception, errors_module.PARTIAL_OUTPUT, ""))

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_kill_tree_ignores_stale_pid_without_group_record(self) -> None:
        """没登记过进程组的已收割进程：不许拿它的旧 pid 去现查进程组。

        pid 被收割后可能已经属于别人，按它查到的组不是我们的组。
        """
        import subprocess

        from xiaoyu import background

        proc = subprocess.Popen(["true"], start_new_session=True)
        proc.wait(timeout=5)
        with mock.patch.object(background.os, "getpgid") as getpgid, mock.patch.object(
            background.os, "killpg"
        ) as killpg:
            background.kill_tree(proc)
        getpgid.assert_not_called()
        killpg.assert_not_called()

    def test_bash_stdin_is_devnull(self) -> None:
        """子进程不许继承 tty stdin。

        ssh 等命令默认读取并转发 stdin：继承 tty 会和输入 prompt、插话线程
        抢键入。行为测法（cat 是否阻塞）在 stdin 本就是 /dev/null 的环境里
        测不出回退，这里直接断言 Popen 参数。
        """
        import subprocess

        from xiaoyu import tools as tools_module

        real_popen = subprocess.Popen
        seen: dict[str, object] = {}

        def spy_popen(*args: object, **kwargs: object) -> subprocess.Popen:
            seen.update(kwargs)
            return real_popen(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(tools_module.subprocess, "Popen", spy_popen):
            result = self.box.run("bash", {"command": "echo ok"})
        self.assertIn("exit_status: 0", result)
        self.assertEqual(seen.get("stdin"), subprocess.DEVNULL)

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_bash_interrupt_kills_process_tree(self) -> None:
        """Ctrl-C 中断后子进程必须已死。

        start_new_session 让子进程收不到 tty 的 SIGINT：中断路径不主动杀，
        遗孤（如 ssh）就继续跑并偷 tty 键入——用户侧表现为"中断后提示符在、
        打字没反应"（iTerm2 实测）。
        """
        import subprocess

        from xiaoyu import tools as tools_module

        real_popen = subprocess.Popen
        spawned: list[subprocess.Popen] = []

        def spy_popen(*args: object, **kwargs: object) -> subprocess.Popen:
            proc = real_popen(*args, **kwargs)  # type: ignore[arg-type]
            spawned.append(proc)

            real_wait = proc.wait
            fired: list[bool] = []

            def interrupt(timeout: float | None = None) -> int:
                #  只在工具等待命令时模拟一次 Ctrl-C；之后的 wait（测试自己的
                #  断言）走真实实现
                if not fired:
                    fired.append(True)
                    raise KeyboardInterrupt
                return real_wait(timeout=timeout)

            proc.wait = interrupt  # type: ignore[method-assign]
            return proc

        with mock.patch.object(tools_module.subprocess, "Popen", spy_popen):
            with self.assertRaises(KeyboardInterrupt):
                self.box.run("bash", {"command": "sleep 30"})
        (proc,) = spawned
        #  整组应已被 SIGKILL；若还活着，wait 会在 5s 后抛 TimeoutExpired
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())

    def _grandchild_pid(self, timeout: float = 10.0) -> int:
        """等命令把后台孙进程的 pid 写进工作区，返回它（顺手登记兜底清理）。"""
        import time as time_module

        pid_file = self.root / "child.pid"
        deadline = time_module.monotonic() + timeout
        while time_module.monotonic() < deadline:
            text = pid_file.read_text(encoding="utf-8").strip() if pid_file.exists() else ""
            if text.isdigit():
                pid = int(text)
                self.addCleanup(_force_kill, pid)
                return pid
            time_module.sleep(0.05)
        self.fail("命令没在时限内写出孙进程 pid")

    def _without_sandbox(self) -> None:
        """收割用例要关沙箱：Linux 沙箱（bwrap --unshare-pid）里 `$!` 是 PID 命名空间
        内的编号，拿到宿主上判活会撞上无关的常驻进程、永远"还活着"。这里验的是前台
        收割本身；沙箱内整树随 bwrap 退出由 --die-with-parent / PID 命名空间兜底。"""
        self.config.sandbox = False
        self.box = Toolbox(self.config)

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_bash_system_exit_kills_process_tree(self) -> None:
        """SIGTERM 在等待期间以 SystemExit 抛出时，前台命令树必须被收割。

        session_log 的信号处理器把 SIGTERM 转成 SystemExit；命令跑在独立会话里
        收不到这个信号，不收割就整树成孤儿一直活着。
        """
        from xiaoyu import tools as tools_module

        self._without_sandbox()
        grandchild: list[int] = []

        def raise_system_exit(proc, pipes, deadline, stop_requested=None):  # noqa: ANN001
            grandchild.append(self._grandchild_pid())
            raise SystemExit(143)

        spawned = self._record_spawns()
        with mock.patch.object(tools_module, "_wait_bounded", raise_system_exit):
            with self.assertRaises(SystemExit):
                self.box.run("bash", {"command": "sleep 60 & echo $! > child.pid; wait"})
        self.assertTrue(_wait_dead(grandchild[0]), "SystemExit 后孙进程仍然活着")
        self.assertEqual(tools_module._FOREGROUND_PROCS, set())  # noqa: SLF001
        #  杀只是发信号：还得收掉，不然它以僵尸形态挂到本进程退出
        self.assertIsNotNone(spawned[0].returncode, "命令被杀了却没被收掉")

    def _record_spawns(self) -> list:
        """记下 bash 工具起的每一个进程对象（用例结束时还原）。"""
        from xiaoyu import tools as tools_module

        spawned: list = []
        real = tools_module.subprocess.Popen

        class Recording(real):  # type: ignore[misc, valid-type]
            def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
                super().__init__(*args, **kwargs)
                spawned.append(self)

        patcher = mock.patch.object(tools_module.subprocess, "Popen", Recording)
        patcher.start()
        self.addCleanup(patcher.stop)
        return spawned

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_interrupted_command_is_reaped(self) -> None:
        """Ctrl-C 与宿主打断两条路：杀完都要把进程收掉。"""
        from xiaoyu import tools as tools_module
        from xiaoyu.errors import Interrupted

        self._without_sandbox()
        for error in (KeyboardInterrupt(), Interrupted("宿主请求打断")):
            with self.subTest(error=type(error).__name__):
                spawned = self._record_spawns()

                def interrupt(proc, pipes, deadline, stop_requested=None, error=error):  # noqa: ANN001
                    raise error

                with mock.patch.object(tools_module, "_wait_bounded", interrupt):
                    with self.assertRaises(type(error)):
                        self.box.run("bash", {"command": "sleep 60"})
                self.assertIsNotNone(spawned[0].returncode, "命令被杀了却没被收掉")

    def test_reaping_never_blocks_for_long(self) -> None:
        import time

        from xiaoyu import tools as tools_module

        stuck = mock.Mock()
        stuck.wait.side_effect = tools_module.subprocess.TimeoutExpired("x", 0.2)
        started = time.monotonic()
        tools_module._reap(stuck, timeout=0.2)  # noqa: SLF001
        self.assertLess(time.monotonic() - started, 1.0)
        stuck.wait.assert_called_once_with(timeout=0.2)
        broken = mock.Mock()
        broken.wait.side_effect = OSError("没这个进程")
        tools_module._reap(broken)  # noqa: SLF001

    @unittest.skipIf(os.name == "nt", "POSIX 专属：进程组语义")
    def test_atexit_reaper_kills_foreground_command_in_other_thread(self) -> None:
        """子 agent 线程里正跑着前台 bash、主线程退出：atexit 兜底整树收割。"""
        import threading

        from xiaoyu import tools as tools_module

        self._without_sandbox()
        results: list[str] = []
        worker = threading.Thread(
            target=lambda: results.append(self.box.run(
                "bash", {"command": "sleep 60 & echo $! > child.pid; wait", "timeout": 120}
            )),
            daemon=True,
        )
        worker.start()
        pid = self._grandchild_pid()
        tools_module._reap_foreground()  # noqa: SLF001
        worker.join(10)
        self.assertFalse(worker.is_alive(), "收割后前台 bash 仍在等待")
        self.assertTrue(_wait_dead(pid), "收割后孙进程仍然活着")
        self.assertEqual(tools_module._FOREGROUND_PROCS, set())  # noqa: SLF001

    def test_normal_completion_leaves_no_registration(self) -> None:
        from xiaoyu import tools as tools_module

        self.assertIn("exit_status: 0", self.box.run("bash", {"command": "echo ok"}))
        self.assertEqual(tools_module._FOREGROUND_PROCS, set())  # noqa: SLF001

    def test_bash_huge_output_is_bounded_in_memory(self) -> None:
        """几十 MB 的输出只在内存里留头尾：开头、结尾都在，中间标注丢了多少。"""
        from xiaoyu import tools as tools_module

        self.config.max_tool_output = 10_000_000
        with mock.patch.object(tools_module, "_PIPE_KEEP_BYTES", 1024 * 1024):
            result = self.box.run(
                "bash",
                {"command": (
                    "python3 -c \"import sys; w=lambda t: sys.stdout.buffer.write(t.encode()); w('HEAD_MARK\\n');"
                    " [w('\\u4e2d' * 1000 + '\\n') for _ in range(20000)]; w('TAIL_MARK\\n')\""
                )},
            )
        self.assertIn("exit_status: 0", result)
        self.assertIn("HEAD_MARK", result)
        self.assertIn("TAIL_MARK", result)
        self.assertIn("字节未保留", result)
        #  截断点对齐了 UTF-8 边界：没有退化成 GBK 乱码或替换字符
        self.assertNotIn("\ufffd", result)
        self.assertLess(len(result), 2 * 1024 * 1024)

    def test_bounded_pipe_keeps_everything_under_limit(self) -> None:
        import io

        from xiaoyu.tools import _BoundedPipe

        pipe = _BoundedPipe(io.BytesIO(b"x" * 1000), keep=4096)
        pipe.thread.join(5)
        self.assertEqual(pipe.value(), b"x" * 1000)
        self.assertEqual(pipe.dropped, 0)

    def test_decode_output_falls_back_to_gbk(self) -> None:
        """中文 Windows 的 GBK 输出不能解成一串 �——报错可读性就是自愈能力。

        必须 mock 掉 locale：这个测试断言的是"**中文 Windows 上**（preferred
        =cp936）GBK 输出能解出来"。裸跑在 en-US Windows（CI）上 preferred 是
        cp1252——一个几乎永不失败的单字节解码器，会抢在 GBK 前面把字节解成
        mojibake，测试红的是环境不是代码（CI 两个 Windows 格子因此红了三轮）。
        """
        import xiaoyu.tools as tools_module
        from xiaoyu.tools import _decode_output

        gbk_bytes = "无法将 lark-cli 识别为 cmdlet".encode("gbk")
        with mock.patch.object(
            tools_module.locale, "getpreferredencoding", return_value="cp936"
        ):
            self.assertEqual(_decode_output(gbk_bytes), "无法将 lark-cli 识别为 cmdlet")
        self.assertEqual(_decode_output("已是文本".encode("utf-8")), "已是文本")
        self.assertEqual(_decode_output(None), "")
        self.assertEqual(_decode_output("原样"), "原样")

    def test_interactive_auth_hint(self) -> None:
        """超时输出里带浏览器授权链接时，要把正确姿势直接告诉模型。"""
        from xiaoyu.tools import _interactive_auth_hint

        hint = _interactive_auth_hint(
            "在浏览器中打开以下链接进行认证:\n"
            "https://accounts.feishu.cn/oauth/v1/device/verify?flow_id=xxx"
        )
        self.assertIn("交互式认证", hint)
        #  普通输出（有 URL 但不是授权场景 / 无 URL）不加噪音
        self.assertEqual(_interactive_auth_hint("clone https://example.com/repo.git"), "")
        self.assertEqual(_interactive_auth_hint("tests passed"), "")

    def test_bash_env_is_hardened(self) -> None:
        """LD_*/DYLD_* 注入通道不能传给子进程。"""
        from xiaoyu.tools import _hardened_env

        with mock.patch.dict(
            os.environ, {"LD_PRELOAD": "/tmp/evil.so", "DYLD_INSERT_LIBRARIES": "x", "KEEP": "1"}
        ):
            env = _hardened_env({"EXTRA": "2"})
        self.assertNotIn("LD_PRELOAD", env)
        self.assertNotIn("DYLD_INSERT_LIBRARIES", env)
        self.assertEqual(env["KEEP"], "1")
        self.assertEqual(env["EXTRA"], "2")

    def test_bash_env_strips_provider_secrets(self) -> None:
        """小羽自己的模型密钥不传给模型跑的命令：继承的剔、extra 里的也剔、
        大小写不敏感；extra 里的其它变量照传（操作者的明确决定）。"""
        from xiaoyu.tools import _hardened_env, non_inheritable_env_names

        names = non_inheritable_env_names()
        for expected in ("XIAOYU_API_KEY", "LITELLM_API_KEY", "DEEPSEEK_API_KEY",
                         "ANTHROPIC_API_KEY", "DASHSCOPE_API_KEY", "XIAOYU_SERVE_TOKEN"):
            self.assertIn(expected, names)
        with mock.patch.dict(
            os.environ,
            {"XIAOYU_API_KEY": "sk-1", "OPENAI_API_KEY": "sk-2", "GITHUB_TOKEN": "gh"},
        ):
            env = _hardened_env({"deepseek_api_key": "sk-3", "LARK_TOKEN": "t"})
        self.assertNotIn("XIAOYU_API_KEY", env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("deepseek_api_key", env)
        self.assertEqual(env["GITHUB_TOKEN"], "gh")
        self.assertEqual(env["LARK_TOKEN"], "t")

    def test_shared_key_envs_stay_inheritable(self) -> None:
        """GOOGLE_API_KEY 是 Google 全家通用名（也是 Vertex 搜索后端的键名），不剥：
        gcloud 一类无关命令正当地需要它；厂商专名（GEMINI_API_KEY）照剥。"""
        from xiaoyu.tools import _hardened_env, non_inheritable_env_names

        names = non_inheritable_env_names()
        self.assertIn("GEMINI_API_KEY", names)
        self.assertNotIn("GOOGLE_API_KEY", names)
        with mock.patch.dict(
            os.environ, {"GEMINI_API_KEY": "sk-g", "GOOGLE_API_KEY": "AIza-maps"}
        ):
            env = _hardened_env()
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual(env["GOOGLE_API_KEY"], "AIza-maps")


class PurposeParamTest(unittest.TestCase):
    """__tool_use_purpose 注入：只进需确认工具的 schema。"""

    PARAMS = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }

    def test_injected_for_approval_tools_only(self):
        risky = Tool(name="t", description="d", parameters=self.PARAMS, handler=lambda **kw: "")
        schema = risky.schema()["function"]["parameters"]
        self.assertIn(PURPOSE_PARAM, schema["properties"])
        #  可选参数：绝不能进 required，否则模型不写目的就调不了工具
        self.assertNotIn(PURPOSE_PARAM, schema["required"])
        safe = Tool(
            name="s",
            description="d",
            parameters=self.PARAMS,
            handler=lambda **kw: "",
            requires_approval=False,
        )
        self.assertNotIn(PURPOSE_PARAM, safe.schema()["function"]["parameters"]["properties"])

    def test_original_parameters_not_mutated(self):
        params = {"type": "object", "properties": {"path": {"type": "string"}}}
        tool = Tool(name="t", description="d", parameters=params, handler=lambda **kw: "")
        tool.schema()
        self.assertNotIn(PURPOSE_PARAM, params["properties"], "注入必须走拷贝，不改原 dict")


class TestSandboxEscalation(unittest.TestCase):
    """bash 升权协议：成对参数、只能向上、一次一授。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def build(self, sandbox_on: bool = True, network: bool = True) -> Toolbox:
        config = Config(
            base_url="http://unused",
            model="unused",
            workspace=self.root,
            enable_plugins=False,
            sandbox=sandbox_on,
            sandbox_network=network,
        )
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=sandbox_on):
            return Toolbox(config)

    def test_schema_gains_params_only_when_sandboxed(self) -> None:
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            box = self.build(sandbox_on=True)
            props = box.get("bash").parameters["properties"]
            self.assertIn("sandbox_permissions", props)
            self.assertIn("justification", props)
        #  没有沙箱就没有权限可升：参数不该出现在 schema 里
        box_plain = self.build(sandbox_on=False)
        self.assertNotIn("sandbox_permissions", box_plain.get("bash").parameters["properties"])

    def test_modes_only_offer_not_yet_granted(self) -> None:
        """只能向上：已放行的能力不出现在档位表（网络已开就没有 allow-network）。"""
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            self.assertEqual(
                self.build(network=False)._escalation_modes(),
                ["allow-network", "danger-full-access"],
            )
            self.assertEqual(
                self.build(network=True)._escalation_modes(),
                ["danger-full-access"],
            )

    def test_pairing_is_mandatory(self) -> None:
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            box = self.build()
            #  只有档位没有理由
            result = box.run(
                "bash", {"command": "true", "sandbox_permissions": "danger-full-access"}
            )
            self.assertIn("成对出现", result)
            #  只有理由没有档位
            result = box.run("bash", {"command": "true", "justification": "要写系统目录"})
            self.assertIn("成对出现", result)

    def test_unknown_or_non_expanding_mode_rejected(self) -> None:
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            box = self.build(network=True)
            #  网络已放行，allow-network 是"非扩大"请求：直接失败、不打扰任何人
            result = box.run(
                "bash",
                {
                    "command": "true",
                    "sandbox_permissions": "allow-network",
                    "justification": "要联网",
                },
            )
            self.assertIn("sandbox_permissions", result)
            self.assertIn("enum", result)

    def test_escalation_without_sandbox_rejected(self) -> None:
        box = self.build(sandbox_on=False)
        result = box.run(
            "bash",
            {
                "command": "true",
                "sandbox_permissions": "danger-full-access",
                "justification": "test",
            },
        )
        self.assertIn("没有沙箱在生效", result)

    def test_danger_full_access_skips_wrap(self) -> None:
        """danger-full-access = 本次不套沙箱：argv 不经过 sandbox.wrap。"""
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            box = self.build()
            with mock.patch("xiaoyu.tools.sandbox.wrap") as wrap:
                argv = box._command_argv("true", escalation="danger-full-access")
            wrap.assert_not_called()
            self.assertIn("true", " ".join(argv))

    def test_top_logging_is_direct_argv_but_other_forms_keep_sandbox(self) -> None:
        with (
            mock.patch("xiaoyu.tools.sandbox.available", return_value=True),
            mock.patch("xiaoyu.sandbox.sys.platform", "darwin"),
        ):
            box = self.build()
            with mock.patch("xiaoyu.tools.sandbox.wrap", return_value=["sandboxed"]) as wrap:
                self.assertEqual(
                    box._command_argv("top -l 1 -n 10 -o mem"),
                    ["/usr/bin/top", "-l", "1", "-n", "10", "-o", "mem"],
                )
                wrap.assert_not_called()
                for command in ("top", "top -l 0", "top -l 1; touch x", "top -l 1 > out"):
                    self.assertEqual(box._command_argv(command), ["sandboxed"])

    def test_allow_network_wraps_with_network(self) -> None:
        """allow-network = 仍套沙箱但放行网络。"""
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            box = self.build(network=False)
            with mock.patch(
                "xiaoyu.tools.sandbox.wrap", side_effect=lambda argv, ws, net: argv
            ) as wrap:
                box._command_argv("true", escalation="allow-network")
                self.assertTrue(wrap.call_args.args[2], "allow-network 必须放行网络")
                box._command_argv("true", escalation=None)
                self.assertFalse(wrap.call_args.args[2], "未升权时维持断网")

    def test_escalated_run_is_marked(self) -> None:
        """升权执行的结果要打标：用户和模型都看得出这次是升权跑的。"""
        with mock.patch("xiaoyu.tools.sandbox.available", return_value=True):
            box = self.build()
            result = box.run(
                "bash",
                {
                    "command": "echo ok",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "测试打标",
                },
            )
        self.assertIn("升权执行", result)
        self.assertIn("ok", result)


if __name__ == "__main__":
    unittest.main()


class TestEncodingSafeEdits(ToolboxTestCase):
    """编辑链路只接受能无损解码的文件，并按原编码写回：有损解码后写回会把原文永久写坏。"""

    def setUp(self) -> None:
        super().setUp()
        #  候选编码里的 locale 一项钉成 UTF-8：西文 Windows 的 cp1252 什么字节都解得开，
        #  会让"解不开"的用例在 CI 上失去意义
        patcher = mock.patch("xiaoyu.tools.locale.getpreferredencoding", return_value="UTF-8")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_gbk_file_round_trips_and_rewinds_byte_exact(self) -> None:
        target = self.root / "legacy.txt"
        original = "第一行：你好\n第二行：世界\n".encode("gbk")
        target.write_bytes(original)
        shown = self.box.run("read_file", {"path": "legacy.txt"})
        self.assertIn("gbk", shown)
        self.assertIn("你好", shown)
        self.box.rewind.begin("改 GBK 文件")
        result = self.box.run(
            "str_replace", {"path": "legacy.txt", "old_str": "世界", "new_str": "小羽"}
        )
        self.box.rewind.finish()
        self.assertFalse(result.startswith("ERROR"), result)
        #  写回走文本模式：Windows 上换行按平台约定落成 CRLF（与改造前一致），比编码不比换行
        self.assertEqual(
            target.read_bytes().replace(b"\r\n", b"\n"), "第一行：你好\n第二行：小羽\n".encode("gbk")
        )
        ok, _ = self.box.rewind.rewind_files(1)
        self.assertTrue(ok)
        self.assertEqual(target.read_bytes(), original)

    def test_gbk_file_rejects_text_the_encoding_cannot_hold(self) -> None:
        target = self.root / "legacy.txt"
        original = "你好\n".encode("gbk")
        target.write_bytes(original)
        self.box.run("read_file", {"path": "legacy.txt"})
        result = self.box.run(
            "str_replace", {"path": "legacy.txt", "old_str": "你好", "new_str": "你好😀"}
        )
        self.assertTrue(result.startswith("ERROR"), result)
        self.assertEqual(target.read_bytes(), original)

    def test_undecodable_file_is_shown_lossy_but_never_edited(self) -> None:
        target = self.root / "blob.txt"
        original = b"ok \xff\xfe\x80 tail\n"
        target.write_bytes(original)
        shown = self.box.run("read_file", {"path": "blob.txt"})
        self.assertIn("有损显示", shown)
        result = self.box.run("str_replace", {"path": "blob.txt", "old_str": "ok", "new_str": "no"})
        self.assertTrue(result.startswith("ERROR"), result)
        self.assertEqual(target.read_bytes(), original)

    def test_fuzzy_path_keeps_encoding(self) -> None:
        """精确匹配落空走容错匹配时，同样按原编码写回。"""
        target = self.root / "legacy.py"
        target.write_bytes("def f():\n    return '你好'   \n".encode("gbk"))
        self.box.run("read_file", {"path": "legacy.py"})
        result = self.box.run(
            "str_replace",
            {"path": "legacy.py", "old_str": "    return '你好'\n", "new_str": "    return '世界'\n"},
        )
        self.assertFalse(result.startswith("ERROR"), result)
        self.assertEqual(
            target.read_bytes().decode("gbk").replace("\r\n", "\n"), "def f():\n    return '世界'\n"
        )


class TestReadLongLines(ToolboxTestCase):
    """超长单行截断显示：minified JS / 单行 JSON 不能一行吃掉整段上下文。"""

    def setUp(self) -> None:
        super().setUp()
        self.long = "x" * (tools._READ_LINE_CAP + 500)
        self.minified = self.root / "bundle.js"
        self.minified.write_text(f"head\n{self.long}\ntail\n", encoding="utf-8")

    def test_whole_read_clips_and_explains(self) -> None:
        result = self.box.run("read_file", {"path": "bundle.js"})
        self.assertNotIn(self.long, result)
        self.assertIn("x" * tools._READ_LINE_CAP + "…", result)
        self.assertIn("本行还有 500 字符", result)
        self.assertIn("offset=2 limit=1", result)
        self.assertIn("head\n", result)
        self.assertIn("\ntail", result)

    def test_clipped_line_blocks_overwrite_until_read_in_full(self) -> None:
        self.box.run("read_file", {"path": "bundle.js"})
        blocked = self.box.run("write_file", {"path": "bundle.js", "content": "x\n"})
        self.assertIn("只读过一部分", blocked)
        #  单读那一行不截断，读完就凑齐了全文
        single = self.box.run("read_file", {"path": "bundle.js", "offset": 2, "limit": 1})
        self.assertIn(self.long, single)
        self.assertNotIn("已截断", single)
        result = self.box.run("write_file", {"path": "bundle.js", "content": "x\n"})
        self.assertIn("已覆盖", result)

    def test_ranged_read_clips_too(self) -> None:
        result = self.box.run("read_file", {"path": "bundle.js", "offset": 1, "limit": 3})
        self.assertNotIn(self.long, result)
        self.assertIn("已截断显示", result)

    def test_short_lines_untouched(self) -> None:
        result = self.box.run("read_file", {"path": "calc.py"})
        self.assertEqual(result, SAMPLE)
        self.assertNotIn("截断", result)

    def test_empty_file_says_so(self) -> None:
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        result = self.box.run("read_file", {"path": "empty.txt"})
        self.assertIn("文件为空", result)
        self.assertNotEqual(result.strip(), "")
