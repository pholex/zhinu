"""命令在汇总行上的归类：只读探索归到读 / 搜 / 列目录，git 操作从输出里取凭据。"""

import unittest

from xiaoyu import command_digest as digest


class ReadKindTest(unittest.TestCase):
    def test_plain_read_search_list_commands(self) -> None:
        self.assertEqual(digest.read_kind("cat README.md"), digest.READ)
        self.assertEqual(digest.read_kind("head -20 a.py"), digest.READ)
        self.assertEqual(digest.read_kind("rg -n TODO xiaoyu/"), digest.SEARCH)
        self.assertEqual(digest.read_kind("find . -name '*.py'"), digest.SEARCH)
        self.assertEqual(digest.read_kind("ls -la ~/.agents/playbooks/"), digest.LIST)

    def test_pipeline_takes_the_strongest_kind(self) -> None:
        self.assertEqual(digest.read_kind("cat a.log | grep ERROR | head -5"), digest.SEARCH)
        self.assertEqual(digest.read_kind("ls src | wc -l"), digest.LIST)
        self.assertEqual(digest.read_kind("cd docs && ls; echo ---; cat a.md"), digest.READ)

    def test_harmless_redirects_do_not_disqualify(self) -> None:
        self.assertEqual(digest.read_kind("ls ~/x 2>/dev/null; grep -ril pypi ~/x 2>&1 | head"), digest.SEARCH)

    def test_anything_beyond_reading_is_not_classified(self) -> None:
        for command in (
            "ps aux | grep chrome",  # 管道头不是只读探索
            "curl -s localhost:9222",
            "cat a > b",  # 写重定向
            "grep x $(cat list)",  # 命令替换
            "find . -name '*.pyc' -delete",
            "find . -exec rm {} ;",
            "sort -o out.txt in.txt",
            "FOO=1 cat a",
            "cat a &",
            "echo done",  # 只有铺路的命令，谈不上读
            "cat 'unterminated",
            "",
        ):
            with self.subTest(command=command):
                self.assertEqual(digest.read_kind(command), "")


class GitOpsTest(unittest.TestCase):
    def test_commit_takes_the_hash_from_output(self) -> None:
        output = "exit_status: 0\nstdout:\n[feat/x 05744c8f] feat: 说明\n 2 files changed"
        self.assertEqual(digest.git_ops("git add -A && git commit -q -m x", output), ["提交 05744c8"])
        self.assertEqual(digest.git_ops("git commit --amend --no-edit", output), ["修订提交 05744c8"])
        root = "[main (root-commit) 60fcefe] init"
        self.assertEqual(digest.git_ops("git commit -m init", root), ["提交 60fcefe"])

    def test_commit_without_a_commit_line_did_not_happen(self) -> None:
        self.assertEqual(digest.git_ops("git commit -m x", "nothing to commit, working tree clean"), [])

    def test_push_and_pull_request(self) -> None:
        pushed = "To github.com:o/r.git\n   3f30571..ae8e6d8  main -> main"
        self.assertEqual(digest.git_ops("git push origin main", pushed), ["推送到 main"])
        created = "https://github.com/o/r/pull/514"
        self.assertEqual(digest.git_ops("gh pr create --fill", created), ["创建 PR #514"])
        self.assertEqual(digest.git_ops("gh pr merge 514 --merge", "merged"), ["合并 PR #514"])

    def test_commit_and_push_in_one_command(self) -> None:
        output = "[main abc1234] x\nTo origin\n   1..2  main -> main"
        self.assertEqual(
            digest.git_ops("git commit -m x && git push", output), ["提交 abc1234", "推送到 main"]
        )

    def test_other_commands_have_no_git_ops(self) -> None:
        self.assertEqual(digest.git_ops("git status", "[main abc1234] 看起来像提交行"), [])
        self.assertEqual(digest.git_ops("echo 'a -> b'", "a -> b"), [])


if __name__ == "__main__":
    unittest.main()
