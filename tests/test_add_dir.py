"""--add-dir：启动时给本场会话附带目录（落到 Config.additional_workspaces）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu import cli, sandbox
from xiaoyu.config import Config
from xiaoyu.tools import Toolbox


class ResolveAddedDirsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name).resolve()
        self.home = root / "home"
        self.workspace = self.home / "code" / "site"
        self.other = self.home / "code" / "noc"
        self.config_dir = self.home / ".config" / "xiaoyu"
        for folder in (self.workspace, self.other, self.config_dir, self.home / ".ssh" / "keys"):
            folder.mkdir(parents=True)
        for patcher in (
            mock.patch.object(Path, "home", return_value=self.home),
            mock.patch("xiaoyu.config.user_config_dir", return_value=self.config_dir),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def resolve(self, *raw: str) -> tuple[Path, ...]:
        return cli.resolve_added_dirs(list(raw), self.workspace)

    def test_nothing_asked_means_nothing_added(self):
        self.assertEqual(cli.resolve_added_dirs(None, self.workspace), ())
        self.assertEqual(self.resolve(), ())

    def test_directory_is_made_absolute_and_listed_once(self):
        #  相对路径从临时目录里起算：Windows 上临时目录与仓库常不在同一个盘符，
        #  跨盘符算不出相对路径
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.other.parent)
        relative = self.other.name
        self.assertEqual(self.resolve(str(self.other), relative, str(self.other) + "/"), (self.other,))

    def test_tilde_is_expanded(self):
        #  Windows 的 expanduser 读 USERPROFILE 而非 HOME，两个一起打
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}):
            self.assertEqual(self.resolve("~/code/noc"), (self.other,))

    def test_workspace_itself_and_its_subfolders_add_nothing(self):
        (self.workspace / "src").mkdir()
        self.assertEqual(self.resolve(str(self.workspace), str(self.workspace / "src")), ())

    def test_missing_path_and_plain_file_are_refused(self):
        plain = self.other / "data.json"
        plain.write_text("{}", encoding="utf-8")
        for raw in (str(self.home / "nope"), str(plain)):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as caught:
                self.resolve(raw)
            self.assertIn("不是已存在的目录", str(caught.exception))

    def test_folders_that_would_hollow_out_the_sandbox_are_refused(self):
        """主目录及其上级写开了等于没有沙箱；凭据目录、小羽自己的配置目录写开了，
        沙箱里的命令就能给自己放权或埋下之后在沙箱外执行的配置。"""
        for folder in (
            self.home,
            self.home.parent,
            Path(self.home.anchor),
            self.home / ".ssh",
            self.home / ".ssh" / "keys",
            self.config_dir,
            self.config_dir.parent,
        ):
            with self.subTest(folder=str(folder)), self.assertRaises(ValueError) as caught:
                self.resolve(str(folder))
            self.assertIn("--add-dir", str(caught.exception))

    def test_symlink_to_a_refused_folder_is_refused(self):
        link = self.home / "code" / "keys"
        link.symlink_to(self.home / ".ssh")
        with self.assertRaises(ValueError):
            self.resolve(str(link))


class AddDirReachesTheSessionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name).resolve()
        self.workspace = root / "site"
        self.other = root / "noc"
        self.workspace.mkdir()
        self.other.mkdir()

    def test_flag_is_repeatable_and_optional(self):
        parser = cli.build_parser()
        self.assertIsNone(parser.parse_args([]).add_dirs)
        args = parser.parse_args(["--add-dir", "a", "--add-dir", "b"])
        self.assertEqual(args.add_dirs, ["a", "b"])

    def test_resume_takes_the_flag_again_instead_of_restoring_it(self):
        """接回会话的入口自己认这个参数：范围不从旧会话里恢复，要带就当场再带。"""
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as caught:
            cli.resume_command(["--add-dir"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--add-dir", err.getvalue())
        self.assertNotIn("unrecognized", err.getvalue())

    def test_bad_folder_stops_startup_before_anything_else(self):
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--workspace", str(self.workspace),
                             "--add-dir", str(self.other / "nope"), "任务"])
        self.assertEqual(code, 2)
        self.assertIn("不是已存在的目录", err.getvalue())

    def test_acp_refuses_the_flag_instead_of_ignoring_it(self):
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--acp", "--add-dir", str(self.other)])
        self.assertEqual(code, 2)
        self.assertIn("--acp", err.getvalue())

    def test_validated_folders_are_handed_to_the_session_config(self):
        """主入口把校验过的目录交给 Config，并在 stderr 说出来。"""
        import contextlib
        import io

        from xiaoyu.config import MissingConfig

        seen: dict = {}

        def capture(**kwargs):
            seen.update(kwargs)
            raise MissingConfig("到这里就够了")

        trusted = mock.Mock(trusted=True)
        with mock.patch.object(cli.Config, "from_env", side_effect=capture), \
                mock.patch.object(cli, "resolve_folder_trust", return_value=trusted), \
                mock.patch.object(cli, "load_dotenv", return_value=[]), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main(["--workspace", str(self.workspace), "--add-dir", str(self.other),
                      "--add-dir", str(self.workspace), "任务"])
        self.assertEqual(seen.get("additional_workspaces"), (self.other,))
        self.assertIn(str(self.other), err.getvalue())
        self.assertIn("附带目录", err.getvalue())

    def test_added_folder_is_inside_the_file_tools_scope(self):
        plain = Toolbox(Config(base_url="http://unused", model="m", workspace=self.workspace,
                               enable_plugins=False))
        linked = Toolbox(Config(base_url="http://unused", model="m", workspace=self.workspace,
                                enable_plugins=False, additional_workspaces=(self.other,)))
        target = str(self.other / "data.json")
        self.assertTrue(plain.outside_workspace({"path": target}))
        self.assertFalse(linked.outside_workspace({"path": target}))

    @unittest.skipUnless(sandbox.available(), "本机没有可用的沙箱")
    def test_added_folder_becomes_a_writable_root_of_the_sandbox(self):
        command = ["/bin/sh", "-c", "true"]
        plain = sandbox.wrap(command, self.workspace)
        linked = sandbox.wrap(command, self.workspace, additional_workspaces=(self.other,))
        self.assertFalse(any(str(self.other) in part for part in plain))
        self.assertTrue(any(str(self.other) in part for part in linked))


if __name__ == "__main__":
    unittest.main()
