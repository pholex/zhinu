"""AWS SigV4 签名：给走 OpenAI SDK 的 AWS 端点用的 httpx Auth。

Bedrock 的两个 OpenAI 兼容端点（bedrock-runtime 的 /openai/v1、Bedrock Mantle）
只走 AWS 凭证链，但 OpenAI SDK 只会发 Bearer 头——签名在这里补上。不新增运行期
依赖：botocore 来自可选的 [bedrock]，缺包或没有凭证时用一句能照着做的话报出来。
"""

from __future__ import annotations

import importlib.util
from typing import Any

import httpx2

from .config import MissingConfig

NO_CREDENTIALS_HINT = "未找到 AWS 凭证；请配置 AWS 凭证链（环境变量 / profile / SSO / 执行角色）。"


class SigV4Auth(httpx2.Auth):
    """按 (service, region) 给每个请求签名。

    `eager=True` 在构造时就取凭证链，缺包 / 没凭证当场报；`eager=False` 推迟到
    第一个请求——主对话的 client 在解析路由时就会构造，那一刻没有凭证不该炸
    （是否真有凭证，要到真正出网才需要知道）。
    """

    requires_request_body = True

    def __init__(self, region: str, service: str, *, extra_hint: str, eager: bool = True):
        self.region = region
        self.service = service
        self._extra_hint = extra_hint
        self.credentials: Any = None
        if eager:
            self._resolve()

    def _resolve(self) -> Any:
        if self.credentials is None:
            if importlib.util.find_spec("botocore") is None:
                raise MissingConfig(self._extra_hint)
            from botocore.session import get_session

            self.credentials = get_session().get_credentials()
            if self.credentials is None:
                raise MissingConfig(NO_CREDENTIALS_HINT)
        return self.credentials

    def auth_flow(self, request):
        credentials = self._resolve()
        from botocore.auth import SigV4Auth as _Signer
        from botocore.awsrequest import AWSRequest

        #  OpenAI SDK 的占位 Bearer 头不能进入签名；临时凭证逐次冻结以支持自动刷新。
        request.headers.pop("Authorization", None)
        signed = AWSRequest(method=request.method, url=str(request.url),
                            data=request.content, headers=dict(request.headers))
        _Signer(credentials.get_frozen_credentials(), self.service, self.region).add_auth(signed)
        request.headers.update(dict(signed.headers))
        yield request
