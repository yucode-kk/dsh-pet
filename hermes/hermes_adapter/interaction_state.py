"""把桌宠这边的 HITL 状态投影成 Interaction 快照，交给宿主私有通道下发。

为什么不让面板直接读 ``/state``：``/state`` 是每秒一次的公开轮询，且 GET 一律免令牌
（``standalone/request-security`` 的 publicRead 放行 ``/dsh-pet-*/``）。题面、选项与请求身份
不能出现在那里，所以拆成两段：

1. 宿主 ``/state.sections.hermesInteraction`` 只放 ``{available, revision}`` 一枚信号；
2. 面板看到 counter 变了，再带进程令牌 ``GET /hermes/snapshot`` 取完整题面。

本模块是第 2 段的生产者：领租约 → 内容变化时发布（revision +1）→ 内容没变时按心跳续期
（同 revision 重发，宿主只刷新存活时间）。sudo / secret 一律只导出 ``kind`` 与
``native_only``，不导出任何题面或输入值。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Optional

from . import api
from .human_input import INBOX_OWNER, MENU_OWNER, HumanInputBridge, _Item, _first_question

_log = logging.getLogger("dsh_pet_hermes")

#: 快照协议版本，和宿主 ``shared/hermes-interaction`` 的 SNAPSHOT_VERSION 同步。
SNAPSHOT_VERSION = 1

#: 一次最多带几条请求 / 几个会话（超了标 truncated，不静默截断）。
MAX_REQUESTS = 64
MAX_SESSIONS = 256

#: 题面 / 选项文本上限（码点）。
QUESTION_CHARS = 2048
OPTION_CHARS = 512

#: 心跳间隔：宿主 30 秒不收就当生产者失联，5 秒一次留足重试余地。
HEARTBEAT_S = 5.0

#: 一次发布失败的退避上限。
RETRY_MAX_S = 60.0


def _clip(text: Any, limit: int) -> str:
    return "".join(list(str(text or ""))[:limit])


def _question_view(item: _Item) -> Optional[dict[str, Any]]:
    """当前题面的投影；sudo / secret 不给题面，开放式 clarify 给 ``open_ended`` 题面。

    开放式问题（没有 choices）之前直接返回 None，让面板只能显示「去原生界面答」；
    现在它返回一份带 ``open_ended: True``、``options: []`` 的题面，面板据此渲染输入框，
    用户敲进去的文本由 ``answer_text`` 动作回传，和原生界面的自由输入等价。
    """
    if item.kind != "clarify":
        return None
    for question in item.questions:
        qid = str(question.get("qid") or "")
        if qid in item.locked:
            continue
        choices = [str(choice) for choice in (question.get("choices") or []) if str(choice or "").strip()]
        index = [str(entry.get("qid") or "") for entry in item.questions].index(qid) + 1
        if not choices:
            return {
                "question_id": qid,
                "text": _clip(question.get("question"), QUESTION_CHARS),
                "index": index,
                "total": len(item.questions),
                "options": [],
                "open_ended": True,
            }
        return {
            "question_id": qid,
            "text": _clip(question.get("question"), QUESTION_CHARS),
            "index": index,
            "total": len(item.questions),
            "options": [
                {"option_id": f"{qid}:{position}", "label": _clip(label, OPTION_CHARS)}
                for position, label in enumerate(choices)
            ],
        }
    return None


class InteractionPublisher:
    """投影 + 发布。所有网络调用都在调用方线程里做，本类不自己起线程。"""

    def __init__(self, bridge: HumanInputBridge, *, runtime: Any = None,
                 transport: Any = None, now: Any = None) -> None:
        self._bridge = bridge
        self._runtime = runtime
        self._request = transport or api.request
        self._now = now or time.time
        self._lease: str = ""
        self._epoch: str = getattr(bridge, "_epoch", "")
        self._revision = 0
        self._digest = ""
        self._lock = threading.Lock()
        #: 后台心跳的停车位（插件卸载 / 进程退出时置位）。
        self._stop = threading.Event()
        #: 结构化动作的消费者（由插件装配时挂上，loop 每轮顺手 drain）
        self._actions: Any = None

    def attach_actions(self, consumer: Any) -> None:
        """挂上结构化动作的消费者：心跳循环每轮顺手 drain 一次。"""
        self._actions = consumer

    def stop(self) -> None:
        """停掉后台心跳（幂等）。"""
        self._stop.set()

    # ── 投影 ──────────────────────────────────────────────────────────
    def snapshot(self) -> dict[str, Any]:
        """从桥的内部状态拼一份不可变投影（调用方拿到的就是可以序列化的 dict）。"""
        bridge = self._bridge
        with bridge._lock:  # noqa: SLF001 - 同包内部协作，读一致性比封装洁癖重要
            items = sorted(bridge._items.values(), key=lambda entry: entry.created)
            active = bridge._active
            sessions = {key: dict(value) for key, value in bridge._sessions.items()}
            epoch = getattr(bridge, "_epoch", self._epoch)
            generation = getattr(bridge, "_generation", 0)

        requests: list[dict[str, Any]] = []
        pending_total = 0
        for item in items:
            if item.kind != "clarify":
                continue
            pending_total += 1
            if len(requests) >= MAX_REQUESTS:
                continue
            view = _question_view(item)
            native_only = view is None  # 开放式问题 / 题面已答完：桌宠这边答不了
            requests.append({
                "bridge_epoch": epoch,
                "profile_id": item.profile_id,
                "session_id": item.session_id,
                "request_id": item.request_id,
                "kind": item.kind,
                "status": "native_only" if native_only else
                          ("submitting" if item.self_answered else "waiting"),
                "created": item.created,
                "active": item.request_id == active,
                "title": _clip(_first_question(item) or item.prompt, 120),
                "revision": generation,
                **({"question": view} if view else {}),
            })

        session_views = []
        for state in list(sessions.values())[:MAX_SESSIONS]:
            session_views.append({
                "profile_id": state.get("profile_id") or "",
                "session_id": state.get("session_id") or "",
                "title": _clip(state.get("title"), 120),
                "status": state.get("status") if state.get("status") in
                          ("working", "waiting", "success", "error") else "unknown",
                "pending_count": len(state.get("pending") or []),
                "last_event_time": state.get("last_event_time") or 0,
            })

        self._epoch = epoch
        return {
            "version": SNAPSHOT_VERSION,
            "bridge_epoch": epoch,
            "revision": self._revision,
            "sessions": session_views,
            "requests": requests,
            "pending_total": pending_total,
            "truncated": pending_total > MAX_REQUESTS or len(sessions) > MAX_SESSIONS,
            "active_request_id": active,
            "pinned_session_id": None,
            "pinned_sessions": self._pinned_view(sessions),
        }

    def _pinned_view(self, sessions: dict[str, dict[str, Any]]) -> list[str]:
        """内部调度键 ``profile|session_key`` → 面板认的 ``profile|session_id``。

        桥内部用 ``session_key or session_id`` 调度，面板只知道 ``session_id``；
        不在快照边界翻译一次，面板上的图钉就永远点不亮。
        """
        out: list[str] = []
        for key in getattr(self._bridge, "pinned", ()) or ():
            state = sessions.get(key) or {}
            session_id = str(state.get("session_id") or "")
            profile = str(state.get("profile_id") or "")
            out.append(f"{profile}|{session_id}" if session_id else str(key))
        return out[:MAX_SESSIONS]

    def digest(self, snapshot: dict[str, Any]) -> str:
        """内容的稳定指纹（revision 不参与）：变了才升版本。"""
        body = dict(snapshot)
        body.pop("revision", None)
        return hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    # ── 发布 ──────────────────────────────────────────────────────────
    def _call(self, method: str, path: str, payload: Optional[dict[str, Any]] = None) -> tuple[int, Any]:
        runtime = self._runtime or self._bridge._sidecar.current()  # noqa: SLF001
        if runtime is None:
            return 0, None
        try:
            return self._request(runtime.port, method, path, token=runtime.token,
                                 payload=payload, timeout=2.0)
        except OSError:
            return 0, None

    @property
    def lease(self) -> str:
        """当前持有的租约（消费者取动作时要带上同一枚，换进程后老消费者取不到）。"""
        return self._lease

    def ensure_lease(self) -> bool:
        """向宿主领一枚租约；拿着它才能发布。"""
        status, data = self._call("POST", "/hermes/lease")
        if status != 200 or not isinstance(data, dict) or not data.get("lease"):
            return False
        with self._lock:
            self._lease = str(data["lease"])
        return True

    def publish_once(self) -> str:
        """发一版。返回宿主结论：accepted / duplicate / stale / rejected / unavailable。"""
        snapshot = self.snapshot()
        digest = self.digest(snapshot)
        with self._lock:
            if digest != self._digest:
                self._revision += 1
                self._digest = digest
            else:
                self._revision = max(self._revision, 1)  # 心跳也要有个正版本号
                snapshot = {**snapshot, "revision": self._revision}
            revision, lease = self._revision, self._lease
        snapshot["revision"] = revision
        for attempt in (0, 1):
            if not lease:
                if not self.ensure_lease():
                    return "unavailable"
                lease = self._lease
            status, data = self._call("POST", "/hermes/snapshot",
                                      {"lease": lease, "epoch": self._epoch,
                                       "revision": revision, "snapshot": snapshot})
            if status != 200 or not isinstance(data, dict):
                return "unavailable"
            outcome = str(data.get("outcome") or "rejected")
            if outcome == "stale" and attempt == 0:
                self.ensure_lease()  # 租约过期 / 被新进程顶掉：换一枚重发一次
                lease = self._lease
                continue
            return outcome
        return "stale"

    def loop(self, *, stop: Optional[threading.Event] = None, interval: float = HEARTBEAT_S,
             max_rounds: Optional[int] = None) -> int:
        """后台心跳：内容变了就升版本，没变就续一条命。返回发布次数。"""
        stop = stop or self._stop
        rounds = 0
        backoff = interval
        while not stop.is_set():
            consumer = getattr(self, "_actions", None)
            if consumer is not None:
                try:
                    consumer.drain()   # 面板点下去的动作：同一轮里结算并回执
                except Exception:  # noqa: BLE001 - 动作通道出问题不该拖垮快照心跳
                    _log.debug("dsh-pet 结构化动作消费失败", exc_info=True)
            try:
                outcome = self.publish_once()
            except Exception:  # noqa: BLE001 - 一轮出错不能让快照心跳停摆
                _log.warning("dsh-pet 快照发布失败", exc_info=True)
                outcome = "unavailable"
            rounds += 1
            if max_rounds is not None and rounds >= max_rounds:
                break
            backoff = interval if outcome in ("accepted", "duplicate") else min(backoff * 2, RETRY_MAX_S)
            stop.wait(backoff)
        return rounds


def menu_owner_hint() -> str:
    """给面板/日志用的人类可读前缀（真正的 owner 带 epoch.generation）。"""
    return MENU_OWNER


__all__ = [
    "INBOX_OWNER",
    "InteractionPublisher",
    "MAX_REQUESTS",
    "MAX_SESSIONS",
    "SNAPSHOT_VERSION",
    "menu_owner_hint",
]
