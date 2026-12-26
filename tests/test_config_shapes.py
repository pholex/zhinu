"""配置写歪了的时候：只丢写歪的那一项并说出来，别的照常；放开护栏的开关不能读反。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu import fsguard, mcp, permissions


class McpShapeTest(unittest.TestCase):
    def test_string_booleans_do_not_turn_trust_switches_on(self) -> None:
        specs, problems = mcp.parse_server_mapping({
            "a": {"command": "x", "trustContent": "false", "trustToolChanges": "no"},
            "b": {"url": "https://example.invalid/mcp", "trustContent": 1},
        })
        self.assertEqual([spec.name for spec in specs], ["a", "b"])
        for spec in specs:
            self.assertFalse(spec.trust_content, spec.name)
            self.assertFalse(spec.trust_tool_changes, spec.name)
        self.assertEqual(sum("trustContent" in line for line in problems), 2)
        self.assertEqual(sum("trustToolChanges" in line for line in problems), 1)

    def test_literal_booleans_still_work(self) -> None:
        specs, problems = mcp.parse_server_mapping(
            {"a": {"command": "x", "trustContent": True, "trustToolChanges": True, "disabled": False}}
        )
        self.assertEqual(problems, [])
        self.assertTrue(specs[0].trust_content and specs[0].trust_tool_changes)
        self.assertFalse(specs[0].disabled)

    def test_unreadable_disabled_keeps_the_server_off(self) -> None:
        #  写了 disabled 就是想停掉它：认不出值时不能反而把它拉起来
        specs, problems = mcp.parse_server_mapping({"a": {"command": "x", "disabled": "true"}})
        self.assertTrue(specs[0].disabled)
        self.assertTrue(any("disabled" in line for line in problems))

    def test_one_misshapen_entry_does_not_take_the_others_down(self) -> None:
        specs, problems = mcp.parse_server_mapping({
            "bad-env": {"command": "x", "env": ["A=1"]},
            "bad-args": {"command": "x", "args": "-y foo"},
            "bad-headers": {"url": "https://example.invalid/mcp", "headers": ["A: 1"]},
            "bad-inherit": {"command": "x", "inheritEnv": "PATH"},
            "good": {"command": "x", "args": ["-y", "foo"], "env": {"A": "1"}},
        })
        self.assertEqual([spec.name for spec in specs], ["good"])
        self.assertEqual(specs[0].args, ["-y", "foo"])
        for name, field in (("bad-env", "env"), ("bad-args", "args"),
                            ("bad-headers", "headers"), ("bad-inherit", "inheritEnv")):
            self.assertTrue(any(name in line and field in line for line in problems), name)


class AppendTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.addCleanup(self._folder.cleanup)
        self.path = Path(self._folder.name) / "permissions.txt"

    def test_append_starts_a_new_line_when_the_file_does_not_end_with_one(self) -> None:
        self.path.write_bytes(b"first")
        fsguard.append_line(self.path, "second")
        fsguard.append_line(self.path, "third")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "first\nsecond\nthird\n")

    def test_append_to_missing_empty_and_crlf_files(self) -> None:
        fsguard.append_line(self.path, "one")
        self.assertEqual(self.path.read_bytes(), b"one\n")
        self.path.write_bytes(b"")
        fsguard.append_line(self.path, "one")
        self.assertEqual(self.path.read_bytes(), b"one\n")
        self.path.write_bytes(b"a\r\n")
        fsguard.append_line(self.path, "b")
        self.assertEqual(self.path.read_bytes(), b"a\r\nb\n")

    def test_remembered_rule_does_not_swallow_the_last_deny(self) -> None:
        self.path.write_bytes(b"deny bash(git push --force*)")
        with mock.patch.object(permissions, "user_rules_path", return_value=self.path):
            perms = permissions.Permissions(Path(self._folder.name), [])
            perms.add_persistent(permissions.parse_rule("allow bash(npm test*)"))
        rules, _ = permissions._parse_rules_file(self.path)
        self.assertEqual([str(rule) for rule in rules],
                         ["deny bash(git push --force*)", "allow bash(npm test*)"])


if __name__ == "__main__":
    unittest.main()
