"""把 Hermes 的回合/工具事件翻译成桌宠工作状态，且绝不阻塞调度线程。

Hermes 的钩子跑在网关进程里，回调里做网络请求会拖慢回合，所以这里只往队列丢一条，
由一条常驻守护线程去发；桌宠没在跑、请求失败、超时都直接丢掉，不往外抛。

气泡里那句话（task）是“当前这一步在做什么”的唯一载体：``pre_tool_call`` 一进来就写具体动作
（跑了什么命令、读哪个文件、搜什么词），而不是等工具结束再笼统地说“工具 terminal”——
用户要看的是正在进行中的步骤，不是事后的工具流水。
"""

from __future__ import annotations

import os
import queue
import threading
import time
from pathlib import PurePath
from typing import Any, Optional

from . import api

#: 外部写入点接受的 6 个档位（见 openapi.yaml 的 setWorkStatus）。
STATES = frozenset({"thinking", "working", "result", "waiting", "success", "error"})
#: 气泡文案上限（码点），超了会被端点判成 bad-request。
TASK_LIMIT = 40
#: 工具耗时超过这个值，结束时才补一句「✓ …」；短工具连发两条只会让气泡无谓地闪。
LONG_TOOL_MS = 1500.0
#: 参数摘要在气泡里占的长度：动词 + 宾语要留得下，同时别把整条命令糊上去。
HINT_LIMIT = 26

#: 多久没有新事件就把状态清回空闲（秒）。后台复核、临时子会话这类工具调用不一定
#: 走完整的回合收尾，光靠 on_session_end 会有“工具 xxx”永远挂在气泡上、动画一直循环。
IDLE_TIMEOUT = float(os.environ.get("DSH_PET_IDLE_TIMEOUT", "120"))
#: 看门狗巡检间隔（秒）。
SWEEP_INTERVAL = float(os.environ.get("DSH_PET_IDLE_SWEEP", "10"))
#: 这些档位是“进行中”，超过 IDLE_TIMEOUT 没动静就当结束了。
_ACTIVE = frozenset({"thinking", "working", "result", "waiting"})

#: 工具名 → 气泡里的动词。只写到“在干嘛”这一层，具体对象由参数补；没列到的走「工具 <名>」。
_TOOL_VERBS = {
    "terminal": "跑",
    "execute_code": "跑脚本",
    "read_file": "读",
    "write_file": "写",
    "patch": "改",
    "search_files": "搜",
    "web_search": "搜网",
    "web_extract": "读网页",
    "browser_exec": "开浏览器",
    "skill_view": "看技能",
    "skills_list": "列技能",
    "vision_analyze": "看图",
    "delegate_task": "派子任务",
    "memory": "记笔记",
    "todo_list": "理待办",
    "process_manage": "管进程",
    "text_to_speech": "开口说",
    "video_analyze": "看视频",
    "kanban_list": "看板",
    "kanban_create": "建卡",
    "kanban_complete": "收卡",
}

#: 每个工具从哪几个参数里取“这一步的对象”。顺序即优先级，取到第一个非空值就停。
#: 只放用户看得懂、也不带凭据的字段；memory 这类写私密内容的工具故意留空。
_TOOL_ARG_KEYS: dict[str, tuple[str, ...]] = {
    "terminal": ("command",),
    "execute_code": ("code",),
    "read_file": ("path", "file_path"),
    "write_file": ("path", "file_path"),
    "patch": ("path", "file_path"),
    "search_files": ("pattern", "query"),
    "web_search": ("query",),
    "web_extract": ("urls", "url"),
    "browser_exec": ("code",),
    "skill_view": ("name",),
    "vision_analyze": ("image_url",),
    "delegate_task": ("goal",),
    "process_manage": ("action", "process_id"),
    "text_to_speech": ("text",),
    "video_analyze": ("video_url", "url"),
}

#: 这些参数键取首行：命令/代码整段太长，首行通常就是人写的那句说明。
_FIRST_LINE_KEYS = frozenset({"command", "code"})


def _clip(value: Any, limit: int = TASK_LIMIT) -> str:
    """压成一行并截到上限（码点）。端点按码点算长度，不是 UTF-8 字节数。"""
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _basename(value: Any) -> str:
    """路径只留文件名：气泡宽度有限，目录层级对“在做什么”没有信息量。"""
    text = str(value or "").strip().strip("'\"")
    if not text:
        return ""
    return PurePath(text.replace("\\", "/")).name


def _arg_hint(tool: str, args: Any) -> str:
    """从工具参数里挑一段最能说明“这一步在干嘛”的内容；挑不到返回空串。"""
    if not isinstance(args, dict):
        return ""
    for key in _TOOL_ARG_KEYS.get(tool, ()):
        value = args.get(key)
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        if not value:
            continue
        if key in ("path", "file_path"):
            name = _basename(value)
            if name:
                return name
            continue
        text = str(value).strip()
        if key in _FIRST_LINE_KEYS:
            # 代码/命令的首行常是注释：去掉 # 前缀，剩下那句人话比命令本身更好读。
            text = text.splitlines()[0].lstrip("#").strip() if text else ""
        if not text:
            continue
        return _clip(text, HINT_LIMIT)
    return ""


def describe_tool(tool: Optional[str], args: Any = None) -> Optional[str]:
    """把一次工具调用翻成气泡里的一句话（不超过 TASK_LIMIT 个码点）。

    没有工具名（理论上不会发生）返回 None，调用方据此跳过这次写入；只有工具名、
    没有可读参数时退回动词本身（“跑脚本”），完全没见过的工具用「工具 <名>」兜底。
    """
    name = (tool or "").strip()
    if not name:
        return None
    verb = _TOOL_VERBS.get(name)
    hint = _arg_hint(name, args)
    if verb and hint:
        return _clip(f"{verb} {hint}")
    if verb:
        return verb
    return _clip(f"工具 {name}")


class Notifier:
    """钩子 → 桌宠工作状态的最小单向通道。"""

    def __init__(self, sidecar: Any) -> None:
        self._sidecar = sidecar
        self._queue: "queue.Queue[tuple[str, Optional[str]]]" = queue.Queue(maxsize=32)
        self._thread: Optional[threading.Thread] = None
        self._watchdog: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_state: Optional[str] = None
        self._last_activity = 0.0

    # ── 钩子回调：只入队，立即返回 ─────────────────────────────────────
    def on_session_start(self, **kwargs: Any) -> None:
        self.push("thinking", None)

    def on_pre_tool(self, tool_name: Optional[str] = None, args: Any = None, **kwargs: Any) -> None:
        """工具开始执行：气泡立刻换成这一步的具体动作。"""
        step = describe_tool(tool_name, args)
        if step is not None:
            self.push("working", step)

    def on_post_tool(
        self,
        tool_name: Optional[str] = None,
        args: Any = None,
        duration_ms: Any = None,
        **kwargs: Any,
    ) -> None:
        """工具结束：只有跑得久的才补一句完成标记，短工具不重复刷屏。"""
        try:
            elapsed = float(duration_ms)
        except (TypeError, ValueError):
            return
        if elapsed < LONG_TOOL_MS:
            return
        step = describe_tool(tool_name, args)
        if step is not None:
            self.push("working", _clip("✓ " + step))

    def on_interim(self, text: Optional[str] = None, **kwargs: Any) -> None:
        """模型在回合中间说的一句话：当作“正在想/正在整理”，直接显示在气泡里。"""
        snippet = _clip(text) if text else ""
        self.push("thinking", snippet or None)

    def on_session_end(self, **kwargs: Any) -> None:
        # 这里必须挂 on_session_end（真正的“回合结束”，payload 带 turn_exit_reason），
        # 而不是 post_llm_call：后者每次模型调用都会触发，带工具调用的回合会变成
        # working → 清空 → working 来回闪，还会把待机动画链重启一遍。
        self.push("clear", None)

    def push(self, state: str, task: Optional[str]) -> None:
        self._last_state = state
        self._last_activity = time.monotonic()
        try:
            self._queue.put_nowait((state, task))
        except queue.Full:
            return  # 攒不下就丢新的，旧状态先落地更重要
        self._ensure_thread()

    # ── 后台发送 ─────────────────────────────────────────────────────
    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            thread = threading.Thread(target=self._drain, name="dsh-pet-notifier", daemon=True)
            self._thread = thread
            thread.start()
            if self._watchdog is None or not self._watchdog.is_alive():
                dog = threading.Thread(target=self._idle_watch, name="dsh-pet-idle", daemon=True)
                self._watchdog = dog
                dog.start()

    def _idle_watch(self) -> None:
        """巡检：进行中的档位太久没新事件就当回合已经结束，清回空闲。"""
        while True:
            time.sleep(SWEEP_INTERVAL)
            stuck = (
                self._last_state in _ACTIVE
                and time.monotonic() - self._last_activity >= IDLE_TIMEOUT
            )
            if stuck:
                self.push("clear", None)

    def _drain(self) -> None:
        while True:
            state, task = self._queue.get()
            try:
                self._deliver(state, task)
            except Exception:
                pass
            finally:
                self._queue.task_done()

    def _deliver(self, state: str, task: Optional[str]) -> None:
        runtime = self._sidecar.current()
        if runtime is None:
            return
        if state == "clear":
            api.request(
                runtime.port, "DELETE", "/work-status", token=runtime.token, timeout=1.0
            )
            return
        if state not in STATES:
            return
        payload: dict[str, Any] = {"state": state}
        if task:
            payload["task"] = task[:TASK_LIMIT]
        api.request(
            runtime.port, "POST", "/work-status", token=runtime.token, payload=payload, timeout=1.0
        )