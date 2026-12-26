"""对照测量：收尾步带不带工具表，对服务端前缀缓存命中的影响。

真调模型，花真钱（每次运行 5 个请求、各两三万输入 token）。跑法：

    python experiments/wrapup_cache_probe.py keep deepseek-flash
    python experiments/wrapup_cache_probe.py drop deepseek-flash

keep = 现在的做法（工具表照发）；drop = 以前的做法（收尾步不带 tools）。
脚本把单轮工具调用上限压到 4、关掉延期，让一个要读 6 个文件的任务必然撞顶，
然后逐个请求打印输入与缓存命中数——看最后一行（收尾步）。

每次运行在提示词末尾加一个随机数：同一段历史连发两次，第二次会吃到第一次
留下的缓存，两种做法就比不出差别了。工作区是临时目录，只用只读工具。
结论记在 runtime-measurements.md「收尾步的前缀缓存」。
"""

from __future__ import annotations

import contextlib
import io
import json
import random
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xiaoyu import agent as agent_module  # noqa: E402
from xiaoyu import cli  # noqa: E402

FILES = "abcdef"


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("keep", "drop"):
        print(__doc__)
        return 2
    variant, model = sys.argv[1], sys.argv[2]
    agent_module.Agent._WRAPUP_KEEPS_TOOLS = variant == "keep"
    original = agent_module.Agent.__init__

    def capped(self, config, *args, **kwargs):
        config.max_iterations = 4
        config.turn_extension = 0
        original(self, config, *args, **kwargs)

    agent_module.Agent.__init__ = capped
    names = "、".join(f"{name}.txt" for name in FILES)
    prompt = (
        f"依次读取 {names}，每一步只调用一次 read_file 读一个文件，不要并行、"
        f"不要用别的工具；全部读完后说出每个文件的行数。（第 {random.randrange(10**6)} 次）"
    )
    with tempfile.TemporaryDirectory() as workspace:
        for name in FILES:
            lines = [f"这是文件 {name} 的内容。"]
            lines += [f"记录 {name}-{index:03d}：示例数据行，用来占一些篇幅。" for index in range(120)]
            (Path(workspace) / f"{name}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(
                ["--model", model, "--workspace", workspace, "--output-format", "stream-json", prompt]
            )
    rows, ignored, result = [], "", ""
    for line in buffer.getvalue().splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        usage = event.get("usage") or {}
        if event.get("kind") == "request.ended" and usage.get("prompt_tokens") is not None:
            #  没有 usage 的是失败后重试掉的请求，不算一步
            rows.append((usage.get("prompt_tokens"), usage.get("cached_tokens")))
        elif event.get("kind") == "notice" and "尝试调用工具" in str(event.get("text")):
            ignored = str(event.get("text"))
        elif event.get("kind") == "result":
            result = str(event.get("result") or "")[:60].replace("\n", " ")
    print(f"{model} [{variant}] exit={code}")
    for index, (prompt_tokens, cached) in enumerate(rows, 1):
        tail = "  <- 收尾步" if index == len(rows) else ""
        print(f"  请求 {index}: in {prompt_tokens}  cached {cached}{tail}")
    print(f"  收尾正文: {result!r} {ignored}")
    return code


if __name__ == "__main__":
    sys.exit(main())
