"""awsauth.SigV4Auth：给 OpenAI SDK 的请求补 AWS 签名。不出网。"""

from __future__ import annotations

import importlib.util
import unittest
from unittest import mock

import httpx2

from xiaoyu.awsauth import SigV4Auth
from xiaoyu.config import MissingConfig
from xiaoyu.responses import covers

HINT = "需要可选依赖：pip install 'xiaoyu-agent[bedrock]'"


def _send(auth: SigV4Auth) -> httpx2.Request:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={})

    with httpx2.Client(transport=httpx2.MockTransport(handler), auth=auth) as client:
        client.post(
            "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/responses",
            json={"input": "中文"},
            headers={"Authorization": "Bearer aws-iam"},
        )
    return seen[0]


class TestSigV4Auth(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("botocore"), "未安装可选 botocore")
    def test_lazy_auth_signs_for_the_given_service_and_drops_placeholder_bearer(self) -> None:
        from botocore.credentials import Credentials

        with mock.patch("botocore.session.get_session") as session:
            session.return_value.get_credentials.return_value = Credentials("test-access", "test-secret", "test-session")
            auth = SigV4Auth("us-east-1", "bedrock", extra_hint=HINT, eager=False)
            session.assert_not_called()
            request = _send(auth)
        header = request.headers["Authorization"]
        self.assertTrue(header.startswith("AWS4-HMAC-SHA256 "))
        self.assertIn("Credential=test-access/", header)
        self.assertIn("/us-east-1/bedrock/aws4_request", header)
        self.assertEqual(request.headers["X-Amz-Security-Token"], "test-session")
        self.assertNotIn("aws-iam", header)

    @unittest.skipUnless(importlib.util.find_spec("botocore"), "未安装可选 botocore")
    def test_missing_credentials_surface_on_first_request_when_lazy(self) -> None:
        with mock.patch("botocore.session.get_session") as session:
            session.return_value.get_credentials.return_value = None
            auth = SigV4Auth("us-east-1", "bedrock", extra_hint=HINT, eager=False)
            with self.assertRaisesRegex(MissingConfig, "未找到 AWS 凭证"):
                _send(auth)
            with self.assertRaisesRegex(MissingConfig, "未找到 AWS 凭证"):
                SigV4Auth("us-east-1", "bedrock", extra_hint=HINT)

    def test_missing_botocore_reports_the_install_hint(self) -> None:
        with mock.patch("importlib.util.find_spec", return_value=None):
            with self.assertRaisesRegex(MissingConfig, r"xiaoyu-agent\[bedrock\]"):
                SigV4Auth("us-east-1", "bedrock", extra_hint=HINT)


class TestModelPatterns(unittest.TestCase):
    def test_exact_wildcard_and_glob(self) -> None:
        self.assertTrue(covers(("*",), "anything"))
        self.assertTrue(covers(("a", "b"), "b"))
        self.assertFalse(covers(("a", "b"), "ab"))
        self.assertFalse(covers((), "a"))
        pattern = ("*anthropic.*",)
        self.assertTrue(covers(pattern, "global.anthropic.claude-opus-5-5"))
        self.assertTrue(covers(pattern, "arn:aws:bedrock:us-east-1:1:inference-profile/us.anthropic.claude-opus-5-5"))
        self.assertFalse(covers(pattern, "global.amazon.ergo-1.0"))
        self.assertFalse(covers(pattern, "claude-opus-5-5"))

    def test_plain_names_are_never_treated_as_patterns(self) -> None:
        """不带 * 的名字只做精确比对：型号名里的 ? [ ] 不能被当成通配。"""
        self.assertFalse(covers(("model-[v1]",), "model-v"))
        self.assertTrue(covers(("model-[v1]",), "model-[v1]"))
        self.assertFalse(covers(("Model-*",), "model-x"), "大小写敏感")


if __name__ == "__main__":
    unittest.main()
