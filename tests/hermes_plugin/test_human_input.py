"""human_input：clarify 就地作答、sudo / secret 只提示。

四条验收在这层各自对上一段代码：问句到气泡（目标 1）、点选项让网关接着跑（目标 2）、
原生界面先答时桌宠自己撤卡（目标 3）、sudo / secret 的值一个字节都不经过桌宠（目标 4）。
"""

from __future__ import annotations

import time
import urllib.parse

import pytest

from hermes.hermes_adapter import human_input as hi
from hermes.hermes_adapter.human_input import HumanInputBridge, Located


class RecordingSidecar:
    def __init__(self, runtime=None):
        self.runtime = runtime

    def current(self):
        return self.runtime


class Runtime:
    pid = 4242
    port = 3081
    token = "tok-secret"


class Pet:
    """桌宠端点的假实现：按路径分发，顺手记下每次调用（含 query）。"""

    def __init__(self, *, pets=("mimi",), state_pets=None, config_pets=None):
        self.calls = []
        self.state_pets = list(pets) if state_pets is None else list(state_pets)
        self.config_pets = list(pets) if config_pets is None else list(config_pets)
        self.menus: dict[str, list[str]] = {}
        self.clicks: dict[str, str] = {}
        self.overrides: dict[tuple[str, str], tuple[int, object]] = {}
        self.error: BaseException | None = None

    def __call__(self, port, method, path, *, token=None, payload=None, timeout=1.5):
        if self.error is not None:
            raise self.error
        base, _, raw = path.partition("?")
        query = {key: values[0] for key, values in urllib.parse.parse_qs(raw).items()}
        self.calls.append({"port": port, "method": method, "path": base, "query": query,
                           "token": token, "payload": payload, "timeout": timeout})
        forced = self.overrides.get((method, base))
        if forced is not None:
            return forced
        if base == "/state":
            return 200, {"counter": 1, "pets": {name: {} for name in self.state_pets}}
        if base == "/config":
            return 200, {"main": {"pets": [{"id": name, "display": "both"} for name in self.config_pets]}}
        if base == "/broadcast":
            return 200, {"ok": True}
        if base == "/bubble/clear":
            return 200, {"ok": True}
        if base == "/menu/item" and method == "POST":
            self.menus[payload["owner"]] = list(payload["labels"])
            return 200, {"ok": True}
        if base == "/menu/item" and method == "DELETE":
            removed = len(self.menus.pop(query.get("owner", ""), []))
            return 200, {"ok": True, "removed": removed}
        if base == "/menu/events":
            owner = query.get("owner", "")
            if owner not in self.menus:
                return 200, {"ok": False, "reason": "unknown-owner"}
            events: dict[str, object] = {label: None for label in self.menus[owner]}
            for label, pet in list(self.clicks.items()):
                if label in events:
                    events[label] = pet
                    self.clicks.pop(label)
            return 200, {"ok": True, "events": events}
        raise AssertionError(f"意外的端点：{method} {path}")

    def texts(self) -> list[str]:
        return [call["payload"]["text"] for call in self.calls if call["path"] == "/broadcast"]

    def of(self, base: str) -> list[dict]:
        return [call for call in self.calls if call["path"] == base]


class FakeResolver:
    """网关连接的替身：locate / lock / settle + start / stop，答案都记下来。"""

    def __init__(self):
        self.located: dict[str, Located] = {}
        self.locate_calls = 0
        self.locks: list[tuple[str, str, str]] = []
        self.settles: list[tuple[str, str, str]] = []
        self.remaining: list[object] = []
        self.answer: object = []
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def locate(self, session_id):
        self.locate_calls += 1
        return self.located.get(session_id) or self.located.get("")

    def lock(self, located, question_id, answer):
        self.locks.append((located.request_id, question_id, answer))
        return self.remaining.pop(0) if self.remaining else self.answer

    def settle(self, located, question_id, answer):
        self.settles.append((located.request_id, question_id, answer))
        return True


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """等请求表 / 空转都别真的睡。"""
    monkeypatch.setattr(hi, "LOCATE_TIMEOUT", 0.0)
    monkeypatch.setattr(hi, "LOCATE_STEP", 0.0)
    monkeypatch.setattr(hi, "IDLE_S", 0.0)


@pytest.fixture
def pet(monkeypatch):
    fake = Pet()
    monkeypatch.setattr(hi.api, "request", fake)
    return fake


@pytest.fixture
def resolver():
    return FakeResolver()


def make(monkeypatch, resolver, runtime=Runtime()):
    """手工驱动的桥：不起后台线程，测试自己调 _apply / _sweep。"""
    bridge = HumanInputBridge(RecordingSidecar(runtime), resolver=resolver)
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)
    return bridge


def question(qid="q0", text="用哪个端口？", choices=("3080 (Recommended)", "3081"), multi=False):
    entry = {"qid": qid, "question": text, "multi_select": multi}
    if choices is not None:
        entry["choices"] = list(choices)
    return entry


def owner(bridge, request_id="r1"):
    """这一代菜单的 owner：每次摆上前台都换一个，旧菜单的点击自然失效。"""
    return hi.menu_owner(bridge._items[request_id])


def ask(bridge, resolver, questions, *, request_id="r1", session_id="s1", prompt="用哪个端口？",
        batch=True, session_key="k1", platform="local"):
    """走一遍钩子 + 后台线程该做的事（钩子只入队，open 由 _apply 干）。"""
    resolver.located[session_id] = Located(f"srq-{request_id}", session_id, tuple(questions), batch)
    bridge.on_request(kind="clarify", request_id=request_id, session_id=session_id,
                      session_key=session_key, platform=platform, prompt=prompt)
    bridge._apply("open", request_id)
    return bridge._items[request_id]


# ── 目标 1：原生界面发出的 clarify 到得了桌宠 ───────────────────────────


def test_question_lands_in_the_pet_bubble(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])

    first = pet.of("/broadcast")[0]
    assert first["payload"]["text"] == "❓ 用哪个端口？ · 右键我选"
    assert first["query"] == {"pet": "mimi", "surface": "any"}
    assert first["payload"]["duration"] == hi.BUBBLE_MS
    assert first["payload"]["anim"] is False
    assert first["token"] == "tok-secret"
    # 选项挂进右键菜单，并且气泡补一句「怎么选」
    assert pet.menus[owner(bridge)] == ["3080 (Recommended)", "3081"]
    assert pet.texts()[-1].endswith("右键我选")


def test_multi_question_bubble_carries_the_index(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question("q0", "先问这个"), question("q1", "再问那个")])
    assert pet.texts()[-1].startswith("❓ 1/2 先问这个")


def test_open_question_only_notifies(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question("q0", "你想叫什么名字？", choices=None)])
    assert pet.menus == {}
    assert "开放式" in pet.texts()[-1]
    assert pet.texts()[-1].endswith("（开放式，直接在桌宠输入）")


def test_unknown_request_table_still_shows_the_question(pet, resolver, monkeypatch):
    """不在网关里（或请求表里没有）：只提示，不假装能答。"""
    bridge = make(monkeypatch, resolver)
    resolver.locate = lambda session_id: None
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="用哪个端口？")
    bridge._apply("open", "r1")

    assert pet.texts() == ["❓ 用哪个端口？"]
    assert pet.menus == {}
    assert bridge._items["r1"].located is False


def test_pet_not_running_is_silent(resolver, monkeypatch, pet):
    bridge = make(monkeypatch, resolver, runtime=None)
    ask(bridge, resolver, [question()])
    assert pet.calls == []


# ── 目标 2：桌宠答了，Hermes 接着跑 ────────────────────────────────────


def test_pet_click_answers_the_original_turn(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])

    pet.clicks["3081"] = "mimi"
    bridge._sweep()

    assert resolver.locks == [("srq-r1", "q0", "3081")]
    assert pet.menus == {}                      # 菜单撤掉
    assert pet.texts()[-1] == "✅ 已答：3081"   # 气泡留个回执
    assert pet.of("/bubble/clear") == []        # 回执要看得见，别立刻抹掉
    assert bridge._items == {}


def test_last_answer_hands_the_request_back(pet, resolver, monkeypatch):
    """最后一题锁上就算结：网关自己 publish request.cancel，不需要谁按「提交」。"""
    bridge = make(monkeypatch, resolver)
    item = ask(bridge, resolver, [question("q0"), question("q1", "尺寸？", ("小", "大"))])
    resolver.remaining = [["q1"]]  # 真实 lock_answer 返回「还没答的 qid」

    pet.clicks["3080 (Recommended)"] = "mimi"
    bridge._sweep()
    # 还有 q1：换下一题接着问，菜单换成第二题的选项
    assert item.locked == {"q0": "3080 (Recommended)"}
    assert pet.menus[owner(bridge)] == ["小", "大"]
    assert pet.texts()[-1].startswith("❓ 2/2 尺寸？")

    pet.clicks["大"] = "mimi"
    bridge._sweep()
    assert resolver.locks[-1] == ("srq-r1", "q1", "大")
    assert bridge._items == {}


def test_non_batch_request_is_settled_with_a_frame(pet, resolver, monkeypatch):
    """非批量的 clarify（ACP 一类）：直接回一帧答案。"""
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()], batch=False)

    pet.clicks["3081"] = "mimi"
    bridge._sweep()

    assert resolver.settles == [("srq-r1", "q0", "3081")]
    assert resolver.locks == []
    assert bridge._items == {}


def test_answer_that_arrives_after_the_request_is_gone_cleans_up(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])
    resolver.answer = None  # 请求已经没了（原生先答 / 超时）

    pet.clicks["3081"] = "mimi"
    bridge._sweep()

    assert pet.menus == {}
    assert pet.of("/bubble/clear") != []
    assert bridge._items == {}


def test_stale_label_is_ignored(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])
    bridge._answer(Runtime(), bridge._items["r1"], "上一个问题留下的标签")
    assert resolver.locks == []


# ── 目标 3：原生界面先答，桌宠自动撤销 ─────────────────────────────────


def test_native_answer_withdraws_bubble_and_menu(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])

    bridge.on_resolved(kind="clarify", request_id="r1", outcome="submitted")
    bridge._apply("close", "r1")

    assert resolver.locks == []                 # 桌宠没有替用户答
    assert pet.menus == {}                      # 菜单撤掉
    assert pet.of("/bubble/clear")[0]["query"] == {"pet": "mimi", "surface": "any"}
    assert bridge._items == {}


def test_resolved_before_display_still_cleans_up(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="x")
    bridge.on_resolved(kind="clarify", request_id="r1", outcome="cancelled")
    bridge._apply("close", "r1")
    assert pet.calls == []                      # 什么都没摆出去，也就没得撤
    assert bridge._items == {}


def test_menu_is_only_dropped_by_its_owner(pet, resolver, monkeypatch):
    """规则 A：后到的请求不抢台面；后台请求收尾时也不许动前台那条的菜单。"""
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()], request_id="r1")
    ask(bridge, resolver, [question("q0", "第二个问题")], request_id="r2")
    assert bridge._active == "r1"              # 先来的那条没被顶掉
    assert owner(bridge) in pet.menus

    bridge._drop_menu(Runtime(), bridge._items["r2"])   # 后台请求没有菜单，什么都不该删
    assert owner(bridge) in pet.menus
    bridge._drop_menu(Runtime(), bridge._items["r1"])
    assert owner(bridge) not in pet.menus               # 自己那一代撤掉了
    assert hi.INBOX_OWNER in pet.menus                  # 但 r2 还在清单里等着


def test_menu_lost_elsewhere_stops_polling(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = ask(bridge, resolver, [question()])
    pet.menus.pop(owner(bridge))               # 宿主重启，注册表清空
    bridge._sweep()
    assert item.menu == {}


# ── 目标 4：sudo / secret 只在桌宠上露个脸 ────────────────────────────


def test_sudo_is_a_notice_never_a_value_channel(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="sudo", request_id="r9", session_id="s1", prompt="sudo apt-get install jq")
    bridge._apply("open", "r9")

    assert pet.menus == {}                      # 没有选项，也没有自由文本通道
    assert resolver.locks == [] and resolver.settles == []
    assert pet.texts() == ["🔒 sudo 密码：sudo apt-get install jq（在 Hermes 界面输入）"]


def test_secret_is_a_notice_too(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="secret", request_id="r10", session_id="s1", prompt="API key ***")
    bridge._apply("open", "r10")

    assert pet.menus == {}
    assert resolver.locks == [] and resolver.settles == []
    assert pet.texts() == ["🔑 Hermes 需要密钥（在 Hermes 界面输入）"]


def test_sudo_notice_is_cleared_when_answered(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="sudo", request_id="r9", session_id="s1", prompt="sudo ls")
    bridge._apply("open", "r9")
    bridge.on_resolved(kind="sudo", request_id="r9", outcome="submitted")
    bridge._apply("close", "r9")

    assert pet.of("/bubble/clear")[0]["query"] == {"pet": "mimi", "surface": "any"}
    assert bridge._items == {}


def test_other_kinds_are_ignored(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="approval", request_id="r1", session_id="s1", prompt="rm -rf /")
    bridge.on_request(kind="clarify", request_id="", session_id="s1", prompt="无 id")
    assert bridge._items == {}
    assert bridge._queue.empty()
    assert pet.calls == []


# ── 端点细节 ─────────────────────────────────────────────────────────


def test_pet_id_falls_back_to_config(pet, resolver, monkeypatch):
    fake = Pet(state_pets=(), config_pets=("second",))
    monkeypatch.setattr(hi.api, "request", fake)
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="q")
    bridge._apply("open", "r1")

    assert [call["path"] for call in fake.calls[:2]] == ["/state", "/config"]
    assert fake.of("/broadcast")[0]["query"]["pet"] == "second"
    # 认下来之后就记着，不再每次问
    bridge.on_request(kind="clarify", request_id="r2", session_id="s1", prompt="q2")
    bridge._apply("open", "r2")
    assert [call["path"] for call in fake.calls].count("/state") == 1


def test_no_pet_id_means_no_traffic(pet, resolver, monkeypatch):
    empty = Pet(state_pets=(), config_pets=())
    monkeypatch.setattr(hi.api, "request", empty)
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="q")
    bridge._apply("open", "r1")
    assert [call["path"] for call in empty.calls] == ["/state", "/config"]


def test_transport_failure_never_escapes(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    pet.error = OSError("connection refused")
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="q")
    bridge._apply("open", "r1")          # 不抛
    bridge._sweep()                      # 不抛
    assert bridge._pet is None


def test_menu_registration_failure_only_hints(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    pet.overrides[("POST", "/menu/item")] = (200, {"ok": False, "reason": "too-many-owners"})
    ask(bridge, resolver, [question()])
    assert pet.menus == {}
    assert pet.texts()[-1].endswith("（去 Hermes 界面答）")
    assert bridge._items["r1"].menu == {}


def test_menu_labels_are_clipped_and_deduped():
    long_tail = "x" * 40
    labels = hi._menu_labels([f"选我{long_tail}", f"选我{long_tail}", "短", "   ", ""])
    assert labels[0][0] == "选我" + "x" * 29 + "…"
    assert labels[1][0] == "选我" + "x" * 26 + "…(2)"
    assert labels[2][0] == "短"
    assert len(labels) == 3                      # 空白选项直接丢掉，不占菜单位
    assert [len(label) for label, _ in labels[:2]] == [hi.LABEL_MAX, hi.LABEL_MAX]
    assert labels[1][1] == f"选我{long_tail}"   # 原文完整保留，答回去的还是它


def test_answer_uses_the_full_choice_text(pet, resolver, monkeypatch):
    long_choice = "y" * 40
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question("q0", "长选项？", (long_choice,))])
    truncated = [label for label in pet.menus[owner(bridge)]][0]
    assert len(truncated) <= hi.LABEL_MAX

    pet.clicks[truncated] = "mimi"
    bridge._sweep()
    assert resolver.locks == [("srq-r1", "q0", long_choice)]


def test_unknown_owner_stops_the_poll_without_failing(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = ask(bridge, resolver, [question()])
    pet.overrides[("GET", "/menu/events")] = (200, {"ok": False, "reason": "unknown-owner"})
    bridge._sweep()
    assert item.menu == {}


# ── 线程与队列 ───────────────────────────────────────────────────────


def test_hooks_drive_the_worker_thread(pet, resolver):
    """真起线程：钩子 → 气泡，全链路自己走到位。"""
    bridge = HumanInputBridge(RecordingSidecar(Runtime()), resolver=resolver)
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="用哪个端口？")
    deadline = time.monotonic() + 3.0
    try:
        while time.monotonic() < deadline and not pet.of("/broadcast"):
            time.sleep(0.01)
    finally:
        bridge.stop()
    assert pet.texts()[0] == "❓ 用哪个端口？"


def test_stop_is_idempotent_and_blocks_restart(pet, resolver, monkeypatch):
    bridge = HumanInputBridge(RecordingSidecar(Runtime()), resolver=resolver)
    monkeypatch.setattr(hi, "IDLE_S", 0.0)
    bridge.stop()
    bridge.stop()
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="q")
    assert bridge._thread is None


def test_full_queue_does_not_raise(resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    for index in range(bridge._queue.maxsize):
        bridge._queue.put_nowait(("open", f"x{index}"))
    bridge.on_request(kind="sudo", request_id="r1", session_id="s1", prompt="sudo ls")
    assert bridge._queue.full()


def test_unknown_request_id_is_a_noop(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge._apply("open", "nope")
    bridge._apply("close", "nope")
    assert pet.calls == []


def test_ask_text_and_notice_text_are_short():
    assert hi._ask_text("", 0, 0) == "❓ （无题面）"
    assert hi._ask_text("问", 2, 3) == "❓ 2/3 问"
    assert hi._clip("  多   空格\n 换行 ") == "多 空格 换行"
    assert hi._clip("一" * 80).endswith("…")
    assert len(hi._clip("一" * 80)) == hi.QUESTION_MAX
    assert hi._notice_text(hi._Item(kind="sudo", request_id="r", prompt="")) == (
        "🔒 需要 sudo 密码（在 Hermes 界面输入）"
    )


def test_on_resolved_without_id_or_for_unknown_request(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_resolved(kind="clarify", request_id="", outcome="submitted")
    bridge.on_resolved(kind="clarify", request_id="ghost", outcome="submitted")
    assert bridge._queue.empty()
    assert pet.calls == []


def test_unknown_job_kind_is_a_noop(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])
    bridge._apply("weird", "r1")
    assert bridge._items  # 什么都没变
    assert pet.menus[owner(bridge)] == ["3080 (Recommended)", "3081"]


def test_ensure_thread_reuses_the_live_worker(pet, resolver):
    bridge = HumanInputBridge(RecordingSidecar(Runtime()), resolver=resolver)
    try:
        bridge._ensure_thread()
        first = bridge._thread
        bridge._ensure_thread()
        assert bridge._thread is first
    finally:
        bridge.stop()


def test_loop_swallows_a_failing_job_and_a_failing_sweep(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.on_request(kind="sudo", request_id="r1", session_id="s1", prompt="sudo ls")
    monkeypatch.setattr(bridge, "_apply", lambda *args: (_ for _ in ()).throw(RuntimeError("boom")))
    sweeps = []

    def sweep():
        sweeps.append(1)
        if len(sweeps) == 1:
            raise RuntimeError("poll boom")
        bridge._stop.set()

    monkeypatch.setattr(bridge, "_sweep", sweep)
    bridge._loop()          # 两处 except 都走到，然后退出
    assert len(sweeps) == 2


def test_locate_retries_until_the_request_appears(pet, resolver, monkeypatch):
    monkeypatch.setattr(hi, "LOCATE_TIMEOUT", 1.0)
    monkeypatch.setattr(hi, "LOCATE_STEP", 0.01)
    bridge = make(monkeypatch, resolver)
    found = Located("srq-r1", "s1", (question(),), True)
    seen = []

    def locate(session_id):
        seen.append(session_id)
        return found if len(seen) > 2 else None

    monkeypatch.setattr(bridge._resolver, "locate", locate)
    item = bridge._items["r1"] = hi._Item(kind="clarify", request_id="r1", session_id="s1")
    assert bridge._locate(item) is found
    assert len(seen) == 3


def test_locate_deadline_starts_after_the_first_probe(pet, resolver, monkeypatch):
    """首次 ``locate`` 建订阅可阻塞数秒：这段不计入等待窗口，之后才起截止时间。"""
    clock = {"now": 100.0}
    monkeypatch.setattr(hi.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(hi, "LOCATE_TIMEOUT", 0.05)
    monkeypatch.setattr(hi, "LOCATE_STEP", 0.0)
    bridge = make(monkeypatch, resolver)
    found = Located("srq-r1", "s1", (question(),), True)
    seen = []

    def locate(session_id):
        seen.append(session_id)
        clock["now"] += 1.0  # 首次建订阅要 1 秒，远超 0.05 秒的窗口
        return found if len(seen) > 1 else None

    monkeypatch.setattr(bridge._resolver, "locate", locate)
    item = bridge._items["r1"] = hi._Item(kind="clarify", request_id="r1", session_id="s1")
    assert bridge._locate(item) is found
    assert len(seen) == 2


def test_queued_request_is_located_when_it_reaches_the_front(pet, resolver, monkeypatch):
    """排队时没落表（钩子先于发请求）：轮到它上前台时补定位，题面不能是空的。"""
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()], request_id="r1", session_id="s1")
    bridge.on_request(kind="clarify", request_id="r2", session_id="s2", prompt="第二题")
    bridge._apply("open", "r2")
    assert bridge._items["r2"].located is False

    resolver.located["s2"] = Located(
        "srq-r2", "s2", (question("q0", "第二题？", ("甲", "乙")),), True)
    bridge.on_resolved(kind="clarify", request_id="r1")
    bridge._apply("close", "r1")

    item = bridge._items["r2"]
    assert item.located is True
    assert pet.menus[owner(bridge, "r2")] == ["甲", "乙"]


def test_show_next_with_nothing_left_drops_the_menu(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = ask(bridge, resolver, [question()])
    item.questions = []
    bridge._show_next(Runtime(), item)
    assert item.menu == {}
    assert pet.menus == {}


def test_sweep_without_a_running_pet_is_a_noop(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])
    bridge._sidecar.runtime = None
    bridge._sweep()
    assert pet.of("/menu/events") == []


def test_sweep_exits_when_stopped(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    ask(bridge, resolver, [question()])
    bridge._stop.set()
    bridge._sweep()
    assert pet.of("/menu/events") == []


def test_poll_tolerates_odd_payloads(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = ask(bridge, resolver, [question()])
    pet.overrides[("GET", "/menu/events")] = (500, None)
    assert bridge._poll(Runtime(), item, 0) == []
    pet.overrides[("GET", "/menu/events")] = (200, {"ok": True, "events": None})
    assert bridge._poll(Runtime(), item, 0) == []
    pet.overrides[("GET", "/menu/events")] = (200, "nope")
    assert bridge._poll(Runtime(), item, 0) == []
    assert item.menu  # 非 unknown-owner 的失败不该把菜单标记清掉


def test_config_pets_are_filtered(pet, resolver, monkeypatch):
    """``/config`` 是 ``{条目: {pets: [...]}}``，坏条目要跳过，多只时优先桌面那只。"""
    fake = Pet(state_pets=())
    fake.overrides[("GET", "/config")] = (200, {
        "坏条目": "不是字典",
        "main": {"pets": ["坏的", {"id": ""}, {"id": "网页那只", "display": "web"},
                          {"id": "桌面那只", "display": "desktop"}]},
    })
    monkeypatch.setattr(hi.api, "request", fake)
    bridge = make(monkeypatch, resolver)
    assert bridge._pet_id(Runtime()) == "桌面那只"

    only_web = Pet(state_pets=())
    only_web.overrides[("GET", "/config")] = (200, {"main": {"pets": [{"id": "网页那只", "display": "web"}]}})
    monkeypatch.setattr(hi.api, "request", only_web)
    fresh = make(monkeypatch, resolver)
    assert fresh._pet_id(Runtime()) == "网页那只"

    broken = Pet(state_pets=())
    broken.overrides[("GET", "/config")] = (200, {"main": {"pets": "nope"}})
    monkeypatch.setattr(hi.api, "request", broken)
    assert make(monkeypatch, resolver)._pet_id(Runtime()) is None


def test_say_and_clear_need_a_pet(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = hi._Item(kind="clarify", request_id="r1")
    bridge._say(Runtime(), item, "没人听")
    bridge._clear(Runtime(), item)
    assert pet.calls == []


def test_close_keeps_the_receipt_bubble_when_we_answered(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    item = ask(bridge, resolver, [question()])
    item.self_answered = True
    bridge._close(item)
    assert pet.of("/bubble/clear") == []
    assert bridge._items == {}
    bridge._forget(item)  # 再忘一次也不出错


# ── _GatewayResolver：和网关公开 JSON-RPC 的契约 ──────────────────────


def row(rid, session_id="s1", questions=(), answers=None, method="clarify"):
    """``open_requests`` 里的一条（``OpenRequestEntry`` 的形状：``id`` / ``method`` / ``params``）。"""
    params = {"session_id": session_id, "questions": list(questions)}
    if answers:
        params["answers"] = dict(answers)
    return {"id": rid, "method": method, "params": params}


class FakeLink:
    """``GatewayLink`` 的替身：公开入口四个，调用都记下来。"""

    def __init__(self, rows=None, *, ready=True):
        self.rows = {sid: list(value) for sid, value in (rows or {}).items()}
        self._ready = ready
        self.lock_calls: list[tuple[str, str, str]] = []
        self.frames: list[tuple[str, dict]] = []
        self.lock_result: object = []
        self.lock_error: BaseException | None = None
        self.frame_error: BaseException | None = None
        self.rows_error: BaseException | None = None
        self.started = 0
        self.stopped = 0

    @property
    def ready(self):
        return self._ready

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def open_requests(self, session_id):
        if self.rows_error is not None:
            raise self.rows_error
        return list(self.rows.get(session_id) or [])

    def lock(self, request_id, question_id, answer):
        self.lock_calls.append((request_id, question_id, answer))
        if self.lock_error is not None:
            raise self.lock_error
        return self.lock_result

    def answer_frame(self, request_id, answers):
        self.frames.append((request_id, dict(answers)))
        if self.frame_error is not None:
            raise self.frame_error


def link_resolver(link):
    return hi._GatewayResolver(link=link)


def test_locator_reads_the_request_of_that_session():
    link = FakeLink({"s2": [row("srq-2", "s2")], "s1": [row("srq-1", "s1")]})
    found = link_resolver(link).locate("s2")
    assert found is not None and found.request_id == "srq-2"


def test_locator_never_answers_another_sessions_request():
    """钩子报的会话里没有请求：就算进程里只有一条别人的，也不接（评审第 3 点）。"""
    link = FakeLink({"s9": [row("srq-1", "s9")]})
    assert link_resolver(link).locate("s1") is None


def test_locator_skips_a_row_named_for_another_session():
    """同一份快照里混进别的会话的行：跳过它，只认钩子报的会话（评审第 3 点）。"""
    link = FakeLink({"s1": [row("srq-9", "s9"), row("srq-1", "s1")]})
    found = link_resolver(link).locate("s1")
    assert found is not None and found.request_id == "srq-1"


def test_locator_needs_a_session_id():
    link = FakeLink({"": [row("srq-1", "")]})
    assert link_resolver(link).locate("") is None


def test_locator_is_blind_until_the_link_is_ready():
    link = FakeLink({"s1": [row("srq-1", "s1")]}, ready=False)
    assert link_resolver(link).locate("s1") is None


def test_locator_ignores_other_methods():
    link = FakeLink({"s1": [row("srq-1", "s1", method="sudo")]})
    assert link_resolver(link).locate("s1") is None


def test_locator_survives_a_broken_link():
    link = FakeLink({"s1": [row("srq-1", "s1")]})
    link.rows_error = hi.GatewayLinkError("attach 还没完成")
    assert link_resolver(link).locate("s1") is None


def test_locator_filters_broken_questions_and_reads_locked_answers():
    link = FakeLink({"s1": [row("srq-1", "s1",
                                questions=[{"qid": "q0"}, "坏的", None],
                                answers={"q0": "已经答过的"})]})
    found = link_resolver(link).locate("s1")
    assert found is not None
    assert found.questions == ({"qid": "q0"},)
    assert found.batch is True
    assert found.locked == {"q0": "已经答过的"}


def test_lock_passes_the_answer_through():
    link = FakeLink({"s1": [row("srq-1", "s1")]})
    link.lock_result = ["q1"]
    resolver = link_resolver(link)
    located = Located("srq-1", "s1", ({"qid": "q0"},), True)

    assert resolver.lock(located, "q0", "选项原文") == ["q1"]
    assert link.lock_calls == [("srq-1", "q0", "选项原文")]


def test_lock_treats_expired_as_the_request_being_gone():
    """``clarify.lock`` 只认批量：``expired``（None）就是等待已结束，绝不补发应答帧。"""
    link = FakeLink({"s1": [row("srq-1", "s1", questions=[{"qid": "q0"}])]})
    link.lock_result = None
    resolver = link_resolver(link)

    assert resolver.lock(Located("srq-1", "s1", ({"qid": "q0"},), False), "q0", "3081") is None
    assert link.frames == []


def test_lock_turns_a_vanished_request_into_none():
    link = FakeLink({})  # 请求已经没了
    link.lock_result = None
    assert link_resolver(link).lock(Located("srq-1", "s1", (), True), "q0", "x") is None


def test_lock_turns_a_link_failure_into_none():
    link = FakeLink({"s1": [row("srq-1", "s1")]})
    link.lock_error = hi.GatewayLinkError("clarify.lock 被拒：permission_denied")
    assert link_resolver(link).lock(Located("srq-1", "s1", (), True), "q0", "x") is None


def test_settle_sends_the_same_frame_the_native_panel_does():
    link = FakeLink()
    resolver = link_resolver(link)
    located = Located("srq-1", "s1", (), False)

    assert resolver.settle(located, "q0", "3081") is True
    assert link.frames == [("srq-1", {"q0": "3081"})]


def test_settle_reports_a_dead_link():
    link = FakeLink()
    link.frame_error = hi.GatewayLinkError("连接已关闭")
    assert link_resolver(link).settle(Located("srq-1", "s1", (), False), "q0", "x") is False


def test_resolver_delegates_start_and_stop():
    link = FakeLink()
    resolver = link_resolver(link)
    resolver.start()
    resolver.stop()
    assert (link.started, link.stopped) == (1, 1)


def test_bridge_start_and_stop_reach_the_resolver(pet, resolver, monkeypatch):
    bridge = make(monkeypatch, resolver)
    bridge.start()
    bridge.stop()
    assert resolver.started == 1
    assert resolver.stopped == 1


# ── 真 resolver + 假网关连接 + 假桌宠：整条作答链路 ───────────────────


def test_real_resolver_answers_questions_one_by_one(pet, monkeypatch):
    """逐题作答：每题一次 ``clarify.lock``，最后一题锁上就不再碰连接。"""
    link = FakeLink({"s1": [row("srq-1", "s1",
                                questions=[{"qid": "q0", "question": "端口？", "choices": ["3080", "3081"]},
                                           {"qid": "q1", "question": "尺寸？", "choices": ["小", "大"]}])]})
    link.lock_result = ["q1"]
    bridge = HumanInputBridge(RecordingSidecar(Runtime()), resolver=link_resolver(link))
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)

    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="端口？\n尺寸？")
    bridge._apply("open", "r1")
    assert pet.menus[owner(bridge)] == ["3080", "3081"]

    pet.clicks["3080"] = "mimi"
    bridge._sweep()
    assert [call[1] for call in link.lock_calls] == ["q0"]
    assert pet.menus[owner(bridge)] == ["小", "大"]     # 换到第二题

    link.lock_result = []                               # 最后一题：网关自己结
    pet.clicks["大"] = "mimi"
    bridge._sweep()
    assert [(call[1], call[2]) for call in link.lock_calls] == [("q0", "3080"), ("q1", "大")]
    assert pet.menus == {}
    assert bridge._items == {}


def test_real_resolver_cleans_up_when_the_request_vanishes(pet, monkeypatch):
    """重复提交 / 请求已失效：``clarify.lock`` 回 None，桌宠这边只负责撤卡。"""
    link = FakeLink({"s1": [row("srq-1", "s1", questions=[{"qid": "q0", "choices": ["甲", "乙"]}])]})
    link.lock_result = None
    bridge = HumanInputBridge(RecordingSidecar(Runtime()), resolver=link_resolver(link))
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="选一个")
    bridge._apply("open", "r1")

    pet.clicks["甲"] = "mimi"
    bridge._sweep()
    assert len(link.lock_calls) == 1
    assert pet.menus == {}
    assert pet.of("/bubble/clear") != []
    assert bridge._items == {}

    # 再点一次也不会凭空多答一次（卡已经没了，菜单也注销了）
    pet.clicks["乙"] = "mimi"
    bridge._sweep()
    assert len(link.lock_calls) == 1


def test_real_resolver_resumes_where_the_native_panel_left_off(pet, monkeypatch):
    """原生界面先锁了 q0：桌宠从 q1 开始问，不把已答的题重问一遍。"""
    link = FakeLink({"s1": [row("srq-1", "s1",
                                questions=[{"qid": "q0", "question": "端口？", "choices": ["3080", "3081"]},
                                           {"qid": "q1", "question": "尺寸？", "choices": ["小", "大"]}],
                                answers={"q0": "3081"})]})
    bridge = HumanInputBridge(RecordingSidecar(Runtime()), resolver=link_resolver(link))
    monkeypatch.setattr(bridge, "_ensure_thread", lambda: None)
    bridge.on_request(kind="clarify", request_id="r1", session_id="s1", prompt="端口？\n尺寸？")
    bridge._apply("open", "r1")

    item = bridge._items["r1"]
    assert item.locked == {"q0": "3081"}
    assert pet.menus[owner(bridge)] == ["小", "大"]
    assert pet.texts()[-1].startswith("❓ 2/2 尺寸？")
