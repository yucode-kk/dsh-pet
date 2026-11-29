"""结构化操作消费（Task 4 的 Python 侧）：唯一结算、身份对不上就拒绝。

验收要点：宿主回了 accepted 不等于答了；桥必须用完整身份核对后走和右键菜单同一条
``_answer`` 路径；原生先答 / 超时 / 上一题的动作一律 rejected，绝不重投。
"""

from __future__ import annotations

import pytest

import test_human_input as base
from hermes.hermes_adapter import human_input as hi
from hermes.hermes_adapter.human_input import HumanInputBridge
from hermes.hermes_adapter.interaction_actions import BATCH_MAX, ActionConsumer

question = base.question
Runtime = base.Runtime


class Host:
    """宿主邮箱的替身：/hermes/actions 供动作，/hermes/action-receipts 收回收据。"""

    def __init__(self, actions=None):
        self.actions = list(actions or [])
        self.calls: list[dict] = []
        self.saved: list[dict] = []
        self.taken = False

    def __call__(self, port, method, path, *, token=None, payload=None, timeout=1.5):
        base_path, _, raw = path.partition("?")
        self.calls.append({"method": method, "path": base_path, "query": raw, "token": token})
        if base_path == "/hermes/actions":
            if self.taken:
                return 200, {"ok": True, "actions": [], "pending": 0}
            self.taken = True
            return 200, {"ok": True, "actions": self.actions, "pending": len(self.actions)}
        if base_path == "/hermes/action-receipts":
            receipts = (payload or {}).get("receipts") or []
            self.saved.extend(receipts)
            return 200, {"ok": True, "saved": len(receipts)}
        return 404, None


class Publisher:
    """只借租约与 epoch 给消费者。"""

    def __init__(self, lease="lease-1"):
        self.lease = lease


@pytest.fixture
def pet(monkeypatch):
    fake = base.Pet()
    monkeypatch.setattr(hi.api, "request", fake)
    return fake


@pytest.fixture
def resolver():
    return base.FakeResolver()


def make(monkeypatch, resolver):
    bridge = HumanInputBridge(base.RecordingSidecar(Runtime()), resolver=resolver)
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)
    return bridge


def open_one(bridge, resolver, request_id="r1", session_id="s1", questions=None):
    resolver.located[session_id] = hi.Located(f"srq-{request_id}", session_id,
                                              tuple(questions or [question("q0", "方案一", ("是", "否"))]), True)
    bridge.on_request(kind="clarify", request_id=request_id, session_id=session_id,
                      session_key=f"k-{session_id}", prompt="方案一")
    bridge._apply("open", request_id)
    return bridge._items[request_id]


def action(bridge, **overrides):
    payload = {
        "action_id": "a1",
        "bridge_epoch": bridge._epoch,
        "revision": 1,
        "profile_id": "default",
        "session_id": "s1",
        "kind": "answer",
        "request_id": "r1",
        "question_id": "q0",
        "option_id": "q0:0",
    }
    payload.update(overrides)
    return payload


# ── 正常一条 ─────────────────────────────────────────────────────────


def test_answer_action_goes_through_the_same_settlement_path(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver)
    resolver.remaining = []
    host = Host([action(bridge)])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert resolver.locks == [("srq-r1", "q0", "是")]
    assert receipts[0]["status"] == "submitted"
    assert host.saved[0]["status"] == "submitted"
    assert host.taken is True


def test_take_sends_its_own_lease(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver)
    host = Host([])
    consumer = ActionConsumer(bridge, Publisher(lease="lease-9"), transport=host)
    consumer.drain()
    assert "lease=lease-9" in host.calls[0]["query"]
    assert host.calls[0]["token"] == "tok-secret"


def test_no_lease_means_no_polling(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    host = Host([action(bridge)])
    consumer = ActionConsumer(bridge, Publisher(lease=""), transport=host)
    assert consumer.drain() == []
    assert host.calls == []


def test_batch_is_capped(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver)
    actions = [action(bridge, action_id=f"a{i}") for i in range(BATCH_MAX + 5)]
    host = Host(actions)
    consumer = ActionConsumer(bridge, Publisher(), transport=host)
    assert len(consumer.take()) == BATCH_MAX


# ── 身份对不上就拒绝 ─────────────────────────────────────────────────


def test_old_epoch_action_is_rejected(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver)
    host = Host([action(bridge, bridge_epoch="epoch-old")])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert receipts[0]["status"] == "rejected"
    assert receipts[0]["detail"] == "bridge-epoch"
    assert resolver.locks == []


def test_background_request_must_be_focused_first(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1")
    open_one(bridge, resolver, "r2", "s2")
    host = Host([action(bridge, request_id="r2")])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert receipts[0]["detail"] == "not-front"
    assert resolver.locks == []


def test_already_answered_question_is_rejected(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver)
    item.locked["q0"] = "是"
    host = Host([action(bridge)])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert receipts[0]["detail"] == "already-answered"
    assert resolver.locks == []


def test_unknown_option_id_is_rejected(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver)
    host = Host([action(bridge, option_id="q0:9"), action(bridge, action_id="a2", option_id="q9:0")])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert [receipt["detail"] for receipt in receipts] == ["bad-option", "bad-option"]
    assert resolver.locks == []


def test_request_gone_is_a_terminal_rejection(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    host = Host([action(bridge)])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert receipts[0]["detail"] == "request-gone"
    assert resolver.locks == []


def test_focus_action_switches_the_stage(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1")
    open_one(bridge, resolver, "r2", "s2")
    host = Host([action(bridge, kind="focus", request_id="r2")])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert receipts[0]["status"] == "submitted"
    assert bridge._active == "r2"


def test_pin_action_pins_the_session_behind_the_request(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver)
    host = Host([action(bridge, kind="pin")])
    consumer = ActionConsumer(bridge, Publisher(), transport=host)

    receipts = consumer.drain()
    assert receipts[0]["status"] == "submitted"
    key = f"{item.profile_id}|{item.session_key or item.session_id}"
    assert bridge.pinned == (key,), "钉的是会话，不是单条请求"


def test_unpin_again_reports_no_change(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver)
    bridge.set_pinned(f"{item.profile_id}|{item.session_key or item.session_id}")
    host = Host([action(bridge, kind="unpin", action_id="u1")])
    receipts = ActionConsumer(bridge, Publisher(), transport=host).drain()
    assert receipts[0]["status"] == "submitted"
    assert bridge.pinned == ()

    again = Host([action(bridge, kind="unpin", action_id="u2")])
    receipts = ActionConsumer(bridge, Publisher(), transport=again).drain()
    assert receipts[0]["detail"] == "no-change"


def test_second_question_answer_uses_its_own_labels(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, questions=[question("q0", "方案一", ("是", "否")),
                                          question("q1", "方案二", ("是", "否"))])
    resolver.remaining = [["q1"]]
    first = ActionConsumer(bridge, Publisher(), transport=Host([action(bridge)]))
    first.drain()
    assert resolver.locks == [("srq-r1", "q0", "是")]

    second = ActionConsumer(bridge, Publisher(), transport=Host([action(bridge, action_id="a2", question_id="q1", option_id="q1:1")]))
    receipts = second.drain()
    assert resolver.locks == [("srq-r1", "q0", "是"), ("srq-r1", "q1", "否")]
    assert receipts[0]["status"] == "submitted"
