"""宿主侧自动 git 调用的加固：不吃仓库自带的 .git/config 与 hooks。

威胁：连同 .git 目录分发的仓库（zip 包、同步盘）能在 .git/config 里写
core.fsmonitor、filter/diff/merge 驱动、gpg.program，或往 .git/hooks 放钩子。
xiaoyu 自己起的 git——@ 补全的 ls-files、子 agent worktree 的建/查/删、
宸枢的 diff/merge、插件取包——不经信任门、用户无感知，一跑就等于替仓库
执行了代码。模型经 bash 发起的 git 不走这里：那条归审批管线管。

三层：

1. **环境**：隔离 system/global 配置（宿主的管道命令行为可预测），再用
   GIT_CONFIG_COUNT 注入命令级配置钉住执行面——命令级优先于仓库级，恶意
   .git/config 盖不回来。继承来的 GIT_CONFIG_PARAMETERS 在 COUNT 之后解析、
   会反盖钉值，丢掉；调用方的 `-c` 同理，挪进 COUNT 排在钉值前面。
2. **驱动**：filter/diff/merge 驱动挂在仓库自定的名字下，钉不了固定键——先
   列出本次会生效的配置键，把驱动命令逐个钉空。filter 钉空 = 不过滤；
   merge 驱动钉空 = 跑不起来退回冲突（fail-closed，不会悄悄取一边）。
3. **argv**：diff 家族补 `--no-ext-diff --no-textconv`（diff.external 不能
   钉空：空值会让 diff 直接报"cannot run"）。

另有两样不是防注入、是宿主当"读者"的礼貌：输出面钉值让 ls-files / diff
--name-only 这类被解析的输出不随用户或仓库配置变形（非 ASCII 路径不转义、
路径恒相对仓库根、不带颜色码）；GIT_OPTIONAL_LOCKS=0 让只读探针不顺手刷新
index、不去抢 index.lock——用户正在另一个终端跑 git 时，宿主的 status /
diff 不该让他撞上 "index.lock exists"。

隔离全局配置的三处代价已补回：safe.directory 只认 system/global/命令级，
从用户配置读出来经命令级转回；换行转换（core.autocrlf / core.eol）同样转回，
否则宿主眼里的工作区与用户眼里的不是同一个状态；会产生提交的子命令（宸枢 merge）按 git 自己
的优先级查出生效身份、经 GIT_AUTHOR_*/GIT_COMMITTER_* 传入——不补的话
git 会静默退回 user@主机名 往用户仓库里写提交。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from typing import Mapping, Sequence

#  辅助查询（列配置键、查身份、读 safe.directory）的超时：都是读本地配置文件
_LOOKUP_TIMEOUT = 10.0

#  执行面钉值：本地与联网两种模式共用
_EXEC_PINS: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    #  os.devnull 下建不出子路径，钩子一个都找不到。刻意不用临时空目录：
    #  沙箱内进程若能写临时区，就能往里放钩子等宿主来跑
    ("core.hooksPath", os.devnull),
    ("core.pager", "cat"),
    ("core.editor", ":"),
    ("sequence.editor", ":"),
    #  签名/验签会起 gpg.program（仓库可写成任意命令）
    ("commit.gpgSign", "false"),
    ("tag.gpgSign", "false"),
    ("merge.verifySignatures", "false"),
    ("log.showSignature", "false"),
    ("submodule.recurse", "false"),
    #  gc --auto / maintenance 是宿主在用户仓库里额外的写动作，还会再起子进程
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
)

#  输出面钉值：宿主要解析的输出不随配置变形。quotePath 默认 true 会把非 ASCII
#  路径打成 "\346\226\207" 八进制转义，@ 补全与宸枢的 diff --name-only 都会
#  拿到假路径；diff.relative=true 会按 cwd 裁路径并漏掉 cwd 之外的文件；
#  color.ui=always 会往非 tty 输出里塞转义码
_OUTPUT_PINS: tuple[tuple[str, str], ...] = (
    ("core.quotePath", "false"),
    ("diff.relative", "false"),
    ("color.ui", "false"),
)

#  传输面钉值：只给本地模式。本地动作本不该碰网络——partial clone 的懒取回
#  会借仓库里的 remote/credential/ssh 配置起进程；联网模式反而要靠用户配置
#  里的凭据与代理，不能钉
_LOCAL_PINS: tuple[tuple[str, str], ...] = (
    ("protocol.allow", "never"),
    ("credential.helper", ""),
    ("core.askPass", ""),
    ("core.sshCommand", "false"),
)

_DIFF_FAMILY = frozenset({"diff", "show", "log", "whatchanged", "format-patch"})
_NO_DRIVER_FLAGS = ("--no-ext-diff", "--no-textconv")

#  不做内容转换、碰不到驱动的子命令：省掉一次配置扫描（@ 补全每次按键都可能走到）
_NO_CONTENT = frozenset({"rev-parse", "branch", "ls-files", "config"})

#  会写提交对象、需要身份的子命令
_COMMITTING = frozenset({"commit", "merge", "cherry-pick", "revert", "rebase", "am", "stash", "notes", "tag"})

#  仓库自命名的驱动命令键（git 输出里节名与键名恒小写，子节保留原样）
_DRIVER_KEY = re.compile(
    r"^(?:filter\..+\.(?:clean|smudge|process)"
    r"|diff\..+\.(?:command|textconv)"
    r"|merge\..+\.driver)$"
)

_IDENTITY_SOURCES = {
    "GIT_AUTHOR_NAME": ("author.name", "user.name"),
    "GIT_AUTHOR_EMAIL": ("author.email", "user.email"),
    "GIT_COMMITTER_NAME": ("committer.name", "user.name"),
    "GIT_COMMITTER_EMAIL": ("committer.email", "user.email"),
}

_safe_directory_cache: dict[tuple[str | None, ...], list[tuple[str, str]]] = {}
_line_ending_cache: dict[tuple[str | None, ...], list[tuple[str, str]]] = {}
_LINE_ENDING_VALUES = {"core.autocrlf": ("true", "false", "input"), "core.eol": ("lf", "crlf", "native")}
_BOOLEANS = {"yes": "true", "on": "true", "1": "true", "no": "false", "off": "false", "0": "false"}


def prepare(
    args: Sequence[str],
    cwd: os.PathLike[str] | str | None,
    *,
    env: Mapping[str, str] | None = None,
    network: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """把 subcommand 在前的 git 参数（不含 "git"）加工成加固后的 (argv, env)。

    env 缺省取 os.environ；调用方已有自定义环境就传进来，在其上叠加。
    network=True 给联网取包：保留 system/global 配置（凭据、代理、证书都在
    那里）、不钉传输面、不补身份；执行面钉值与驱动扫描照旧——cwd 指向的
    仓库不一定是刚克隆出来的那个。
    """
    base = dict(os.environ if env is None else env)
    dash_c, rest = _split_dash_c(args)
    index = _subcommand_index(rest)
    subcommand = rest[index] if index is not None else None
    if subcommand in _DIFF_FAMILY:
        rest = [*rest[: index + 1], *_NO_DRIVER_FLAGS, *rest[index + 1 :]]

    pins = list(dash_c)
    if not network:
        pins += _safe_directories(base)
    pins += _EXEC_PINS
    pins += _OUTPUT_PINS
    if not network:
        pins += _LOCAL_PINS
    hardened = _compose(base, isolate=not network, pins=pins)

    if cwd is not None and subcommand not in _NO_CONTENT:
        keys = _config_keys(cwd, hardened)
        _append_pins(hardened, [(key, "") for key in keys if _DRIVER_KEY.match(key)])
        if not network:
            #  仓库自己设了就以仓库为准（命令级会盖过仓库级，不能无条件转回）
            _append_pins(hardened, [(key, value) for key, value in _line_endings(base) if key not in keys])
    #  联网模式不隔离用户配置，git 自己就读得到身份
    if not network and cwd is not None and subcommand in _COMMITTING:
        _fill_identity(hardened, base, cwd, dash_c)
    return [_git_program(), *rest], hardened


def _git_program() -> str:
    """宿主侧 git 的绝对路径：不让 PATH 上工作区里的同名程序顶替（见 sandbox.host_which）。"""
    from . import sandbox

    return sandbox.host_command("git")


def _compose(base: Mapping[str, str], *, isolate: bool, pins: Sequence[tuple[str, str]]) -> dict[str, str]:
    env = dict(base)
    #  PARAMETERS 在 COUNT 之后解析，同键会反盖钉值
    env.pop("GIT_CONFIG_PARAMETERS", None)
    if isolate:
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    #  等价于每条命令带 --no-optional-locks：status / diff 这类读操作不再顺手
    #  刷新 index，也就不抢 index.lock；写操作（worktree add、merge）本来就要锁，不受影响
    env["GIT_OPTIONAL_LOCKS"] = "0"
    _append_pins(env, pins)
    return env


def _append_pins(env: dict[str, str], pins: Sequence[tuple[str, str]]) -> None:
    """续编号追加命令级配置。继承的计数不是合法整数时 git 会整条拒跑，从 0 重编。"""
    if not pins:
        return
    raw = env.get("GIT_CONFIG_COUNT", "")
    count = int(raw) if raw.isdigit() else 0
    for key, value in pins:
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)


def _split_dash_c(args: Sequence[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """摘出 subcommand 之前的 `-c k=v`（git 同法：首个 = 切分，无 = 即 true）。"""
    pins: list[tuple[str, str]] = []
    rest: list[str] = []
    items = list(args)
    i = 0
    while i < len(items):
        token = items[i]
        if token == "-c" and i + 1 < len(items):
            key, sep, value = items[i + 1].partition("=")
            pins.append((key, value if sep else "true"))
            i += 2
            continue
        if token == "-C" and i + 1 < len(items):
            rest += items[i : i + 2]
            i += 2
            continue
        if token.startswith("-"):
            rest.append(token)
            i += 1
            continue
        rest += items[i:]
        break
    return pins, rest


def _subcommand_index(args: Sequence[str]) -> int | None:
    i = 0
    while i < len(args):
        if args[i] == "-C":
            i += 2
            continue
        if not args[i].startswith("-"):
            return i
        i += 1
    return None


#  超时杀掉之后再等管道多久：正常情况整组都没了，立刻读到 EOF
_DRAIN_SECONDS = 2.0


def run(
    args: Sequence[str],
    cwd: os.PathLike[str] | str | None,
    *,
    timeout: float,
    network: bool = False,
) -> subprocess.CompletedProcess[str]:
    """宿主自己跑一条 git 并等结果：`prepare` 之后执行，超时连它起的子进程一起收掉。

    git 常常不是一个进程：传输时起 ssh / git-remote-https / 凭据助手，本地操作
    也会顺手起后台 gc。`subprocess.run(timeout=…)` 到点只杀 git 自己——剩下的在
    POSIX 上成了没人管的孤儿，在 Windows 上因为还握着输出管道，会让"超时"之后的
    收尾读一直等下去，超时形同虚设。这里放进独立的进程组，到点整组杀，收尾读再
    限时。超时仍抛 `subprocess.TimeoutExpired`，调用方原有的处理不用改。
    """
    argv, env = prepare(args, cwd, network=network)
    options: dict[str, object] = {} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **options,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        #  超时、Ctrl-C 都走这里：不留半截的 git 在后台
        from .background import kill_tree

        kill_tree(process)
        try:
            process.communicate(timeout=_DRAIN_SECONDS)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _lookup(args: list[str], cwd: os.PathLike[str] | str, env: Mapping[str, str]) -> str | None:
    try:
        result = subprocess.run(
            [_git_program(), *args],
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_LOOKUP_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _config_keys(cwd: os.PathLike[str] | str, env: Mapping[str, str]) -> dict[str, None]:
    """本次会生效的配置键（隔离后即仓库级与命令级）。列不出来就当没有：真命令多半也跑不起来。"""
    listing = _lookup(["config", "--list", "--name-only", "-z"], cwd, env)
    seen: dict[str, None] = {}
    for key in (listing or "").split("\0"):
        if key:
            seen.setdefault(key)
    return seen


def _line_endings(base: Mapping[str, str]) -> list[tuple[str, str]]:
    """用户在 system/global 里配的换行转换（core.autocrlf / core.eol），经命令级转回。

    隔离之后不转回，宿主的 git 就按"不转换"比较工作区与 index：Windows 上
    autocrlf=true 是安装器默认值，签出的文本文件全是 CRLF，status / diff 会把
    每个文件都报成已修改——"工作区干净才合并"永远过不去，worktree 也删不掉。
    值只认 git 定义的几个枚举，别的丢掉。缓存规则同 safe.directory。
    """
    cache_key = _user_config_key(base)
    cached = _line_ending_cache.get(cache_key)
    if cached is not None:
        return cached
    output = _lookup(
        ["config", "--show-scope", "--get-regexp", r"^core\.(autocrlf|eol)$"],
        tempfile.gettempdir(),
        _compose(base, isolate=False, pins=_EXEC_PINS),
    )
    found: dict[str, str] = {}
    for line in (output or "").splitlines():
        scope, _, entry = line.partition("\t")
        key, _, value = entry.partition(" ")
        key, value = key.lower(), value.strip().lower()
        if scope not in ("system", "global"):
            continue
        if key == "core.autocrlf":
            value = _BOOLEANS.get(value, value)
        if value in _LINE_ENDING_VALUES.get(key, ()):
            found[key] = value  # 后出现的级别更高（system → global）
    values = list(found.items())
    _line_ending_cache[cache_key] = values
    return values


def _user_config_key(base: Mapping[str, str]) -> tuple[str | None, ...]:
    """决定 git 读哪些 system/global 配置文件的环境变量。"""
    return tuple(
        base.get(name)
        for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL",
                     "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "PATH")
    )


def _safe_directories(base: Mapping[str, str]) -> list[tuple[str, str]]:
    """用户在 system/global 里配的 safe.directory，经命令级转回。

    git 只从这几级认它（仓库级自己给自己放行无效），隔离之后不转回，属主
    不一致的仓库（网络盘、共享 checkout）上宿主的 git 会全部拒跑。按决定读哪
    些配置文件的环境变量缓存，会话中途改全局配置要重启才生效。
    """
    cache_key = _user_config_key(base)
    cached = _safe_directory_cache.get(cache_key)
    if cached is not None:
        return cached
    #  中立 cwd：只读 system/global 两级，别让所在仓库的配置混进来
    output = _lookup(
        ["config", "--show-scope", "--get-all", "safe.directory"],
        tempfile.gettempdir(),
        _compose(base, isolate=False, pins=_EXEC_PINS),
    )
    values: list[tuple[str, str]] = []
    for line in (output or "").splitlines():
        scope, _, value = line.partition("\t")
        if scope in ("system", "global"):
            values.append(("safe.directory", value))
    _safe_directory_cache[cache_key] = values
    return values


def _fill_identity(
    env: dict[str, str],
    base: Mapping[str, str],
    cwd: os.PathLike[str] | str,
    dash_c: Sequence[tuple[str, str]],
) -> None:
    """按 git 自己的优先级（命令级 > 仓库 > 全局 > 系统）查出生效身份，经环境变量传入。

    查询用未隔离的配置、带执行面钉值：`git config --list` 本身不起任何外部命令。
    用户环境里已有的 GIT_AUTHOR_* 等保持不动；哪项都查不到就不填，
    与用户自己跑 git 的回退行为一致。
    """
    missing = [name for name in _IDENTITY_SOURCES if name not in env]
    if not missing:
        return
    listing = _lookup(
        ["config", "--list", "-z"],
        cwd,
        _compose(base, isolate=False, pins=[*dash_c, *_EXEC_PINS]),
    )
    if not listing:
        return
    values: dict[str, str] = {}
    for entry in listing.split("\0"):
        key, _, value = entry.partition("\n")
        values[key] = value
    for name in missing:
        for source in _IDENTITY_SOURCES[name]:
            if values.get(source):
                env[name] = values[source]
                break
