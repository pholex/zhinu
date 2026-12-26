"""羽瞳主循环的离线测试：假的辅助进程、照稿念的模型，不碰屏幕也不打网络。

    .venv/bin/python -P labs/live/tests/test_live.py
"""
from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import commands  # noqa: E402
import gate  # noqa: E402
import review  # noqa: E402
import safety  # noqa: E402
from brain import Brain  # noqa: E402

TREE = """window "聊天"
  [1] textField "搜索" (focused,editable) @100,20
  [2] button "发送" @300,400
  [3] button "取消发送" @360,400
  [4] secureTextField "密码" @100,80
  [5] textArea "正文" (editable) @200,200
  [6] button "加粗" @40,60"""


class FakeError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class FakeService:
    def __init__(self, tree: str = TREE, frames: list[int] | None = None, fail: dict[str, FakeError] | None = None):
        self.tree = tree
        self.calls: list[tuple[str, dict]] = []
        #  每次 fingerprint 给出的灰度值（整张同一个值）；用完停在最后一个
        self.frames = frames or [10]
        self.fail = fail or {}
        #  窗口在屏幕上的位置；默认不给，和辅助进程取不到时一样
        self.window: dict = {}

    def call(self, method: str, **params):
        self.calls.append((method, params))
        if method == "get_state":
            result = {"app": {"name": "聊天", "id": "x.chat"}, "window": {"title": "聊天", **self.window},
                      "space": {"width": 400, "height": 500}, "tree": self.tree}
            if params.get("screenshot"):
                result["screenshot"] = {"png_base64": "AAAA", "width": 400, "height": 500}
            return result
        if method == "fingerprint":
            value = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
            return {"gray_base64": base64.b64encode(bytes([value]) * 64).decode()}
        if method == "get_screen":
            return {"screenshot": {"png_base64": "BBBB", "width": 1600, "height": 900}, "hidden_apps": 1,
                    "windows": [{"app": "邮件", "id": "x.mail", "title": "收件箱", "x": 0, "y": 30, "width": 800, "height": 600}]}
        if method == "list_apps":
            return {"apps": [{"id": "x.chat", "name": "聊天"}, {"id": "x.mail", "name": "邮件"}]}
        if method == "perform":
            kind = params["action"]["kind"]
            if kind in self.fail:
                raise self.fail[kind]
            return {"note": ""}
        raise FakeError(-32601, f"未知方法 {method}")

    def performed(self) -> list[dict]:
        #  切到前台不算"动了界面"：每件事开头都会切一次
        return [params["action"] for method, params in self.calls if method == "perform" and params["action"]["kind"] != "activate"]


class FakeFront:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.said: list[str] = []
        self.asked: list[str] = []
        self.finished: tuple[str, str] | None = None
        self.pointed: list[tuple[float, float]] = []
        self.gestures: list[str] = []
        self.marked: list[tuple[float, float, str]] = []
        self.drawn: list[tuple] = []

    def draw(self, shape, start, end, text) -> None:
        self.drawn.append((shape, start, end, text))

    def status(self, text: str) -> None:
        pass

    def point(self, x: float, y: float) -> None:
        self.pointed.append((x, y))

    def nudge(self, direction: str) -> None:
        self.gestures.append("nudge " + direction)

    def pulse(self) -> None:
        self.gestures.append("pulse")

    def mark(self, x: float, y: float, text: str) -> None:
        self.marked.append((x, y, text))

    def say(self, text: str) -> None:
        self.said.append(text)

    def finish(self, text: str, kind: str) -> None:
        self.finished = (kind, text)

    def confirm(self, text: str, hold: bool = False) -> bool:
        self.asked.append(text)
        self.held = hold
        return self.allow


def scripted(*replies: str):
    """每次请求吐下一段稿子，按几个字一块地流出来；记下每次收到的消息。"""
    seen: list[list[dict]] = []
    queue = list(replies)

    def complete(messages):
        seen.append([dict(message) for message in messages])
        reply = queue.pop(0)
        for start in range(0, len(reply), 5):
            yield reply[start:start + 5]

    complete.seen = seen
    return complete


def make(service: FakeService, complete, front: FakeFront | None = None, act: bool = True, **more) -> tuple[Brain, FakeFront]:
    front = front or FakeFront()
    clock = {"t": 0.0}

    def sleep(seconds: float) -> None:
        clock["t"] += seconds

    return Brain(service, complete, front, act=act, sleep=sleep, clock=lambda: clock["t"],
                 service_error=FakeError, **more), front


class PointerTest(unittest.TestCase):
    """屏幕上那枚光标：每个有落点的动作，执行前先把屏幕位置告诉前端。"""

    def test_points_at_the_screen_position_before_each_click(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        brain, front = make(service, scripted("click #6\nclick 10,20.5 空白处\nkey return\ndone 好了"))
        brain.run("加粗", "x.chat")
        #  #6 在窗口里的 40,60；按键没有落点，光标去正接着输入的搜索框（100,20）
        self.assertEqual(front.pointed, [(540.0, 140.0), (510.0, 100.5), (600.0, 100.0)])
        self.assertEqual(len(service.performed()), 3)

    def test_no_window_position_means_no_pointing_and_still_acts(self):
        service = FakeService()
        brain, front = make(service, scripted("click #6\ndone 好了"))
        brain.run("加粗", "x.chat")
        self.assertEqual(front.pointed, [])
        self.assertEqual(len(service.performed()), 1)

    def test_mark_circles_a_place_without_touching_the_interface(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        brain, front = make(service, scripted("mark #2 点这里发送\nmark 10,20\ndone 发送按钮在右下角"))
        outcome = brain.run("发送按钮在哪", "x.chat")
        self.assertEqual(front.marked, [(800.0, 480.0, "点这里发送"), (510.0, 100.0, "")])
        self.assertEqual(service.performed(), [])
        self.assertEqual(outcome.kind, "done")

    def test_mark_on_a_missing_element_is_reported_back(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        complete = scripted("mark #99 这里\ndone 找不到", "done 找不到")
        brain, front = make(service, complete)
        brain.run("在哪", "x.chat")
        self.assertEqual(front.marked, [])

    def test_rehearsal_still_shows_where_it_would_click(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        brain, front = make(service, scripted("click #6\ndone 好了"), act=False)
        brain.run("加粗", "x.chat")
        self.assertEqual(front.pointed, [(540.0, 140.0)])
        self.assertEqual(service.performed(), [])


class CommandsTest(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(commands.parse("click #12").action, {"kind": "click", "element": 12})
        self.assertEqual(commands.parse("click 340,220.5").action, {"kind": "click", "x": 340.0, "y": 220.5})
        self.assertEqual(commands.parse("double #3").action["kind"], "double_click")
        self.assertEqual(commands.parse("right #3").action["button"], "right")

    def test_type_keeps_the_whole_line(self):
        self.assertEqual(commands.parse("type #5 你好 world  ").action, {"kind": "type", "element": 5, "text": "你好 world"})
        self.assertEqual(commands.parse('type "带引号" 也照打').action["text"], '"带引号" 也照打')

    def test_scroll(self):
        self.assertEqual(commands.parse("scroll down 2 #7").action,
                         {"kind": "scroll", "direction": "down", "pages": 2.0, "element": 7})
        self.assertEqual(commands.parse("scroll up").action, {"kind": "scroll", "direction": "up"})

    def test_rejects_what_it_cannot_read(self):
        for line in ("jump #1", "click 按钮", "key cmd + s", "scroll sideways", "type", "say"):
            with self.assertRaises(commands.ParseError, msg=line):
                commands.parse(line)

    def test_blank_and_fences_are_skipped(self):
        for line in ("", "   ", "```", "// 注释"):
            self.assertIsNone(commands.parse(line))

    def test_line_buffer_only_yields_finished_lines(self):
        buffer = commands.LineBuffer()
        self.assertEqual(buffer.feed("click #1\ncli"), ["click #1"])
        self.assertEqual(buffer.feed("ck #2"), [])
        self.assertEqual(buffer.flush(), ["click #2"])


class GateTest(unittest.TestCase):
    def run_gate(self, frames: list[bytes | None], before: bytes | None):
        clock = {"t": 0.0}
        queue = list(frames)

        def capture():
            return queue.pop(0) if len(queue) > 1 else queue[0]

        def sleep(seconds: float) -> None:
            clock["t"] += seconds

        return gate.settle(capture, before, sleep=sleep, clock=lambda: clock["t"])

    def test_unchanged_screen_settles_fast_and_reports_no_change(self):
        frame = bytes([10]) * 64
        settled = self.run_gate([frame], frame)
        self.assertEqual((settled.reason, settled.changed), ("stable", False))
        self.assertLess(settled.waited, 0.6)

    def test_waits_out_an_animation_then_reports_change(self):
        frames = [bytes([value]) * 64 for value in (10, 40, 80, 120, 120, 120)]
        settled = self.run_gate(frames, bytes([10]) * 64)
        self.assertEqual((settled.reason, settled.changed), ("stable", True))
        self.assertEqual(settled.frame, bytes([120]) * 64)

    def test_never_settling_times_out(self):
        clock = {"t": 0.0, "n": 0}

        def capture():
            clock["n"] += 1
            return bytes([clock["n"] % 200]) * 64

        def sleep(seconds: float) -> None:
            clock["t"] += seconds

        settled = gate.settle(capture, None, sleep=sleep, clock=lambda: clock["t"])
        self.assertEqual(settled.reason, "timeout")
        self.assertLessEqual(settled.waited, gate.MAX_SECONDS + gate.POLL_SECONDS)

    def test_without_fingerprint_falls_back_to_fixed_wait(self):
        settled = self.run_gate([None], None)
        self.assertEqual((settled.reason, settled.changed), ("fallback", True))
        self.assertAlmostEqual(settled.waited, gate.FALLBACK_SECONDS, places=2)

    def test_small_local_change_counts_even_when_the_mean_barely_moves(self):
        before = bytes([200]) * 5760
        after = bytearray(before)
        after[100:104] = bytes([20]) * 4  # 四个像素：显示屏上换了一个数字
        self.assertLess(gate.diff_score(before, bytes(after)), gate.CHANGED)
        settled = self.run_gate([bytes(after)], before)
        self.assertEqual((settled.reason, settled.changed), ("stable", True))

    def test_diff_score(self):
        self.assertEqual(gate.diff_score(bytes([0, 10]), bytes([10, 0])), 10.0)
        self.assertEqual(gate.diff_score(None, b"x"), 255.0)
        self.assertEqual(gate.diff_score(b"xy", b"x"), 255.0)


class SafetyTest(unittest.TestCase):
    def judge(self, line: str, tree: str = TREE) -> str:
        return safety.judge(commands.parse(line), tree).kind

    def test_risky_button_asks_but_its_back_out_does_not(self):
        self.assertEqual(self.judge("click #2"), "confirm")
        self.assertEqual(self.judge("click #3"), "allow")
        self.assertEqual(self.judge("click #6"), "allow")

    def test_password_field_is_never_typed_into(self):
        self.assertEqual(self.judge("type #4 hunter2"), "deny")
        focused = TREE.replace("(focused,editable) @100,20", "@100,20").replace('"密码" @', '"密码" (focused) @')
        self.assertEqual(self.judge("type hunter2", focused), "deny")

    def test_keys(self):
        #  退出应用、关闭窗口不是写入：有没存的东西应用自己会问
        self.assertEqual(self.judge("key Command+Q"), "allow")
        self.assertEqual(self.judge("key cmd+w"), "allow")
        self.assertEqual(self.judge("key shift+cmd+delete"), "confirm")
        self.assertEqual(self.judge("key cmd+s"), "allow")
        #  焦点在单行搜索框：回车放行；在多行正文：先问
        self.assertEqual(self.judge("key Return"), "allow")
        in_body = TREE.replace("(focused,editable) @100,20", "(editable) @100,20").replace(
            '"正文" (editable)', '"正文" (focused,editable)')
        self.assertEqual(self.judge("key Return", in_body), "confirm")

    def test_english_words_match_whole_words_only(self):
        self.assertEqual(safety.risky_name('[9] button "Send"'), "send")
        self.assertEqual(safety.risky_name('[9] button "Resend code"'), "")
        self.assertEqual(safety.risky_name('[9] button "Postpone"'), "")


class BrainTest(unittest.TestCase):
    def test_executes_lines_as_they_arrive_and_finishes(self):
        service = FakeService(frames=[10, 10, 90, 90, 90])
        complete = scripted("say 好的\nclick #6\nlook\n", "done 已加粗")
        brain, front = make(service, complete)
        outcome = brain.run("把这段加粗", "聊天")
        self.assertEqual((outcome.kind, outcome.text), ("done", "已加粗"))
        self.assertEqual(service.performed(), [{"kind": "click", "element": 6}])
        self.assertEqual(front.said, ["好的"])
        self.assertEqual(outcome.rounds, 2)
        #  第二轮看到的是执行回执 + 新界面，旧截图已经略去
        second = complete.seen[1]
        self.assertEqual(second[2], {"role": "assistant", "content": "say 好的\nclick #6\nlook"})
        self.assertIsInstance(second[3]["content"], list)
        self.assertIsInstance(second[1]["content"], str)
        self.assertIn("截图已略去", second[1]["content"])

    def test_unchanged_screen_sends_no_new_screenshot_and_says_so(self):
        service = FakeService(frames=[10])
        complete = scripted("click #6\n", "done 点了但没反应")
        brain, _ = make(service, complete)
        brain.run("加粗", "聊天")
        shots = [params["screenshot"] for method, params in service.calls if method == "get_state"]
        self.assertEqual(shots, [True, False])
        self.assertIn("画面没有变化", complete.seen[1][3]["content"])

    def test_tree_change_without_visible_change_is_not_called_unchanged(self):
        service = FakeService(frames=[10])
        complete = scripted("click #6\n", "done 好")
        brain, _ = make(service, complete)
        original = service.call

        def call(method, **params):
            result = original(method, **params)
            if method == "perform" and params["action"]["kind"] != "activate":
                service.tree = TREE.replace('"加粗" @40,60', '"加粗" (selected) @40,60')
            return result

        service.call = call
        brain.run("加粗", "聊天")
        note = complete.seen[1][3]["content"]
        self.assertNotIn("画面没有变化", note)
        self.assertIn("selected", note)

    def test_dry_run_performs_nothing(self):
        service = FakeService()
        brain, _ = make(service, scripted("click #6\ntype #5 你好\n", "done 演练完"), act=False)
        outcome = brain.run("试试", "聊天")
        self.assertEqual(service.performed(), [])
        self.assertEqual(outcome.actions, 2)

    def test_risky_click_needs_the_user_and_stops_when_refused(self):
        service = FakeService()
        brain, front = make(service, scripted("click #2\nclick #6\n"), FakeFront(allow=False))
        outcome = brain.run("处理一下", "聊天")
        self.assertEqual(outcome.kind, "ask")
        self.assertEqual(service.performed(), [])
        self.assertEqual(len(front.asked), 1)

    def test_risky_click_runs_once_allowed(self):
        service = FakeService()
        brain, front = make(service, scripted("click #2\ndone 发了\n"), FakeFront(allow=True))
        self.assertEqual(brain.run("发出去", "聊天").kind, "done")
        self.assertEqual(service.performed(), [{"kind": "click", "element": 2}])

    def test_password_typing_is_refused_and_reported_to_the_model(self):
        service = FakeService()
        complete = scripted("type #4 hunter2\nclick #6\n", "done 好")
        brain, _ = make(service, complete)
        brain.run("登录", "聊天")
        #  被拦的那行之后本轮不再往下执行；理由回给模型
        self.assertEqual(service.performed(), [])
        self.assertIn("密码", complete.seen[1][3]["content"][0]["text"] if isinstance(
            complete.seen[1][3]["content"], list) else complete.seen[1][3]["content"])

    def test_user_activity_ends_the_task(self):
        service = FakeService(fail={"click": FakeError(-32012, "用户正在操作电脑")})
        brain, front = make(service, scripted("click #6\nclick #6\n"))
        outcome = brain.run("加粗", "聊天")
        self.assertEqual(outcome.kind, "user_active")
        #  只试了第一条：被拒之后不再发第二条
        self.assertEqual(len(service.performed()), 1)
        self.assertIn("先停下", front.finished[1])

    def test_unparseable_line_stops_the_batch_and_goes_back_to_the_model(self):
        service = FakeService()
        complete = scripted("我先点一下加粗\nclick #6\n", "done 好")
        brain, _ = make(service, complete)
        brain.run("加粗", "聊天")
        self.assertEqual(service.performed(), [])
        self.assertIn("没执行", str(complete.seen[1][3]["content"]))

    def test_plain_answer_needs_no_action(self):
        service = FakeService()
        brain, front = make(service, scripted("done 屏幕上是一个聊天窗口"))
        outcome = brain.run("这是什么", "聊天")
        self.assertEqual((outcome.kind, outcome.actions), ("done", 0))

    def test_switching_app_reobserves_the_new_one(self):
        service = FakeService()
        complete = scripted("app 备忘录\nclick #6\n", "done 好")
        brain, _ = make(service, complete)
        brain.run("去备忘录", "聊天")
        #  开头切到「聊天」，换应用时切到「备忘录」；换应用后面那条点击作废
        self.assertEqual([(params["app"], params["action"]["kind"]) for method, params in service.calls if method == "perform"],
                         [("聊天", "activate"), ("备忘录", "activate")])
        states = [params["app"] for method, params in service.calls if method == "get_state"]
        self.assertEqual(states, ["聊天", "备忘录"])

    def test_stop_ends_before_the_next_line(self):
        service = FakeService()
        flag = {"stop": False}
        front = FakeFront()

        def complete(messages):
            yield "click #6\n"
            flag["stop"] = True
            yield "click #6\n"

        brain = Brain(service, complete, front, act=True, stopped=lambda: flag["stop"],
                      sleep=lambda s: None, service_error=FakeError)
        outcome = brain.run("加粗", "聊天")
        self.assertEqual(outcome.kind, "stopped")
        self.assertEqual(len(service.performed()), 1)

    def test_steering_drops_the_rest_of_the_round_and_reaches_the_model(self):
        service = FakeService()
        front = FakeFront()
        seen: list[list[dict]] = []
        box: dict = {}

        def complete(messages):
            seen.append([dict(message) for message in messages])
            if len(seen) == 1:
                yield "click #6\n"
                box["brain"].steer("不对，点取消发送")
                yield "click #1\nclick #5\n"
            else:
                yield "click #3\ndone 好了\n"

        box["brain"] = Brain(service, complete, front, act=True, sleep=lambda s: None, service_error=FakeError)
        outcome = box["brain"].run("加粗", "聊天")
        self.assertEqual(outcome.kind, "done")
        #  插话之后那两条没有执行；模型在下一轮看到了这句话
        self.assertEqual([action["element"] for action in service.performed()], [6, 3])
        last = seen[1][-1]["content"]
        text = last if isinstance(last, str) else last[0]["text"]
        self.assertIn("用户中途插话：不对，点取消发送", text)
        self.assertNotIn("click #1", seen[1][-2]["content"])

    def test_hold_pauses_until_released(self):
        service = FakeService()
        waits = {"n": 0}
        box: dict = {}

        def sleep(seconds: float) -> None:
            waits["n"] += 1
            if waits["n"] == 5:
                box["brain"].release()

        def complete(messages):
            box["brain"].hold()
            yield "click #6\ndone 好了\n"

        box["brain"] = Brain(service, complete, FakeFront(), act=False, sleep=sleep, service_error=FakeError)
        outcome = box["brain"].run("加粗", "聊天")
        self.assertEqual(outcome.kind, "done")
        self.assertGreaterEqual(waits["n"], 5)

    def test_user_activity_right_after_steering_is_retried_not_treated_as_yielding(self):
        service = FakeService()
        state = {"left": 2}
        original = service.call

        def call(method, **params):
            if method == "perform" and state["left"] > 0:
                state["left"] -= 1
                service.calls.append((method, params))
                raise FakeError(-32012, "用户正在操作电脑")
            return original(method, **params)

        service.call = call
        brain = Brain(service, scripted("click #6\ndone 好了\n"), FakeFront(), act=True,
                      sleep=lambda s: None, service_error=FakeError)
        brain.release()
        outcome = brain.run("加粗", "聊天")
        self.assertEqual(outcome.kind, "done")

    def test_next_task_is_told_what_was_done_before(self):
        service = FakeService()
        complete = scripted("click #6\ndone 加粗了\n", "done 好\n")
        brain, _ = make(service, complete)
        brain.run("把字加粗", "聊天")
        brain.note("用户直接让按键：left")
        brain.run("把那个去掉", "聊天")
        first = complete.seen[1][1]["content"]
        text = first if isinstance(first, str) else first[0]["text"]
        self.assertIn("用户说「把字加粗」", text)
        self.assertIn("click #6", text)
        self.assertIn("用户直接让按键：left", text)
        self.assertIn("用户说：把那个去掉", text)
        brain.forget()
        self.assertEqual(brain.recall(), "")

    def test_runaway_model_is_capped(self):
        service = FakeService()
        brain, _ = make(service, scripted(*["look\n"] * 20))
        self.assertEqual(brain.run("转圈", "聊天").kind, "rounds")


class ReachTest(unittest.TestCase):
    """拖拽、悬停、看整个屏幕、在屏幕上画框和箭头。"""

    def test_drag_resolves_both_ends_to_window_coordinates(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        brain, front = make(service, scripted("drag #6 250,300\ndone 好了"))
        brain.run("拖过去", "x.chat")
        self.assertEqual(service.performed(), [{"kind": "drag", "from_x": 40.0, "from_y": 60.0, "to_x": 250.0, "to_y": 300.0}])
        #  光标先到起点，拖完跟到终点
        self.assertEqual(front.pointed, [(540.0, 140.0), (750.0, 380.0)])

    def test_drag_onto_a_risky_element_asks_first(self):
        service = FakeService()
        front = FakeFront(allow=False)
        brain, _ = make(service, scripted("drag #6 #2"), front=front)
        self.assertEqual(brain.run("把它拖过去", "x.chat").kind, "ask")
        self.assertEqual(service.performed(), [])

    def test_hover_on_an_element_becomes_its_centre(self):
        service = FakeService()
        brain, _ = make(service, scripted("hover #6\nlook", "done 看到提示了"))
        brain.run("停在加粗上", "x.chat")
        self.assertEqual(service.performed(), [{"kind": "hover", "x": 40.0, "y": 60.0}])

    def test_screen_shows_the_whole_screen_to_the_model_next_round(self):
        service = FakeService()
        complete = scripted("screen", "done 还开着邮件")
        brain, _ = make(service, complete)
        brain.run("我都开着什么", "x.chat")
        self.assertEqual(service.performed(), [])
        texts = [part["text"] for message in complete.seen[1] if isinstance(message["content"], list)
                 for part in message["content"] if part["type"] == "text"]
        joined = "\n".join(texts)
        self.assertIn("邮件「收件箱」", joined)
        self.assertIn("1 个受保护的应用", joined)

    def test_box_and_arrow_draw_in_screen_coordinates_without_acting(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        brain, front = make(service, scripted("box 10,20 110,220 这一块\narrow #6 #2\ndone 标出来了"))
        brain.run("哪一块", "x.chat")
        self.assertEqual(front.drawn, [("box", (510.0, 100.0), (610.0, 300.0), "这一块"),
                                       ("arrow", (540.0, 140.0), (800.0, 480.0), "")])
        self.assertEqual(service.performed(), [])

    def test_own_cursor_tells_the_helper_not_to_draw_its_own(self):
        service = FakeService()
        brain, _ = make(service, scripted("click #6\ndone 好了"), own_cursor=True)
        brain.run("加粗", "x.chat")
        self.assertEqual([params.get("cursor") for method, params in service.calls
                          if method == "perform" and params["action"]["kind"] != "activate"], [False])


class FrontTest(unittest.TestCase):
    """替用户做的事发生在他眼前：要操作的应用先切到前台。"""

    def activations(self, service):
        return [params["app"] for method, params in service.calls if method == "perform" and params["action"]["kind"] == "activate"]

    def test_the_target_app_comes_to_the_front_before_it_is_read(self):
        service = FakeService()
        brain, _ = make(service, scripted("click #6\ndone 好了"))
        brain.run("加粗", "x.chat")
        self.assertEqual(self.activations(service), ["x.chat"])
        self.assertEqual([method for method, _ in service.calls][:2], ["perform", "get_state"])

    def test_dry_run_does_not_switch_apps(self):
        service = FakeService()
        brain, _ = make(service, scripted("click #6\ndone 好了"), act=False)
        brain.run("加粗", "x.chat")
        self.assertEqual(self.activations(service), [])

    def test_when_the_user_is_busy_it_tries_again_before_acting(self):
        service = FakeService(fail={"activate": FakeError(-32012, "用户正在操作电脑")})
        brain, _ = make(service, scripted("click #6\ndone 好了"))
        outcome = brain.run("加粗", "x.chat")
        #  开头切不了不算失败：照样读界面、照样动手；动手前又试了一次
        tried = [params["action"]["kind"] for method, params in service.calls if method == "perform"]
        self.assertEqual(tried, ["activate", "activate", "click"])
        self.assertEqual(outcome.kind, "done")


class WholeScreenTest(unittest.TestCase):
    """她看的是屏幕，不只是一个应用：开头给整屏，之后每轮给窗口清单。"""

    def parts(self, message):
        content = message["content"]
        return content if isinstance(content, list) else [{"type": "text", "text": content}]

    def test_every_task_starts_with_the_whole_screen_and_the_app(self):
        complete = scripted("done 看到了")
        brain, _ = make(FakeService(), complete, whole_screen=True)
        brain.run("这是什么", "x.chat")
        first = self.parts(complete.seen[0][1])
        self.assertEqual([part["type"] for part in first], ["text", "image_url", "text", "image_url"])
        self.assertIn("邮件「收件箱」", first[0]["text"])
        self.assertTrue(first[1]["image_url"]["url"].endswith("BBBB"))
        self.assertIn("用户说：这是什么", first[2]["text"])

    def test_later_rounds_carry_the_window_list_but_no_second_screenshot(self):
        complete = scripted("click #6\n", "done 好")
        brain, _ = make(FakeService(frames=[10, 99]), complete, whole_screen=True)
        brain.run("加粗", "x.chat")
        latest = self.parts(complete.seen[1][-1])
        self.assertIn("现在屏幕上的窗口", latest[0]["text"])
        self.assertNotIn("BBBB", str(latest))

    def test_switching_apps_brings_a_fresh_whole_screen(self):
        complete = scripted("app 邮件", "done 好")
        brain, _ = make(FakeService(), complete, whole_screen=True)
        brain.run("去邮件看看", "x.chat")
        self.assertIn("BBBB", str(self.parts(complete.seen[1][-1])))

    def test_without_the_helper_method_it_still_works(self):
        service = FakeService(fail={})
        original = service.call

        def call(method, **params):
            if method == "get_screen":
                raise FakeError(-32601, "未知方法")
            return original(method, **params)

        service.call = call
        brain, _ = make(service, scripted("done 好"), whole_screen=True)
        self.assertEqual(brain.run("这是什么", "x.chat").kind, "done")


class ToleranceTest(unittest.TestCase):
    def test_the_rules_are_only_added_when_the_switch_is_on(self):
        for tolerant in (False, True):
            complete = scripted("done 好")
            brain, _ = make(FakeService(), complete, tolerant=tolerant)
            brain.run("打开那个", "x.chat")
            self.assertEqual("读音" in complete.seen[0][0]["content"], tolerant)


class LexiconTest(unittest.TestCase):
    """用户亲口纠正过的听错记下来，下次带给模型。"""

    class Book:
        def __init__(self):
            self.kept = []

        def add(self, heard, meant):
            self.kept.append((heard, meant))

        def note(self):
            return "".join(f"纠正过：{h} → {m}。\n\n" for h, m in self.kept)

    def test_learn_records_a_correction_and_the_next_task_carries_it(self):
        book = self.Book()
        complete = scripted("learn Facebook => 飞书\ndone 记下了", "done 好")
        brain, _ = make(FakeService(), complete, tolerant=True, lexicon=book)
        brain.run("我说的是飞书", "x.chat")
        self.assertEqual(book.kept, [("Facebook", "飞书")])
        brain.run("打开 Facebook", "x.chat")
        self.assertIn("Facebook → 飞书", str(complete.seen[1][1]["content"]))

    def test_a_correction_in_mid_task_is_flagged_so_it_gets_recorded(self):
        import brain as brain_module
        for said, flagged in (("你听错了，我说的是飞书", True), ("不是 Facebook，是飞书", True), ("再往下一点", False)):
            self.assertEqual(bool(brain_module.CORRECTING.search(said)), flagged, said)

    def test_nothing_is_carried_when_the_switch_is_off(self):
        book = self.Book()
        book.add("Facebook", "飞书")
        complete = scripted("done 好")
        brain, _ = make(FakeService(), complete, lexicon=book)
        brain.run("打开 Facebook", "x.chat")
        self.assertNotIn("飞书", str(complete.seen[0][1]["content"]))

    def test_learn_needs_two_different_words(self):
        for line in ("learn 飞书", "learn 飞书 => 飞书", "learn  => 飞书"):
            with self.assertRaises(commands.ParseError):
                commands.parse(line)

    def test_the_file_survives_garbage_and_replaces_an_old_entry(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
        try:
            from live import Lexicon
        except Exception as error:  # noqa: BLE001
            self.skipTest(f"导入不了 live：{error}")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "corrections.json"
            path.write_bytes(b"\xff not json")
            book = Lexicon(path)
            self.assertEqual(book.note(), "")
            book.add("Facebook", "飞书")
            book.add("facebook", "飞书文档")
            self.assertEqual(book.pairs(), [("facebook", "飞书文档")])
            self.assertIn("facebook → 飞书文档", Lexicon(path).note())


class PointerScaleTest(unittest.TestCase):
    def test_tree_coordinates_are_scaled_back_to_screen_points(self):
        from brain import Observation
        seen = Observation("飞书", "", '  [7] button "发送" @800,497', "", False, (0.0, 34.0), "x.lark", 0.9357)
        x, y = seen.locate({"element": 7})
        self.assertAlmostEqual(x, 855.0, delta=0.5)
        self.assertAlmostEqual(y, 34 + 531.2, delta=0.5)
        self.assertEqual(Observation("a", "", "", "", False, (10.0, 20.0)).locate({"x": 5, "y": 6}), (15.0, 26.0))


class HowtoTest(unittest.TestCase):
    """用户教过的做法按应用记，下次在那个应用里带上。"""

    class Book:
        def __init__(self):
            self.kept = {}

        def add(self, identity, name, text):
            self.kept.setdefault(identity, []).append(text)

        def note(self, identity):
            return "".join(f"教过：{line}\n\n" for line in self.kept.get(identity, []))

    def test_a_taught_way_is_recorded_for_the_app_and_carried_next_time(self):
        book = self.Book()
        complete = scripted("howto 撤回消息：右键点那条消息，菜单里选「撤回」\ndone 撤回了", "done 好")
        brain, _ = make(FakeService(), complete, howtos=book)
        brain.run("撤回这个消息", "x.chat")
        self.assertEqual(book.kept, {"x.chat": ["撤回消息：右键点那条消息，菜单里选「撤回」"]})
        brain.run("再撤回一条", "x.chat")
        self.assertIn("教过：撤回消息", str(complete.seen[1][1]["content"]))

    def test_the_file_keeps_one_way_per_task_and_only_notes_that_app(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
        try:
            from live import Howtos
        except Exception as error:  # noqa: BLE001
            self.skipTest(f"导入不了 live：{error}")
        with tempfile.TemporaryDirectory() as folder:
            book = Howtos(Path(folder) / "howto.json")
            book.add("x.lark", "飞书", "撤回消息：长按那条消息")
            book.add("x.lark", "飞书", "撤回消息：右键点那条消息，菜单里选「撤回」")
            book.add("x.mail", "邮件", "归档：按 E")
            self.assertIn("右键", book.note("x.lark"))
            self.assertNotIn("长按", book.note("x.lark"))
            self.assertNotIn("归档", book.note("x.lark"))
            self.assertEqual(book.note("x.none"), "")


class YieldRetryTest(unittest.TestCase):
    """辅助进程说「用户刚碰了键盘或鼠标」：头两回等它停下再看再做，第三回才认定用户在用电脑。"""

    def service(self, times):
        service = FakeService(frames=[10, 99, 99, 99, 99])
        original, left = service.call, {"n": times}

        def call(method, **params):
            if method == "perform" and left["n"] > 0:
                left["n"] -= 1
                raise FakeError(-32012, "用户正在操作电脑（0.4 秒前移动了鼠标），还需等约 1.2 秒。这个动作没有执行")
            return original(method, **params)

        service.call = call
        return service

    def test_a_passing_twitch_is_waited_out_and_the_step_redone(self):
        complete = scripted("click #6\n", "click #6\n", "done 好")
        brain, _ = make(self.service(1), complete)
        outcome = brain.run("加粗", "x.chat")
        self.assertEqual(outcome.kind, "done")

    def test_it_gives_way_when_the_user_really_is_at_the_computer(self):
        complete = scripted("click #6\n", "click #6\n", "click #6\n", "done 好")
        brain, _ = make(self.service(9), complete)
        self.assertEqual(brain.run("加粗", "x.chat").kind, "user_active")


class BlindClickTest(unittest.TestCase):
    """界面清单里没有的位置（手机镜像、画布）：模型得写明点的是什么，把关按它写的判。"""

    def test_a_bare_coordinate_with_nothing_nearby_is_sent_back(self):
        complete = scripted("click 222,310\n", "done 好")
        brain, _ = make(FakeService(), complete)
        brain.run("看看这个", "x.chat")
        self.assertIn("写上你点的是什么", str(complete.seen[1][-1]["content"]))

    def test_the_label_is_what_gets_judged(self):
        judge = lambda line, said="": safety.judge(commands.parse(line), TREE, said).kind  # noqa: E731
        self.assertEqual(judge("click 222,310 提交订单"), "confirm")
        self.assertEqual(judge("click 222,310 立即支付"), "confirm")
        self.assertEqual(judge("click 222,310 购物车图标"), "allow")
        #  「提交订单」算花钱：说了「下单」就是说了要做；只说「提交」不等于说了要付钱
        self.assertEqual(judge("click 222,310 提交订单", "行，下单吧"), "allow")
        self.assertEqual(judge("click 222,310 提交订单", "帮我提交一下表单"), "confirm")
        self.assertEqual(judge("click 222,310 去支付", "帮我付款"), "allow")

    def test_paying_by_coordinate_must_be_clicked_through(self):
        front = FakeFront(allow=False)
        brain, _ = make(FakeService(), scripted("click 222,310 立即支付\n", "done 没付"), front=front)
        brain.run("看看这个", "x.chat")
        self.assertEqual(len(front.asked), 1)
        self.assertTrue(front.held)

    def test_a_failed_app_switch_does_not_end_the_task(self):
        service = FakeService()
        original = service.call

        def call(method, **params):
            if method == "get_state" and params.get("app") == "不存在的应用":
                raise FakeError(-32004, "找不到应用「不存在的应用」")
            return original(method, **params)

        service.call = call
        complete = scripted("app 不存在的应用\n", "done 换不过去")
        brain, _ = make(service, complete)
        outcome = brain.run("打开那个", "x.chat")
        self.assertEqual(outcome.kind, "done")
        self.assertIn("没能换到", str(complete.seen[1][-1]["content"]))


class LivelyCursorTest(unittest.TestCase):
    """滚动、按键、打字没有落点，光标也要有动静：人看得出她在哪、在干什么。"""

    def test_scrolling_and_typing_move_and_animate_the_cursor(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        brain, front = make(service, scripted("scroll down 1\nkey return\ndone 好"))
        brain.run("往下翻", "x.chat")
        #  滚动去窗口正中（400×500 的窗口），按键去正接着输入的搜索框（100,20）
        self.assertEqual(front.pointed, [(700.0, 330.0), (600.0, 100.0)])
        self.assertEqual(front.gestures, ["nudge down", "pulse"])

    def test_the_model_is_told_where_the_users_mouse_is(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        complete = scripted("done 好")
        brain, _ = make(service, complete, mouse=lambda: (620.0, 180.0))
        brain.run("这个是什么", "x.chat")
        self.assertIn("用户的鼠标指针现在在 120,100", str(complete.seen[0][-1]["content"]))
        brain, _ = make(service, complete2 := scripted("done 好"), mouse=lambda: (10.0, 10.0))
        brain.run("这个是什么", "x.chat")
        self.assertIn("不在这个窗口里", str(complete2.seen[0][-1]["content"]))

    def test_arrow_keys_nudge_and_the_model_is_told_where_its_cursor_is(self):
        service = FakeService()
        service.window = {"x": 500, "y": 80}
        complete = scripted("click #6\n", "key Left\n", "done 好")
        brain, front = make(service, complete)
        brain.run("玩一下", "x.chat")
        self.assertIn("nudge left", front.gestures)
        self.assertIn("你的光标现在在 40,60", str(complete.seen[1][-1]["content"]))


class VaultTest(unittest.TestCase):
    """钥匙串在最前面时叫她做事：等它让开，接着做的是后面那个应用；让不开就不做。"""

    def setUp(self):
        import live
        self.live = live

    def _client(self, answers):
        class Client:
            def call(self, method, **params):
                return {"apps": [{"id": answers.pop(0) if len(answers) > 1 else answers[0], "active": True}]}
        return Client()

    def test_other_apps_pass_straight_through(self):
        self.assertEqual(self.live.past_vault(self._client(["x"]), "com.google.Chrome", sleep=lambda s: None), "com.google.Chrome")

    def test_waits_for_the_vault_to_get_out_of_the_way(self):
        client = self._client(["com.apple.keychainaccess", "com.apple.Passwords", "com.google.Chrome"])
        self.assertEqual(self.live.past_vault(client, "com.apple.Passwords", sleep=lambda s: None), "com.google.Chrome")

    def test_gives_up_when_it_stays_in_front(self):
        self.assertIsNone(self.live.past_vault(self._client(["com.apple.keychainaccess"]), "com.apple.keychainaccess", sleep=lambda s: None))


class SpokenAnswerTest(unittest.TestCase):
    """同意框出来时，用户说的话能不能当回答。只认短句，拿不准就不算。"""

    def test_yes_and_no(self):
        for said in ("同意", "可以", "好的", "行", "执行吧", "嗯，可以", "OK", "yes", "确认", "继续"):
            self.assertIs(commands.spoken_answer(said), True, said)
        for said in ("不要", "取消", "别", "不行", "算了", "不同意", "不可以", "先别发", "no", "停"):
            self.assertIs(commands.spoken_answer(said), False, said)

    def test_anything_else_is_not_an_answer(self):
        for said in ("", "等一下我看看", "这是发给谁的", "可以帮我把收件人改成王总再发出去吗", "好像不太对", "好像可以", "对了还有", "这样行吗", "可以吗"):
            self.assertIsNone(commands.spoken_answer(said), said)


class WatchClientTest(unittest.TestCase):
    """把握手、浮窗通知和辅助进程调用记在同一条时间线上，不连接真实服务。"""

    def setUp(self):
        import threading
        from unittest.mock import Mock, patch
        import live

        self.events = Mock()
        self.events.send.return_value = True
        self.events.rpc.return_value = {"ok": True}
        self.error = live.computer_use.ServiceError
        self.stop = threading.Event()
        self.enterContext(patch.object(live.computer_use.Client, "_ensure", self.events.handshake))
        self.enterContext(patch.object(live.computer_use.Client, "call", self.events.rpc))
        self.enterContext(patch.object(live, "print", create=True))
        self.client = live.WatchClient(self.events, self.stop)

    def test_ring_only_around_pixel_reads(self):
        from unittest.mock import call

        self.client.switch(True, from_panel=True)
        for method, params in (("get_screen", {}), ("get_state", {}), ("get_state", {"screenshot": True}),
                               ("fingerprint", {})):
            with self.subTest(method=method, params=params):
                self.events.reset_mock()
                self.assertEqual(self.client.call(method, **params), {"ok": True})
                self.assertEqual(self.events.mock_calls, [
                    call.handshake(), call.send(type="screen_activity", value=True),
                    call.rpc(method, **params), call.send(type="screen_activity", value=False),
                ])

    def test_tree_and_ordinary_actions_do_not_light_ring(self):
        self.client.switch(True, from_panel=True)
        self.client.call("get_state", screenshot=False)
        self.events.rpc.assert_called_once_with("get_state", screenshot=False)
        self.client.switch(False, from_panel=True)
        self.client.call("list_apps")
        self.events.rpc.assert_called_with("list_apps")
        self.client.call("perform", action={"key": "Return"})
        self.events.rpc.assert_called_with("perform", action={"key": "Return"})
        self.events.send.assert_not_called()

    def test_failed_capture_turns_ring_off(self):
        from unittest.mock import call

        self.client.switch(True, from_panel=True)
        self.events.rpc.side_effect = self.error(-1, "截图失败")
        with self.assertRaisesRegex(self.error, "截图失败"):
            self.client.call("get_screen")
        self.assertEqual(self.events.send.call_args_list, [
            call(type="screen_activity", value=True), call(type="screen_activity", value=False),
        ])

    def test_disabled_or_stopped_rejects_before_handshake(self):
        for method in ("get_state", "get_screen", "fingerprint"):
            with self.subTest(method=method), self.assertRaises(self.error):
                self.client.call(method)
        with self.assertRaises(self.error):
            self.client.call("get_state", screenshot=False)
        self.client.switch(True, from_panel=True)
        self.stop.set()
        with self.assertRaises(self.error):
            self.client.call("get_screen")
        self.assertEqual(self.events.mock_calls, [])

    def test_close_or_stop_during_handshake_blocks_capture(self):
        for cancel in (lambda: self.client.switch(False, from_panel=True), self.stop.set):
            self.client.switch(True, from_panel=True)
            self.events.handshake.side_effect = cancel
            with self.assertRaises(self.error):
                self.client.call("fingerprint")
        self.assertEqual(self.events.handshake.call_count, 2)
        self.events.send.assert_not_called()
        self.events.rpc.assert_not_called()

    def test_stop_while_notifying_panel_cancels_read_and_clears_ring(self):
        from unittest.mock import call

        self.client.switch(True, from_panel=True)

        def notify(**event):
            if event["value"]:
                self.stop.set()
            return True

        self.events.send.side_effect = notify
        with self.assertRaises(self.error):
            self.client.call("get_screen")
        self.events.rpc.assert_not_called()
        self.assertEqual(self.events.send.call_args_list, [
            call(type="screen_activity", value=True), call(type="screen_activity", value=False),
        ])

    def test_failed_ring_notification_blocks_capture(self):
        self.client.switch(True, from_panel=True)
        self.events.send.return_value = False
        with self.assertRaises(self.error):
            self.client.call("get_state")
        self.events.send.assert_called_once_with(type="screen_activity", value=True)
        self.events.rpc.assert_not_called()

    def test_close_beats_late_confirmation_but_allows_new_command(self):
        self.assertTrue(self.client.switch(True, after_confirmation=True))
        self.events.send.assert_called_once_with(type="watch", on=True)
        self.events.reset_mock()
        self.stop.set()
        self.assertTrue(self.client.switch(False, from_panel=True))
        self.assertFalse(self.client.switch(True, after_confirmation=True))
        self.assertFalse(self.client.enabled)
        self.events.send.assert_not_called()
        self.assertTrue(self.client.switch(True))
        self.events.send.assert_called_once_with(type="watch", on=True)

    def test_disconnect_cannot_be_reopened(self):
        self.client.switch(True, from_panel=True)
        self.client.disconnect()
        self.assertTrue(self.stop.is_set())
        self.stop.clear()  # 即使下一轮工作清掉了 stop，旧连接也不能复活。
        self.assertFalse(self.client.switch(True, after_confirmation=True))
        self.assertFalse(self.client.switch(True, from_panel=True))
        self.assertFalse(self.client.enabled)
        with self.assertRaises(self.error):
            self.client.call("get_screen")
        self.assertEqual(self.events.mock_calls, [])


class EnglishTest(unittest.TestCase):
    """英文环境：给用户看的话换成英文，英文口令认得出；给模型的提示词不变，只多一句用什么语言回话。"""

    def setUp(self):
        import lang
        self.lang = lang
        self.addCleanup(setattr, lang, "ENGLISH", lang.ENGLISH)

    def test_text_follows_the_switch(self):
        self.lang.ENGLISH = False
        self.assertEqual(self.lang.t("好", "OK"), "好")
        self.assertNotIn("英文环境", self.lang.reply_rule())
        self.lang.ENGLISH = True
        self.assertEqual(self.lang.t("好", "OK"), "OK")
        self.assertIn("英文环境", self.lang.reply_rule())

    def test_spoken_answers_in_english(self):
        for said in ("yes", "Yes.", "yeah", "sure", "go ahead", "Go ahead please", "do it", "okay", "all right", "please do", "continue"):
            self.assertIs(commands.spoken_answer(said), True, said)
        for said in ("no", "No.", "nope", "cancel", "stop", "don't", "never mind", "no thanks", "not now"):
            self.assertIs(commands.spoken_answer(said), False, said)
        for said in ("yes but change the recipient first", "who is this going to", "okay so what does that button do", "is that fine", "sure thing but wait for me"):
            self.assertIsNone(commands.spoken_answer(said), said)

    def test_watch_switch_in_english(self):
        for said in ("turn off monitoring", "Turn off the monitoring.", "stop watching", "stop looking at my screen", "don't look at my screen", "monitoring off"):
            self.assertIs(commands.watch_command(said), False, said)
        for said in ("turn on monitoring", "Turn monitoring on", "resume monitoring", "start watching", "you can look at my screen"):
            self.assertIs(commands.watch_command(said), True, said)
        for said in ("open the monitoring app and show me last month's recordings please", "close this page", "what does monitoring mean", "turn on dark mode"):
            self.assertIsNone(commands.watch_command(said), said)

    def test_consent_reasons_are_english(self):
        tree = '[1] button "Send" @10,10'
        self.lang.ENGLISH = True
        verdict = safety.judge(commands.parse("click #1"), tree)
        self.assertEqual(verdict.kind, "confirm")
        self.assertIn("hard to undo", verdict.reason)
        self.assertEqual(verdict.key, "发出去")  # 记在哪一类下不随语言变：换语言后以前答过的同意和拒绝还认
        self.assertIn("Trash", safety.judge(commands.parse("key cmd+delete"), tree).reason)
        self.lang.ENGLISH = False
        self.assertIn("收不回来", safety.judge(commands.parse("click #1"), tree).reason)

    def test_greeting_lines_follow_the_language(self):
        import live
        self.lang.ENGLISH = True
        self.assertEqual(set(live.greetings().values()), {("Xiaoyu here.",)})
        self.lang.ENGLISH = False
        self.assertIn("小羽在呢。", live.greetings()["morning"])


    def test_bundled_greeting_skips_synthesis(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import live

        args = SimpleNamespace(model="test", review=None, realtime="test", owned=True, act=False, bundled_greeting=True)
        with patch.object(live, "make_complete", return_value=(None, "test")), \
                patch.object(live, "make_review"), patch.object(live, "make_realtime", return_value=True), \
                patch.object(live.threading, "Thread") as thread, \
                patch.object(live, "connect_panel"), patch.object(live, "serve"), patch("builtins.print"):
            self.assertEqual(live.resident(args), 0)
            thread.assert_not_called()
            args.bundled_greeting = False
            self.assertEqual(live.resident(args), 0)
            thread.assert_called_once_with(target=live.prepare_greetings, daemon=True)

    def test_greeting_cache_stays_in_the_selected_language(self):
        import tempfile
        from unittest.mock import patch
        import live

        with tempfile.TemporaryDirectory() as tmp, patch.object(live, "support_dir", return_value=Path(tmp)), \
                patch.object(live.xiaoyu, "load_dotenv"), patch.object(live.providers, "build") as registry, \
                patch.object(live.xiaoyu.Config, "from_env"):
            voice = registry.return_value.client.return_value.audio.speech.create
            voice.return_value.read.return_value = b"fixture"
            for english in (False, True, False, True):
                self.lang.ENGLISH = english
                live.prepare_greetings()
            self.assertEqual(voice.call_count, 12)
            root = Path(tmp) / "greetings"
            for folder, expected in ((root, live._HELLO), (root / "en", live._HELLO_EN)):
                self.assertEqual(len(list(folder.glob("*.wav"))), 4 * len(expected))
                self.assertEqual({f.read_text(encoding="utf-8", errors="replace") for f in folder.glob("*.txt")}, set(expected))


class MotionAssetsTest(unittest.TestCase):
    """用小文件验证双语打包规则，不依赖本机的真实影片、签名或屏幕。"""

    def setUp(self):
        import hashlib
        import importlib.util
        import tempfile

        spec = importlib.util.spec_from_file_location("live_build", Path(__file__).resolve().parents[1] / "macos/build.py")
        self.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.build)
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.base / "out"
        self.out.mkdir()
        for lang in ("", "en"):
            clips = (*self.build.WAKE_CLIPS, "first.png")
            for kind, files in (("wake", (*clips, "ready.wav", *("4k/" + name for name in clips))),
                                ("watch", self.build.WATCH_SHEETS)):
                folder = self.base / kind / lang
                lines = []
                for name in files:
                    data = (lang + "/" + name).encode()
                    item = folder / name
                    item.parent.mkdir(parents=True, exist_ok=True)
                    item.write_bytes(data)
                    lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
                (folder / "assets.sha256").write_text("\n".join(lines), encoding="utf-8")
        for icon in ("idle", "active", "off"):
            (self.base / "watch" / (icon + ".png")).write_bytes(b"shared")

    def test_both_languages_share_only_the_icons(self):
        self.build.copy_motion(self.base, self.out)
        self.build.require_motion(self.out)
        for name in ("wake/ready.wav", "wake/4k/ready.mov", "watch/open-0.png", "watch/close-5.png"):
            kind, path = name.split("/", 1)
            self.assertNotEqual((self.out / name).read_bytes(), (self.out / kind / "en" / path).read_bytes())
        self.assertTrue((self.out / "watch/active.png").exists())
        self.assertFalse((self.out / "watch/en/active.png").exists())

    def test_incomplete_english_groups_never_mix_with_chinese(self):
        (self.base / "wake/en/4k/waiting.mov").unlink()
        (self.base / "watch/en/close-4.png").unlink()
        self.build.copy_motion(self.base, self.out)
        self.assertTrue((self.out / "wake/4k/ready.mov").exists())
        self.assertTrue((self.out / "wake/en/ready.mov").exists())
        self.assertFalse((self.out / "wake/en/4k").exists())
        self.assertFalse((self.out / "watch/en/open-0.png").exists())
        with self.assertRaisesRegex(SystemExit, "watch/en"):
            self.build.require_motion(self.out)

    def test_missing_english_voice_skips_english_wake_only(self):
        (self.base / "wake/en/ready.wav").unlink()
        self.build.copy_motion(self.base, self.out)
        self.assertTrue((self.out / "wake/ready.wav").exists())
        self.assertFalse((self.out / "wake/en").exists())
        with self.assertRaisesRegex(SystemExit, "wake/en"):
            self.build.require_motion(self.out)

    def test_swapped_audio_is_rejected_by_the_language_manifest(self):
        (self.base / "wake/en/ready.wav").write_bytes((self.base / "wake/ready.wav").read_bytes())
        with self.assertRaisesRegex(SystemExit, "ready.wav"):
            self.build.copy_motion(self.base, self.out)


class WatchCommandTest(unittest.TestCase):
    def test_short_phrases_switch_screen_watching(self):
        for said in ("关闭监控", "关闭监控。", "别看屏幕了", "先别看我的屏幕", "停止监控", "监控关掉", "不要再监控了", "stop watching"):
            self.assertIs(commands.watch_command(said), False, said)
        for said in ("打开监控", "恢复监控", "可以看屏幕了", "监控打开", "开始看屏幕"):
            self.assertIs(commands.watch_command(said), True, said)

    def test_other_sentences_are_not_taken_for_the_switch(self):
        for said in ("帮我打开监控软件里上个月的录像回放看一下", "把这个页面关闭", "打开飞书", "监控是什么意思", ""):
            self.assertIsNone(commands.watch_command(said), said)


class PermitTest(unittest.TestCase):
    """头一次碰一个应用先问；没同意就不读它的界面。"""

    def test_refused_app_is_never_read(self):
        service = FakeService()
        brain, front = make(service, scripted("click #6"), permit=lambda app: False)
        outcome = brain.run("加粗", "x.chat")
        self.assertEqual(outcome.kind, "ask")
        self.assertEqual(service.calls, [])

    def test_switching_to_a_refused_app_is_reported_back(self):
        service = FakeService()
        complete = scripted("app 邮件", "done 做不了")
        brain, _ = make(service, complete, permit=lambda app: app != "邮件")
        brain.run("处理一下", "x.chat")
        self.assertEqual(service.performed(), [])
        self.assertIn("没有同意操作「邮件」", str(complete.seen[1][-1]["content"]))

    def test_app_named_in_the_request_is_not_asked_about(self):
        service = FakeService()
        brain, _ = make(service, scripted("app 邮件", "done 好了"), permit=lambda app: False if app == "邮件" else True)
        brain.run("去邮件里看看有没有新信", "x.chat")
        self.assertIn(("perform", {"app": "邮件", "action": {"kind": "activate"}}), service.calls)

    def test_switching_apps_never_asks(self):
        """打开、查看、搜索不是写入：换到哪个应用都不问，以前记下的按应用的拒绝也不再拦。"""
        import json
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
        try:
            from live import Permits
        except Exception as error:  # noqa: BLE001 - 主包不在路径上时跳过
            self.skipTest(f"导入不了 live：{error}")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "decisions.json"
            path.write_text(json.dumps({"apps": {"x.mail": {"name": "邮件", "allow": False}}, "actions": {}}))
            front = FakeFront(allow=False)
            permits = Permits(FakeService(), front, path=path)
            self.assertTrue(permits("邮件"))
            self.assertTrue(permits("聊天"))
            self.assertEqual(front.asked, [])
            permits.clear()
            self.assertEqual(permits._load(), {"apps": {}, "actions": {}})


class RememberTest(unittest.TestCase):
    """明说了要做的不问；问过的那一类记住，同意和拒绝都是。"""

    class Store(dict):
        def set(self, key, value):
            self[key] = value

    def test_what_the_user_asked_for_in_so_many_words_is_not_confirmed(self):
        service = FakeService()
        front = FakeFront(allow=False)
        brain, _ = make(service, scripted("click #2\ndone 发了"), front=front)
        self.assertEqual(brain.run("帮我把这条消息发出去", "x.chat").kind, "done")
        self.assertEqual(front.asked, [])
        self.assertEqual(len(service.performed()), 1)

    def test_a_steer_counts_as_saying_so(self):
        self.assertEqual(safety.judge(commands.parse("click #2"), TREE, "看看写得怎么样\n行，send it").kind, "allow")
        self.assertEqual(safety.judge(commands.parse("click #2"), TREE, "看看写得怎么样").kind, "confirm")
        #  说了要发，不等于说了要删
        tree = 'window "x"\n  [1] button "删除会话" @10,10'
        self.assertEqual(safety.judge(commands.parse("click #1"), tree, "把消息发出去").kind, "confirm")
        self.assertEqual(safety.judge(commands.parse("key cmd+q"), TREE, "把它关掉").kind, "allow")

    def test_password_fields_stay_off_limits_whatever_was_said(self):
        self.assertEqual(safety.judge(commands.parse("type #4 hunter2"), TREE, "把密码 hunter2 输入进去").kind, "deny")

    def test_a_yes_is_remembered_for_that_kind_of_action(self):
        store = self.Store()
        front = FakeFront()
        brain, _ = make(FakeService(), scripted("click #2\ndone 好了"), front=front, remembered=store)
        brain.run("处理一下", "x.chat")
        self.assertEqual(store, {"x.chat|发出去": True})
        again = FakeFront(allow=False)
        service = FakeService()
        brain, _ = make(service, scripted("click #2\ndone 好了"), front=again, remembered=store)
        self.assertEqual(brain.run("处理一下", "x.chat").kind, "done")
        self.assertEqual(again.asked, [])
        self.assertEqual(len(service.performed()), 1)

    def test_a_no_is_remembered_too_and_said_out_loud(self):
        store = self.Store({"x.chat|发出去": False})
        front = FakeFront()
        service = FakeService()
        brain, _ = make(service, scripted("click #2"), front=front, remembered=store)
        outcome = brain.run("处理一下", "x.chat")
        self.assertEqual((outcome.kind, front.asked, service.performed()), ("ask", [], []))
        self.assertIn("以前拒绝过", outcome.text)

    def test_an_answer_in_one_app_does_not_carry_to_another(self):
        #  在别的应用里同意过、拒绝过发送，到这个应用里照样要问
        for earlier in (True, False):
            store = self.Store({"x.mail|发出去": earlier})
            front = FakeFront(allow=False)
            brain, _ = make(FakeService(), scripted("click #2"), front=front, remembered=store)
            brain.run("处理一下", "x.chat")
            self.assertEqual(len(front.asked), 1)
            self.assertEqual(store["x.chat|发出去"], False)

    def test_no_answer_is_not_remembered(self):
        store = self.Store()
        front = FakeFront(allow=False)
        front.replied = False
        brain, _ = make(FakeService(), scripted("click #2"), front=front, remembered=store)
        brain.run("处理一下", "x.chat")
        self.assertEqual(store, {})


class SafetyReachTest(unittest.TestCase):
    def test_coordinate_click_near_a_risky_element_asks(self):
        verdict = safety.judge(commands.parse("click 305,395"), TREE)
        self.assertEqual(verdict.kind, "confirm")
        self.assertEqual(safety.judge(commands.parse("click 150,300"), TREE).kind, "allow")

    def test_buttons_that_sound_like_backing_out_but_lose_work(self):
        tree = 'window "x"\n  [1] button "不保存" @10,10\n  [2] button "取消" @60,10\n  [3] button "Don\'t Save" @110,10'
        self.assertEqual(safety.judge(commands.parse("click #1"), tree).kind, "confirm")
        self.assertEqual(safety.judge(commands.parse("click #3"), tree).kind, "confirm")
        self.assertEqual(safety.judge(commands.parse("click #2"), tree).kind, "allow")


class ReviewTest(unittest.TestCase):
    """第二道把关：只问本地规则放行的动作，只能把放行改成先问。"""

    def run_with(self, script: str, answer, allow: bool = True, act: bool = True, request: str = "做一下"):
        asked: list[str] = []

        def ask(description: str):
            asked.append(description)
            return answer

        service = FakeService()
        front = FakeFront(allow=allow)
        brain, _ = make(service, scripted(script), front=front, act=act, review=ask)
        return brain.run(request, "x.chat"), service, front, asked

    def test_flagged_action_waits_for_the_user(self):
        outcome, service, front, asked = self.run_with("click #6", True, allow=False)
        self.assertEqual(outcome.kind, "ask")
        self.assertEqual(service.performed(), [])
        self.assertIn('button "加粗"', asked[0])
        self.assertIn("窗口「聊天」", asked[0])

    def test_cleared_or_unanswered_action_goes_ahead_without_asking_the_user(self):
        for answer in (False, None):
            outcome, service, front, asked = self.run_with("click #6\ndone 好了", answer)
            self.assertEqual(len(service.performed()), 1)
            self.assertEqual(front.asked, [])

    def test_it_is_not_consulted_when_local_rules_already_ask_or_for_harmless_verbs(self):
        #  #2 叫「发送」：本地规则已经要问；键入和滚动不值得问
        outcome, service, front, asked = self.run_with("type #1 你好\nscroll down\nclick #2\ndone 好了", False)
        self.assertEqual(asked, [])
        self.assertEqual(len(front.asked), 1)

    def test_same_action_on_the_same_screen_is_asked_once_and_dry_run_never(self):
        outcome, service, front, asked = self.run_with("click #6\nclick #6\ndone 好了", False)
        self.assertEqual(len(asked), 1)
        self.assertEqual(self.run_with("click #6\ndone 好了", True, act=False)[3], [])

    def test_a_word_match_is_double_checked_when_the_reviewer_is_on(self):
        #  「别发」里也有「发」字：词表放行了，把关的模型说要问，就问
        outcome, service, front, asked = self.run_with("click #2", True, allow=False, request="先别发出去，我再看看")
        self.assertEqual((outcome.kind, service.performed()), ("ask", []))
        self.assertIn("用户的话：先别发出去", asked[0])
        #  没开把关时，词表说了算
        service = FakeService()
        brain, front = make(service, scripted("click #2\ndone 好了"), front=FakeFront(allow=False))
        brain.run("先别发出去，我再看看", "x.chat")
        self.assertEqual(len(service.performed()), 1)

    def test_return_key_is_reviewed_with_the_focused_element(self):
        outcome, service, front, asked = self.run_with("key return\ndone 好了", False)
        self.assertIn('当前焦点：[1] textField "搜索"', asked[0])
        self.assertFalse(review.wants(commands.parse("key tab")))


class SetupTest(unittest.TestCase):
    """独立安装版查、存密钥的那个小脚本：不碰真实的用户配置，也不问钥匙串。"""

    def setUp(self) -> None:
        import io
        import os
        import tempfile
        from unittest import mock

        import setup
        self.setup, self.io, self.mock = setup, io, mock
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = Path(self.home.name) / "user.env"
        clean = {k: v for k, v in os.environ.items() if k != setup.KEY}
        patches = [mock.patch.dict(os.environ, {**clean, "XIAOYU_ENV_FILE": str(self.env)}, clear=True),
                   mock.patch.object(setup, "find_api_key", lambda names: os.environ.get(names[0], "").strip() or None)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def save(self, text: bytes) -> tuple[int, list[dict]]:
        saved: list[dict] = []
        stdin = self.mock.Mock(buffer=self.io.BytesIO(text))
        with self.mock.patch.object(self.setup, "save_user_env", saved.append), \
                self.mock.patch.object(sys, "stdin", stdin), self.mock.patch("builtins.print"):
            return self.setup.main(["setup.py", "save"]), saved

    def test_check_reports_missing_then_present(self) -> None:
        self.assertEqual(self.setup.main(["setup.py", "check"]), 1)
        self.env.write_text(self.setup.KEY + "=" + "sk-" + "local-test\n", encoding="utf-8")
        self.assertEqual(self.setup.main(["setup.py", "check"]), 0)

    def test_save_writes_only_the_trimmed_key(self) -> None:
        key = "sk-" + "local-test"
        status, saved = self.save(f"  {key}\n".encode())
        self.assertEqual((status, saved), (0, [{self.setup.KEY: key}]))

    def test_save_refuses_empty_spaced_or_undecodable_input(self) -> None:
        for text in (b"", b"   \n", b"two words", b"sk-\xff\xfe"):
            status, saved = self.save(text)
            self.assertEqual((status, saved), (2, []), text)

    def test_unknown_action_is_a_usage_error(self) -> None:
        with self.mock.patch("builtins.print"):
            self.assertEqual(self.setup.main(["setup.py"]), 64)


if __name__ == "__main__":
    unittest.main()
