"""动手前的第二道把关（可选，默认关）：本地规则放行的动作，再让一个快的小模型看一眼。

本地规则是一张词表，只认按钮的名字；换个说法的危险按钮（「寄出」「立即开通」「全部抹掉」）它认不出来。
这一道补的就是这个漏。它只能往严的方向改判——把「放行」改成「先问用户」；本地规则说要问的，
不来问它，它也改不成放行。它答不上来（超时、出错、答非所问）时按本地规则走，不拦：词表仍是底线，
这一道坏了不该让整件事做不下去。

只发文字，不发截图：用户这次说的话、应用名、窗口标题、这条命令、它落在哪个元素上。这些会发给这里配置的那家模型，
和看屏幕的模型可以不是同一家。
"""
from __future__ import annotations

from typing import Any, Callable

import safety
from commands import Command

#  值得问一下的动作：点、拖、回车与空格（会"按下"当前焦点上的东西）。键入、滚动、悬停、其余按键不问
REVIEWED_KEYS = ("return", "enter", "space", "cmd+return", "cmd+enter")
#  等它这么久；再久就不等了，按本地规则走
TIMEOUT = 3.0

PROMPT = """你在给一个替用户操作电脑的程序把关。它马上要执行一个动作。判断要不要先停下来问用户。

要问（答 是）：这个动作后果难以撤回或会对外产生影响——发出消息或邮件、发布、删除、丢弃未保存的内容、付款或订阅、
提交表单、授权或同意、登录或退出、安装或卸载、改系统或账号设置——而且用户的话里并没有要求做这件事。
不用问（答 否）：用户的话里已经明说要做这件事（他说"发出去"，这一步就是点发送）；或者这个动作只是打开菜单、
切换标签、选中、展开、翻页、输入草稿、复制、预览、搜索、取消或关闭。
只回答一个字：是，或 否。"""


def wants(command: Command) -> bool:
    if command.verb in ("click", "double", "right", "drag"):
        return True
    return command.verb == "key" and safety.normalize_key(str(command.action.get("key", ""))) in REVIEWED_KEYS


def describe(command: Command, header: str, tree: str, request: str = "") -> str:
    """给把关模型看的那几行。"""
    lines = [f"用户的话：{request.strip()[:300] or '（不清楚）'}", f"应用与窗口：{header}", f"动作：{command.raw.strip()}"]
    elements = safety.element_lines(tree)
    where = command.action.get("to") if command.verb == "drag" else command.action
    target = safety._aimed(where or {}, elements, tree)
    if target is not None:
        lines.append(f"{'拖到的元素' if command.verb == 'drag' else '落在的元素'}：{target[1]}")
    elif command.verb != "key":
        lines.append("落点附近没有认得出的元素。")
    if command.verb == "key":
        focused = next((line.strip() for line in tree.splitlines() if "focused" in line), "")
        lines.append(f"当前焦点：{focused or '不清楚'}")
    return "\n".join(lines)


def make(route: Any, log: Callable[[str], None] = lambda text: None) -> Callable[[str], bool | None]:
    """route 是小羽模型路由解析出来的那一项（.client / .model）。返回 ask(描述) → 是 / 否 / 答不上来。"""

    def ask(description: str) -> bool | None:
        try:
            #  输出额度留宽：这类模型先想再答，给少了想完就没额度回答了，拿回来的是空的
            result = route.client.chat.completions.create(
                model=route.model, max_tokens=600, temperature=0, timeout=TIMEOUT,
                messages=[{"role": "system", "content": PROMPT}, {"role": "user", "content": description}])
            answer = (result.choices[0].message.content or "").strip()
        except Exception as error:  # noqa: BLE001 - 这一道坏了按本地规则走
            log(f"把关模型没答上来：{type(error).__name__}")
            return None
        if answer.startswith("是"):
            return True
        if answer.startswith("否"):
            return False
        log(f"把关模型答非所问：{answer[:20]!r}")
        return None

    return ask
