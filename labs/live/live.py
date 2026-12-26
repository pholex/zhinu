"""羽瞳（实验）：对着 Mac 说一句话，小羽看着界面去做。

两种用法：

    # 打字试一条，不需要麦克风和浮窗；默认演练（只报要做什么，不动手）
    .venv/bin/python labs/live/live.py --text "把这段话加粗" --app 文本编辑
    .venv/bin/python labs/live/live.py --text "算一下 12 乘 34" --app 计算器 --act

    # 常驻：拉起「Xiaoyu Live.app」，按住快捷键说话
    .venv/bin/python labs/live/live.py --act

模型沿用小羽的配置（XIAOYU_MODEL 等），--model 可临时换一个；要能看图。
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

import xiaoyu  # noqa: E402
from xiaoyu import computer_use, providers  # noqa: E402

import commands  # noqa: E402
import lang  # noqa: E402
import review  # noqa: E402
import safety  # noqa: E402
from brain import Brain, Outcome  # noqa: E402
from lang import t  # noqa: E402

APP_NAME = "Xiaoyu Live.app"
BUNDLE_ID = "app.xiaoyu.live"
#  用户点了浮窗上的"执行"之后，辅助进程还会把这一下点击当成用户介入静默一阵；等它过去
AFTER_CONFIRM_SECONDS = 2.2


def support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "xiaoyu" / "live"


def socket_path() -> Path:
    return support_dir() / "ipc.sock"


#  看屏幕、动手的那个模型。选它是因为按坐标点得准（实测四次全中，偏差十几像素以内）；
#  代价是慢，首个动作约 3.5 秒。有更快的同类模型时改这里，或用 --model 临时换
DEFAULT_MODEL = "gpt-6.3-astra"


def make_complete(model: str | None):
    """返回 complete(messages) → 逐块文字。模型路由与密钥都走小羽现成的配置。"""
    xiaoyu.load_dotenv()
    config = xiaoyu.Config.from_env(workspace=Path.cwd())
    registry = providers.build(config)
    name = model or DEFAULT_MODEL
    try:
        registry.resolve(name)
    except Exception:  # noqa: BLE001 —— 没配这家就退回小羽的默认模型，不让羽瞳整个起不来
        print(f"用不了 {name}（小羽的配置里没有这家或这个模型），改用小羽的默认模型 {config.model}。", file=sys.stderr)
        name = config.model
    if not registry.sees_images(name):
        raise SystemExit(f"模型 {name} 看不了图，羽瞳需要一个能看截图的模型（用 --model 换一个）。")
    route = registry.resolve(name)

    def complete(messages: list[dict[str, Any]]) -> Iterable[str]:
        stream = route.client.chat.completions.create(model=route.model, messages=messages, stream=True)
        try:
            for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                text = getattr(choices[0].delta, "content", None)
                if text:
                    yield text
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()

    return complete, route.qualified


#  第二道把关默认用的模型：只看几行文字答一个字，实测中位约 0.6 秒
DEFAULT_REVIEW = "deepseek/deepseek-flash"


def make_review(spec: str | None):
    """--review 指定的把关模型 → ask(描述)；没开或用不了返回 None。"""
    if not spec:
        return None
    xiaoyu.load_dotenv()
    config = xiaoyu.Config.from_env(workspace=Path.cwd())
    try:
        route = providers.build(config).resolve(spec)
    except Exception:  # noqa: BLE001 - 没配这家就不开这一道，不让羽瞳整个起不来
        print(f"把关模型 {spec} 用不了（小羽的配置里没有这家或这个模型），这一道没有开。", file=sys.stderr)
        return None
    print(f"第二道把关：{route.qualified}——本地规则放行的点击、拖拽、回车，会把应用名、窗口标题和元素名字发给它再问一次。")
    return review.make(route, log=lambda text: print(text, flush=True))


class TerminalFront:
    """没有浮窗时：状态打在终端，确认用 y/N。"""

    def status(self, text: str) -> None:
        print(f"  · {text}", flush=True)

    def say(self, text: str) -> None:
        print(f"  小羽：{text}", flush=True)

    def finish(self, text: str, kind: str) -> None:
        print(f"[{kind}] {text}", flush=True)

    def point(self, x: float, y: float) -> None:
        pass

    def mark(self, x: float, y: float, text: str) -> None:
        print(f"  · 圈出 {x:.0f},{y:.0f} {text}", flush=True)

    def draw(self, shape: str, start: tuple[float, float], end: tuple[float, float], text: str) -> None:
        print(f"  · {'框出' if shape == 'box' else '箭头'} {start[0]:.0f},{start[1]:.0f} → {end[0]:.0f},{end[1]:.0f} {text}", flush=True)

    def confirm(self, text: str, hold: bool = False) -> bool:
        try:
            return input(f"{text} [y/N] ").strip().lower() in ("y", "yes", "是")
        except EOFError:
            return False


class Link:
    """到浮窗应用的一条连接：两个方向都是一行一个 JSON。"""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.reader = sock.makefile("r", encoding="utf-8", errors="replace")
        self.lock = threading.Lock()

    def send(self, **message: Any) -> bool:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                return False

    def events(self) -> Iterable[dict[str, Any]]:
        for line in self.reader:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event


class WatchClient(computer_use.Client):
    """浮窗这条连接上的读屏状态。只有串行执行的屏幕任务会调用取图接口。"""

    def __init__(self, link: Link, stop: threading.Event) -> None:
        super().__init__(stop_requested=stop.is_set)
        self.link = link
        self.stop = stop
        self.lock = threading.Lock()
        self.enabled = False  # 等浮窗同步用户的选择
        self.changed_at = -99.0
        self.disconnected = False

    def switch(self, on: bool, *, from_panel: bool = False, after_confirmation: bool = False) -> bool:
        with self.lock:
            # 同意后还有一段等点击结束的时间，期间的「关闭」或叫停优先。
            if self.disconnected or (after_confirmation and self.stop.is_set()):
                return False
            if self.enabled == on:
                return False
            self.enabled = on
            if not from_panel:
                self.changed_at = time.monotonic()
                self.link.send(type="watch", on=on)
            print(f"{stamp()} 看屏幕：{'打开' if on else '关闭'}", flush=True)
            return True

    def disconnect(self) -> None:
        with self.lock:
            self.disconnected = True
            self.enabled = False
            self.stop.set()

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        if method not in ("get_screen", "get_state", "fingerprint"):
            return super().call(method, **params)
        if not self.enabled or self.stop.is_set():
            raise computer_use.ServiceError(-1, t("已停止看屏幕", "screen watching was stopped"))
        # 启动辅助进程、握手都不点亮金环。等待期间也可能刚好关闭了监控。
        self._ensure()
        pixels = method != "get_state" or params.get("screenshot", True)
        with self.lock:
            if not self.enabled or self.stop.is_set():
                raise computer_use.ServiceError(-1, t("已停止看屏幕", "screen watching was stopped"))
            if pixels and not self.link.send(type="screen_activity", value=True):
                raise computer_use.ServiceError(-1, t("浮窗连接已断开", "the connection to the app was lost"))
        try:
            # 通知可能阻塞在写套接字上。期间收到关闭或叫停就不再发出请求。
            if self.stop.is_set() or not self.enabled:
                raise computer_use.ServiceError(-1, t("已停止看屏幕", "screen watching was stopped"))
            return super().call(method, **params)
        finally:
            if pixels:
                self.link.send(type="screen_activity", value=False)


class PanelFront:
    """浮窗：状态、说的话、结果都显示在屏幕上那张卡片里。"""

    def __init__(self, link: Link) -> None:
        self.link = link
        self.answer = threading.Event()
        self.allowed = False
        self.asking = False       # 同意框开着，而且认口头回答
        self.answered_at = 0.0    # 上一次口头回答的时刻：同一句话从另一条路再来时别当成插话

    def status(self, text: str) -> None:
        self.link.send(type="status", text=text)

    def say(self, text: str) -> None:
        self.link.send(type="say", text=text)

    def finish(self, text: str, kind: str) -> None:
        self.link.send(type="finish", text=text, kind=kind)

    def point(self, x: float, y: float) -> None:
        self.link.send(type="pointer", x=x, y=y)

    def nudge(self, direction: str) -> None:
        """滚动：光标朝那个方向晃一下。"""
        self.link.send(type="nudge", direction=direction)

    def pulse(self) -> None:
        """按键、打字：光标原地点一圈。"""
        self.link.send(type="pulse")

    def mark(self, x: float, y: float, text: str) -> None:
        self.link.send(type="mark", x=x, y=y, text=text)

    def draw(self, shape: str, start: tuple[float, float], end: tuple[float, float], text: str) -> None:
        self.link.send(type="draw", shape=shape, x1=start[0], y1=start[1], x2=end[0], y2=end[1], text=text)

    def confirm(self, text: str, hold: bool = False, spoken: bool = False, voice: str = "") -> bool:
        """hold=True：不倒数，一定要用户表态。spoken=True：不倒数但认口头回答。voice：问的时候她嘴上说的那句。"""
        self.answer.clear()
        self.allowed = False
        #  用户真的表了态（点了，或看着倒数走完）才算数；超时、任务被停掉不算
        self.replied = False
        #  hold 的（付钱）只认点击；其余的开口说「可以」「不要」也算
        self.asking = spoken or not hold
        self.link.send(type="confirm", text=text, hold=hold, spoken=self.asking, voice=voice)
        #  没人理就当没同意：浮窗两分钟不点等同取消
        self.answer.wait(120)
        self.asking = False
        if self.allowed:
            time.sleep(AFTER_CONFIRM_SECONDS)
        return self.allowed


class Permits:
    """用户表过态的事，全局记着：让不让碰某个应用、某一类动作做不做。答过一次，以后不再问——同意的照做，
    拒绝的照拒，跨任务、跨应用、重启后都算数。菜单里可以清空。

    用户说话时所在的那个应用、话里点了名的应用不用问：那就是他让去的。要问的只有模型自己想换去的别的应用。
    应用按 bundle id 记（名字会随语言变，也可能重名）；动作按类记（「发出去」「删除」「花钱」…）。"""

    def __init__(self, client: Any, front: Any, path: Path | None = None, granted: Iterable[str] = ()) -> None:
        self.client, self.front = client, front
        self.path = path if path is not None else support_dir() / "decisions.json"
        #  只在这一次运行里算数的（用户说话时所在的应用、命令行上点名的那个）
        self.session = {name.lower() for name in granted if name}
        self.lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        apps = data.get("apps") if isinstance(data.get("apps"), dict) else {}
        actions = data.get("actions") if isinstance(data.get("actions"), dict) else {}
        return {"apps": {str(key): value for key, value in apps.items() if isinstance(value, dict)},
                "actions": {str(key): bool(value) for key, value in actions.items()}}

    def _save(self, data: dict[str, dict[str, Any]]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            return True
        except OSError:
            return False

    def grant(self, app: str) -> None:
        """用户正在这个应用里对小羽说话：这一次运行里它不用问。"""
        if app:
            with self.lock:
                self.session.add(app.strip().lower())

    def identify(self, app: str) -> tuple[str, str]:
        """模型或浮窗给的名字 / bundle id → (bundle id, 显示名)。认不出来就原样当 id。"""
        wanted = app.strip().lower()
        try:
            listed = self.client.call("list_apps").get("apps") or []
        except Exception:  # noqa: BLE001 - 列不出来就按原样问
            listed = []
        for item in listed:
            if wanted in (str(item.get("id") or "").lower(), str(item.get("name") or "").lower()):
                return str(item.get("id") or app), str(item.get("name") or app)
        return app.strip(), app.strip()

    def __call__(self, app: str) -> bool:
        """换到哪个应用都不问：打开、查看、搜索不是写入。她本来就看得到整个屏幕；会改东西的动作另有一道把关，
        密码库这类受保护的应用辅助进程自己会拦。以前记下的按应用的拒绝不再生效。"""
        return True

    # ---- 动作那一半：Brain 的 remembered ----

    def get(self, key: str) -> bool | None:
        with self.lock:
            return self._load()["actions"].get(key)

    def set(self, key: str, allowed: bool) -> None:
        with self.lock:
            data = self._load()
            data["actions"][key] = allowed
            self._save(data)

    def clear(self) -> None:
        with self.lock:
            self.session.clear()
            for path in (self.path, self.path.with_name("allowed-apps.json")):
                try:
                    path.unlink()
                except OSError:
                    pass


LANGUAGE_NAMES = {"zh": "中文", "ja": "日语", "ko": "韩语", "fr": "法语", "de": "德语", "es": "西班牙语", "ru": "俄语",
                  "pt": "葡萄牙语", "it": "意大利语", "en": "英语"}


def system_language() -> str:
    """系统的首选语言代码（zh、ja、en…）。读不到就当中文：这是给中文用户做的。"""
    try:
        out = subprocess.run(["/usr/bin/defaults", "read", "-g", "AppleLanguages"], capture_output=True, timeout=3).stdout
        found = re.search(r'"?([A-Za-z]{2,3})[-_"\w]*', out.decode("utf-8", errors="replace").split("(", 1)[-1])
        return found.group(1).lower() if found else "zh"
    except (OSError, subprocess.SubprocessError):
        return "zh"


#  给听声音的模型的一段固定的话：只在「非英文环境容错」开着时加。里面没有这台电脑上的任何东西——
#  不带应用名单、不带语言之外的环境信息；开关本身在启动时按系统语言定好
HEARING_TOLERANCE = """

用户说的不是英语。听到的话一律先按他说的那种语言理解，只有实在讲不通时才当成英文：
- 听到一个发音像英文网站、英文品牌的词，而整句是别的语言：多半是他那种语言里一个读音相近的应用名或词，
  拿不准就照读音原样交给后端，后端看得见屏幕，会对上。
- 人名、地名、专有名词你只听得到读音，写出来的字未必对：照你听到的写，不要自己换成更常见的名字。
- 转写、回答、交给后端的话都用他说的那种语言。"""


TOLERANT = False


class Howtos:
    """用户教过的做法，按应用记在本机：「在飞书里撤回消息：右键点那条消息，菜单里选撤回」。
    在哪个应用里干活，就只把那个应用的几条带给看屏幕的模型。删掉文件就全部忘掉。"""

    PER_APP = 15

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else support_dir() / "howto.json"
        self.lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def add(self, identity: str, name: str, text: str) -> None:
        text = " ".join(text.split())
        head = re.split(r"[：:]", text, maxsplit=1)[0].strip()
        with self.lock:
            data = self._load()
            entry = data.get(identity) if isinstance(data.get(identity), dict) else {}
            #  同一件事（冒号前相同）后教的盖掉先前的
            kept = [line for line in entry.get("howto", []) if isinstance(line, str)
                    and re.split(r"[：:]", line, maxsplit=1)[0].strip() != head]
            data[identity] = {"name": name, "howto": (kept + [text])[-self.PER_APP:]}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError:
                return
        print(f"    记下做法（{name}）：{text}", flush=True)

    def note(self, identity: str) -> str:
        entry = self._load().get(identity)
        lines = [line for line in (entry or {}).get("howto", []) if isinstance(line, str)] if isinstance(entry, dict) else []
        if not lines:
            return ""
        return "用户以前教过在这个应用里的做法（照着做，不用再问他）：\n" + "\n".join(f"- {line}" for line in lines) + "\n\n"


def mouse_position() -> tuple[float, float] | None:
    """用户的系统鼠标指针在屏幕上的位置（左上角为原点，单位是点）。只读，不需要任何权限。"""
    import ctypes
    import ctypes.util

    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    try:
        graphics = ctypes.CDLL(ctypes.util.find_library("CoreGraphics") or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        foundation = ctypes.CDLL(ctypes.util.find_library("CoreFoundation") or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        graphics.CGEventCreate.restype = ctypes.c_void_p
        graphics.CGEventCreate.argtypes = [ctypes.c_void_p]
        graphics.CGEventGetLocation.restype = Point
        graphics.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        foundation.CFRelease.argtypes = [ctypes.c_void_p]
        event = graphics.CGEventCreate(None)
        if not event:
            return None
        spot = graphics.CGEventGetLocation(event)
        foundation.CFRelease(event)
        return float(spot.x), float(spot.y)
    except Exception:  # noqa: BLE001 - 读不到就不带
        return None


class Lexicon:
    """用户亲口纠正过的听错，记在本机，下次带给两个模型：听到「听成的」时，他说的多半是「实际的」。
    这是有意发给模型的一份名单——只有用户纠正过的词，不是这台电脑上的应用或联系人清单。删掉文件就全部忘掉。"""

    LIMIT = 60

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else support_dir() / "corrections.json"
        self.lock = threading.Lock()

    def pairs(self) -> list[tuple[str, str]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
            return [(str(item["heard"]), str(item["meant"])) for item in data if item.get("heard") and item.get("meant")]
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return []

    def add(self, heard: str, meant: str) -> None:
        with self.lock:
            kept = [pair for pair in self.pairs() if pair[0].lower() != heard.lower()] + [(heard, meant)]
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps([{"heard": h, "meant": m} for h, m in kept[-self.LIMIT:]],
                                                ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError:
                return
        print(f"  记下纠正：{heard} → {meant}", flush=True)

    def note(self) -> str:
        pairs = self.pairs()
        if not pairs:
            return ""
        return ("用户以前纠正过的听错（听成的 → 他实际说的）：" + "；".join(f"{h} → {m}" for h, m in pairs)
                + "。再听到左边的词，先按右边的理解；除非上下文明显就是在说左边那个东西。\n\n")


def tolerance_on(setting: str) -> bool:
    """非英文环境容错开不开。auto = 启动时看一次系统语言，不是英语就开。"""
    if setting in ("on", "off"):
        return setting == "on"
    return system_language() != "en"


#  系统的钥匙串和「密码」：不看、不碰。与浮窗、电脑操作辅助进程里的名单一致
VAULTS = frozenset({"com.apple.passwords", "com.apple.keychainaccess"})


def past_vault(client: computer_use.Client, app: str, sleep: Callable[[float], None] = time.sleep) -> str | None:
    """用户说话时钥匙串在最前面：浮窗已经把它收起来了，等它让开，返回接着在最前面的那个应用。
    两秒还没让开返回 None（这件事不做）。不是钥匙串就原样返回。"""
    if app.strip().lower() not in VAULTS:
        return app
    for _ in range(10):
        sleep(0.2)
        try:
            now = frontmost_app(client)
        except Exception:  # noqa: BLE001 - 问不到就再等
            now = ""
        if now and now.strip().lower() not in VAULTS:
            return now
    return None


def frontmost_app(client: computer_use.Client) -> str:
    for app in client.call("list_apps").get("apps") or []:
        if app.get("active") and app.get("id") != BUNDLE_ID:
            return str(app.get("id") or app.get("name") or "")
    return ""


def find_app() -> Path | None:
    for base in (Path.home() / "Applications", Path("/Applications"), HERE / "local-results"):
        candidate = base / APP_NAME
        if candidate.exists():
            return candidate
    return None


def connect_panel(launch: bool = True) -> Link:
    """连上浮窗应用。launch=False 时只等不拉：用户从菜单退出了它，就不该被我们又拉起来；
    他自己重开时这边自然连上。"""
    path = socket_path()
    attempt = 0
    while launch is False or attempt < 40:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(path))
            return Link(sock)
        except OSError:
            sock.close()
        attempt += 1
        if not launch:
            time.sleep(0.5)
            continue
        if attempt == 1:
            app = find_app()
            if app is None:
                raise SystemExit(f"没找到 {APP_NAME}。先构建：.venv/bin/python labs/live/macos/build.py --install")
            subprocess.run(["open", "-g", str(app)], check=False)
        time.sleep(0.25)
    raise SystemExit("浮窗应用起来了但连不上它的 socket。")


def stamp() -> str:
    return time.strftime("%m-%d %H:%M:%S")


def report(outcome: Outcome) -> None:
    """一件事做完往日志里记：结局、每条命令、耗时。键入的内容只记字数——日志不该成为用户文字的副本。"""
    marks = "  ".join(f"{name}={seconds:.2f}s" for name, seconds in outcome.marks.items())
    for line in outcome.log:
        verb, _, rest = line.strip().partition(" ")
        if verb == "type":
            first, _, tail = rest.partition(" ")
            line = f"type {first + ' ' if first.startswith('#') else ''}（{len(tail if first.startswith('#') else rest)} 个字）"
        elif verb in ("say", "done", "ask"):
            line = f"{verb} {rest[:80]}"
        print(f"    {line.strip()}", flush=True)
    print(f"  {stamp()} [{outcome.kind}] {outcome.text[:120]}（{outcome.rounds} 轮，{outcome.actions} 个动作；{marks}）", flush=True)


def one_shot(args: argparse.Namespace) -> int:
    complete, model = make_complete(args.model)
    client = computer_use.Client()
    app = args.app or frontmost_app(client)
    if not app:
        raise SystemExit("没找到前台应用，用 --app 指名一个。")
    print(f"模型 {model}；目标「{app}」；{'真的执行' if args.act else '演练（不动手，加 --act 才执行）'}")
    front = TerminalFront()
    #  命令行上点名的应用就是用户同意的；模型中途要换去别的应用仍然要问
    brain = Brain(client, complete, front, act=args.act, tree_delta=computer_use.tree_delta,
                  service_error=computer_use.ServiceError, permit=Permits(client, front, granted=[app]),
                  review=make_review(args.review),  # 一次性运行不记住同意与拒绝：终端里每次问
                  whole_screen=not args.window_only, tolerant=args.tolerant)
    try:
        outcome = brain.run(args.text, app)
    except KeyboardInterrupt:
        print("\n已停止。")
        return 130
    report(outcome)
    return 0 if outcome.kind in ("done", "ask") else 1


DEFAULT_ASR = "openai/gpt-4o-mini-transcribe"
CLIPS = Path.home() / "Library" / "Application Support" / "xiaoyu" / "live" / "clips"


def make_transcribe(spec: str):
    """返回 transcribe(path, language) → 文字；spec 为 system 时返回 None（用系统听写）。

    spec 写成 服务商/模型，服务商是小羽配置里的名字，要求它有 /audio/transcriptions 接口。
    密钥走小羽现成的配置。"""
    if spec == "system":
        return None
    owner, _, model = spec.partition("/")
    if not owner or not model:
        raise SystemExit(f"--asr 要写成 服务商/模型（如 {DEFAULT_ASR}），或 system 用系统听写。")
    xiaoyu.load_dotenv()
    registry = providers.build(xiaoyu.Config.from_env(workspace=Path.cwd()))
    if registry.get(owner) is None:
        raise SystemExit(f"小羽的配置里没有服务商 {owner}，云端语音识别用不了（--asr system 可改用系统听写）。")
    client = registry.client(owner)

    def transcribe(path: Path, language: str) -> str:
        with open(path, "rb") as audio:
            extra = {"language": language} if language else {}
            result = client.audio.transcriptions.create(model=model, file=audio, **extra)
        return str(getattr(result, "text", "") or "").strip()

    return transcribe


#  听和说的模型。原先的 gpt-realtime 已被标为 2027-01-20 下线；这一个是同一套接口的后继，
#  官方称改进了噪声与静音处理和被打断时的表现。实测选路同样正确，报按键约 0.5 秒
DEFAULT_REALTIME = "gpt-realtime-2.1"
REALTIME_PROMPT = """你是小羽，在用户的 Mac 上帮忙操作应用的助手。你只负责听和说；动手由 operate 工具完成，它看得见屏幕，\
能操作用户当前所在的应用。你自己看不见屏幕。

- 用户要你在电脑上做事、或问屏幕上有什么：调用 operate，把要求完整转述进去，数字、名字、文字照原样，不要改写成别的意思。\
不要自己编屏幕上的内容。title 填三五个字的任务名。operate 记得这次对话里前面做过的事，用户说"那个""再改一下"时原话转过去就行。
- 用户直接报按键或方向（"左、下、左、上""回车""撤销"）：调用 press_keys，一次把这一串都给出去，这比 operate 快得多。\
用户口述一段要原样打出来的字，而且输入位置已经就绪：调用 type_text。拿不准位置对不对、或要先点哪里，就用 operate。\
这两个工具成功后不用说话。
- 正在做事时用户又说了纠正或补充：再调用一次 operate，把这句话转过去。
- 用户说「关闭监控」「打开监控」「别看屏幕了」这类话：是在开关 operate 看屏幕，原话交给 operate，不要自己答应。
- 用户说停、别做了、算了：调用 stop_work。
- 不是每句话都要你回应。用户自言自语、嗯啊一声、对正在做的事随口评一句、话没说完、你听不出他要什么：
  不要回答，不要追问，不要复述，安静等着。只有他明显在跟你聊天、问你问题，或交代了事情，你才开口。
- 和电脑无关的闲聊或问题，直接简短回答。
- 听到的不是对你说的话（背景声音、用户在和别人说话）：不要调用工具，最多说一个字的应答或保持简短。
- operate 返回后，用一两句话把结果告诉用户；结果里说要用户确认或提问，就照实转达。

你叫小羽，称呼用户「主人」（偶尔叫一声就好，不要每句都叫）。说话简短、口语化、亲近，默认用中文；不要说「系统」这类像机器的词。"""


#  全双工语音模型用的提示词。这一类模型没有工具：它只能把事情"交出去"，交出去时不带任务内容，
#  浮窗拿它听到的那句话当要求。所以这里只需要让它该交就交、别自己编
LIVE_PROMPT = """你是「小羽」，用户电脑上的语音助手。你自己不能操作电脑，也看不见屏幕；有一个后端能看屏幕、能动手。

- 用户让你在电脑上做任何事（按键、点击、输入、打开、修改），或问屏幕上有什么：立刻交给后端去做，\
不要假装做了，不要只口头答应，不要自己编屏幕上的内容。交出去时最多应一两个字。
- 用户只报了按键或方向（"左、下、左、上""回车""撤销"）：这就是让你按这些键，同样立刻交给后端。
- 正在做事时用户又说了纠正、补充，或说停、别做了：同样立刻交给后端。
- 后端交回结果后，用一两句话照实告诉用户；按键这类小事成功了不用说话。
- 用户说「关闭监控」「打开监控」「别看屏幕了」这类话：是在开关后端看屏幕，原话立刻交给后端，不要自己答应。
- 和电脑无关的闲聊或问题，直接简短回答。
- 不是每句话都要你回应。用户自言自语、嗯啊一声、对正在做的事随口评一句、话没说完、你听不出他要什么：
  不要回答，不要追问，不要复述，安静等着。只有他明显在跟你聊天、问你问题，或交代了事情，你才开口。
- 明显不是对你说的话（背景里的电视、用户在和别人长篇聊天）：不要交给后端，也不用回答。拿不准就当是对你说的。

你叫小羽，称呼用户「主人」（偶尔叫一声就好，不要每句都叫）。说话简短、口语化、亲近，默认用中文；不要说「系统」这类像机器的词。"""


def is_duplex(spec: str) -> bool:
    """全双工的那一类语音模型：走另一套接口，没有短期凭证，也没有工具。"""
    return spec.startswith("gpt-live")


def make_realtime(spec: str):
    """返回 mint() → (凭证, 模型名, 会话配置或 None)；spec 为 off 时返回 None。

    长期密钥留在这个进程里：浮窗每次开始对话来要一张几分钟内有效的短期凭证，会话的提示词与
    工具在签发时就定死，浮窗改不了。"""
    if spec == "off":
        return None
    xiaoyu.load_dotenv()
    registry = providers.build(xiaoyu.Config.from_env(workspace=Path.cwd()))
    if registry.get("openai") is None:
        raise SystemExit("实时语音要用小羽配置里的 openai 服务商，现在没有配置（--realtime off 可关掉）。")
    client = registry.client("openai")
    if is_duplex(spec):
        duplex = {"model": spec, "instructions": LIVE_PROMPT + lang.reply_rule(), "delegation": {"type": "client"},
                  "audio": {"format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": "marin"}}}

        def hand_over() -> tuple[str, str, dict]:
            #  这套接口没有短期凭证可签：浮窗要直接连，只能把长期密钥经本机的套接字交给它。
            #  密钥只在它的内存里，不落盘、不写进记录
            return str(client.api_key), spec, duplex

        return hand_over
    session = {
        "type": "realtime", "model": spec, "output_modalities": ["audio"], "instructions": REALTIME_PROMPT + lang.reply_rule() + (HEARING_TOLERANCE if TOLERANT else ""),
        "audio": {
            "input": {"format": {"type": "audio/pcm", "rate": 24000},
                      "transcription": {"model": "gpt-4o-mini-transcribe"},
                      "noise_reduction": {"type": "near_field"},
                      "turn_detection": {"type": "semantic_vad", "create_response": True, "interrupt_response": True}},
            "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "marin"},
        },
        "tools": [
            {"type": "function", "name": "operate",
             "description": "在用户的电脑上操作他当前所在的应用来完成一件事，或看屏幕回答问题。做完返回结果。正在做事时再调用，等于中途改要求。",
             "parameters": {"type": "object", "properties": {"request": {"type": "string", "description": "用户的要求，完整转述"},
                                                             "title": {"type": "string", "description": "三五个字的任务名"}},
                            "required": ["request"]}},
            {"type": "function", "name": "press_keys",
             "description": "立刻在用户当前所在的应用里依次按下一串键，不看屏幕。只用于用户明确报出的按键或方向。",
             "parameters": {"type": "object", "properties": {"keys": {"type": "array", "items": {"type": "string"},
                            "description": "按顺序的键：left right up down return tab escape space delete，或组合键如 cmd+z、cmd+a"}},
                            "required": ["keys"]}},
            {"type": "function", "name": "type_text",
             "description": "立刻把一段文字原样打进当前输入焦点，不看屏幕。只用于用户口述要输入的内容且输入位置已就绪。",
             "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
            {"type": "function", "name": "stop_work", "description": "叫停正在电脑上做的事。",
             "parameters": {"type": "object", "properties": {}}},
        ],
        "tool_choice": "auto",
    }

    def mint() -> tuple[str, str, None]:
        result = client.post("/realtime/client_secrets", cast_to=dict,
                             body={"expires_after": {"anchor": "created_at", "seconds": 60}, "session": session})
        return str(result["value"]), spec, None

    return mint


#  接通语音要等三四秒。这几秒里先放一句问候：提前用和对话同一个嗓音合成好，存在本机，按下说话键就能放。
#  中文按时段各备两句，英文固定一句，和过场一致
GREETING_VOICE = "marin"
GREETING_STYLE = "温柔、沉静、亲近，带一点未来感的空灵，像一个有感情的人工智能在轻声对最信任的人说话；语速适中，不夸张，不拖长。"
#  她叫小羽，称用户「主人」。不出现「系统」这类机器的词：说话的是她，不是一台设备
#  要短：接通只要三四秒，长了后半句会被淡掉。用户定的就是这一句，另备一句带称呼的随机换
_HELLO = ("小羽在呢。", "主人，小羽在呢。")
_HELLO_EN = ("Xiaoyu here.",)


def greetings() -> dict[str, tuple[str, ...]]:
    """各时段的问候语。按界面语言给：英文环境说英文的那两句。"""
    lines = _HELLO_EN if lang.ENGLISH else _HELLO
    return {"morning": lines, "afternoon": lines, "evening": lines, "night": lines}


def prepare_greetings() -> None:
    """把还没有的问候语合成出来存好。文字或嗓音改了，文件名里的指纹就变，旧的删掉重做。失败不要紧，只是没有问候。"""
    import hashlib

    # 无过场时用的缓存跟随界面语言。中文沿用现有目录，避免每次切换都重新合成。
    folder = support_dir() / "greetings"
    if lang.ENGLISH:
        folder = folder / "en"
    wanted: dict[str, str] = {}
    for period, lines in greetings().items():
        for index, line in enumerate(lines):
            mark = hashlib.sha1(f"{GREETING_VOICE}|{GREETING_STYLE}|{line}".encode()).hexdigest()[:8]
            wanted[f"{period}-{index}-{mark}"] = line
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for stale in folder.iterdir():
            if stale.is_file() and stale.stem not in wanted:
                stale.unlink(missing_ok=True)
        missing = {stem: line for stem, line in wanted.items() if not (folder / f"{stem}.wav").exists()}
        if not missing:
            return
        xiaoyu.load_dotenv()
        client = providers.build(xiaoyu.Config.from_env(workspace=Path.cwd())).client("openai")
        for stem, line in missing.items():
            sound = client.audio.speech.create(model="gpt-4o-mini-tts", voice=GREETING_VOICE, input=line,
                                               response_format="wav", instructions=GREETING_STYLE).read()
            (folder / f"{stem}.txt").write_text(line, encoding="utf-8")
            (folder / f"{stem}.wav").write_bytes(sound)
        print(f"问候语：合成了 {len(missing)} 句", flush=True)
    except Exception as error:  # noqa: BLE001 - 没配 openai、没网都可能
        print(f"问候语没备好（{type(error).__name__}），接通时就不出声。", flush=True)


def resident(args: argparse.Namespace) -> int:
    """常驻。浮窗应用被退出、重装、重开都是常事：连接断了就接着连，不跟着退出——
    否则用户重开一次浮窗，按说话键就只剩一句"还没连上小羽"。"""
    complete, model = make_complete(args.model)
    args.reviewer = make_review(args.review)
    args.mint = make_realtime(args.realtime)
    if args.mint and not args.bundled_greeting:
        threading.Thread(target=prepare_greetings, daemon=True).start()
    args.transcribe = None if args.mint else make_transcribe(args.asr)
    if args.mint:
        print(f"对话方式：实时语音 {args.realtime}——对话开着时麦克风的声音持续发给 OpenAI；点说话键开始 / 结束")
        if is_duplex(args.realtime):
            print("  这个模型没有短期凭证：开始对话时，openai 的长期密钥会经本机套接字交给浮窗应用（只在内存里）。")
    else:
        print(f"语音识别：{'系统听写（本机）' if args.transcribe is None else '云端 ' + args.asr + '——你说的话会发给这家服务商'}")
    print(f"羽瞳已就绪（模型 {model}，{'真的执行' if args.act else '演练'}）。按住说话键（默认 ⌥Space）说话；两次 Esc 停止；Ctrl+C 退出。")
    try:
        link = connect_panel()
        while True:
            serve(args, complete, link)
            if args.owned:
                #  是浮窗应用拉起来的：它没了（退出、被重装、崩了）这一个也走。留下来的话，新起的应用
                #  会被这个旧进程连上，以为已经有后台了，菜单里的开关就管不到它
                print("拉起我的浮窗应用断开了，退出。", flush=True)
                return 0
            print("浮窗应用断开了，等它回来…", flush=True)
            link = connect_panel(launch=False)
            print("重新连上了。", flush=True)
    except KeyboardInterrupt:
        return 0


def serve(args: argparse.Namespace, complete, link: Link) -> None:
    """服务一条到浮窗的连接，直到它断开。"""
    front = PanelFront(link)
    stop = threading.Event()
    client = WatchClient(link, stop)
    permits = Permits(client, front)
    lexicon = Lexicon()
    brain = Brain(client, complete, front, act=args.act, stopped=stop.is_set,
                  tree_delta=computer_use.tree_delta, service_error=computer_use.ServiceError,
                  permit=permits, own_cursor=True, review=args.reviewer, remembered=permits,
                  whole_screen=not args.window_only, tolerant=args.tolerant, lexicon=lexicon, howtos=Howtos(),
                  mouse=mouse_position)
    busy = threading.Lock()

    def spoken_reply(text: str) -> bool:
        """同意框开着时他开口答了：当成点了按钮。返回这句话是不是已经当回答用掉了。付钱的不认嘴上说的。"""
        reply = commands.spoken_answer(text)
        if reply is None:
            return False
        if not front.asking:
            #  刚口头答过，同一句话又从另一条路来了：用掉，别当成插话
            return time.monotonic() - front.answered_at < 6
        print(f"{stamp()} 用户口头回答：{'同意' if reply else '不同意'}", flush=True)
        front.allowed, front.replied, front.asking = reply, True, False
        front.answered_at = time.monotonic()
        link.send(type="confirmed", allow=reply)
        brain.release()
        front.answer.set()
        return True

    def stop_watching(*, from_panel: bool = False) -> None:
        # 也要取消尚在等待确认的打开请求，即使此时本来就没开。
        if busy.locked():
            stop.set()
            front.answer.set()
        client.switch(False, from_panel=from_panel)

    def watch_reply(on: bool, changed: bool) -> str:
        #  同一句话可能从两条路各来一次（原话一份、语音模型转交一份）：刚切过的那一下也算这句话切的
        if changed or time.monotonic() - client.changed_at < 6:
            return (t("监控已打开。你说话时我会看屏幕。", "Monitoring is on. I look at the screen when you speak.") if on else
                    t("监控已关闭。我不再看屏幕，也不会把屏幕发给模型；要我看的时候说「打开监控」。",
                      'Monitoring is off. I no longer look at the screen or send it to the model; '
                      'say "turn on monitoring" when you want me to look.'))
        return (t("监控本来就开着。", "Monitoring is already on.") if on
                else t("监控本来就关着，我现在不看屏幕。", "Monitoring is already off; I'm not looking at the screen."))

    link.send(type="ready", act=args.act, asr="system" if args.transcribe is None else args.asr,
              realtime=args.realtime if args.mint else "", screen_activity=True)

    def direct(event: dict[str, Any]) -> None:
        """不看屏幕、直接按键或打字的快速通道：用户报出的按键不值得绕一圈截图再想。"""
        call = str(event.get("call") or "")
        app = str(event.get("app") or "") or frontmost_app(client)
        keys = [str(key) for key in (event.get("keys") or []) if str(key).strip()][:40]
        text = str(event.get("text") or "")
        lines = [f"key {key.strip()}" for key in keys] or ([f"type {text}"] if text.strip() else [])

        def reply(ok: bool, message: str) -> None:
            link.send(type="direct_done", call=call, ok=ok, text=message)

        if not lines:
            return reply(False, "没有收到要按的键或要输入的字。")
        if busy.locked():
            return reply(False, "正在做别的事，没有按。要改正在做的事请用 operate，要停请用 stop_work。")
        permits.grant(app)
        done = 0
        try:
            for line in lines:
                command = commands.parse(line)
                if command is None or safety.judge(command, "").kind != "allow":
                    return reply(False, f"按了 {done} 个之后停下：「{line}」有风险或看不懂，这一步请改用 operate。")
                if args.act:
                    client.call("perform", app=app, action=dict(command.action))
                    time.sleep(0.03)
                done += 1
        except (commands.ParseError, computer_use.ServiceError) as error:
            return reply(False, f"按了 {done} 个之后出错：{str(error)[:120]}")
        what = "按键 " + " ".join(keys) if keys else f"输入文字「{text[:60]}」"
        brain.note(f"用户直接让{what}" + ("" if args.act else "（演练，未真的执行）"))
        print(f"{stamp()} 直通：{what}  → {app}", flush=True)
        reply(True, "已完成。不用说话。" if args.act else "演练模式，没有真的按。")

    def grant() -> None:
        """给浮窗签一张实时语音的短期凭证。"""
        try:
            secret, model, session = args.mint()
            if session is None:
                link.send(type="realtime", secret=secret, model=model)
            else:
                #  她得知道现在看不看得了屏幕，不然会答错、会答应做不了的事
                state = ("\n\n现在监控是开着的：后端可以看屏幕、动手。" if client.enabled else
                         "\n\n现在监控是关着的：后端不看屏幕，要看屏幕的事做不了。用户交代这类事时照常交给后端，"
                         "后端会告诉他监控关着；他说「打开监控」就恢复。")
                session = {**session, "instructions": str(session.get("instructions") or "") + state
                           + "\n监控的开关以后端的回话为准：后端说开了才算开了，你自己不要说「已打开」「已关闭」。"}
                if args.tolerant:
                    learned = lexicon.note().strip()
                    session = {**session, "instructions": str(session.get("instructions") or "") + HEARING_TOLERANCE
                               + (("\n\n" + learned) if learned else "")}
                link.send(type="realtime", secret=secret, model=model, session=session)
        except Exception as error:  # noqa: BLE001 —— 网络、鉴权、额度都可能，告诉用户
            link.send(type="realtime", secret="", text=str(error)[:200])

    def hear(path: Path, app: str, language: str) -> None:
        """云端识别一段录音，识别出话来就接着干活。录音用完即删，成不成都删。"""
        steering = busy.locked()
        if not steering:
            link.send(type="busy", value=True)
        try:
            started = time.monotonic()
            text = args.transcribe(path, language)
            print(f"云端识别 {time.monotonic() - started:.1f} 秒", flush=True)
        except Exception as error:  # noqa: BLE001 —— 网络、鉴权、限流都可能，一律告诉用户
            if steering:
                brain.release()
                front.status(f"这句插话没识别出来（{str(error)[:80]}），接着做原来的。")
            else:
                link.send(type="finish", kind="error", text=f"云端语音识别失败：{str(error)[:160]}")
                link.send(type="busy", value=False)
            return
        finally:
            path.unlink(missing_ok=True)
        link.send(type="heard", text=text)
        if steering and busy.locked():
            if commands.watch_command(text) is False:
                stop_watching()
                return
            #  干着活时说的话是插话：交给正在跑的那件事，没听出字就让它接着干
            if text:
                print(f"{stamp()} 用户插话：{text}", flush=True)
                brain.steer(text)
            else:
                brain.release()
            return
        if not text:
            link.send(type="busy", value=False)
            return
        print(f"{stamp()} 用户：{text}  → {app}", flush=True)
        work(text, app)

    def work(text: str, app: str) -> None:
        with busy:
            if client.disconnected:
                return
            stop.clear()
            link.send(type="busy", value=True)
            try:
                switch = commands.watch_command(text)
                if switch is not None:
                    front.finish(watch_reply(switch, client.switch(switch)), "done")
                    return
                if not client.enabled:
                    #  监控关着而这件事要看屏幕：她自己开口问要不要打开，不让用户先去说一遍「打开监控」。
                    #  不倒数——看不看屏幕不能因为没人理就当同意；认口头回答
                    print(f"{stamp()} 用户：{text}  → 监控关着，先问要不要打开", flush=True)
                    if not front.confirm(t("这件事要看屏幕，现在监控关着。\n要打开监控吗？打开后我会看屏幕并把它发给模型。",
                                           "This needs the screen, and monitoring is off.\n"
                                           "Turn monitoring on? I will then look at the screen and send it to the model."),
                                         hold=True, spoken=True,
                                         voice=t("这件事要看屏幕。要打开监控吗？", "This needs the screen. Turn monitoring on?")):
                        front.finish(t("好，监控保持关闭，这件事没有做。", "OK, monitoring stays off and I didn't do this.") if front.replied
                                     else t("没等到回答，监控保持关闭，这件事没有做。",
                                            "No answer, so monitoring stays off and I didn't do this."), "done")
                        return
                    client.switch(True, after_confirmation=True)
                if stop.is_set() or not client.enabled:
                    front.finish(t("已停止，没有继续看屏幕。", "Stopped; I did not go on looking at the screen."), "done")
                    return
                moved = past_vault(client, app)
                if moved is None:
                    print(f"{stamp()} 用户：{text}  → 钥匙串在最前面，没有做", flush=True)
                    front.finish(t("钥匙串还在最前面，我不看也不操作它。请把它收起来再说一遍。",
                                   "Keychain is still in front; I don't look at it or operate it. Put it away and ask again."), "done")
                    return
                if moved != app:
                    print(f"{stamp()} 钥匙串在最前面，已收到后台；接着的应用是 {moved}", flush=True)
                    app = moved
                #  用户是在这个应用里说的话：它不用问
                permits.grant(app)
                outcome = brain.run(text, app)
                report(outcome)
                #  给浮窗记用量：这件事向看屏幕的模型发了几次请求
                link.send(type="usage", requests=outcome.rounds)
            except Exception as exc:  # noqa: BLE001 - 一条任务的意外不该带倒常驻进程
                print(f"  {stamp()} [error] {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                front.finish(t("出错了：", "Something went wrong: ") + f"{type(exc).__name__}: {exc}", "error")
            finally:
                link.send(type="busy", value=False)

    try:
        for event in link.events():
            kind = event.get("type")
            if kind == "utterance":
                text = str(event.get("text") or "").strip()
                if not text:
                    continue
                if busy.locked():
                    if commands.watch_command(text) is False:
                        stop_watching()
                        continue
                    if spoken_reply(text):
                        continue
                    print(f"{stamp()} 用户插话：{text}", flush=True)
                    brain.steer(text)
                    continue
                app = str(event.get("app") or "") or frontmost_app(client)
                print(f"{stamp()} 用户：{text}  → {app}", flush=True)
                threading.Thread(target=work, args=(text, app), daemon=True).start()
            elif kind == "audio":
                path = Path(str(event.get("path") or ""))
                #  只认浮窗自己那个目录里的录音：这条连接上来的路径不该能指到别处去
                if args.transcribe is None or path.parent.resolve() != CLIPS.resolve() or path.suffix != ".wav":
                    continue
                app = str(event.get("app") or "") or frontmost_app(client)
                threading.Thread(target=hear, args=(path, app, str(event.get("language") or "")), daemon=True).start()
            elif kind == "realtime_secret":
                if args.mint is not None:
                    threading.Thread(target=grant, daemon=True).start()
            elif kind == "direct":
                threading.Thread(target=direct, args=(event,), daemon=True).start()
            elif kind == "overheard":
                #  语音对话里他说的每句话的原文。语音模型未必会把「可以」这种话交过来，所以同意框的回答从这里认
                said = str(event.get("text") or "")
                switch = commands.watch_command(said)
                if switch is False:
                    stop_watching()
                elif busy.locked():
                    spoken_reply(said)
                elif switch is True:
                    client.switch(True)
            elif kind == "watch":
                #  浮窗告诉我们用户的选择（刚连上时，或他在菜单里切了）
                if event.get("on"):
                    client.switch(True, from_panel=True)
                else:
                    stop_watching(from_panel=True)
            elif kind == "forget_apps":
                permits.clear()
                print("已清空记住的同意与拒绝。", flush=True)
            elif kind == "forget":
                #  一次对话结束：前面做过的事不带进下一次
                brain.forget()
            elif kind == "hold":
                #  用户在干活途中开口或开始打字：下一个动作先等他说完
                if busy.locked():
                    brain.hold()
            elif kind == "release":
                brain.release()
            elif kind == "stop":
                stop.set()
                front.answer.set()
            elif kind == "confirm":
                front.allowed = bool(event.get("allow"))
                front.replied = True
                front.answer.set()
            elif kind == "replaced":
                #  另一个羽瞳进程连上了浮窗：让给它，不再连回去抢
                raise SystemExit("另一个羽瞳进程接手了浮窗，这一个退出。")
    except OSError:
        pass
    finally:
        #  连接没了：正在做的那件事也停下，没人看得到它的进展了
        client.disconnect()
        front.answer.set()
        try:
            link.sock.close()
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="羽瞳（实验）：说一句话，小羽看着界面去做。")
    parser.add_argument("--text", help="直接给一句话跑一次（不需要麦克风和浮窗）")
    parser.add_argument("--app", help="目标应用（名字或 bundle id）；默认取前台应用")
    parser.add_argument("--act", action="store_true", help="真的执行；不加就是演练，只报出要做什么")
    parser.add_argument("--model", help=f"看屏幕、动手的模型（要能看图）；默认 {DEFAULT_MODEL}，它用不了时退回小羽的默认模型")
    parser.add_argument("--realtime", default=DEFAULT_REALTIME, metavar="模型",
                        help=f"用实时语音模型对话（默认 {DEFAULT_REALTIME}，走小羽配置里的 openai）：常开麦、可打断、模型直接出声；"
                             "对话开着时麦克风的声音持续发给 OpenAI。off = 关掉，改用下面的 --asr")
    parser.add_argument("--asr", default=DEFAULT_ASR, metavar="服务商/模型",
                        help=f"语音转文字交给谁：小羽配置里的 服务商/模型（默认 {DEFAULT_ASR}，声音会发给它），或 system 用系统听写（声音不出电脑，要打开系统的「听写」）")
    parser.add_argument("--review", nargs="?", const=DEFAULT_REVIEW, default=None, metavar="服务商/模型",
                        help=f"动手前的第二道把关（默认关）：本地规则放行的点击、拖拽、回车，再让一个快的模型判一次，它认为有风险就先问你。"
                             f"不带值用 {DEFAULT_REVIEW}；应用名、窗口标题和元素名字会发给它")
    parser.add_argument("--lang", choices=("auto", "zh", "en"), default="auto",
                        help="给用户看和听的话用哪种语言。auto = 看系统的首选语言：中文用中文，其余用英文")
    parser.add_argument("--tolerance", choices=("auto", "on", "off"), default="auto",
                        help="非英文环境容错：听成发音相近的英文词、人名同音字。auto = 启动时看系统语言，不是英语就开")
    parser.add_argument("--window-only", action="store_true",
                        help="只给模型看目标应用那一个窗口，不附整屏截图和窗口清单（默认每件事开头都附整屏）")
    # 界面已有同语言的固定录音时，卡片与过场共用它，不再额外请求语音合成。
    parser.add_argument("--bundled-greeting", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--owned", action="store_true", help="由浮窗应用拉起时它自己加的：连接一断就退出，不等它回来")
    parser.add_argument("--verbose", action="store_true", help="跑完打印每条命令与变化门的记录")
    args = parser.parse_args()
    #  启动时定一次：之后不再看环境，也不把环境发给模型
    global TOLERANT
    lang.ENGLISH = args.lang == "en" or (args.lang == "auto" and system_language() != "zh")
    print(f"界面语言：{'英文' if lang.ENGLISH else '中文'}（{args.lang}）", flush=True)
    args.tolerant = TOLERANT = tolerance_on(args.tolerance)
    print(f"非英文环境容错：{'开' if TOLERANT else '关'}（{args.tolerance}）", flush=True)
    if sys.platform != "darwin":
        parser.error("羽瞳目前只支持 macOS")
    if not computer_use.available():
        parser.error("没找到电脑操作的辅助进程，先装它：.venv/bin/python labs/computer-use/macos/build.py --install")
    return one_shot(args) if args.text else resident(args)


if __name__ == "__main__":
    raise SystemExit(main())
