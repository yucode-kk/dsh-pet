"""请求代次与身份隔离：同一份选项跨题、跨进程、跨清单重排都不能串答。

复现记录见 ``temp/hermes-dsh-pet-qa/evidence/2026-11-25-cross-question/README.md``：
同一个 clarify 请求里 q0 / q1 选项文案相同，q0 的迟到点击被 q1 吃掉。这一层用代次
（bridge epoch + 每题 generation）把「谁被点了」钉死在具体的题上，并给重复提交、
清单重排留出明确的拒绝路径。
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


def open_one(bridge, resolver, request_id="r1", session_id="s1", prompt="方案一", questions=None):
    resolver.located[session_id] = hi.Located(f"srq-{request_id}", session_id,
                                              tuple(questions or [question()]), True)
    bridge.on_request(kind="clarify", request_id=request_id, session_id=session_id,
                      session_key=f"k-{session_id}", prompt=prompt)
    bridge._apply("open", request_id)
    return bridge._items[request_id]


def owner(bridge, request_id="r1"):
    return hi.menu_owner(bridge._items[request_id])


def same_choice_pair():
    """两题、选项文案完全一样——串答的温床。"""
    return [question("q0", "方案一：是否采用 React？", ("是", "否")),
            question("q1", "方案二：是否采用 Vue？", ("是", "否"))]


# ── 1. 同一份选项的下一题不能被上一题的点击吃掉 ──────────────────────────


def test_same_label_next_question_is_not_answered_by_a_stale_click(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver, questions=same_choice_pair())
    first_owner = owner(bridge)
    resolver.remaining = [["q1"]]  # q0 锁上后还剩一题

    pet.clicks["是"] = "mimi"
    bridge._sweep()
    assert resolver.locks == [("srq-r1", "q0", "是")]
    assert item.locked == {"q0": "是"}

    # 复现动作：把 q0 那一次点击原样重放一遍（同一 owner、同一 label）
    bridge._answer(Runtime(), item, "是", first_owner)
    assert resolver.locks == [("srq-r1", "q0", "是")], "上一题的迟到点击不该答掉 q1"
    assert "q1" not in item.locked


def test_each_question_gets_its_own_owner(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver, questions=same_choice_pair())
    first = owner(bridge)
    resolver.remaining = [["q1"]]
    pet.clicks["是"] = "mimi"
    bridge._sweep()

    second = owner(bridge)
    assert second != first
    assert pet.menus[second] == ["是", "否"]      # 新题的菜单挂在新 owner 下
    assert first not in pet.menus                  # 旧菜单已经注销，不留两份同文案选项
    assert pet.of("/menu/item")


def test_current_owner_still_answers_the_current_question(pet, resolver, monkeypatch):
    """换成新 owner 之后，正常点击照旧能答——别把隔离做成「谁也答不了」。"""
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver, questions=same_choice_pair())
    resolver.remaining = [["q1"]]
    pet.clicks["是"] = "mimi"
    bridge._sweep()

    resolver.remaining = []
    pet.clicks["否"] = "mimi"
    bridge._sweep()
    assert resolver.locks == [("srq-r1", "q0", "是"), ("srq-r1", "q1", "否")]
    assert item.locked == {"q0": "是", "q1": "否"}


# ── 2. owner 的身份形状：epoch + 每题 generation，且不超菜单长度限制 ─────


def test_owner_carries_the_bridge_epoch_and_stays_short(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver)
    one, two = hi.MENU_OWNER, owner(bridge)
    assert two.startswith(f"{one}·")
    assert bridge._epoch in two
    assert len(two) <= 64, "owner 要能塞进宿主的 owner 字段"


def test_owner_uses_ascii_hex_epoch(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    assert 8 <= len(bridge._epoch) <= 16
    assert all(char in "0123456789abcdef" for char in bridge._epoch)


def test_a_new_process_rejects_the_old_process_owner(pet, resolver, monkeypatch):
    """Gateway 重启（新 epoch）后，重启前那条菜单的点击不该在新进程里生效。"""
    old = make(monkeypatch, resolver)
    open_one(old, resolver)
    stale = owner(old)

    fresh = make(monkeypatch, resolver)
    item = open_one(fresh, resolver)
    assert owner(fresh) != stale

    fresh._answer(Runtime(), item, "是", stale)
    assert resolver.locks == []


# ── 3. 重复提交 / 已锁的题不再结算 ──────────────────────────────────────


def test_duplicate_click_does_not_lock_the_same_question_twice(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = open_one(bridge, resolver, questions=same_choice_pair())
    resolver.remaining = [["q1"]]
    pet.clicks["是"] = "mimi"
    bridge._sweep()
    item.locked["q1"] = "否"  # 假装 q1 也已经在别处锁上了

    bridge._answer(Runtime(), item, "是", owner(bridge))
    assert resolver.locks == [("srq-r1", "q0", "是")]


# ── 4. 待处理清单重排后，旧 label 的点击不认 ────────────────────────────


def test_inbox_click_is_dropped_while_the_list_changes(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "端口？")
    open_one(bridge, resolver, "r2", "s2", "数据库？")
    assert list(bridge._inbox.values()) == ["r2"]
    stale_label = next(iter(bridge._inbox))
    rev = bridge._inbox_rev

    def repoll(runtime, target, wait_ms):
        if target == hi.INBOX_OWNER:
            # 点击在路上时清单被重排：label 换了归属
            with bridge._lock:
                bridge._inbox = {"1. 渲染服务？": "r9"}
                bridge._inbox_rev = rev + 1
            return [stale_label]
        return []

    monkeypatch.setattr(bridge, "_poll", repoll)
    bridge._sweep()
    assert bridge._active == "r1", "清单换了之后，旧的 label 点击不该把前台切走"


def test_native_resolve_of_a_background_request_clears_its_inbox_row(pet, resolver, monkeypatch):
    """原生界面先答了后台那条：待处理清单要立刻少一行，不留僵尸条目。"""
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "端口？")
    open_one(bridge, resolver, "r2", "s2", "数据库？")
    assert pet.menus[hi.INBOX_OWNER] == ["1. 数据库？"]

    bridge._apply("close", "r2")
    assert hi.INBOX_OWNER not in pet.menus
    assert bridge._active == "r1", "后台请求被答掉不该动前台"


def test_inbox_click_still_works_when_the_list_is_stable(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    open_one(bridge, resolver, "r1", "s1", "端口？")
    open_one(bridge, resolver, "r2", "s2", "数据库？")
    label = next(iter(bridge._inbox))

    def repoll(runtime, target, wait_ms):
        return [label] if target == hi.INBOX_OWNER else []

    monkeypatch.setattr(bridge, "_poll", repoll)
    bridge._sweep()
    assert bridge._active == "r2"
