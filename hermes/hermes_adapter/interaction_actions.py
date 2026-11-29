"""把面板交上来的结构化操作接回 Hermes（Task 4 的 Python 侧）。

分工写在最前面，免得后面又混在一起：

* **宿主（dsh-pet）** 只负责收下、幂等、按 epoch/revision/题号判废；``accepted`` 从来不
  代表「已经答了」。
* **桥（这里）** 才是唯一的执行者：取出动作 → 用完整身份（epoch / profile / session /
  request / question / option）核对 → 走和右键菜单完全相同的 ``_answer`` / ``_focus``
  结算路径 → 把回执写回去。原生界面先答了、请求超时了，这里只会回 ``rejected``，
  不会再投一次。

一条动作的一生：``accepted``（宿主收下） → ``submitted``（桥真的交给 Gateway）／
``rejected``（对不上号、已答过、宿主不认识） → ``resolved``（收到原生 resolved 钩子）。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from . import api
from .human_input import _menu_labels, menu_owner

_log = logging.getLogger("dsh_pet_hermes")

#: 一轮最多消费多少条动作（宿主队列上限 64，这里再压一道）。
BATCH_MAX = 16

#: 单次 HTTP 超时。
HTTP_TIMEOUT = 2.0

__all__ = ["ActionConsumer", "BATCH_MAX"]


class ActionConsumer:
    """读宿主邮箱 → 校验身份 → 走唯一结算路径 → 回执。"""

    def __init__(self, bridge: Any, publisher: Any, *, runtime: Any = None,
                 transport: Optional[Callable[..., tuple[int, Any]]] = None) -> None:
        self._bridge = bridge
        self._publisher = publisher  # 借它的租约与 epoch，保证和快照是同一条桥
        self._runtime = runtime
        self._request = transport or api.request

    # ── HTTP ──────────────────────────────────────────────────────────
    def _call(self, method: str, path: str, payload: Any = None) -> tuple[int, Any]:
        runtime = self._runtime or self._bridge._sidecar.current()
        if runtime is None:
            return 0, None
        try:
            return self._request(runtime.port, method, path, token=runtime.token,
                                 payload=payload, timeout=HTTP_TIMEOUT)
        except OSError:
            return 0, None

    @property
    def lease(self) -> str:
        return str(getattr(self._publisher, "lease", "") or "")

    # ── 取 / 执行 / 回执 ──────────────────────────────────────────────
    def take(self) -> list[dict[str, Any]]:
        """从宿主邮箱取走这一批（带着自己的租约，换进程后取不到）。"""
        lease = self.lease
        if not lease:
            return []
        import urllib.parse

        path = "/hermes/actions?" + urllib.parse.urlencode({"lease": lease})
        status, data = self._call("GET", path)
        if status != 200 or not isinstance(data, dict) or not data.get("ok"):
            return []
        actions = data.get("actions")
        if not isinstance(actions, list):
            return []
        return [action for action in actions if isinstance(action, dict)][:BATCH_MAX]

    def apply(self, action: dict[str, Any]) -> dict[str, Any]:
        """执行一条动作，返回回执（``submitted`` / ``rejected`` / ``unknown``）。"""
        action_id = str(action.get("action_id") or "")
        kind = str(action.get("kind") or "")
        now = time.time()
        status, detail = self._apply(kind, action)
        return {"action_id": action_id, "status": status, "at": now,
                **({"detail": detail} if detail else {})}

    def _apply(self, kind: str, action: dict[str, Any]) -> tuple[str, str]:
        bridge = self._bridge
        epoch = str(action.get("bridge_epoch") or "")
        if epoch != bridge._epoch:
            return "rejected", "bridge-epoch"   # Gateway 重启前的旧面板
        if kind == "focus":
            request_id = str(action.get("request_id") or "")
            item = bridge._items.get(request_id)
            if item is None:
                return "rejected", "request-gone"
            bridge._focus(self._runtime or bridge._sidecar.current(), request_id)
            return "submitted", ""
        if kind in ("pin", "unpin"):
            session_key = str(action.get("session_key") or "") or \
                f"{action.get('profile_id') or ''}|{action.get('session_id') or ''}"
            item = bridge._items.get(str(action.get("request_id") or ""))
            if item is not None:
                session_key = f"{item.profile_id}|{item.session_key or item.session_id}"
            changed = bridge.set_pinned(session_key, kind == "pin")
            return ("submitted" if changed else "rejected",
                    "" if changed else "no-change")
        if kind != "answer":
            return "rejected", "bad-kind"
        return self._answer(action)

    def _answer(self, action: dict[str, Any]) -> tuple[str, str]:
        bridge = self._bridge
        request_id = str(action.get("request_id") or "")
        question_id = str(action.get("question_id") or "")
        option_id = str(action.get("option_id") or "")
        item = bridge._items.get(request_id)
        if item is None:
            return "rejected", "request-gone"   # 原生先答 / 超时：终态，不重投
        if item.request_id != bridge._active:
            return "rejected", "not-front"      # 后台请求要先 focus
        question = next((q for q in item.questions if str(q.get("qid") or "") == question_id), None)
        if question is None:
            return "rejected", "question-gone"
        if question_id in item.locked:
            return "rejected", "already-answered"
        # 自由文本：开放式问题的答案，直接从输入框回传。
        if "answer_text" in action:
            text = str(action.get("answer_text") or "")
            if not bridge.answer_free_text(self._runtime or bridge._sidecar.current(),
                                           item, question_id, text):
                return "rejected", "bad-text"
            return ("submitted", "") if item.locked.get(question_id) else ("rejected", "转交失败")
        label = self._label_for(question, option_id)
        if not label:
            return "rejected", "bad-option"
        bridge._answer(self._runtime or bridge._sidecar.current(), item, label, menu_owner(item))
        return ("submitted", "") if item.locked.get(question_id) else ("rejected", "转交失败")

    @staticmethod
    def _label_for(question: dict[str, Any], option_id: str) -> str:
        """``qid:position`` → 注册到菜单上的那个 label（不认任意答案文本）。"""
        qid = str(question.get("qid") or "")
        head, _, tail = option_id.partition(":")
        if head != qid or not tail.isdigit():
            return ""
        position = int(tail)
        choices = [str(choice) for choice in (question.get("choices") or []) if str(choice or "").strip()]
        if position < 0 or position >= len(choices):
            return ""
        labels = _menu_labels(choices)
        return labels[position][0] if position < len(labels) else ""

    def flush(self, receipts: list[dict[str, Any]]) -> int:
        """把回执写回宿主（下一版快照之外的第二条通道，面板据此改按钮状态）。"""
        if not receipts:
            return 0
        status, data = self._call("POST", "/hermes/action-receipts", {"receipts": receipts})
        if status != 200 or not isinstance(data, dict):
            return 0
        saved = data.get("saved")
        return int(saved) if isinstance(saved, int) else 0

    def drain(self) -> list[dict[str, Any]]:
        """消费一轮：取 → 逐条执行 → 回执。返回回执（给测试与日志看）。"""
        actions = self.take()
        if not actions:
            return []
        receipts = [self.apply(action) for action in actions]
        self.flush(receipts)
        for receipt in receipts:
            _log.debug("dsh-pet 结构化动作 %s → %s %s", receipt.get("action_id"),
                       receipt.get("status"), receipt.get("detail") or "")
        return receipts
