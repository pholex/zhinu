"""一行一条命令：规划模型的输出格式，以及把它翻成辅助进程动作的解析。

为什么不是工具调用：工具调用要等整段参数生成完才能执行；逐行文本可以"写出一行就做
一行"，第一个动作不必等模型把后面几步都想完。语法刻意小，一行就是一个完整的动作，
解析失败的行原样报回给模型，不猜。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#  会改变界面的动作：做完之后树里的元素索引可能失效
ACTING = ("click", "double", "right", "type", "key", "scroll", "drag", "hover")
#  不动界面、只和人或循环本身打交道的
CONTROL = ("say", "look", "ask", "done", "app", "mark", "box", "arrow", "screen", "learn", "howto")
VERBS = ACTING + CONTROL
SCROLL_DIRECTIONS = ("up", "down", "left", "right")

_ELEMENT = re.compile(r"^#(\d+)$")
_POINT = re.compile(r"^(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$")


class ParseError(ValueError):
    """这一行不是合法命令；文案直接回给模型。"""


@dataclass(frozen=True)
class Command:
    verb: str
    #  给辅助进程的 perform 动作；控制类命令为空
    action: dict[str, Any] = field(default_factory=dict)
    #  say / ask / done 的文字，app 的应用名，mark 的标签
    text: str = ""
    #  原始行，回报与日志用
    raw: str = ""

    @property
    def acts(self) -> bool:
        return self.verb in ACTING

    @property
    def element(self) -> int | None:
        value = self.action.get("element")
        return int(value) if isinstance(value, int) else None


def _target(token: str, action: dict[str, Any]) -> bool:
    """`#12` 或 `340,220` 填进 action；都不是返回 False。"""
    if match := _ELEMENT.match(token):
        action["element"] = int(match.group(1))
        return True
    if match := _POINT.match(token):
        action["x"], action["y"] = float(match.group(1)), float(match.group(2))
        return True
    return False


def parse(line: str) -> Command | None:
    """一行 → 命令。空行、围栏、注释返回 None；看不懂的抛 ParseError。"""
    raw = line.rstrip("\r\n")
    text = raw.strip()
    if not text or text.startswith("```") or text.startswith("//"):
        return None
    verb, _, rest = text.partition(" ")
    verb = verb.lower()
    rest = rest.strip()
    if verb not in VERBS:
        raise ParseError(f"不认识的命令「{verb}」。可用：{' '.join(VERBS)}")

    if verb in ("say", "ask", "done"):
        if verb != "done" and not rest:
            raise ParseError(f"{verb} 后面要有文字")
        return Command(verb, text=rest, raw=raw)
    if verb in ("look", "screen"):
        return Command(verb, raw=raw)
    if verb == "app":
        if not rest:
            raise ParseError("app 后面要有应用名")
        return Command(verb, text=rest, raw=raw)
    if verb == "howto":
        #  howto 做法：用户教会了在这个应用里怎么做一件事，记下来
        if len(rest) < 4:
            raise ParseError("howto 后面写一句话的做法，如：howto 撤回消息：右键点那条消息，菜单里选「撤回」")
        return Command(verb, text=rest[:120], raw=raw)
    if verb == "learn":
        #  learn 听成的 => 实际的：用户纠正了一个听错的词，记下来
        heard, arrow, meant = rest.partition("=>")
        heard, meant = heard.strip().strip("「」\"'"), meant.strip().strip("「」\"'")
        if not arrow or not heard or not meant or heard == meant or len(heard) > 24 or len(meant) > 24:
            raise ParseError("learn 写成：learn 听成的词 => 实际的词（各不超过 24 个字）")
        return Command(verb, action={"heard": heard, "meant": meant}, raw=raw)
    if verb == "mark":
        #  mark #12 [标签] ｜ mark 340,220 [标签]：只在屏幕上圈出来给用户看，不碰界面
        first, _, tail = rest.partition(" ")
        where: dict[str, Any] = {}
        if not _target(first, where):
            raise ParseError("mark 的目标写成 #元素索引 或 x,y，后面可以跟几个字的标签")
        return Command(verb, action=where, text=tail.strip()[:24], raw=raw)

    if verb in ("box", "arrow", "drag"):
        #  两个位置：box 是矩形的两个对角，arrow 从第一个指向第二个，drag 从第一个拖到第二个
        first, _, tail = rest.partition(" ")
        second, _, label = tail.strip().partition(" ")
        start: dict[str, Any] = {}
        end: dict[str, Any] = {}
        if not (_target(first, start) and _target(second, end)):
            raise ParseError(f"{verb} 后面写两个位置，各是 #元素索引 或 x,y" + ("" if verb == "drag" else "，再后面可以跟几个字的标签"))
        if verb == "drag":
            if label.strip():
                raise ParseError("drag 后面只写两个位置：从哪里、到哪里")
            return Command(verb, action={"kind": "drag", "from": start, "to": end}, raw=raw)
        return Command(verb, action={"from": start, "to": end}, text=label.strip()[:24], raw=raw)

    action: dict[str, Any] = {}
    if verb == "hover":
        if not _target(rest, action):
            raise ParseError("hover 的目标写成 #元素索引 或 x,y")
        action["kind"] = "hover"
        return Command(verb, action=action, raw=raw)
    if verb in ("click", "double", "right"):
        #  坐标后面可以跟几个字，说明点的是什么（按钮上的字）：界面清单里没有这个东西时，把关只能靠这几个字
        first, _, label = rest.partition(" ")
        if not _target(first, action):
            raise ParseError(f"{verb} 的目标写成 #元素索引 或 x,y")
        action["kind"] = "double_click" if verb == "double" else "click"
        if verb == "right":
            action["button"] = "right"
        return Command(verb, action=action, text=label.strip()[:24], raw=raw)
    if verb == "type":
        first, _, tail = rest.partition(" ")
        if _ELEMENT.match(first):
            _target(first, action)
            rest = tail
        if not rest:
            raise ParseError("type 后面要有要键入的文字")
        action.update(kind="type", text=rest)
        return Command(verb, action=action, raw=raw)
    if verb == "key":
        if not rest or " " in rest:
            raise ParseError("key 后面是一个键或组合键，如 Return、cmd+s")
        return Command(verb, action={"kind": "key", "key": rest}, raw=raw)
    #  scroll down [页数] [#元素 | x,y]
    parts = rest.split()
    if not parts or parts[0].lower() not in SCROLL_DIRECTIONS:
        raise ParseError(f"scroll 后面先写方向：{' / '.join(SCROLL_DIRECTIONS)}")
    action.update(kind="scroll", direction=parts[0].lower())
    for token in parts[1:]:
        if _target(token, action):
            continue
        try:
            action["pages"] = max(0.1, min(20.0, float(token)))
        except ValueError as exc:
            raise ParseError(f"scroll 里看不懂「{token}」（页数是数字，目标是 #元素 或 x,y）") from exc
    return Command(verb, action=action, raw=raw)


#  用户口头开关"看屏幕"。只认短句：长句里出现这些词多半是在说别的事（"帮我打开监控软件的设置"）
_WATCH_OFF = re.compile(r"(关闭|关掉|关上|关了|停止|停掉|暂停|别再?|不要再?|不用再?|先别)\s*(监控|监视|看(我的)?屏幕|盯着?(我的)?屏幕|截屏)"
                        r"|(监控|监视)\s*(关闭|关掉|关了|停|暂停)|stop (watching|monitoring|looking)|(monitoring|watching) off"
                        r"|(turn|switch) off (the )?(monitoring|watching)|(turn|switch) (the )?(monitoring|watching) off"
                        r"|(don'?t|do not|stop) (watch|look at|looking at|watching) (my |the )?screen", re.I)
_WATCH_ON = re.compile(r"(打开|开启|开始|恢复|继续|重新)\s*(监控|监视|看(我的)?屏幕)|(监控|监视)\s*(打开|开启|恢复)|可以看(我的)?屏幕"
                       r"|(start|resume) (watching|monitoring)|(monitoring|watching) on"
                       r"|(turn|switch) on (the )?(monitoring|watching)|(turn|switch) (the )?(monitoring|watching) on"
                       r"|you can (watch|look at) (my |the )?screen", re.I)


#  同意框出来时用户开口回答。否定先判（"不可以""不同意"里也有肯定的字）；只认短句，长句是在说别的
#  否定要在句首（"好像不太对"是在犹豫，不是拒绝：不当回答，让它照常当插话）
_SAID_NO = re.compile(r"^(嗯|那|先|还是)?[，, ]*(不|别|取消|算了|停|拒绝)|^(no|nope|nah|cancel|stop|don'?t|do not|never ?mind|not now)\b", re.I)
#  肯定要整句就是一个答应（前面可以带个语气词）：句子里碰巧有"好""对"不算——"好像不太对"是在犹豫
_SAID_YES = re.compile(r"^(嗯|好|好的|那|那就)?[，, ]*(同意|可以|好|好的|好吧|行|行吧|执行|确认|确定|继续|对|是|是的|嗯|做吧|发吧|"
                       r"ok|okay|yes|yeah|yep|sure|go ahead|go on|do it|confirm|continue|proceed|please do|alright|all right|fine)"
                       r"( please| thanks)?(吧|了|的|啊|呀)?$", re.I)


def spoken_answer(text: str) -> bool | None:
    """这句话是不是在回答同意框：True = 同意，False = 不同意，None = 不是回答（照常当插话处理）。"""
    said = text.strip().strip("。.!！?？，, ")
    #  英文按字母数算会比中文长得多：同样短的一句答应，英文给到 20 个字符
    if not said or len(said) > (20 if said.isascii() else 8):
        return None
    if _SAID_NO.search(said):
        return False
    if _SAID_YES.search(said):
        return True
    return None


def watch_command(text: str) -> bool | None:
    """这句话是不是在开关"看屏幕"：True = 打开，False = 关闭，None = 不是。"""
    said = text.strip().strip("。.!！，, ")
    if not said or len(said) > (44 if said.isascii() else 18):
        return None
    if _WATCH_OFF.search(said):
        return False
    if _WATCH_ON.search(said):
        return True
    return None


class LineBuffer:
    """把流式到达的文字切成完整的行：一行写完才交出去，半行留着等下一块。"""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> list[str]:
        self._pending += chunk
        *lines, self._pending = self._pending.split("\n")
        return lines

    def flush(self) -> list[str]:
        rest, self._pending = self._pending, ""
        return [rest] if rest.strip() else []
