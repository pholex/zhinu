"""独立安装版的浮窗应用用它查、存 OpenAI 密钥。羽瞳没有自己的配置：读写的都是小羽的用户配置，
装了小羽的人两边共用一份。

    setup.py check    配了返回 0，没配返回 1
    setup.py save     从标准输入读一个密钥，写进小羽的用户级 .env（只覆盖这一项）

密钥只从标准输入来，不走命令行参数：参数别的进程看得见。
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

import xiaoyu  # noqa: E402
from xiaoyu.config import find_api_key, save_user_env  # noqa: E402

KEY = "OPENAI_API_KEY"


def main(argv: list[str]) -> int:
    action = argv[1] if len(argv) > 1 else ""
    if action == "check":
        #  与小羽找密钥的办法一致：环境变量、.env、钥匙串里的同名条目都算配了
        xiaoyu.load_dotenv()
        try:
            return 0 if find_api_key((KEY,)) else 1
        except Exception:  # noqa: BLE001 —— 写了引用却解不开，也是没配好
            return 1
    if action == "save":
        value = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
        if not value or any(ch.isspace() for ch in value) or "\ufffd" in value:
            print("密钥是空的，或者中间有空白、乱码")
            return 2
        try:
            save_user_env({KEY: value})
        except Exception as error:  # noqa: BLE001 —— 原样告诉界面，别让用户以为存上了
            print(f"{type(error).__name__}: {error}")
            return 3
        return 0
    print(__doc__)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv))
