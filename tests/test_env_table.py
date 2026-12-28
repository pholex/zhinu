"""环境变量两边对账：代码里读的 `XIAOYU_*` 都要在变量总表里，表里的也都要有人读。

加一个开关而忘了写进 docs/configuration.md，用户就只能翻源码才知道它存在；
反过来表里留着一个早就没人读的名字，用户设了不起作用还查不出原因。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "docs" / "configuration.md"
SOURCES = (ROOT / "xiaoyu", ROOT / "packages" / "xiaoyu-agent-sdk" / "src")

NAME = re.compile(r"\bXIAOYU_[A-Z0-9]+(?:_[A-Z0-9]+)*\b")
#  表里的合写：`XIAOYU_MCP_OSV` / `_WATCHDOG` / `_CACHE` —— 后面几个接在第一个的前缀上
SHORTHAND = re.compile(r"`(XIAOYU_[A-Z0-9_]+)`((?:\s*/\s*`_[A-Z0-9_]+`)+)")

#  不是给用户设的，不进总表。每一项写明它是谁设的；新名字别随手往这里加。
NOT_USER_FACING = {
    "XIAOYU_SCRIPTED_SCRIPTS": "确定性测试桩，见 docs/test_snapshot.md",
    "XIAOYU_SCRIPTED_CAPTURE": "同上",
    "XIAOYU_SCRIPTED_STRICT": "同上",
    "XIAOYU_SNAPSHOT_RECORD": "快照录制，见 docs/test_snapshot.md",
    "XIAOYU_PEER_REF": "内核导出给子进程的本会话地址，不由用户设",
}
#  每家一组、名字里带厂商段的变量：表里拿一家举例，代码里是拼出来的
PER_PROVIDER = "XIAOYU_PROVIDER_"


def names_read_by_code() -> set[str]:
    found: set[str] = set()
    for base in SOURCES:
        for path in base.rglob("*.py"):
            found |= set(NAME.findall(path.read_text(encoding="utf-8", errors="replace")))
    return {name for name in found if not name.startswith(PER_PROVIDER)}


def names_in_table() -> set[str]:
    text = TABLE.read_text(encoding="utf-8", errors="replace")
    found = set(NAME.findall(text))
    for match in SHORTHAND.finditer(text):
        head = match.group(1)
        prefix = head.rsplit("_", 1)[0]
        found |= {prefix + suffix for suffix in re.findall(r"`(_[A-Z0-9_]+)`", match.group(2))}
    return {name for name in found if not name.startswith(PER_PROVIDER)}


class EnvTableTest(unittest.TestCase):
    def test_every_variable_the_code_reads_is_documented(self) -> None:
        missing = names_read_by_code() - names_in_table() - set(NOT_USER_FACING)
        self.assertEqual(
            sorted(missing), [],
            "代码里读了、docs/configuration.md 变量总表里没有；补一行，"
            "确实不是给用户设的才登记到 NOT_USER_FACING",
        )

    def test_every_documented_variable_is_still_read(self) -> None:
        stale = names_in_table() - names_read_by_code()
        self.assertEqual(sorted(stale), [], "变量总表里有、代码里已经没人读")

    def test_exemptions_are_not_stale_or_double_booked(self) -> None:
        self.assertEqual(sorted(set(NOT_USER_FACING) - names_read_by_code()), [])
        self.assertEqual(sorted(set(NOT_USER_FACING) & names_in_table()), [])

    def test_shorthand_rows_expand(self) -> None:
        self.assertIn("XIAOYU_MCP_WATCHDOG", names_in_table())


if __name__ == "__main__":
    unittest.main()
