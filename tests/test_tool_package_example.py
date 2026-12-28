"""examples/tool-package 与 docs/tool-packages.md 的对账。不打网络、不装包。

样本是给第三方照抄的：它坏了或文档说的行为变了，这里先红。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import tempfile
import tomllib
import types
import unittest
from pathlib import Path
from unittest import mock

import xiaoyu
from xiaoyu.tools import load_plugin_tools

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "tool-package"
DOC = ROOT / "docs" / "tool-packages.md"


def load_example():
    spec = importlib.util.spec_from_file_location(
        "orders_tools_example", EXAMPLE / "src" / "orders_tools" / "__init__.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ToolPackageExampleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.orders = root / "orders.json"
        self.orders.write_text(
            json.dumps({"A1001": {"status": "paid", "amount": 128.5, "note": ""}}),
            encoding="utf-8",
        )
        self.config = xiaoyu.Config(base_url="x", model="x", workspace=root, enable_mcp=False)
        self.module = load_example()
        env = mock.patch.dict(os.environ, {"ORDERS_FILE": str(self.orders)})
        env.start()
        self.addCleanup(env.stop)

    def toolbox(self) -> xiaoyu.Toolbox:
        entry = types.SimpleNamespace(name="orders", load=lambda: self.module.make_tools)
        with mock.patch("importlib.metadata.entry_points", return_value=[entry]):
            return xiaoyu.Toolbox(self.config)

    def test_entry_point_names_the_factory(self):
        project = tomllib.loads((EXAMPLE / "pyproject.toml").read_text(encoding="utf-8"))
        target = project["project"]["entry-points"]["xiaoyu.tools"]["orders"]
        module_name, _, attribute = target.partition(":")
        self.assertEqual(module_name, "orders_tools")
        self.assertTrue(callable(getattr(self.module, attribute)))

    def test_factory_returns_public_tools(self):
        tools = self.module.make_tools(self.config)
        self.assertEqual([tool.name for tool in tools], ["lookup_order", "cancel_order"])
        for tool in tools:
            self.assertIsInstance(tool, xiaoyu.Tool)

    def test_read_only_tool_skips_approval_and_write_tool_asks(self):
        box = self.toolbox()
        lookup, cancel = box.get("lookup_order"), box.get("cancel_order")
        assert lookup is not None and cancel is not None
        self.assertFalse(lookup.requires_approval)
        self.assertTrue(lookup.untrusted)
        self.assertTrue(cancel.requires_approval)

    def test_tools_run_through_the_toolbox(self):
        box = self.toolbox()
        self.assertEqual(json.loads(box.run("lookup_order", {"order_id": "A1001"}))["status"], "paid")
        self.assertTrue(box.run("lookup_order", {"order_id": "none"}).startswith("ERROR:"))
        #  缺必填参数：基础检查拦下，不进 handler
        self.assertIn("order_id", box.run("lookup_order", {}))
        self.assertIn("已取消", box.run("cancel_order", {"order_id": "A1001", "reason": "重复下单"}))
        self.assertEqual(json.loads(self.orders.read_text(encoding="utf-8"))["A1001"]["status"], "cancelled")
        #  幂等：第二次不重复写
        self.assertIn("未重复操作", box.run("cancel_order", {"order_id": "A1001", "reason": "重复下单"}))

    def test_check_fn_hides_tools_without_the_backing_file(self):
        box = self.toolbox()
        with mock.patch.dict(os.environ, {"ORDERS_FILE": ""}):
            names = [schema["function"]["name"] for schema in box.schemas()]
            self.assertNotIn("lookup_order", names)
            self.assertIn("不可用", box.run("lookup_order", {"order_id": "A1001"}))
        #  仍在登记表里：/tools 会把它标成不可用
        self.assertIn("lookup_order", box.names())

    def test_switch_turns_tool_packages_off(self):
        entry = types.SimpleNamespace(name="orders", load=lambda: self.module.make_tools)
        config = xiaoyu.Config(base_url="x", model="x", workspace=self.config.workspace,
                               enable_mcp=False, enable_plugins=False)
        with mock.patch("importlib.metadata.entry_points", return_value=[entry]):
            self.assertNotIn("lookup_order", xiaoyu.Toolbox(config).names())

    def test_explicit_selection_matches_entry_and_distribution(self):
        """文档「在 SDK 里使用」：按（发行包名, 入口名）点名，对不上就报错。"""
        entry = types.SimpleNamespace(
            name="orders", load=lambda: self.module.make_tools,
            dist=types.SimpleNamespace(name="orders-tools"),
        )
        with mock.patch("importlib.metadata.entry_points", return_value=[entry]):
            tools = load_plugin_tools(self.config, selected=(("orders_tools", "orders"),))
            self.assertEqual(len(tools), 2)
            with self.assertRaises(ValueError):
                load_plugin_tools(self.config, selected=(("orders-tools", "missing"),))


class ToolPackageDocTest(unittest.TestCase):
    def setUp(self):
        self.text = DOC.read_text(encoding="utf-8")

    def test_field_table_matches_tool_dataclass(self):
        import dataclasses

        section = self.text[self.text.index("## `Tool` 的字段"):self.text.index("## 运行时行为")]
        documented = set(re.findall(r"^\| `([a-z_]+)` \|", section, flags=re.M))
        fields = {field.name for field in dataclasses.fields(xiaoyu.Tool)}
        #  coerce_arguments 在正文里单独说明不属于契约，不进字段表
        self.assertEqual(documented, fields - {"coerce_arguments"})
        self.assertIn("coerce_arguments", section)

    def test_doc_uses_the_real_group_switch_and_example(self):
        from xiaoyu.tools import PLUGIN_GROUP

        self.assertIn(f'[project.entry-points."{PLUGIN_GROUP}"]', self.text)
        self.assertIn("XIAOYU_ENABLE_PLUGINS", self.text)
        self.assertIn("../examples/tool-package/", self.text)
        self.assertNotIn("from xiaoyu.tools import Tool    # 对", self.text)


if __name__ == "__main__":
    unittest.main()
