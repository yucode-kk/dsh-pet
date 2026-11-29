"""前台调度（Task 5）：谁上台面的五条优先级，逐条钉住。"""

from __future__ import annotations

import pytest

import test_human_input as base
from hermes.hermes_adapter import human_input as hi
from hermes.hermes_adapter.foreground import TIE_SECONDS, choose_active, order_key

question = base.question
Runtime = base.Runtime


def req(request_id: str, created: float, *, session: str = "s1", kind: str = "clarify",
        status: str = "waiting", profile: str = "default") -> dict:
    return {"request_id": request_id, "profile_id": profile, "session_id": session,
            "session_key": session, "kind": kind, "status": status, "created": created}


# ── 纯函数 ────────────────────────────────────────────────────────────


def test_empty_pool_means_empty_stage():
    assert choose_active([]) is None


def test_earliest_pending_wins():
    assert choose_active([req("b", 2.0), req("a", 1.0)]) == "a"


def test_the_request_already_on_screen_is_never_preempted():
    # 后台又冒出来一条更早的（补录、重放），也不能把用户正看的题顶掉
    assert choose_active([req("old", 1.0), req("live", 5.0)], current="live") == "live"


def test_a_finished_current_falls_back_to_the_queue():
    assert choose_active([req("next", 3.0)], current="gone") == "next"


def test_non_clarify_and_finished_requests_never_take_the_stage():
    pool = [req("thinking", 1.0, kind="work"), req("done", 2.0, status="resolved"),
            req("ask", 9.0)]
    assert choose_active(pool) == "ask"


def test_pinned_session_breaks_a_tie_in_arrival_time():
    # 两条几乎同时到（差值落在 TIE_SECONDS 内），固定过的那条先上
    pool = [req("plain", 100.0, session="s1"), req("pinned", 100.1, session="s2")]
    assert choose_active(pool, pinned={"default|s2"}) == "pinned"
    assert choose_active(pool) == "plain"


def test_recent_activity_breaks_the_tie_when_nothing_is_pinned():
    pool = [req("cold", 100.0, session="s1"), req("warm", 100.1, session="s2")]
    sessions = {"default|s1": {"last_user_activity": 1.0}, "default|s2": {"last_user_activity": 99.0}}
    assert choose_active(pool, sessions=sessions) == "warm"


def test_a_clearly_earlier_request_beats_a_pinned_one():
    # 固定不是插队：早到很多的那条该先答
    pool = [req("early", 10.0, session="s1"), req("pinned", 60.0, session="s2")]
    assert choose_active(pool, pinned={"default|s2"}) == "early"


def test_default_session_wins_inside_the_same_tick():
    pool = [req("other", 100.0, session="s1"), req("home", 100.2, session="s2")]
    assert choose_active(pool, default_session="default|s2") == "home"


def test_requests_inside_the_tie_window_share_a_bucket():
    early, late = req("early", 100.0), req("late", 100.0 + TIE_SECONDS * 0.5)
    assert order_key(early)[0] == order_key(late)[0], "半秒内算同一拍，交给固定/活跃度决定"
    outside = req("outside", 100.0 + TIE_SECONDS * 3)
    assert order_key(outside)[0] > order_key(early)[0], "明显更晚的不该挤进同一拍"


# ── 与桥的集成：调度 + 图钉 ──────────────────────────────────────────


@pytest.fixture
def pet(monkeypatch):
    fake = base.Pet()
    monkeypatch.setattr(hi.api, "request", fake)
    return fake


@pytest.fixture
def resolver():
    return base.FakeResolver()


def make(monkeypatch, resolver):
    bridge = hi.HumanInputBridge(base.RecordingSidecar(Runtime()), resolver=resolver)
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)
    return bridge


def open_one(bridge, resolver, request_id, session_id, created=None):
    resolver.located[session_id] = hi.Located(f"srq-{request_id}", session_id,
                                              (question("q0", f"问 {session_id}", ("是", "否")),), True)
    bridge.on_request(kind="clarify", request_id=request_id, session_id=session_id,
                      session_key=session_id, prompt=f"问 {session_id}")
    item = bridge._items[request_id]
    if created is not None:
        item.created = created
    bridge._apply("open", request_id)
    return item


def test_background_request_does_not_steal_the_stage(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", created=100.0)
    assert bridge._active == "r1"
    open_one(bridge, resolver, "r2", "s2", created=99.0)   # 更早到，但已经在看 r1 了
    assert bridge._active == "r1"
    assert bridge._items["r2"].kind == "clarify"


def test_pinned_session_gets_the_stage_after_the_current_one_is_answered(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", created=100.0)
    bridge.set_pinned("default|s2")
    open_one(bridge, resolver, "r2", "s2", created=100.2)
    open_one(bridge, resolver, "r3", "s3", created=100.3)

    bridge._answer(Runtime(), bridge._items["r1"], "是", hi.menu_owner(bridge._items["r1"]))
    bridge._pump(Runtime())
    assert bridge._active == "r2", "打平的两条里，被固定的会话先上"


def test_pin_and_unpin_report_whether_anything_changed(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1")
    assert bridge.set_pinned("default|s1") is True
    assert bridge.set_pinned("default|s1") is False   # 已经钉着了
    assert bridge.pinned == ("default|s1",)
    assert bridge.set_pinned("default|s1", False) is True
    assert bridge.pinned == ()
    assert bridge.set_pinned("", True) is False
