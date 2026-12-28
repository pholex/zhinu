"""CI 装的可选扩展与 pyproject 的扩展表对账。

依赖可选扩展的用例在缺包时是跳过而不是失败，运行照样是绿的——CI 漏装一个扩展，
那一片用例就悄悄不跑了，没有任何信号。这里把「CI 该装哪些」钉在 pyproject 的
扩展表上：新增扩展而没进 ci.yml 的安装行，或者安装行里写了不存在的扩展，都失败。
"""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

#  CI 有意不装的扩展，每个都要写明理由；依赖它的用例在 CI 上按各自的探针跳过
NOT_INSTALLED_IN_CI = {
    "browser": "装完还要另外下载浏览器内核；相关用例按「playwright/chromium 未就绪」跳过",
}

_INSTALL_LINE = re.compile(r"pip install -e '\.\[([^\]]*)\]'")


def declared_extras() -> set[str]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return set(tomllib.load(handle)["project"]["optional-dependencies"])


def installed_extras() -> set[str]:
    found = _INSTALL_LINE.findall(WORKFLOW.read_text(encoding="utf-8", errors="replace"))
    if len(found) != 1:
        raise AssertionError(f"ci.yml 里应当恰好有一行带扩展的可编辑安装，实际找到 {len(found)} 行")
    return {name.strip() for name in found[0].split(",") if name.strip()}


@unittest.skipUnless(WORKFLOW.is_file(), "不在源码仓里（没有 .github/workflows）")
class CiExtrasTest(unittest.TestCase):
    def test_ci_installs_every_extra_that_is_not_exempt(self):
        missing = declared_extras() - installed_extras() - set(NOT_INSTALLED_IN_CI)
        self.assertFalse(
            missing,
            f"pyproject 声明了扩展 {sorted(missing)}，ci.yml 的安装行却没装——依赖它的用例会在 CI 上"
            "整片跳过。把它加进安装行，或在 NOT_INSTALLED_IN_CI 里登记不装的理由",
        )

    def test_ci_install_line_names_only_declared_extras(self):
        self.assertFalse(installed_extras() - declared_extras())

    def test_exemptions_are_real_and_not_also_installed(self):
        self.assertFalse(set(NOT_INSTALLED_IN_CI) - declared_extras())
        self.assertFalse(set(NOT_INSTALLED_IN_CI) & installed_extras())
        for name, reason in NOT_INSTALLED_IN_CI.items():
            self.assertTrue(reason.strip(), name)


if __name__ == "__main__":
    unittest.main()
