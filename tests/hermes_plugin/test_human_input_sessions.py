"""多会话 HITL：前台永远只有一条，其余排队；每一代菜单有自己的 owner。

对应 docs/top.md 的 3.2（全局 Inbox / 规则 A–E）与 3.6（菜单冲突）：这一层不碰 Hermes，
只在适配层里证明「后来的请求抢不走台面」「答完一条自动顶下一条」「旧菜单的迟到点击不会
误答新请求」「两个会话选项文案相同也不会串台」。
"""

from __future__ import annotations

import pytest

import test_human_input as base
from hermes.hermes_adapter import human_input as hi
from hermes.hermes_adapter.human_input import HumanInputBridge

question = base.question
Runtime = base.Runtime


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


def open_one(bridge, resolver, request_id, session_id, prompt, questions=None, *, session_key=None,
             created=None):
    """摆一条 clarify 上桌（钩子 + 后台线程该做的事）。"""
    resolver.located[session_id] = hi.Located(f"srq-{request_id}", session_id,
                                              tuple(questions or [question()]), True)
    bridge.on_request(kind="clarify", request_id=request_id, session_id=session_id,
                      session_key=session_key or f"k-{session_id}", prompt=prompt)
    if created is not None:
        bridge._items[request_id].created = created
    bridge._apply("open", request_id)
    return bridge._items[request_id]


def close(bridge, request_id):
    bridge._items[request_id].outcome = "submitted"
    bridge._apply("close", request_id)


def owner(bridge, request_id):
    return hi.menu_owner(bridge._items[request_id])


# ── 规则 A：当前交互不被替换 ────────────────────────────────────────────


def test_second_session_does_not_steal_the_stage(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "端口？", [question("q0", "端口？", ("3080", "3081"))])
    open_one(bridge, resolver, "r2", "s2", "数据库？", [question("q0", "数据库？", ("MySQL", "PG"))])

    assert bridge._active == "r1"                       # 先来的那条没被顶掉
    assert pet.texts()[-1].startswith("❓ 端口？")       # 气泡还是 r1 的
    assert pet.menus[owner(bridge, "r1")] == ["3080", "3081"]
    assert owner(bridge, "r2") not in pet.menus          # 后台那条没有自己的选项菜单
    # 待处理清单里挂着 r2
    assert list(bridge._inbox.values()) == ["r2"]
    assert pet.menus[hi.INBOX_OWNER] == ["1. 数据库？"]


# ── 规则 B：resolve 之后显示最早的 pending ─────────────────────────────


def test_oldest_pending_takes_over_after_resolve(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))], created=1.0)
    open_one(bridge, resolver, "r2", "s2", "二", [question("q0", "二", ("C", "D"))], created=2.0)
    open_one(bridge, resolver, "r3", "s3", "三", [question("q0", "三", ("E", "F"))], created=3.0)

    assert bridge._active == "r1"
    close(bridge, "r1")
    assert bridge._active == "r2"                       # 最早的那条顶上
    assert pet.texts()[-1].startswith("❓ 二")
    assert pet.menus[owner(bridge, "r2")] == ["C", "D"]

    close(bridge, "r2")
    assert bridge._active == "r3"
    close(bridge, "r3")
    assert bridge._active is None
    assert pet.menus == {}                              # 待处理清单也撤了


# ── 规则 C：手动切换只改展示 ──────────────────────────────────────────


def test_manual_focus_changes_display_only(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    first = open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))])
    open_one(bridge, resolver, "r2", "s2", "二", [question("q0", "二", ("C", "D"))])
    first.locked["q0"] = "A"                            # r1 已经答过一题（多题场景）

    bridge._focus(Runtime(), "r2")
    assert bridge._active == "r2"
    assert pet.texts()[-1].startswith("❓ 二")
    assert first.locked == {"q0": "A"}                  # 执行状态一个字节都没动
    assert first.request_id in bridge._items
    assert owner(bridge, "r1") not in pet.menus          # 老菜单让位了


# ── 规则 E：后台事件不抢前台 ──────────────────────────────────────────


def test_idle_sweep_never_changes_the_foreground(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))], created=1.0)
    open_one(bridge, resolver, "r2", "s2", "二", [question("q0", "二", ("C", "D"))], created=99.0)

    for _ in range(3):
        bridge._sweep()                                  # 没有点击：什么都没发生
        bridge._items["r2"].__dict__["created"] = 999.0  # 别的会话再热闹也不影响
    assert bridge._active == "r1"


# ── 规则 F / 3.6：同一个选项文本，跨会话不串台 ────────────────────────


def test_same_labels_across_sessions_do_not_cross_answer(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "端口？", [question("q0", "端口？", ("3080", "3081"))])
    open_one(bridge, resolver, "r2", "s2", "端口？", [question("q0", "端口？", ("3080", "3081"))])

    pet.clicks["3080"] = "mimi"                          # 前台 r1 的菜单
    bridge._sweep()
    assert resolver.locks == [("srq-r1", "q0", "3080")]  # 只答了 r1

    bridge._focus(Runtime(), "r2")                       # 切到 r2：新 owner
    pet.clicks["3080"] = "mimi"
    bridge._sweep()
    assert resolver.locks[-1] == ("srq-r2", "q0", "3080")  # 这次轮到 r2，各答各的
    assert len(resolver.locks) == 2


def test_late_click_from_an_old_menu_is_dropped(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))])
    old_owner = owner(bridge, "r1")
    open_one(bridge, resolver, "r2", "s2", "二", [question("q0", "二", ("A", "B"))])
    bridge._focus(Runtime(), "r2")

    r1 = bridge._items["r1"]
    bridge._answer(Runtime(), r1, "A", old_owner)        # r1 自己那一代的菜单点击
    assert resolver.locks == []                          # r1 不在前台，不许作答
    bridge._answer(Runtime(), bridge._items["r2"], "A", old_owner)   # owner 对不上，同样丢掉
    assert resolver.locks == []
    pet.clicks["A"] = "mimi"                             # 新菜单（r2）上的点击照常生效
    bridge._sweep()
    assert resolver.locks == [("srq-r2", "q0", "A")]


# ── 3.6 限额：清单 ≤20 项、label ≤32 字符 ────────────────────────────


def test_inbox_is_capped_and_labels_stay_short(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r0", "s0", "台面", [question("q0", "台面", ("A", "B"))], created=0.0)
    for index in range(1, 30):
        open_one(bridge, resolver, f"r{index}", f"s{index}",
                 "很长的会话标题" * 8, [question("q0", "很长的会话标题" * 8, ("A", "B"))],
                 created=float(index))

    labels = pet.menus[hi.INBOX_OWNER]
    assert len(labels) == 20                             # dsh-pet 每 owner 最多 20 项
    assert all(len(label) <= 32 for label in labels)     # label 上限 32 字符
    assert len(bridge._inbox) == 20


# ── 重启恢复：不伪造 ─────────────────────────────────────────────────


def test_restart_does_not_fake_pending_requests(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))])
    bridge.stop()

    restarted = HumanInputBridge(base.RecordingSidecar(Runtime()), resolver=resolver)
    try:
        assert restarted.inbox() == []                   # 网关重启后没有 srq 活下来，如实为空
        assert restarted._active is None
    finally:
        restarted.stop()


# ── 会话状态可读 ─────────────────────────────────────────────────────


def test_inbox_reports_session_identity_and_titles(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "端口？", [question("q0", "端口？", ("3080", "3081"))],
             session_key="telegram:42")
    open_one(bridge, resolver, "r2", "s2", "数据库？", [question("q0", "数据库？", ("MySQL",))])

    rows = {row["request_id"]: row for row in bridge.inbox()}
    assert rows["r1"]["session_key"] == "telegram:42"
    assert rows["r1"]["title"] == "端口？"
    assert rows["r1"]["active"] is True and rows["r2"]["active"] is False
    assert rows["r2"]["status"] == "waiting"
    assert rows["r1"]["kind"] == "clarify"

    close(bridge, "r1")
    rows = {row["request_id"]: row for row in bridge.inbox()}
    assert rows["r2"]["active"] is True
    assert "r1" not in rows


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(hi, "LOCATE_TIMEOUT", 0.0)
    monkeypatch.setattr(hi, "IDLE_S", 0.0)


# ── 边角：交给覆盖率，也定义清楚 ─────────────────────────────────────


def test_focus_is_a_noop_for_unknown_or_same_items(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))])
    bridge._focus(Runtime(), "不存在")
    bridge._focus(Runtime(), "r1")            # 就在前台：什么都不用做
    bridge.on_request(kind="sudo", request_id="r9", session_id="s1", prompt="sudo ls")
    bridge._focus(Runtime(), "r9")            # 非 clarify 不进前台
    assert bridge._active == "r1"
    rows = {row["request_id"]: row for row in bridge.inbox()}
    assert rows["r9"]["kind"] == "sudo"


def test_inbox_click_focuses_that_request(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))])
    open_one(bridge, resolver, "r2", "s2", "二", [question("q0", "二", ("C", "D"))])
    label = pet.menus[hi.INBOX_OWNER][0]

    pet.clicks[label] = "mimi"
    bridge._sweep()
    assert bridge._active == "r2"             # 点清单 = 切前台（规则 C）
    assert pet.texts()[-1].startswith("❓ 二")


def test_session_state_is_reused_and_dropped(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "一", [question("q0", "一", ("A", "B"))], session_key="k")
    open_one(bridge, resolver, "r2", "s1", "二", [question("q0", "二", ("A", "B"))], session_key="k")
    assert len(bridge._sessions) == 1          # 同一个会话两条请求：一条会话状态
    # 会话状态的键带 profile 前缀（session_id 只在 profile 内唯一），
    # 这里不硬编码前缀：它随运行环境（HERMES_HOME 末段）变化。
    state = next(iter(bridge._sessions.values()))
    assert state["session_key"] == "k"
    assert state["pending"] == ["r1", "r2"]

    close(bridge, "r1")
    assert state["pending"] == ["r2"]
    close(bridge, "r2")
    assert state["status"] == "idle"
