"""用户手改的配置文件带 BOM 或存成 UTF-16 时照样读得出来。

Windows 的记事本、PowerShell 5.1 写出来的就是这样的文件；按纯 UTF-8 读，
BOM 粘在第一个词上，第一条规则 / 第一个变量 / 整份 TOML 与 JSON 就没了。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from xiaoyu import config, fsguard, hooks, mcp, permissions

BOM = b"\xef\xbb\xbf"


class DecodeTest(unittest.TestCase):
    def test_utf8_bom_is_dropped(self) -> None:
        self.assertEqual(fsguard.decode_config_text(BOM + "规则".encode("utf-8")), "规则")

    def test_utf16_is_decoded_by_its_bom(self) -> None:
        for encoding in ("utf-16", "utf-16-le", "utf-16-be"):
            raw = "A=1\n".encode(encoding)
            if encoding != "utf-16":
                raw = "﻿".encode(encoding) + raw
            self.assertEqual(fsguard.decode_config_text(raw), "A=1\n", encoding)

    def test_bad_bytes_are_replaced_unless_strict(self) -> None:
        self.assertEqual(fsguard.decode_config_text(b"a\xffb"), "a�b")
        with self.assertRaises(ValueError):
            fsguard.decode_config_text(b"a\xffb", strict=True)


class FilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)

    def _write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_bytes(BOM + text.encode("utf-8"))
        return path

    def test_first_permission_rule_survives(self) -> None:
        path = self._write("permissions.txt", "deny bash(rm -rf *)\nallow read_file\n")
        rules, _ = permissions._parse_rules_file(path)
        self.assertEqual([(rule.behavior, rule.tool) for rule in rules],
                         [("deny", "bash"), ("allow", "read_file")])

    def test_first_dotenv_variable_survives(self) -> None:
        path = self._write(".env", "FIRST_KEY=one\nSECOND=two\n")
        self.assertEqual(config._parse_dotenv(path), {"FIRST_KEY": "one", "SECOND": "two"})

    def test_dotenv_written_as_utf16_is_read(self) -> None:
        path = self.root / ".env"
        path.write_bytes("FIRST_KEY=one\n".encode("utf-16"))
        self.assertEqual(config._parse_dotenv(path), {"FIRST_KEY": "one"})

    def test_hooks_file_loads(self) -> None:
        path = self._write("hooks.toml", '[[hooks]]\nevent = "PreToolUse"\ncommand = "true"\n')
        loaded, problems = hooks.load_hooks(path)
        self.assertEqual(problems, [])
        self.assertEqual([hook.event for hook in loaded], ["PreToolUse"])

    def test_mcp_config_loads_on_both_paths(self) -> None:
        path = self._write("mcp.json", json.dumps({"mcpServers": {"a": {"command": "x"}}}))
        self.assertEqual(mcp.read_config_file(path)["mcpServers"]["a"]["command"], "x")
        self.assertEqual([spec.name for spec in mcp._parse_config_file(path)], ["a"])


if __name__ == "__main__":
    unittest.main()
