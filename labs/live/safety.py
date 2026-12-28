"""动作落地前的一道本地规则：放行 / 先问 / 拦下。

只看确定的东西——命令本身和它落在哪个元素上——不请模型打分：模型对同一次按键的风险
判断每次都可能不一样，而"按钮名字叫发送"是界面上写着的事实。规划模型的提示里也要求
它在这些动作前先问用户，这里是它忘了问时的兜底。

坐标点击没有点名元素：按落点找最近的那个元素（界面清单里每个元素带中心坐标），离得够近
就按它的名字判。离所有元素都远的坐标仍然只能放行——画布、图片里的按钮这一层看不见。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from commands import Command
from lang import t

#  元素名字里出现这些词，点它之前先问。只列后果难以撤回的：发出去、删掉、花钱、提交、登录
RISKY_WORDS = (
    "发送", "发布", "删除", "移除", "清空", "抹掉", "支付", "付款", "购买", "下单", "提交订单", "结算", "确认订单", "提交",
    "转账", "登录", "注销", "退出登录", "卸载", "格式化", "永久", "废纸篓", "订阅", "续费", "授权", "同意",
    "重置", "覆盖", "邀请", "合并", "部署", "上线",
    "send", "post", "publish", "delete", "remove", "erase", "trash", "pay", "purchase", "buy", "checkout",
    "place order", "submit", "transfer", "sign in", "log in", "sign out", "log out", "uninstall", "format",
    "subscribe", "renew", "authorize", "allow", "agree", "accept", "reset", "overwrite", "invite", "merge", "deploy",
)
#  名字像退路、其实会丢东西的：先于退路词判
LOSSY = ("不保存", "不存储", "放弃", "丢弃", "don't save", "do not save", "discard", "delete anyway", "仍要")
#  坐标落点离元素中心这么近（点）才算点的是它
NEAR = 36.0
#  退路按钮：名字里有风险词也不问（"取消删除""不发送"）
BACK_OUT = ("取消", "不", "关闭", "返回", "cancel", "don't", "do not", "close", "back", "dismiss")
#  后果直接且难撤回的组合键
RISKY_KEYS = {
    "cmd+delete": ("会删除或移到废纸篓", "deletes or moves to the Trash"),
    "cmd+backspace": ("会删除或移到废纸篓", "deletes or moves to the Trash"),
    "cmd+shift+delete": ("会清倒废纸篓", "empties the Trash"),
    "cmd+shift+backspace": ("会清倒废纸篓", "empties the Trash"),
    "cmd+shift+q": ("会注销登录", "logs you out"), "cmd+option+shift+q": ("会立即注销登录", "logs you out immediately"),
}
HARD_TO_UNDO = ("这类操作做了可能收不回来。", "This kind of action may be hard to undo.")
SECURE_ROLES = ("secureTextField", "AXSecureTextField")
#  回车在多行输入框里常常等于"发送"
MULTILINE_ROLES = ("textArea",)

_INDEXED = re.compile(r"^\s*\[(\d+)\]\s+(\S+)(.*)$")
_QUOTED = re.compile(r'"([^"]*)"')


@dataclass(frozen=True)
class Verdict:
    kind: str  # allow / confirm / deny
    reason: str = ""
    #  这一类动作的名字：用户点过头或拒绝过，记在这个名字下，之后同类动作不再问
    key: str = ""


#  用户的话里出现这些说法，就算他明说了要做这一类事。每一类里任何一个词命中都算：
#  他说"发出去"，按钮叫 Send，是一回事
KINDS: dict[str, tuple[str, ...]] = {
    "发出去": ("发送", "发出", "发给", "发过去", "发一", "发个", "发条", "发封", "寄", "回复", "回一", "发布", "发表", "提交", "转发",
               "send", "post", "publish", "submit", "reply", "forward", "邀请", "invite"),
    "删除": ("删", "移除", "清空", "抹掉", "废纸篓", "扔掉", "不保存", "不存", "放弃", "丢弃", "卸载", "格式化", "永久", "重置", "覆盖",
             "delete", "remove", "erase", "trash", "discard", "don't save", "do not save", "uninstall", "format", "reset", "overwrite", "仍要"),
    "花钱": ("支付", "付款", "付钱", "购买", "买", "下单", "提交订单", "结算", "确认订单", "转账", "订阅", "续费", "开通", "充值",
             "pay", "purchase", "buy", "checkout", "place order", "transfer", "subscribe", "renew"),
    "登录退出": ("登录", "登陆", "注销", "退出登录", "登出", "sign in", "log in", "sign out", "log out"),
    "授权": ("授权", "同意", "允许", "接受", "authorize", "allow", "agree", "accept"),
    "合并上线": ("合并", "部署", "上线", "merge", "deploy"),
    "退出应用": ("退出", "关掉", "关闭", "quit", "close"),
    "关闭窗口": ("关闭", "关掉", "关了", "close"),
}
_KEY_KINDS = {"cmd+q": "退出应用", "cmd+shift+q": "登录退出", "cmd+option+shift+q": "登录退出", "cmd+w": "关闭窗口",
              "cmd+delete": "删除", "cmd+backspace": "删除", "cmd+shift+delete": "删除", "cmd+shift+backspace": "删除",
              "cmd+option+esc": "退出应用"}


def kind_of(word: str) -> str:
    """一个风险词属于哪一类；哪类都不是就自成一类。"""
    for kind, words in KINDS.items():
        if word in words:
            return kind
    return word


def spoken(request: str, kind: str) -> bool:
    """用户的话里是不是明说了要做这一类事。"""
    said = request.lower()
    return any(word in said for word in KINDS.get(kind, (kind,)))


ALLOW = Verdict("allow")


def element_lines(tree: str) -> dict[int, tuple[str, str]]:
    """无障碍树文本 → {索引: (角色, 整行)}。"""
    found: dict[int, tuple[str, str]] = {}
    for line in tree.splitlines():
        if match := _INDEXED.match(line):
            found[int(match.group(1))] = (match.group(2), line.strip())
    return found


def focused_role(tree: str) -> str:
    for line in tree.splitlines():
        match = _INDEXED.match(line)
        if match and "focused" in match.group(3):
            return match.group(2)
    return ""


def risky_name(line: str) -> str:
    """元素行里引号内的名字含风险词就返回那个词；退路按钮不算。"""
    names = " ".join(_QUOTED.findall(line)).lower()
    if not names:
        return ""
    for word in LOSSY:
        if word in names:
            return word
    if any(word in names for word in BACK_OUT):
        return ""
    for word in RISKY_WORDS:
        if word.isascii():
            if re.search(rf"\b{re.escape(word)}\b", names):
                return word
        elif word in names:
            return word
    return ""


_CENTER = re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\s*$")


def nearest(tree: str, x: float, y: float) -> tuple[str, str] | None:
    """离这个坐标最近、且够近的元素：（角色, 整行）。"""
    best: tuple[float, tuple[str, str]] | None = None
    for line in tree.splitlines():
        head, center = _INDEXED.match(line), _CENTER.search(line)
        if not head or not center:
            continue
        distance = ((float(center.group(1)) - x) ** 2 + (float(center.group(2)) - y) ** 2) ** 0.5
        if distance <= NEAR and (best is None or distance < best[0]):
            best = (distance, (head.group(2), line.strip()))
    return best[1] if best else None


def _aimed(where: dict, elements: dict[int, tuple[str, str]], tree: str) -> tuple[str, str] | None:
    """一个目标（#元素 或 坐标）指的是哪个元素。"""
    if isinstance(where.get("element"), int):
        return elements.get(where["element"])
    if isinstance(where.get("x"), (int, float)) and isinstance(where.get("y"), (int, float)):
        return nearest(tree, float(where["x"]), float(where["y"]))
    return None


def normalize_key(key: str) -> str:
    aliases = {"command": "cmd", "⌘": "cmd", "control": "ctrl", "alt": "option", "opt": "option",
               "escape": "esc", "del": "delete"}
    parts = [aliases.get(part, part) for part in key.lower().replace(" ", "").split("+") if part]
    order = {"cmd": 0, "ctrl": 1, "option": 2, "shift": 3}
    modifiers = sorted((part for part in parts if part in order), key=order.__getitem__)
    rest = [part for part in parts if part not in order]
    return "+".join(modifiers + rest)


def judge(command: Command, tree: str, request: str = "") -> Verdict:
    """request 是用户这次说的话：他明说了要做的那一类事不再问（发、删、付…），密码框除外。"""
    verdict = _judge(command, tree)
    if verdict.kind == "confirm" and spoken(request, verdict.key):
        #  放行，但留着是哪一类：按词判看不懂否定句（「别删」里也有「删」），开了第二道把关时由它再看一眼
        return Verdict("allow", verdict.reason, verdict.key)
    return verdict


def _judge(command: Command, tree: str) -> Verdict:
    if not command.acts:
        return ALLOW
    elements = element_lines(tree)
    target = _aimed(command.action, elements, tree)
    if command.verb == "drag":
        #  拖到哪里才是后果：拖进废纸篓、拖到"发送"上
        landing = _aimed(command.action.get("to") or {}, elements, tree)
        if landing is not None and (word := risky_name(landing[1])):
            return Verdict("confirm", t(f"落点「{' '.join(_QUOTED.findall(landing[1]))}」的名字里有「{word}」，" + HARD_TO_UNDO[0],
                                        f"The drop target \"{' '.join(_QUOTED.findall(landing[1]))}\" has \"{word}\" in its name. " + HARD_TO_UNDO[1]), kind_of(word))
        return ALLOW
    if command.verb == "type":
        if command.element is None:
            target = None
        role = target[0] if target else focused_role(tree)
        if role in SECURE_ROLES:
            return Verdict("deny", t("不往密码框里键入；密码请用户自己输入", "I don't type into password fields; please enter the password yourself"))
        return ALLOW
    if command.verb == "key":
        key = normalize_key(str(command.action.get("key", "")))
        if key in RISKY_KEYS:
            return Verdict("confirm", t(f"这个快捷键{RISKY_KEYS[key][0]}。", f"This shortcut {RISKY_KEYS[key][1]}."), _KEY_KINDS.get(key, key))
        if key in ("return", "enter", "cmd+return", "cmd+enter") and focused_role(tree) in MULTILINE_ROLES:
            return Verdict("confirm", t("在这种输入框里按回车，多半会把内容发出去。", "Pressing Return in this kind of field will most likely send what's in it."), "发出去")
        return ALLOW
    if command.verb in ("click", "double", "right"):
        if target is not None:
            if word := risky_name(target[1]):
                return Verdict("confirm", t(f"它的名字里有「{word}」，" + HARD_TO_UNDO[0], f"Its name contains \"{word}\". " + HARD_TO_UNDO[1]), kind_of(word))
        elif command.text:
            #  界面清单里没有这个东西（手机镜像、画布、图片里的按钮）：按模型自己写的「点的是什么」来判
            if word := risky_name(f'"{command.text}"'):
                return Verdict("confirm", t(f"它说点的是「{command.text}」，里面有「{word}」，" + HARD_TO_UNDO[0],
                                        f"It says it is clicking \"{command.text}\", which contains \"{word}\". " + HARD_TO_UNDO[1]), kind_of(word))
    return ALLOW
