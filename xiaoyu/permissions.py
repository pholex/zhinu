"""权限规则：allow / deny 规则 + 会话内授权（按小羽体量收敛的权限管线）。

三条要点：
1. **deny 规则是 bypass-immune**：用户显式配置的 deny 连 --yolo 都不放行——
   与 tools.py 的硬拦截（hardline）同级，是"绝不"而不是"想不想"。
   bash 的 deny 既配原文段、也配剥开之后的每一层（command_check.any_layer）：
   换路径、加引号、套 env / bash -c 跑的还是同一条命令。
2. **allow 规则免确认**：bash 前缀（如 ``bash(git *)``）、文件路径 glob
   （如 ``write_file(src/*)``）、或整个工具（如 ``read_file``）。
3. **fail-closed**：规则解析不了就当不存在；复合命令（含 ; && || 等）和含
   命令替换 / 重定向的命令不吃 allow 前缀规则——allow 只放行形状简单、
   看得清楚的命令，看不清就退回人工确认。

规则文件（一行一条，# 注释）：
- 用户级：<用户配置目录>/permissions.txt
- 工作区级：<workspace>/.xiaoyu/permissions.txt（项目可入库共享）
行格式：``allow bash(git *)`` / ``deny bash(curl *)`` / ``allow write_file``
"""

from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import shlex
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import bash_ast, command_check, fsguard
from .config import user_config_dir

#  复合命令的分隔符：按这些切开后逐段判定。
#  引号里的分隔符也会被切开——对 allow 是保守方向（多问一次），
#  对 deny 是误伤方向（可能多拦），两边的代价都可接受。
_SEGMENT_SPLIT = re.compile(r"(?:\|\||&&|;|\||&|\n)+")

#  命中这些标记的命令不吃 allow 前缀规则：
#  命令替换能把任意命令藏进"看起来被允许"的前缀里（git commit -m "$(...)"），
#  重定向能借允许的命令写任意文件（echo x > ~/.zshrc）。
_ALLOW_UNSAFE_MARKERS = ("$(", "`", ">")
#  回退路径（Windows 的 PowerShell、缺语法树时）额外认的：引号之外的圆括号与花括号。
#  PowerShell 里 `git log (Remove-Item …)` 的括号是子表达式，先于外层命令求值；
#  `@(…)`、`{…}` 脚本块同理——前缀规则只看得见开头的 `git log`。
#  引号里的不算：单引号是字面量，双引号里只有 `$(` 会求值（上面已拦）。
_GROUPING_MARKERS = ("(", "{")
_QUOTED_SPAN = re.compile(r"'[^']*'|\"(?:[^\"`\\]|[`\\].)*\"")

#  「绝不允许被 allow 的 bash 规则」探针：
#  一条持久 allow 规则若能放行其中任意一条，就等于永久废掉整套权限系统——
#  它们全是"任意代码执行"的入口（shell、解释器 -c/-e、env/sudo/nice 等 wrapper
#  包装、npm run 跑 package.json 里的任意脚本、强制 rm）。判定方式不是黑名单前缀比对，
#  而是拿探针去 fnmatch 试规则本身：`allow bash(python *)` 会命中
#  "python -c …" 探针而被拒，`allow bash(python -m pytest*)` 则不会。
#  wrapper 带选项值的写法（`nice -n 5 *`）探针枚举不完，另由 _wrapped_pattern_reason 按结构判。
_BANNED_ALLOW_PROBES = (
    "bash -c evil", "bash -lc evil", "sh -c evil", "zsh -c evil", "dash -c evil",
    "ksh -c evil", "fish -c evil", "cmd /c evil", "powershell -Command evil",
    "pwsh -Command evil",
    "python -c evil", "python3 -c evil", "py -c evil", "pypy -c evil",
    "node -e evil", "deno eval evil", "bun -e evil", "tsx -e evil", "ts-node -e evil",
    "perl -e evil", "ruby -e evil", "php -r evil", "lua -e evil",
    "julia -e evil", "Rscript -e evil", "osascript -e evil",
    "eval evil",
    #  透传 wrapper（env/sudo/nice/timeout/setsid/xargs…）：`nice *` 等于放行 `nice bash -c …`。
    #  名单取自 command_check 的 wrapper 选项表，那边加一个 wrapper 这里自动跟上
    *(f"{name} evil" for name in sorted(command_check.WRAPPER_NAMES)),
    "npm run evil", "pnpm run evil", "yarn run evil", "npx evil", "bunx evil",
    "rm -rf /",
)

#  剥 wrapper 模式时的递归上限（`nice sudo timeout 5 *` 这类层层包的模式），超限按拒绝处理
_MAX_PATTERN_DEPTH = 8


def banned_allow_reason(rule: "Rule") -> str | None:
    """持久 allow 规则若会放行任意代码执行入口，返回拒绝原因；否则 None。

    只管 allow（deny 越宽越安全），只管 bash（文件工具没有执行语义）。
    整个工具级的 `allow bash`（无 spec）等于放行一切，同样拒绝——
    要免确认请用会话内授权（确认框答 a）或 --yolo，它们退出即失效。
    """
    if rule.behavior != "allow" or rule.tool != "bash":
        return None
    if rule.spec is None:
        return ("allow bash（不带模式）等于永久放行任意命令。"
                "临时放开请在确认框答 a（本会话）或用 --yolo。")
    return _bash_pattern_reason(rule.spec)


@functools.lru_cache(maxsize=1024)
def _bash_pattern_reason(spec: str) -> str | None:
    """一条 bash 模式的判定。每次权限判定都会把全部 allow 规则过一遍，结果按模式缓存。"""
    for probe in _BANNED_ALLOW_PROBES:
        if fnmatch.fnmatch(probe, spec):
            return (f"该模式会放行「{probe.split(' evil')[0].strip()}」这类任意代码执行入口，"
                    "等于永久绕过整套权限系统。请写更窄的规则"
                    "（如 allow bash(python -m pytest*)），或在确认框答 a 做会话级放行。")
    for runner, probe in _RUNNER_PROBES:
        if fnmatch.fnmatch(probe, spec):
            return _runner_reason(runner)
    return _wrapped_pattern_reason(spec, 0)


def _has_glob(token: str) -> bool:
    return any(char in token for char in "*?[")


def _wrapped_pattern_reason(spec: str, depth: int) -> str | None:
    """wrapper 开头的模式（`nice -n 5 *`、`sudo -u root *`、`timeout 30 *`）按结构判。

    探针只写得出 `nice evil` 这种最短形态，wrapper 的选项值却千变万化（-n 5 / -n5 /
    --adjustment=5），枚举不完。所以用 command_check 同一张选项表剥开 wrapper，
    看里面放行的是什么：
    - 里面的命令模式能匹配任意命令（纯通配）或命中探针 → 借 wrapper 放行任意代码执行；
    - 通配符落在选项值 / 位置参数里（`timeout -s KILL *`）→ 它能连命令本身一起吞掉；
    - 剥出来的还是 wrapper（`nice sudo *`）→ 接着剥。
    """
    tokens = spec.split()
    head = tokens[0].rsplit("/", 1)[-1] if tokens else ""
    if _has_glob(head):
        #  wrapper 名本身带通配（`*nice -n 5 *`、`n?ce …`、`[s]udo …`）：unwrap 认不出名字，
        #  不拦就原样放行。逐个代入它能匹配上的 wrapper 名再判，任一代入被拒即拒
        for name in sorted(command_check.WRAPPER_NAMES | _RUNNER_HEADS):
            if fnmatch.fnmatch(name, head) and _wrapped_pattern_reason(
                " ".join([name, *tokens[1:]]), depth + 1
            ):
                return (f"该模式的开头「{tokens[0]}」能匹配「{name}」，会借它放行里面的任意命令，"
                        "等于永久绕过整套权限系统。请写到具体命令（如 allow bash(timeout 60 pytest*)），"
                        "或在确认框答 a 做会话级放行。")
        return None
    try:
        inners = command_check.unwrap_argv(tokens)
    except ValueError:
        inners = [["*"]]  # 选项分叉多到剥不完：按最宽的情况处理
    if inners is None:
        return _runner_pattern_reason(tokens, depth)
    reason = (f"该模式会借「{tokens[0]}」放行里面的任意命令，等于永久绕过整套权限系统。"
              "请写到具体命令（如 allow bash(timeout 60 pytest*)），或在确认框答 a 做会话级放行。")
    if depth >= _MAX_PATTERN_DEPTH:
        return reason
    if not inners and any(_has_glob(token) for token in tokens[1:]):
        return reason
    for inner in inners:
        #  候选是模式的尾巴时，前面被当成选项/位置参数吃掉的部分不许带通配；
        #  不是尾巴（env -S 拆出来的、su -c 的脚本）就整条模式都不许带通配
        is_tail = 0 < len(inner) < len(tokens) and tokens[len(tokens) - len(inner):] == inner
        consumed = tokens[1:len(tokens) - len(inner)] if is_tail else tokens[1:]
        if any(_has_glob(token) for token in consumed):
            return reason
        text = " ".join(inner)
        if text and _inner_pattern_banned(text, depth):
            return reason
    return None


def _inner_pattern_banned(text: str, depth: int) -> bool:
    """剥出来的那条命令模式：能匹配任意命令、命中探针、或本身又是一层包装且里面不干净。"""
    if fnmatch.fnmatch("evil", text) or any(
        fnmatch.fnmatch(probe, text) for probe in _BANNED_ALLOW_PROBES
    ):
        return True
    return _wrapped_pattern_reason(text, depth + 1) is not None


def _runner_reason(runner: str) -> str:
    return (f"该模式会借「{runner}」放行里面的任意代码执行入口，等于永久绕过整套权限系统。"
            "请写到具体命令（如 allow bash(uv run pytest*)），或在确认框答 a 做会话级放行。")


def _runner_pattern_reason(tokens: list[str], depth: int) -> str | None:
    """透传运行器开头的模式（`uv run python *`、`npx tsx *`）按结构判，与 wrapper 同理：

    运行器后面跟的是另一条命令，`uv run python *` 放行的是 `uv run python -c …`。
    跳过运行器自己的选项，看里面放行的是什么；通配符落在被跳过的部分、或者贴在
    运行器子命令上（`uv run*`）→ 它能连里面的命令一起吞掉。
    """
    head = tokens[0].rsplit("/", 1)[-1] if tokens else ""
    if head in _PASSTHROUGH_HEADS:
        starts = [1]
    else:
        subs = [sub for runner, sub in _PASSTHROUGH_RUNNERS if runner == head]
        if not subs:
            return None
        starts = []
        for index in command_check.command_starts(tokens, 1):
            if not any(fnmatch.fnmatch(sub, tokens[index]) for sub in subs):
                continue
            if "*" in tokens[index] or any(_has_glob(token) for token in tokens[1:index]):
                return _runner_reason(" ".join([head, *subs[:1]]))
            starts.append(index + 1)
    for start in starts:
        reason = _runner_reason(" ".join(tokens[:start]))
        if depth >= _MAX_PATTERN_DEPTH:
            return reason
        for index in command_check.command_starts(tokens, start):
            if any(_has_glob(token) for token in tokens[start:index]):
                return reason
            if _inner_pattern_banned(" ".join(tokens[index:]), depth):
                return reason
    return None


#  「总是允许」建议规则里按子命令粒度放行的 CLI：第二个词是子命令，
#  git status* 比 git * 更贴近用户刚刚批准的那件事（don't-ask-again 的
#  前缀推导原则：按你确认的这条命令的"命令类"放行，不扩大）。
_MULTIWORD_PREFIXES = frozenset({
    "git", "npm", "pnpm", "yarn", "cargo", "docker", "kubectl", "pip", "pip3",
    "uv", "go", "poetry", "gh", "brew", "conda", "make",
    #  云厂商与基础设施的 CLI：第二个词是服务或资源组，`aws s3` 与 `aws iam` 不是一类
    "aws", "gcloud", "az", "aliyun", "terraform", "helm",
})

#  会话授权不给键的命令头：透传 wrapper（含批量执行器 xargs）/ 会把参数当脚本跑的
#  shell 与 eval/trap。它们"放行一次"时用户看的是里面那条命令，下次里面换成别的
#  就不是同一件事了——这类头永远逐次确认，不进会话授权。
_NO_SESSION_KEY = frozenset(
    command_check.WRAPPER_NAMES
    | {"bash", "sh", "zsh", "dash", "ksh", "fish"}
    | {"eval", "trap"}
)


#  子命令式 CLI 的全局选项：出现在子命令**之前**、不改变"这是哪一类操作"的选项。
#  推导命令类时跳过它们再取子命令——`kubectl -n prod get pods` 与 `kubectl get pods`
#  是同一类。只收确知无害的；表里没有的前导选项一律推不出范围（逐次确认），
#  绝不退回"整个命令头"：那会让批准一条只读查询变成放行该 CLI 的全部子命令。
#  flags = 不带值；valued = 下一个词是它的值（--opt=value 粘连形态按选项名查同一张表）。
_COMMON_FLAGS = frozenset({"-q", "--quiet", "-v", "--verbose", "--no-color"})
_GLOBAL_OPTIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "git": (frozenset({"--no-pager", "--no-replace-objects", "--no-optional-locks",
                       "--literal-pathspecs", "--bare"}), frozenset()),
    "kubectl": (frozenset(), frozenset({"-n", "--namespace", "--context", "--cluster",
                                        "--user", "--request-timeout"})),
    "docker": (frozenset({"-D", "--debug"}),
               frozenset({"-c", "--context", "-l", "--log-level"})),
    "gh": (frozenset(), frozenset({"-R", "--repo"})),
    "npm": (_COMMON_FLAGS | {"-s", "--silent"}, frozenset({"--prefix"})),
    "pnpm": (_COMMON_FLAGS | {"-s", "--silent", "-r", "--recursive", "-w", "--workspace-root"},
             frozenset({"-F", "--filter", "-C", "--dir"})),
    "yarn": (_COMMON_FLAGS | {"-s", "--silent"}, frozenset({"--cwd"})),
    "cargo": (_COMMON_FLAGS | {"--locked", "--offline", "--frozen"}, frozenset({"--color"})),
    "pip": (_COMMON_FLAGS | {"--no-cache-dir", "--disable-pip-version-check", "--no-input",
                             "--isolated"}, frozenset()),
    "uv": (_COMMON_FLAGS | {"--offline", "--no-cache", "--no-progress"}, frozenset({"--color"})),
    "poetry": (_COMMON_FLAGS | {"-vv", "-vvv", "-n", "--no-interaction", "--no-ansi", "--ansi",
                                "--no-plugins"}, frozenset()),
    "brew": (_COMMON_FLAGS | {"-d", "--debug"}, frozenset()),
    "make": (frozenset({"-s", "--silent", "-k", "--keep-going", "-B", "--always-make"}),
             frozenset()),
    "go": (frozenset(), frozenset()),
    "conda": (frozenset(), frozenset()),
    "aws": (frozenset({"--no-cli-pager", "--no-paginate", "--debug"}),
            frozenset({"--profile", "--region", "--output"})),
    "gcloud": (_COMMON_FLAGS, frozenset({"--project", "--account", "--configuration"})),
    "az": (frozenset(), frozenset()),
    "aliyun": (frozenset(), frozenset({"--profile", "--region"})),
    "terraform": (frozenset(), frozenset()),
    "helm": (frozenset({"--debug"}), frozenset({"-n", "--namespace", "--kube-context"})),
}
_GLOBAL_OPTIONS["pip3"] = _GLOBAL_OPTIONS["pip"]
_MAKE_JOBS = re.compile(r"-j\d+$")
_CARGO_TOOLCHAIN = re.compile(r"\+[\w.-]+$")

#  脚本运行器：第三个词才是"跑哪个脚本"——`npm run build` 与 `npm run deploy` 不是一件事
_SCRIPT_RUNNERS = frozenset({("npm", "run"), ("pnpm", "run"), ("yarn", "run"), ("bun", "run"),
                             ("npm", "run-script")})

#  透传运行器：后面跟的是另一条命令，范围按里面那条命令算（`uv run pytest` 放行后
#  `uv run python -c …` 照问）。运行器自己的选项不解析——带选项就推不出范围。
#  名单与 command_check 共用：那边剥运行器找危险命令，这边算授权范围
_PASSTHROUGH_RUNNERS = command_check.RUNNER_SUBCOMMANDS
_PASSTHROUGH_HEADS = command_check.RUNNER_HEADS
_RUNNER_HEADS = _PASSTHROUGH_HEADS | {runner for runner, _ in _PASSTHROUGH_RUNNERS}
#  运行器 × 探针：`uv run*`、`uv*python *` 这类通配跨词的模式按词拆不开，拿
#  「运行器 + 任意代码执行入口」的完整命令去试规则本身。运行器带选项的写法探针
#  枚举不完，另由 _runner_pattern_reason 按结构判。
_RUNNER_PROBES = tuple(
    (runner, f"{runner} {probe}")
    for runner in sorted([*_PASSTHROUGH_HEADS, *(" ".join(pair) for pair in _PASSTHROUGH_RUNNERS)])
    for probe in ("evil", *_BANNED_ALLOW_PROBES)
)

#  名词-动词式子命令：第二个词只是对象类别，第三个词才是操作——`gh repo view` 与
#  `gh repo delete`、`git stash list` 与 `git stash drop` 不是一类
_NESTED_SUBCOMMANDS = frozenset({
    *(("gh", noun) for noun in (
        "pr", "issue", "repo", "release", "run", "workflow", "secret", "variable", "gist",
        "label", "cache", "codespace", "project", "ruleset", "extension", "auth", "config",
        "alias", "ssh-key", "gpg-key", "search")),
    *(("docker", noun) for noun in (
        "compose", "container", "image", "volume", "network", "system", "buildx", "context",
        "builder", "plugin")),
    *(("git", noun) for noun in ("stash", "remote", "worktree", "submodule", "bisect", "notes")),
    *(("kubectl", noun) for noun in ("config", "rollout", "auth")),
    *(("uv", noun) for noun in ("pip", "tool", "python")),
    ("go", "mod"), ("poetry", "env"), ("poetry", "self"), ("brew", "services"),
    ("conda", "env"), ("conda", "config"), ("npm", "config"), ("npm", "cache"),
})

#  解释器：范围取到"跑的是哪个模块/脚本"。-c / -e 之类把参数当代码跑的形态不在
#  无害选项表里，自然推不出范围。各家同一个字母含义不同（python -E 是忽略环境变量，
#  perl -E 是执行代码），所以无害选项按解释器分别列，不共用。
_INTERPRETER = re.compile(
    r"(?:python|pypy)(?:\d+(?:\.\d+)?)?$|(?:py|node|tsx|ts-node|ruby|perl|php|lua|Rscript|julia)$"
)
_PYTHON_FLAGS = frozenset({"-u", "-B", "-q", "-O", "-OO", "-s", "-S", "-E", "-I", "-b", "-d", "-P"})
_INFO_FLAGS = frozenset({"--version", "--help", "-h", "-V"})
_MAX_PREFIX_DEPTH = 4


def _option_name(token: str) -> str:
    return token.split("=", 1)[0] if token.startswith("--") and "=" in token else token


#  持久规则的模式后缀：命令头后面要隔一个空格（`ls *`，否则 `ls*` 连 lsof 一起放行），
#  子命令后面沿用粘连写法（`git status*`），整条精确的不带通配
_EXACT, _AFTER_HEAD, _AFTER_SUB = "", " *", "*"
#  只够会话授权、落不成持久规则的范围：解释器跑脚本文件（python x.py / node x.js）。
#  规则认的是文件名，跑的却是文件内容——内容随时能改，记住一次就等于永久放行
#  任意代码。会话授权退出即失效，仍按脚本给范围。
_SESSION_ONLY = None


def _exact_if_options_only(argv: list[str]) -> tuple[str, int, str] | None:
    """整条命令除了命令头全是选项（`npm -v` / `git --version`）：没有子命令可取，
    范围就是这一条命令本身。后面还跟着位置参数就说不清哪个是子命令——推不出。"""
    if all(token.startswith("-") for token in argv[1:]):
        return " ".join([Path(argv[0]).name, *argv[1:]]), len(argv), _EXACT
    return None


def _stable_prefix(argv: list[str], depth: int = 0) -> tuple[str, int, str | None] | None:
    """一条简单命令的"命令类"：(范围键, 原始 argv 里属于前缀的词数, 规则模式后缀)。

    范围键是归一后的（全局选项已剥掉），给会话授权做相等比较；词数给持久规则
    拼字面前缀用（规则按命令文本匹配，得保留用户实际写的那些选项）。
    后缀为 _SESSION_ONLY 表示这个范围只给会话授权用，不落持久规则。
    推不出返回 None。调用方已经拦过危险命令、注入口与 wrapper 头。
    """
    if not argv or depth > _MAX_PREFIX_DEPTH:
        return None
    head = Path(argv[0]).name
    if head in _NO_SESSION_KEY:
        return None

    if head in _PASSTHROUGH_HEADS:
        return _through_runner(argv, 1, head, depth)

    if _INTERPRETER.match(head):
        harmless = _PYTHON_FLAGS if head.startswith(("python", "pypy")) or head == "py" else frozenset()
        index = 1
        while index < len(argv):
            token = argv[index]
            if token == "-m" and harmless is _PYTHON_FLAGS:
                #  -m 后面是"另一条命令"：python -m pip list 与 python -m pip install
                #  不是一类，范围按模块自己的子命令算
                if index + 1 >= len(argv):
                    return None
                return _through_runner(argv, index + 1, f"{head} -m", depth)
            if head == "tsx" and index == 1 and token == "watch":
                #  tsx watch x.ts：watch 只是运行方式，跑的仍是后面那个脚本
                index += 1
                continue
            if not token.startswith("-"):
                return f"{head} {token}", index + 1, _SESSION_ONLY
            if token in _INFO_FLAGS:
                return _exact_if_options_only(argv)
            if token not in harmless:
                return None
            index += 1
        #  没给脚本的裸解释器从标准输入读代码（echo … | python）：推不出范围
        return None

    if head not in _MULTIWORD_PREFIXES:
        return head, 1, _EXACT if len(argv) == 1 else _AFTER_HEAD

    flags, valued = _GLOBAL_OPTIONS.get(head, (frozenset(), frozenset()))
    index = 1
    while index < len(argv):
        token = argv[index]
        if not token.startswith("-"):
            if head == "cargo" and index == 1 and _CARGO_TOOLCHAIN.match(token):
                index += 1
                continue
            break
        name = _option_name(token)
        if name in valued:
            index += 1 if name != token else 2
        elif token in flags or (head == "make" and _MAKE_JOBS.match(token)):
            index += 1
        else:
            return _exact_if_options_only(argv)
    if index >= len(argv):
        return _exact_if_options_only(argv)
    sub = argv[index]
    if (head, sub) in _PASSTHROUGH_RUNNERS:
        return _through_runner(argv, index + 1, f"{head} {sub}", depth)
    if (head, sub) in _SCRIPT_RUNNERS and index + 1 < len(argv):
        script = argv[index + 1]
        if script.startswith("-"):
            return None
        return f"{head} {sub} {script}", index + 2, _AFTER_SUB
    if (head, sub) in _NESTED_SUBCOMMANDS and index + 1 < len(argv):
        verb = argv[index + 1]
        if not verb.startswith("-"):
            return f"{head} {sub} {verb}", index + 2, _AFTER_SUB
    return f"{head} {sub}", index + 1, _AFTER_SUB


def _through_runner(argv: list[str], start: int, label: str,
                    depth: int) -> tuple[str, int, str | None] | None:
    """透传运行器后面那条命令的范围，拼上运行器前缀。"""
    inner = argv[start:]
    if not inner:
        return label, len(argv), _EXACT
    if inner[0].startswith("-") or command_check.injection_risk_argv(inner):
        return None
    found = _stable_prefix(inner, depth + 1)
    if found is None:
        return None
    key, used, suffix = found
    return f"{label} {key}", start + used, suffix


def _plain_argvs(command: str) -> list[list[str]] | None:
    """命令 → 各段 argv；看不懂返回 None（与 _allowed 同一保守面）。"""
    if os.name != "nt" and bash_ast.available():
        argvs = bash_ast.parse_plain_commands(command)
        return argvs or None
    if any(marker in command for marker in _ALLOW_UNSAFE_MARKERS):
        return None
    argvs = []
    for part in _SEGMENT_SPLIT.split(command):
        if not part.strip():
            continue
        try:
            argvs.append(shlex.split(part))
        except ValueError:
            return None
    return argvs or None


#  会话级升权授权在确认框与 /perm 里的说法：按档位说后果，不甩档位名
ESCALATION_GRANT_TEXT = {
    "danger-full-access": "不套沙箱执行",
    "allow-network": "联网执行",
}


def _escalation_name(grant: tuple[str, str]) -> str:
    """一条会话级升权授权的名字（展示与收回都用它）：`档位:命令键`。"""
    key, tier = grant
    return f"{tier}:{key}"


def command_keys(command: str) -> tuple[str, ...] | None:
    """会话授权键：命令每一段一个键（git status / rg / npm test…）。

    答"本会话允许"记的是这些键，不是工具名——`git status` 上答一次，
    后面 `git status -s` 免问，`git commit`、`curl` 照问。推不出键（看不懂 /
    危险命令 / 参数注入口 / wrapper 与 `sh -c` 这类头）返回 None：这种调用
    只能一次一批。
    """
    command = command.strip()
    if not command or command_check.dangerous_command(command):
        return None
    #  删云上资源、强推这类撤不回来的操作不进会话授权：在 `aws s3 ls` 上答过
    #  "本会话允许"，不该连 `aws s3 rb` 也一并放行
    if command_check.irreversible_command(command):
        return None
    argvs = _plain_argvs(command)
    if argvs is None:
        return None
    keys: list[str] = []
    for argv in argvs:
        if not argv or command_check.injection_risk_argv(argv):
            return None
        found = _stable_prefix(argv)
        if found is None:
            return None
        keys.append(found[0])
    return tuple(keys)


#  升权范围里不算数的「陪跑」命令：只读，不联网，不执行别的程序。沙箱本来就
#  全盘可读，这几个不套沙箱跑也多拿不到什么；模型习惯拿它们裁输出、核对结果
_ESCALATION_READ_ONLY = frozenset({"tail", "head", "wc", "grep"})


def _escalation_bystander(argv: list[str]) -> bool:
    """这一段是不是换目录 / 只读裁剪。头必须是裸名字：`./tail` 是另一个程序。"""
    head = argv[0]
    if head == "cd":
        return len(argv) == 2
    return head in _ESCALATION_READ_ONLY


def escalation_keys(command: str) -> tuple[str, ...] | None:
    """升权会话授权的命令键；推不出返回 None（这次升权只能一次一批）。

    模型发来的很少是裸命令，常见的是 `cd 目录 && ops sync 2>&1 | tail -40`。
    按整条命令要求「单条简单命令」的话，会话授权永远对不上，用户在一场会话里
    为同一个 CLI 一遍遍点头。所以这里看穿三样不改变「谁在沙箱外跑」的东西：
    换目录、描述符之间的合并（`2>&1`）、只读的输出裁剪（见上表）；剩下的每一段
    都必须各自过关——头是裸命令名，有命令键，且推得出持久 allow 规则。任何一段
    过不了，整条推不出。键去重、保持出现顺序。
    """
    command = command.strip()
    if not command or command_check.dangerous_command(command):
        return None
    if command_check.irreversible_command(command):
        return None
    if os.name != "nt" and bash_ast.available():
        argvs = bash_ast.parse_plain_commands(command, fd_merges=True)
    else:
        #  回退路径没有语法树，分不清重定向指向哪：只认单条简单命令
        argvs = _plain_argvs(command)
        if argvs is not None and len(argvs) != 1:
            return None
    if not argvs:
        return None
    keys: list[str] = []
    for argv in argvs:
        if not argv or command_check.injection_risk_argv(argv):
            return None
        if _escalation_bystander(argv):
            continue
        #  命令键只取头的文件名：`./ops` 与 PATH 上的 `ops` 会落到同一个键。沙箱里
        #  这无所谓，不套沙箱时等于放行工作区里任何同名脚本——带路径的头不给范围
        if "/" in argv[0]:
            return None
        found = _stable_prefix(argv)
        spec = _argv_prefix_spec(argv, strict=True)
        if found is None or spec is None or banned_allow_reason(Rule("allow", "bash", spec)):
            return None
        if found[0] not in keys:
            keys.append(found[0])
    return tuple(keys) or None


#  「本会话允许」的粗档位：按工具名前缀把一族工具一次放开。serve 的审批卡把它作为
#  细档（单个工具名）之外的可选项下发，客户端只能在下发的档位里选。目前只有浏览器桥
#  一族——七件写类工具逐个放要点七次；读类工具本来免审，粗档位对它们没有意义。
#  键是档位名（也是 session_allowed 里记的名字），值是 (工具名前缀, 给人看的文案)。
SESSION_SCOPE_FAMILIES: dict[str, tuple[str, str]] = {
    "browser:*": ("browser_", "本会话全部浏览器操作"),
}


#  MCP 工具默认不进工具表，模型经这个转发器点名调用（见 tools.py 的检索模式）。
#  判权限时它不是一个工具，而是参数里点名的那一个
FORWARDER_TOOL = "use_tool"
_FORWARDED_PREFIX = "mcp__"


def call_identity(name: str, args: dict) -> tuple[str, dict]:
    """一次调用在权限上"到底是谁"：返回 (工具名, 参数)。

    转发器调用按它点名的工具算：规则、会话授权、「总是允许」的推导全都落在
    `mcp__<server>__<tool>` 上，与不走检索模式时完全一致。不拆的话所有 MCP 工具
    共用一个名字——`deny mcp__x__delete` 不命中，答一次「本会话允许」就把每个
    server 的每个工具都放行了。点名不成形（不是 MCP 全限定名）的原样返回，
    那种调用本来也执行不了。
    """
    if name != FORWARDER_TOOL:
        return name, args
    target = args.get("tool_name")
    if not isinstance(target, str) or not target.strip().startswith(_FORWARDED_PREFIX):
        return name, args
    inner = args.get("tool_input")
    if isinstance(inner, str):
        #  与转发器自己的宽进口径一致：参数对象偶尔被整个序列化成字符串
        try:
            inner = json.loads(inner)
        except (ValueError, RecursionError):
            inner = None
    return target.strip(), inner if isinstance(inner, dict) else {}


def suggest_allow_rule(name: str, args: dict, workspace: Path) -> Rule | None:
    """从一次待确认的调用推导「总是允许」的持久规则；推不出返回 None。

    确认框的第三个选项靠它：能给用户一条"范围恰好覆盖这类调用"的规则才显示。
    保守四关（推不出就只是少一个选项，不影响允许/拒绝）：
    1. bash 只认单条、能被 bash_ast 白名单解析的简单命令——复合命令、
       重定向、命令替换统统不推导；
    2. 危险命令（强制 rm 等）与参数注入口（git -c / find -exec …）不推导；
    3. 解释器跑脚本文件（python x.py / node x.js，含套在 uv run 等运行器里的）
       不推导：文件内容随时能改，只能逐次确认或会话授权；
    4. 推导结果必须过 banned_allow_reason——python * 这类任意代码执行入口
       在这里就被拦下，不会出现"界面提供了选项、落盘时才报错"。
    """
    name, args = call_identity(name, args)
    #  升权只批本次；普通 allow 规则无法兑现「总是允许」的承诺。
    if name == "bash" and str(args.get("sandbox_permissions") or "").strip():
        return None
    if name == "task_input" or (name == "bash" and args.get("interactive")):
        return None
    if name == "apply_patch":
        return None  # 多目标不能推成一个目录的永久授权
    if name != "bash":
        path = args.get("path")
        if isinstance(path, str) and path:
            candidate = Path(path).expanduser()
            if not candidate.is_absolute():
                candidate = workspace / candidate
            parent = candidate.resolve().parent
            root = workspace.resolve()
            if parent != root and parent.is_relative_to(root):
                #  目录级规则（write_file(src/*)）：与 _match_path 的
                #  工作区相对匹配对齐；根目录或工作区外退回工具级
                return Rule("allow", name, f"{parent.relative_to(root).as_posix()}/*")
        return Rule("allow", name)

    command = str(args.get("command", "")).strip()
    if not command or command_check.dangerous_command(command):
        return None
    if command_check.irreversible_command(command):
        return None
    spec = _bash_prefix_spec(command, strict=True)
    if spec is None:
        return None
    rule = Rule("allow", "bash", spec)
    return None if banned_allow_reason(rule) else rule


def suggest_deny_rule(name: str, args: dict, workspace: Path) -> Rule | None:
    """从一次待确认的调用推导「以后都拒绝」的持久规则；推不出返回 None。

    与 suggest_allow_rule 对称（确认框的"总是允许 / 以后都拒绝"是一对），形态
    与 `/deny` 手写的一致。但 deny 没有 allow 那几道关：deny 宽了只是多拦，
    危险命令、注入口、任意代码执行入口恰恰是用户最想一劳永逸拒掉的。
    推导顺序：能取出稳定前缀就给前缀模式（`deny bash(git push*)`）；只够会话
    授权的形态（解释器跑脚本文件）给整条命令的精确匹配——规则按文件名记，
    拒绝的方向上"记住文件名"没有放行时那个"内容随时能改"的风险；复合命令
    推不出（拒的是哪一段说不清），与 allow 一样少一个选项。
    """
    name, args = call_identity(name, args)
    if name != "bash":
        allow = suggest_allow_rule(name, args, workspace)
        return Rule("deny", name, allow.spec if allow is not None else None)
    command = str(args.get("command", "")).strip()
    if not command:
        return None
    spec = _bash_prefix_spec(command, strict=False)
    return Rule("deny", "bash", spec) if spec is not None else None


def _literal_pattern(text: str) -> str:
    """把命令原文变成只匹配它自己的 fnmatch 模式（通配符转义）。"""
    return re.sub(r"([*?\[])", r"[\1]", text)


def _bash_prefix_spec(command: str, *, strict: bool) -> str | None:
    """一条 bash 命令 → 规则模式（`git status*` / `npm -v`）；推不出返回 None。

    strict 是 allow 的口径：注入口不推导、只够会话授权的范围不落规则。deny 的
    口径（strict=False）放开这两条：注入口按前缀拒、脚本文件按整条命令精确拒。
    复合命令、重定向、命令替换两种口径都不推导。
    """
    argv: list[str] | None
    if os.name != "nt" and bash_ast.available():
        argvs = bash_ast.parse_plain_commands(command)
        if argvs is None or len(argvs) != 1:
            return None
        argv = argvs[0]
    else:
        #  回退路径（缺 tree-sitter / Windows）：与 _allowed 的回退同一保守面——
        #  复合命令、重定向、命令替换一律不推导，argv 用 shlex 切
        if any(marker in command for marker in _ALLOW_UNSAFE_MARKERS):
            return None
        if len([part for part in _SEGMENT_SPLIT.split(command) if part.strip()]) != 1:
            return None
        try:
            argv = shlex.split(command)
        except ValueError:
            return None
    if not argv:
        return None
    spec = _argv_prefix_spec(argv, strict=strict)
    if spec is None and not strict:
        return _literal_pattern(command)
    return spec


def _argv_prefix_spec(argv: list[str], *, strict: bool) -> str | None:
    """一条简单命令的 argv → 前缀规则模式；拼不出"恰好是它"的前缀返回 None。"""
    if strict and command_check.injection_risk_argv(argv):
        return None
    found = _stable_prefix(argv)
    if found is None:
        return None
    _, used, suffix = found
    if suffix is _SESSION_ONLY:
        return None
    literal = argv[:used]
    if any(not token or _has_glob(token) or any(ch.isspace() for ch in token)
           for token in literal):
        #  规则是命令文本上的 fnmatch 模式：前缀里的词自带通配符或空白就拼不出
        #  一条"恰好是它"的模式，宁可不给这个选项
        return None
    #  裸命令（ls）与纯选项命令（npm -v）是精确匹配，宁窄勿宽
    return " ".join(literal) + suffix


#  一次调用的参数里最多看多少个节点。真实调用几十个到头；超过就不再往下看，
#  由调用方按「核对不了」处理（见 _deny_matches）
_TEXT_ARGUMENT_NODES = 20_000


def _fold(text: str) -> str:
    """deny / ask 比较用的形态：同一个字的两种 Unicode 写法算同一个，不分大小写。

    带音标的字母、谚文、假名浊音都有「一个码位」与「基字 + 组合符」两种写法，
    肉眼无差别。macOS 的文件系统把两种写法当同一个名字，规则里写的是一种、
    模型给的路径是另一种时，打开的是同一个文件而规则配不上。只用在收紧的方向
    （deny / ask）：按原样比较的文件系统上只是多拦一点；allow 照旧逐字比较。
    """
    return unicodedata.normalize("NFC", text).casefold()


def _text_arguments(args: dict) -> tuple[list[str], bool]:
    """调用参数里的每一个字符串值，给没有路径参数的工具配模式用。

    一路走到叶子：MCP 工具把参数包一层对象（`{"target": {"database": …}}`）或放进
    对象列表是常态，只看顶层的话写给它们的 deny 规则对这类调用形同虚设。只收值
    不收键——键是工具声明里定死的字段名，拿它配模式会让一条规则拦下每一次调用。

    返回 (字符串列表, 是否看全)。用显式栈而不是递归，病态的深层嵌套打不爆调用栈；
    节点数超过上限就停，第二项为 False。
    """
    found: list[str] = []
    stack: list[object] = [args]
    seen = 0
    while stack:
        value = stack.pop()
        seen += 1
        if seen > _TEXT_ARGUMENT_NODES:
            return found, False
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
    return found, True


@dataclass(frozen=True)
class Rule:
    behavior: str  # "allow" | "deny" | "ask"
    tool: str
    #  None = 整个工具；bash 的 spec 是命令 fnmatch 模式；文件工具的 spec 是路径 glob
    spec: str | None = None

    def __str__(self) -> str:
        target = f"{self.tool}({self.spec})" if self.spec else self.tool
        return f"{self.behavior} {target}"


#  行首关键字不分大小写（Deny / DENY 是同一个意思，没有第二种读法）；工具名照旧
#  区分——它要和注册的名字逐字对上
_RULE_LINE = re.compile(
    r"^(allow|deny|ask)\s+([A-Za-z_][\w-]*)(?:\((.*)\))?\s*$", re.IGNORECASE
)


def parse_rule(text: str) -> Rule | None:
    """解析一条规则；解析不了返回 None。

    坏的 allow 不生效是 fail-closed，坏的 deny / ask 不生效却是护栏没了——所以
    调用方拿到 None 必须让人看见（规则文件加载时逐行报，见 _parse_rules_file）。
    """
    match = _RULE_LINE.match(text.strip())
    if not match:
        return None
    behavior, tool, spec = match.groups()
    if spec is not None:
        spec = spec.strip()
        if not spec:
            #  空括号 bash() 是笔误而不是"整个工具"：宁可无效也不猜意图
            return None
    return Rule(behavior.lower(), tool, spec)


#  常见的叫错名字：写了规则却永远不命中，比写不进去更糟——用户以为护栏在
_TOOL_ALIASES = {
    "shell": "bash",
    "sh": "bash",
    "terminal": "bash",
    "exec": "bash",
    "read": "read_file",
    "write": "write_file",
    "edit": "str_replace",
}
_SECOND_RULE = re.compile(r"\)\s*,\s*[A-Za-z_][\w-]*\s*\(")


def rule_lint(rule: Rule) -> str:
    """规则能解析、但多半不会按用户想的生效：返回一句说明，没问题返回空串。

    只报拿得准的几类，规则本身照常加载——插件工具的名字我们管不着，宁可少报。
    """
    tool = rule.tool
    if not tool.startswith("mcp__"):
        if tool.lower() in _TOOL_ALIASES:
            return f"没有叫 {tool} 的工具，是不是 {_TOOL_ALIASES[tool.lower()]}？"
        if tool != tool.lower():
            return f"工具名区分大小写，内置工具都是小写——是不是 {tool.lower()}？"
    if rule.spec and _SECOND_RULE.search(rule.spec):
        return "一行只能写一条规则，逗号后面的部分被当成了模式的一部分"
    return ""


#  行尾注释：`deny bash(curl *)  # 临时`。不剥的话整行解析不了，规则静默失效。
#  只认"规则主体之后、空白加 #"——模式里的 # 在括号内，不会被误剥
_TRAILING_COMMENT = re.compile(r"^(\S+\s+[A-Za-z_][\w-]*(?:\(.*?\))?)\s+#.*$")


@dataclass(frozen=True)
class RuleTest:
    """规则文件里的自测断言（match/not_match 内联测试）。

    行格式：``#test <expected> <tool> <参数原文>``，如::

        #test allow bash git status
        #test ask bash curl http://x
        #test deny write_file .env

    加载规则时立即对全量规则集断言，失败在启动时报警——规则一多就会互相打架，
    「我写的 git * 意外放行了什么」要在写规则的当下暴露，而不是事后被利用。
    """

    expected: str  # "allow" | "deny" | "ask"
    tool: str
    argument: str  # bash 是命令原文；文件工具是路径
    source: str  # 来源文件，报错用


_TEST_LINE = re.compile(r"^#test\s+(allow|deny|ask)\s+([A-Za-z_][\w-]*)\s+(.+)$")


def _parse_rules_file(path: Path) -> tuple[list[Rule], list[RuleTest]]:
    try:
        #  工作区规则文件来自仓库：指向设备的链接整读读不到头，按读不了处理
        fsguard.require_regular(path)
        #  坏字节不该让整份规则作废：里面的 deny 是用户明令禁止的事，
        #  能认出来的行照常生效
        raw = fsguard.read_config_text(path)
    except (FileNotFoundError, NotADirectoryError):
        return [], []
    except OSError as exc:
        #  文件在、却读不了：里面的 deny / ask 是用户明令要拦的事，不能悄悄当没有
        print(
            f"[权限规则读不了] {path}: {exc} —— 这份文件里的规则（含 deny / ask）都没生效",
            file=sys.stderr,
        )
        return [], []
    rules: list[Rule] = []
    tests: list[RuleTest] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if match := _TEST_LINE.match(line):
            expected, tool, argument = match.groups()
            tests.append(RuleTest(expected, tool, argument.strip(), str(path)))
            continue
        if not line or line.startswith("#"):
            continue
        if match := _TRAILING_COMMENT.match(line):
            line = match.group(1)
        rule = parse_rule(line)
        if rule is None:
            print(
                f"[权限规则被忽略] {path}:{lineno}: {line} —— 解析不了，这一行没生效。"
                "行格式：allow|deny|ask 工具名(模式)，一行一条",
                file=sys.stderr,
            )
            continue
        if reason := banned_allow_reason(rule):
            #  手改文件绕过 add_persistent 的校验也拦得住：坏规则不生效并当场报警
            print(f"[权限规则被忽略] {path}: {rule} —— {reason}", file=sys.stderr)
            continue
        if hint := rule_lint(rule):
            print(f"[权限规则可能不会命中] {path}:{lineno}: {rule} —— {hint}", file=sys.stderr)
        if rule.behavior == "allow" and rule.tool == FORWARDER_TOOL:
            #  照旧生效（写的人可能就是这个意思），但得让他知道范围：早先确认框的
            #  「总是允许」对 MCP 工具落的就是这一条，本意多半只是放行其中一个
            print(
                f"[权限规则范围很宽] {path}:{lineno}: {rule} —— 它放行的是所有 MCP 工具；"
                "只想放行某一个请改成 allow mcp__<server>__<tool>",
                file=sys.stderr,
            )
        rules.append(rule)
    return rules, tests


def user_rules_path() -> Path:
    return user_config_dir() / "permissions.txt"


def workspace_rules_path(workspace: Path) -> Path:
    return workspace / ".xiaoyu" / "permissions.txt"


class Permissions:
    """规则 + 会话授权的判定器。判定顺序（编号固定的有序管线）：

    1. deny 规则 → "deny"（调用方必须无视 auto_approve 执行拦截）
    2. 会话授权（用户在确认框答过 a）→ "allow"
    3. allow 规则 → "allow"
    4. 都没命中 → "ask"（交回 requires_approval / auto_approve 的常规流程）
    """

    def __init__(self, workspace: Path, rules: list[Rule] | None = None) -> None:
        self.workspace = workspace
        self.rules: list[Rule] = list(rules or [])
        #  会话内"全部允许"的工具名（非命令类工具答 a），退出即失效
        self.session_allowed: set[str] = set()
        #  会话内已放行的命令键（见 command_keys）：bash 的会话授权按命令头记，
        #  不按工具名——答一次 a 不该把整个 shell 都交出去
        self.session_commands: set[str] = set()
        #  会话内已放行的沙箱升权：(命令键, 档位)。与 session_commands 分开记——
        #  「这条命令免确认」和「这条命令可以不套沙箱」是两份不同的同意，谁也不含谁
        self.session_escalations: set[tuple[str, str]] = set()

    @classmethod
    def load(cls, workspace: Path, include_workspace: bool = True) -> "Permissions":
        """从用户级 + 工作区级规则文件加载。deny 永远优先，来源不分先后。

        加载完立即跑规则文件里的 #test 自测断言，失败打到 stderr——
        坏规则要在启动时暴露，不能等到被模型撞上。

        include_workspace=False = 工作区未通过 folder trust 门：工作区级规则
        文件整个不读——allow 规则能免确认执行命令，是"clone 即生效"的口子。
        （deny 规则也一并不读：宁可多问，不能让不受信文件参与任何判定。）
        """
        user_rules, user_tests = _parse_rules_file(user_rules_path())
        if include_workspace:
            workspace_rules, workspace_tests = _parse_rules_file(workspace_rules_path(workspace))
        else:
            workspace_rules, workspace_tests = [], []
            if workspace_rules_path(workspace).is_file():
                print(
                    f"[工作区未受信任：{workspace_rules_path(workspace)} 的规则不生效]",
                    file=sys.stderr,
                )
        permissions = cls(workspace, user_rules + workspace_rules)
        for failure in permissions.run_self_tests(user_tests + workspace_tests):
            print(f"[权限规则自测失败] {failure}", file=sys.stderr)
        return permissions

    def run_self_tests(self, tests: list[RuleTest]) -> list[str]:
        """对全量规则集执行 #test 断言，返回失败描述列表。"""
        failures: list[str] = []
        for test in tests:
            if test.tool == "bash":
                args = {"command": test.argument}
            elif "://" in test.argument:
                args = {"url": test.argument}
            else:
                args = {"path": test.argument}
            actual = self.decide(test.tool, args)
            if actual != test.expected:
                failures.append(
                    f"{test.source}: 期望 {test.expected}，实际 {actual} —— "
                    f"#test {test.expected} {test.tool} {test.argument}"
                )
        return failures

    # ---------- 判定 ----------

    def decide(self, name: str, args: dict) -> str:
        """返回 "deny" / "allow" / "ask"。"""
        decision, _ = self.explain(name, args)
        return decision

    def explain(self, name: str, args: dict) -> tuple[str, Rule | None]:
        """decide 的带出处版本：返回 (判定, 命中的 deny / ask 规则)。

        deny 时携带命中的规则原文——"为什么被拒"要让用户和模型都看得见，否则模型只能瞎猜
        换写法，用户也不知道该去改哪条规则。
        ask 带着规则 = 命中了一条 ask 规则（任何模式下都得问）；不带 = 只是没有
        规则管它、走常规确认。allow 不带规则：它可能来自会话授权或多条规则联合判定，
        没有单一出处，硬给一条反而误导。
        """
        if name == "apply_patch" and "changes" in args:
            from .patches import changes_of

            decisions = [self.explain(name, item) for item in changes_of(args)]
            for behavior in ("deny", "ask"):
                for decision, rule in decisions:
                    if decision == behavior and rule is not None:
                        return decision, rule
            return ("allow", None) if decisions and all(d[0] == "allow" for d in decisions) else ("ask", None)
        #  转发器调用按它点名的工具判（见 call_identity）。写给转发器本身的规则
        #  （deny use_tool = 所有 MCP 工具）照旧认：两个身份各判一遍
        identities = [call_identity(name, args)]
        if name == "task_input":
            # 输入可能是新的 shell 命令，显式 bash deny/ask 仍检查原样文本。
            identities.append(("bash", {"command": args.get("text", "")}))
        if identities[0][0] != name:
            identities.append((name, args))
        #  1. deny：任一规则命中即拦，bypass-immune
        for rule in self.rules:
            if rule.behavior == "deny" and any(
                self._deny_matches(rule, tool, call_args) for tool, call_args in identities
            ):
                return "deny", rule
        #  2. ask：介于放行和拦死之间——"照常自动跑，唯独这几样先问我"。排在会话
        #  授权与 allow 之前：答过一次"本会话允许"、或恰好有条更宽的 allow，都不该
        #  把它架空。匹配口径与 deny 相同（按命令本身认，不按写法认）
        for rule in self.rules:
            if rule.behavior == "ask" and any(
                self._deny_matches(Rule("deny", rule.tool, rule.spec), tool, call_args)
                for tool, call_args in identities
            ):
                return "ask", rule
        for tool, call_args in identities:
            #  3. 会话授权：工具名（非命令类）或命令键（bash，每段都要已放行）
            if self._session_tool_allowed(tool):
                return "allow", None
            if tool == "bash" and self.session_commands:
                keys = command_keys(str(call_args.get("command", "")))
                if keys and all(key in self.session_commands for key in keys):
                    return "allow", None
        for tool, call_args in identities:
            #  4. allow 规则（bash 是多条规则联合判定：每一段命中任一条即可）
            if self._allowed(tool, call_args):
                return "allow", None
        #  5. 常规确认流程
        return "ask", None

    def _deny_matches(self, rule: Rule, name: str, args: dict) -> bool:
        if rule.tool != name:
            return False
        if rule.spec is None:
            return True
        if name == "bash":
            #  deny：任一段命中即拦
            command = str(args.get("command", ""))
            spec = rule.spec
            if any(
                fnmatch.fnmatch(part.strip(), spec)
                for part in _SEGMENT_SPLIT.split(command)
                if part.strip()
            ):
                return True
            #  原文对不上再看剥开之后的每一层：`/usr/bin/curl …`、`env curl …`、
            #  `"curl" …`、`FOO=1 curl …`、`bash -c 'curl …'` 跑的都是同一个 curl。
            #  两种写法都配——归一过命令名的，和保留原样 argv[0] 的（规则本身
            #  可能就写了路径）
            #  末尾补一个空格再配一次：`curl *` 写的是"任何 curl"，不带参数的 `curl`、
            #  参数要等 xargs 运行时才接上的 `… | xargs curl` 都在它的本意之内
            #  命令名与子命令之间插了全局选项的也算：`git -C /repo push`、
            #  `kubectl -n prod delete pod x` 跑的还是规则点名的那条
            def literal(base: str, argv: list[str]) -> bool:
                views = [argv, *command_check.without_leading_options(argv)]
                return any(
                    fnmatch.fnmatch(text, spec) or fnmatch.fnmatch(text + " ", spec)
                    for view in views
                    for text in (" ".join([base, *view[1:]]), " ".join(view))
                )

            if command_check.any_layer(command, literal):
                return True
            #  命令名（或规则点名的那个词）是运行时才拼出来的：字面上核对不了，
            #  不能当作没命中——否则 `c=curl; $c …` 就是 deny 规则的通用绕法
            return command_check.unverifiable(command, spec)
        if "path" in args:
            #  deny / ask 不分大小写：macOS、Windows、WSL 挂的盘上 `~/.SSH/id_rsa`
            #  打开的就是 `~/.ssh/id_rsa`。分大小写的盘上只是多拦一点，方向保守
            #  同一个字的两种 Unicode 写法同理（见 _fold）
            return self._match_path(rule.spec, args.get("path"), fold=True)
        #  没有路径参数的工具（web_fetch 的 url、web_search 的 query、MCP 工具的
        #  各种字段）：模式对任一字符串参数配得上就算命中。不这样的话写给它们的
        #  带模式规则永远不命中，用户却以为护栏在
        spec = _fold(rule.spec)
        texts, complete = _text_arguments(args)
        if any(fnmatch.fnmatchcase(_fold(text), spec) for text in texts):
            return True
        #  参数大到看不完：没看到的那部分核对不了，不能当作没命中
        return not complete

    def unverified(self, rule: Rule, name: str, args: dict) -> bool:
        """这次 deny / ask 是因为命令核对不了（而非字面命中）：给拒因文案用，
        好告诉模型"把命令名写成字面量"而不是让它瞎猜换写法。"""
        name, args = call_identity(name, args)
        if name != "bash" or rule.tool != "bash" or not rule.spec:
            return False
        return command_check.unverifiable(str(args.get("command", "")), rule.spec)

    def _allowed(self, name: str, args: dict) -> bool:
        rules = [r for r in self.rules if r.behavior == "allow" and r.tool == name]
        if not rules:
            return False
        if any(rule.spec is None for rule in rules):
            return True
        if name != "bash":
            if "path" not in args and isinstance(args.get("url"), str):
                #  按地址放行（allow web_fetch(https://docs.python.org/*)）：只认 url
                #  这一个参数、区分大小写——allow 宁窄勿宽
                return any(fnmatch.fnmatchcase(args["url"], rule.spec) for rule in rules)
            return any(self._match_path(rule.spec, args.get("path")) for rule in rules)

        #  会放行任意代码执行入口的模式（nice * / python * …）不参与放行：文件加载与
        #  add_persistent 已经拦过一道，这里兜住直接构造 Permissions 传进来的规则
        rules = [rule for rule in rules if banned_allow_reason(rule) is None]
        if not rules:
            return False
        command = str(args.get("command", "")).strip()
        if not command:
            return False
        #  破坏性操作（强制 rm 等，含 sudo -u/env -S/bash -c/$(…) 包装）不吃 allow 规则：
        #  用户批准的是"这类命令"，不是"关掉所有确认"。仍可执行，但要问过人。
        if command_check.dangerous_command(command):
            return False
        #  主路径：tree-sitter-bash 白名单解析。
        #  只认"纯字面量简单命令 + && || ; | 连接"这一种形状，重定向/命令替换/
        #  变量展开/子 shell 等任何白名单外节点 → 看不懂 → 不吃 allow。
        #  相比字符串切分：引号里的连接符不会被错切（git commit -m "a && b" 是一段），
        #  且每段有可靠 argv 供注入检查。
        #  Windows 例外：命令由 PowerShell 执行，bash 语法树对它无意义，走回退路径。
        if os.name != "nt" and bash_ast.available():
            argvs = bash_ast.parse_plain_commands(command)
            if argvs is None or not argvs:
                #  看不懂 ≠ 不能跑，只是不免确认
                return False
            for argv in argvs:
                #  参数级逃逸口（git -c core.pager / find -exec / rg --pre …）：
                #  前缀规则看不见参数，命中注入风险的段不吃 allow
                if command_check.injection_risk_argv(argv):
                    return False
                #  复合命令的每一段都要被"某条" allow 规则覆盖（多规则联合：
                #  git add . && ls 需要 git * 和 ls 两条规则一起放行）
                if not any(fnmatch.fnmatch(" ".join(argv), rule.spec) for rule in rules):
                    return False
            return True
        #  回退路径（缺 tree-sitter / Windows）：字符串黑名单 + 正则切段。
        #  含命令替换/重定向的命令不吃前缀规则：
        #  $(…) 能把任意命令藏进允许的前缀里，> 能借允许的命令写任意文件
        if any(marker in command for marker in _ALLOW_UNSAFE_MARKERS):
            return False
        bare = _QUOTED_SPAN.sub("", command)
        if any(marker in bare for marker in _GROUPING_MARKERS):
            return False
        segments = [part.strip() for part in _SEGMENT_SPLIT.split(command) if part.strip()]
        if not segments:
            return False
        for part in segments:
            if command_check.injection_risk(part):
                return False
            if not any(fnmatch.fnmatch(part, rule.spec) for rule in rules):
                return False
        return True

    def _match_path(self, spec: str, path: object, fold: bool = False) -> bool:
        if not isinstance(path, str) or not path:
            return False
        if spec.startswith("~"):
            #  规则里写 ~/.ssh/* 是最自然的写法；比较对象是展开后的绝对路径，
            #  不展开就永远对不上
            spec = os.path.expanduser(spec)
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        resolved = candidate.resolve()
        #  工作区内用相对路径匹配（规则写 src/* 就够）；外面的用绝对路径匹配
        if resolved.is_relative_to(self.workspace):
            shown = resolved.relative_to(self.workspace).as_posix()
        else:
            shown = resolved.as_posix()
        if fold:
            #  normcase 不能省：Windows 上规则常写成反斜杠（`~` 展开、绝对路径都是），
            #  而 shown 是正斜杠。fnmatch.fnmatch 自己会两边都过一遍 normcase，
            #  换成 fnmatchcase 就得自己做，否则那里的路径 deny 一条都配不上
            return fnmatch.fnmatchcase(
                _fold(os.path.normcase(shown)), _fold(os.path.normcase(spec))
            )
        return fnmatch.fnmatch(shown, spec)

    # ---------- 变更 ----------

    def _session_tool_allowed(self, tool: str) -> bool:
        """工具名本身在会话授权里，或它所属的一族（SESSION_SCOPE_FAMILIES 的粗档位）已放开。"""
        if tool in self.session_allowed:
            return True
        return any(
            scope in self.session_allowed and tool.startswith(prefix)
            for scope, (prefix, _label) in SESSION_SCOPE_FAMILIES.items()
        )

    def grant_session(self, name: str) -> None:
        """按工具名放行整个会话——只给非命令类工具用；bash 走 grant_session_call。"""
        self.session_allowed.add(name)

    def session_grant_options(self, name: str, args: dict) -> list[tuple[str, str]]:
        """「本会话允许」可选的档位，细到粗：[(范围, 文案), …]。第一项就是
        session_grant_label 推出的默认档；之后是这个工具所属族的粗档位。推不出
        默认档时返回空表——没有细档就没有粗档，粗档位不是绕过推导的后门。"""
        label = self.session_grant_label(name, args)
        if label is None:
            return []
        options = [(label, label)]
        tool, _args = call_identity(name, args)
        for scope, (prefix, text) in SESSION_SCOPE_FAMILIES.items():
            if tool.startswith(prefix):
                options.append((scope, text))
        return options

    def grant_session_scope(self, name: str, args: dict, scope: str) -> str | None:
        """落地一次「本会话允许」，按客户端选的档位。档位必须是 session_grant_options
        对这次调用给出的那几个之一，否则不记任何东西并返回 None——范围仍由服务端
        推导，客户端只能选档。返回落下的范围。"""
        options = self.session_grant_options(name, args)
        if not options or scope not in {option for option, _text in options}:
            return None
        if scope == options[0][0]:
            return self.grant_session_call(name, args)
        self.session_allowed.add(scope)
        return scope

    def session_grant_label(self, name: str, args: dict) -> str | None:
        """确认框"本会话允许"选项的文案主体；None = 这次调用推不出会话授权范围，
        选项不该出现。一处定义，三个前端（TUI / 明文 / ACP）同用。"""
        name, args = call_identity(name, args)
        #  升权调用的会话授权只管升权这一件事（交互任务的启动仍逐次确认），
        #  所以排在交互判断之前；推不出可靠范围的升权照旧只批本次
        if name == "bash" and str(args.get("sandbox_permissions") or "").strip():
            scope = self._escalation_scope(name, args)
            if scope is None:
                return None
            tier, keys = scope
            return f"{' 与 '.join(keys)} {ESCALATION_GRANT_TEXT.get(tier, tier + ' 升权')}"
        if name == "task_input" or (name == "bash" and args.get("interactive")):
            return None
        if name != "bash":
            return name
        keys = command_keys(str(args.get("command", "")))
        return " 与 ".join(keys) if keys else None

    def _escalation_scope(self, name: str, args: dict) -> tuple[str, tuple[str, ...]] | None:
        """升权调用的会话授权范围：(档位, 命令键)。不是升权调用、或推不出可靠范围
        时返回 None。

        范围比普通会话授权更窄，推导在 escalation_keys：每条真正的命令都得既有
        命令键、又推得出持久 allow 规则——解释器跑脚本、`python *` 这类任意代码
        执行入口在后一关被拦下。普通会话授权容得下它们（沙箱还兜着），不套沙箱
        就不行：放行「python3 不套沙箱」等于把整个沙箱关掉。
        """
        name, args = call_identity(name, args)
        if name != "bash":
            return None
        tier = str(args.get("sandbox_permissions") or "").strip()
        if not tier or not (keys := escalation_keys(str(args.get("command", "")))):
            return None
        return tier, keys

    def escalation_granted(self, name: str, args: dict) -> bool:
        """这次升权调用是否已被会话授权整个覆盖（每个命令键在这一档都放行过）。"""
        scope = self._escalation_scope(name, args)
        if scope is None:
            return False
        tier, keys = scope
        return all((key, tier) in self.session_escalations for key in keys)

    def grant_session_call(self, name: str, args: dict) -> str | None:
        """落地一次"本会话允许"：bash 记命令键，其它工具记工具名。
        返回放行范围的文案；推不出范围时不记任何东西并返回 None。"""
        label = self.session_grant_label(name, args)
        if label is None:
            return None
        #  转发器调用记的是它点名的那个工具，不是转发器——否则答一次就把所有
        #  MCP 工具都放行了
        if (scope := self._escalation_scope(name, args)) is not None:
            tier, keys = scope
            self.session_escalations.update((key, tier) for key in keys)
            return label
        name, args = call_identity(name, args)
        if name == "bash":
            self.session_commands.update(command_keys(str(args.get("command", ""))) or ())
        else:
            self.session_allowed.add(name)
        return label

    def revoke_session(self, name: str) -> bool:
        """收回一条会话授权：工具名（session_allowed）或命令键（session_commands）。
        没有这条返回 False。给能"展示已放开哪些"的前端配一个可收回的口。"""
        if name in self.session_allowed:
            self.session_allowed.discard(name)
            return True
        if name in self.session_commands:
            self.session_commands.discard(name)
            return True
        for grant in sorted(self.session_escalations):
            if name == _escalation_name(grant):
                self.session_escalations.discard(grant)
                return True
        return False

    def session_grants(self) -> dict[str, list[str]]:
        """会话授权的快照，给只读面（serve 的 GET /permissions）用。"""
        return {
            "tools": sorted(self.session_allowed),
            "commands": sorted(self.session_commands),
            "escalations": sorted(_escalation_name(grant) for grant in self.session_escalations),
        }

    def add_persistent(self, rule: Rule) -> Path:
        """把规则追加到用户级规则文件并立即生效。

        持久 allow 不许覆盖任意代码执行入口（ValueError）——这类口子一开就是
        永久的；会话级授权（确认框答 a）不受此限，因为退出即失效。
        """
        if reason := banned_allow_reason(rule):
            raise ValueError(reason)
        path = user_rules_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fsguard.append_line(path, str(rule))
        self.rules.append(rule)
        return path

    def describe(self) -> str:
        """给 /perm 用的可读描述。"""
        lines: list[str] = []
        if self.rules:
            lines.append("持久规则：")
            lines += [f"  {rule}" for rule in self.rules]
        if self.session_allowed:
            lines.append("会话内已全部允许：" + ", ".join(sorted(self.session_allowed)))
        if self.session_commands:
            lines.append("会话内已放行的命令：" + ", ".join(sorted(self.session_commands)))
        if self.session_escalations:
            lines.append(
                "会话内已放行的沙箱升权："
                + ", ".join(sorted(_escalation_name(grant) for grant in self.session_escalations))
            )
        if not lines:
            lines.append("没有配置任何权限规则（写文件/执行命令走逐次确认）。")
            lines.append(f"规则文件：{user_rules_path()}")
            lines.append(
                "行格式：allow bash(git *) / deny bash(curl *) / ask bash(git push*) / allow write_file"
            )
        return "\n".join(lines)
