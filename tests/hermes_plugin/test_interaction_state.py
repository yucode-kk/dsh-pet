"""Interaction 快照的生产者：投影正确、版本单调、租约失效能自愈、敏感题不导出。"""

from __future__ import annotations

import pytest

import test_human_input as base
from hermes.hermes_adapter import human_input as hi
from hermes.hermes_adapter import interaction_state as istate
from hermes.hermes_adapter.human_input import HumanInputBridge, Located

question = base.question
Runtime = base.Runtime


class FakeHost:
    """宿主私有通道的替身：只实现 /hermes/lease 与 /hermes/snapshot。"""

    def __init__(self, outcomes=("accepted",)):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []
        self.leases = 0
        self.published: list[dict] = []

    def __call__(self, port, method, path, *, token=None, payload=None, timeout=None):
        self.calls.append({"method": method, "path": path, "payload": payload, "token": token})
        if path == "/hermes/lease":
            self.leases += 1
            return 200, {"ok": True, "lease": f"lease-{self.leases}"}
        if path == "/hermes/snapshot":
            self.published.append(payload)
            outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
            return 200, {"ok": outcome != "rejected", "outcome": outcome,
                         "revision": (payload or {}).get("revision")}
        raise AssertionError(f"意外端点 {method} {path}")


@pytest.fixture
def pet(monkeypatch):
    fake = base.Pet()
    monkeypatch.setattr(hi.api, "request", fake)
    return fake


@pytest.fixture
def resolver():
    return base.FakeResolver()


def make(monkeypatch, resolver, outcomes=("accepted",), runtime=Runtime()):
    bridge = HumanInputBridge(base.RecordingSidecar(runtime), resolver=resolver)
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)
    host = FakeHost(outcomes)
    publisher = istate.InteractionPublisher(bridge, transport=host)
    return bridge, publisher, host


def open_one(bridge, resolver, request_id, session_id, questions, prompt="选一个", kind="clarify"):
    resolver.located[session_id] = Located(f"srq-{request_id}", session_id, tuple(questions), True)
    bridge.on_request(kind=kind, request_id=request_id, session_id=session_id,
                      session_key=f"k-{session_id}", prompt=prompt)
    bridge._apply("open", request_id)
    return bridge._items[request_id]


# ── 投影 ──────────────────────────────────────────────────────────────


def test_snapshot_projects_the_current_question_and_options(pet, resolver, monkeypatch):
    bridge, publisher, _ = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1",
             [question("q0", "方案一：是否采用 React？", ("是", "否")),
              question("q1", "方案二：是否采用 Vue？", ("是", "否"))])
    snap = publisher.snapshot()

    assert snap["version"] == istate.SNAPSHOT_VERSION
    assert snap["bridge_epoch"] == bridge._epoch
    assert snap["pending_total"] == 1
    assert snap["active_request_id"] == "r1"
    assert snap["truncated"] is False
    view = snap["requests"][0]
    assert (view["profile_id"], view["session_id"], view["request_id"]) == (
        bridge._items["r1"].profile_id, "s1", "r1")
    assert view["status"] == "waiting" and view["active"] is True
    assert view["question"]["question_id"] == "q0"
    assert view["question"]["text"] == "方案一：是否采用 React？"
    assert (view["question"]["index"], view["question"]["total"]) == (1, 2)
    assert [option["label"] for option in view["question"]["options"]] == ["是", "否"]
    assert snap["sessions"][0]["session_id"] == "s1"
    assert snap["sessions"][0]["status"] == "waiting"


def test_snapshot_hides_sudo_and_secret_questions(pet, resolver, monkeypatch):
    bridge, publisher, _ = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", [], prompt="sudo 密码：rm -rf /", kind="sudo")
    snap = publisher.snapshot()
    assert snap["requests"] == [], "sudo/secret 不是 clarify，不进结构化请求"


def test_open_question_is_answerable_with_open_ended_view(pet, resolver, monkeypatch):
    bridge, publisher, _ = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", [question("q0", "你想叫什么名字？", choices=None)])
    view = publisher.snapshot()["requests"][0]
    assert view["status"] == "waiting"
    assert view["question"]["open_ended"] is True
    assert view["question"]["options"] == []
    assert view["question"]["text"] == "你想叫什么名字？"


def test_locked_question_rolls_forward_to_the_next_one(pet, resolver, monkeypatch):
    bridge, publisher, _ = make(monkeypatch, resolver)
    item = open_one(bridge, resolver, "r1", "s1",
                    [question("q0", "先问这个", ("是", "否")), question("q1", "再问那个", ("是", "否"))])
    item.locked["q0"] = "是"
    assert publisher.snapshot()["requests"][0]["question"]["question_id"] == "q1"


def test_snapshot_marks_truncation_instead_of_silently_dropping(pet, resolver, monkeypatch):
    bridge, publisher, _ = make(monkeypatch, resolver)
    for index in range(istate.MAX_REQUESTS + 2):
        open_one(bridge, resolver, f"r{index}", f"s{index}", [question()])
    snap = publisher.snapshot()
    assert snap["truncated"] is True
    assert len(snap["requests"]) == istate.MAX_REQUESTS
    assert snap["pending_total"] == istate.MAX_REQUESTS + 2


def test_pinned_sessions_are_published_in_the_panel_key(pet, resolver, monkeypatch):
    """调度用 `profile|session_key`，面板只认 `profile|session_id`：快照边界必须翻译一次。"""
    bridge, publisher, _ = make(monkeypatch, resolver)
    item = open_one(bridge, resolver, "r1", "s1", [question()])
    internal = f"{item.profile_id}|{item.session_key or item.session_id}"
    assert internal.endswith("|k-s1")
    assert bridge.set_pinned(internal, True) is True
    assert publisher.snapshot()["pinned_sessions"] == [f"{item.profile_id}|s1"]
    assert bridge.set_pinned(internal, False) is True
    assert publisher.snapshot()["pinned_sessions"] == []


# ── 发布：租约 / 版本 / 自愈 ───────────────────────────────────────────


def test_publish_issues_a_lease_first(pet, resolver, monkeypatch):
    bridge, publisher, host = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", [question()])
    assert publisher.publish_once() == "accepted"
    assert [call["path"] for call in host.calls] == ["/hermes/lease", "/hermes/snapshot"]
    assert host.published[0]["lease"] == "lease-1"
    assert host.published[0]["epoch"] == bridge._epoch


def test_revision_rises_only_when_the_content_changes(pet, resolver, monkeypatch):
    bridge, publisher, host = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", [question()])
    assert publisher.publish_once() == "accepted"
    first = host.published[-1]["revision"]

    publisher.publish_once()  # 内容没变：只续命
    assert host.published[-1]["revision"] == first

    bridge._items["r1"].locked["q0"] = "是"
    publisher.publish_once()
    assert host.published[-1]["revision"] == first + 1


def test_stale_lease_is_replaced_and_republished(pet, resolver, monkeypatch):
    bridge, publisher, host = make(monkeypatch, resolver, outcomes=("stale", "accepted"))
    open_one(bridge, resolver, "r1", "s1", [question()])
    assert publisher.publish_once() == "accepted"
    assert host.leases == 2, "租约被判 stale 后要换一枚再发一次"
    assert host.published[-1]["lease"] == "lease-2"


def test_missing_runtime_is_unavailable(pet, resolver, monkeypatch):
    bridge, publisher, host = make(monkeypatch, resolver, runtime=None)
    open_one(bridge, resolver, "r1", "s1", [question()])
    assert publisher.publish_once() == "unavailable"
    assert host.calls == []


def test_plain_failure_is_unavailable_not_an_exception(pet, resolver, monkeypatch):
    bridge, publisher, _ = make(monkeypatch, resolver)

    def boom(*args, **kwargs):
        raise OSError("connection refused")

    publisher._request = boom
    assert publisher.publish_once() == "unavailable"


def test_loop_stops_after_the_requested_rounds(pet, resolver, monkeypatch):
    bridge, publisher, host = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", [question()])
    publisher._now = lambda: 0.0
    rounds = publisher.loop(interval=0.0, max_rounds=2)
    assert rounds == 2
    assert host.leases == 1, "租约拿一次就够，别每拍都领"


def test_failing_action_consumer_does_not_kill_the_heartbeat(pet, resolver, monkeypatch):
    """动作通道抛异常时心跳必须继续跑。

    这一行 ``_log.debug`` 曾经没有对应的 logger 定义，NameError 从 except 里逸出，把整个
    心跳线程连同动作消费一起带走；宿主只会看到快照过期，看不出真正的原因。
    """
    bridge, publisher, host = make(monkeypatch, resolver)

    class Broken:
        def __init__(self):
            self.calls = 0

        def drain(self):
            self.calls += 1
            raise RuntimeError("action channel exploded")

    broken = Broken()
    publisher.attach_actions(broken)
    publisher._now = lambda: 0.0
    rounds = publisher.loop(interval=0.0, max_rounds=3)
    assert rounds == 3, "一轮出错不能让心跳停摆"
    assert broken.calls == 3, "每轮仍要尝试消费，故障不能变成静默停摆"
    assert host.published, "心跳还得继续发快照"

