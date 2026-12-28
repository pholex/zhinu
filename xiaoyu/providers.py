"""多 provider 模型路由：把「model 名」解析成「去哪家、用什么名字、走哪个 client」。

为什么需要这一层（小羽从前是单端点：一个 base_url、一个 key、一个 client 贯穿全场）：

1. **开箱可用**——这是公开发布的包，从前用户必须先自建一个 LiteLLM 网关才能跑起来。
   现在填一个 `DEEPSEEK_API_KEY` 就能用。
2. **网关不再是单点**——网关一挂从前是全挂（所有备用模型都在同一个网关后面）。
   现在同名模型有「影子兜底」：直连持续失败会自动落到网关同名模型，会话不断。
3. **少一跳、不加价、key 不过第三方**。

核心规则是**有序合并**：provider 按优先级排队，同名模型先出现者赢。
DeepSeek 官方名（deepseek-flash）和网关侧完全一致，
所以 canonical id 直接就是原始 model 名，不需要别名映射表——这是这一层能做薄的关键。
日后遇到两边命名不一致的厂商，别名表加在 Preset 上（models 改成 dict）即可，
调用方无感。
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx2

from . import netproxy
from .config import GATEWAY_KEY_ENVS, Config, MissingConfig, find_api_key
from .responses import ANTHROPIC, CHAT, GOOGLE, RESPONSES, WILDCARD, covers
from .responses import wrap as wrap_transport
from .scripted import SCRIPTED_ENV, SCRIPTED_PROVIDER
from .textcalls import TEXT as TEXT_TOOLS

#  网关 provider 的固定名字。它是通配的：什么模型名都接（我们不知道网关上有什么，
#  也不做 /v1/models 探测——启动路径上加网络往返，而且"列得出"不等于"调得通"）。
GATEWAY = "gateway"

#  通用兜底 provider 的环境变量前缀：XIAOYU_PROVIDER_<NAME>_{BASE_URL,API_KEY,MODELS}
_GENERIC_PREFIX = "XIAOYU_PROVIDER_"
_GENERIC_SUFFIX = "_BASE_URL"

#  本机端点（vLLM / SGLang / Ollama…）多半不鉴权，但 OpenAI / Anthropic SDK 构造
#  client 时拒绝空 key，逼用户为 localhost 编一个假 key 是纯噪音。缺 key 且地址
#  是 loopback 就填占位符；远端端点仍守"没 key 就不注册"——这条纪律的意义是
#  把配置错误拦在启动期，而漏配 key 的远端地址正是它要拦的那种错误
LOCAL_PLACEHOLDER_KEY = "local"
#  Bedrock 的区域变量：值 = AWS 区域（`1` / `default` 等简写 = us-east-1）。设了它
#  即激活（凭据走 AWS 默认凭证链，不经这里）；这是 Bedrock 唯一的激活信号
BEDROCK_REGION_ENV = "XIAOYU_BEDROCK_REGION"
#  ⚠️ 区域只认这一个名字。刻意不读 AWS_REGION / AWS_DEFAULT_REGION（那是 aws cli /
#  SDK 的，几乎每台 AWS 机器都有，读了等于"有 AWS 环境就悄悄换路由"），也不自造
#  AWS_ 前缀的名字（AWS 没定义过 AWS_BEDROCK_REGION，起这种名会被当成官方变量去查）
DEFAULT_BEDROCK_REGION = "us-east-1"
_BEDROCK_REGION_SHORTHANDS = frozenset({"1", "true", "yes", "on", "default"})
#  Bedrock 的 Provider.api_key 占位：OpenAI SDK 的 client 构造要一个非空串，但请求
#  出网前由 SigV4 签名顶掉它带的 Bearer 头，这个值从不出网
IAM_PLACEHOLDER_KEY = "aws-iam"
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def is_local_endpoint(base_url: str) -> bool:
    """base_url 指向本机（loopback / *.localhost）？只看主机名，端口和路径无关。"""
    try:
        host = (urlsplit(base_url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOCAL_HOSTS or host.endswith(".localhost")


def _key_or_local(env_names: tuple[str, ...], base_url: str) -> str | None:
    """先按名字找 key；找不到而端点在本机就给占位符，否则 None（不注册）。"""
    if key := find_api_key(env_names):
        return key
    return LOCAL_PLACEHOLDER_KEY if is_local_endpoint(base_url) else None


#  XIAOYU_PROVIDER_<NAME>_MODELS=auto 的哨兵：启动时探一次端点 /v1/models、把它
#  当前 serve 的 model id 自动注册进来。默认路径仍不探测（见 GATEWAY 注释：加
#  网络往返、且"列得出"≠"调得通"）——auto 是用户显式点名换取"换 model 免改配置"。
DISCOVER_SENTINEL = "auto"
#  独立于 request_timeout 的短超时：这是启动路径上的元数据探测，端点没起来就该
#  很快失败（loopback 连不上是即时的），绝不能把启动卡在生成级的长超时上。
_DISCOVER_TIMEOUT = 5.0

#  建连超时（秒）。**为什么要和 request_timeout 分开**：把 600.0 这样一个标量交给
#  SDK，httpx2 会把 connect/read/write/pool 全设成它——端点写错、网关挂了、DNS 不通
#  这类"连都连不上"的故障要干等 10 分钟才报错，用户只看到假死。建连是秒级的事，
#  跨境链路留足余量也就十几秒；read 仍用 request_timeout（httpx2 的 read 超时是**逐次
#  读**计的，对流式请求天然等价于"两个 chunk 之间最多等多久"，生成慢不会误伤）。
_CONNECT_TIMEOUT = 15.0


def _openai_class() -> Any:
    """OpenAI client 类，用到时才 import。

    openai 包一次 import 约 0.25 秒，占整个 CLI 启动耗时的大头，而
    `--version` / `--help` / doctor / sessions 这些路径根本不出网。类缓存在
    模块全局的 `OpenAI` 名下：既免重复 import，也让按名字打桩的测试照旧生效。
    """
    cls = globals().get("OpenAI")
    if cls is None:
        from openai import OpenAI as cls

        globals()["OpenAI"] = cls
    return cls


def __getattr__(name: str) -> Any:
    #  模块外按 `providers.OpenAI` 取值（含测试打桩时读原值）走这里
    if name == "OpenAI":
        return _openai_class()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def request_timeout(seconds: float) -> httpx2.Timeout:
    """把配置里的单个超时秒数摊成 httpx2 的四段超时（建连短、读写长）。"""
    return httpx2.Timeout(seconds, connect=min(_CONNECT_TIMEOUT, seconds))


def first_chunk_timeout(base: httpx2.Timeout, seconds: float) -> httpx2.Timeout | None:
    """首 chunk 看门狗要用的请求级超时；用不着（关着、或不比 read 更紧）返回 None。

    **为什么是收紧 read 而不是另起一个计时器**：等首 token 的那段时间，进程阻塞在
    一次 socket 读上，能打断它的只有这次读自己的超时——不起线程就没有第二只手。
    httpx2 的 read 超时在流开始时取值一次、整条流沿用，所以做不到"首 chunk 一个数、
    之后另一个数"：看门狗生效时，流内两个 chunk 之间的等待上限也跟着收到这个数
    （默认 300s；生成中途停 5 分钟一个字不吐的流本来也活不过来）。不收紧的情况
    （看门狗关着、或 request_timeout 本来就更短）一个字节都不改。
    """
    read = base.read
    if seconds <= 0 or read is None or seconds >= read:
        return None
    return httpx2.Timeout(
        connect=base.connect, read=seconds, write=base.write, pool=base.pool
    )


def _discover_models(
    base_url: str, api_key: str, label: str, headers: tuple[tuple[str, str], ...] = ()
) -> tuple[str, ...]:
    """探端点 /v1/models，返回它当前 serve 的 model id（去重排序）。失败/空 → 空
    元组：调用方据此**跳过注册**，绝不退化成通配（通配的具名 provider 会把一切
    模型名都吃掉、劫持网关路由）。失败只出声不抛——启动不该因端点没起来而崩。"""
    client = None
    try:
        client = _openai_class()(
            base_url=base_url, api_key=api_key, http_client=netproxy.http_client(),
            **({"default_headers": dict(headers)} if headers else {}),
        )
        page = client.with_options(timeout=_DISCOVER_TIMEOUT).models.list()
        #  清单在关连接之前取完：翻页是迭代时才发的请求
        models = tuple(sorted({m.id for m in page if getattr(m, "id", "").strip()}))
    except Exception as exc:
        reason = (str(exc).strip() or type(exc).__name__).splitlines()[0][:160]
        print(f"[{label}：/v1/models 探测失败，该 provider 本次未注册：{reason}]", file=sys.stderr)
        return ()
    finally:
        #  这只 client 只为探一次清单：用完就关，别把连接留给垃圾回收去收
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()
    if not models:
        print(f"[{label}：/v1/models 返回空清单，该 provider 本次未注册]", file=sys.stderr)
    return models


@dataclass(frozen=True)
class Preset:
    """内置的厂商知识：纯数据，一行一家。"""

    name: str
    base_url: str
    models: tuple[str, ...]
    #  按顺序找 key 的环境变量名
    key_envs: tuple[str, ...]
    #  给人看的来源标注
    label: str
    #  key_envs 里属于**多产品通用名**的子集（如 Google 全家都认的通用键名：gcloud / Maps /
    #  genai；内置厂商目前没有一家用到，机制保留）：找 key 照常兜底，但**不进**子进程密钥剥除名单——
    #  tools.non_inheritable_env_names 对所有 PRESETS 无条件取并集，剥了通用名
    #  会弄坏用户与模型无关的工作流（agent 里跑 gcloud 脚本莫名缺 key）。
    #  代价是 key 若只放在通用名下会被子进程继承；要剥除保护就用主键名（专名）。
    shared_key_envs: tuple[str, ...] = ()
    #  说 Responses 协议的型号（`*` = 整家）。其余走 chat。见 responses.py
    responses_models: tuple[str, ...] = ()
    #  收得下图片输入的型号（`*` = 整家）。声明纪律与 responses_models 完全相同：
    #  **按型号、不按家**——同一家里旗舰能看图、小杯不能是常态，按家切会把
    #  "这张图发不发得出去"押在错误的粒度上。见 media.py / Registry.sees_images
    vision_models: tuple[str, ...] = ()
    #  说 Anthropic Messages 协议的型号（`*` = 整家）。优先级高于 responses_models。
    #  见 messages.py（为什么原生协议优于官方 OpenAI 兼容端点）
    anthropic_models: tuple[str, ...] = ()
    #  说 Google 原生 generateContent 协议的型号（`*` = 整家），优先级最高。见 gemini.py
    google_models: tuple[str, ...] = ()
    #  各型号认哪几档推理深度：((型号, (档位…)), …)。**只写实测过的**——没列的型号
    #  不做任何钳制。用途见 effort_for：降级链、子 agent 这些"没有人点名过这个组合"
    #  的场合，带着别的型号的档位过来时就近换成它认的，而不是换来一个 400
    effort_levels: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #  不会 function calling、工具调用要走文本协议的型号（`*` = 整家）。
    #  内置厂商目前没有一家需要（名额纪律只收旗舰，旗舰都会 function calling）；
    #  字段留着是让 preset 与通用 env 兜底形状一致。见 textcalls.py
    text_tool_models: tuple[str, ...] = ()
    #  工具调用重放必须带回 thought_signature 的型号（`*` = 整家）。
    #  目前只有 Gemini：签名随流藏在 tool_calls[].extra_content 里，重放时缺了
    #  当前轮直接 400。存取纪律见 responses.restore_tool_extras
    signature_models: tuple[str, ...] = ()
    #  凭据可以不是 API key 而是云厂商自己的凭证链（目前只有 Bedrock：AWS 默认链——
    #  环境变量 / profile / SSO / 容器与实例角色）时，用这个环境变量激活并指定区域。
    #  非空即"区域型" preset：key_envs 里的 key 是可选的第二种鉴权，key 与区域变量
    #  任一存在即注册；向导与 doctor 两样都问/报
    region_env: str = ""
    #  这家端点单次请求收得下的图片张数上限（0 = 不知道/不限）。只写实测过的；
    #  出网投影取它与 XIAOYU_MAX_IMAGES_PER_REQUEST 两者中较小的（见 media.cap_images）
    max_images: int = 0


#  ⚠️ 只内置能确认的厂商。猜错的代价是用户配好了却 404——这类数据宁可缺也不能错
#  （DeepSeek 自己就把 deepseek-chat / deepseek-reasoner 淘汰掉了，旧名字现在是错的）。
#  补一家 = 加一行；在此之前，未内置的厂商走下面的通用 env 兜底。
#
#  ⚠️ 名额纪律（2026-08-13 定）：直连内置总量 ≤20 个 model（原为 16，2026-12-14 放宽），单家 ≤3 个
#  （2026-12-14 放宽：openai 与 anthropic 两家各 ≤5 个，新旧代可并存一段时间），
#  绝大多数厂商只留最新旗舰 1-2 个，
#  **滚动替换而非累积**——新旗舰入册、旧型号下架（下架 ≠ 不能用，网关通配仍转发，
#  见 anthropic 条目里 haiku 的先例）。小名额是逐型号实测纪律成立的前提：
#  每个在册型号的协议选边 / vision / reasoning 回传都要有实测数字，500 家的
#  everything connector 做不到这一点，这正是"内置"二字的含金量。
#
#  ⚠️ `vision_models` 同样只写实测过的（`experiments/vision_probe.py`）。判据
#  2026-08-24 起为**单图四象限（绿/紫/蓝/橙）四色全中**（旧判据是绿、紫两张
#  纯色图两轮全对，当日按新判法全量复跑 12 个在册型号，结论与旧表一致）：
#  不看 HTTP 200（上一代 deepseek-v4-flash 会 200 收下再自称看不见），不用红色
#  （蒙也蒙得中），**更不能在提示词里给"看不到就明说"的逃生舱**——那半句让
#  claude 两个型号 100% 自称看不见，第一版据此把 anthropic 错记成"不收图"。
#  补新型号照跑一遍。
PRESETS: dict[str, Preset] = {
    "deepseek": Preset(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        #  2026-09-14 换代：官方模型表收敛为 deepseek-flash（1M 窗口、工具调用、图片输入），
        #  v4-flash / v4-flash-vision-exp 官方已下线（旧名仍被接受但落到 flash），
        #  v4-pro 按用户决定不再内置。实测（直连）：chat 与 /responses 两路流式
        #  tool_calls 各 3 轮全结构化返回、续轮正常、正文无调用标记泄漏
        models=("deepseek-flash",),
        #  键名就用厂商原生名，.env / 环境变量 / Keychain 三处同名，用户只记一个
        key_envs=("DEEPSEEK_API_KEY",),
        label="直连 deepseek",
        #  ⚠️ 刻意留在 chat：官方 Responses 文档（2026-09-14）写明 include 不支持、不回
        #  encrypted reasoning、web_search 等内置工具被忽略，store / previous_response_id /
        #  truncation 等也不支持——走 /responses 的唯一收益（加密推理回放）不存在，还多一层
        #  "今天被忽略、明天可能 400"的风险。实测两路 token 计数一致（473 vs 473），
        #  小羽全管线 /responses 四轮工具调用也跑通过，只是没有理由选它
        #  2026-09-14 四象限图 chat 与 /responses 两路四色全中。⚠️ 判法别只看状态码：
        #  上一代 v4-flash 的 /responses 曾 200 收下图、prompt_tokens 只涨 5 个、
        #  答"无法确定"——图被静默丢弃（见 experiments/vision_probe.py）
        vision_models=("deepseek-flash",),
    ),
    "minimax": Preset(
        name="minimax",
        #  国内站。2026-12-04 入册（M4 于 2026-12-03 发布：原生多模态、1M 窗口）
        base_url="https://api.minimax.cn/v1",
        #  ⚠️ 官方 id 是 MiniMax-M4，端点不分大小写（小写实测 200，回包 model 仍是
        #  MiniMax-M4）。这里登记小写：与其余各家的全小写裸名一致，也与网关侧的
        #  命名对得上，备用链才能拿同一个裸名从直连退到网关
        models=("minimax-m4",),
        key_envs=("MINIMAX_API_KEY",),
        label="直连 minimax",
        #  走 Responses：2026-12-04 直连实测两路流式 tool_calls 都结构化返回、工具结果
        #  回传续轮正常，区别在推理——/responses 回 reasoning 条目（明文 + 加密
        #  encrypted_content，回放后续轮正常），chat 流里不给任何推理内容
        #  （reasoning_split 开不开都一样）。思考不可关，能带回上一轮推理的那一路才值得选
        responses_models=(WILDCARD,),
        #  官方档位 low~max（默认 max）。2026-12-04 两路逐档实测：none 400
        #  （"requires adaptive thinking"）；minimal 也收，但不在官方清单，
        #  不登记，就近落 low（同 xai 的处理）
        effort_levels=(("minimax-m4", ("low", "medium", "high", "xhigh", "max")),),
        #  2026-12-04 实测收图：四象限四色全中
        vision_models=(WILDCARD,),
    ),
    #  以下三家 2026-08-11 实测过 chat completions 通、模型名正确
    "moonshot": Preset(
        name="moonshot",
        base_url="https://api.moonshot.cn/v1",
        #  2026-12-03 换代 kimi-k3 → kimi-k3.1-pro（滚动替换；⚠️ 型号名带 ".1"，
        #  kimi-k3-pro 直接 404）。1M 窗口、思考常开。实测（直连 chat）：流式 tool_calls
        #  结构化返回、回传续轮正常，xiaoyu 全管线三轮工具调用跑通
        models=("kimi-k3.1-pro",),
        key_envs=("MOONSHOT_API_KEY",),
        label="直连 moonshot",
        #  官方只写 low/high/max（默认 max）。2026-12-03 逐档实测七档都 200（none 也收，
        #  但思考关不掉是官方口径），不在官方清单的不登记，就近落档（同 xai 的处理）
        effort_levels=(("kimi-k3.1-pro", ("low", "high", "max")),),
        #  2026-12-03 实测收图：四象限四色全中（2026-08-12 kimi-k3 红/绿两轮亦通）。
        #  ⚠️ 不收公网图片 URL，只收 base64 / ms://——小羽本就发 base64
        vision_models=(WILDCARD,),
    ),
    "qwen": Preset(
        name="qwen",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        models=("qwen3.8-max",),
        #  阿里官方生态惯用 DASHSCOPE_API_KEY，两个名字都认（同网关认 LITELLM_API_KEY 的理由）
        key_envs=("QWEN_API_KEY", "DASHSCOPE_API_KEY"),
        label="直连 qwen",
        #  ⚠️ 刻意留在 chat：它的 /responses 调得通、server-side state 也真，但
        #  reasoning 只给明文 summary、没有可回放的加密状态（回传实测不被服务端消费），
        #  也就是说切过去零收益；而 responses 侧每次请求还固定多 32 个 input token
        #  2026-08-12 实测收图：红/绿两轮都答对。⚠️ 图别太小——8×8 会被回
        #  "image length and width do not meet the model restrictions"，那是尺寸
        #  限制不是不支持（探测脚本因此用 64×64）
        vision_models=(WILDCARD,),
    ),
    "zhipu": Preset(
        name="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        #  2026-12-03 换代 5.3 → 5.4（滚动替换，1M 窗口、128K 输出不变）。实测（直连 chat）：
        #  流式 tool_calls 结构化返回、工具结果回传续轮正常。思考仍不可关，
        #  reasoning_effort 逐档实测只认 low/high/max（none/minimal/medium/xhigh 均 400
        #  「该模型始终思考，不支持关闭思考」），不传=服务端默认 max
        #  ⚠️ 只有 chat：bigmodel 没有 /responses 端点（v4/responses → 404）
        models=("glm-5.4",),
        key_envs=("ZHIPU_API_KEY",),
        label="直连 zhipu",
        effort_levels=(("glm-5.4", ("low", "high", "max")),),
        #  2026-12-03 实测收图：四象限四色全中（5.4 起原生视觉；5.3 及以前 chat 端点
        #  对图片部件回 400「messages.content.type 参数非法，取值范围 ['text']」）
        vision_models=(WILDCARD,),
    ),
    #  —— 海外直连 ——
    "anthropic": Preset(
        name="anthropic",
        base_url="https://api.anthropic.com/v1",
        #  2026-12-14：四档齐备，按能力从高到低排（fable / opus / sonnet / haiku），本家名额
        #  放宽到 5 个（见上）。fable-5-2 与 haiku-5-5 的规格取自官方文档（均 1M 窗口、
        #  low~max 五档 effort、thinking 默认开——本层从不发 thinking 参数，正好兼容）；
        #  ⚠️ 这两个型号本机尚未逐项实测（tool_use / 收图），实测后如有出入再订正。
        #  上一代 claude-haiku-4-5 不内置（不等于不能用：网关通配仍能转发），
        #  config.CONTEXT_WINDOWS 里它的 200K 例外因此保留。
        #  2026-12-28：opus / sonnet 由 5.5 滚动替换为 5.6。messages.py 的能力清单按
        #  claude-opus-5 / claude-sonnet-5 前缀匹配，新型号自动落进去；
        #  同日经直连实测两个 5.6 型号：tool_use（read_file 往返两次请求）与收图
        #  （四象限红 / 绿 / 蓝 / 黄全中）均通，第二次请求起前缀缓存命中。
        models=("claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"),
        key_envs=("ANTHROPIC_API_KEY",),
        label="直连 anthropic",
        #  2026-09-29 换代 5 → 5.5（滚动替换），实测两个型号 tool_use / 收图（纯绿）均通。
        #  2026-08-12 实测两个型号都收图：绿/紫两轮都答对。
        #  ⚠️ 这一条的第一版是**错的**（记成"官方 OpenAI 兼容层丢掉 image 部件"），
        #  根因在探测脚本而不在端点：提示词里加了"看不到就回答：看不到图"，
        #  claude 两个型号就 100% 照着答，尽管换个问法它们能准确描述出
        #  "纯蓝 #0000FF"。教训记在 vision_probe.py 的 QUESTION 上方——
        #  **给模型逃生舱等于给假阴性开门**
        vision_models=(WILDCARD,),
        #  走原生 Messages 协议（此前走官方 OpenAI 兼容端点——Anthropic 自己
        #  定位它"评估用、非生产"：不支持 prompt caching、reasoning_effort
        #  被静默忽略、thinking 不回传。三样对 agent 负载都值钱，见 messages.py）
        anthropic_models=(WILDCARD,),
    ),
    "gemini": Preset(
        name="gemini",
        #  Gemini API（AI Studio）。2026-12-14 由 gemini-3.8-flash 滚动替换为 gemini-4-carbon，
        #  同时从官方 OpenAI 兼容端点改走原生 generateContent（翻译在 gemini.py）。
        #  同日用真实 key 在 gemini-4-carbon 上实测：流式、并行工具调用与结果回传、
        #  真签名回放与占位签名、截断翻成 length、同步调用全通。
        #  Models API：inputTokenLimit 1,048,576、outputTokenLimit 32,768（默认的流式输出
        #  上限比它大，实测服务端照收）。
        #  下架的 gemini-3.8-flash 仍可用 gemini/gemini-3.8-flash 点名（搜索后端也还用它）
        models=("gemini-4-carbon",),
        base_url="https://generativelanguage.googleapis.com/v1beta",
        #  只认 GEMINI_API_KEY。2026-12-14 起不再拿 GOOGLE_API_KEY 兜底：那个名字留给
        #  Vertex 快速模式的 key（见 vertex_search.py），两种 key 互不通用——Vertex 的 key
        #  打到这个端点是 403，混用一个名字只会把错误的 key 发到错误的主机
        key_envs=("GEMINI_API_KEY",),
        label="直连 gemini",
        #  2026-12-14 在 gemini-4-carbon 上实测收图：四象限（绿/紫/蓝/橙）四色全中
        #  （3.8-flash 是 2026-08-24 实测）
        vision_models=(WILDCARD,),
        #  整家走原生协议。工具调用重放必须带回的思考签名由 gemini.py 自己存取，
        #  不再经 signature_models 那条 chat 一路的管线（它留给网关后面的 Gemini）
        google_models=(WILDCARD,),
        #  2026-12-14 逐档实测（thinkingLevel）：minimal 与 xhigh 是 400
        #  （"is not supported for this model"），接口枚举里没有 none
        effort_levels=(("gemini-4-carbon", ("low", "medium", "high", "max")),),
    ),
    #  Vertex AI 快速模式（一把 key、不要项目与区域）。与上面的 gemini 是两套互不通用的
    #  key 与主机：这把 key 只认 aiplatform.googleapis.com 上的原生接口——2026-12-14 实测
    #  它在 Vertex 的 OpenAI 兼容端点上是 400 / 401（只认 OAuth），所以整家走原生
    #  generateContent，翻译在 gemini.py。
    #  2026-12-15 在册型号由 gemini-4-carbon 换成 gemini-4-hydrogen：没开通付费计费的账号
    #  调 gemini-4-carbon 是 403（"requires an eligible paid billing account"），流式接口
    #  次次如此、非流式偶尔放行一次，开箱就不可用；gemini-4-hydrogen 同一把 key 稳定可用。
    #  于是两家不再同名：裸名 gemini-4-carbon 只落在 gemini，裸名 gemini-4-hydrogen 落在这里；
    #  账号有资格的仍可写 vertex/gemini-4-carbon 点名。
    #  2026-12-15 用真实 key 在 gemini-4-hydrogen 上实测：流式、并行工具调用与结果回传全通
    "vertex": Preset(
        name="vertex",
        base_url="https://aiplatform.googleapis.com/v1/publishers/google",
        models=("gemini-4-hydrogen",),
        key_envs=("GOOGLE_API_KEY",),
        #  GOOGLE_API_KEY 是 Google 多个产品共用的名字（gcloud / Maps / genai）：
        #  不进子进程密钥剥除名单，理由见 Preset.shared_key_envs
        shared_key_envs=("GOOGLE_API_KEY",),
        label="直连 vertex",
        #  2026-12-15 在 gemini-4-hydrogen 上实测收图：四象限（绿/紫/蓝/橙）四色全中。
        #  只声明在册型号；前缀点名的其它型号在这一家不声明能看图
        vision_models=("gemini-4-hydrogen",),
        google_models=(WILDCARD,),
        #  2026-12-15 逐档实测（thinkingLevel）：minimal 是 400
        #  （"is not supported by this model"），接口枚举里没有 none
        effort_levels=(("gemini-4-hydrogen", ("low", "medium", "high", "xhigh", "max")),),
    ),
    "openai": Preset(
        name="openai",
        base_url="https://api.openai.com/v1",
        #  2026-09-29 换代 5.6 → 6（滚动替换）：6 线三兄弟（astra / sol / luna）为现役。
        #  实测：Responses 上 tool_call、收图（纯红）、加密 reasoning 回传均通；
        #  chat completions 带 tools 仍 400，与 5.6 同
        #  2026-11-09：sol 升级为 6.1，沿用原有协议与推理档位配置。
        #  2026-11-25：astra / sol 升级为 6.2。实测 Responses 上 tool_call、收图（红/绿）均通；
        #  6.2-sol 不再认 none（与 astra 同，只认 low~max），档位表随之收窄
        #  2026-12-14：加入 gpt-6.3-astra，6.2-astra 保留（本家名额放宽到 5 个，见上），
        #  联网搜索后端同日换到 6.3。官方迁移说明：从 6.2-astra 只换型号名，
        #  Responses 上的工具与 reasoning effort 设置照旧，故协议 / 档位沿用 6.2-astra；
        #  ⚠️ 本机尚未逐档实测，实测后如有出入再订正
        models=("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna"),
        key_envs=("OPENAI_API_KEY",),
        label="直连 openai",
        #  ⚠️ 必须走 Responses：5.6 起（含 6 线）在 /v1/chat/completions 上带 tools 直接 400
        #  （"use /v1/responses or set reasoning_effort to 'none'"）。小羽每轮都带
        #  工具，关推理不可接受，所以整个 openai 直连改走 Responses——翻译在
        #  responses.py，内核与历史形态不变
        responses_models=(WILDCARD,),
        #  2026-09-29 逐档实测（Responses reasoning.effort）：三兄弟都不认 minimal，
        #  astra 还不认 none（官方迁移指南：astra 用 low 代替 none）；low~max 全认。
        #  只有 luna 认 none（6.2-sol 起不认，见上）
        effort_levels=(
            ("gpt-6.3-astra", ("low", "medium", "high", "xhigh", "max")),
            ("gpt-6.2-astra", ("low", "medium", "high", "xhigh", "max")),
            ("gpt-6.2-sol", ("low", "medium", "high", "xhigh", "max")),
            ("gpt-6-luna", ("none", "low", "medium", "high", "xhigh", "max")),
        ),
        #  2026-08-12 实测 5.6 三兄弟全部收图（红/绿两轮都答对），2026-09-29 在 6 线三兄弟上复测仍通
        vision_models=(WILDCARD,),
    ),
    #  2026-08-07 实测过 chat completions 与 /responses 都通、模型名正确
    "xai": Preset(
        name="xai",
        base_url="https://api.x.ai/v1",
        #  2026-08-13 由 grok-4.5 滚动替换为 4.6，2026-09-29 再换 4.7（同代升级款，按纪律换不叠）。
        #  4.7 实测：/responses 上 tool_call、收图（600px 纯绿）、内置 web_search 均通
        models=("grok-4.7",),
        key_envs=("XAI_API_KEY",),
        label="直连 xai",
        #  实测是完整实现：加密 reasoning（4.5 是 668~855 字符，4.6 约 1300，4.7 约 2270；
        #  4.7 起不列 include 也总是回传）与
        #  server-side state 都真——除 openai 外唯一吃得满 reasoning 回传的一家
        responses_models=(WILDCARD,),
        #  2026-08-12 实测收图（4.5 红/绿两轮都答对），2026-08-13 在 4.6 上复测
        #  绿/紫两轮仍都答对。⚠️ 图别小于 512 像素，8×8 会被明确回绝
        #  （"below the minimum of 512 pixels"）
        #  官方 /v1/language-models 列 low~xhigh；2026-09-29 逐档实测 none 与 max 都 400
        #  （minimal 不报错但不在官方清单，不登记，就近落 low）
        effort_levels=(("grok-4.7", ("low", "medium", "high", "xhigh")),),
        vision_models=(WILDCARD,),
    ),
    #  AWS Bedrock（bedrock-runtime）。同一家端点上挂着两种协议，按型号 id 分：
    #    - **Amazon Ergo**（内置型号）：OpenAI 兼容面 /openai/v1 的 Responses
    #    - **Claude**（`bedrock/<推理 profile 或 ARN>` 点名）：原生 Messages 协议
    #      （anthropic SDK 的 AnthropicBedrock：/model/{id}/invoke[-with-response-stream]）
    #    - 其余型号：/openai/v1 的 chat completions（没实测过的不声明协议，取默认）
    #  **鉴权只走 AWS 凭证链**（IAM 执行角色 / profile / SSO，SigV4），两种协议都认：
    #  不需要任何 key，也不需要网关——AWS 容器（AgentCore Runtime / ECS / EC2）里最
    #  自然的凭证是执行角色，不是一把要另外托管的 key。激活：
    #  XIAOYU_BEDROCK_REGION=us-east-1（无 key 可探，所以必须显式点名；不自动嗅探
    #  AWS 凭证——有 AWS profile 的机器不该悄悄换路由）。依赖 boto3/botocore，走可选
    #  extra `xiaoyu-agent[bedrock]`。OpenAI SDK 只会发 Bearer 头，/openai/v1 这一面的
    #  签名由 awsauth.SigV4Auth 补（服务名 bedrock）。
    #  ⚠️ 刻意不认 Bedrock API key（AWS_BEARER_TOKEN_BEDROCK，2026-12-04 撤掉）：
    #  那是一把不过期、不绑身份的长期 Bearer 令牌，泄了就是泄了；凭证链给的是
    #  可轮换、可按角色收权的短期凭证。环境里就算留着这个变量也不读、不发
    #
    #  2026-12-04 换内置型号为 Amazon Ergo-1.0（2026-12-01 上线，1M 窗口、128K 输出，
    #  **只收文本**）。实测（us-east-1，凭证链 SigV4）：
    #    - /openai/v1 的 chat 与 /responses 两路流式 tool_calls 都结构化返回、工具结果
    #      回传续轮正常；/responses 回 reasoning 条目（摘要 + 约 3.7K 字符的加密内容，
    #      回放后续轮正常），chat 流里不给推理内容——故走 Responses
    #    - 推理档位两路逐档：low~max 全通，none / minimal 均 400
    #    - global. 与 us. 两个推理 profile 都通；裸 id amazon.ergo-1.0 **不能按需调用**
    #      （400："with on-demand throughput isn't supported"），Claude 同理
    #
    #  Claude 一面的事实沿用 2026-09-30 的实测（us-east-1）：非流式 / stream / tool_use
    #  往返 / 收图 / output_config.effort / cache_control / thinking 块回放全通。
    #  历史：2026-08-11 曾评估 Bedrock Mantle 的 OpenAI 兼容端点并放弃——Claude 在
    #  那上面只挂原生协议（chat/completions 与 responses 都拒绝）。
    "bedrock": Preset(
        name="bedrock",
        #  占位：真实端点按区域在 _make 里拼（bedrock-runtime.{region}.amazonaws.com/openai/v1）
        base_url="",
        #  只收 Bedrock 独有的一档。Claude 各型号与其它推理 profile / ARN 用
        #  bedrock/ 前缀点名
        models=("global.amazon.ergo-1.0",),
        #  没有 key：凭据只走 AWS 凭证链，激活靠 region_env
        key_envs=(),
        label="Bedrock",
        region_env=BEDROCK_REGION_ENV,
        #  按型号 id 分协议（通配模式见 responses.covers）：模式要盖住区域前缀
        #  （global. / us. / eu.…）与推理 profile ARN 两种写法
        anthropic_models=("*anthropic.*",),
        responses_models=("*amazon.ergo-*",),
        #  Ergo-1.0 官方模型卡写明输入只有文本，不声明；Claude 一面 2026-09-30 实测收图
        vision_models=("*anthropic.*",),
        #  2026-12-04 逐档实测，none / minimal 均 400（"Unsupported value"）
        effort_levels=(
            ("global.amazon.ergo-1.0", ("low", "medium", "high", "xhigh", "max")),
            ("us.amazon.ergo-1.0", ("low", "medium", "high", "xhigh", "max")),
        ),
    ),
}


@dataclass(frozen=True)
class Provider:
    """一个已配置好的上游：端点 + key + 它认领的模型清单。"""

    name: str
    base_url: str
    #  永不打印、永不写日志（repr 里也不要，异常回溯会带出来）
    api_key: str = field(repr=False)
    #  空 = 通配：什么模型名都接。网关就是这种。
    models: tuple[str, ...] = ()
    label: str = ""
    #  说 Responses 协议的型号（`*` = 整家）。其余走 chat
    responses_models: tuple[str, ...] = ()
    #  收得下图片输入的型号（`*` = 整家）
    vision_models: tuple[str, ...] = ()
    #  说 Anthropic Messages 协议的型号（`*` = 整家），优先级高于 responses_models
    anthropic_models: tuple[str, ...] = ()
    #  工具调用走文本协议的型号（`*` = 整家）。见 textcalls.py
    text_tool_models: tuple[str, ...] = ()
    #  工具调用重放必须带 thought_signature 的型号（`*` = 整家）。见 Preset 同名字段
    signature_models: tuple[str, ...] = ()
    #  端点开着响应缓存、且认得"跳过缓存读取"的请求体字段（见 CACHE_BYPASS_BODY）。
    #  只有网关会置位（见 _gateway_cache_bypass）：直连厂商的官方端点对未知
    #  请求体字段可能直接 400，绝不能发
    response_cache: bool = False
    #  非空 = 请求走 AWS 凭证链签名的 Bedrock client（见 Registry._build_client）
    aws_region: str = ""
    #  随每个请求附带的自定义 HTTP header（名, 值）对。三条协议的 SDK client 都收
    #  default_headers；值可能是令牌，展示面（config --show / doctor）只露名字
    headers: tuple[tuple[str, str], ...] = ()
    #  单次请求图片张数上限（0 = 不限）。见 Preset 同名字段
    max_images: int = 0
    #  说 Google 原生 generateContent 协议的型号（`*` = 整家）。见 gemini.py
    google_models: tuple[str, ...] = ()

    @property
    def wildcard(self) -> bool:
        return not self.models

    def accepts(self, model: str) -> bool:
        return self.wildcard or model in self.models

    def sees_images(self, model: str) -> bool:
        return covers(self.vision_models, model)

    @property
    def display(self) -> str:
        return self.label or self.name

    @property
    def header_names(self) -> tuple[str, ...]:
        """自定义 header 的名字清单（展示用，值永不出）。"""
        return tuple(name for name, _ in self.headers)

    def protocol_for(self, model: str) -> str:
        """这个型号在这家走哪条 wire protocol。与 responses.Transport.protocol_for
        同一规则（Messages 优先于 Responses，其余 chat）；放在这里是为了不构造
        client 也能回答——config --show 这类展示面不该为了报协议而 import SDK。"""
        if covers(self.google_models, model):
            return GOOGLE
        if covers(self.anthropic_models, model):
            return ANTHROPIC
        if covers(self.responses_models, model):
            return RESPONSES
        return CHAT


#  自定义 header 的写法：`Name=value;Name2=value2`。分隔符选分号而非逗号——
#  header 值里逗号常见（Accept、q 权重），分号在 header 值里反而极少单独出现。
#  值里允许再出现 `=`（只按第一个切），值可写 ${env:VAR} 引用环境变量/Keychain，
#  令牌不必明文进配置
_HEADER_SEP = ";"


def parse_provider_headers(raw: str, label: str = "") -> tuple[tuple[str, str], ...]:
    """解析 `XIAOYU_PROVIDER_<NAME>_HEADERS`。顺序保留；坏段出声跳过而不是整条作废。

    ${env:VAR}（也认 ${VAR}）复用 MCP 配置同一套展开：优先环境变量，其次 macOS
    Keychain 同名条目（这是用户亲手写的声明，和 .mcp.json 的 env 块同一信任档）。
    引用没兑现的 header **整个丢掉**并出声——把 `${env:TOKEN}` 字面量当凭据发上游，
    上游回的 401 完全不会指向这里。
    """
    if not raw or not raw.strip():
        return ()
    from .mcp import _expand

    tag = label or "XIAOYU_PROVIDER_*_HEADERS"
    pairs: list[tuple[str, str]] = []
    for segment in raw.split(_HEADER_SEP):
        segment = segment.strip()
        if not segment:
            continue
        name, sep, value = segment.partition("=")
        name = name.strip()
        if not sep or not name:
            print(f"[{tag}：`{segment[:40]}` 不是 Name=value 形式，已忽略]", file=sys.stderr)
            continue
        expanded = _expand(value.strip(), keychain=True)
        if "${" in expanded:
            print(f"[{tag}：header {name} 引用的变量未设置，该 header 已忽略]", file=sys.stderr)
            continue
        pairs.append((name, expanded))
    return tuple(pairs)


@dataclass(frozen=True)
class Route:
    """一次请求要用的三件套：哪家、发什么名字、走哪个 client。"""

    provider: str
    #  发给上游的真名（不带 provider 前缀）
    model: str
    #  client 不参与相等性比较：Route 要能按 (provider, model) 去重
    client: Any = field(compare=False, repr=False, default=None)

    @property
    def qualified(self) -> str:
        """全限定名 `provider/model`。用于记账、粘性降级、显式寻址。"""
        return f"{self.provider}/{self.model}"


def accepted_efforts(provider: str, model: str) -> tuple[str, ...]:
    """这条路由认哪几档推理深度；不知道返回空元组（不钳制）。"""
    preset = PRESETS.get(provider)
    if preset is None:
        return ()
    return next((levels for name, levels in preset.effort_levels if name == model), ())


def effort_for(provider: str, model: str, wanted: str, order: tuple[str, ...]) -> str:
    """`wanted` 这一档在这条路由上该发什么：认就原样，不认就取最近的一档。

    距离按档位在 `order` 里的位置算；一样近时取高的那档——走到要换档的地方
    多半是降级链在救场，宁可多想一点也别把质量再降一截。不知道这条路由认什么
    （没实测过）就原样返回。
    """
    accepted = accepted_efforts(provider, model)
    if not wanted or not accepted or wanted in accepted or wanted not in order:
        return wanted
    target = order.index(wanted)
    ranked = [level for level in accepted if level in order]
    if not ranked:
        return wanted
    return min(ranked, key=lambda level: (abs(order.index(level) - target), -order.index(level)))


class UnknownModel(MissingConfig):
    """没有任何 provider 认领这个模型名。"""


class Registry:
    """有序 provider 表 + 解析。client 按 provider 缓存，连接不重开。"""

    def __init__(
        self,
        providers: list[Provider],
        timeout: float = 600.0,
        clients: dict[str, Any] | None = None,
        *,
        inherit_environment: bool = True,
        max_output_tokens: int | None = None,
    ) -> None:
        if not providers:
            raise MissingConfig(NO_PROVIDER_HINT)
        self.providers = providers
        self.inherit_environment = inherit_environment
        #  单次输出 token 上限覆写（Config.max_output_tokens）：交给每家的传输层，
        #  在唯一出网口按协议翻译（见 responses._Completions._dispatch）
        self.max_output_tokens = max_output_tokens
        #  配置给的是一个秒数，出网用的是摊开的四段超时（建连短、读写长）
        self._timeout = request_timeout(timeout)
        #  预置 client（测试注入假 client 用）；其余按需惰性构造并缓存。
        #  惰性构造上锁：qixiang 的工作线程可能同时首访同一家 provider，
        #  竞态下 ScriptedClient（e2e 进程内单例队列）会被建出两份，
        #  "总共调了几次模型"的断言就假了——普通 OpenAI client 重复构造
        #  虽无害，也一并锁掉图个确定性。
        self._clients: dict[str, Any] = dict(clients or {})
        self._client_lock = threading.Lock()
        #  remote_models 探测到的通配 provider 清单（会话级）：补全候选用。
        #  逐键补全不能做网络请求，所以只有探测过一次之后才补得出网关模型
        self._remote_cache: dict[str, list[str]] = {}
        #  Models API 能力缓存（qualified 名 → {max_input_tokens, image_input}）：
        #  probe_model_caps 按需填，零启动往返；探到的 max_input_tokens 是上下文
        #  上限的权威值，硬编码 CONTEXT_WINDOWS 只是它未探测时的兜底
        self._capabilities: dict[str, dict[str, Any]] = {}

    @classmethod
    def for_client(cls, client: Any, name: str = GATEWAY) -> "Registry":
        """拿一个现成的 client 造单 provider registry：测试注入假 client 的入口。

        它也是"只有网关"这个既有形态的最小构造，行为等价性测试直接拿它当基准。
        """
        return cls([Provider(name, "", "", (), name)], clients={name: client})

    #  —— 解析 ——

    def get(self, name: str) -> Provider | None:
        for provider in self.providers:
            if provider.name == name:
                return provider
        return None

    def _pinned(self, name: str) -> tuple[Provider | None, str]:
        """显式寻址：`deepseek/deepseek-flash` 强制指定去哪家。

        前缀只有**匹配到已注册 provider 名**才算寻址，否则整串透传——
        网关上真有 `anthropic/claude-x` 这种自带斜杠的模型名，不能误切。
        """
        prefix, sep, rest = name.partition("/")
        if sep and rest:
            if (provider := self.get(prefix)) is not None:
                return provider, rest
        return None, name

    def resolve(self, name: str) -> Route:
        """model 名 → Route。严格按序，第一个接得住的赢；没人接就抛 UnknownModel。

        规则只有这一条，通配 provider 不搞特殊：它"接得住一切"，所以谁把它排在前面，
        它就吃掉一切。默认顺序里网关垫底正是因为这个——而 XIAOYU_PROVIDERS 把网关
        提前，也就真的成了"临时全走网关"的调试开关（若通配另有优待，这个开关就是假的）。
        """
        pinned, model = self._pinned(name)
        if pinned is not None:
            return self._route(pinned, model)
        for provider in self.providers:
            if provider.accepts(model):
                return self._route(provider, model)
        raise UnknownModel(
            f"没有 provider 提供模型 {name}。已知模型："
            + "、".join(entry.model for entry in self.listing())
            + "\n（配上网关 XIAOYU_BASE_URL 后，任何模型名都会转发过去）"
        )

    def backups(self, name: str) -> list[Route]:
        """影子兜底：主 provider **之后**同样能接这个名字的路由，按序返回。

        这就是"同名去重"的另一半——网关上的同名模型不出现在清单里，
        但直连持续失败时它是退路。显式寻址（provider/model）不给兜底：
        用户既然点名了哪一家，就不该被偷偷换掉。
        """
        pinned, model = self._pinned(name)
        if pinned is not None:
            return []
        primary = self.resolve(model)
        routes: list[Route] = []
        after_primary = False
        for provider in self.providers:
            if provider.name == primary.provider:
                after_primary = True
                continue
            if after_primary and provider.accepts(model):
                routes.append(self._route(provider, model))
        return routes

    def sees_images(self, name: str) -> bool:
        """这个模型名收不收得下图片。解析不了的名字一律 False。

        **fail-closed 是有意的**：判断错的两种代价不对称——漏判只是图片降级成
        一行文字说明（模型照样干活），误判是每一轮请求都被上游 400，整个会话卡死。
        所以未声明即"不能看图"，通配 provider（网关）也不例外：网关后面挂的是
        什么模型我们无从知道，猜"能"等于把整条链路押在运气上。

        网关上确实挂着视觉模型时，用 XIAOYU_VISION_MODELS 点名放行（见 _vision_override）。
        """
        if self.inherit_environment and _vision_override(name):
            return True
        #  刻意不走 resolve()：那条路会顺手构造 client（连接池、鉴权），
        #  而这里只是问一句"能不能"，一轮里会被问好几次
        provider, model = self._pinned(name)
        if provider is None:
            provider = next((p for p in self.providers if p.accepts(model)), None)
        return provider is not None and provider.sees_images(model)

    def vision_reader(self, name: str) -> Route | None:
        """代读路由：名字解析得出、**且它自己收得下图**，才给；否则 None。

        第二个条件不是多余的——代读模型配错（写成一个不收图的型号）
        的症状是每张图都换来一次 400 或一句"无法确定"，而调用方本来就是在处理
        "看不了图"这条降级路径，再炸一次毫无价值。校验直接复用 sees_images 的
        fail-closed：未声明即不能看图，网关上的视觉模型仍用 XIAOYU_VISION_MODELS 点名。
        """
        name = name.strip()
        if not name:
            return None
        if not self.sees_images(name):
            return None
        try:
            return self.resolve(name)
        except UnknownModel:
            return None

    def sticky_name(self, route: Route) -> str:
        """粘性降级写回 config.model 用：能用裸名表达就用裸名，否则用全限定名。

        自证式判断——裸名再解析一次还落回同一家才敢用裸名，
        否则 `/model` 显示的东西和实际跑的就对不上了。
        """
        try:
            if self.resolve(route.model).provider == route.provider:
                return route.model
        except UnknownModel:
            pass
        return route.qualified

    def max_images(self, route: Route) -> int:
        """这条路由单次请求收得下几张图；不知道返回 0（由调用方按全局上限处理）。"""
        provider = self.get(route.provider)
        return max(provider.max_images, 0) if provider is not None else 0

    def cache_bypass(self, route: Route) -> dict[str, Any] | None:
        """这条路由重发时用来绕开响应缓存的 extra_body；端点没有这项能力返回 None。

        能力判定收在 provider 层（Provider.response_cache），内核不认域名。
        """
        provider = self.get(route.provider)
        if provider is None or not provider.response_cache:
            return None
        return {key: dict(value) for key, value in CACHE_BYPASS_BODY.items()}

    def _route(self, provider: Provider, model: str) -> Route:
        return Route(provider.name, model, self.client(provider.name))

    def client(self, name: str) -> Any:
        """按 provider 缓存 client：同一家的所有请求复用一条连接池。
        返回鸭子型对象（OpenAI 或 e2e 的 ScriptedClient），调用面只有
        `chat.completions.create`。

        max_retries=0 沿用旧约定：重试全部收归 agent._stream_with_recovery 一层，
        否则两层叠加，用户看到的"第 1/2 次重试"是假的。
        """
        if name not in self._clients:
            with self._client_lock:
                if name not in self._clients:
                    self._build_client(name)
        return self._clients[name]

    def _build_client(self, name: str) -> None:
        """构造并缓存一家 provider 的 client（仅 client() 持锁调用）。"""
        provider = self.get(name)
        if provider is None:  # pragma: no cover - 只可能是内部调用写错
            raise UnknownModel(f"未注册的 provider：{name}")
        if name == SCRIPTED_PROVIDER:
            #  确定性 e2e 桩：进程内单例队列（主循环/摘要/explore 共用），
            #  "总共调了几次模型"因此可断言
            from .scripted import ScriptedClient

            self._clients[name] = ScriptedClient.from_file(
                os.environ[SCRIPTED_ENV].strip()
            )
            return
        #  一律包一层 Transport（responses.py）：它是唯一的出网口，
        #  按型号分派协议、并摘掉内核私有键。包在缓存内侧，
        #  所有拿到这个 client 的地方看到的都是同一只。
        #  anthropic client 走懒工厂：不碰 Claude 直连就不构造、不 import
        factory = None
        if provider.anthropic_models:

            def factory(p: Provider = provider, t: httpx2.Timeout = self._timeout) -> Any:
                from . import messages

                headers = dict(p.headers) or None
                if p.aws_region:
                    return messages.bedrock_client(p.aws_region, t, headers=headers)
                return messages.client(p.base_url, p.api_key, t, headers=headers)

        google_factory = None
        if provider.google_models:

            def google_factory(p: Provider = provider, t: httpx2.Timeout = self._timeout) -> Any:
                from . import gemini

                return gemini.Client(p.base_url, p.api_key, t, dict(p.headers) or None)

        #  snapshot 录制（XIAOYU_SNAPSHOT_RECORD）包在最外侧：录到的
        #  是传输层抹平协议差异之后、内核实际消费的 chunk 面
        from .snapshot import maybe_record

        #  代理判定收口在 netproxy：回环直连、坏代理变量降级不炸
        http_client = netproxy.http_client()
        if provider.aws_region:
            #  Bedrock 只走凭证链：OpenAI SDK 只会发 Bearer，SigV4 在这里补。
            #  凭证推迟到第一个请求才取——解析路由、看协议都不该要求机器上有凭证
            from .awsauth import SigV4Auth
            from .messages import BEDROCK_EXTRA_HINT

            http_client.auth = SigV4Auth(
                provider.aws_region, "bedrock", extra_hint=BEDROCK_EXTRA_HINT, eager=False
            )
            #  固定服务端点不跟重定向，避免临时凭证头被转发到其它主机
            http_client.follow_redirects = False
        self._clients[name] = maybe_record(
            wrap_transport(
                _openai_class()(
                    base_url=provider.base_url,
                    api_key=provider.api_key,
                    timeout=self._timeout,
                    max_retries=0,
                    http_client=http_client,
                    #  自定义 header 只在声明了才传：没声明时构造参数与从前一个字节不差
                    **({"default_headers": dict(provider.headers)} if provider.headers else {}),
                ),
                provider.responses_models,
                provider.anthropic_models,
                factory,
                provider=name,
                text_tool_models=provider.text_tool_models,
                signature_models=provider.signature_models,
                max_output_tokens=self.max_output_tokens,
                google_models=provider.google_models,
                google_factory=google_factory,
            )
        )

    #  —— 展示 ——

    def listing(self) -> list[Listing]:
        """合并后的模型清单：只有被显式声明的模型能枚举（通配 provider 无从列举）。

        归属一律回头问 resolve，不在这里自己判断——两处各写一遍判断逻辑，
        顺序被 XIAOYU_PROVIDERS 覆盖时清单就会和实际跑的路由对不上。
        """
        entries: list[Listing] = []
        seen: set[str] = set()
        for provider in self.providers:
            for model in provider.models:
                if model in seen:
                    continue
                seen.add(model)
                owner = self.get(self.resolve(model).provider)
                entries.append(
                    Listing(
                        model=model,
                        owner=owner.name if owner else provider.name,
                        owner_label=owner.display if owner else provider.display,
                        backups=tuple(route.provider for route in self.backups(model)),
                    )
                )
        return entries

    @property
    def wildcards(self) -> list[Provider]:
        return [provider for provider in self.providers if provider.wildcard]

    def remote_models(
        self, timeout: float = 10.0
    ) -> list[tuple[str, list[str] | None, str]]:
        """现场探测通配 provider 的 /v1/models，返回 (显示名, 模型列表, 失败原因)。

        模型列表为 None 即失败，失败原因才有值——带上一句原因是因为
        "获取失败"可能是网关挂了、也可能是 key 预算用完（429），
        用户当场就该分得清。启动路径上刻意不做这个探测（加网络往返，
        且"列得出"不等于"调得通"）；/model 无参是用户显式想看清单的时刻，
        这一次往返花得其所。短超时独立于 request_timeout：清单是锦上添花，
        挂掉的网关不该把 REPL 卡住十分钟；失败只降级，绝不抛进 REPL。
        """
        results: list[tuple[str, list[str] | None, str]] = []
        for provider in self.wildcards:
            client = self.client(provider.name)
            try:
                page = client.with_options(timeout=timeout).models.list()
                models = sorted(model.id for model in page)
                self._remote_cache[provider.name] = models
                results.append((provider.display, models, ""))
            except Exception as exc:
                reason = str(exc).splitlines()[0][:160] or type(exc).__name__
                results.append((provider.display, None, reason))
        return results

    def remote_cached(self) -> list[str]:
        """已探测到的通配 provider 模型名，去重保序。

        探测失败不清空旧缓存——补全候选宁可略旧也别突然清零。"""
        names: list[str] = []
        for models in self._remote_cache.values():
            for name in models:
                if name not in names:
                    names.append(name)
        return names

    @staticmethod
    def _extract_caps(model_obj: Any) -> dict[str, Any]:
        """从一个 /v1/models 的模型对象里挖 max_input_tokens 与 image_input。

        Anthropic 原生返回富 capabilities（image_input.supported 等）+
        max_input_tokens；OpenAI 兼容网关多半没有这些字段——挖不到就留 None，
        绝不臆造（None = 不知道，走硬编码兜底）。
        """
        data: dict[str, Any] = {}
        if hasattr(model_obj, "model_dump"):
            try:
                data = model_obj.model_dump()
            except Exception:  # noqa: BLE001
                data = {}
        if not data:
            data = {k: getattr(model_obj, k) for k in dir(model_obj) if not k.startswith("_")}
        raw_limit = data.get("max_input_tokens")
        try:
            limit = int(raw_limit) if raw_limit else None
        except (TypeError, ValueError):
            limit = None
        image = None
        caps = data.get("capabilities")
        if isinstance(caps, dict) and isinstance(caps.get("image_input"), dict):
            image = bool(caps["image_input"].get("supported"))
        return {"max_input_tokens": limit, "image_input": image}

    def probe_model_caps(self, model: str, timeout: float = 10.0) -> dict[str, Any]:
        """按需拉一个模型的 Models API 能力（缓存、绝不抛、绝不启动期调用）。

        走对应 provider 的 client：说 Anthropic 协议的用原生 SDK client（它才有
        富 capabilities），其余用被包 client 的 `.models`。失败/无此字段 → {}。
        """
        try:
            route = self.resolve(model)
        except UnknownModel:
            return {}
        transport = route.client
        try:
            speaks = getattr(transport, "speaks_anthropic", None)
            build = getattr(transport, "anthropic_client", None)
            if callable(speaks) and callable(build) and speaks(route.model):
                #  Anthropic 原生 SDK client 才有富 capabilities（OpenAI 兼容面没有）
                api = build().with_options(timeout=timeout).models
            elif hasattr(transport, "with_options"):
                api = transport.with_options(timeout=timeout).models
            else:
                api = transport.models
            obj = api.retrieve(route.model)
            caps = self._extract_caps(obj)
        except Exception:  # noqa: BLE001 - 能力探测是锦上添花，任何失败都静默降级
            return {}
        self._capabilities[route.qualified] = caps
        return caps

    def cached_caps(self, model: str) -> dict[str, Any] | None:
        try:
            route = self.resolve(model)
        except UnknownModel:
            return None
        return self._capabilities.get(route.qualified)

    def describe(self) -> str:
        """`/model` 无参时的合并清单。让"钱花在哪、请求走哪条路"看得见——
        直连是靠环境变量静默启用的，不显示出来用户根本不知道路由变了。"""
        from . import ui

        rows: list[tuple[str, str]] = []
        for entry in self.listing():
            backups = "、".join(self._display(name) for name in entry.backups)
            note = f"（同名可兜底：{backups}）" if backups else ""
            rows.append((entry.model, f"{entry.owner_label}{note}"))
        for provider in self.wildcards:
            rows.append(("其余任意模型名", f"{provider.display}（转发，不枚举）"))
        #  中文占两列，不能用 str.ljust 对齐（ui.pad 按显示宽度补）
        width = max((ui.display_width(name) for name, _ in rows), default=0)
        return "\n".join(f"  {ui.pad(name, width)}  ← {source}" for name, source in rows)

    def _display(self, name: str) -> str:
        provider = self.get(name)
        return provider.display if provider else name

    def route_info(self, model: str) -> dict[str, Any]:
        """一个模型名在这张表上的路由画像（机器可读；`config --show --json` 与
        describe 同一数据源：归属问 resolve，能力问 provider 声明）。

        密钥**只给布尔**：有没有、是哪种鉴权形态（key / 本机免 key / AWS 凭证链），
        值不出现。解析不了的名字返回带 error 的条目，不抛——这是展示面。
        """
        from .config import context_window

        try:
            route = self.resolve(model)
        except UnknownModel as exc:
            return {"model": model, "error": str(exc)}
        provider = self.get(route.provider)
        if provider is None:  # pragma: no cover - resolve 返回的 provider 一定在表里
            return {"model": model, "error": f"未注册的 provider：{route.provider}"}
        if provider.api_key == IAM_PLACEHOLDER_KEY:
            auth = "aws-iam"
        elif provider.api_key == LOCAL_PLACEHOLDER_KEY:
            auth = "local-no-key"
        else:
            auth = "key"
        return {
            "model": route.model,
            "qualified": route.qualified,
            "provider": provider.name,
            "provider_label": provider.display,
            "protocol": provider.protocol_for(route.model),
            "base_url": provider.base_url,
            "has_key": auth == "key",
            "auth": auth,
            "vision": self.sees_images(model),
            "tools": "text" if covers(provider.text_tool_models, route.model) else "native",
            "context_limit": context_window(route.model),
            "effort_levels": list(accepted_efforts(provider.name, route.model)),
            "headers": list(provider.header_names),
        }

    def snapshot(self) -> dict[str, Any]:
        """整张表的机器可读快照：显式声明的模型逐个给路由画像，通配 provider 单列。
        数据源与 describe 完全相同（listing / wildcards），只是形态不同。"""
        models = []
        for entry in self.listing():
            info = self.route_info(entry.model)
            info["backups"] = [
                {"provider": name, "provider_label": self._display(name)} for name in entry.backups
            ]
            models.append(info)
        return {
            "providers": [
                {
                    "name": provider.name,
                    "label": provider.display,
                    "base_url": provider.base_url,
                    "models": list(provider.models),
                    "wildcard": provider.wildcard,
                    "protocol": provider.protocol_for(""),
                    "headers": list(provider.header_names),
                    "aws_region": provider.aws_region,
                }
                for provider in self.providers
            ],
            "models": models,
            "wildcards": [
                {"provider": provider.name, "provider_label": provider.display, "base_url": provider.base_url}
                for provider in self.wildcards
            ],
        }


@dataclass(frozen=True)
class Listing:
    model: str
    owner: str
    owner_label: str
    backups: tuple[str, ...]


NO_PROVIDER_HINT = (
    "没有可用的模型端点。任选一种：\n"
    "  1. 运行 `xiaoyu config` 走配置向导（推荐，全平台）\n"
    "  2. 直连大模型厂商——填一个 key 即可，不需要网关：\n"
    "       DEEPSEEK_API_KEY=<你的-deepseek-key>\n"
    "       （同理：MOONSHOT_API_KEY / QWEN_API_KEY / ZHIPU_API_KEY\n"
    "         / ANTHROPIC_API_KEY / OPENAI_API_KEY / XAI_API_KEY / GEMINI_API_KEY）\n"
    "     AWS Bedrock 不要 key，只凭 AWS 凭证链：XIAOYU_BEDROCK_REGION=us-east-1\n"
    "  3. 走 OpenAI 兼容网关（LiteLLM、vLLM、各家官方 API…）：\n"
    "       XIAOYU_BASE_URL=https://<你的网关>/v1  +  XIAOYU_API_KEY=<key>\n"
    "       （本机 localhost 端点可以不给 key）\n"
    "  4. 命令行 --base-url https://<你的网关>/v1\n"
    "（以上可同时配：直连优先，网关自动作为同名模型的兜底）"
)


def build(config: Config, *, discover: bool = True) -> Registry:
    """按优先级组装 Registry。key 缺失的 provider 直接不注册——

    "注册了但没 key"会把配置错误推迟到运行期才炸，而且是在用户已经开始对话之后。
    宁可启动时清单里就没有它。

    代理变量也在这里解析一次：未生效的变量（socks4、缺 socksio…）在启动期、
    进入 TUI 之前就把诊断打出来，而不是等第一次调模型时插进界面里。
    """
    netproxy.current()
    providers: list[Provider] = []
    for name in _order():
        if (provider := _make(name, config, discover=discover)) is not None:
            providers.append(provider)
    return Registry(
        providers, timeout=config.request_timeout, max_output_tokens=config.max_output_tokens
    )


def _order() -> list[str]:
    """provider 的优先顺序。默认：内置直连 → 通用兜底 → 网关。

    直连排前面是这次改动的全部意义；网关垫底，因为它通配，放前面会把所有名字都吃掉。
    XIAOYU_PROVIDERS 可整体覆盖（调试时把网关提前）。

    确定性 e2e 桩（XIAOYU_SCRIPTED_SCRIPTS）优先级最高且**独占**：
    测试进程里只有它一个 provider，任何模型名都路由过去，绝无真实网络——
    比"排第一"更强的保证是"别家根本不注册"。
    """
    if os.environ.get(SCRIPTED_ENV, "").strip():
        return [SCRIPTED_PROVIDER]
    if raw := os.environ.get("XIAOYU_PROVIDERS", "").strip():
        return [name.strip() for name in raw.split(",") if name.strip()]
    return [*PRESETS, *_generic_names(), GATEWAY]


def _vision_override(name: str) -> bool:
    """`XIAOYU_VISION_MODELS=glm-5.3,my-gw-model`（`*` = 一律放行）。

    内置 preset 的 vision_models 必须实测过才敢写（见 PRESETS 上的 ⚠️），
    而"我的网关后面挂着视觉模型"是用户当场就知道、我们无从知道的事实。
    没有这个开关，这类用户就只能等我们发版——一条纯环境变量的逃生口比
    "先猜一个默认值"安全得多：猜错是每轮 400，这里错是用户自己点的名。
    """
    raw = os.environ.get("XIAOYU_VISION_MODELS", "")
    allowed = {item.strip() for item in raw.split(",") if item.strip()}
    return WILDCARD in allowed or name in allowed or name.rpartition("/")[2] in allowed


def _signature_override() -> tuple[str, ...]:
    """`XIAOYU_SIGNATURE_MODELS=gemini-3.7-flash`（`*` = 一律）：网关路由的签名开关。

    道理同 XIAOYU_VISION_MODELS：内置 preset 的 signature_models 只写实测过的，
    而"我的网关后面挂着 Gemini 系签名型号"是用户当场知道、我们无从知道的事实。
    没有这个开关，网关路由（XIAOYU_BASE_URL）上的签名型号只有换成通用 env
    provider 重配一条路，而且 400 的报错完全不会指向这里。
    """
    raw = os.environ.get("XIAOYU_SIGNATURE_MODELS", "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


#  跳过网关响应缓存读取的请求体字段（经 SDK 的 extra_body 并进 JSON）。
#  2026-09-15 对自建 LiteLLM 网关实测（stream 与非 stream 各一组）：
#  - 同一请求连发两次，第二次 id 与正文逐字相同、响应头带 x-litellm-cache-key、
#    耗时 ~2ms——命中缓存；流式命中时 usage 还被改写成 completion_tokens=0；
#  - 请求体带 `cache: {"no-cache": true}` 重发：新 id、无 cache-key 头、真实
#    耗时，200 不报错——确实绕过读取（新结果照常写回缓存，覆盖旧条目）；
#  - 请求头 `Cache-Control: no-cache` **不生效**，照样命中。
CACHE_BYPASS_BODY: dict[str, Any] = {"cache": {"no-cache": True}}


def _gateway_cache_bypass(base_url: str) -> bool:
    """网关路由的空补全重试要不要带 CACHE_BYPASS_BODY。

    默认开：网关位（XIAOYU_BASE_URL）的主流形态是带响应缓存的 LiteLLM，
    空补全一旦被缓存，原样重发只会拿回同一个空结果、白耗重试预算。
    两类地址默认关：① 主机名与内置直连厂商相同——用户把网关位指向了官方
    端点，未知请求体字段可能 400；② 本机端点（vLLM / Ollama…）没有响应缓存
    可绕。`XIAOYU_GATEWAY_CACHE_BYPASS=0/1` 显式指定时以它为准。
    默认猜错（网关不是 LiteLLM、又拒收未知字段）不致命：重发被 400/422 拒后，
    内核本会话对这家停带并不计次原样重发（见 Agent._stream_retrying）。
    """
    raw = os.environ.get("XIAOYU_GATEWAY_CACHE_BYPASS", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    if is_local_endpoint(base_url):
        return False
    try:
        host = (urlsplit(base_url.strip()).hostname or "").lower()
    except ValueError:
        return False
    vendor_hosts = {
        (urlsplit(preset.base_url).hostname or "").lower() for preset in PRESETS.values()
    }
    return bool(host) and host not in vendor_hosts


def _generic_names() -> list[str]:
    """从环境变量里发现未内置的厂商。排序固定，保证顺序可预测。"""
    found = set()
    for key in os.environ:
        if key.startswith(_GENERIC_PREFIX) and key.endswith(_GENERIC_SUFFIX):
            name = key[len(_GENERIC_PREFIX) : -len(_GENERIC_SUFFIX)].lower()
            if name and name not in PRESETS and name != GATEWAY:
                found.add(name)
    return sorted(found)


def bedrock_region() -> str:
    """XIAOYU_BEDROCK_REGION 的取值：区域名；简写（1/true/default…）= us-east-1；
    未设或空 = ""（没有 key 时 Bedrock 不注册；有 key 时由调用方取默认区域）。"""
    raw = os.environ.get(BEDROCK_REGION_ENV, "").strip()
    if not raw:
        return ""
    if raw.lower() in _BEDROCK_REGION_SHORTHANDS:
        return DEFAULT_BEDROCK_REGION
    return raw


def _make(name: str, config: Config, *, discover: bool = True) -> Provider | None:
    """按名字造 provider。配不全（缺端点或缺 key）就返回 None。"""
    if name == SCRIPTED_PROVIDER:
        if not os.environ.get(SCRIPTED_ENV, "").strip():
            return None
        #  通配 + 假 key：e2e 里配什么模型名都接，且不需要任何真实凭据
        return Provider(SCRIPTED_PROVIDER, "scripted://", "scripted", (), "scripted 测试桩")
    if name == GATEWAY:
        if not config.base_url:
            return None
        key = _key_or_local(GATEWAY_KEY_ENVS, config.base_url)
        if not key:
            return None
        return Provider(
            GATEWAY,
            config.base_url,
            key,
            (),
            "网关",
            signature_models=_signature_override(),
            response_cache=_gateway_cache_bypass(config.base_url),
        )

    if preset := PRESETS.get(name):
        if preset.region_env:
            #  区域型：区域变量显式激活，凭据交给 AWS 默认链（是否真有凭证要到第一次
            #  请求才知道——如实报没有凭证 / 403，不会悄悄换路由）
            region = bedrock_region()
            if not region:
                return None
            return Provider(
                preset.name,
                #  OpenAI 兼容面的根；Claude 一面的端点由 AnthropicBedrock 按区域自己拼
                f"https://bedrock-runtime.{region}.amazonaws.com/openai/v1",
                IAM_PLACEHOLDER_KEY,
                preset.models,
                f"{preset.label}（IAM）{region}",
                preset.responses_models,
                preset.vision_models,
                preset.anthropic_models,
                preset.text_tool_models,
                preset.signature_models,
                aws_region=region,
                max_images=preset.max_images,
            )
        key = find_api_key(preset.key_envs)
        if not key:
            return None
        return Provider(
            preset.name,
            preset.base_url,
            key,
            preset.models,
            preset.label,
            preset.responses_models,
            preset.vision_models,
            preset.anthropic_models,
            preset.text_tool_models,
            preset.signature_models,
            max_images=preset.max_images,
            google_models=preset.google_models,
        )

    #  通用兜底：XIAOYU_PROVIDER_<NAME>_{BASE_URL,API_KEY,MODELS,PROTOCOL,VISION,TOOLS,SIGNATURES}
    upper = name.upper()
    base_url = os.environ.get(f"{_GENERIC_PREFIX}{upper}{_GENERIC_SUFFIX}", "").strip()
    if not base_url:
        return None
    key = _key_or_local((f"{_GENERIC_PREFIX}{upper}_API_KEY",), base_url)
    if not key:
        return None
    #  HEADERS=Name=value;Name2=${env:VAR}：中转站要求的额外鉴权头 / 站点标识头等。
    #  三条协议的 client 都带上（见 Registry._build_client），/v1/models 探测那只也带
    headers = parse_provider_headers(
        os.environ.get(f"{_GENERIC_PREFIX}{upper}_HEADERS", ""), f"XIAOYU_PROVIDER_{upper}_HEADERS"
    )
    raw_models = os.environ.get(f"{_GENERIC_PREFIX}{upper}_MODELS", "")
    if raw_models.strip().lower() == DISCOVER_SENTINEL:
        if not discover:
            return None
        #  auto 只对本机端点开：远端仍守"启动不探测"——远端探测有挂起/往返代价，
        #  显式点名也不放开（要远端就老实列模型名）。本次该 provider 不注册。
        if not is_local_endpoint(base_url):
            print(
                f"[XIAOYU_PROVIDER_{upper}_MODELS=auto 只对本机 localhost 端点生效；"
                f"远端端点请显式列出模型名。{name} 本次未注册]",
                file=sys.stderr,
            )
            return None
        models = _discover_models(base_url, key, f"XIAOYU_PROVIDER_{upper}", headers=headers)
        if not models:
            #  探测失败/空：跳过而非退化成通配（通配会劫持网关）
            return None
    else:
        models = tuple(item.strip() for item in raw_models.split(",") if item.strip())
    #  未内置的厂商若说的不是 chat，用 PROTOCOL=responses / PROTOCOL=anthropic
    #  自救（后者也是日后 Bedrock Mantle 一类"Claude 只挂原生协议"端点的逃生舱），
    #  不必等我们补 preset。env 这一档是按家开关（要按型号区分就该来提 preset）
    protocol = os.environ.get(f"{_GENERIC_PREFIX}{upper}_PROTOCOL", "").strip().lower()
    speaks_responses = (WILDCARD,) if protocol == RESPONSES else ()
    speaks_anthropic = (WILDCARD,) if protocol == ANTHROPIC else ()
    #  VISION=* 整家、或逗号分隔点名。默认空 = 不发图（见 Registry.sees_images 的 fail-closed）
    raw_vision = os.environ.get(f"{_GENERIC_PREFIX}{upper}_VISION", "")
    vision = tuple(item.strip() for item in raw_vision.split(",") if item.strip())
    #  TOOLS=text：端点不会 function calling（本地小模型 / 老端点），工具调用改走
    #  文本协议（textcalls.py）。默认 native。与 PROTOCOL 正交，可以同时设
    tool_mode = os.environ.get(f"{_GENERIC_PREFIX}{upper}_TOOLS", "").strip().lower()
    text_tools = (WILDCARD,) if tool_mode == TEXT_TOOLS else ()
    #  SIGNATURES=* 整家、或逗号分隔点名：工具调用重放必须带 thought_signature 的
    #  型号（自建 Gemini 兼容端点用，见 responses.restore_tool_extras）
    raw_sign = os.environ.get(f"{_GENERIC_PREFIX}{upper}_SIGNATURES", "")
    signatures = tuple(item.strip() for item in raw_sign.split(",") if item.strip())
    if signatures and protocol in (RESPONSES, ANTHROPIC):
        #  签名的捕获/还原只存在于 chat 一路（Gemini 只有 OpenAI 兼容层；
        #  Responses/Anthropic 的分片结构没有 extra_content 的位置）。不出声
        #  地收下等于让用户拿着一个不生效的开关去排查每轮 400——出声丢弃
        print(
            f"[XIAOYU_PROVIDER_{upper}_SIGNATURES 只在 chat 协议生效"
            f"（当前 PROTOCOL={protocol}），已忽略]",
            file=sys.stderr,
        )
        signatures = ()
    return Provider(
        name,
        base_url,
        key,
        models,
        f"直连 {name}",
        speaks_responses,
        vision,
        speaks_anthropic,
        text_tools,
        signatures,
        headers=headers,
    )
