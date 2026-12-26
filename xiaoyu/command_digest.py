"""一条 shell 命令在终端汇总行上该怎么记：只读探索的归类，与 git 操作的摘要。

只服务展示，不参与任何放行判断（那是 permissions / command_check 的事）：
这里认错了，后果是汇总行上的一个词不准，命令原文与输出仍在留底里。所以判定
从严——拿不准就返回空，让调用方按普通命令计数。
"""

from __future__ import annotations

import re
import shlex

#  归类名沿用内置只读工具的名字：汇总行上「读文件 / 搜索 / 列目录」各只有一个计数，
#  cat 一个文件和调一次 read_file 对读的人是同一件事
READ = "read_file"
SEARCH = "grep"
LIST = "list_files"

_SEARCH_HEADS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "find", "fd", "locate", "which"}
_READ_HEADS = {"cat", "bat", "nl", "less", "more", "file", "stat"}
_LIST_HEADS = {"ls", "tree", "eza", "exa", "du"}
#  管道里只做裁剪 / 整形的命令：自己不决定归类，单独出现时算读文件
_FILTER_HEADS = {"head", "tail", "wc", "sort", "uniq", "cut", "tr", "column"}
#  不读不写、只是铺路的命令：不影响归类
_NEUTRAL_HEADS = {"cd", "echo", "printf", "true", "pwd"}
_SEPARATORS = {"|", "&&", "||", ";"}
#  能让 find / sort 动手或写文件的参数：出现就不算只读
_ACTING_FLAGS = ("-exec", "-ok", "-delete", "-fprint", "-fls", "-o", "--output")
#  不改变"只读"性质的重定向：丢弃输出、合并错误流
_HARMLESS_REDIRECT = re.compile(r"\d?>&\d|&?\d?>\s*/dev/null")


def read_kind(command: str) -> str:
    """整条命令只是在读 / 搜 / 列目录时返回归类名，否则返回空串。

    每一段（按 | && || ; 切开）的命令头都得在名单里；出现写重定向、命令替换、
    后台符、环境变量赋值前缀等任何名单之外的写法，一律不归类。
    """
    stripped = _HARMLESS_REDIRECT.sub(" ", command)
    if any(mark in stripped for mark in ("`", "$(", "<(", ">(", "\n")):
        return ""
    lexer = shlex.shlex(stripped, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return ""
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _SEPARATORS:
            segments.append([])
        elif token and all(char in "();<>|&" for char in token):
            return ""
        else:
            segments[-1].append(token)
    heads: set[str] = set()
    for segment in segments:
        if not segment:
            return ""
        head = segment[0].rsplit("/", 1)[-1]
        if "=" in head or any(arg.startswith(_ACTING_FLAGS) for arg in segment[1:] if head in ("find", "fd", "sort")):
            return ""
        if head not in _SEARCH_HEADS | _READ_HEADS | _LIST_HEADS | _FILTER_HEADS | _NEUTRAL_HEADS:
            return ""
        heads.add(head)
    if heads & _SEARCH_HEADS:
        return SEARCH
    if heads & _READ_HEADS:
        return READ
    if heads & _LIST_HEADS:
        return LIST
    return READ if heads & _FILTER_HEADS else ""


_GIT_COMMIT = re.compile(r"\bgit\b[^|;&]*\bcommit\b")
_GIT_PUSH = re.compile(r"\bgit\b[^|;&]*\bpush\b")
_GH_PR = re.compile(r"\bgh\s+pr\s+(create|merge|close)\b")
#  git commit 成功时的那一行：[分支 abc1234] 说明
_COMMIT_LINE = re.compile(r"\[[^\s\]]+(?: \(root-commit\))? ([0-9a-f]{7,40})\]")
#  git push 的结果行：`abc..def  main -> main`、` * [new branch]  x -> x`
_PUSH_LINE = re.compile(r"->\s+(\S+)")
_PR_URL = re.compile(r"/pull/(\d+)")
_PR_VERBS = {"create": "创建", "merge": "合并", "close": "关闭"}


def git_ops(command: str, output: str) -> list[str]:
    """这条命令成功做成的 git 操作，各一个短语（"提交 abc1234"、"推送到 main"、
    "创建 PR #12"）；不是 git 操作或从输出里认不出结果就返回空列表。

    只认输出里有凭据的：命令里写了 git commit 但没有提交行（没有改动可提交、
    被钩子拦下），不算做成。
    """
    ops: list[str] = []
    if _GIT_COMMIT.search(command):
        found = _COMMIT_LINE.search(output)
        if found:
            verb = "修订提交" if "--amend" in command else "提交"
            ops.append(f"{verb} {found.group(1)[:7]}")
    if _GIT_PUSH.search(command):
        found = _PUSH_LINE.search(output)
        if found:
            ops.append(f"推送到 {found.group(1)}")
    pr = _GH_PR.search(command)
    if pr:
        found = _PR_URL.search(output) or re.search(r"\bpr\s+\w+\s+#?(\d+)\b", command)
        if found:
            ops.append(f"{_PR_VERBS[pr.group(1)]} PR #{found.group(1)}")
    return ops
