"""羽瞳的主循环：一句话 → 看界面 → 模型逐行写命令 → 写出一行执行一行 → 画面变了再看。

与内置 computer_use 工具的差别只在节奏：那边是"一次工具调用做一步，做完整棵树加截图
回给模型"；这边模型一口气写若干行，第一行落地时后面几行还在生成，界面没变就不再截图。
读界面、合成输入、用户介入时让位，全都还是辅助进程的事，这里不重做。

不依赖内核的会话与工具循环：只借模型路由（providers.build）发一次流式请求。
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol

import commands
import gate
import lang
import review
import safety
from lang import t

#  一次任务最多看几轮界面：防止模型在一个弹窗上来回打转
MAX_ROUNDS = 12
#  一轮里最多执行几条动作：再多说明模型没在等界面反馈
MAX_ACTIONS_PER_ROUND = 8
#  用户介入（辅助进程回 -32012）
USER_ACTIVE = -32012
#  用户按着说话键、还没把话说完时，最多等这么久；再久就当他不说了，接着干
HOLD_SECONDS = 30.0
#  插话前后这么多秒内的「用户正在操作」多半就是插话本身（按说话键、打字）：等一等重试，不当成让位
STEER_GRACE = 8.0
#  一次对话里做过的事记这么久、这么多条：够接上"把那个删掉""再改一下"，又不至于把很久以前的事带进来
#  屏幕上那枚小羽自己的光标滑到位要的时间：先让人看见它要点哪里，再点
POINTER_GLIDE = 0.25
MEMORY_SECONDS = 900.0
MEMORY_ITEMS = 8

SYSTEM_PROMPT = """你在替用户操作他的 Mac。用户说一句话，你看他的屏幕，然后写命令去做。

每件事开头你会看到两样东西：整个屏幕的截图和窗口清单（弄清现在是什么情况、他说的东西在哪个窗口），
以及他说话时所在的那个应用的界面（元素清单和窗口截图，动手用这个）。他说的未必是眼前这个应用里的事：
先看整个屏幕判断该在哪里做，不在当前应用就用 app 换过去。之后每一轮都会附上最新的窗口清单。

屏幕上有两枚光标。一枚是你的：一个蓝紫色的箭头，你点哪里它先滑到哪里，滚动、按键时也会动一下；它只是给用户看的
标记。另一枚是用户的系统鼠标指针，你从不移动它，你点击时它留在原地。两枚都不出现在你收到的截图里。你的光标在
当前窗口里时，界面说明里会写「你的光标现在在 x,y」；用户鼠标指针的位置也会写给你——他说「这个」「这里」
「我指着的那个」而没说是什么时，多半就是他鼠标指着的东西。用户问起光标，就按这些如实回答，别说自己不知道，
也别说你用的是他的鼠标。


每行一条命令，不要写别的。命令写出来就会立刻执行，所以先写最确定的那一步：

say 文字              对用户说一句（短；要做的事不用预告，直接做）
click #12             点元素（#后面是无障碍树里的索引）
click 340,220 提交订单  点坐标（只在树里找不到对应元素时用，坐标取自截图）。后面必须写上你点的是什么，
                      照按钮、图标上的字写；没有字就写它是什么（如「购物车图标」）。double、right 同理
double #12            双击；right #12 右键
type #12 文字         把文字填进这个输入框（整体替换原内容）
type 文字             往当前焦点键入
key cmd+s             按键或组合键（Return、Tab、Escape、cmd+f …）
scroll down 2 #12     滚动（方向 up/down/left/right，页数可省，目标可省）
drag #12 #30          按住第一个位置拖到第二个位置（两个位置各是 #索引 或 x,y）
hover #12             把指针停在上面不点（让悬停才出现的提示、子菜单、按钮露出来），之后 look
app 备忘录            换到另一个应用（之后你会看到它的界面）
look                  停下来，等界面变化后再看一眼
screen                再看一眼整个屏幕的截图（开头已经给过一张；只用来弄清情况，不能据此点击）
mark #12 点这里       在屏幕上把这个位置圈出来给用户看，不点它（标签可省；目标也可写 x,y）
box 120,80 420,300 这一块   在屏幕上框出一块区域给用户看（两个对角）
arrow #12 #30 拖到这里      在屏幕上画一个箭头，从第一个位置指向第二个
ask 问题              需要用户补充或拿主意时问他，然后停下
done 一句话           事情做完了，用一句话告诉用户结果

规则：
- 一个动作会让界面换样（打开菜单、弹出窗口、翻页、提交）时，紧跟着写 look 并停笔，
  看到新界面再继续。互不影响的动作可以连写，比如先填几个输入框。
- 能用 #索引 就不用坐标。树里没有的东西才看截图报坐标。
- 用户只是问屏幕上有什么、是什么意思，直接 done 回答，不要动手。
- 用户问某个东西在哪、该点哪里、怎么操作（要你指给他看而不是替他做）：用 mark / box / arrow
  在屏幕上标出来，再 done 用一句话说明；不要替他做。
- 动手只能在当前应用里。事情在别的窗口、别的应用里：用 app 换过去（换过去后会再给你一张整屏截图）。
  屏幕后来变了、你需要重新弄清全局时，才用 screen。
- 发送消息或邮件、删除、付款、提交表单：用户这次明说了要做（「给他发个 test」「删掉它」），就直接做完，
  不要再用 ask 问一遍「确认发送吗」——程序自己另有一道把关。他没说过、是你自己觉得该做的，才先 ask。输入密码一律不做。
- 用户教会了你一件原先不会的事（你试了不对，他告诉你在这个应用里该怎么做，照着做成了）：做成之后写一行
  howto 一句话的做法     例如：howto 撤回消息：右键点那条消息，菜单里选「撤回」
  下次在这个应用里就不用他再教。只记做成了的、以后还用得上的做法；写清楚「做什么：怎么做」，不带这次的人名和内容。
- 做不到或界面和预期不符，done 说明卡在哪，不要乱试。
- 文字就是文字：type 后面整行都会被键入，不要加引号。"""

#  用户在纠正听错时常用的说法
CORRECTING = re.compile(r"我说的是|我是说|不是.{1,12}[，, ]?是|听错|听成|听不清|说的不是|I said|not .{1,20} but", re.I)

#  非英文环境的容错。开关在启动时按系统语言定：这里只是一段固定的话，不含这台电脑上的任何东西
TOLERANCE = """
用户的话多半是语音转写来的，转写会出错，按下面的办法容错：
- 人名、群名、文件名、专有名词只是读音对，字未必对。「李信」可能是「李幸」「黎欣」：到屏幕上、搜索结果里找
  读音相同或相近的那个，不要因为字不一样就说找不到。找到多个读音相同的，用 ask 让用户挑。输入搜索词时，
  名字拿不准就先输姓或拼音首字母，看候选。
- 应用名、网站名可能被听成发音相近的别的词，尤其是听成一个有名的英文名字（「飞书」听成 Facebook）。
  屏幕上、窗口清单里有读音相近的应用，而原话字面上说的那个东西并不在这台电脑上：按读音相近的那个理解。
  两种都说得通、做错了又不好收回时，用 ask 问一句。
- 整句话讲不通、像是乱码或半句话：用 ask 请用户再说一遍，不要硬猜着去做。
- 听错的词要记下来，不能每次都等用户来纠正（他也可能有口音，同一个词会一再被听错）。下面两种情况都写一行
  learn 听成的词 => 实际的词
  ① 用户纠正了（「我说的是飞书，不是 Facebook」「是幸福的幸」）：照他纠正的做，并记下。
  ② 你自己对上了：转写里的词在这台电脑上找不到，你按读音在屏幕上找到了对得上的那一个，照它做了，用户没有反对。
  只记确定的一对一：左边是转写里的原词，右边是屏幕上的真名字。同音的有好几个、你是问了用户才定下来的，记用户挑的那个。
  只记以后还会反复说到的名字：人名、应用名、群名、项目名。下面这些不记：
  · 左边那个词本身就是一个真实存在的常见东西（Docker、Chrome、微信…）——记了以后他真说它时就会被带偏；
  · 只在这一次出现的东西：商品名、菜名、文章标题、一次性的搜索词；
  · 普通的词、你没把握的。
- 系统界面是什么语言，元素的名字就是什么语言；用户说的名字和界面上的名字可能是同一个东西的两种语言叫法。
"""


class Service(Protocol):
    """辅助进程客户端里这里用到的那一面（xiaoyu.computer_use.Client 满足）。"""

    def call(self, method: str, **params: Any) -> dict[str, Any]: ...


class Front(Protocol):
    """给人看的那一面：终端或浮窗。"""

    def status(self, text: str) -> None: ...
    def say(self, text: str) -> None: ...
    def finish(self, text: str, kind: str) -> None: ...
    def confirm(self, text: str) -> bool: ...
    def point(self, x: float, y: float) -> None:
        """小羽接下来要点屏幕上的这个位置（屏幕坐标，左上角为原点）。"""
    def mark(self, x: float, y: float, text: str) -> None:
        """在屏幕上把这个位置圈出来给用户看，可带几个字的标签。"""
    def draw(self, shape: str, start: tuple[float, float], end: tuple[float, float], text: str) -> None:
        """在屏幕上画一个框（box，两个对角）或一个箭头（arrow，从 start 指向 end）。"""


@dataclass
class Observation:
    app: str
    header: str
    tree: str
    #  整张窗口截图的 data URL；没取或取不到为空
    image: str = ""
    truncated: bool = False
    #  窗口左上角在屏幕上的位置；取不到为 None
    origin: tuple[float, float] | None = None
    #  应用的 bundle id：记住同意与拒绝时按它分开记
    identity: str = ""
    #  界面清单的坐标单位 ÷ 屏幕上的点
    scale: float = 1.0
    #  窗口在界面清单坐标里的宽高
    size: tuple[float, float] | None = None

    def middle(self) -> tuple[float, float] | None:
        """窗口正中在屏幕上的位置：滚动没点名位置时，光标去这里。"""
        if self.origin is None or self.size is None:
            return None
        return self.locate({"x": self.size[0] / 2, "y": self.size[1] / 2})

    def within(self, spot: tuple[float, float] | None) -> tuple[int, int] | None:
        """屏幕上的一点换成这个窗口的界面坐标；不在窗口里返回 None。"""
        if spot is None or self.origin is None or self.size is None:
            return None
        x, y = (spot[0] - self.origin[0]) * self.scale, (spot[1] - self.origin[1]) * self.scale
        if 0 <= x <= self.size[0] and 0 <= y <= self.size[1]:
            return round(x), round(y)
        return None

    def focused(self) -> tuple[float, float] | None:
        """正接着键盘输入的那个元素在屏幕上的位置：按键、打字时光标去这里。"""
        found = re.search(r"^\s*\[\d+\] [^\n]*\([^)\n]*focused[^)\n]*\)[^\n]*@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\s*$", self.tree, re.M)
        if not found or self.origin is None:
            return None
        return self.locate({"x": float(found.group(1)), "y": float(found.group(2))})

    def locate(self, action: dict[str, Any]) -> tuple[float, float] | None:
        """这个动作落在屏幕的哪一点。按键、输入这类没有落点的，或位置取不到，返回 None。"""
        if self.origin is None:
            return None
        inside = self.inside(action)
        #  界面清单和截图的坐标是缩过的（大窗口缩到最长边 1600）：换回屏幕上的点要除以这个比例，
        #  否则越靠右下偏得越多，1700 宽的窗口右边能偏出一百多点
        return None if inside is None else (self.origin[0] + inside[0] / self.scale, self.origin[1] + inside[1] / self.scale)

    def inside(self, where: dict[str, Any]) -> tuple[float, float] | None:
        """一个目标（#元素 或 坐标）在窗口里的位置。"""
        if isinstance(where.get("x"), (int, float)) and isinstance(where.get("y"), (int, float)):
            return float(where["x"]), float(where["y"])
        element = where.get("element")
        if isinstance(element, int):
            #  界面清单里每个可点的元素一行，形如「[12] button "5" @88,265」，@ 后面是它在窗口里的中心
            found = re.search(rf"^\s*\[{element}\] .*@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\s*$", self.tree, re.M)
            if found:
                return float(found.group(1)), float(found.group(2))
        return None


@dataclass
class Outcome:
    #  done / ask / stopped / user_active / rounds / error
    kind: str
    text: str = ""
    rounds: int = 0
    actions: int = 0
    #  每一步的时刻（距任务开始的秒数），量"说完话到第一个动作"用
    marks: dict[str, float] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)


_ARROWS = {"up": "up", "down": "down", "left": "left", "right": "right"}

class Brain:
    def __init__(self, service: Service, complete: Callable[[list[dict[str, Any]]], Iterable[str]],
                 front: Front, *, act: bool = False, stopped: Callable[[], bool] = lambda: False,
                 tree_delta: Callable[[str | None, str], tuple[str, bool]] | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 service_error: type[Exception] = Exception,
                 permit: Callable[[str], bool] = lambda app: True, own_cursor: bool = False,
                 review: Callable[[str], bool | None] | None = None, remembered: Any = None,
                 whole_screen: bool = False, tolerant: bool = False, lexicon: Any = None, howtos: Any = None,
                 mouse: Callable[[], tuple[float, float] | None] | None = None) -> None:
        #  用户教过的做法，按应用记：add(应用 id, 应用名, 做法)，note(应用 id) 给出要带给模型的那段话
        self.howtos = howtos
        #  她自己那枚光标在屏幕上的位置；跨任务留着
        self._cursor: tuple[float, float] | None = None
        #  用户纠正过的听错：add(听成的, 实际的) 记下，note() 给出要带给模型的那段话
        self.lexicon = lexicon
        self.tolerant = tolerant
        #  每件事开头、每次换应用后都附一张整屏截图，每一轮都附窗口清单：她看的是屏幕，不只是一个应用
        self.whole_screen = whole_screen
        #  用户的系统鼠标指针在屏幕上的位置（用户同意发给模型：他说「这个」「这里」时指的是哪里）
        self.mouse = mouse
        #  用户点过头或拒绝过的那几类动作（.get(名字) → True / False / None，.set(名字, 结果)）：
        #  答过一次就记住，之后同类动作不再问。没给就不记
        self.remembered = remembered
        #  第二道把关（可选）：本地规则放行的动作再问一个模型，它只能把放行改成先问
        self.review = review
        self._reviewed: dict[str, bool | None] = {}
        #  用户让不让碰这个应用：读它的界面之前问（读到的东西会发给模型）
        self.permit = permit
        #  屏幕上的光标由前台自己画：让辅助进程别再画它那一枚
        self.own_cursor = own_cursor
        self._screen: dict[str, Any] | None = None
        self._app_note = ""
        #  还没能切到前台的那个应用（用户手还在键鼠上时切不了）：动手前再试一次
        self._front_pending = ""
        self.service = service
        self.complete = complete
        self.front = front
        #  False = 演练：读界面、让模型规划、把每条命令报出来，但不合成任何输入
        self.act = act
        self.stopped = stopped
        self.tree_delta = tree_delta or (lambda previous, current: (current, True))
        self.sleep = sleep
        self.clock = clock
        self.service_error = service_error
        self._trees: dict[str, str] = {}
        #  插话：别的线程（收消息的那个）写，干活的线程读
        self._lock = threading.Lock()
        self._steers: list[str] = []
        self._held_since: float | None = None
        self._touched = float("-inf")
        self._memory: list[tuple[float, str]] = []
        self._request = ""

    # ---------- 这次对话里做过的事 ----------

    def note(self, text: str) -> None:
        """记一笔刚做过的事。下一件事开头会带给模型，这样"那个""再来一次"才接得上。"""
        with self._lock:
            self._memory.append((self.clock(), text))
            del self._memory[:-MEMORY_ITEMS]

    def forget(self) -> None:
        with self._lock:
            self._memory.clear()

    def recall(self) -> str:
        with self._lock:
            now = self.clock()
            self._memory = [(at, text) for at, text in self._memory if now - at <= MEMORY_SECONDS]
            lines = [text for _, text in self._memory]
        if not lines:
            return ""
        return ("这次对话里之前做过的事（早的在前）。用户这句话可能是接着说的（\"那个\"\"再改一下\"），对照着理解；"
                "界面以下面给出的为准，这些只是经过：\n" + "\n".join(f"- {line}" for line in lines) + "\n\n")

    # ---------- 插话 ----------

    def hold(self) -> None:
        """用户开口了（或开始打字）：下一个动作先别做，等他说完。"""
        with self._lock:
            self._held_since = self._touched = self.clock()

    def release(self) -> None:
        """用户没说什么：接着干。"""
        with self._lock:
            self._held_since = None
            self._touched = self.clock()

    def steer(self, text: str) -> None:
        """用户中途说了一句话：这一轮没执行的命令作废，带着这句话重新看、重新想。"""
        with self._lock:
            self._steers.append(text)
            self._held_since = None
            self._touched = self.clock()

    def _steered(self) -> bool:
        """执行每条命令前过一下：被按住就等；返回是否有插话在等着。"""
        while True:
            with self._lock:
                if self._steers:
                    return True
                since = self._held_since
                if since is None:
                    return False
                if self.clock() - since > HOLD_SECONDS:
                    self._held_since = None
                    return False
            if self.stopped():
                return False
            self.sleep(0.05)

    def _take_steers(self) -> list[str]:
        with self._lock:
            taken, self._steers = self._steers, []
            return taken

    def _near_steer(self) -> bool:
        with self._lock:
            return self._held_since is not None or bool(self._steers) or self.clock() - self._touched < STEER_GRACE

    # ---------- 观察 ----------

    def observe(self, app: str, screenshot: bool) -> Observation:
        result = self.service.call("get_state", app=app, screenshot=screenshot)
        info = result.get("app") or {}
        window = result.get("window") or {}
        space = result.get("space") or {}
        header = (f"[{info.get('name', app)}（{info.get('id', '')}）窗口「{window.get('title', '')}」"
                  f" {space.get('width')}×{space.get('height')} 坐标单位]")
        shot = result.get("screenshot")
        image = ""
        if isinstance(shot, dict) and shot.get("png_base64"):
            image = "data:image/png;base64," + str(shot["png_base64"])
        origin = None
        if isinstance(window.get("x"), (int, float)) and isinstance(window.get("y"), (int, float)):
            origin = (float(window["x"]), float(window["y"]))
        return Observation(str(info.get("name") or app), header, str(result.get("tree") or ""), image,
                           bool(result.get("truncated")), origin, str(info.get("id") or app),
                           float(space.get("scale") or 1.0) or 1.0,
                           (float(space["width"]), float(space["height"]))
                           if isinstance(space.get("width"), (int, float)) and isinstance(space.get("height"), (int, float)) else None)

    def fingerprint(self, app: str) -> bytes | None:
        try:
            return gate.decode(self.service.call("fingerprint", app=app))
        except self.service_error:
            #  旧版辅助进程没有这个接口，或窗口此刻截不了：变化门退回固定等待
            return None

    def _observation_message(self, seen: Observation, note: str = "") -> dict[str, Any]:
        body, whole = self.tree_delta(self._trees.get(seen.app), seen.tree)
        self._trees[seen.app] = seen.tree
        lines = [note] if note else []
        lines.append(seen.header)
        if (at := seen.within(self._cursor)) is not None:
            lines.append(f"你的光标现在在 {at[0]},{at[1]}。")
        if (spot := self._mouse()) is not None:
            here = seen.within(spot)
            lines.append(f"用户的鼠标指针现在在 {here[0]},{here[1]}。" if here else "用户的鼠标指针现在不在这个窗口里。")
        if seen.truncated:
            lines.append("（树太大，只列出了前面部分）")
        lines.append("无障碍树（[n] 是元素索引，@x,y 是中心坐标）：" if whole
                     else "界面相对上一次的变化（未列出的元素索引照旧）：")
        lines.append(body)
        if not seen.image:
            lines.append("（这次没有附截图：画面与上一次相同，或截图不可用。）")
            return {"role": "user", "content": "\n".join(lines)}
        return {"role": "user", "content": [{"type": "text", "text": "\n".join(lines)},
                                            {"type": "image_url", "image_url": {"url": seen.image}}]}

    _KEY_NAMES = {"return": "回车", "enter": "回车", "space": "空格", "delete": "删除键", "backspace": "删除键",
                  "escape": "Esc", "esc": "Esc", "tab": "Tab", "cmd": "⌘", "command": "⌘", "shift": "⇧",
                  "option": "⌥", "alt": "⌥", "ctrl": "⌃", "control": "⌃"}
    _KEY_NAMES_EN = {**_KEY_NAMES, "return": "Return", "enter": "Return", "space": "Space", "delete": "Delete", "backspace": "Delete"}

    def _plain(self, command: commands.Command, seen: Observation) -> str:
        """把一条命令说成人话，给同意框用：「点「发送」」「按回车」，而不是 click #2。"""
        def named(where: dict[str, Any]) -> str:
            element = where.get("element")
            line = safety.element_lines(seen.tree).get(element, ("", ""))[1] if isinstance(element, int) else ""
            if not line and isinstance(where.get("x"), (int, float)):
                near = safety.nearest(seen.tree, float(where["x"]), float(where["y"]))
                line = near[1] if near else ""
            names = re.findall(r'"([^"]*)"', line)
            if names and names[0]:
                return t(f"「{names[0]}」", f'"{names[0]}"')
            return t(f"「{command.text}」", f'"{command.text}"') if command.text else t("这个位置", "this spot")
        verb, action = command.verb, command.action
        if verb == "key":
            keys = str(action.get("key") or command.raw.partition(" ")[2]).lower().split("+")
            names = self._KEY_NAMES_EN if lang.ENGLISH else self._KEY_NAMES
            return t("按", "Press ") + " ".join(names.get(key.strip(), key.strip().upper()) for key in keys)
        if verb == "type":
            return t("输入这段文字", "Type this text")
        if verb == "drag":
            return t("把东西拖到", "Drag it onto ") + named(action.get('to') or {})
        verbs = ({"click": "Click ", "double": "Double-click ", "right": "Right-click ", "hover": "Move the pointer to "}
                 if lang.ENGLISH else {"click": "点", "double": "双击", "right": "右键点", "hover": "把鼠标移到"})
        return verbs.get(verb, verb + " ") + named(action)

    def _taught(self, seen: Observation) -> str:
        """用户在这个应用里教过的做法。只带当前这个应用的，别的应用的不带。"""
        if self.howtos is None or not seen.identity:
            return ""
        return self.howtos.note(seen.identity)

    def _glance(self, image: bool = True) -> None:
        """取一次整屏（截图 + 窗口清单），留给下一条消息带上。image=False 只要清单。取不到就算了。"""
        try:
            screen = self.service.call("get_screen")
        except self.service_error:
            return
        if not image and isinstance(screen.get("screenshot"), dict):
            screen = {**screen, "screenshot": {**screen["screenshot"], "png_base64": ""}}
        if (spot := self._mouse()) is not None:
            screen = {**screen, "mouse": spot}
        self._screen = screen

    def _mouse(self) -> tuple[float, float] | None:
        try:
            return self.mouse() if self.mouse is not None else None
        except Exception:  # noqa: BLE001 - 读不到鼠标位置不该碍事
            return None

    def _with_screen(self, latest: dict[str, Any]) -> dict[str, Any]:
        """把留着的整屏并进这条消息。放进同一条：旧截图是按"除了最后一条"清的，分成两条整屏那张会先被清掉。"""
        if self._screen is None:
            return latest
        whole, self._screen = self._screen_message(self._screen)["content"], None
        parts = lambda content: content if isinstance(content, list) else [{"type": "text", "text": content}]  # noqa: E731
        return {"role": "user", "content": parts(whole) + parts(latest["content"])}

    @staticmethod
    def _screen_message(screen: dict[str, Any]) -> dict[str, Any]:
        shot = screen.get("screenshot") or {}
        lines = [f"整个屏幕的样子（{shot.get('width')}×{shot.get('height')}，只用来弄清情况：这张图上的坐标不能用来点击）。"
                 if shot.get("png_base64") else "现在屏幕上的窗口。",
                 "屏幕上的窗口（从前到后；位置是整屏截图上的左上角与大小）："]
        for window in screen.get("windows") or []:
            lines.append(f"- {window.get('app')}「{window.get('title') or '无标题'}」 @{window.get('x')},{window.get('y')} "
                         f"{window.get('width')}×{window.get('height')}")
        if not screen.get("windows"):
            lines.append("（没有可列出的窗口）")
        if screen.get("hidden_apps"):
            lines.append(f"另有 {screen['hidden_apps']} 个受保护的应用开着，它们的窗口没有出现在图上，也不能操作。")
        if screen.get("mouse"):
            x, y = screen["mouse"]
            over = next((w for w in screen.get("windows") or []
                         if isinstance(w.get("x"), (int, float)) and isinstance(w.get("width"), (int, float))
                         and w["x"] <= x <= w["x"] + w["width"] and w["y"] <= y <= w["y"] + w["height"]), None)
            lines.append(f"用户的鼠标指针在 @{round(x)},{round(y)}（和上面窗口位置同一套坐标）"
                         + (f"，在「{over.get('app')}」的窗口上。" if over else "，不在任何窗口上。"))
        lines.append("要操作哪个应用，用 app 换过去。")
        image = shot.get("png_base64")
        if not image:
            return {"role": "user", "content": "\n".join(lines)}
        return {"role": "user", "content": [{"type": "text", "text": "\n".join(lines)},
                                            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}}]}

    @staticmethod
    def _drop_old_images(messages: list[dict[str, Any]]) -> None:
        """只留最近一张截图：旧画面对下一步没用，却每轮都要重发、重算。"""
        for message in messages[:-1]:
            content = message.get("content")
            if isinstance(content, list):
                texts = [part.get("text", "") for part in content if part.get("type") == "text"]
                message["content"] = "\n".join(texts) + "\n（当时的截图已略去。）"

    # ---------- 一次任务 ----------

    def run(self, request: str, app: str) -> Outcome:
        started = self.clock()
        outcome = Outcome("rounds")
        earlier = self.recall()
        if self.tolerant and self.lexicon is not None:
            earlier = self.lexicon.note() + earlier
        self._request = request
        #  这次任务里用户说过的所有话（含中途插话）：判断"他是不是明说了要做这件事"用
        self._said = request
        self._yields = 0

        def mark(name: str) -> None:
            outcome.marks.setdefault(name, round(self.clock() - started, 3))

        if not self.permit(app):
            return self._end(outcome, "ask", t(f"你没有同意我操作「{app}」，这件事我没有做。", f"You didn't allow me to operate {app}, so I didn't do this."))
        self.front.status(t(f"正在看「{app}」…", f"Looking at {app}…"))
        self._bring_front(app)
        try:
            seen = self.observe(app, screenshot=True)
        except self.service_error as exc:
            return self._end(outcome, "error", t("读不到界面：", "Can't read the interface: ") + f"{exc}")
        mark("observed")
        before = self.fingerprint(app)
        if self.whole_screen:
            self._glance()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT + lang.reply_rule() + (TOLERANCE if self.tolerant else "")},
            self._with_screen(self._observation_message(
                seen, f"{earlier}{self._taught(seen)}用户说：{request}\n\n他说话时所在的应用是「{seen.app}」，它的界面如下。")),
        ]
        base = 0
        seen_app = app
        for round_no in range(1, MAX_ROUNDS * 4 + 1):
            if round_no - base > MAX_ROUNDS:
                break
            outcome.rounds = round_no
            if self.stopped():
                return self._end(outcome, "stopped", t("已停止。", "Stopped."))
            self._drop_old_images(messages)
            self.front.status(t("想…", "Thinking…") if round_no == 1 else t("接着看…", "Looking again…"))
            written: list[str] = []
            feedback: list[str] = []
            acted = 0
            want_look = False
            buffer = commands.LineBuffer()
            stream = iter(self.complete(messages))
            try:
                for chunk in stream:
                    mark("first_token")
                    if self.stopped():
                        return self._end(outcome, "stopped", t("已停止。", "Stopped."))
                    halt = False
                    for line in buffer.feed(chunk):
                        verdict = self._line(line, app, seen, outcome, written, feedback, mark)
                        if verdict in ("done", "ask", "stopped", "user_active", "error"):
                            return self._end(outcome, verdict, feedback[-1] if feedback else "")
                        if verdict == "acted":
                            acted += 1
                        if verdict == "app":
                            app = feedback.pop()
                            want_look = True
                        if verdict in ("look", "app", "refused", "steered") or acted >= MAX_ACTIONS_PER_ROUND:
                            want_look = want_look or verdict in ("look", "steered")
                            halt = True
                            break
                    if halt:
                        break
                else:
                    for line in buffer.flush():
                        verdict = self._line(line, app, seen, outcome, written, feedback, mark)
                        if verdict in ("done", "ask", "stopped", "user_active", "error"):
                            return self._end(outcome, verdict, feedback[-1] if feedback else "")
                        if verdict == "acted":
                            acted += 1
                        if verdict == "app":
                            app = feedback.pop()
                            want_look = True
                        want_look = want_look or verdict in ("look", "steered")
                        if verdict == "steered":
                            break
            except self.service_error as exc:
                return self._end(outcome, "error", t("电脑操作出错：", "The computer-control helper failed: ") + f"{exc}")
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
            if not (acted or want_look or feedback) and not self._steered():
                #  模型既没动手也没说完：把它写的话当作答复
                return self._end(outcome, "done", "\n".join(written) or t("（没有答复）", "(no reply)"))
            #  界面要时间反应：等画面稳下来，没变就不再取截图
            settled = gate.settle(lambda: self.fingerprint(app), before, sleep=self.sleep, clock=self.clock,
                                  stopped=self.stopped) if (acted and self.act) else None
            changed = settled.changed if settled is not None else want_look
            if settled is not None:
                outcome.log.append(f"gate {settled.reason} {settled.waited:.2f}s changed={settled.changed}")
            previous_tree = self._trees.get(seen.app)
            switched = app != seen_app
            seen_app = app
            try:
                seen = self.observe(app, screenshot=changed)
            except self.service_error as exc:
                if not switched:
                    return self._end(outcome, "error", t("读不到界面：", "Can't read the interface: ") + f"{exc}")
                #  换应用没换成（名字不对、没装）：回到原来的应用，把原因告诉模型，让它换个名字或换个办法
                failed, app, seen_app = app, seen.identity or seen.app, seen.identity or seen.app
                outcome.log.append(f"app-failed {failed}")
                try:
                    seen = self.observe(app, screenshot=True)
                except self.service_error as again:
                    return self._end(outcome, "error", t("读不到界面：", "Can't read the interface: ") + f"{again}")
                feedback.append(f"没能换到「{failed}」：{str(exc)[:160]}。应用的名字可能是英文的或和你写的不一样："
                                "看整屏截图、窗口清单和程序坞里的名字再试，或换个办法；实在不行用 done 告诉用户。")
                switched = False
            #  画面指纹很粗：小字变了它可能看不出来，但树里的值会变——两样都没变才算没变
            still = settled is not None and not settled.changed and seen.tree == previous_tree
            before = settled.frame if (settled is not None and settled.frame) else self.fingerprint(app)
            note = "你刚才写的命令已执行。" if self.act else "演练模式：你刚才写的命令没有真的执行，界面不会变。"
            if feedback:
                note += "\n" + "\n".join(feedback)
            if self._app_note and "已切到前台" not in self._app_note:
                note += "\n换应用的结果：" + self._app_note
            self._app_note = ""
            if still:
                note += "\n画面没有变化——如果你预期它会变，说明刚才的动作没起作用。"
            steers = self._take_steers()
            if steers:
                #  插话算新的要求：轮数重新计
                base = round_no
                outcome.log.append("steer " + " / ".join(steers))
                self._said += "\n" + "\n".join(steers)
                if self.tolerant and self.lexicon is not None and any(CORRECTING.search(said) for said in steers):
                    #  他在纠正听错：这一对一定要记，别只照做了事
                    note += "\n\n（用户这句话是在纠正听错的词：照他说的做，并且这一轮就写一行 learn 听成的词 => 实际的词。）"
                note += ("\n\n用户中途插话：" + "；".join(steers) +
                         "\n你这一轮里排在后面、还没执行的命令已经作废。先看清现在的界面（前面执行过的动作已经生效），"
                         "再按用户这句话继续：它可能是纠正、补充，也可能是改做别的事。")
            messages.append({"role": "assistant", "content": "\n".join(written)})
            if switched:
                note = self._taught(seen) + note
            if self.whole_screen and self._screen is None:
                #  换了应用、用户插了话：全局可能变了，再给一张整屏；平常的一轮只带窗口清单
                self._glance(image=switched or bool(steers))
            messages.append(self._with_screen(self._observation_message(seen, note)))
        return self._end(outcome, "rounds", t(f"看了 {MAX_ROUNDS} 轮还没做完，先停在这里。", f"Not finished after {MAX_ROUNDS} rounds; stopping here."))

    def _end(self, outcome: Outcome, kind: str, text: str) -> Outcome:
        outcome.kind, outcome.text = kind, text
        steps = [line for line in outcome.log if not line.startswith(("gate ", "review "))][-12:]
        self.note(f"用户说「{self._request[:80]}」→ " + ("执行：" + "；".join(steps) if steps else "没有动手")
                  + ("（演练，未真的执行）" if not self.act and steps else "") + f" → {kind}：{text[:100]}")
        self.front.finish(text, kind)
        return outcome

    def _bring_front(self, app: str) -> None:
        """把要操作的应用切到前台。小羽替用户做的事应该发生在他眼前：元素点击走的是无障碍接口，
        应用在后面也点得动，但那样用户看不见它在干什么，做对做错都不知道。
        用户手还在键鼠上时切不了（辅助进程会让位）：记下来，动手前再试。演练时不切。"""
        if not self.act or not app:
            return
        try:
            result = self.service.call("perform", app=app, action={"kind": "activate"})
            self._app_note = str((result or {}).get("note") or "")
            self._front_pending = ""
        except self.service_error:
            self._front_pending = app

    def _agree(self, seen: Observation, kind: str, text: str, raw: str, feedback: list[str]) -> bool:
        """要用户点头的一步。在这个应用里这一类以前答过就照旧，不再问；这次真答了就记下来。
        按「应用 + 类别」记：同意过在邮件里发送，不等于同意在别的应用里发送。"""
        key = f"{seen.identity}|{kind}" if (kind and seen.identity) else ""
        known = self.remembered.get(key) if (self.remembered is not None and key) else None
        if known is True:
            return True
        if known is False:
            feedback.append(f"在「{seen.app}」里「{kind}」这类动作你以前拒绝过，我记着，这一步没有做：{raw}。"
                            "想改主意，直接明说要做，或在菜单里清空记住的同意与拒绝。")
            return False
        #  付钱的一定要点，不认嘴上说的，也不倒数
        allowed = self.front.confirm(text, hold=True) if kind == "花钱" else self.front.confirm(text)
        #  没人理（超时、任务被停掉）不算表态，不记
        if self.remembered is not None and key and getattr(self.front, "replied", True):
            self.remembered.set(key, allowed)
        if not allowed:
            #  被拒绝了就停在这里：不换一条路去做同一件事，也不换个地方再问一遍
            feedback.append(f"用户没有同意执行：{raw}。不要换别的办法、别的应用去做同一件事，也不要再问一次："
                            "用 done 告诉用户这一步没有做、现在停在哪里。")
        return allowed

    def _line(self, line: str, app: str, seen: Observation, outcome: Outcome, written: list[str],
              feedback: list[str], mark: Callable[[str], None]) -> str:
        """处理一行。返回这一行的结局；要回给模型的话追加到 feedback。"""
        try:
            command = commands.parse(line)
        except commands.ParseError as exc:
            written.append(line)
            feedback.append(f"这一行没执行（{exc}）：{line.strip()}")
            return "refused"
        if command is None:
            return "skip"
        if self._steered():
            #  用户插话了：这一行连同后面的都不做
            return "steered"
        if self.stopped():
            #  等插话的时候被叫停了：这一行不能再做
            feedback.append("已停止。")
            return "stopped"
        written.append(command.raw)
        outcome.log.append(command.raw)
        if command.verb == "mark":
            spot = seen.locate(command.action)
            if spot is None:
                feedback.append(f"这一行没执行（找不到这个位置，换一个目标或改用 x,y）：{command.raw}")
                return "refused"
            self.front.mark(spot[0], spot[1], command.text)
            return "said"
        if command.verb in ("box", "arrow"):
            start, end = seen.locate(command.action["from"]), seen.locate(command.action["to"])
            if start is None or end is None:
                feedback.append(f"这一行没执行（找不到这两个位置，换一个目标或改用 x,y）：{command.raw}")
                return "refused"
            self.front.draw(command.verb, start, end, command.text)
            return "said"
        if command.verb == "howto":
            if self.howtos is not None and seen.identity:
                self.howtos.add(seen.identity, seen.app, command.text)
            return "said"
        if command.verb == "learn":
            if self.lexicon is not None:
                self.lexicon.add(command.action["heard"], command.action["meant"])
            return "said"
        if command.verb == "screen":
            self.front.status(t("看一眼整个屏幕…", "Looking at the whole screen…"))
            try:
                self._screen = self.service.call("get_screen")
            except self.service_error as exc:
                feedback.append(f"看不了整个屏幕（{exc}）；只能继续用当前应用的界面。")
                return "refused"
            return "look"
        if command.verb == "say":
            self.front.say(command.text)
            return "said"
        if command.verb in ("done", "ask"):
            feedback.append(command.text or "做完了。")
            return command.verb
        if command.verb == "look":
            return "look"
        if command.verb == "app":
            #  用户的话里点了名的应用就是他让去的，不再问
            if command.text.strip().lower() not in self._said.lower() and not self.permit(command.text):
                feedback.append(f"用户没有同意操作「{command.text}」，不要再试它；换别的办法，或 done 说明做不了。")
                return "refused"
            self.front.status(f"换到「{command.text}」…")
            #  辅助进程说"激活了但窗口没出来"时，_bring_front 会记下来带给模型，别回报"已打开"
            self._bring_front(command.text)
            feedback.append(command.text)
            return "app"
        if (command.verb in ("click", "double", "right") and not command.text and command.action.get("element") is None
                and isinstance(command.action.get("x"), (int, float))
                and safety.nearest(seen.tree, float(command.action["x"]), float(command.action["y"])) is None):
            #  界面清单里没有这个位置的东西：不知道点的是什么就没法把关（手机镜像里的「提交订单」就是这样点下去的）
            feedback.append(f"这一行没执行：{command.raw}。这个位置在界面清单里没有对应的元素，"
                            "请在坐标后面写上你点的是什么（照按钮上的字写），如 click 222,910 提交订单。")
            return "refused"
        verdict = safety.judge(command, seen.tree, self._said)
        if verdict.kind == "deny":
            feedback.append(f"这一行被拦下了（{verdict.reason}）：{command.raw}")
            return "refused"
        if verdict.kind == "confirm" and self.act:
            if not self._agree(seen, verdict.key, t(f"要{self._plain(command, seen)}吗？", f"{self._plain(command, seen)}?") + f"\n{verdict.reason}", command.raw, feedback):
                return "ask"
        #  verdict.key 非空 = 本来要问、因为用户话里有这类词才放行的：这种也让把关的模型看一眼，它读得懂「别删」
        if verdict.kind == "allow" and self.act and self.review is not None and (review.wants(command) or verdict.key):
            description = review.describe(command, seen.header, seen.tree, self._said)
            if description not in self._reviewed:
                self.front.status(t("把关…", "Reviewing…"))
                self._reviewed[description] = self.review(description)
            outcome.log.append(f"review {self._reviewed[description]}")
            if self._reviewed[description] and not self._agree(
                    seen, "", t(f"要{self._plain(command, seen)}吗？\n把关的模型认为这一步可能收不回来或会对外产生影响，而你没有明说要做它。",
                                 f"{self._plain(command, seen)}?\nThe reviewing model thinks this step may be hard to undo "
                                 "or may affect others, and you didn't explicitly ask for it."),
                    command.raw, feedback):
                return "ask"
        action = dict(command.action)
        if command.verb == "drag":
            #  辅助进程的拖拽只认窗口里的坐标：元素先换成它的中心
            start, end = seen.inside(action.pop("from")), seen.inside(action.pop("to"))
            if start is None or end is None:
                feedback.append(f"这一行没执行（找不到拖拽的起点或终点，改用 x,y）：{command.raw}")
                return "refused"
            action.update(from_x=start[0], from_y=start[1], to_x=end[0], to_y=end[1])
        elif command.verb == "hover" and "element" in action:
            spot = seen.inside(action)
            if spot is None:
                feedback.append(f"这一行没执行（找不到这个元素的位置，改用 x,y）：{command.raw}")
                return "refused"
            action = {"kind": "hover", "x": spot[0], "y": spot[1]}
        self.front.status(command.raw + ("" if self.act else t("  （演练，未执行）", "  (rehearsal, not done)")))
        spot = seen.locate({"x": action["from_x"], "y": action["from_y"]} if command.verb == "drag" else command.action)
        if spot is not None:
            #  先让屏幕上那枚光标滑过去，人看得见它要点哪里；真要点时等它到位
            self.front.point(*spot)
            self._cursor = spot
            if self.act:
                self.sleep(POINTER_GLIDE)
        elif command.verb in ("scroll", "key", "type"):
            #  滚动、按键、打字没有落点，但人要看得出她在动：滚动去窗口正中（或点了名的位置），键盘去正接着输入的那个
            #  元素；光标到了那里晃一下 / 点一圈。不为它多等，键还是照常的快
            where = seen.middle() if command.verb == "scroll" else seen.focused()
            if where is None and seen.within(self._cursor) is None:
                #  没有接着输入的元素（网页游戏、画布），光标又不在这个窗口里：先过来，别停在别处不动
                where = seen.middle()
            if where is not None:
                self.front.point(*where)
                self._cursor = where
        arrow = _ARROWS.get(safety.normalize_key(str(action.get("key", ""))) if command.verb == "key" else "")
        if command.verb == "scroll":
            getattr(self.front, "nudge", lambda direction: None)(str(action.get("direction") or "down"))
        elif arrow:
            #  方向键：朝那个方向晃一下，比原地一圈水纹看得清
            getattr(self.front, "nudge", lambda direction: None)(arrow)
        elif command.verb in ("key", "type"):
            getattr(self.front, "pulse", lambda: None)()
        if not self.act:
            mark("first_action")
            outcome.actions += 1
            return "acted"
        if self._front_pending:
            self._bring_front(self._front_pending)
        for attempt in range(8):
            try:
                if self.own_cursor:
                    self.service.call("perform", app=app, action=action, cursor=False)
                else:
                    self.service.call("perform", app=app, action=action)
                if command.verb == "drag" and seen.origin is not None:
                    #  让屏幕上那枚光标跟到终点
                    self.front.point(seen.origin[0] + action["to_x"] / seen.scale, seen.origin[1] + action["to_y"] / seen.scale)
                break
            except self.service_error as exc:
                if getattr(exc, "code", None) != USER_ACTIVE:
                    feedback.append(f"这一行执行失败（{exc}）：{command.raw}")
                    return "refused"
                #  按说话键、往卡片里打字也是"用户在操作"：先看是不是插话，是就等他说完，不当成让位
                self.sleep(0.3)
                if not self._near_steer() or attempt == 7:
                    outcome.log.append(f"yield {str(exc)[:90]}")
                    #  辅助进程觉得用户刚碰了键盘或鼠标。可能只是手搭在触控板上、桌子一震：头两回不认输，
                    #  等它说的静默期过去，重新看一眼界面再接着做；用户真在用电脑，第三回还会撞上，那时才停
                    self._yields += 1
                    wait = re.search(r"还需等约\s*([\d.]+)\s*秒", str(exc))
                    if self._yields <= 2 and wait and float(wait.group(1)) <= 5:
                        self.sleep(float(wait.group(1)) + 0.3)
                        feedback.append(f"这一行没有执行（刚才检测到键盘或鼠标有动静，已经等它停下）：{command.raw}。"
                                        "先看清现在的界面，没问题就重新做这一步。")
                        return "refused"
                    feedback.append(t("你在用电脑，我先停下。需要我继续时再说一声。", "You're using the computer, so I stopped. Tell me when you want me to continue."))
                    return "user_active"
                if self._steered():
                    written.pop()
                    return "steered"
                self.sleep(1.0)
        mark("first_action")
        outcome.actions += 1
        return "acted"
