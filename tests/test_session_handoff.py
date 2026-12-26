"""真实写者进程从 wire 换到一次性 CLI；断言模型所见，而非只检查锁文件。"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from tests.test_e2e_wire import WireCase


# 只在接手方的子进程里旁录请求；不扩展线上快照格式或 CLI 接口。
_RECORDING_CLI = """
import json, sys
from xiaoyu.__main__ import main
from xiaoyu.scripted import ScriptedClient

create = ScriptedClient._create
def record(client, **request):
    with open(sys.argv[1], 'a', encoding='utf-8') as out:
        print(json.dumps(request['messages'], ensure_ascii=False), file=out)
    return create(client, **request)

ScriptedClient._create = record
raise SystemExit(main(sys.argv[2:]))
"""


class SessionHandoffTest(WireCase):
    def test_contender_only_sends_after_release_with_exact_history(self):
        session_args = ["--session-id", "writer-handoff"]
        wire = self.start_wire("text: 首轮答复\n", session_args)
        wire.send({"jsonrpc": "2.0", "id": "first", "method": "prompt",
                   "params": {"text": "首轮提问"}})
        first, _ = wire.read_until(self.is_response("first"))
        self.assertEqual(first["result"]["result"], "首轮答复")

        capture = Path(self.tmp) / "requests.jsonl"
        capture.touch()
        env = self.scripted_env("text: 接手续写完成\n")

        def attempt(prompt):
            return subprocess.run(
                [sys.executable, "-P", "-c", _RECORDING_CLI, str(capture),
                 *session_args, "--workspace", str(self.workspace), prompt],
                cwd=self.tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=60,
            )

        refused = attempt("不该进历史的提问")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("另一个进程", refused.stderr)
        self.assertEqual(capture.read_bytes(), b"")

        wire.proc.stdin.close()  # EOF 让原写者正常退出，而非强行解锁。
        self.assertEqual(wire.wait(timeout=30), 0, wire.stderr_tail())
        accepted = attempt("接手后的提问")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        requests = capture.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(requests), 1)
        messages = json.loads(requests[0])
        self.assertNotIn("不该进历史的提问", requests[0])
        # 恢复时允许附加环境说明；其余对话必须逐条一致，不能漏、重或乱序。
        from xiaoyu.world_state import is_world_state_note

        dialogue = [(m["role"], m["content"]) for m in messages
                    if m["role"] != "system" and not (
                        m["role"] == "user" and is_world_state_note(m["content"]))]
        self.assertEqual(dialogue, [("user", "首轮提问"), ("assistant", "首轮答复"),
                                    ("user", "接手后的提问")])
