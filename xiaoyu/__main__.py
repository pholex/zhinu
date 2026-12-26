"""`python -m xiaoyu` 与 console script 共用的入口。

`term log` / `term info` 在导入 cli 之前就拦下来走快路径：cli 一导入就把
agent / tools 整套带进来（几百毫秒），而这两个子命令是给 shell 钩子和提示符
用的，每条命令、每个提示符都可能调一次，等不起。`chrome host` 同理（Chrome 每次
连接拉起一次），且它的 stdout 是协议流，越少导入越少意外输出。其余一切照旧交给 cli.main。
"""

from __future__ import annotations

import os
import sys

#  读端先走了（`xiaoyu … | head -1`）时的退出码：与被 SIGPIPE 结束的程序一致
_PIPE_CLOSED = 141


def main(argv: list[str] | None = None) -> int:
    """入口。输出管道被对面关掉时安静地退出。

    Python 把 SIGPIPE 忽略掉了，写不出去是一个 BrokenPipeError：不接的话，要么是
    一屏回溯，要么（内容还在缓冲里时）是解释器收尾那句"Exception ignored while
    flushing sys.stdout"加退出码 120——对一条再普通不过的管道用法来说都不像话。
    只认"坏的确实是标准输出"：别处的管道（MCP server、钩子）断了是另一回事，照常上抛。
    """
    try:
        try:
            code = _dispatch(argv)
        except SystemExit:
            #  argparse 的 --help / --version 是抛 SystemExit 出来的：内容同样还在缓冲里
            _flush_stdout()
            raise
        _flush_stdout()
        return code
    except BrokenPipeError:
        if not _stdout_is_closed():
            raise
        return _PIPE_CLOSED


def _flush_stdout() -> None:
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except ValueError:
            pass  # 已经被关掉的流：没有东西可冲


def _stdout_is_closed() -> bool:
    """标准输出是不是写不出去了；是的话顺手换成空设备，解释器收尾时不再报一次。"""
    try:
        _flush_stdout()
    except BrokenPipeError:
        pass
    except OSError:
        return False
    else:
        return False
    try:
        sink = os.open(os.devnull, os.O_WRONLY)
        os.dup2(sink, sys.stdout.fileno())
        os.close(sink)
    except (OSError, ValueError, AttributeError):
        pass
    return True


def _dispatch(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "chrome" and argv[1] == "host":
        #  Chrome 每次连接都拉起一次，且 stdout 是协议流：不导入 cli（见 chrome_host）
        from .chrome_host import host_main

        return host_main(argv[2:])
    if len(argv) >= 2 and argv[0] == "term" and argv[1] in ("log", "info"):
        from .term import fast_command

        return fast_command(argv[1:])
    from .cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
