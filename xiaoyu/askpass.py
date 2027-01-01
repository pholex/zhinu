"""sudo 的密码提示通道（askpass）。

bash 工具起的命令没有控制终端（stdin 接 /dev/null、独立会话），sudo 要密码时
读不到 tty 就直接失败。sudo 自带的出路是 askpass：`SUDO_ASKPASS` 指向一个
helper 程序，没有 tty 时 sudo 就执行它、把它的 stdout 当密码（这条退路 sudo
只在 `DISPLAY` 非空时走——它把"没有 tty 但有 DISPLAY"当作图形环境）。

这里的 helper 不自己问人：它连回本进程的 unix socket，把 sudo 给的提示文案
交过来；本进程在前端（TUI 的遮罩输入框 / 明文 REPL 的 getpass）向用户要密码，
再原样回给 helper。密码只在内存里走一趟交给 sudo：不落盘、不进会话记录、
不出现在工具输出里，模型从头到尾看不见。

为什么不做"密码转发"（小羽把密码存起来再喂给 `sudo -S`）：那要求密码进配置、
进环境或进会话文件，任何一处外流都等于整机 root。askpass 让密码只走 sudo
自己要密码的那条路。

为什么要在内存里记一会儿：终端里 sudo 验证过一次，几分钟内再用不问（凭据记在
tty 上）。bash 工具起的命令没有 tty，sudo 退而按父进程记账，而每次工具调用的
父进程多半不同，它自己的凭据缓存基本命中不了——一场运维会话里十条 sudo 就要
敲十次密码。所以通道自己记：用户敲过的密码在本进程内存里留一段空闲时间
（`Config.askpass_cache_minutes`，每次使用续期，0 = 不记），期间 sudo 再来要就
直接答。只在内存：不落盘、不进环境变量、不进会话文件，进程退出即清。

记住之后多出来的一个口子和堵法：没有缓存时，任何连上 socket 的同用户进程只能
换来一个密码框，用户看得见；有了缓存它能静默拿到密码——沙箱里免确认的命令
直接跑 helper 就能把密码打进工具输出。所以缓存**只答给 sudo 亲自起的 helper**
（连接对端的父进程叫 sudo 且带 root 身份，见 `sudo_requester`），其余连接照旧
问人，问到的也不记。沙箱里 sudo 起不来或拿不到 root 身份，过不了这一关。
挡不住的是沙箱外的同用户进程自己调 `sudo -A` 借这条通道——与终端里 tty 凭据
在有效期内能被同一终端的任何进程借用是同一类暴露，靠空闲过期收窄。

边界：
- 沙箱里 setuid 程序起不来（Seatbelt 拒绝 exec，bubblewrap 的用户命名空间里
  sudo 不是 root），所以这条通道实际只在升权（danger-full-access）或关掉沙箱
  （`XIAOYU_SANDBOX=0`）时起作用；升权本身仍要用户确认。
- 只给**前台** bash 调用装：后台任务没人在等，helper 连上来无人应答只会挂住。
- 只给命令里认得出提权入口（`command_check.privileged_command`）的调用装：
  `DISPLAY` 这个副作用不该落到每条普通命令上（Linux 上不少程序看到 DISPLAY
  就去找图形环境）。
- 无人值守（`-p`、serve、ACP）没有前端可问，不装；sudo 照旧报"需要终端"。
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, NamedTuple

#  前端的密码提问函数：(sudo 的提示文案, 正在跑的命令[, 留存说明]) -> 密码；
#  None = 用户取消。第三个参数只在这次问到的密码会被记住时才传（见 retention_note）。
SecretPrompt = Callable[..., "str | None"]

#  helper 交过来的提示文案上限：它来自 sudo（或任何能连上 socket 的同用户进程），
#  只用来给人看一眼，没必要收一整篇
_MAX_PROMPT_BYTES = 4096
#  helper 发提示、本进程读完的时限：正常是毫秒级，读不到就当它死了，别挂住等待循环
_HANDSHAKE_SECONDS = 5.0

#  helper 本体：不 import xiaoyu（起得快，也不依赖安装布局），只靠标准库。
#  socket 路径从自己所在目录推：sudo 执行 helper 时环境不一定原样传过来。
_HELPER_SOURCE = '''\
import os
import socket
import sys

path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sock")
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.connect(path)
prompt = " ".join(sys.argv[1:])
sock.sendall(prompt.encode("utf-8", "replace")[:%(max_prompt)d])
sock.shutdown(socket.SHUT_WR)
chunks = []
while True:
    data = sock.recv(4096)
    if not data:
        break
    chunks.append(data)
answer = b"".join(chunks)
if not answer:
    sys.exit(1)
sys.stdout.buffer.write(answer)
sys.stdout.flush()
''' % {"max_prompt": _MAX_PROMPT_BYTES}


class _Process(NamedTuple):
    ppid: int
    uids: frozenset[int]  # 有效 uid 与 saved uid：setuid 程序降权后 saved 里仍留着 0
    name: str


def _peer_pid(conn: socket.socket) -> int | None:
    """unix socket 对端（调 connect 的那个进程）的 pid；本平台取不到返回 None。"""
    try:
        if sys.platform == "darwin":
            #  SOL_LOCAL = 0、LOCAL_PEERPID = 2：socket 模块没导出这两个常量
            raw = conn.getsockopt(0, 2, struct.calcsize("i"))
            pid = struct.unpack("i", raw)[0]
        elif sys.platform.startswith("linux"):
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid = struct.unpack("3i", raw)[0]
        else:
            return None
    except (OSError, struct.error, AttributeError):
        return None
    return pid if pid > 0 else None


def _process(pid: int) -> _Process | None:
    """进程的父 pid、有效与 saved uid、程序名；查不到（已退出、无权看）返回 None。"""
    try:
        if sys.platform.startswith("linux"):
            fields: dict[str, str] = {}
            with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    key, _, value = line.partition(":")
                    fields[key] = value.strip()
            uids = fields["Uid"].split()  # real effective saved fs
            return _Process(int(fields["PPid"]), frozenset({int(uids[1]), int(uids[2])}), fields["Name"])
        done = subprocess.run(
            ["/bin/ps", "-o", "ppid=,uid=,svuid=,comm=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_HANDSHAKE_SECONDS,
            check=False,
        )
        parts = done.stdout.decode("utf-8", errors="replace").split(None, 3)
        if done.returncode != 0 or len(parts) != 4:
            return None
        return _Process(int(parts[0]), frozenset({int(parts[1]), int(parts[2])}), parts[3].strip())
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None


def sudo_requester(conn: socket.socket) -> int | None:
    """连上来的是不是 sudo 亲自起的 helper：是就返回那个 sudo 的 pid，否则 None。

    sudo 起 askpass 时自己留着 root 身份（有效或 saved uid 为 0）、把子进程降成
    调用者再 exec helper，所以对端的父进程是一个叫 sudo 的带 root 身份的进程。
    普通进程造不出这个形状：root 身份只能来自 setuid-root 的程序本身。
    任何一步查不到都算"不是"——代价只是这次照旧问人。
    """
    peer = _peer_pid(conn)
    if peer is None:
        return None
    helper = _process(peer)
    if helper is None:
        return None
    parent = _process(helper.ppid)
    if parent is None or os.path.basename(parent.name) != "sudo" or 0 not in parent.uids:
        return None
    return helper.ppid


def retention_note(seconds: float) -> str:
    """这次问到的密码会被记住多久：给前端接在密码提示后面，让用户敲之前就知道。"""
    minutes = seconds / 60
    shown = f"{minutes:g}" if minutes >= 1 else f"{seconds:g} 秒"
    unit = " 分钟" if minutes >= 1 else ""
    return f"小羽在内存里记 {shown}{unit}（空闲计时，用一次续一次），期间 sudo 不再问"


def supported() -> bool:
    """本平台能不能装这条通道：要 unix socket、要有解释器给 helper 用。"""
    return os.name == "posix" and bool(sys.executable) and hasattr(socket, "AF_UNIX")


class AskpassBridge:
    """一条 askpass 通道：私有目录（0700）里放 helper 与 unix socket，本进程持听端。

    `service()` 是非阻塞的：等待循环每片问一次，有 helper 连上来才问人。问人
    期间 agent 线程就停在这里——sudo 那头同样在等，不冲突。

    `cache_seconds` > 0 时记住用户敲过的密码（见模块说明）：只答给 sudo 亲自起的
    helper，空闲这么久就丢，每次使用续期。
    """

    def __init__(self, directory: Path, listener: socket.socket) -> None:
        self._dir: Path | None = directory
        self._listener: socket.socket | None = listener
        self.helper = str(directory / "ask")
        self.cache_seconds = 0.0
        #  bytearray 而不是 str：丢的时候能就地抹零（前端交来的那个 str 管不到）
        self._secret: bytearray | None = None
        self._used_at = 0.0
        #  上一次拿到答复的那个 sudo：同一个 sudo 再来要 = 上次给的密码被拒了
        self._answered: int | None = None
        #  这次问到的密码会不会被记住：前端据此如实告诉用户（service 调 prompt 前置好）
        self.will_remember = False

    def forget(self) -> None:
        """丢掉记住的密码，就地抹零。"""
        if self._secret is not None:
            for index in range(len(self._secret)):
                self._secret[index] = 0
            self._secret = None

    def expire(self) -> None:
        """空闲超时（或缓存被关掉）就丢。每条前台命令开跑前调一次，不等下一次 sudo。"""
        if self._secret is not None and (
            self.cache_seconds <= 0 or time.monotonic() - self._used_at >= self.cache_seconds
        ):
            self.forget()

    @property
    def remembering(self) -> bool:
        return self._secret is not None

    @classmethod
    def create(cls) -> AskpassBridge | None:
        """建通道；本平台不支持或建不起来（临时目录不可写、socket 路径过长）返回 None。"""
        if not supported():
            return None
        directory: Path | None = None
        listener: socket.socket | None = None
        try:
            directory = Path(tempfile.mkdtemp(prefix="xiaoyu-askpass-"))
            (directory / "helper.py").write_text(_HELPER_SOURCE, encoding="utf-8")
            #  sudo 直接 exec 这个文件：要可执行、要 shebang。解释器路径带空格或
            #  引号时 shebang 不可靠，所以套一层 /bin/sh 再 exec，路径按 shell 规则引用。
            #  -I：隔离模式，不从 cwd / 环境里找模块——helper 跑在模型选的目录下。
            script = "#!/bin/sh\nexec {python} -I {helper} \"$@\"\n".format(
                python=shlex.quote(sys.executable),
                helper=shlex.quote(str(directory / "helper.py")),
            )
            helper = directory / "ask"
            helper.write_text(script, encoding="utf-8")
            helper.chmod(0o700)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(directory / "sock"))
            listener.listen(4)
            listener.setblocking(False)
        except OSError:
            if listener is not None:
                with contextlib.suppress(OSError):
                    listener.close()
            if directory is not None:
                shutil.rmtree(directory, ignore_errors=True)
            return None
        bridge = cls(directory, listener)
        atexit.register(bridge.close)
        return bridge

    def env(self, base: dict[str, str]) -> dict[str, str]:
        """给子进程环境装上通道：`SUDO_ASKPASS` 指向 helper；`DISPLAY` 用户没设就补一个
        占位值——sudo 没有 tty 时只在 DISPLAY 非空的情况下才去调 askpass。"""
        env = dict(base)
        env["SUDO_ASKPASS"] = self.helper
        env.setdefault("DISPLAY", "xiaoyu-askpass")
        return env

    def service(self, prompt: Callable[[str], str | None]) -> float:
        """收一次 helper 的请求并答复，没有请求立即返回。

        返回花在这次请求上的秒数：用户敲密码的时间不该算进命令的超时。
        记着密码且请求来自 sudo 亲自起的 helper 时不问人，直接答并续期。
        用户取消（prompt 返回 None）就什么都不发、直接关连接：helper 退出码非零，
        sudo 报"没有提供密码"，一次性失败、不重试。
        """
        if self._listener is None:
            return 0.0
        try:
            conn, _ = self._listener.accept()
        except (BlockingIOError, InterruptedError):
            return 0.0
        except OSError:
            return 0.0
        started = time.monotonic()
        with conn:
            text = self._read_prompt(conn)
            sudo_pid = sudo_requester(conn) if self.cache_seconds > 0 else None
            #  同一个 sudo 第二次来要：上次答的密码不对（敲错了，或用户改过密码）
            if sudo_pid is not None and sudo_pid == self._answered:
                self.forget()
            self.expire()
            self._answered = sudo_pid
            if sudo_pid is not None and self._secret is not None:
                self._used_at = time.monotonic()
                with contextlib.suppress(OSError):
                    conn.sendall(bytes(self._secret) + b"\n")
                return time.monotonic() - started
            self.will_remember = sudo_pid is not None
            try:
                answer = prompt(text)
            finally:
                self.will_remember = False
            if answer is not None:
                secret = answer.encode("utf-8", "replace")
                with contextlib.suppress(OSError):
                    conn.sendall(secret + b"\n")
                if sudo_pid is not None:
                    self.forget()
                    self._secret = bytearray(secret)
                    self._used_at = time.monotonic()
        return time.monotonic() - started

    @staticmethod
    def _read_prompt(conn: socket.socket) -> str:
        """读到 helper 关写端为止，有界；只留可打印字符——这段文案要上屏给人看。"""
        conn.settimeout(_HANDSHAKE_SECONDS)
        chunks: list[bytes] = []
        size = 0
        with contextlib.suppress(OSError):
            while size < _MAX_PROMPT_BYTES:
                data = conn.recv(_MAX_PROMPT_BYTES - size)
                if not data:
                    break
                chunks.append(data)
                size += len(data)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        return "".join(ch for ch in text if ch.isprintable()).strip()

    def close(self) -> None:
        self.forget()
        if self._listener is not None:
            with contextlib.suppress(OSError):
                self._listener.close()
            self._listener = None
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
