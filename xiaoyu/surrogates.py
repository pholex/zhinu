"""孤立代理项（lone surrogate）的清洗。

Python 的 str 能装下半个 UTF-16 代理对：`json.loads('"\\ud83d"')` 照收不误，
Linux 上非 UTF-8 的文件名经 surrogateescape 也会带进来。这种字符串只要再按
UTF-8 编码一次就抛 UnicodeEncodeError——写会话日志、给钩子喂 stdin、往模型
发请求、往对端写一帧，全是这条路。更糟的是它一旦进了对话历史，之后每一轮
都带着它，会话就废了。

来源多半不是用户：按 UTF-16 码元截断字符串的 server 会把一个表情切成两半；
流式响应里一个字符被拆进前后两个分片也是这个形状。

处理办法：前后挨着的一高一低合回原字符，落单的换成 U+FFFD。
"""

from __future__ import annotations

import re
from typing import Any

_SURROGATE = re.compile("[\ud800-\udfff]")


def scrub(text: str) -> str:
    """把字符串变成能按 UTF-8 编码的样子；没有代理项时原样返回（同一个对象）。"""
    if not _SURROGATE.search(text):
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def scrub_value(value: Any) -> Any:
    """递归清洗 JSON 形状的值。dict / list 就地改（调用方手里的引用继续有效），
    返回值是清洗后的同一个容器或新字符串。键也清洗：键同样会被序列化。"""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        for index, item in enumerate(value):
            cleaned = scrub_value(item)
            if cleaned is not item:
                value[index] = cleaned
        return value
    if isinstance(value, dict):
        for key in list(value):
            item = value[key]
            cleaned = scrub_value(item)
            clean_key = scrub(key) if isinstance(key, str) else key
            if clean_key is not key:
                del value[key]
                value[clean_key] = cleaned
            elif cleaned is not item:
                value[key] = cleaned
        return value
    return value


def split_trailing_high(text: str) -> tuple[str, str]:
    """(可以先交出去的部分, 留到下一片再看的半个字符)。

    流式分片末尾是高位代理项时，它的另一半多半在下一片开头：先扣着，接上了再给。
    """
    if text and "\ud800" <= text[-1] <= "\udbff":
        return text[:-1], text[-1]
    return text, ""
