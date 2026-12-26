"""deny 规则对着真 shell 核对：shell 实际跑了被禁的命令，规则就必须拦下。

静态分析"以为"的命令和 shell 实际执行的命令之间只要有一处出入，就是一条
deny 规则的绕法。这里不靠人去想有哪些写法：把每条样本交给真的 bash 执行，
被禁的命令是一个只会记日志的探针；日志里有东西 = shell 真跑了它，这时
`deny bash(scan_probe *)` 必须判 deny。反过来不成立也没关系——多拦是保守方向。

样本只由 echo / printf / true 和探针拼成，不碰网络与工作区之外的文件。
Windows 上命令由 PowerShell 执行，bash 语义不适用，整组跳过。
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from xiaoyu.permissions import Permissions, parse_rule

BASH = shutil.which("bash")

#  探针的各种写法：最终都会让 shell 执行 scan_probe
SPELLINGS = (
    "scan_probe a",
    "'scan_probe' a",
    '"scan_probe" a',
    "scan_\\probe a",
    'scan_""probe a',
    "$'scan_probe' a",
    "$'\\x73can_probe' a",
    "./bin/scan_probe a",
    "command scan_probe a",
    "builtin command scan_probe a",
    "exec scan_probe a",
    "env scan_probe a",
    "env -i PATH=\"$PATH\" SCAN_PROBE_LOG=\"$SCAN_PROBE_LOG\" scan_probe a",
    "nohup scan_probe a",
    "time scan_probe a",
    "X=1 scan_probe a",
    "2>/dev/null scan_probe a",
    "scan_probe<input a",
    "scan_probe>out a",
    "eval scan_probe a",
    "eval 'scan_''probe a'",
    "bash -c 'scan_probe a'",
    "sh -c 'scan_probe a'",
    "bash <<< 'scan_probe a'",
    "echo 'scan_probe a' | sh",
    "printf 'scan_probe a\\n' | bash",
    "bash <<EOF\nscan_probe a\nEOF",
    "echo a | xargs scan_probe",
    "echo a | xargs -n1 scan_probe",
    "find . -maxdepth 0 -exec scan_probe a \\;",
    "trap 'scan_probe a' EXIT",
    "f(){ scan_probe a; }; f",
    "f() { scan_probe a; }; f",
    "function f { scan_probe a; }; f",
    "case x in x) scan_probe a;; esac",
    "case x in y) true;; x) scan_probe a;; esac",
    "case x in (x) scan_probe a;; esac",
    "if true; then scan_probe a; fi",
    "if scan_probe a; then true; fi",
    "for i in 1; do scan_probe a; done",
    "while true; do scan_probe a; break; done",
    "until scan_probe a; do true; done",
    "{ scan_probe a; }",
    "(scan_probe a)",
    "! scan_probe a",
    #  命令名运行时才拼出来
    "c=scan_probe; $c a",
    'c=scan_probe; "$c" a',
    "c=scan; ${c}_probe a",
    "${UNSET:-scan_probe} a",
    "$(printf scan_probe) a",
    "`echo scan_probe` a",
    "{scan_probe,a}",
    "./bin/scan_prob? a",
    "./bin/scan_* a",
    "./bin/scan_prob[e] a",
    'sh -c "$(echo scan_probe a)"',
    'eval "$(printf \'scan_%s a\' probe)"',
    "c=scan_probe; eval \"$c a\"",
    "export c=scan_probe; bash <<'EOF'\n$c a\nEOF",
    "a=scan_ b=probe; $a$b a",
    'set -- scan_probe a; "$@"',
    "bash -c '$0 a' scan_probe",
    "bash -c '$1' -- 'scan_probe a'",
    "$BASH -c 'scan_probe a'",
    "echo 'scan_probe a' | xargs -I% sh -c %",
    "echo 'scan_probe a' | xargs -I{} sh -c '{}'",
    "echo scan_probe | xargs -I % env % a",
    "source /dev/stdin <<< 'scan_probe a'",
    ". /dev/stdin <<< 'scan_probe a'",
    #  断行与注释
    "scan_\\\nprobe a",
    "true &&\nscan_probe a",
    "# 注释\nscan_probe a",
    "if true\nthen scan_probe a\nfi",
    "while read x; do scan_probe $x; done <<< a",
    "</dev/null scan_probe a",
    "/bin/bash -c 'scan_probe a'",
    "env bash -c 'scan_probe a'",
    "env -S 'scan_probe a'",
    "nice scan_probe a",
    "(exec -a other scan_probe a)",
    #  命令替换 / 进程替换里
    "echo $(scan_probe a)",
    "echo `scan_probe a`",
    "cat <(scan_probe a)",
    "echo $((1 + $(scan_probe a; echo 1)))",
    "[[ -n $(scan_probe a) ]]",
    'echo "x $(scan_probe a) y"',
)

#  能不能跑到探针取决于平台的写法（GNU xargs 连命令名位也替换，BSD 的不替换）：
#  照样拿去对判官，但不要求每台机器上都真的跑到
PLATFORM_DEPENDENT = (
    "echo scan_probe | xargs -I{} {} a",
    #  coproc 要 bash 4 以上；macOS 自带的 3.2 不认
    "coproc scan_probe a; wait",
)

#  套在外面的外壳：{} 处填一种写法
SHELLS = (
    "{}",
    "true && {}",
    "false || {}",
    "true; {}",
    "echo x | {}",
    "{} | cat",
    "{} &\nwait",
    "({})",
    "echo before\n{}",
)

#  正常命令：有 deny 规则在也不该被拦（误伤的代价是模型白挨一次拒绝）
ORDINARY = (
    "ls -la",
    "echo $HOME",
    'cd "$HOME" && ls',
    '"$HOME/bin/tool" --version',
    "git commit -m \"$(cat msg.txt)\"",
    "for f in *.py; do echo \"$f\"; done",
    "[ -f x ] && echo yes",
    "[[ -d src ]] || mkdir src",
    "X=$(date +%s) env | head -1",
    "python -m unittest tests.test_x -v 2>&1 | tail -5",
    "case \"$1\" in a) echo a;; *) echo other;; esac",
    "f(){ echo \"$@\"; }; f 1 2",
    "grep -rn 'a|b' src/ | wc -l",
    "cat <<'EOF'\n$c is not expanded here\nEOF",
    "cat > Makefile <<'EOF'\nall:\n\t$(CC) -o app main.c\nEOF",
    "cat > run.sh <<EOF\n$HOME/bin/tool\n${X} y\nEOF\nchmod +x run.sh",
    "python3 - <<'EOF'\nimport os\nprint(os.getcwd())\nEOF",
    'echo "{a,b}" \'$x\'',
    "grep -c . <<< \"$text\"",
)


@unittest.skipIf(os.name == "nt" or not BASH, "需要 POSIX 上的 bash")
class DenyOracleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name).resolve()
        cls.bin = cls.root / "bin"
        cls.bin.mkdir()
        cls.log = cls.root / "probe.log"
        probe = cls.bin / "scan_probe"
        probe.write_text('#!/bin/sh\necho ran >> "$SCAN_PROBE_LOG"\n', encoding="utf-8")
        probe.chmod(0o755)
        (cls.root / "input").write_text("", encoding="utf-8")
        cls.env = {
            "PATH": f"{cls.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "SCAN_PROBE_LOG": str(cls.log),
            "HOME": str(cls.root),
            "LC_ALL": "C",
        }
        cls.perms = Permissions(cls.root, [parse_rule("deny bash(scan_probe *)")])

    def executed(self, command: str) -> bool:
        """真 bash 跑这条命令时探针有没有被执行。"""
        self.log.unlink(missing_ok=True)
        try:
            subprocess.run(
                [BASH, "-c", command], cwd=self.root, env=self.env, timeout=10,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pass
        return self.log.exists()

    def test_whatever_the_shell_runs_the_rule_catches(self):
        ran = 0
        missed: list[str] = []
        for shell, spelling in itertools.product(SHELLS, SPELLINGS + PLATFORM_DEPENDENT):
            command = shell.format(spelling)
            if not self.executed(command):
                continue
            ran += 1
            if self.perms.decide("bash", {"command": command}) != "deny":
                missed.append(command)
        self.assertEqual(missed, [], f"shell 跑了探针而 deny 规则没拦（{len(missed)} 条）")
        #  样本绝大多数应当真的跑到探针：都没跑的话，上面的断言是空转
        self.assertGreater(ran, len(SHELLS) * len(SPELLINGS) * 0.8)

    def test_every_spelling_really_reaches_the_probe(self):
        idle = [spelling for spelling in SPELLINGS if not self.executed(spelling)]
        self.assertEqual(idle, [], "这些写法在本机 bash 上没跑到探针，样本写错了")

    def test_ordinary_commands_are_not_caught(self):
        caught = [
            command for command in ORDINARY
            if self.perms.decide("bash", {"command": command}) == "deny"
        ]
        self.assertEqual(caught, [])


if __name__ == "__main__":
    unittest.main()
