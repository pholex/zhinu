"""测试包入口的隔离基线（tests/__init__.py）还在不在。

基线一旦被删或被改坏，没有哪个用例会立刻红：泄漏的是开发机的真配置，后果是别的
用例在某些机器上、按某种顺序跑时才出错。这里直接对基线断言。
"""

import os
import unittest
from pathlib import Path
from unittest import mock

from xiaoyu import config


class DotenvDiscoveryTest(unittest.TestCase):
    def test_real_env_files_are_out_of_reach(self) -> None:
        """从仓库根跑测试时，当前目录与仓库根的 .env 是开发者的真配置，一个都不该读到。"""
        with mock.patch.dict(os.environ):
            self.assertEqual(config.load_dotenv(), [])

    def test_override_points_inside_the_throwaway_config_dir(self) -> None:
        target = Path(os.environ["XIAOYU_ENV_FILE"])
        self.assertFalse(target.exists())
        self.assertEqual(target.parent, Path(os.environ["XDG_CONFIG_HOME"]))


if __name__ == "__main__":
    unittest.main()
