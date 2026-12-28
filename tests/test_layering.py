"""核心与协议层的直接导入边界；受检文件只在审计规约里列一次。"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "tests_ai/test_layering.md"


def scope(case: int) -> list[str]:
    spec = SPEC.read_text(encoding="utf-8", errors="replace")
    section = spec.split(f"## Case {case}: ", 1)[1].split("\n## ", 1)[0]
    entries = section.split("**Scope**:", 1)[1].split("**Requirements**:", 1)[0]
    paths = []
    for entry in entries.strip().split("、"):
        match = re.fullmatch(r"`(xiaoyu/[\w/]+\.py)`", entry.strip())
        if not match:
            raise ValueError(f"{SPEC.name} Case {case} 的 Scope 路径无效：{entry!r}")
        paths.append(match[1])
    return paths


def imports(path: str):
    source = (ROOT / path).read_text(encoding="utf-8", errors="replace")
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.lineno, alias.name.partition(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            # 相对导入属于包内；绝对导入按模块名判断，而不是按引入的符号名。
            yield node.lineno, node.module.partition(".")[0]


class LayeringTest(unittest.TestCase):
    def test_core_does_not_import_tui_libraries(self):
        for path in scope(1):
            for line, package in imports(path):
                if package in {"rich", "prompt_toolkit"}:
                    self.fail(f"{path}:{line}: 核心模块不能直接导入 {package}")

    def test_protocol_imports_only_stdlib_or_xiaoyu(self):
        for path in scope(2):
            for line, package in imports(path):
                if package != "xiaoyu" and package not in sys.stdlib_module_names:
                    self.fail(f"{path}:{line}: 协议层不能直接导入第三方包 {package}")
