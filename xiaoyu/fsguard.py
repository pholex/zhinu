"""文件读写的两道底层闸：整读前只放行普通文件；落盘一律原子写。

exists / is_dir 挡不住特殊文件：读 FIFO 会一直阻塞到有人写入（调用方永久挂死、
连超时都没有），读 /dev/zero 这类设备读不到头。stat 跟随符号链接，所以仓库里
提交一个指向 /dev/zero 的链接同样拦得下——git 能存符号链接，clone 下来的工作区
里任何"启动就读"的文件都可能是它。

放在不依赖任何内核模块的最底层：tools / rewind / media / 配置加载都要用，
谁都能导入而不绕出循环依赖。Windows 上没有 FIFO / 设备节点这类文件，
S_ISREG 对普通文件照常成立；它的设备藏在**名字**里——CON / NUL / COM1 这些
保留名在任何目录下、带任何扩展名（`NUL.txt`）都指向设备，stat 还把它们报成
普通文件，所以另有一道按名字的闸（reserved_device_kind），只在 Windows 生效。

`write_atomic` 是状态文件落盘的唯一写法（tests/test_atomic_writes.py 的哨兵
禁止在别处手写"临时文件 + 改名"）。各处自己写的时候，每一份都漏过点什么：
固定的 `.tmp` 名让两个会话互相踩、写完才 chmod 让密钥文件有一瞬按 umask
可读、失败时把临时文件留在原地。
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import time
import uuid
from pathlib import Path

_SPECIAL_FILE_KINDS = (
    (stat.S_ISFIFO, "FIFO（命名管道）"),
    (stat.S_ISCHR, "字符设备"),
    (stat.S_ISBLK, "块设备"),
    (stat.S_ISSOCK, "socket"),
)


class NotRegularFile(OSError):
    """路径存在但不是普通文件。继承 OSError：沿用"读失败"分支的调用方零改动即兜住。"""

    def __init__(self, path: Path, kind: str) -> None:
        super().__init__(errno.EINVAL, f"是{kind}，不是普通文件，已拒绝读取", str(path))
        self.kind = kind


def non_regular_kind(mode: int) -> str | None:
    """st_mode → 非普通文件的类别名（给人看）；普通文件返回 None。"""
    if stat.S_ISREG(mode):
        return None
    return next((name for test, name in _SPECIAL_FILE_KINDS if test(mode)), "非普通文件")


#  Windows 保留设备名：基名（第一个点之前、去掉尾部空格）命中即是设备，不分大小写，
#  扩展名随便（NUL.txt、con.log 照样是设备）。COM0 / LPT0 不保留，故 1-9。
_WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)


def windows_reserved_name(name: str) -> str | None:
    """文件名是不是 Windows 保留设备名；是则返回大写的设备名，否则 None。

    纯字符串判定、不看平台：判定逻辑在哪都能测，"只在 Windows 生效"由
    reserved_device_kind 把关。
    """
    base = name.split(".", 1)[0].rstrip(" ")
    found = _WINDOWS_RESERVED.match(base)
    return found.group(1).upper() if found else None


def reserved_device_kind(path: Path) -> str | None:
    """Windows 上按名字认出的设备（给人看的类别名）；其它平台或普通名字返回 None。

    读 CON 会等终端输入、读 NUL 读不到东西、COM1 挂在串口上——和 FIFO / 设备
    节点是同一类问题，但 st_mode 看不出来，只能按名字。
    """
    if os.name != "nt":
        return None
    device = windows_reserved_name(path.name)
    return f"Windows 保留设备名（{device}）" if device else None


def require_regular(path: Path) -> os.stat_result:
    """stat（跟随链接）并确认是普通文件，返回 stat 结果供调用方顺手查体积。

    不存在等 stat 失败原样抛 OSError；非普通文件抛 NotRegularFile。
    """
    kind = reserved_device_kind(path)
    if kind is not None:
        raise NotRegularFile(path, kind)
    info = os.stat(path)
    kind = non_regular_kind(info.st_mode)
    if kind is not None:
        raise NotRegularFile(path, kind)
    return info


def read_config_text(path: Path, *, strict: bool = False) -> str:
    """读一份用户会手改的配置文件（规则、钩子、.env、mcp.json…）。

    这些文件常出自 Windows 的编辑器：记事本和 PowerShell 5.1 的 `-Encoding utf8`
    会在开头写 BOM，`>` 重定向写出来的是 UTF-16。按纯 UTF-8 读的话 BOM 粘在第一个
    词上——第一条规则认不出来、第一个变量名对不上、TOML 与 JSON 整份解析失败，
    而那个字符在报错里看不见。这里把 BOM 去掉，UTF-16 按 BOM 指的字节序解。

    `strict=False` 时坏字节换成 U+FFFD（能认出来的行照常生效）；JSON 这类
    整份解析的用 `strict=True`，坏字节抛 UnicodeDecodeError（ValueError 的子类）。
    读不到文件照常抛 OSError。
    """
    return decode_config_text(path.read_bytes(), strict=strict)


def decode_config_text(raw: bytes, *, strict: bool = False) -> str:
    errors = "strict" if strict else "replace"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors)
    return raw.decode("utf-8", errors)


def append_line(path: Path, line: str) -> None:
    """往文本文件末尾追加一行。

    文件原先不是以换行结尾时（记事本、`printf` 写出来的常这样）先另起一行：
    直接接上去会把新的一行粘在原来最后一行的尾巴上——规则文件里就是两条规则
    并成一条谁也不认识的东西，原来那条 deny 就此失效，还没有任何提示。
    """
    lead = ""
    with contextlib.suppress(OSError):
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) not in (b"\n", b"\r"):
                    lead = "\n"
    #  newline=""：不让 Windows 把 \n 翻成 \r\n，各平台写出同样的字节
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(f"{lead}{line}\n")


def write_atomic(
    path: Path, data: str | bytes, *, private: bool = False, encoding: str = "utf-8",
    check_writable: bool = False,
) -> None:
    """把 data 原子地写到 path：同目录临时文件写完再改名，读者看不到半个文件。

    - 临时名唯一（pid + 随机串）：并发的写者——两个会话、同进程的两个线程——
      各写各的临时文件，后改名的胜出，谁也读不到对方的半截（Windows 上改名
      撞见目标被占用会稍等重试，见 _replace）；
    - private=True 时临时文件**创建时**就是 0600：里面有密钥的文件不该有任何
      一刻按 umask 可读（写完再 chmod 留着这个窗口）。Windows 上 mode 基本
      无语义，照常写；
    - private=False 时沿用目标已有的权限位（没有目标就交给 umask）：改名换的是
      inode，不沿用的话用户手工收紧过的权限会被悄悄放宽；
    - 任何一步失败都清掉临时文件再原样抛 OSError，目标保持原样。
    - 编辑用户文件时用 check_writable=True：先无截断地打开已有目标，保留原来
      的写权限检查；不能因为目录可写，就用改名绕过只读文件的限制。

    父目录不存在会先建。不 fsync：防的是进程中途死掉，不是断电。
    """
    payload = data.encode(encoding) if isinstance(data, str) else data
    path.parent.mkdir(parents=True, exist_ok=True)
    original_mode = None
    if check_writable:
        try:
            probe = os.open(path, os.O_WRONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            pass
        else:
            try:
                info = os.fstat(probe)
                if kind := non_regular_kind(info.st_mode):
                    raise NotRegularFile(path, kind)
                original_mode = stat.S_IMODE(info.st_mode)
            finally:
                os.close(probe)
    elif not private:
        try:
            original_mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    mode = 0o600 if private else original_mode if original_mode is not None else 0o666
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(tmp, flags, mode)
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            #  fdopen 没接管成功，fd 还得自己关（接管之后绝不能再关第二次：
            #  那个号码可能已经被别的线程拿去用了）
            os.close(fd)
            raise
        with handle:
            if not private and original_mode is not None:
                # 创建时就不比原文件宽；恢复 umask 削掉的权限也必须在写正文前完成。
                os.chmod(tmp, original_mode)
            handle.write(payload)
        _replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


#  Windows 上目标正被另一个写者改名、或被读者短暂打开着的那一瞬，改名会报
#  "拒绝访问"——是瞬时的，稍等再来就过。POSIX 上改名不受已打开句柄影响，一次定论
_REPLACE_ATTEMPTS = 20 if os.name == "nt" else 1
_REPLACE_PAUSE = 0.01


def _replace(tmp: Path, path: Path) -> None:
    """改名到位；被占用（PermissionError）时退避重试，次数用尽原样抛出。"""
    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_PAUSE * attempt)
