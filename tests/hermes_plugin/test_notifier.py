"""notifier：Hermes 事件 → 工作状态聚合 → 队列 → 后台线程 → 请求。

这一层照抄上游 dsh-pet：气泡底稿来自 todo 清单，工具执行期间换成「这一步在干嘛」，
工具结束把气泡还给底稿；终态由客户端十秒后收起、宿主 60 秒后清条目。
"""

from __future__ import annotations

import queue
import threading
import time

import pytest

from hermes.hermes_adapter import notifier as notifier_mod
from hermes.hermes_adapter.notifier import Notifier


class RecordingSidecar:
    def __init__(self, runtime=None):
        self.runtime = runtime
        self.calls = 0

    def current(self):
        self.calls += 1
        return self.runtime


class Runtime:
    pid = 4242
    port = 3081
    token = "tok-secret"


@pytest.fixture(autouse=True)
def deterministic_copy(monkeypatch):
    """文案随机挑：测试里钉死第一条；抖动压制默认关（要测的用例自己打开）。"""
    monkeypatch.setattr(notifier_mod.random, "randrange", lambda n: 0)
    monkeypatch.setattr(notifier_mod, "RESULT_HOLD_S", 0.0)


@pytest.fixture
def recorder(monkeypatch):
    calls = []

    def fake_request(port, method, path, **kwargs):
        calls.append({"port": port, "method": method, "path": path, **kwargs})
        return 200, {"ok": True}

    monkeypatch.setattr(notifier_mod.api, "request", fake_request)
    return calls


def drain(notifier: Notifier) -> list[tuple[str, object]]:
    out = []
    while True:
        try:
            out.append(notifier._queue.get_nowait())
        except queue.Empty:
            return out


def offline(monkeypatch, notifier: Notifier) -> Notifier:
    """只用队列做断言：不起后台发送线程。"""
    monkeypatch.setattr(notifier, "_ensure_thread", lambda: None)
    return notifier


def test_hooks_walk_one_turn(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="s1")
    n.on_pre_tool(
        tool_name="read_file",
        args={"path": "E:/dsh-pr/hermes/hermes_adapter/sidecar.py"},
        session_id="s1",
        tool_call_id="c1",
    )
    n.on_post_tool(tool_name="read_file", args={}, result="x", session_id="s1", tool_call_id="c1")
    n.on_session_end(session_id="s1", completed=True)

    assert drain(n) == [
        ("thinking", None),
        ("working", "翻翻 sidecar.py 看看嘛"),
        ("result", None),
        ("success", None),
    ]


def test_todo_item_is_the_bubble_base_and_comes_back_after_the_tool(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="s1")
    n.on_pre_tool(
        tool_name="todo_list",
        args={"todos": [{"content": "修 A", "status": "in_progress"}]},
        session_id="s1",
    )
    n.on_pre_tool(tool_name="read_file", args={"path": "a.py"}, session_id="s1", tool_call_id="c1")
    n.on_post_tool(tool_name="read_file", args={}, result=None, session_id="s1", tool_call_id="c1")

    assert drain(n) == [
        ("thinking", None),
        ("thinking", "修 A"),
        ("working", "翻翻 a.py 看看嘛"),
        ("result", "修 A"),
    ]


def test_post_tool_todo_result_refreshes_the_base(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))
    payload = '{"todos": [{"content": "跑测试", "status": "pending"}]}'

    n.on_session_start(session_id="s1")
    n.on_post_tool(tool_name="todo_list", args={}, result=payload, session_id="s1")

    assert ("result", "跑测试") in drain(n)


def test_merge_write_does_not_rewrite_the_base(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="s1")
    n.on_pre_tool(
        tool_name="todo_list",
        args={"todos": [{"content": "修 A", "status": "in_progress"}]},
        session_id="s1",
    )
    n.on_pre_tool(
        tool_name="todo_list",
        args={"todos": [{"content": "补一句", "status": "pending"}], "merge": True},
        session_id="s1",
    )

    assert [task for _, task in drain(n)] == [None, "修 A"]


def test_waiting_beats_working_across_sessions(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="busy")
    n.on_pre_tool(tool_name="terminal", args={"command": "make"}, session_id="busy")
    n.on_pre_tool(tool_name="clarify", args={"questions": []}, session_id="asker")

    assert drain(n)[-1] == ("waiting", None)


def test_interim_message_goes_back_to_thinking_without_text(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="s1")
    n.on_pre_tool(tool_name="terminal", args={"command": "make"}, session_id="s1")
    n.on_interim(text="我先看看代码", session_id="s1")

    assert drain(n)[-1] == ("thinking", None)


@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        ({"completed": True}, ("success", None)),
        ({"completed": None}, ("success", None)),
        ({"completed": False}, ("error", None)),
        ({"failed": True}, ("error", None)),
        ({"turn_exit_reason": "timeout"}, ("error", None)),
        ({"turn_exit_reason": "blocked"}, ("waiting", None)),
        ({"interrupted": True}, ("clear", None)),
        ({"turn_exit_reason": "aborted"}, ("clear", None)),
    ],
)
def test_session_end_maps_to_the_right_slot(monkeypatch, ending, expected):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="s1")
    n.on_session_end(session_id="s1", **ending)

    assert drain(n)[-1] == expected


def test_working_to_result_flip_is_held_inside_the_gap(monkeypatch):
    monkeypatch.setattr(notifier_mod, "RESULT_HOLD_S", 0.3)
    n = offline(monkeypatch, Notifier(RecordingSidecar()))

    n.on_session_start(session_id="s1")
    n.on_pre_tool(
        tool_name="todo_list",
        args={"todos": [{"content": "修 A", "status": "in_progress"}]},
        session_id="s1",
    )
    n.on_pre_tool(tool_name="terminal", args={"command": "make"}, session_id="s1", tool_call_id="c1")
    n.on_post_tool(tool_name="terminal", args={}, result=None, session_id="s1", tool_call_id="c1")

    # 档位还是 working（防动画重播），但气泡文案立刻还给底稿。
    assert drain(n)[-1] == ("working", "修 A")

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        pending = list(n._queue.queue)
        if pending:
            assert pending[-1] == ("result", "修 A")
            return
        time.sleep(0.02)
    pytest.fail("抖动压制到点后没有补发 result")


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("terminal", {"command": "npm test"}, "跑一遍测试看看"),
        ("terminal", {"command": "git status"}, "看看现在改了些什么"),
        ("terminal", {"command": "cd /e/dsh-pr && ls -la"}, None),
        ("terminal", {"command": "ls; rm -rf /"}, None),
        ("terminal", {"command": "docker ps"}, "跑一下 docker 咯"),
        ("terminal", {"command": "Get-NetTCPConnectionWithExtra -LocalPort 3081"}, "跑一个命令咯"),
        ("terminal", {"command": ""}, None),
        ("read_file", {"path": r"E:\dsh-pr\hermes\hermes_adapter\sidecar.py"}, "翻翻 sidecar.py 看看嘛"),
        ("patch", {"file_path": "/e/dsh-pr/hermes/plugin.yaml"}, "plugin.yaml 得改改啦"),
        ("search_files", {"pattern": "表情包"}, "表情包 藏哪儿了呢"),
        ("web_search", {"query": "hermes plugin hooks"}, "我去查查 hermes plugin hooks"),
        ("web_extract", {"urls": ["https://example.com/a?b=1"]}, "去 example.com 瞅瞅有啥"),
        ("vision_analyze", {"image_url": "C:/tmp/cat.png"}, "这 cat.png 长啥样呀"),
        ("skill_view", {"name": "hermes-agent"}, "学个新本事 hermes-agent"),
        ("todo_list", {"todos": []}, None),
        ("clarify", {"questions": []}, None),
        ("some_new_tool", {"whatever": 1}, "这工具是干嘛的"),
        (None, None, None),
        ("   ", {}, None),
    ],
)
def test_describe_tool_reads_the_step_out_of_args(tool, args, expected):
    assert notifier_mod.describe_tool(tool, args) == expected


def test_long_target_falls_back_to_the_mood_line():
    text = notifier_mod.describe_tool(
        "read_file", {"path": "C:/Users/20817/AppData/Local/hermes/very-long-file-name.py"}
    )
    assert text == "翻翻代码看看"


def test_describe_tool_never_exceeds_task_limit():
    text = notifier_mod.describe_tool("terminal", {"command": "a" * 200 + " b"})
    assert text is not None and len(text) <= notifier_mod.TASK_LIMIT


@pytest.mark.parametrize(
    ("todos", "expected"),
    [
        ([{"content": "A", "status": "completed"}, {"content": "B", "status": "pending"}], "B"),
        ([{"content": "A", "status": "in_progress"}, {"content": "B", "status": "in_progress"}], "B"),
        ([{"content": "A", "status": "completed"}], None),
        ([], None),
        (None, None),
        ([{"content": "字" * 80, "status": "pending"}], "字" * 39 + "…"),
    ],
)
def test_task_from_todos_picks_the_current_item(todos, expected):
    assert notifier_mod.task_from_todos(todos) == expected


def test_push_drops_new_item_when_queue_full(monkeypatch):
    n = offline(monkeypatch, Notifier(RecordingSidecar()))
    for index in range(n._queue.maxsize):
        n._queue.put_nowait(("thinking", str(index)))

    n.push("working", "塞不进去")  # 不抛、不阻塞，旧状态先落地

    assert n._queue.qsize() == n._queue.maxsize


def test_ensure_thread_starts_one_worker_only(monkeypatch):
    n = Notifier(RecordingSidecar())
    gate = threading.Event()
    monkeypatch.setattr(Notifier, "_drain", lambda self: gate.wait(5))

    n.push("thinking", None)
    first = n._thread
    n.push("working", "跑一下 make 咯")

    assert n._thread is first
    assert first is not None and first.is_alive()

    gate.set()
    first.join(5)
    assert not first.is_alive()


def test_drain_survives_deliver_failure(monkeypatch):
    n = Notifier(RecordingSidecar())

    def boom(self, state, task):
        raise RuntimeError("端点炸了")

    monkeypatch.setattr(Notifier, "_deliver", boom)
    n.push("thinking", None)

    deadline = time.monotonic() + 5
    while n._queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.02)
    assert n._queue.unfinished_tasks == 0


def test_deliver_skips_when_pet_not_running():
    sidecar = RecordingSidecar(runtime=None)
    n = Notifier(sidecar)
    n._deliver("working", "跑一下 make 咯")
    assert sidecar.calls == 1


def test_deliver_clear_sends_delete(recorder):
    n = Notifier(RecordingSidecar(Runtime()))
    n._deliver("clear", None)

    assert recorder == [
        {"port": 3081, "method": "DELETE", "path": "/work-status", "token": "tok-secret", "timeout": 1.0}
    ]


def test_deliver_ignores_unknown_state(recorder):
    n = Notifier(RecordingSidecar(Runtime()))
    n._deliver("bogus", None)
    assert recorder == []


def test_deliver_posts_state_with_truncated_task(recorder):
    n = Notifier(RecordingSidecar(Runtime()))
    n._deliver("working", "工" * 80)

    assert len(recorder) == 1
    call = recorder[0]
    assert call["method"] == "POST"
    assert call["path"] == "/work-status"
    assert call["payload"]["state"] == "working"
    assert len(call["payload"]["task"]) == notifier_mod.TASK_LIMIT


def test_deliver_sends_null_task_so_the_client_falls_back(recorder):
    """task 必须显式给：null = 清掉（客户端转用配置里的档位文案）；省略 = 保留上一句。"""
    n = Notifier(RecordingSidecar(Runtime()))
    n._deliver("thinking", None)

    assert recorder[0]["payload"] == {"state": "thinking", "task": None}


def test_states_cover_the_six_documented_slots():
    assert notifier_mod.STATES == {"thinking", "working", "result", "waiting", "success", "error"}


def test_ensure_thread_restarts_dead_worker_but_keeps_watchdog(monkeypatch):
    n = Notifier(RecordingSidecar())
    monkeypatch.setattr(Notifier, "_drain", lambda self: None)  # 起来就退，模拟发送线程挂掉

    n.push("thinking", None)
    time.sleep(0.05)
    dog = n._watchdog
    n.push("thinking", None)
    time.sleep(0.05)

    assert dog is not None and dog.is_alive()
    assert n._watchdog is dog  # 看门狗还活着就不重复起


def test_idle_watchdog_clears_stuck_working(monkeypatch, recorder):
    # 后台复核/临时子会话里的工具调用不一定有回合收尾，状态会一直挂着；
    # 看门狗超时后要把它清掉，否则气泡一直“在干活”、动画一直循环。
    monkeypatch.setattr(notifier_mod, "IDLE_TIMEOUT", 0.05)
    monkeypatch.setattr(notifier_mod, "SWEEP_INTERVAL", 0.02)
    n = Notifier(RecordingSidecar(Runtime()))
    n.on_session_start(session_id="s1")
    n.on_pre_tool(tool_name="terminal", args={"command": "make"}, session_id="s1")

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if any(call["method"] == "DELETE" for call in recorder):
            break
        time.sleep(0.02)

    assert [call["method"] for call in recorder][-1] == "DELETE"
    assert n._last_state == "clear"


def test_terminal_slot_is_cleaned_after_the_keep_window(monkeypatch, recorder):
    """success / error 由客户端收起气泡；宿主 60 秒后清条目，别把完成态挂一天。"""
    monkeypatch.setattr(notifier_mod, "TERMINAL_KEEP_S", 0.05)
    monkeypatch.setattr(notifier_mod, "IDLE_TIMEOUT", 30.0)
    monkeypatch.setattr(notifier_mod, "SWEEP_INTERVAL", 0.02)
    n = Notifier(RecordingSidecar(Runtime()))
    n.on_session_start(session_id="s1")
    n.on_session_end(session_id="s1", completed=True)

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if any(call["method"] == "DELETE" for call in recorder):
            break
        time.sleep(0.02)

    assert [call["method"] for call in recorder] == ["POST", "POST", "DELETE"]
