"""把人机输入（clarify / sudo / secret）桥到桌宠。

Hermes 每挡住一次等人输入，桌宠这边应该「看得见」，能就地答的还应该「答得了」：

* **clarify** —— 问句写进气泡，选项写进右键菜单的「更多」里；桌宠点一下选项就等于
  在 Hermes 界面上点了一下（走 ``clarify.lock``）。最后一题锁上时网关自己把请求结掉，
  原任务照常跑下去，不需要谁去按「提交」。原生界面先答了，``on_human_input_resolved``
  一到就把气泡和菜单一起收掉。
* **sudo / secret** —— 只提示「去 Hermes 界面输入」。密码与密钥一个字节都不经过桌宠：
  Hermes 的这两个请求只认 viewer 的应答帧，插件的钩子拿不到值，这里也就不假装能拿到。

为什么这么接：``tools/human_input_hooks.py`` 的两个钩子是纯观察者（返回值被忽略、payload
里没有答案），所以答案通道只能走网关给客户端留的公开面。桌宠以「挂接的网关客户端」身份
连上去（``gateway_link``）：只订阅钩子报的那一个会话，从 ``session.resume`` /
``session.events.since`` 的 ``open_requests`` 读题面，作答走 ``clarify.lock``（批量）或
一帧应答（非批量）。两条都过核心的 ``may_settle``——「attached + ``session:respond``」：
不碰 ``gateway.session_server_requests`` 的任何私有字段，也不自己判「谁有权答」。
「只答钩子报的那个会话」因此是核心规则的直接结果：连接只订阅了它，别的 profile / 别的
会话的请求根本不在视野里。

已知边界（都是如实的能力边界，不是待办）：

* 连接没就绪（attach 还没完成）时只显示题面、不接答：``locate`` 返回 None，绝不去猜。
* 开放式问题（没有 choices）现在可在桌宠输入框作答，文本经 ``answer_text`` 动作回传。
* 菜单 label 上限 32 字符（``/menu/item`` 的 LABEL_MAX），长选项靠本模块的映射表还原。
* multi_select 问题只能单选作答（回来的是一元素列表）。
* 消息平台（Telegram/QQ）的 clarify 走 ``tools/clarify_gateway`` 的文本通道，不在这条桥上：
  桌宠只跟本机网关的 clarify 请求打交道。
"""

from __future__ import annotations

import logging
import os
import queue
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Optional

from . import api
from .foreground import choose_active
from .gateway_link import GatewayLink, GatewayLinkError

_log = logging.getLogger("dsh_pet_hermes")

#: 右键菜单的 owner：同时也是「更多」里的一级分组名（label 重名时才显示出来）。
MENU_OWNER = "Hermes 提问"

#: 待处理清单的菜单 owner（手动切会话用）。
INBOX_OWNER = "Hermes 待处理"

#: 桥实例的进程级代次前缀长度（ASCII hex）。Gateway 重启 = 新 epoch，
#: 重启前那些菜单 owner 在新进程里一律对不上号。
EPOCH_HEX = 12

#: 退役 owner 的墓碑上限与存活时长：只用来在日志里认出「这一代已经作废」。
RETIRED_MAX = 256
RETIRED_TTL = 600.0


def _new_epoch() -> str:
    """进程启动时掷一次：8–16 位 ASCII hex，够短（owner 有长度上限）也够不撞。"""
    return "".join(secrets.choice("0123456789abcdef") for _ in range(EPOCH_HEX))

#: 菜单项上限，与 dsh-pet 的 ``host/menu.ts`` 的 LABEL_MAX 一致（超了整批注册都会被拒）。
LABEL_MAX = 32

#: 气泡停留时长。真正的收起来自 resolved 钩子，这个数只是「钩子没来」时的兜底。
BUBBLE_MS = 180_000

#: 等请求出现在网关里的上限：钩子在请求发出去之前触发，得等它落表。
LOCATE_TIMEOUT = 2.0
LOCATE_STEP = 0.05

#: 菜单长轮询的挂起时长；一次挂起 = 一次本机请求，比死循环轮询省得多。
MENU_WAIT_MS = 400

#: 没有待处理项时的空转间隔。
IDLE_S = 0.2

#: 气泡里问句的最大长度（桌面气泡只有一两行，再长会被截断）。
QUESTION_MAX = 60

#: 只桥这三种；``approval``（危险命令确认）留给终端自己的提示，桌宠不掺和。
KINDS = ("clarify", "sudo", "secret")

#: 桌宠点完选项后那句确认气泡挂多久。
DONE_MS = 4_000


def _clip(text: str, limit: int = QUESTION_MAX) -> str:
    """按码点截断并补省略号；空白先压成单个空格（气泡只有一两行）。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: max(0, limit - 1)] + "…"


def _menu_labels(choices: list[str]) -> list[tuple[str, str]]:
    """把选项原文收成菜单 label：``[(label, 原文)]``。

    label 超长就截断并补省略号；截断后撞车的加 ``(2)``、``(3)`` 区分——菜单是整体覆盖语义，
    同一 owner 内 label 重复会被去重，去重掉的选项就等于从菜单里消失了。
    """
    out: list[tuple[str, str]] = []
    used: set[str] = set()
    for choice in choices:
        full = " ".join(str(choice or "").split())
        if not full:
            continue
        label = full if len(full) <= LABEL_MAX else full[: LABEL_MAX - 1] + "…"
        unique, index = label, 1
        while unique in used:  # 撞车了就加序号，序号本身也受 32 字符限制
            index += 1
            suffix = f"…({index})"
            unique = label[: LABEL_MAX - len(suffix)] + suffix
        used.add(unique)
        out.append((unique, full))
    return out


def _first_question(item: "_Item") -> str:
    """这条请求的第一道题面：会话标题与待处理清单都用它当名字。"""
    for question in item.questions:
        text = str(question.get("question") or "").strip()
        if text:
            return text
    return ""


# ── 网关侧：以挂接的客户端身份读题面、作答 ──────────────────────────────


@dataclass(frozen=True)
class Located:
    """一个还挂在网关里的 clarify 请求（公开快照，来自 ``open_requests``）。"""

    request_id: str
    session_id: str
    questions: tuple[dict[str, Any], ...]
    batch: bool
    #: 网关说已经锁上的题（原生界面先答过的）：桌宠接着往后问，不重问一遍。
    locked: dict[str, str] = field(default_factory=dict)


class _GatewayResolver:
    """用 ``GatewayLink`` 定位并作答：全部走公开 JSON-RPC，不读网关进程内的状态。

    ``locate`` 只可能返回钩子报的那个会话的请求——连接只订阅了它，别的 profile / 别的
    会话的请求根本不在 ``open_requests`` 里。「答错会话」不再靠本模块自己判断。
    """

    def __init__(self, link: Any = None) -> None:
        self._link = link if link is not None else GatewayLink()

    def start(self) -> None:
        """后台建连（幂等）。attach 一次要 10–18 秒，不能等第一次提问才连。"""
        self._link.start()

    def stop(self) -> None:
        self._link.stop()

    @property
    def ready(self) -> bool:
        return bool(getattr(self._link, "ready", False))

    def locate(self, session_id: str) -> Optional[Located]:
        """找这个会话正在等的 clarify；没有 / 连不上都返回 None（只看不答）。"""
        if not session_id or not self.ready:
            return None
        try:
            rows = self._link.open_requests(session_id)
        except GatewayLinkError as exc:
            _log.debug("dsh-pet 读不到 %s 的待答请求：%s", session_id, exc)
            return None
        for row in rows:
            if not isinstance(row, dict) or str(row.get("method") or "") != "clarify":
                continue
            request_id = str(row.get("id") or "")
            if not request_id:
                continue
            params = row.get("params") if isinstance(row.get("params"), dict) else {}
            owner = str(params.get("session_id") or "")
            if owner and owner != session_id:
                continue  # 不是这个会话的请求：一个字节都不动
            questions = tuple(entry for entry in (params.get("questions") or [])
                              if isinstance(entry, dict))
            locked = params.get("answers") if isinstance(params.get("answers"), dict) else {}
            return Located(
                request_id, session_id, questions, True,
                {str(qid): str(value) for qid, value in locked.items() if isinstance(value, str)},
            )
        return None

    def lock(self, located: Located, question_id: str, answer: str) -> Optional[list[str]]:
        """锁一题；返回还没答的 qid（空列表 = 这次请求结掉了），None = 请求不在了。

        核心的 ``clarify.lock`` 只认批量（``qids``）：批量的每一题逐次锁，最后一题锁上时
        网关自己把请求结掉。``expired``（``None``）就是「等待已经结束」——超时、被取消、
        或者原生界面先答完了；这时一律当请求没了，绝不再补一帧。
        """
        try:
            remaining = self._link.lock(located.request_id, question_id, answer)
        except GatewayLinkError as exc:
            _log.debug("dsh-pet clarify.lock 失败：%s", exc)
            return None
        return remaining

    def settle(self, located: Located, question_id: str, answer: str) -> bool:
        """非批量请求：回一帧 ``{answers, outcome}``，形状与原生面板回的一样。

        应答帧按 JSON-RPC 不产生回复，所以这里只能确认「发出去了」；请求是否被核心收下，
        由核心的 ``may_settle`` 决定，发错会话的帧会被它静默丢掉。
        """
        try:
            self._link.answer_frame(located.request_id, {question_id: answer})
            return True
        except GatewayLinkError as exc:
            _log.debug("dsh-pet 应答帧发不出去：%s", exc)
            return False

def menu_owner(item: "_Item") -> str:
    """这条请求的菜单 owner：同一时刻只挂一个，迟到的点击按 owner 就能判废。"""
    return item.owner or MENU_OWNER


def _profile_id() -> str:
    """当前 Gateway 的 profile 身份（profile 名 = HERMES_HOME 的末段）。

    ``session_id`` 只在 profile 内唯一，所以身份键必须带上它。
    """
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return os.path.basename(str(get_hermes_home())) or "default"
    except Exception:  # noqa: BLE001 - 老版本 / 非 Hermes 进程
        return ""


# ── 桥本体 ────────────────────────────────────────────────────────────


@dataclass
class _Item:
    """一次等待中的人机输入在桌宠这边的投影。"""

    kind: str
    request_id: str
    session_id: str = ""
    session_key: str = ""
    platform: str = ""
    prompt: str = ""
    questions: list[dict[str, Any]] = field(default_factory=list)
    located: bool = False
    srq: str = ""
    batch: bool = False
    #: 已经锁上的答案（qid → 选项原文）
    locked: dict[str, str] = field(default_factory=dict)
    #: 当前挂出去的菜单：label → (qid, 选项原文)
    menu: dict[str, tuple[str, str]] = field(default_factory=dict)
    pet: str = ""
    #: 这个答案是桌宠自己给的：气泡留着当回执，不跟着 resolved 一起清掉。
    self_answered: bool = False
    outcome: str = ""
    # ── 多会话身份（3.5 的完整身份键：profile + session + request + question）──
    profile_id: str = ""
    #: 请求创建时间（FIFO 用）；钩子一到就记，不看谁先摆上桌宠。
    created: float = 0.0
    #: 上前台时分配的代次：菜单 owner 带上它，迟到点击不会算到后来的请求头上。
    generation: int = 0
    #: 这条请求的菜单 owner（每代一个，点错了也认得出来是谁的）。
    owner: str = ""
    #: 真正注册到宿主上的那个 owner（注销时按它删，别按「当前」的）。
    menu_owner_used: str = ""
    #: 当前挂在菜单上的是哪一题：``(qid, (label, ...))``。变了就得换一代 owner。
    shown_key: Optional[tuple[str, tuple[str, ...]]] = None
    active: bool = False


class HumanInputBridge:
    """钩子 → 队列 → 后台线程 → （气泡 + 菜单 + 答案）的单向桥。"""

    def __init__(self, sidecar: Any, *, resolver: Any = None) -> None:
        self._sidecar = sidecar
        self._resolver = resolver if resolver is not None else _GatewayResolver()
        self._queue: "queue.Queue[tuple[str, str]]" = queue.Queue(maxsize=64)
        self._lock = threading.Lock()
        #: request_id → _Item（正在等待回答的那几次）
        self._items: dict[str, _Item] = {}
        self._pet: Optional[str] = None
        #: 当前挂着菜单/气泡的那条请求（台面上只有一条，规则 A/B）
        self._active: Optional[str] = None
        self._generation = 0
        #: 本桥实例的代次前缀（进程级）。Gateway 重启即换，旧 owner 自动失效。
        self._epoch = _new_epoch()
        #: 已作废的 owner（只用于日志/取证，判废靠 owner 字符串本身）
        self._retired: dict[str, float] = {}
        #: 「Hermes 待处理」菜单：label → request_id（手动切会话用，规则 C）
        self._inbox: dict[str, str] = {}
        #: 清单版本：label→request 映射一变就 +1，用来丢弃「重排前渲染」的点击
        self._inbox_rev = 0
        #: session_key → 会话状态（3.1 的 SessionState）
        self._sessions: dict[str, dict[str, Any]] = {}
        #: 用户固定（图钉）的会话键：profile|session
        self._pinned: set[str] = set()
        self._menu_owner: Optional[tuple[str, str]] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    # ── 生命周期 ──────────────────────────────────────────────────────
    def start(self) -> None:
        """预热网关连接：attach 要 10–18 秒，等第一次提问才连就来不及了。"""
        starter = getattr(self._resolver, "start", None)
        if callable(starter):
            try:
                starter()
            except Exception:  # noqa: BLE001 - 连不上就退回「只看不答」
                _log.warning("dsh-pet 网关连接起不来", exc_info=True)

    # ── 钩子回调：只记一笔 + 入队，立即返回 ────────────────────────────
    def on_request(self, *, kind: Any = "", request_id: Any = "", session_id: Any = None,
                   session_key: Any = None, platform: Any = None, prompt: Any = "",
                   **kwargs: Any) -> None:
        """Hermes 要拦住等人输入了：记下这一次，交给后台线程去摆到桌宠上。"""
        name = str(kind or "").strip()
        rid = str(request_id or "").strip()
        if name not in KINDS or not rid:
            return
        item = _Item(
            kind=name,
            request_id=rid,
            profile_id=_profile_id(),
            created=time.time(),
            session_id=str(session_id or ""),
            session_key=str(session_key or ""),
            platform=str(platform or ""),
            prompt=str(prompt or ""),
        )
        with self._lock:
            self._items[rid] = item
        self._enqueue("open", rid)

    def on_resolved(self, *, kind: Any = "", request_id: Any = "", outcome: Any = "", **kwargs: Any) -> None:
        """这次人机输入结束了（谁答的都一样）：气泡与菜单一起收掉。"""
        rid = str(request_id or "").strip()
        if not rid:
            return
        with self._lock:
            item = self._items.get(rid)
        if item is None:
            return
        item.outcome = str(outcome or "")
        self._enqueue("close", rid)

    def stop(self) -> None:
        """停掉后台线程（插件卸载 / 进程退出时收尾，幂等）。"""
        self._stop.set()
        stopper = getattr(self._resolver, "stop", None)
        if callable(stopper):
            try:
                stopper()
            except Exception:  # noqa: BLE001 - 收尾失败不该盖住别的清理
                pass

    # ── 后台线程 ──────────────────────────────────────────────────────
    def _enqueue(self, what: str, request_id: str) -> None:
        self._ensure_thread()
        try:
            self._queue.put_nowait((what, request_id))
        except queue.Full:  # 队列满 = 后台线程卡住了，丢掉这次也不该拖垮钩子
            _log.debug("dsh-pet 人机输入队列已满，丢弃 %s", request_id)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name="dsh-pet-human-input", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._queue.get(timeout=IDLE_S)
            except queue.Empty:
                job = None
            if job is not None:
                try:
                    self._apply(*job)
                except Exception:  # noqa: BLE001 - 一次失败不该让整条桥停摆
                    _log.warning("dsh-pet 人机输入处理失败", exc_info=True)
            try:
                self._sweep()
            except Exception:  # noqa: BLE001
                _log.debug("dsh-pet 菜单轮询失败", exc_info=True)

    def _apply(self, what: str, request_id: str) -> None:
        with self._lock:
            item = self._items.get(request_id)
        if item is None:
            return
        if what == "close":
            self._close(item)
        elif what == "open":
            self._open(item)

    # ── 打开一次提示 ──────────────────────────────────────────────────
    def _open(self, item: _Item) -> None:
        runtime = self._sidecar.current()
        if runtime is None:
            return  # 桌宠没跑：什么都不做，原生界面照常
        pet = self._pet_id(runtime)
        if not pet:
            return
        item.pet = pet
        self._session_state(item)
        if item.kind != "clarify":
            self._say(runtime, item, _notice_text(item))
            return
        # 规则 A：台面上已经有在处理的请求时不换人，新请求只进队列
        self._pump(runtime)
        located = self._locate(item)
        if located is None:
            if self._active == item.request_id:
                self._say(runtime, item, _ask_text(_clip(item.prompt), 0, 0))
            _log.debug("dsh-pet 没有找到 clarify 请求（session=%s），只提示不接答", item.session_id)
            return
        if self._active == item.request_id:
            self._refresh(runtime)
        else:
            self._register_inbox(runtime)  # 后台请求进清单，用户点一下就能切过去

    # ── 多会话：会话状态 / 全局 Inbox / 前台调度（3.1–3.3）────────────
    def _session_state(self, item: _Item) -> dict[str, Any]:
        """这条请求所属会话的状态；身份键是 ``profile + session``，不是裸 session_id。"""
        key = f"{item.profile_id}|{item.session_key or item.session_id}"
        state = self._sessions.get(key)
        if state is None:
            state = {
                "profile_id": item.profile_id,
                "session_id": item.session_id,
                "session_key": item.session_key,
                "title": _clip(_first_question(item) or item.prompt, 24),
                "status": "waiting",
                "pending": [],
                "last_event_time": time.time(),
                "last_user_activity": item.created or time.time(),
            }
            self._sessions[key] = state
        if item.request_id not in state["pending"]:
            state["pending"].append(item.request_id)
        state["status"] = "waiting"
        state["last_event_time"] = time.time()
        return state

    def inbox(self) -> list[dict[str, Any]]:
        """全局待处理队列（FIFO）：给测试与将来的管理面板读。"""
        with self._lock:
            items = sorted(self._items.values(), key=lambda entry: entry.created)
            active = self._active
        out = []
        for item in items:
            state = self._sessions.get(f"{item.profile_id}|{item.session_key or item.session_id}") or {}
            out.append({
                "request_id": item.request_id,
                "profile_id": item.profile_id,
                "session_id": item.session_id,
                "session_key": item.session_key,
                "title": state.get("title") or "",
                "status": state.get("status") or "waiting",
                "kind": item.kind,
                "question": _first_question(item) or _clip(item.prompt, 40),
                "active": item.request_id == active,
                "created": item.created,
            })
        return out

    def _pump(self, runtime: Any) -> None:
        """台面上永远只有一条：交给 foreground.choose_active 决定选谁（规则 B）。"""
        with self._lock:
            if self._active and self._active in self._items:
                return   # 已经在显示的请求不换：后台冒出来的不许顶掉它
            requests = [{
                "request_id": entry.request_id,
                "profile_id": entry.profile_id,
                "session_id": entry.session_id,
                "session_key": entry.session_key,
                "kind": entry.kind,
                "status": "submitting" if entry.self_answered else "waiting",
                "created": entry.created,
            } for entry in self._items.values()]
            sessions = {key: dict(value) for key, value in self._sessions.items()}
            pinned = set(self._pinned)
        chosen = choose_active(requests, sessions=sessions, pinned=pinned, current=self._active)
        item = self._items.get(chosen) if chosen else None
        if item is not None:
            self._activate(runtime, item)

    # ── 固定 / 取消固定（Task 5：面板上那颗图钉）─────────────────────
    def set_pinned(self, session_key: str, pinned: bool = True) -> bool:
        """固定某个会话：调度时它在时间打平的情况下优先。返回是否有变化。"""
        key = str(session_key or "").strip()
        if not key:
            return False
        with self._lock:
            if pinned:
                if key in self._pinned:
                    return False
                self._pinned.add(key)
            else:
                if key not in self._pinned:
                    return False
                self._pinned.discard(key)
            return True

    @property
    def pinned(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._pinned))

    def _activate(self, runtime: Any, item: _Item) -> None:
        """把一条请求摆上前台：新代次 = 新 owner，旧菜单的迟到点击就此失效。"""
        if item.kind == "clarify" and not item.located:
            # 排队期间钩子先于落表：轮到它上前台时补一次定位，否则题面是空的。
            # 定位可能阻塞数秒，必须放在锁外（钩子与快照读都靠这把锁）。
            self._locate(item)
        with self._lock:
            self._bump_locked(item)
            item.active = True
            self._active = item.request_id
        self._refresh(runtime)

    def _bump_locked(self, item: _Item) -> str:
        """给这条请求换一代 owner（调用方必须持有 ``self._lock``）。

        owner 形如 ``Hermes 提问·<epoch>.<generation>``：epoch 管「跨进程」，
        generation 管「跨题 / 跨次上前台」。同一个 clarify 里的每一题各占一代，
        所以「上一题那一次点击」的 owner 在下一题上不再成立。
        """
        if item.owner:
            self._retired[item.owner] = time.monotonic()
            if len(self._retired) > RETIRED_MAX:
                now = time.monotonic()
                for owner, seen in list(self._retired.items()):
                    if now - seen > RETIRED_TTL:
                        self._retired.pop(owner, None)
                extra = len(self._retired) - RETIRED_MAX
                for owner in list(self._retired)[: max(0, extra)]:
                    self._retired.pop(owner, None)
        self._generation += 1
        item.generation = self._generation
        item.owner = f"{MENU_OWNER}·{self._epoch}.{item.generation}"
        return item.owner

    def _refresh(self, runtime: Any) -> None:
        """重画前台：当前题面 + 选项菜单 + 待处理清单。"""
        with self._lock:
            item = self._items.get(self._active) if self._active else None
        if item is None:
            return
        self._show_next(runtime, item)
        self._register_inbox(runtime)

    def _focus(self, runtime: Any, request_id: str) -> None:
        """手动切前台（规则 C）：只改展示，不动任何会话的执行状态。"""
        with self._lock:
            item = self._items.get(request_id)
            if item is None or item.kind != "clarify":
                return
            previous = self._items.get(self._active) if self._active else None
            if previous is item:
                return
            self._bump_locked(item)
            item.active = True
            self._active = request_id
            # 用户主动切过来 = 这个会话「最近主动交互」过，调度打平时它优先
            state = self._sessions.get(f"{item.profile_id}|{item.session_key or item.session_id}")
            if state is not None:
                state["last_user_activity"] = time.time()
        if previous is not None:
            self._drop_menu(runtime, previous)
            previous.menu = {}
        self._refresh(runtime)

    def _register_inbox(self, runtime: Any) -> None:
        """「Hermes 待处理」：别的会话还有几条等着，点一下就切过去。"""
        with self._lock:
            others = sorted((entry for entry in self._items.values()
                             if entry.kind == "clarify" and entry.request_id != self._active),
                            key=lambda entry: entry.created)
        if not others:
            self._drop_inbox(runtime)
            return
        labels: list[str] = []
        mapping: dict[str, str] = {}
        for index, entry in enumerate(others[:20]):
            state = self._sessions.get(f"{entry.profile_id}|{entry.session_key or entry.session_id}") or {}
            label = f"{index + 1}. {_clip(state.get('title') or '待处理', 20)}"
            labels.append(label)
            mapping[label] = entry.request_id
        with self._lock:
            if mapping != self._inbox:
                self._inbox_rev += 1  # 映射变了：重排前渲染的点击从此不认
            self._inbox = mapping
        self._request(runtime, "POST", "/menu/item", token=runtime.token,
                      payload={"owner": INBOX_OWNER, "labels": labels, "target": "both"}, timeout=1.5)

    def _drop_inbox(self, runtime: Any) -> None:
        with self._lock:
            had, self._inbox = bool(self._inbox), {}
            if had:
                self._inbox_rev += 1
        if not had:
            return
        path = "/menu/item?" + urllib.parse.urlencode({"owner": INBOX_OWNER})
        self._request(runtime, "DELETE", path, token=runtime.token, timeout=1.5)

    def _locate(self, item: _Item) -> Optional[Located]:
        """等请求出现在网关里：钩子先于发请求触发，得等它落表。

        首次 ``locate`` 要建会话订阅（冷启动可达数秒），这段不算等待窗口：
        截止时间从它返回之后才开始计，否则请求刚落表就会被误判成「没有」。
        """
        deadline: Optional[float] = None
        while True:
            found = self._resolver.locate(item.session_id)
            if found is not None:
                item.located = True
                item.srq = found.request_id
                item.batch = found.batch
                item.questions = list(found.questions)
                if found.locked:
                    item.locked.update(found.locked)
                return found
            if deadline is None:
                deadline = time.monotonic() + LOCATE_TIMEOUT
            if time.monotonic() >= deadline or self._stop.is_set():
                return None
            time.sleep(LOCATE_STEP)

    def _show_next(self, runtime: Any, item: _Item) -> None:
        """把下一道还没答的题摆上台面（题面进气泡，选项进右键菜单）。

        换题 = 换 owner：上一题那份菜单先注销，再按新代次注册下一题。这样「上一题
        的同名选项点击」在下一题上是过期 owner，``_answer`` 一律判废。
        """
        question = next((q for q in item.questions if str(q.get("qid") or "") not in item.locked), None)
        if question is None:
            self._drop_menu(runtime, item)
            item.menu = {}
            item.shown_key = None
            return
        qid = str(question.get("qid") or "")
        index = [str(q.get("qid") or "") for q in item.questions].index(qid) + 1
        total = len(item.questions)
        text = _clip(str(question.get("question") or ""))
        choices = [str(choice) for choice in (question.get("choices") or []) if str(choice or "").strip()]
        labels = _menu_labels(choices) if choices else []
        key = (qid, tuple(label for label, _ in labels))
        if item.shown_key != key:  # 题变了 / 选项映射变了：换一代 owner
            self._drop_menu(runtime, item)
            item.menu = {}
            with self._lock:
                self._bump_locked(item)
            item.shown_key = key
        if not choices:
            item.menu = {}
            self._say(runtime, item, _ask_text(text, index, total) + "（开放式，直接在桌宠输入）")
            return
        ok = self._register_menu(runtime, item, [label for label, _ in labels])
        if not ok:
            item.menu = {}
            self._say(runtime, item, _ask_text(text, index, total) + "（去 Hermes 界面答）")
            return
        item.menu = {label: (qid, full) for label, full in labels}
        pending = len([entry for entry in self._items.values() if entry.kind == "clarify"])
        hint = f"（共 {pending} 条待处理）" if pending > 1 else ""
        self._say(runtime, item, _ask_text(text, index, total) + hint + " · 右键我选")

    # ── 菜单轮询与作答 ────────────────────────────────────────────────
    def _sweep(self) -> None:
        """前台菜单挂一次长轮询，顺手把点过的标签交回去；待处理清单点一下就切前台。"""
        if self._stop.is_set():
            return
        with self._lock:
            item = self._items.get(self._active) if self._active else None
            inbox = dict(self._inbox)
        if (item is None or not item.menu) and not inbox:
            time.sleep(IDLE_S)
            return
        runtime = self._sidecar.current()
        if runtime is None:
            return
        if item is not None and item.menu:
            owner = menu_owner(item)
            for label in self._poll(runtime, owner, MENU_WAIT_MS):
                self._answer(runtime, item, label, owner)
        if inbox and not self._stop.is_set():
            with self._lock:
                rev = self._inbox_rev
            for label in self._poll(runtime, INBOX_OWNER, 0):
                with self._lock:
                    if self._inbox_rev != rev:
                        break  # 点击在路上时清单被重排：这一批 label 已不认账
                    request_id = self._inbox.get(label)
                if request_id:
                    self._focus(runtime, request_id)


    def _poll(self, runtime: Any, owner: str, wait_ms: int) -> list[str]:
        """问宿主「这个 owner 有什么被点了」，返回被点过的 label。"""
        path = "/menu/events?" + urllib.parse.urlencode({"owner": owner, "wait": wait_ms})
        status, data = self._request(
            runtime, "GET", path, token=runtime.token, timeout=wait_ms / 1000.0 + 2.0
        )
        if status != 200 or not isinstance(data, dict) or not data.get("ok"):
            reason = (data or {}).get("reason") if isinstance(data, dict) else None
            if reason == "unknown-owner":  # 菜单被清掉了（宿主重启 / 别人注销）：别再空转
                with self._lock:
                    for entry in self._items.values():
                        if menu_owner(entry) == owner:
                            entry.menu = {}
                    if owner == INBOX_OWNER:
                        self._inbox = {}
            return []
        events = data.get("events")
        if not isinstance(events, dict):
            return []
        return [label for label, pet in events.items() if pet]


    def _answer(self, runtime: Any, item: _Item, label: str, owner: str = "") -> None:
        """桌宠点了一个选项：把这个答案交给网关，等于原生面板点了一下。"""
        if owner and owner != menu_owner(item):
            return  # 上一代菜单的迟到点击：绝不能拿去答别的请求
        if item.request_id != self._active:
            return  # 只有摆在前台的那条能被作答（规则 A / C）
        qid, full = item.menu.get(label, ("", ""))
        if not qid:
            return  # 上一拍的过期点击
        self._settle_answer(runtime, item, qid, full)

    def answer_free_text(self, runtime: Any, item: _Item, question_id: str, text: str) -> bool:
        """桌宠输入框交上来的自由文本：锁进对应题目，等价于原生界面敲字。

        只接受开放式问题（该题没有 choices 且还没被答过）；返回是否真的结算出去。
        调用方（结构化动作消费者）据返回值决定回执是 ``submitted`` 还是 ``rejected``。
        """
        if item.request_id != self._active:
            return False  # 只有前台请求能作答（规则 A / C）
        question = next((q for q in item.questions if str(q.get("qid") or "") == question_id), None)
        if question is None:
            return False
        choices = [str(c) for c in (question.get("choices") or []) if str(c or "").strip()]
        if choices:
            return False  # 有选项的题走菜单，不接受自由文本
        if question_id in item.locked:
            return False
        value = str(text or "").strip()
        if not value:
            return False
        self._settle_answer(runtime, item, question_id, value)
        return question_id in item.locked

    def _settle_answer(self, runtime: Any, item: _Item, qid: str, full: str) -> None:
        """把一题的答案（选项原文或自由文本）交给网关并推进前台。"""
        if qid in item.locked:
            return  # 这一题已经答过：重复点击 / 迟到点击不再重复结算
        located = Located(item.srq, item.session_id, tuple(item.questions), item.batch)
        remaining: Optional[list[str]]
        if item.batch:
            remaining = self._resolver.lock(located, qid, full)
        else:
            settled = self._resolver.settle(located, qid, full)
            remaining = [] if settled else None
        if remaining is None:
            self._close(item)  # 请求已经没了（原生界面先答 / 超时）：收拾干净
            return
        item.locked[qid] = full
        if remaining:
            self._show_next(runtime, item)  # 还有题：换下一题接着问
            self._register_inbox(runtime)
            return
        # 最后一题锁上：网关自己会把请求结掉、原任务接着跑
        item.self_answered = True
        item.menu = {}
        self._drop_menu(runtime, item)
        self._say(runtime, item, f"✅ 已答：{_clip(full, 24)}", duration=DONE_MS)
        item.outcome = "submitted"
        self._forget(item)
        with self._lock:
            if self._active == item.request_id:
                self._active = None
        self._pump(runtime)
        self._register_inbox(runtime)


    # ── 收起 ──────────────────────────────────────────────────────────
    def _close(self, item: _Item) -> None:
        """resolved 钩子到了（谁答的都一样）：菜单撤掉，气泡也收起来。"""
        runtime = self._sidecar.current()
        # 非 clarify 的提示没有「前台」概念，它们的气泡永远该由自己收掉
        was_active = item.request_id == self._active or item.kind != "clarify"
        if runtime is not None and item.pet:
            self._drop_menu(runtime, item)
            if was_active and not item.self_answered:
                self._clear(runtime, item)
        item.menu = {}
        item.active = False
        self._forget(item)
        if was_active:
            with self._lock:
                if self._active == item.request_id:
                    self._active = None
            if runtime is not None:
                self._pump(runtime)  # 规则 B：下一条最早的顶上
                self._register_inbox(runtime)
        elif item.kind == "clarify" and runtime is not None:
            # 后台那条被原生界面答掉了：清单要立刻少一行，否则桌宠还挂着已结的请求
            self._register_inbox(runtime)


    def _forget(self, item: _Item) -> None:
        key = f"{item.profile_id}|{item.session_key or item.session_id}"
        with self._lock:
            if self._items.get(item.request_id) is item:
                self._items.pop(item.request_id, None)
            state = self._sessions.get(key)
            if state is not None:
                state["pending"] = [rid for rid in state["pending"] if rid != item.request_id]
                if not state["pending"]:
                    state["status"] = "idle"
                state["last_event_time"] = time.time()


    # ── 桌宠端点 ──────────────────────────────────────────────────────
    def _request(self, runtime: Any, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        """本机请求的唯一出口：连不上就当没这回事（桌宠不该拖累 Hermes）。"""
        try:
            return api.request(runtime.port, method, path, **kwargs)
        except OSError:
            return 0, None

    def _pet_id(self, runtime: Any) -> Optional[str]:
        """要投喂哪一只：端点上真实存在的第一只（``?pet=`` 必填，没有缺省值）。

        ``/state`` 的 ``pets`` 只有在某个叶子被写过之后才有条目，所以启动后第一句话必须靠
        ``/config`` 那份成品配置：它的形状是 ``{条目: {..., pets: [{id, display, ...}]}}``
        （条目不是 ``pets`` 数组，别按 ``data["pets"]`` 找）。多只宠物时优先挑能显示在桌面的那只。
        """
        if self._pet is not None:
            return self._pet
        status, data = self._request(runtime, "GET", "/state", token=runtime.token, timeout=1.0)
        pets = data.get("pets") if isinstance(data, dict) else None
        if isinstance(pets, dict):
            for name in pets:
                self._pet = str(name)
                return self._pet
        status, data = self._request(runtime, "GET", "/config", token=runtime.token, timeout=3.0)
        ids: list[tuple[str, str]] = []
        if isinstance(data, dict):
            for entry in data.values():
                if not isinstance(entry, dict):
                    continue
                for pet in entry.get("pets") or []:
                    if isinstance(pet, dict) and str(pet.get("id") or "").strip():
                        ids.append((str(pet["id"]), str(pet.get("display") or "")))
        for pet_id, display in ids:
            if display in ("desktop", "both"):
                self._pet = pet_id
                return self._pet
        if ids:
            self._pet = ids[0][0]
        return self._pet

    def _say(self, runtime: Any, item: _Item, text: str, *, duration: int = BUBBLE_MS) -> None:
        """写一句话进气泡（走 /broadcast：不生成、不限长、只显示）。"""
        if not item.pet or not text.strip():
            return
        path = "/broadcast?" + urllib.parse.urlencode({"pet": item.pet, "surface": "any"})
        self._request(runtime, "POST", path, token=runtime.token,
                      payload={"text": text, "duration": duration, "anim": False}, timeout=1.5)

    def _clear(self, runtime: Any, item: _Item) -> None:
        """收起还在显示的那句话；只动说话气泡，余额/工作状态一概不碰。"""
        if not item.pet:
            return
        path = "/bubble/clear?" + urllib.parse.urlencode({"pet": item.pet, "surface": "any"})
        self._request(runtime, "POST", path, token=runtime.token, timeout=1.5)

    def _register_menu(self, runtime: Any, item: _Item, labels: list[str]) -> bool:
        """注册（整体覆盖）这一组选项；owner 是这一题的代次。"""
        used = menu_owner(item)
        payload = {"owner": used, "labels": labels, "target": "both"}
        status, data = self._request(runtime, "POST", "/menu/item", token=runtime.token,
                                     payload=payload, timeout=1.5)
        ok = status == 200 and isinstance(data, dict) and data.get("ok") is True
        if ok:
            with self._lock:
                item.menu_owner_used = used
                self._menu_owner = (item.request_id, used)
        else:
            _log.debug("dsh-pet 菜单注册失败：%s %s", status, data)
        return ok

    def _drop_menu(self, runtime: Any, item: _Item) -> None:
        """注销自己注册的那组选项；owner 已被别的请求接管就不动它。

        按 ``menu_owner_used``（真正注册出去的那个）删，别按「当前」的 owner：换题之后
        当前 owner 已经是新的一代，拿它去 DELETE 会删空、把旧菜单留在桌面上。
        """
        used = item.menu_owner_used or menu_owner(item)
        with self._lock:
            if self._menu_owner != (item.request_id, used):
                return
            self._menu_owner = None
            item.menu_owner_used = ""
        path = "/menu/item?" + urllib.parse.urlencode({"owner": used})
        self._request(runtime, "DELETE", path, token=runtime.token, timeout=1.5)


def _ask_text(question: str, index: int, total: int) -> str:
    """题面气泡：多题时带上序号，空题面不空着。"""
    head = question or "（无题面）"
    if total > 1 and index:
        return f"❓ {index}/{total} {head}"
    return f"❓ {head}"


def _notice_text(item: _Item) -> str:
    """sudo / secret 的提示：只说「去原生界面输入」，值不经过这里。"""
    if item.kind == "sudo":
        command = _clip(item.prompt)
        if command:
            return f"🔒 sudo 密码：{command}（在 Hermes 界面输入）"
        return "🔒 需要 sudo 密码（在 Hermes 界面输入）"
    return "🔑 Hermes 需要密钥（在 Hermes 界面输入）"
