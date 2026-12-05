"""识别可以按 Git 自身退出码跟踪的推送。不是权限白名单。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import command_check, gitsafe

# 只自动托管独立字面命令，不改写 shell 脚本、重定向或参数展开。
_ARG = r'''(?:[\w./:@%+=,-]+|"[\w ./@:%+=,-]*"|'[\w ./@:%+=,-]*')'''
_DIRECT = re.compile(rf"(?:[\w./-]+/)?git(?:\.exe)?[ \t]+push(?:[ \t]+{_ARG})*")
SEPARATE = ("ERROR: 请单独调用 git push（使用字面参数），不要串接准备步骤、管道或重定向。"
            "输出由后台任务完整记录，用 task_output 查看；本次没有启动命令。")


def form(command: str) -> str:
    """direct / compound / 空。只改变可识别推送的调度，不赋予执行许可。"""
    if 'push' not in command:
        return ''
    if _DIRECT.fullmatch(command.strip()):
        return 'direct'

    def hit(name: str, argv: list[str]) -> str | None:
        if name not in ('git', 'git.exe'):
            return None
        args = iter(argv[1:])
        for arg in args:
            if arg in ('-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path', '--config-env'):
                next(args, None)
            elif not arg.startswith('-'):
                return 'push' if arg == 'push' else None
        return None

    return 'compound' if command_check._scan_command(command, hit) == 'push' else ''


def review(workspace: Path, command: str) -> str:
    """HEAD 只是供人核对的当前检出点，不能冒充任意 refspec 的源提交。"""
    head = '未知'
    try:
        argv, env = gitsafe.prepare(['rev-parse', '--verify', 'HEAD'], workspace)
        value = subprocess.run(argv, cwd=workspace, env=env, capture_output=True,
                               timeout=3, check=True).stdout.strip()
        if re.fullmatch(rb'[0-9a-f]{40,64}', value):
            head = value[:12].decode('ascii')
    except (OSError, subprocess.SubprocessError):
        pass
    return f'仓库：{workspace}；当前 HEAD：{head}；推送命令：{command}'


def failure_summary(path: Path) -> str:
    """日志是命令输出，不把其中的文字拼入系统通知。只读尾段，避免读整个长日志。"""
    try:
        with path.open('rb') as handle:
            handle.seek(max(0, handle.seek(0, 2) - 65536))
            tail = handle.read(65536).decode('utf-8', errors='replace')
    except OSError:
        tail = ''
    cases = re.findall(r'^(?:FAIL|ERROR): ([^\r\n]{1,240})', tail, re.M)
    evidence = '日志报告测试失败：' + '；'.join(cases[:5]) + '。' if cases else ''
    return evidence + '远端结果未核实。先查原任务日志或只读核对远端，不要重推来诊断。'
