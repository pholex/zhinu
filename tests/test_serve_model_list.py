"""serve 的模型清单与建会话时的模型名校验。不打网络。

客户端（侧栏、编排器）要给用户一个可选的模型列表，并且写错名字应当在建会话
那一刻就知道，而不是等第一轮对话失败。
"""

from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

from tests import test_serve
from tests.test_serve import HAS_FASTAPI, ServeCase

#  假 key 用拼接写法：字面量会被提交检查当成真密钥拒掉
FAKE_KEY = "sk-" + "unit-test-only"


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class DeclaredModelsTest(ServeCase):
    """只注册一家直连：清单可枚举，清单外的名字没有路由。"""

    def start(self, script: str = "", **cfg_extra: Any):
        isolated = test_serve._isolated_env

        def direct_only(tmp, script_path):
            return {
                **isolated(tmp, script_path),
                #  关掉独占的测试桩，换成一家声明了模型清单的直连；建会话与列清单都不发请求
                "XIAOYU_SCRIPTED_SCRIPTS": "",
                "XIAOYU_PROVIDERS": "deepseek",
                "DEEPSEEK_API_KEY": FAKE_KEY,
                "XIAOYU_MODEL": "deepseek-flash",
                "XIAOYU_BASE_URL": "",
            }

        with mock.patch.object(test_serve, "_isolated_env", direct_only):
            return super().start(script, **cfg_extra)

    def test_lists_declared_models_with_their_provider(self):
        client = self.start()
        response = client.get("/models")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["default"], "deepseek-flash")
        self.assertFalse(body["accepts_any"])
        ids = [item["id"] for item in body["models"]]
        self.assertIn("deepseek-flash", ids)
        self.assertEqual({item["provider"] for item in body["models"]}, {"deepseek"})
        self.assertTrue(all(item["provider_label"] for item in body["models"]))

    def test_unknown_model_is_refused_when_the_session_is_created(self):
        client = self.start()
        response = client.post("/session", json={"model": "no-such-model"})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("no-such-model", response.json()["detail"])
        self.assertEqual(client.get("/session").json()["sessions"], [], "被拒的请求不该留下会话")

    def test_listed_model_and_default_still_create_sessions(self):
        client = self.start()
        listed = client.get("/models").json()["models"][-1]["id"]
        response = client.post("/session", json={"model": listed})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], listed)
        self.assertEqual(client.post("/session", json={}).status_code, 200)


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class WildcardModelsTest(ServeCase):
    """通配端点（这里是测试桩）接得住任何名字：清单列不全，名字照旧放行。"""

    def test_wildcard_endpoint_reports_accepts_any(self):
        client = self.start("text: 无所谓\n")
        body = client.get("/models").json()
        self.assertTrue(body["accepts_any"])
        self.assertEqual(body["models"], [])
        self.assertTrue(body["default"])

    def test_default_follows_the_service_model_override(self):
        client = self.start("text: 无所谓\n", model="picked-at-startup")
        self.assertEqual(client.get("/models").json()["default"], "picked-at-startup")

    def test_any_name_is_accepted_behind_a_wildcard_endpoint(self):
        self.start("text: 无所谓\n")
        self.new_session(model="whatever-the-gateway-serves")


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class SessionChoiceSurvivesRestartTest(ServeCase):
    """建会话时点名的模型与模式属于这个会话：服务重启后接回来的还是它们，不是服务默认值。"""

    def test_model_and_mode_given_at_creation_come_back_after_restart(self):
        from pathlib import Path

        state = Path(self.tmp) / "state"
        self.start("text: 无所谓\n", state_dir=state)
        chosen = self.new_session(model="picked-for-this-session", mode="auto")
        plain = self.new_session()
        before = self.client.get(f"/session/{chosen}").json()
        self.assertEqual((before["model"], before["mode"]), ("picked-for-this-session", "auto"))
        default_model = self.client.get(f"/session/{plain}").json()["model"]

        self.client.__exit__(None, None, None)
        self.start("text: 无所谓\n", state_dir=state)
        after = self.client.get(f"/session/{chosen}").json()
        self.assertEqual(after["detail"], "recovered")
        self.assertEqual((after["model"], after["mode"]), ("picked-for-this-session", "auto"))
        #  没点名的会话照旧跟服务默认值
        untouched = self.client.get(f"/session/{plain}").json()
        self.assertEqual((untouched["model"], untouched["mode"]), (default_model, "default"))
        self.assertIsNone(after["agent"], "记下模型不等于引用了 agent 对象")


@unittest.skipUnless(HAS_FASTAPI, "需要可选额外 [serve]（fastapi + uvicorn）")
class ModelListTokenTest(ServeCase):
    token = "t-" + "unit"

    def test_listing_requires_the_token(self):
        client = self.start("text: 无所谓\n")
        self.assertEqual(client.get("/models").status_code, 401)
        self.assertEqual(client.get("/models", headers=self.headers()).status_code, 200)


if __name__ == "__main__":
    unittest.main()
