"""一次性模式（-p 免交互直跑）的测试。

锁住四件事：
1. 管道内容与命令行指令的拼装顺序（材料在前、任务在后）；
2. resume 位置参数消歧（纯数字=序号，其它=指令开头）；
3. headless 场景（json/stream-json/管道 stdin）自动换成拒绝式 approver；
4. --output-format json / stream-json 的收尾对象结构与退出码。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from xiaoyu.agent import Usage
from xiaoyu.cli import (
    build_parser,
    collect_image_parts,
    compose_prompt,
    main,
    make_headless_deny,
    oneshot_frontend,
    open_session,
    prompt_words,
    resolve_system_prompt_flags,
    run_once,
    split_resume_positionals,
)
from xiaoyu.errors import ContentFiltered
from xiaoyu.events import ToolCompleted
from xiaoyu.permissions import Permissions
from xiaoyu.render import JsonlSink, NullSink


class StubAgent:
    """run_once 只碰 send/usage/config/session_log/last_assistant_text。"""

    def __init__(self, result: str = "搞定了", exc: BaseException | None = None) -> None:
        self.result = result
        self.exc = exc
        self.usage = Usage()
        self.usage.add("deepseek-flash", 100, 20)
        self.config = SimpleNamespace(model="deepseek-flash")
        self.session_log = SimpleNamespace(
            path=Path("/tmp/session.jsonl"), event=lambda *a, **k: None
        )
        self.sent: list[str] = []

    def send(self, prompt: str) -> None:
        self.sent.append(prompt)
        if self.exc:
            raise self.exc

    def last_assistant_text(self) -> str:
        return self.result


class ComposePromptTest(unittest.TestCase):
    def test_arg_only(self) -> None:
        self.assertEqual(compose_prompt(["把", "测试跑了"], ""), "把 测试跑了")

    def test_pipe_only(self) -> None:
        self.assertEqual(compose_prompt([], "diff 内容"), "diff 内容")

    def test_pipe_before_arg(self) -> None:
        #  材料在前、任务在后，中间空行分隔
        self.assertEqual(
            compose_prompt(["写 commit message"], "diff 内容"),
            "diff 内容\n\n写 commit message",
        )

    def test_empty(self) -> None:
        self.assertEqual(compose_prompt([], ""), "")


class AppendSystemPromptFlagTest(unittest.TestCase):
    """--append-system-prompt：宿主进程嵌入 xiaoyu 时注入身份/人格的 argv 入口。"""

    def test_flag_parsed_into_namespace(self) -> None:
        args = build_parser().parse_args(["--append-system-prompt", "你现在是小助手", "任务"])
        self.assertEqual(args.append_system_prompt, "你现在是小助手")

    def test_default_is_none(self) -> None:
        args = build_parser().parse_args(["任务"])
        self.assertIsNone(args.append_system_prompt)


class SystemPromptFileFlagsTest(unittest.TestCase):
    """--system-prompt-file / --append-system-prompt-file：从文件读提示词。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def resolve(self, *argv: str):
        args = build_parser().parse_args([*argv, "任务"])
        resolve_system_prompt_flags(args)
        return args

    def test_defaults(self) -> None:
        args = self.resolve()
        self.assertIsNone(args.system_prompt)
        self.assertIsNone(args.append_system_prompt)

    def test_system_prompt_file_read_and_stripped(self) -> None:
        path = self.root / "persona.txt"
        path.write_bytes("\ufeff你是炉匠 {{NAME}}\n\n".encode("utf-8"))
        self.assertEqual(self.resolve("--system-prompt-file", str(path)).system_prompt, "你是炉匠 {{NAME}}")

    def test_append_file(self) -> None:
        path = self.root / "extra.txt"
        path.write_text("署名用 [C]", encoding="utf-8")
        args = self.resolve("--append-system-prompt-file", str(path))
        self.assertEqual(args.append_system_prompt, "署名用 [C]")

    def test_system_prompt_text(self) -> None:
        args = self.resolve("--system-prompt", "<!-- 原样 -->你是炉匠")
        self.assertEqual(args.system_prompt, "<!-- 原样 -->你是炉匠")

    def test_system_prompt_text_and_file_conflict(self) -> None:
        path = self.root / "persona.txt"
        path.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "只能给一个"):
            self.resolve("--system-prompt", "y", "--system-prompt-file", str(path))

    def test_system_prompt_empty_text(self) -> None:
        with self.assertRaisesRegex(ValueError, "空文本"):
            self.resolve("--system-prompt", "  ")

    def test_append_text_and_file_conflict(self) -> None:
        path = self.root / "extra.txt"
        path.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "只能给一个"):
            self.resolve("--append-system-prompt", "y", "--append-system-prompt-file", str(path))

    def test_missing_file(self) -> None:
        with self.assertRaisesRegex(ValueError, "--system-prompt-file 读不了"):
            self.resolve("--system-prompt-file", str(self.root / "nope.txt"))

    def test_empty_file(self) -> None:
        path = self.root / "empty.txt"
        path.write_text("  \n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "是空的"):
            self.resolve("--system-prompt-file", str(path))

    def test_block_comments_not_sent_and_template_leftovers_warned(self) -> None:
        path = self.root / "persona.md"
        path.write_text(
            "<!-- 给维护者：把 NAME 换掉 -->\n\n你是 {{NAME}}\n<!-- 忘了收尾\n", encoding="utf-8"
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            args = self.resolve("--system-prompt-file", str(path))
        self.assertEqual(args.system_prompt, "你是 {{NAME}}\n<!-- 忘了收尾")
        self.assertIn("第 4 行的 <!-- 没有闭合", err.getvalue())
        self.assertIn("1 处 {{…}}", err.getvalue())

    def test_clean_file_warns_nothing(self) -> None:
        path = self.root / "persona.md"
        path.write_text("<!-- 说明 -->\n你是炉匠", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.resolve("--system-prompt-file", str(path))
        self.assertEqual(err.getvalue(), "")

    def test_comment_only_file_is_empty(self) -> None:
        path = self.root / "persona.md"
        path.write_text("<!-- 只有说明 -->\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "只有注释"):
            self.resolve("--system-prompt-file", str(path))

    def test_main_reports_bad_file_and_exits_2(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["--system-prompt-file", str(self.root / "nope.txt"), "任务"])
        self.assertEqual(code, 2)
        self.assertIn("读不了", err.getvalue())


class SplitResumePositionalsTest(unittest.TestCase):
    def test_no_positionals(self) -> None:
        self.assertEqual(split_resume_positionals(None, []), (None, []))

    def test_index_then_prompt(self) -> None:
        self.assertEqual(split_resume_positionals("3", ["继续"]), (3, ["继续"]))

    def test_prompt_without_index(self) -> None:
        self.assertEqual(
            split_resume_positionals("继续", ["跑测试"]), (None, ["继续", "跑测试"])
        )


class OneshotFrontendTest(unittest.TestCase):
    def setUp(self) -> None:
        self.permissions = Permissions(Path("."))

    def test_json_is_headless_and_silent(self) -> None:
        approver, sink = oneshot_frontend(self.permissions, "json")
        self.assertIsInstance(sink, NullSink)
        #  headless approver：返回非空 str = 拒绝并附理由
        verdict = approver("bash", {"command": "ls"})
        self.assertIsInstance(verdict, str)
        self.assertTrue(verdict.strip())

    def test_stream_json_uses_jsonl_sink(self) -> None:
        approver, sink = oneshot_frontend(self.permissions, "stream-json")
        self.assertIsInstance(sink, JsonlSink)
        self.assertIn("make_headless_deny", approver.__qualname__)

    def test_text_with_tty_keeps_interactive_confirm(self) -> None:
        with mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = True
            approver, sink = oneshot_frontend(self.permissions, "text")
        self.assertIsNone(sink)
        self.assertIn("make_confirm", approver.__qualname__)

    def test_text_with_piped_stdin_goes_headless(self) -> None:
        with mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            approver, sink = oneshot_frontend(self.permissions, "text")
        self.assertIsNone(sink)
        self.assertIn("make_headless_deny", approver.__qualname__)


class RunOnceTest(unittest.TestCase):
    def run_capture(self, agent: StubAgent, output_format: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_once(agent, "干活", output_format)
        return code, out.getvalue()

    def test_text_prints_usage(self) -> None:
        code, out = self.run_capture(StubAgent(), "text")
        self.assertEqual(code, 0)
        self.assertIn("次模型调用", out)

    def test_json_single_object(self) -> None:
        code, out = self.run_capture(StubAgent(), "json")
        self.assertEqual(code, 0)
        lines = [line for line in out.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["result"], "搞定了")
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["usage"]["turns"], 1)
        #  Windows 上 str(Path("/tmp/...")) 是反斜杠形态，别写死 POSIX 字面量
        self.assertEqual(payload["session_log"], str(Path("/tmp/session.jsonl")))
        self.assertNotIn("error", payload)
        self.assertNotIn("kind", payload)

    def test_stream_json_final_record_has_kind(self) -> None:
        code, out = self.run_capture(StubAgent(), "stream-json")
        self.assertEqual(code, 0)
        payload = json.loads(out.splitlines()[-1])
        self.assertEqual(payload["kind"], "result")
        self.assertEqual(payload["result"], "搞定了")

    def test_json_error_is_structured(self) -> None:
        code, out = self.run_capture(StubAgent(exc=RuntimeError("模型挂了")), "json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIn("RuntimeError: 模型挂了", payload["error"])

    def test_json_interrupt_exit_130(self) -> None:
        code, out = self.run_capture(StubAgent(exc=KeyboardInterrupt()), "json")
        self.assertEqual(code, 130)
        self.assertEqual(json.loads(out)["error"], "interrupted")

    def test_text_error_still_raises(self) -> None:
        with self.assertRaises(RuntimeError):
            run_once(StubAgent(exc=RuntimeError("x")), "干活", "text")

    def test_text_server_rejection_reports_cleanly_instead_of_traceback(self) -> None:
        """服务端用状态码回绝的不是本程序的故障：打一行原因与该怎么办，不往外抛。"""

        class Rejected(Exception):
            status_code = 403

        message = "Error code: 403 - Access requires an eligible paid billing account in a supported region"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_once(StubAgent(exc=Rejected(message)), "干活", "text")
        self.assertEqual(code, 1)
        self.assertIn("请求失败：Rejected: " + message, err.getvalue())
        self.assertIn("没有这个型号的使用资格", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("请求失败", out.getvalue())
        self.assertIn("次模型调用", out.getvalue())

    def test_text_server_rejection_without_a_known_cause_adds_no_hint(self) -> None:
        class Overloaded(Exception):
            status_code = 529

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = run_once(StubAgent(exc=Overloaded("overloaded")), "干活", "text")
        self.assertEqual(code, 1)
        self.assertEqual(err.getvalue().strip(), "[请求失败：Overloaded: overloaded]")

    def test_text_refusal_reports_cleanly_instead_of_traceback(self) -> None:
        """服务端拒答不是故障：text 模式说清原因、退出码 1，不往外抛。"""
        logged: list[str] = []
        agent = StubAgent(exc=ContentFiltered("服务端拒绝了这次请求"))
        agent.session_log.event = lambda kind, **kw: logged.append(kw.get("error", ""))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_once(agent, "干活", "text")
        self.assertEqual(code, 1)
        self.assertIn("服务端拒绝了这次请求", err.getvalue())
        self.assertIn("请调整请求内容", err.getvalue())
        #  原因只进 stderr：stdout 可能正被管道接去当结果用
        self.assertNotIn("服务端拒绝了这次请求", out.getvalue())
        #  收场照常：用量仍打出来，会话日志留痕
        self.assertIn("次模型调用", out.getvalue())
        self.assertEqual(logged, ["ContentFiltered: 服务端拒绝了这次请求"])

    def test_json_refusal_keeps_type_prefix(self) -> None:
        code, out = self.run_capture(StubAgent(exc=ContentFiltered("被拦了")), "json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "ContentFiltered: 被拦了")

    def test_text_schema_missing_still_reported_on_stderr(self) -> None:
        agent = StubAgent()
        agent.set_output_schema = lambda schema: None
        agent.structured_output = None
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_once(agent, "干活", "text", {"type": "object"})
        self.assertEqual(code, 1)
        self.assertIn("没有按 --output-schema", err.getvalue())


class HeadlessDenyTest(unittest.TestCase):
    def test_reason_mentions_recourse(self) -> None:
        reason = make_headless_deny()("write_file", {"path": "a.txt"})
        self.assertIn("allow", reason)
        self.assertIn("--yolo", reason)


class PromptFlagTest(unittest.TestCase):
    """`-p`：业界惯例拼写，且存在两种语义（有的当开关、有的吃值）都要接住。"""

    def words(self, argv: list[str]) -> list[str]:
        return prompt_words(build_parser().parse_args(argv))

    def test_value_style_takes_a_value(self) -> None:
        self.assertEqual(self.words(["-p", "写测试"]), ["写测试"])
        self.assertEqual(self.words(["--prompt", "写测试"]), ["写测试"])

    def test_switch_style_is_a_bare_switch(self) -> None:
        """`cat 材料 | <cli> -p`：不带值也合法，指令从管道来。"""
        args = build_parser().parse_args(["-p"])
        self.assertEqual(args.prompt_opt, "")  # 表了态但没给指令
        self.assertEqual(prompt_words(args), [])
        self.assertEqual(compose_prompt(prompt_words(args), "说你好"), "说你好")

    def test_value_goes_first_regardless_of_where_it_was_written(self) -> None:
        """两边各写一半时 `-p` 的值恒排最前——argparse 不保留跨 action 的书写次序。"""
        self.assertEqual(self.words(["-p", "总结", "这个仓库"]), ["总结", "这个仓库"])
        self.assertEqual(self.words(["这个仓库", "-p", "总结"]), ["总结", "这个仓库"])
        self.assertEqual(self.words(["写测试", "-p"]), ["写测试"])

    def test_following_option_is_not_eaten_as_the_value(self) -> None:
        args = build_parser().parse_args(["-p", "--model", "x"])
        self.assertEqual(args.model, "x")
        self.assertEqual(prompt_words(args), [])

    def test_absent_flag_is_none_not_empty(self) -> None:
        """None（没写 -p）与 ''（写了但没给值）必须分得开：前者进 REPL，后者报错。"""
        self.assertIsNone(build_parser().parse_args([]).prompt_opt)
        self.assertIsNone(build_parser().parse_args(["干活"]).prompt_opt)


class SessionIdFlagTest(unittest.TestCase):
    """`--session-id`：CLI 这一层只管"开新的还是接着写"，语义在 session_log。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        from xiaoyu import session_log as session_log_module

        patcher = mock.patch.object(
            session_log_module, "user_config_dir", lambda: Path(self.tmp.name) / "xiaoyu"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = SimpleNamespace(model="m", workspace=Path("/ws"), system_prompt=None)

    def test_parser_accepts_short_and_long_flag(self) -> None:
        for argv in (["-s", "nightly"], ["--session-id", "nightly"]):
            self.assertEqual(build_parser().parse_args(argv).session_id, "nightly")
        self.assertIsNone(build_parser().parse_args([]).session_id)

    def test_without_flag_stays_anonymous(self) -> None:
        """不给名字 = 老行为：文件名不带 -id- 标记，也永远接不回历史。
        （文件名按 <时间戳>-<pid> 取，同进程同一秒会撞名——那是既有形态，
        真实调用各是一个进程，这里只锁"匿名"这一点。）"""
        log, restored = open_session(self.config, None)
        self.assertEqual(restored, [])
        self.assertNotIn("-id-", log.path.name)

    def test_same_name_continues_same_file(self) -> None:
        first, restored = open_session(self.config, "nightly")
        self.assertEqual(restored, [])
        first.append({"role": "user", "content": "第一步"})
        first.close()  # 真实场景里第二次是另一个进程，前一个已退出、写锁已放
        second, restored = open_session(self.config, "nightly")
        self.assertEqual(second.path, first.path)
        self.assertEqual([m["content"] for m in restored], ["第一步"])

    def test_named_session_carries_custom_system_prompt(self) -> None:
        """续写同名会话没再给 --system-prompt-file：沿用会话里记的那份；
        重新给了就以新给的为准。"""
        first, _ = open_session(self.config, "writer")
        first.preamble("system_prompt", text="你是炉匠")
        first.append({"role": "user", "content": "第一步"})
        first.close()
        second, _ = open_session(self.config, "writer")
        self.assertEqual(self.config.system_prompt, "你是炉匠")
        second.close()
        self.config.system_prompt = "你是新人设"
        third, _ = open_session(self.config, "writer")
        self.addCleanup(third.close)
        self.assertEqual(self.config.system_prompt, "你是新人设")

    def test_bad_name_raises_for_caller_to_report(self) -> None:
        with self.assertRaises(ValueError):
            open_session(self.config, "../etc/passwd")


#  与 test_media.py 同一份最小 PNG：magic 过 sniff_mime 即可，不需要真图
PNG = b"\x89PNG\r\n\x1a\n fake bytes"


class ImageFlagTest(unittest.TestCase):
    """--image/--paste：一次性模式的图片入口。

    纪律与管线内回图相反：这里是用户显式要发图，任何一张落空都整单硬报错，
    不做"发得出几张算几张"，更不做静默降级——显式意图被吞是最难自查的失败。
    """

    def test_parser_collects_repeatable_images_and_paste(self) -> None:
        args = build_parser().parse_args(
            ["--image", "a.png", "--image", "b.png", "--paste", "看图"]
        )
        self.assertEqual(args.images, ["a.png", "b.png"])
        self.assertTrue(args.paste)

    def test_parser_defaults_off(self) -> None:
        args = build_parser().parse_args(["干活"])
        self.assertIsNone(args.images)
        self.assertFalse(args.paste)

    def test_collects_files_into_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.png", Path(tmp) / "b.png"
            a.write_bytes(PNG)
            b.write_bytes(PNG + b" second")
            parts, problem = collect_image_parts([str(a), str(b)], paste=False)
        self.assertEqual(problem, "")
        self.assertEqual(len(parts), 2)
        for part in parts:
            self.assertEqual(part["type"], "image_url")
            self.assertTrue(part["image_url"]["url"].startswith("xiaoyu-media://"))

    def test_missing_file_fails_whole_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = Path(tmp) / "ok.png"
            ok.write_bytes(PNG)
            parts, problem = collect_image_parts([str(ok), "/nope/missing.png"], paste=False)
        self.assertEqual(parts, [])
        self.assertIn("missing.png", problem)

    def test_paste_reads_clipboard_bitmaps_and_image_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shot = Path(tmp) / "shot.png"
            shot.write_bytes(PNG + b" from file")
            other = Path(tmp) / "notes.txt"  # 非图片文件不猜用途，跳过
            other.write_text("x")
            clip = SimpleNamespace(images=(PNG,), files=(shot, other), problem="")
            with mock.patch("xiaoyu.cli.media.clipboard", return_value=clip):
                parts, problem = collect_image_parts(None, paste=True)
        self.assertEqual(problem, "")
        self.assertEqual(len(parts), 2)

    def test_paste_reports_clipboard_problem(self) -> None:
        clip = SimpleNamespace(images=(), files=(), problem="剪贴板里没有图片")
        with mock.patch("xiaoyu.cli.media.clipboard", return_value=clip):
            parts, problem = collect_image_parts(None, paste=True)
        self.assertEqual(parts, [])
        self.assertIn("剪贴板里没有图片", problem)

    def test_paste_with_only_non_image_files_fails(self) -> None:
        """剪贴板有内容但没有一张图：也要硬报错，不能空手静默发纯文本。"""
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "notes.txt"
            doc.write_text("x")
            clip = SimpleNamespace(images=(), files=(doc,), problem="")
            with mock.patch("xiaoyu.cli.media.clipboard", return_value=clip):
                parts, problem = collect_image_parts(None, paste=True)
        self.assertEqual(parts, [])
        self.assertIn("没有图片", problem)

    def test_run_once_passes_parts_through(self) -> None:
        """run_once 的 user_input 放宽为部件列表后，原样交给 agent.send。"""
        agent = StubAgent()
        parts = [{"type": "text", "text": "看图"}, {"type": "image_url", "image_url": {"url": "xiaoyu-media://x.png"}}]
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_once(agent, parts)
        self.assertEqual(code, 0)
        self.assertEqual(agent.sent, [parts])


class JsonlSinkTest(unittest.TestCase):
    def test_event_per_line(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            JsonlSink().emit(ToolCompleted("bash", output="ok", ok=True, seconds=0.1))
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["kind"], "tool.completed")
        self.assertEqual(payload["name"], "bash")


if __name__ == "__main__":
    unittest.main()
