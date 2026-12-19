"""把 Hermes 的回合/工具事件翻译成桌宠工作状态 —— 照抄 dsh-pet 上游的做法。

上游（``dsh-pet/src/host`` 的 work-status / tool-detail / session-notify）不是把工具名当气泡文案，
而是两层叠出来的：

* **底稿**：``todo`` 清单里的当前项 —— 取最后一个 ``in_progress``（agent 常忘了把上一步标完成，
  取第一个会永远停在最早那步），没有就取第一个 ``pending``；超过 40 码点截断。
* **覆盖**：工具执行期间换成「这一步在干嘛」的一句话：``terminal`` 只认命令名（+ 子命令）查表，
  复合命令（``;`` ``|`` ``&&`` 换行）一律不猜；文件类工具只显示文件名；目标太长就换成氛围兜底，
  **任何参数值都不进气泡**。工具一结束就把气泡「还」给底稿。

档位由会话事件推进：``turn/start`` → thinking、``tool/call`` → working、``tool/result`` → result、
问用户 → waiting、``turn/end`` → success / error / waiting / 空闲。展示按优先级
waiting > error > working > thinking > result > success 聚合，同一时刻只有一个会话上榜。

回合结束之后：终态（success / error）的气泡由客户端 10 秒后自动收起，宿主这边 60 秒后清掉
该会话条目（上游 ``TERMINAL_KEEP_MS``），免得陈旧完成态一直挂着；被打断不庆祝，直接清回空闲。

钩子跑在网关进程里，回调只改内存并往队列丢一条快照，由后台线程去发；桌宠没在跑、请求失败、
超时都直接丢掉，不往外抛。
"""

from __future__ import annotations

import json
import os
import queue
import random
import re
import threading
import time
from pathlib import PurePath
from typing import Any, Optional

from . import api

#: 外部写入点接受的 6 个档位（见 openapi.yaml 的 setWorkStatus）。
STATES = frozenset({"thinking", "working", "result", "waiting", "success", "error"})
#: 气泡文案上限（码点），超了会被端点判成 bad-request；与上游 TASK_TEXT_MAX 同口径。
TASK_LIMIT = 40
#: 目标上屏上限（码点）：超过就整句换成氛围兜底，硬塞会撑破气泡（上游 TARGET_DISPLAY_MAX）。
TARGET_LIMIT = 20
#: 路径压缩上限：超过只留文件名（上游 TARGET_MAX）。
PATH_SHORTEN = 22

#: 展示优先级（上游 WORK_STATUS_PRIORITY）：进行中的过渡态不被别处已完成态压过，防中途庆祝。
PRIORITY = {"waiting": 60, "error": 50, "working": 40, "thinking": 30, "result": 25, "success": 20}
#: 这些档位是「进行中」，久久没动静就按回合已结束处理。
_ACTIVE = frozenset({"thinking", "working", "result", "waiting"})
#: 终态：气泡会自己收起，条目留一会儿再清。
_TERMINAL = frozenset({"success", "error"})

#: 多久没有新事件就把进行中的档位清回空闲（秒）。后台复核、临时子会话里的工具调用不一定走
#: 完整的回合收尾，光靠 on_session_end 会有「工具 xxx」永远挂在气泡上、动画一直循环。
IDLE_TIMEOUT = float(os.environ.get("DSH_PET_IDLE_TIMEOUT", "120"))
#: 看门狗巡检间隔（秒）。
SWEEP_INTERVAL = float(os.environ.get("DSH_PET_IDLE_SWEEP", "10"))
#: working → result 的抖动压制（秒，上游 WORK_STATE_GAP_MS）：工具秒回时来回切会把动画从第 0 帧
#: 反复重播；反向 result → working 不压，开工迟到比多换一次片更糟。
RESULT_HOLD_S = 5.0
#: 终态条目保留多久（秒，上游 TERMINAL_KEEP_MS）。
TERMINAL_KEEP_S = 60.0

#: 写清单的工具：它的内容本身就是气泡正文，再报一遍等于自己盖自己（上游 SILENT_TOOLS）。
TODO_TOOLS = frozenset({"todo_list", "todo"})
#: 等用户答复的工具：归 waiting 而不是普通干活。
ASK_TOOLS = frozenset({"clarify", "ask_user_question"})

# ── 文案表（抄上游 copy.ts，换成 Hermes 的工具名）───────────────────────
_FILE_COPY = ("翻翻 {target} 看看嘛", "{target} 里面写了啥呢", "我先瞅瞅 {target} 哈")
_WRITE_COPY = ("写点东西到 {target}", "{target} 马上写出来", "给 {target} 添点料")
_EDIT_COPY = ("{target} 得改改啦", "我来动动 {target} 哦", "{target} 这里要修一下")
_GREP_COPY = ("{target} 藏哪儿了呢", "搜搜 {target} 在哪", "哪儿有 {target} 呀")
_IMAGE_COPY = ("这 {target} 长啥样呀", "让我瞧瞧 {target} 呗", "{target} 是张什么图呢")
_SKILL_COPY = ("学个新本事 {target}", "{target} 这招得记住", "把 {target} 学起来")
_SUBAGENT_COPY = ("叫人搭把手：{target}", "让帮手去看看 {target}", "{target} 交给帮手了")
_SEARCH_COPY = ("我去查查 {target}", "{target} 得搜搜才知道", "上网问问 {target} 吧")
_PAGE_COPY = ("去 {target} 瞅瞅有啥", "{target} 这页我翻翻", "看看 {target} 上写了啥")
_BROWSER_COPY = ("开浏览器点一点", "去页面上操作一下", "动手试一下")

#: 工具名 → (候选文案, 目标太长时的氛围兜底, 目标类型)。目标类型决定怎么压短。
_TOOL_COPY: dict[str, tuple[tuple[str, ...], str, str]] = {
    "read_file": (_FILE_COPY, "翻翻代码看看", "file"),
    "write_file": (_WRITE_COPY, "写点东西进去", "file"),
    "patch": (_EDIT_COPY, "这里得改改", "file"),
    "search_files": (_GREP_COPY, "到处翻翻看", "text"),
    "web_search": (_SEARCH_COPY, "上网查查", "text"),
    "web_extract": (_PAGE_COPY, "去网上看看", "url"),
    "vision_analyze": (_IMAGE_COPY, "看看这张图是啥", "file"),
    "skill_view": (_SKILL_COPY, "学个新本事", "text"),
    "delegate_task": (_SUBAGENT_COPY, "叫人来搭把手", "text"),
    "browser_exec": (_BROWSER_COPY, "去页面上点点", ""),
}

#: 未知工具：只说一句氛围话，不报工具名（名字上屏很怪，上游 UNKNOWN_TOOL_LINE）。
UNKNOWN_TOOL_LINE = "这工具是干嘛的"
#: 命令兜底：没进表的命令（npm / python / node / docker…），短命令名会上屏。
_COMMAND_FALLBACK = ("跑一下 {cmd} 咯", "{cmd} 跑起来了", "让 {cmd} 干点活")
#: 命令名本身太长（Get-NetTCPConnection 这种）时用，不带名字。
_COMMAND_NAME_TOO_LONG = "跑一个命令咯"

_CD_COPY = ("先把位置挪一挪", "切到那个目录去", "挪个地方继续干活")
_LS_COPY = ("看看这儿都有啥", "这层都有什么东西", "翻翻这里有没有")
_CAT_COPY = ("把内容亮出来瞧瞧", "看看里头写了什么", "读读这份内容")
_MKDIR_COPY = ("建个新文件夹", "腾个地方出来", "新开一个目录")
_RM_COPY = ("把不要的清掉", "这份就别留了", "清理一下这些")
_MV_COPY = ("把东西挪个地儿", "换个位置放", "挪到那边去")
_CP_COPY = ("抄一份留着", "复制一份备用", "再备一份")
_CURL_COPY = ("去问问接口有没有人", "敲敲门看看通不通", "请求一下那个地址")
_GIT_COPY = ("折腾折腾 git 仓库", "跟 git 打个交道", "git 这边动一动")

#: 命令 / 「命令 子命令」→ 候选文案（键一律小写；上游 COMMAND_COPY 的常用子集）。
_COMMAND_COPY: dict[str, tuple[str, ...]] = {
    "cd": _CD_COPY,
    "ls": _LS_COPY,
    "dir": _LS_COPY,
    "cat": _CAT_COPY,
    "mkdir": _MKDIR_COPY,
    "rm": _RM_COPY,
    "del": _RM_COPY,
    "mv": _MV_COPY,
    "cp": _CP_COPY,
    "curl": _CURL_COPY,
    "git": _GIT_COPY,
    "git status": ("看看现在改了些什么", "查查工作区干不干净", "目前是啥状况呢"),
    "git diff": ("瞅瞅这次到底改哪了", "到底动了哪些地方呀", "对比看看都改了啥"),
    "git log": ("让我康康你的提交历史", "翻翻最近都提交了啥", "看看这些天干了什么"),
    "git add": ("先把这些攒起来", "好东西先收进去", "把改动的都登记上"),
    "git commit": ("代码得保存好才行", "打个提交，记一笔", "先存一份再说"),
    "git push": ("该推上去了吧，我来", "推送一下，交给我", "该让远端知道了"),
    "git pull": ("拉一下最新的过来", "把远端的新东西拿回来", "先同步一下再说"),
    "git checkout": ("换到那个分支瞧瞧", "切个分支看看", "换条路继续走"),
    "npm test": ("跑一遍测试看看", "测一下有没有坏", "让测试替咱们看看"),
    "npm run": ("跑一下这个脚本", "把脚本跑起来", "让它干点活"),
    "npm install": ("把依赖装上", "该装的东西装上", "补一下依赖"),
}

#: 命令名长什么样：ASCII 字母开头、至少两个字符、只含字母数字与 `_ . -`。
#: 纯数字、中文串、符号、开关、单字母变量全部落选——它们几乎只会是参数。
_COMMAND_LIKE = re.compile(r"^[A-Za-z][A-Za-z\d_.-]+$")
#: 子命令：单词形态（status / log / push），不接受开关与路径。
_SUBCOMMAND_LIKE = re.compile(r"^[A-Za-z][A-Za-z\d-]*$")
#: 复合命令：一律不猜（宁保守）。
_COMPOUND_COMMAND = re.compile(r"[;|]|&&|\|\||\r?\n")
#: 取命令名时要剥掉的边角字符（运算符、括号、重定向、引号、变量前缀…）。
_EDGE_CHARS = set('&.([{!@$^+:=,;|"\'`)]}>#')


def _clip(value: Any, limit: int = TASK_LIMIT) -> str:
    """压成一行并截到上限（码点）。端点按码点算长度，不是 UTF-8 字节数。"""
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _pick(lines: tuple[str, ...]) -> str:
    """随机取一句（同一句连着出现很假）；空表返回空串。"""
    return lines[random.randrange(len(lines))] if lines else ""


def _fill(line: str, **values: str) -> str:
    """填占位符（``{target}`` / ``{cmd}``）；未知占位符原样保留。"""
    out = line
    for key, value in values.items():
        out = out.replace("{" + key + "}", value)
    return out


def _trim_edges(token: str) -> str:
    """剥掉词首词尾的边角字符，``(Get-NetTCPConnection`` → ``Get-NetTCPConnection``。"""
    start = 0
    end = len(token)
    while start < end and token[start] in _EDGE_CHARS:
        start += 1
    while end > start and token[end - 1] in _EDGE_CHARS:
        end -= 1
    return token[start:end]


def tokenize_command(command: str) -> list[str]:
    """把命令行切成词：引号内的整体算一个词，``;`` / ``|`` 当分隔符。

    这不是通用 shell 解析器，只为「找命令名」服务，所以只处理引号与分隔符，
    不解释变量、转义与管道。
    """
    tokens: list[str] = []
    current = ""
    quote: Optional[str] = None
    for ch in command:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                current += ch
            continue
        if ch in "\"'`":
            quote = ch
            continue
        if ch.isspace() or ch in ";|":
            if current:
                tokens.append(current)
            current = ""
            continue
        current += ch
    if current:
        tokens.append(current)
    return [token for token in (_trim_edges(item) for item in tokens) if token]


def _basename(value: Any) -> str:
    """路径只留文件名：气泡宽度有限，目录层级对「在做什么」没有信息量。"""
    text = str(value or "").strip().strip("'\"")
    if not text:
        return ""
    return PurePath(text.replace("\\", "/")).name


def _host(value: Any) -> str:
    """网页只给主机名：完整 URL 又长又带查询串，气泡放不下也没必要。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    match = re.match(r"^[a-zA-Z][a-zA-Z\d+.-]*://([^/?#]+)", raw)
    if match:
        return match.group(1)
    return re.split(r"[/?#]", raw, maxsplit=1)[0]


def _first_text(args: dict[str, Any], keys: tuple[str, ...]) -> str:
    """按候选顺序取第一个非空字符串：同名工具不同版本字段叫法可能不同。"""
    for key in keys:
        value = args.get(key)
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _target(args: dict[str, Any], kind: str) -> Optional[str]:
    """从参数里取「在操作什么」，取不到返回 None（调用方据此保留上一句）。

    ``kind`` 决定压短方式：``file`` 只留文件名，``url`` 只留主机名，``text`` 原样。
    """
    if kind == "file":
        return _basename(_first_text(args, ("path", "file_path", "filePath", "image_url", "url"))) or None
    if kind == "url":
        return _host(_first_text(args, ("urls", "url"))) or None
    return _first_text(args, ("pattern", "query", "queries", "name", "goal", "description")) or None


def _compact(target: str, kind: str) -> str:
    """目标压短：路径超过上限只留最后一段（上游 compactTarget）。"""
    if kind != "file":
        return target
    text = target.replace("\\", "/").rstrip("/")
    if len(text) <= PATH_SHORTEN:
        return text
    parts = [part for part in text.split("/") if part]
    return parts[-1] if parts else text


def _command_detail(command: str) -> Optional[str]:
    """命令 → 气泡文案：复合命令返回 None（让底稿继续显示），否则按命令名/子命令查表。"""
    if _COMPOUND_COMMAND.search(command):
        return None
    tokens = tokenize_command(command)
    name_at = next((i for i, token in enumerate(tokens) if _COMMAND_LIKE.match(token)), -1)
    if name_at < 0:
        return None
    raw_cmd = tokens[name_at]
    lookup = raw_cmd.lower()
    sub_at = next(
        (i for i, token in enumerate(tokens) if i > name_at and _SUBCOMMAND_LIKE.match(token)), -1
    )
    sub = tokens[sub_at].lower() if sub_at >= 0 else None
    lines = _COMMAND_COPY.get(f"{lookup} {sub}") if sub else None
    if lines is None:
        lines = _COMMAND_COPY.get(lookup)
    if lines is not None:
        return _clip(_pick(lines))
    if len(raw_cmd) > TARGET_LIMIT:
        return _clip(_COMMAND_NAME_TOO_LONG)
    return _clip(_fill(_pick(_COMMAND_FALLBACK), cmd=raw_cmd))


def describe_tool(tool: Optional[str], args: Any = None) -> Optional[str]:
    """把一次工具调用翻成气泡里的一句话（≤ TASK_LIMIT 码点）；无信息量返回 None。

    None 的语义是「这一步没有可说的，保留底稿」——``todo`` 清单工具、复合命令、取不到目标的
    文件类工具都走这条路，而不是硬编一句空话。
    """
    name = (tool or "").strip()
    if not name:
        return None
    if name in TODO_TOOLS or name in ASK_TOOLS:
        return None
    if name == "terminal":
        if not isinstance(args, dict):
            return None
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        return _command_detail(command.strip())
    entry = _TOOL_COPY.get(name)
    if entry is None:
        return _clip(UNKNOWN_TOOL_LINE)
    lines, short, kind = entry
    target = _target(args, kind) if isinstance(args, dict) else None
    if target is None:
        return _clip(_pick(lines)) if not kind else None
    shown = _compact(target, kind)
    if len(shown) > TARGET_LIMIT:
        return _clip(short)
    return _clip(_fill(_pick(lines), target=shown))


def task_from_todos(todos: Any) -> Optional[str]:
    """清单 → 气泡底稿：最后一个 ``in_progress``，没有就取第一个 ``pending``；空清单 → None。"""
    if not isinstance(todos, list):
        return None
    current: Optional[dict[str, Any]] = None
    for item in todos:
        if isinstance(item, dict) and item.get("status") == "in_progress":
            current = item
    if current is None:
        current = next(
            (item for item in todos if isinstance(item, dict) and item.get("status") == "pending"),
            None,
        )
    content = str((current or {}).get("content") or "").strip()
    return _clip(content) if content else None


def _todos_from_result(result: Any) -> Optional[list[Any]]:
    """``todo_list`` 的返回值是 JSON 文本（``{"todos": [...]}``）；解析不出来返回 None。"""
    if isinstance(result, dict):
        todos = result.get("todos")
        return todos if isinstance(todos, list) else None
    if not isinstance(result, str):
        return None
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        return None
    todos = parsed.get("todos") if isinstance(parsed, dict) else None
    return todos if isinstance(todos, list) else None


def _session_key(session_id: Any) -> str:
    """会话键：没有 session_id（临时子会话、老版本宿主）就归到一个匿名槽里。"""
    text = str(session_id or "").strip()
    return text or "-"


class Notifier:
    """钩子 → 工作状态聚合 → 队列 → 后台线程 → 请求 的单向通道。"""

    def __init__(self, sidecar: Any) -> None:
        self._sidecar = sidecar
        self._queue: "queue.Queue[tuple[str, Optional[str]]]" = queue.Queue(maxsize=32)
        self._thread: Optional[threading.Thread] = None
        self._watchdog: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        #: session → {state, seq, task, todo, inflight, activity, ts}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._seq = 0
        #: 上一次真的发出去的 (state, task)：内容没变就一个请求都不发。
        self._published: Optional[tuple[Optional[str], Optional[str]]] = None
        self._published_at = 0.0
        self._flush_timer: Optional[threading.Timer] = None
        #: 兼容看门狗与既有测试：最近一次发布出去的档位（None = 空闲）。
        self._last_state: Optional[str] = None
        self._last_activity = 0.0

    # ── 钩子回调：只改内存 + 入队，立即返回 ────────────────────────────
    def on_session_start(self, session_id: Any = None, **kwargs: Any) -> None:
        """新一轮开始：thinking，并清掉上一轮留下的任务文案（上游 turn/start 同口径）。"""
        self._set_state(_session_key(session_id), "thinking", reset=True)

    def on_pre_tool(
        self,
        tool_name: Optional[str] = None,
        args: Any = None,
        session_id: Any = None,
        tool_call_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """工具开始：档位 working，气泡换成这一步的具体动作（清单工具只更新底稿）。"""
        name = (tool_name or "").strip()
        if not name:
            return
        sid = _session_key(session_id)
        if name in ASK_TOOLS:
            self._set_state(sid, "waiting")
            return
        if name in TODO_TOOLS:
            todos = args.get("todos") if isinstance(args, dict) else None
            merging = isinstance(args, dict) and args.get("merge") is True
            if isinstance(todos, list) and not merging:
                self._set_todo(sid, task_from_todos(todos))
            return
        detail = describe_tool(name, args)
        self._tool_start(sid, tool_call_id, detail)

    def on_post_tool(
        self,
        tool_name: Optional[str] = None,
        args: Any = None,
        result: Any = None,
        session_id: Any = None,
        tool_call_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """工具结束：档位 result，气泡回到清单底稿（还有别的工具在跑就继续显示它）。"""
        name = (tool_name or "").strip()
        sid = _session_key(session_id)
        if name in TODO_TOOLS:
            todos = _todos_from_result(result)
            if todos is not None:
                self._set_todo(sid, task_from_todos(todos))
        if not self._has(sid):
            return
        self._drop_detail(sid, tool_call_id)
        self._set_state(sid, "result")

    def on_interim(self, text: Optional[str] = None, **kwargs: Any) -> None:
        """模型在回合中间说了一句话：档位回到 thinking，气泡还给清单底稿（不要把正文塞进去）。"""
        sid = _session_key(kwargs.get("session_id"))
        with self._lock:
            entry = self._entry(sid, True)
            assert entry is not None
            now = time.monotonic()
            if entry["state"] != "thinking":
                self._seq += 1
                entry["state"] = "thinking"
                entry["seq"] = self._seq
            entry["task"] = entry["todo"]
            entry["ts"] = now
            entry["activity"] = now
        self._publish()

    def on_session_end(
        self,
        session_id: Any = None,
        completed: Any = None,
        failed: Any = None,
        interrupted: Any = None,
        turn_exit_reason: Any = None,
        **kwargs: Any,
    ) -> None:
        """回合结束：completed → success，错误系 → error，blocked → waiting，被打断 → 清回空闲。

        必须挂 on_session_end（真正的回合结束），不是 post_llm_call：后者每次模型调用都会触发，
        带工具调用的回合会变成 working → 清空 → working 来回闪。
        """
        sid = _session_key(session_id)
        reason = str(turn_exit_reason or "").strip().lower()
        if interrupted or reason in {"aborted", "interrupted", "cancelled"}:
            self._clear(sid)
            return
        if failed or reason in {"error", "max-tokens", "timeout"}:
            self._finish(sid, "error")
            return
        if reason == "blocked":
            self._finish(sid, "waiting")
            return
        if completed is None or completed:
            self._finish(sid, "success")
            return
        self._finish(sid, "error")

    # ── 状态聚合 ─────────────────────────────────────────────────────
    def _has(self, sid: str) -> bool:
        with self._lock:
            return sid in self._sessions

    def _entry(self, sid: str, create: bool) -> Optional[dict[str, Any]]:
        entry = self._sessions.get(sid)
        if entry is None and create:
            self._seq += 1
            now = time.monotonic()
            entry = {
                "state": "thinking",
                "seq": self._seq,
                "task": None,
                "todo": None,
                "inflight": {},
                "activity": now,
                "ts": now,
            }
            self._sessions[sid] = entry
        return entry

    def _set_state(self, sid: str, state: str, *, reset: bool = False) -> None:
        with self._lock:
            entry = self._entry(sid, True)
            assert entry is not None
            if reset:
                entry["task"] = None
                entry["todo"] = None
                entry["inflight"] = {}
            now = time.monotonic()
            entry["activity"] = now
            if entry["state"] != state:
                self._seq += 1
                entry["state"] = state
                entry["seq"] = self._seq
                entry["ts"] = now
        self._publish()

    def _set_todo(self, sid: str, todo: Optional[str]) -> None:
        """清单文案只写该会话的底稿；当前没有在跑的工具时立刻把它顶到气泡上。"""
        with self._lock:
            entry = self._entry(sid, False)
            if entry is None or entry["todo"] == todo:
                return
            entry["todo"] = todo
            if not entry["inflight"]:
                entry["task"] = todo
                now = time.monotonic()
                entry["ts"] = now
                entry["activity"] = now
        self._publish()

    def _tool_start(self, sid: str, tool_call_id: Any, detail: Optional[str]) -> None:
        """工具开始：档位翻到 working，详情一并进在途表并顶上气泡（一次发布，不闪中间态）。"""
        key = str(tool_call_id or f"anon-{time.monotonic()}")
        with self._lock:
            entry = self._entry(sid, True)
            assert entry is not None
            now = time.monotonic()
            if entry["state"] != "working":
                self._seq += 1
                entry["state"] = "working"
                entry["seq"] = self._seq
                entry["ts"] = now
            entry["inflight"][key] = detail
            if detail:
                entry["task"] = detail
                entry["ts"] = now
            entry["activity"] = now
        # 发布必须在锁外：pre_tool_call 是 fail-closed hook，超 30s 会拒掉这次工具调用，
        # 锁内做 I/O 或等待会把桌宠的卡顿变成「宿主工具被拒」。
        self._publish()

    def _drop_detail(self, sid: str, tool_call_id: Any) -> None:
        """工具结束：撤掉它的详情；还有别的工具在跑就显示最后一个，否则回到清单底稿。"""
        key = str(tool_call_id or "")
        with self._lock:
            entry = self._sessions.get(sid)
            if entry is None:
                return
            if key:
                entry["inflight"].pop(key, None)
            elif entry["inflight"]:
                entry["inflight"].pop(next(iter(entry["inflight"])))
            if entry["inflight"]:
                latest = [value for value in entry["inflight"].values() if value]
                entry["task"] = latest[-1] if latest else entry["todo"]
            else:
                entry["task"] = entry["todo"]
            now = time.monotonic()
            entry["ts"] = now
            entry["activity"] = now

    def _finish(self, sid: str, state: str) -> None:
        """终态：清掉在途工具（回合已经结束，别让「还在跑」的假象留到下一轮），档位落地。"""
        with self._lock:
            entry = self._entry(sid, True)
            assert entry is not None
            entry["inflight"] = {}
            now = time.monotonic()
            if entry["state"] != state:
                self._seq += 1
                entry["state"] = state
                entry["seq"] = self._seq
            entry["ts"] = now
            entry["activity"] = now
        self._publish()

    def _clear(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(sid, None)
        self._publish()

    # ── 发布 ─────────────────────────────────────────────────────────
    def _publish(self) -> None:
        """把当前快照推出去：内容没变不发；working → result 的抖动按 RESULT_HOLD_S 压一下。"""
        with self._lock:
            next_state: Optional[str] = None
            next_task: Optional[str] = None
            if self._sessions:
                best = max(
                    self._sessions.values(),
                    key=lambda entry: (PRIORITY[entry["state"]], entry["seq"]),
                )
                next_state, next_task = best["state"], best["task"]
            snapshot = (next_state, next_task)
            if self._published is not None and self._published == snapshot:
                return
            held = (
                self._published is not None
                and self._published[0] == "working"
                and next_state == "result"
                and time.monotonic() - self._published_at < RESULT_HOLD_S
            )
            if held:
                if self._flush_timer is None:
                    wait = RESULT_HOLD_S - (time.monotonic() - self._published_at)
                    timer = threading.Timer(max(wait, 0.01), self._flush_later)
                    timer.daemon = True
                    self._flush_timer = timer
                    timer.start()
                if next_task == self._published[1]:
                    return
                # 档位先按住（防动画从第 0 帧重播），但气泡文案该还给底稿就立刻还——等 5 秒再换字更别扭。
                self._published = ("working", next_task)
                state, task = "working", next_task
            else:
                if self._flush_timer is not None:
                    self._flush_timer.cancel()
                    self._flush_timer = None
                self._published = snapshot
                self._published_at = time.monotonic()
                self._last_state = "clear" if next_state is None else next_state
                self._last_activity = time.monotonic()
                state = "clear" if next_state is None else next_state
                task = next_task
        self._enqueue(state, task)

    def _flush_later(self) -> None:
        with self._lock:
            self._flush_timer = None
        self._publish()

    def _enqueue(self, state: str, task: Optional[str]) -> None:
        # put_nowait 是硬约束：换成阻塞的 put，队列一满就会卡住调用方，pre_tool_call
        # 那条路 30s 超时后 fail-closed 直接拒掉工具调用。
        try:
            self._queue.put_nowait((state, task))
        except queue.Full:
            return  # 攒不下就丢新的，旧状态先落地更重要
        self._ensure_thread()

    # ── 兼容旧接口：不经过聚合直接推一条 ─────────────────────────────
    def push(self, state: str, task: Optional[str]) -> None:
        """直接推一条状态（测试与外部调用用；聚合路径见 _set_state 等）。"""
        self._last_state = state
        self._last_activity = time.monotonic()
        self._published = None if state == "clear" else (state, task)
        self._published_at = time.monotonic()
        self._enqueue(state, task)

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
        """巡检：进行中的档位太久没新事件就当回合结束；终态条目过了展示窗口就清掉。"""
        while True:
            time.sleep(SWEEP_INTERVAL)
            now = time.monotonic()
            changed = False
            with self._lock:
                for sid, entry in list(self._sessions.items()):
                    if entry["state"] in _TERMINAL and now - entry["ts"] >= TERMINAL_KEEP_S:
                        del self._sessions[sid]
                        changed = True
                    elif entry["state"] in _ACTIVE and now - entry["activity"] >= IDLE_TIMEOUT:
                        del self._sessions[sid]
                        changed = True
            if changed:
                self._publish()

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
        # task 一律显式给：null = 清掉（客户端回落到配置里的档位文案），省略 = 保留上一句。
        payload: dict[str, Any] = {"state": state, "task": task[:TASK_LIMIT] if task else None}
        api.request(
            runtime.port, "POST", "/work-status", token=runtime.token, payload=payload, timeout=1.0
        )
