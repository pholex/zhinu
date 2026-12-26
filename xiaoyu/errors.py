"""API 错误分类器（按小羽体量收敛）。

把"这个错能不能重试 / 该不该先压缩 / 是不是配置问题"的判断收敛到一处，
主循环拿着结论行动，不在各处散落 try/except 猜错误类型。
"""

from __future__ import annotations

import errno
import re
import socket
import ssl
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dataclasses import dataclass
from typing import Any, Callable

#  httpx2 是两套已锁定 SDK 的共同传递依赖。
import httpx2


#  打断时挂在异常上的属性名：批量工具把已收束各项的报告放在这里再上抛，主循环
#  把它作为这次工具调用的结果写进历史。打断语义不变（异常照样往上走），只是已经
#  花掉的那些子 agent 的结论和续跑句柄不再跟着一起丢。
PARTIAL_OUTPUT = "partial_output"


def attach_partial(exc: BaseException, build: "Callable[[], str]") -> None:
    """给正在上抛的异常挂上部分报告。生成报告本身出错不能盖掉原来的异常。"""
    try:
        setattr(exc, PARTIAL_OUTPUT, build())
    except Exception:  # noqa: BLE001
        pass


class Interrupted(Exception):
    """`Agent.interrupt()` 触发的打断——不是 OS 信号，是宿主线程/协程主动请求的。

    刻意**不**继承 `KeyboardInterrupt`（最初这么写过，被 async 场景的测试炸出来
    才改掉）：`asyncio.Task` 对 `(KeyboardInterrupt, SystemExit)` 有特殊处理——
    不会把它们收进 Task 的结果里正常传播，而是直接原样捅穿事件循环，效果等同于
    "整个进程被 Ctrl-C 了"。库层嵌入场景下 `interrupt()` 跑在 `asyncio.to_thread`
    包着的工作线程里，这个特殊处理会导致 `await async_agent.send(...)` 直接把
    宿主的整个事件循环带崩，而不是像一次普通异常那样被 `try/except` 接住。

    `_stream_once` 的收尾分支同时捕获 `(KeyboardInterrupt, Interrupted)`——两条
    触发路径共用同一段"半截话入历史、残缺 tool_calls 丢弃"的逻辑，但只有真的
    OS 信号才会被顶层特殊对待。

    定义在 errors 而不是 agent：工具层（前台命令的等待循环）也要抛它，
    不能反过来依赖 agent。`xiaoyu.agent.Interrupted` 仍是同一个类。
    """


class ContextOverflow(RuntimeError):
    """服务端报上下文超限，而历史已经缩不动了：原样重发只会再被拒一次。

    分类器按类型认它（见 classify）：类别仍是 context_overflow——宿主据此知道
    是上下文的问题——但不可重试、也不再触发压缩。文案固定、不带数字和上游原话；
    上游的报错在 __cause__ 里。
    """

    def __init__(self) -> None:
        super().__init__(
            "上下文已超出模型窗口，压缩也无法再缩小。可以 /rewind 回退到较早的一轮、"
            "/clear 清空对话，或 /model 换一个窗口更大的模型后重发"
        )


class ContentFiltered(RuntimeError):
    """服务端内容过滤/安全分类器拒答（HTTP 200、没有可用内容）。

    三种协议的形态各异（chat 的 finish_reason=content_filter、Responses 的
    incomplete reason、Anthropic 的 stop_reason=refusal），传输层与流消费层
    统一抛这一个类型。它不是故障：同一请求原样重发或换模型，结果多半相同，
    还会把拒答放大成连环请求——分类为 fatal，直接报给用户。
    """


class StreamTruncated(RuntimeError):
    """流在工具调用参数写到一半时结束，且没有任何收尾信号（finish_reason / usage）。

    这是断流不是模型输出：执行残缺调用只会换来"参数不是合法 JSON"白费一步。
    分类为 transient，复用可重试网络错误的预算与退避原地重发。
    """


class StreamFailed(RuntimeError):
    """流已经开始、中途收到服务端的错误事件（HTTP 层是 200，没有状态码可判）。

    上游原文照带，`classify` 先照常按文本判（额度耗尽、鉴权失败这类仍各归各位），
    **只有全都没命中时才兜底成 transient 而不是 fatal**：流都跑起来了才炸，
    绝大多数是容量/过载一类的瞬时故障（xAI 的 "at capacity"、Anthropic 的
    overloaded_error 都走这条路）。判 fatal 会让一次抖动直接打死整轮——既不退避
    也不换路由，而重试预算本来就是全链共享且有界的，兜底成 transient 代价可控。
    """


class StreamLifetimeExceeded(RuntimeError):
    """用户指定的流总时限耗尽；不自动重试，避免再次花掉同一份时间预算。"""


class FirstChunkTimeout(RuntimeError):
    """请求发出后等第一个流事件超过了 XIAOYU_FIRST_CHUNK_TIMEOUT（agent._stream_once 抛）。

    与普通读超时同属瞬时错误（重试/降级链照走），单独成类只为报错点名是哪个设置
    触发的——"等了 5 分钟一个字没来"和"生成到一半断了"排查方向完全不同。
    """


def is_timeout(exc: BaseException) -> bool:
    """这次请求是不是超时（httpx2 的超时、或 SDK 包装后的 APITimeoutError）。"""
    if isinstance(exc, httpx2.TimeoutException):
        return True
    if type(exc).__name__ == "APITimeoutError":
        return True
    return isinstance(exc.__cause__, httpx2.TimeoutException)


@dataclass(frozen=True)
class Verdict:
    kind: str  # 取值必须在 ALL_KINDS 里
    retryable: bool
    should_compact: bool
    hint: str  # 一句话给用户看


#  classify 可能给出的全部分类。新增分类必须同步进这里——
#  tests/test_errors.py 会遍历断言每一类都可构造、hint 非空、展示路径不炸。
ALL_KINDS = ("rate_limit", "transient", "context_overflow", "quota", "auth", "fatal")

#  只认明确的拒绝码/措辞，不按 policy、safety 这类也会出现在配置报错里的词猜。
_CONTENT_CODES = frozenset({
    "content_filter", "content_policy_violation", "responsibleaipolicyviolation",
    "data_inspection_failed", "new_sensitive",
    "cyber_policy", "sensitive_words_detected",
})
_CONTENT_CODE_TEXT = re.compile(
    r"(?<![\w])(?:" + "|".join(sorted(_CONTENT_CODES)) + r")(?![\w])"
)
_CONTENT_REJECTIONS = (
    "data may contain inappropriate content", "content exists risk",
    "responses cannot be generated due to safety",
)


#  上下文超限的报错各家措辞不一（LiteLLM 还会转写），按关键词兜底识别
_CONTEXT_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    #  漏网会很贵：判成 fatal 整轮直接死、不压缩；判成 transient 更糟——同一个
    #  超大请求带退避原样重发，烧光重试预算也不会触发压缩
    "context window",  # "exceeds the context window of this model"
    "context limit",  # "input length and max_tokens exceed context limit"
    "maximum number of tokens allowed",  # "input token count … exceeds the maximum …"
    "range of input length should be",
    "token length exceed",  # "total message token length exceed model limit"
    #  两家直连端点的原文，上面哪条都配不上、漏了就是 400 落进 fatal 整轮失败：
    #  "This model's maximum prompt length is N but the request contains M tokens"
    "maximum prompt length",
    #  "Invalid request: Your request exceeded model token limit: N"
    "exceeded model token limit",
    #  Bedrock 上的 Claude 按字节数报超限，整句里没有 token / context 字样
    "too many total text bytes",
    #  Bedrock Mantle（经网关转出来的样本）。两条互不包含，各收一条；
    #  不缩成裸 "model maximum"——输出上限类的请求错误也会这么说
    "exceed model maximum",
    "exceed customer model maximum",
    #  vLLM 的两种写法。后一条出自对其源码文案的记忆（"… is longer than the
    #  maximum model length of N"），没有对着真实服务核对过
    "exceeds the max_model_len",
    "maximum model length",
    #  llama.cpp server 的文案（结构化形态见 _structured_overflow）
    "exceeds the available context size",
    #  网关/反代按请求体大小拒绝（HTTP 413 一类的正文措辞）：对我们来说和超限
    #  是同一件事——同一份历史不压缩再发还是这么大
    "request body too large",
    "payload too large",
    "request entity too large",
)

#  措辞里带数字的超限形态，单靠子串认不出："content length 1234567 bytes
#  exceeds …" 这类。要求数字 + bytes 同时出现，免得撞上普通的 Content-Length
#  头部报错
_CONTEXT_PATTERNS = (re.compile(r"content[ _-]?length\b[^.\n]{0,60}?\d+\s*bytes"),)

#  llama.cpp 超限错误的结构化字段：type 固定、附带两个计数（提示 token 数 >
#  上下文大小）。按字段判比按文案稳——文案随版本改过
_LLAMA_OVERFLOW_TYPE = "exceed_context_size_error"

#  结构化错误码里的超限：码比措辞稳（文案会改、会被网关转写，码不会）
_CONTEXT_CODES = (
    "context_length_exceeded",
    "context_window_exceeded",
    "model_context_window_exceeded",
)

#  厂商业务码：这几家的错误体是 `{"code": "1302", "message": "中文文案"}`，流内错误
#  事件里有时连结构化 code 都没有，只剩 `[1302][文案][request_id]` 形态的 message。
#  措辞兜底全是英文，认不出中文文案——按码分类。只收语义确定的几个，拿不准的宁缺。
_VENDOR_CODES = {
    "1261": "context_overflow",  # 输入超长
    "1113": "quota",  # 账户欠费 / 余额不足
    "1304": "quota",  # 当日调用次数用尽：等多久都没用，换路由
    "1302": "rate_limit",  # 并发过高
    "1303": "rate_limit",  # 频率过高
    "1305": "rate_limit",  # 触发流量限制
}
_BRACKETED_CODE = re.compile(r"^\s*\[(\d{3,6})\]\[")

#  长得像上下文超限、实为限流的文案：Bedrock 的 ThrottlingException 原文是
#  "Too many tokens, please wait before trying again"，会撞上 _CONTEXT_MARKERS
#  的 "too many tokens"——误判成超限会触发一次无意义的压缩。这类必须先于
#  超限判定按限流处理。
#  按天计的配额写作 "Too many tokens per day, please wait before trying again."
_THROTTLE_NOT_OVERFLOW = ("too many tokens, please wait", "too many tokens per day, please wait")

#  额度/配额耗尽：多以 429 或 RateLimitError 的皮出现，但和限流本质不同——
#  限流等一等就过去，额度用尽等多久都没用，重试只是白挨。得先于限流判定拦下。
#  措辞来源：openai 的 insufficient_quota、LiteLLM 的 budget 系（llm 网关按
#  $/月 限额，这条链路真实存在）。按实测补充，别泛化到裸 "quota"/"budget"
#  单词——太宽会把正常业务文案误伤进来。
_QUOTA_MARKERS = (
    "insufficient_quota",
    "insufficient quota",
    "monthly usage limit",
    "budget has been exceeded",
    "out of budget",
    #  余额类：DeepSeek 402 的 "Insufficient Balance"、Anthropic 400 的
    #  "Your credit balance is too low"、HTTP 402 的标准原因短语
    "insufficient balance",
    "credit balance is too low",
    "payment required",
    #  OpenAI 系结构化错误码（兼容聚合端点也照抄）：余额耗尽与组织/项目级
    #  spend/usage 上限。码在异常文本里也常原样出现，按子串兜一次
    "credit_balance_exhausted",
    "_spend_limit_exceeded",
    "_usage_limit_exceeded",
    "billing_hard_limit_reached",
)

#  两家共用的一句话：OpenAI 余额用尽与 Gemini 的每分钟限流都说 "You exceeded your
#  current quota, please check your plan and billing details"。单看这句分不出来，
#  要看服务端有没有同时说"等一等再来"（见 _says_wait）：说了就是限流。
#  Gemini 那一侧的文案出自对公开样本的记忆，没有对着真实 API 核对过，所以判据
#  收得很窄——只有这句和下面的 "billing" 单词让位给"等一等"，_QUOTA_MARKERS 里
#  其余各条与结构化错误码不让位，一票判定为额度。
_SHARED_QUOTA_WORDING = ("exceeded your current quota",)

#  "billing" 单词太宽：限流文案里常附一句"去 billing 页面提额"之类的链接。
#  只在文案不像限流时才认它是额度问题（限流等得起，误判成 quota 会跳过退避
#  直接放弃这一路）
_BILLING_MARKER = "billing"
_THROTTLE_WORDS = ("rate limit", "rate_limit", "throttl", "too many requests")

#  文案里的状态码 429：前后不能再接数字。连接错误的文案带着对端地址
#  （"Connection to 127.0.0.1:42917 failed"），端口、IP、请求号里含这三位数字
#  不是服务端在说限流——按子串认会把一次断线判成限流，退避与提示都跟着错。
_STATUS_429 = re.compile(r"(?<!\d)429(?!\d)")

#  服务端瞬时故障的文案兜底。**为什么必须有**：流内错误事件（SSE `event: error`）
#  在 HTTP 层是 200——openai SDK 抛的是没有状态码的裸 `APIError`，anthropic SDK 抛的
#  是 status_code=200 的 APIStatusError，两者都躲开了"状态码 >= 500"那条判据。
#  于是最常见的一类瞬时故障（Anthropic 的 overloaded_error、xAI 的容量错误）会被
#  判成 fatal：不退避、不换路由，一次抖动打死整轮。按措辞兜住它们。
#  只收**明确说了是服务端侧临时问题**的词，别泛化——太宽会把真正的请求错误也拖进重试。
_TRANSIENT_MARKERS = (
    "overloaded",
    "service unavailable",
    "service_unavailable",
    "internal server error",
    "internal_error",
    "bad gateway",
    "gateway timeout",
    "upstream connect",
    "provider returned error",
    #  "临时没容量，等会儿再来"：xAI 容量错误、各家网关排队满的标准措辞
    "at capacity",
    "try again later",
    "try again in",
)

#  4xx 里"原样再发一次可能就好"的几个状态码。408（请求超时）与 409（锁冲突）是
#  两个 SDK 自带重试策略都认的码——重试收归主循环、SDK 的 max_retries 设成 0 之后，
#  这里不认就没人接了。424 是 Bedrock 报"模型侧处理出错"用的码：依据只有 AWS 文档
#  的说法，没有对着真实响应核对过；按瞬时处理，判错的代价是有界的几次重发。
_TRANSIENT_STATUSES = (408, 409, 424)

#  gRPC 系（Gemini / Vertex）的限流码。Google 对"每分钟配额用尽"也报这个，
#  按限流处理正合适——退避等一等就过去了，和 _QUOTA_MARKERS 那种充值才能解的不同
_EXHAUSTED_MARKERS = ("resource exhausted", "resource_exhausted")

#  正文里点名的等待时长：Gemini 429 的 "Please retry in 35.2s" 与 RetryInfo 里的
#  `retryDelay: "35s"`（文本已小写）。只认带秒数的明确写法，"1m30s" 这类不猜
_BODY_RETRY_DELAY = re.compile(
    r"retry in (\d+(?:\.\d+)?)\s?s\b|retrydelay\W{1,8}(\d+(?:\.\d+)?)s\b"
)

#  结构化错误码（exc.code / body.error.code）的精确值与后缀：流式里冒出来的
#  错误常常只有 body，str(exc) 里不一定带码
_QUOTA_CODES = ("insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached")
_QUOTA_CODE_SUFFIXES = ("_spend_limit_exceeded", "_usage_limit_exceeded")


def _is_openai(exc: Exception, *names: str) -> bool:
    """`exc` 是不是 openai SDK 的这几类异常之一。

    不 import openai：它一次 import 约 0.25 秒，而分类器被 CLI 启动路径间接
    拖起。进程里还没人 import 过 openai，就不可能存在它的异常实例，直接判否。
    """
    module = sys.modules.get("openai")
    if module is None:
        return False
    kinds = tuple(
        kind for name in names if isinstance(kind := getattr(module, name, None), type)
    )
    return isinstance(exc, kinds)


def _status_code(exc: Exception) -> int | None:
    """SDK 异常上的 HTTP 状态码。openai 和 anthropic（同为 Stainless 生成）的
    APIStatusError 都带 `.status_code`——鸭子取值，errors.py 就不必 import
    anthropic（它是 messages.py 才需要的依赖，分类器不该反向耦合协议层）。"""
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _error_code(exc: Exception) -> str:
    """异常携带的结构化错误码（小写），取不到返回空串。

    openai 的 APIError 把 body 里的 code 挂在 `.code` 上；鸭子型或转写过的
    异常只剩 `.body`，按 `{"code": …}` 与 `{"error": {"code": …}}` 两种形状各取一次。
    """
    code = getattr(exc, "code", None)
    if not isinstance(code, (str, int)) or isinstance(code, bool) or code in ("", None):
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            inner = body.get("error")
            code = body.get("code") or (inner.get("code") if isinstance(inner, dict) else None)
    if isinstance(code, int) and not isinstance(code, bool):
        #  业务码有的厂商给数字、有的给数字串
        code = str(code)
    return code.lower() if isinstance(code, str) else ""


def error_code(exc: BaseException) -> str:
    """异常携带的结构化错误码（公开入口，留痕用）。"""
    return _error_code(exc)  # type: ignore[arg-type]


def _vendor_kind(exc: Exception) -> str:
    """厂商业务码对应的分类，认不出返回空串。结构化码优先，其次从
    `[码][文案][request_id]` 形态的 message 开头取。"""
    code = _error_code(exc)
    if code not in _VENDOR_CODES:
        match = _BRACKETED_CODE.match(str(exc))
        code = match.group(1) if match else ""
    return _VENDOR_CODES.get(code, "")


def _structured_overflow(exc: Exception) -> bool:
    """错误体里按结构认超限：llama.cpp 的 `exceed_context_size_error`，或
    `n_prompt_tokens` > `n_ctx` 两个计数（哪怕 type 字段没带）。"""
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return False
    inner = body.get("error") if isinstance(body.get("error"), dict) else body
    if inner.get("type") == _LLAMA_OVERFLOW_TYPE:
        return True
    prompt, ctx = inner.get("n_prompt_tokens"), inner.get("n_ctx")
    return (
        isinstance(prompt, int) and isinstance(ctx, int)
        and not isinstance(prompt, bool) and not isinstance(ctx, bool)
        and prompt > ctx
    )


def _certificate_failure(exc: BaseException) -> bool:
    """底因链上有没有证书校验失败。SDK 把它包成连接错误再抛，得顺着链找。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        if "certificate verify failed" in str(current).lower():
            return True
        current = current.__cause__ or current.__context__
    return False


#  "本机根本到不了对端"的系统错误码：没有路由 / 主机不可达 / 网卡没起来
_UNREACHABLE_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "ENETUNREACH", None), getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETDOWN", None),
    ) if code is not None
)
#  异常链被 SDK 包过几层、errno 丢了时按措辞认（各平台的 strerror / getaddrinfo 文案）
_UNREACHABLE_WORDINGS = (
    "name or service not known",
    "nodename nor servname provided",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "getaddrinfo failed",
    "network is unreachable",
    "no route to host",
    "network is down",
)


def unreachable(exc: BaseException) -> bool:
    """这次失败是本机到不了对端（断网、换网、VPN 掉线、解析不了域名），
    而不是对端拒绝或出错。

    和别的瞬时错误分开认，是因为它该怎么等不一样：对面没有忙也没有坏，
    是这边的网没了，几秒钟的退避等不到它回来。连接被拒（对端端口没开）不算——
    那是对端的事，该换路由。
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            return True
        if isinstance(current, OSError) and current.errno in _UNREACHABLE_ERRNOS:
            return True
        text = str(current).lower()
        if any(wording in text for wording in _UNREACHABLE_WORDINGS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _body_retry_delay(text: str) -> float | None:
    """正文里服务端点名的等待秒数，没写返回 None。text 须已小写。"""
    match = _BODY_RETRY_DELAY.search(text)
    if match is None:
        return None
    seconds = float(match.group(1) or match.group(2))
    return seconds if seconds > 0 else None


def _says_wait(text: str) -> bool:
    """服务端有没有表示"等一等就过去"：gRPC 的限流码，或正文里点名了等多久。"""
    return (
        any(marker in text for marker in _EXHAUSTED_MARKERS)
        or _BODY_RETRY_DELAY.search(text) is not None
    )


def _quota_worded_throttle(text: str) -> bool:
    """措辞像额度用尽、实为限流（见 _SHARED_QUOTA_WORDING）。"""
    return _says_wait(text) and any(marker in text for marker in _SHARED_QUOTA_WORDING)


def _image_rejected(text: str, status: int | None) -> bool:
    """请求因图片张数/体积被端点拒绝（400 "too many images" / "image … exceeds … limit"）。

    只认请求错误（400/422）或没有状态码的转写：带图的请求重发多少次都是同一个
    拒绝，判 transient 会白烧重试预算；判 fatal 又得把"怎么办"说清楚——压缩或
    减少图片，而不是换模型。
    """
    if status is not None and status not in (400, 413, 422):
        return False
    if "image" not in text:
        return False
    return "too many" in text or "limit" in text or "exceed" in text


def _is_quota(exc: Exception, text: str, status: int | None) -> bool:
    #  402 Payment Required 无论文案都是额度问题
    if status == 402:
        return True
    code = _error_code(exc)
    if code and (code in _QUOTA_CODES or code.endswith(_QUOTA_CODE_SUFFIXES)):
        return True
    if _vendor_kind(exc) == "quota":
        return True
    if any(marker in text for marker in _QUOTA_MARKERS):
        return True
    if _says_wait(text):
        #  下面两条判据都可能是限流文案的一部分；服务端既然说了等一等，就不是额度
        return False
    if any(marker in text for marker in _SHARED_QUOTA_WORDING):
        return True
    return (
        _BILLING_MARKER in text
        and status != 429
        and not _is_openai(exc, "RateLimitError")
        and not any(word in text for word in _THROTTLE_WORDS)
    )


#  鉴权被拒的两种提示。厂商给 key 加「IP 白名单 / 来源限制」已是常态，被它拦下时
#  key 本身没有问题——只说"检查 key"会把人引去换 key，换完照样被拦。
#
#  能认出来的给专门的一句。两条判据，都只在 401/403 这一支里用：
#    - 错误码：只登记实测过的。openai 2026-12-04 实测（把本机出口从 key 的白名单
#      里删掉后直连）：401，code=ip_not_authorized，
#      message="Your IP is not authorized to make this request."
#    - 措辞：`ip` 作为独立的词出现、近旁又有"名单 / 限制 / 不允许"一类的词。
#      这一条是按措辞认、不是按厂商认——除 openai 外各家文案没有实测过，
#      认不全是预期之内的
#  ⚠️ 认不出来的才是多数：有的端点被来源限制拦下时回的就是普通的"key 无效"
#  （2026-12-04 Bedrock 的 API key 即如此），正文里没有任何线索。所以通用提示
#  也必须把白名单这种可能说出来，不能只靠上面的识别。
_IP_WORD = r"(?<![a-z0-9])ips?(?![a-z0-9])"
_IP_RULE_WORD = (
    r"(?:white[ -]?list|allow[ -]?list|allowed|restrict|forbidden|denied|blocked|banned"
    r"|not authorized|unauthorized|白名单|限制|不允许|未授权|禁止|受限|拒绝)"
)
_IP_RESTRICTED = re.compile(
    rf"{_IP_WORD}.{{0,60}}{_IP_RULE_WORD}|{_IP_RULE_WORD}.{{0,60}}{_IP_WORD}", re.S
)
_IP_RESTRICTED_CODES = frozenset({"ip_not_authorized"})
_IP_RESTRICTED_HINT = (
    "请求被这把 key 的 IP 白名单（来源限制）拒绝，key 本身未必有问题："
    "把当前出口 IP 加进白名单，或换到名单内的出口再试——走代理时厂商看到的是代理的出口 IP"
)
_AUTH_HINT = (
    "鉴权失败：检查这一家的 API key（网关是 XIAOYU_API_KEY）与端点；"
    "key 若设了 IP 白名单，确认当前出口 IP（走代理时是代理的出口）在名单内"
)
#  第三种：key 被认出来了，是它所在的账号没有这个型号的使用资格（计费 / 地区条件）。
#  同样不是 key 的问题——同一把 key 换个型号就通，只说"检查 key"会把人引去换 key。
#  只登记实测过的措辞，且只认 403：2026-12-15 Vertex 快速模式用没开通付费计费的
#  账号调 gemini-4-carbon，403 PERMISSION_DENIED，
#  message="Access requires an eligible paid billing account in a supported region,
#  subject to our terms and policies."（同一把 key 调 gemini-4-hydrogen 是 200）
_NOT_ENTITLED_MARKERS = ("billing account",)
_NOT_ENTITLED_HINT = (
    "服务端拒绝了这次访问：这把 key 所在的账号没有这个型号的使用资格（计费或地区条件不满足），"
    "key 本身未必有问题——换一个这把 key 能调的型号，或到厂商控制台为账号开通"
)


def _ip_restricted(exc: Exception, text: str) -> bool:
    return _error_code(exc) in _IP_RESTRICTED_CODES or _IP_RESTRICTED.search(text) is not None


def ip_restricted(exc: Exception) -> bool:
    """这次失败是不是被 key 的 IP 白名单（来源限制）拦的。认得出才算——
    正文没有线索的那种（见 _AUTH_HINT 上方）这里答不是。"""
    verdict = classify(exc)
    return verdict.kind == "auth" and verdict.hint == _IP_RESTRICTED_HINT


def _not_entitled(text: str, status: int | None) -> bool:
    return status == 403 and any(marker in text for marker in _NOT_ENTITLED_MARKERS)


def not_entitled(exc: Exception) -> bool:
    """这次失败是不是账号没有该型号的使用资格（key 本身被认出来了）。认得出才算。"""
    verdict = classify(exc)
    return verdict.kind == "auth" and verdict.hint == _NOT_ENTITLED_HINT


def server_replied(exc: Exception) -> bool:
    """这个异常是不是服务端用 HTTP 状态码明确回绝的结果。

    是的话报错原文已经是全部信息——它不是本程序的故障，调用栈帮不上忙；
    一次性模式据此决定打一行原因还是照常抛出。
    """
    return _status_code(exc) is not None


def auth_hint(exc: Exception) -> str:
    """请求最终以鉴权被拒收场时，该给用户补的那一句；不是鉴权问题返回空串。

    分类里的 hint 平时只出现在重试 / 换路由的过程提示里，而鉴权失败不重试——
    前端只打印异常原文的话，这句"key 可能没问题，是 IP 白名单拦的"就没人看得到。
    各前端在报完失败后调它补一行。
    """
    verdict = classify(exc)
    return verdict.hint if verdict.kind == "auth" else ""


def classify(exc: Exception) -> Verdict:
    if isinstance(exc, ContentFiltered):
        return Verdict(
            "fatal", False, False,
            f"{exc}（重发或换模型多半同样被拦，请调整请求内容）",
        )
    if isinstance(exc, ContextOverflow):
        #  先于文本判定：按措辞认的话它又是"超限、压缩后重试"，正好绕回它要打断的那个圈
        return Verdict("context_overflow", False, False, str(exc))
    if isinstance(exc, StreamTruncated):
        #  先于文本判定：断流描述里的措辞不该撞上任何 marker
        return Verdict("transient", True, False, "流在工具参数写到一半时断开")
    if isinstance(exc, StreamLifetimeExceeded):
        return Verdict("fatal", False, False, str(exc))
    if isinstance(exc, FirstChunkTimeout):
        #  先于文本判定：报错原文已点名触发的设置，原样交给用户
        return Verdict("transient", True, False, str(exc))
    text = str(exc).lower()
    status = _status_code(exc)

    if (
        _error_code(exc) in _CONTENT_CODES
        or _CONTENT_CODE_TEXT.search(text)
        or any(phrase in text for phrase in _CONTENT_REJECTIONS)
    ):
        return Verdict("fatal", False, False, "服务端内容过滤拒绝了请求，请调整请求内容后再试")

    if _certificate_failure(exc):
        #  先于瞬时判定：SDK 把它包成连接错误，按瞬时处理就是重试几次再换路由——
        #  而证书问题（公司代理做 TLS 中间人最常见）换哪条路都一样败，用户看到的
        #  却只是"网络瞬时错误"
        return Verdict(
            "fatal", False, False,
            "TLS 证书校验失败（重试无用）。走公司代理的话，把代理的根证书路径设给 "
            "SSL_CERT_FILE；不是的话检查系统时间与端点地址",
        )

    if _is_openai(exc, "AuthenticationError", "PermissionDeniedError") or status in (401, 403):
        if _ip_restricted(exc, text):
            return Verdict("auth", False, False, _IP_RESTRICTED_HINT)
        if _not_entitled(text, status):
            return Verdict("auth", False, False, _NOT_ENTITLED_HINT)
        return Verdict("auth", False, False, _AUTH_HINT)

    if _is_quota(exc, text, status):
        #  额度耗尽：同一路重试无解，但降级链上换一家值得试（agent.py 放行）
        return Verdict("quota", False, False, "额度/配额已用尽（重试无用，充值或 /model 换路由）")

    if any(marker in text for marker in _THROTTLE_NOT_OVERFLOW):
        #  Bedrock 式"tokens 措辞的限流"：先于超限判定拦下，绝不触发压缩
        return Verdict("rate_limit", True, False, "限流")

    vendor = _vendor_kind(exc)
    if (
        vendor == "context_overflow"
        #  413 Payload Too Large：网关/反代在请求体大小上拒绝，与模型报超限同治——
        #  历史不压缩，重试多少次都是这么大
        or status == 413
        or _error_code(exc) in _CONTEXT_CODES
        or _structured_overflow(exc)
        #  措辞只在不是 429 时才算数：服务端已经用状态码说了"这是限流"，文案里
        #  恰好带 tokens 字样（各种"too many tokens …"的配额说法）不该改判成超限——
        #  那会压掉一段历史，而等一等本来就能过
        or (
            status != 429
            and (
                any(marker in text for marker in _CONTEXT_MARKERS)
                or any(pattern.search(text) for pattern in _CONTEXT_PATTERNS)
            )
        )
    ):
        #  上下文超限：压缩后值得立刻重试
        return Verdict("context_overflow", True, True, "上下文超限，压缩后重试")

    if (
        _is_openai(exc, "RateLimitError")
        or status == 429
        or "rate limit" in text
        or "throttl" in text  # AWS 系措辞：ThrottlingException / throttled
        or _STATUS_429.search(text)
        or vendor == "rate_limit"
        or any(marker in text for marker in _EXHAUSTED_MARKERS)
        or _quota_worded_throttle(text)
    ):
        return Verdict("rate_limit", True, False, "限流")

    if (
        _is_openai(exc, "APITimeoutError", "APIConnectionError", "InternalServerError")
        #  >=500 覆盖非 openai SDK 的服务端错误（含 anthropic 529 overloaded）
        or (status is not None and status >= 500)
        or status in _TRANSIENT_STATUSES
        #  SDK 包装的网络异常认底因；流中途也可能抛裸的传输异常。
        #  证书失败在上面的 _certificate_failure 先行判掉，不进重试。
        or isinstance(exc.__cause__, httpx2.HTTPError)
        or isinstance(exc, httpx2.TransportError)
        #  没有状态码可判的流内错误事件，只剩措辞可认（见 _TRANSIENT_MARKERS）
        or any(marker in text for marker in _TRANSIENT_MARKERS)
    ):
        return Verdict("transient", True, False, f"网络/服务端瞬时错误（{type(exc).__name__}）")

    if _image_rejected(text, status):
        return Verdict(
            "fatal", False, False,
            "请求里的图片超过端点限制（张数或体积）；/compact 回收旧图、减少图片后重发，"
            "或调低 XIAOYU_MAX_IMAGES_PER_REQUEST",
        )

    if isinstance(exc, StreamFailed):
        #  流跑起来了才炸、且措辞没落进上面任何一类：兜底成 transient（理由见类注释）
        return Verdict("transient", True, False, f"流中途失败（{exc}）")

    if status is None and _is_openai(exc, "APIError"):
        #  chat 一路的同一种情况：流内错误事件在 HTTP 层是 200，SDK 抛的是没有状态码
        #  的裸 APIError（带状态码的请求错误都是 APIStatusError，走不到这里）。措辞
        #  兜底只认英文，厂商的中文文案一条都命不中——与 StreamFailed 同样兜底
        return Verdict("transient", True, False, f"流中途失败（{exc}）")

    return Verdict("fatal", False, False, f"{type(exc).__name__}: {exc}")


#  Retry-After 的采信上限（秒）：服务端偶尔会给出几小时后的值，
#  交互场景等不了，超过就按上限退避。
RETRY_AFTER_CAP = 60.0


_THINKING_REJECTED = ("signature", "cannot be modified", "prefix_mismatch", "prefix mismatch")


def thinking_rejected(exc: BaseException) -> bool:
    """服务端拒收了我们回传的 thinking 块（签名对不上、或它绑定的会话前缀变了）。

    匹配刻意收窄到"400 + 点名 thinking + 说的是签名/被改动"：认宽了会把别的请求
    错误也当成这一类去修。
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status != 400:
        return False
    text = str(exc).lower()
    return "thinking" in text and any(marker in text for marker in _THINKING_REJECTED)


_REQUEST_ID_HEADERS = ("x-request-id", "request-id", "x-amzn-requestid", "cf-ray")


def request_id(exc: BaseException) -> str:
    """上游给这次请求的编号：找厂商排查时对方第一句就是问它。取不到返回空串。"""
    direct = getattr(exc, "request_id", None)
    if isinstance(direct, str) and direct:
        return direct
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return ""
    for name in _REQUEST_ID_HEADERS:
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001 - headers 形状不对就当没有
            return ""
        if isinstance(value, str) and value:
            return value
    return ""


def _headers(exc: BaseException) -> Any:
    return getattr(getattr(exc, "response", None), "headers", None)


def retry_after_asked(exc: BaseException) -> float | None:
    """服务端要求等多久（秒，不封顶）。挖不到返回 None。

    响应头优先；头里没给再看正文——有的服务端（Gemini）把等待时长写在错误文案里。
    """
    asked = _header_retry_after(exc)
    return asked if asked is not None else _body_retry_delay(str(exc).lower())


def _header_retry_after(exc: BaseException) -> float | None:
    """响应头里的等待时长。

    `retry-after-ms` 优先于 `retry-after`：OpenAI 系两个头一起发，秒级那个是向下
    取整的（"等 1.4 秒"会写成 `retry-after: 1`），照它重试仍在窗口内、白挨一次。
    `retry-after` 也可以是一个 HTTP 日期（"到这个时刻再来"），按距现在多久算。
    """
    headers = _headers(exc)
    if headers is None:
        return None
    try:
        raw_ms = headers.get("retry-after-ms")
        raw = headers.get("retry-after")
    except Exception:  # noqa: BLE001 - headers 形状不对就当没有
        return None
    #  除以 1000 而不是乘 0.001：后者 1400 会算出 1.4000000000000001
    for value, divisor in ((raw_ms, 1000.0), (raw, 1.0)):
        if not value:
            continue
        try:
            seconds = float(value) / divisor
        except (TypeError, ValueError):
            seconds = _seconds_until(value) if divisor == 1.0 else 0.0
        if seconds > 0:
            return seconds
    return None


def _seconds_until(http_date: Any) -> float:
    try:
        moment = parsedate_to_datetime(str(http_date))
    except (TypeError, ValueError):
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - datetime.now(timezone.utc)).total_seconds()


def retry_after_seconds(exc: Exception) -> float | None:
    """服务端要求的等待时长，封顶到 RETRY_AFTER_CAP。

    服务端明确说了等多久，就该听它的而不是盲目指数退避——
    限流窗口没过去之前，早重试只是白挨一次 429。
    """
    asked = retry_after_asked(exc)
    return None if asked is None else min(asked, RETRY_AFTER_CAP)


def told_not_to_retry(exc: BaseException) -> bool:
    """服务端用 `x-should-retry: false` 明说了"别重试"：它比我们更清楚这次失败是不是
    等一等就能好的。"""
    headers = _headers(exc)
    if headers is None:
        return False
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and status < 400:
        #  流内的错误事件挂着的是那次**已经成功**的响应（200）：它的头说的是
        #  握手那一刻的事，管不到之后流里才出的错。只有失败响应上的才算数
        return False
    try:
        value = headers.get("x-should-retry")
    except Exception:  # noqa: BLE001
        return False
    return isinstance(value, str) and value.strip().lower() == "false"
