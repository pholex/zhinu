"""按本机小羽的配置解析型号：宿主显式调用才读，读完不留痕。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/xiaoyu-agent-sdk/src"))

from xiaoyu_agent_sdk import ConfigurationError, ModelOptions, local_model

GATEWAY_URL = "https://gateway.example/v1"
BASE = f"""
OPENAI_API_KEY=fixture-openai
XIAOYU_BASE_URL={GATEWAY_URL}
XIAOYU_API_KEY=fixture-gateway
XIAOYU_PROVIDER_RELAY_BASE_URL=https://relay.example/v1
XIAOYU_PROVIDER_RELAY_API_KEY=fixture-relay
XIAOYU_PROVIDER_RELAY_MODELS=relay-model
XIAOYU_PROVIDER_RELAY_PROTOCOL=anthropic
XIAOYU_PROVIDER_RELAY_VISION=*
"""


class LocalModelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        #  不打桩会真的去翻本机钥匙串：慢，且开发机上有 key 时结果不确定
        keychain = mock.patch("xiaoyu.config._read_from_keychain", return_value=None)
        keychain.start()
        self.addCleanup(keychain.stop)
        environment = mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def env(self, text=BASE):
        path = self.directory / ".env"
        path.write_text(text, encoding="utf-8")
        return path

    def test_builtin_provider_wins_over_the_gateway(self):
        """照 .env 的网关地址自己拼是错的：内置直连排在前面，端点、密钥、协议都不同。"""
        model = local_model("gpt-6.3-astra", env_file=self.env())
        self.assertIsInstance(model, ModelOptions)
        self.assertEqual((model.model, model.base_url, model.api_key, model.protocol),
                         ("gpt-6.3-astra", "https://api.openai.com/v1", "fixture-openai", "responses"))
        self.assertTrue(model.vision)

    def test_works_where_the_home_directory_cannot_be_derived(self):
        """Windows 服务账户、被清空的环境、无 passwd 条目的容器 UID：照样按给定文件解析。"""
        with mock.patch("pathlib.Path.home", side_effect=RuntimeError("Could not determine home directory")):
            model = local_model("some-gateway-model", env_file=self.env())
        self.assertEqual((model.base_url, model.api_key), (GATEWAY_URL, "fixture-gateway"))

    def test_unlisted_model_goes_to_the_gateway_as_chat(self):
        model = local_model("some-gateway-model", env_file=self.env())
        self.assertEqual((model.base_url, model.api_key, model.protocol, model.vision),
                         (GATEWAY_URL, "fixture-gateway", "chat", False))

    def test_provider_prefix_pins_the_route(self):
        model = local_model("gateway/gpt-6.3-astra", env_file=self.env())
        self.assertEqual((model.model, model.base_url, model.api_key),
                         ("gpt-6.3-astra", GATEWAY_URL, "fixture-gateway"))

    def test_generic_provider_protocol_and_vision(self):
        model = local_model("relay-model", env_file=self.env())
        self.assertEqual((model.base_url, model.api_key, model.protocol, model.vision),
                         ("https://relay.example/v1", "fixture-relay", "anthropic", True))

    def test_unresolvable_model_is_an_error_not_a_substitute(self):
        with self.assertRaises(ConfigurationError):
            local_model("gpt-6.3-astra", env_file=self.env("XIAOYU_MODEL=other\n"))

    def test_missing_env_file_is_an_error(self):
        with self.assertRaises(ConfigurationError):
            local_model("gpt-6.3-astra", env_file=self.directory / "absent.env")

    def test_invalid_arguments(self):
        for name in ("", "  ", None):
            with self.subTest(name=name), self.assertRaises(ConfigurationError):
                local_model(name, env_file=self.env())

    def test_process_environment_is_left_as_it_was(self):
        before = dict(os.environ)
        local_model("gpt-6.3-astra", env_file=self.env())
        self.assertEqual(dict(os.environ), before)
        with self.assertRaises(ConfigurationError):
            local_model("gpt-6.3-astra", env_file=self.env("XIAOYU_MODEL=other\n"))
        self.assertEqual(dict(os.environ), before)

    def test_real_environment_overrides_the_file(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-from-process"}):
            model = local_model("gpt-6.3-astra", env_file=self.env())
        self.assertEqual(model.api_key, "fixture-from-process")

    def test_routes_the_sdk_cannot_express_are_refused(self):
        """丢掉请求头或换一种鉴权照发，上游回的 401 不会指向这里。"""
        cases = {
            "请求头": (BASE + "XIAOYU_PROVIDER_RELAY_HEADERS=X-Site=a\n", "relay-model"),
            "文本工具协议": (BASE + "XIAOYU_PROVIDER_RELAY_TOOLS=text\n", "relay-model"),
        }
        for label, (text, name) in cases.items():
            with self.subTest(label), self.assertRaises(ConfigurationError) as raised:
                local_model(name, env_file=self.env(text))
            self.assertNotIn("fixture", str(raised.exception))

    def test_result_never_shows_the_key(self):
        self.assertNotIn("fixture-openai", repr(local_model("gpt-6.3-astra", env_file=self.env())))


if __name__ == "__main__":
    unittest.main()
