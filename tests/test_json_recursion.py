"""解析 JSON 的地方都要接住 RecursionError。

嵌套深到解析器放弃的输入抛的是 RecursionError，不是 JSONDecodeError——只写
`except ValueError` 的地方接不住，一条坏数据就能从调用点一路穿出去。这里扫
`xiaoyu/` 下每一处 `json.loads` / `json.load`：它要么在同一个函数里被接着
RecursionError 的 try 包住，要么登记在 `ELSEWHERE` 里并说明由谁来接。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "xiaoyu"

#  接得住 RecursionError 的异常名（它是 RuntimeError 的子类）
CATCHES = {"RecursionError", "RuntimeError", "Exception", "BaseException"}

#  解析点自己不接、由别处负责的：(文件, 函数) → 谁来接 / 为什么不用接
ELSEWHERE = {
    ("mcp.py", "_read_messages"): "生成器，由消费它的 _send_http 的 except 接成 McpError",
    ("statefiles.py", "json_object"): "解析回调，由调用它的 read_for_update 接",
    ("memory.py", "_receipt"): "读的是本进程自己写进数据库的一列 id 列表",
    ("peer_delivery.py", "_recipient"): "读的是本机私有目录里自己写的会话元数据",
    ("peer_delivery.py", "_status"): "读的是本机私有目录里自己写的投递记录",
}


def _handler_names(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"BaseException"}
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {node.id if isinstance(node, ast.Name) else getattr(node, "attr", "") for node in nodes}


def _suppress_names(item: ast.withitem) -> set[str]:
    call = item.context_expr
    if not (isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "suppress"):
        return set()
    return {arg.id if isinstance(arg, ast.Name) else getattr(arg, "attr", "") for arg in call.args}


def _is_json_parse(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("loads", "load")
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "json"
    )


def unguarded(source: str) -> list[tuple[str, int]]:
    """source 里没被接住的解析点：[(所在函数名, 行号), …]。"""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    found = []
    for node in ast.walk(tree):
        if not _is_json_parse(node):
            continue
        current, function, guarded = node, "<module>", False
        while current in parents:
            parent = parents[current]
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                #  出了这个函数就不算：外层函数的 try 包的是定义，不是调用
                function = getattr(parent, "name", "<lambda>")
                break
            if isinstance(parent, ast.Try) and current in parent.body:
                if any(_handler_names(handler) & CATCHES for handler in parent.handlers):
                    guarded = True
                    break
            if isinstance(parent, ast.With) and current in parent.body:
                if any(_suppress_names(item) & CATCHES for item in parent.items):
                    guarded = True
                    break
            current = parent
        if not guarded:
            found.append((function, node.lineno))
    return found


class ScannerTest(unittest.TestCase):
    """先确认扫描器自己分得清，再拿它去扫包。"""

    def test_value_error_alone_does_not_count(self):
        source = "def f(x):\n    try:\n        return json.loads(x)\n    except ValueError:\n        pass\n"
        self.assertEqual(unguarded(source), [("f", 3)])

    def test_recursion_error_in_the_handler_counts(self):
        source = (
            "def f(x):\n    try:\n        return json.loads(x)\n"
            "    except (ValueError, RecursionError):\n        pass\n"
        )
        self.assertEqual(unguarded(source), [])

    def test_a_try_around_the_enclosing_definition_does_not_count(self):
        source = (
            "def outer(x):\n    try:\n        def inner():\n            return json.loads(x)\n"
            "    except Exception:\n        pass\n"
        )
        self.assertEqual(unguarded(source), [("inner", 4)])

    def test_handlers_and_else_blocks_are_not_protected_by_their_own_try(self):
        source = (
            "def f(x):\n    try:\n        pass\n    except Exception:\n"
            "        return json.loads(x)\n"
        )
        self.assertEqual(unguarded(source), [("f", 5)])


class PackageTest(unittest.TestCase):
    def test_every_parse_site_survives_absurd_nesting(self):
        missing, used = [], set()
        for path in sorted(PACKAGE.rglob("*.py")):
            source = path.read_text(encoding="utf-8", errors="replace")
            for function, line in unguarded(source):
                key = (path.relative_to(PACKAGE).as_posix(), function)
                if key in ELSEWHERE:
                    used.add(key)
                else:
                    missing.append(f"xiaoyu/{key[0]}:{line}（{function}）")
        self.assertFalse(
            missing,
            "这些解析点接不住 RecursionError——给包住它的 except 补上，"
            "或登记进 ELSEWHERE 并写明由谁来接：\n  " + "\n  ".join(missing),
        )
        stale = sorted(set(ELSEWHERE) - used)
        self.assertFalse(stale, f"ELSEWHERE 里这些登记已经对不上任何解析点，删掉：{stale}")


if __name__ == "__main__":
    unittest.main()
