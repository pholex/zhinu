"""画面变化门：动作之后什么时候再看一眼、要不要把新截图交给模型。

固定等一秒再截图有两个毛病：界面两百毫秒就稳了的时候白等，动画一秒没放完的时候又
拍到半成品。这里改成轮询一张很小的灰度指纹（辅助进程的 fingerprint，96×60）：

- 相邻两张几乎一样就算"稳了"；
- 稳了之后和动作前那张比，几乎一样就算"没变"——没变就不必再取整张截图，
  也不必让模型再看一遍同样的画面。

"几乎一样"看两个量：整张的平均差，和差得明显的像素有几个。只看平均差不够——计算器
显示屏上的数字换了一个，摊到整张图上平均差不到 0.5，却是这一步最要紧的变化。

指纹取不到（旧版辅助进程没有这个接口、窗口不可截）时退回固定等待，行为与原来一致。
"""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from typing import Callable

#  相邻两帧平均差（0–255）低于它：画面停住了。光标闪烁、时钟跳秒在这个量级以下
STABLE = 0.6
#  与动作前那帧的平均差低于它：等于没变
CHANGED = 0.8
POLL_SECONDS = 0.12
#  单个像素差到这个数算"明显不同"；光标闪烁缩到这个尺寸后远低于它
PIXEL_DELTA = 16
#  明显不同的像素达到这么多个，就是局部变了（哪怕平均差很小）
PIXEL_COUNT = 2
#  连续这么多次"稳"才信：只比一次会把动画中途恰好相似的两帧当成停住
STABLE_ROUNDS = 2
#  动作后至少等这么久再开始判断：界面还没来得及动的头几十毫秒里，画面当然"没变"
MIN_SECONDS = 0.15
MAX_SECONDS = 2.5
#  指纹不可用时的固定等待，与内置工具的节奏一致
FALLBACK_SECONDS = 1.0


def diff_score(a: bytes | None, b: bytes | None) -> float:
    """两张灰度指纹逐字节平均绝对差，0–255。缺一张或尺寸不同按"完全不同"算。"""
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def changed_pixels(a: bytes | None, b: bytes | None) -> int:
    """差得明显的像素个数。缺一张或尺寸不同按"全都不同"算。"""
    if not a or not b or len(a) != len(b):
        return max(len(a or b""), len(b or b""), 1)
    return sum(1 for x, y in zip(a, b) if abs(x - y) >= PIXEL_DELTA)


def same(a: bytes | None, b: bytes | None, mean_limit: float) -> bool:
    return diff_score(a, b) < mean_limit and changed_pixels(a, b) < PIXEL_COUNT


def decode(result: dict) -> bytes | None:
    try:
        return base64.b64decode(str(result.get("gray_base64") or ""), validate=True) or None
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class Settled:
    #  稳定后的指纹；取不到为 None
    frame: bytes | None
    #  相对动作前有没有变；指纹不可用时按"变了"算（宁可多看一眼）
    changed: bool
    waited: float
    #  "stable" 正常稳住 / "timeout" 到点还在动 / "fallback" 指纹不可用 / "stopped" 被叫停
    reason: str


def settle(capture: Callable[[], bytes | None], before: bytes | None, *,
           sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
           stopped: Callable[[], bool] = lambda: False) -> Settled:
    """等画面稳下来。capture 取一张指纹（失败返回 None）；before 是动作前那张。"""
    start = clock()
    sleep(MIN_SECONDS)
    previous = capture()
    if previous is None:
        sleep(max(0.0, FALLBACK_SECONDS - (clock() - start)))
        return Settled(None, True, clock() - start, "fallback")
    stable = 0
    while True:
        if stopped():
            return Settled(previous, True, clock() - start, "stopped")
        if clock() - start >= MAX_SECONDS:
            return Settled(previous, not same(before, previous, CHANGED), clock() - start, "timeout")
        sleep(POLL_SECONDS)
        current = capture()
        if current is None:
            return Settled(previous, True, clock() - start, "fallback")
        stable = stable + 1 if same(previous, current, STABLE) else 0
        previous = current
        if stable >= STABLE_ROUNDS:
            return Settled(current, not same(before, current, CHANGED), clock() - start, "stable")
