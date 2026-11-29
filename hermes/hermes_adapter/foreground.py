"""前台调度：台面上永远只摆一条请求，选谁上来这件事单独一个纯函数。

计划里的优先级（Task 5）：

1. 正在处理的 HITL 请求 —— 已经在台面上就别换，否则用户正看着的题会被顶掉；
2. 最早的待处理请求 —— 先来先答；
3. 用户固定的会话 —— 只在第 2 条打平时起作用（同一个时间戳、或先后差不明显时）；
4. 最近主动交互的会话；
5. 默认会话（都没有就返回 None，让台面空着）。

「后台工具调用 / 思考 / 完成事件不抢占前台」不是靠这个函数保证的，而是靠调用方：只有
``clarify`` 这类需要人回答的请求会进候选池。这里再兜一道 —— 候选池里不是 waiting 的一律不选。
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

__all__ = ["choose_active", "order_key"]

#: 同一条请求"先后"判定上允许的抖动（秒）：差这么点就当成同时到，交给固定/活跃度决定。
TIE_SECONDS = 0.5


def _session_key(request: dict[str, Any]) -> str:
    return f"{request.get('profile_id') or ''}|{request.get('session_key') or request.get('session_id') or ''}"


def order_key(request: dict[str, Any], pinned: Iterable[str] = (),
              sessions: Optional[dict[str, dict[str, Any]]] = None) -> tuple:
    """排序键：先看创建时间，再看是否被固定，最后看会话最近有没有人动。"""
    key = _session_key(request)
    state = (sessions or {}).get(key) or {}
    created = float(request.get("created") or 0.0)
    # 时间按 TIE_SECONDS 分桶，避免几毫秒的差异盖掉「用户固定了它」这件事
    bucket = round(created / TIE_SECONDS) if TIE_SECONDS > 0 else created
    return (
        bucket,
        0 if key in set(pinned) else 1,
        -float(state.get("last_user_activity") or 0.0),
        created,
        str(request.get("request_id") or ""),
    )


def choose_active(requests: Iterable[dict[str, Any]], *, sessions: Optional[dict[str, dict[str, Any]]] = None,
                  pinned: Iterable[str] = (), current: Optional[str] = None,
                  default_session: Optional[str] = None) -> Optional[str]:
    """选出应该摆在台面上的那一 ``request_id``（没有可选的就 None）。"""
    candidates = [item for item in requests
                  if str(item.get("kind") or "clarify") == "clarify"
                  and str(item.get("status") or "waiting") in ("waiting", "submitting")]
    ids = {str(item.get("request_id")) for item in candidates}

    # 1) 已经在台面上的不换：用户可能正看到一半，后台冒出来的请求不许顶掉它
    if current and current in ids:
        return current

    if not candidates:
        return None

    # 2) 最早待处理；2–3 条打平时看固定，再打平看最近活动
    ordered = sorted(candidates, key=lambda item: order_key(item, pinned, sessions))
    best = ordered[0]
    best_key = _session_key(best)
    if default_session and len(ordered) > 1:
        # 5) 兜底：同一拍里既有默认会话又有别的，默认会话优先（除非它被固定过）
        for item in ordered:
            if _session_key(item) == default_session and order_key(item, pinned, sessions)[:1] == order_key(best, pinned, sessions)[:1]:
                return str(item.get("request_id"))
    return str(best.get("request_id") or "") or None
