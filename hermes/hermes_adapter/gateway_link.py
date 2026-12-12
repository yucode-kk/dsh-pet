"""以「挂接的网关客户端」身份连上本机网关，用公开 JSON-RPC 读题面、作答。

为什么不是直接读网关进程里的请求表：``gateway.session_server_requests`` 的 ``_lock`` /
``_open`` / ``lock_answer`` 是核心私有面（catalog rule 9 只允许公开 API），而且自己传
``session_ok`` 等于绕过核心 ``may_settle`` 的「谁有权答」判定。这里改走核心自己给客户端
留的那条路：

1. ``hermes gateway attach --json``（``hermes_cli.chat_launch:hermes_command`` 是公开 API）
   拿一次性票据与 ``/api/ws`` 地址；
2. ``session.resume`` 的返回值里就带 ``open_requests``——还挂着的 server→client 请求，
   不用碰任何私有字段；
3. 作答走 ``clarify.lock``（批量题，逐题锁）或一帧 JSON-RPC 应答（非批量）。
   两条都过 ``may_settle``：必须「attached + ``session:respond``」才成立。

所以「只答 hook 报的那个会话」不再是插件自己写的判断，而是核心规则的直接结果——我们只
订阅了那一个会话，别的 profile / 别的会话的请求根本不在视野里。

连接是进程级的常驻连接（attach 一次要 10–18 秒，不能每次点击都拉一次），插件注册时预热，
断了按退避重连。``attach`` 没准备好时 ``locate`` 直接返回 None：桌宠退回「只看不答」，
不会去猜。
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import threading
import time
from typing import Any, Optional

_log = logging.getLogger("dsh_pet_hermes")

#: 一次 attach 子进程的上限（冷启动实测 10–18 秒，慢盘留足）。
ATTACH_TIMEOUT = 90.0
#: 单条 RPC 的等待上限。
RPC_TIMEOUT = 8.0
#: ``session.resume`` 的上限：冷缓存下实测 5–6 秒（要建会话的运行时），比普通 RPC 宽得多。
RESUME_TIMEOUT = 40.0
#: 断线重连退避：0.5s 起，翻倍到 30s 封顶。
RETRY_MIN_S = 0.5
RETRY_MAX_S = 30.0
#: 建连后先等这么久再让 locate 用它（让 resume 之类的前置 RPC 有地方跑）。
READY_GRACE_S = 0.0

GATEWAY_WS_PROTOCOL = "hermes-gateway-v1"


class GatewayLinkError(RuntimeError):
    """连接层的失败（attach 失败、握手失败、RPC 报错）。"""


def _attach_argvs() -> list[list[str]]:
    """候选启动 argv，按可信度排。

    ``hermes_command`` 是公开 API（plugin_api.json 里 ``hermes_cli.chat_launch:hermes_command``），
    它给出「本安装的启动 argv」。但这台机器上它指向 PM 的 store 解释器，而该安装没有 commit
    依赖环境，子进程会直接 ``no dependency environment is committed`` 退出 1；PATH 上那个
    ``hermes`` 反而能跑。所以它失败后按 PATH 上的 ``hermes`` 再试一次——只做一次回退，
    不做任何猜路径的事。
    """
    argvs: list[list[str]] = []
    try:
        from hermes_cli.chat_launch import hermes_command  # type: ignore

        argvs.append(list(hermes_command(["gateway", "attach", "--json"])))
    except Exception:  # noqa: BLE001 - 老宿主没有这条公开入口：只走 PATH
        pass
    launcher = shutil.which("hermes")
    if launcher:
        argvs.append([launcher, "gateway", "attach", "--json"])
    return argvs


def _attach_payload() -> dict[str, Any]:
    """跑一次 ``hermes gateway attach --json``，拿 ``{url, protocols, ticket}``。"""
    argvs = _attach_argvs()
    if not argvs:
        raise GatewayLinkError("找不到可用的 hermes 启动入口")
    failures: list[str] = []
    for argv in argvs:
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=ATTACH_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{argv[0]}：{exc}")
            continue
        if out.returncode != 0:
            failures.append(
                f"{argv[0]} 退出码 {out.returncode}：{(out.stdout or out.stderr or '').strip()[:200]}"
            )
            continue
        try:
            payload = json.loads(out.stdout)
        except ValueError:
            failures.append(f"{argv[0]} 输出不是 JSON：{(out.stdout or '')[:120]}")
            continue
        if not isinstance(payload, dict) or not payload.get("url"):
            failures.append(f"{argv[0]} 输出缺少 url")
            continue
        return payload
    raise GatewayLinkError("attach 失败：" + "；".join(failures))


class _Session:
    """一个已订阅会话的游标（resume 之后才有）。"""

    __slots__ = ("session_id", "subscription_id", "replay_epoch", "last_sequence")

    def __init__(self, session_id: str, subscription_id: str, replay_epoch: Any, last_sequence: Any):
        self.session_id = session_id
        self.subscription_id = subscription_id
        self.replay_epoch = replay_epoch
        self.last_sequence = last_sequence


class GatewayLink:
    """常驻的网关客户端连接：``open()`` 后可用，``close()`` 收尾。"""

    def __init__(self, *, attach=_attach_payload) -> None:
        self._attach = attach
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws: Any = None
        self._seq = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._sessions: dict[str, _Session] = {}
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_error = ""

    # ── 生命周期 ──────────────────────────────────────────────────────
    @property
    def ready(self) -> bool:
        return self._ready.is_set() and not self._stop.is_set()

    @property
    def last_error(self) -> str:
        return self._last_error

    def start(self) -> None:
        """后台线程建连（幂等）。返回立刻，不等握手完成。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="dsh-pet-gateway-link", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._ready.clear()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(lambda: None)
            except RuntimeError:
                pass

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        backoff = RETRY_MIN_S
        try:
            while not self._stop.is_set():
                try:
                    loop.run_until_complete(self._serve())
                    backoff = RETRY_MIN_S
                except Exception as exc:  # noqa: BLE001 - 断线就退避重连，绝不拖垮网关
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    _log.debug("dsh-pet 网关连接断了：%s", self._last_error)
                    self._ready.clear()
                    self._sessions.clear()
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2, RETRY_MAX_S)
        finally:
            self._ready.clear()
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    async def _serve(self) -> None:
        from websockets.asyncio.client import connect

        info = await asyncio.get_running_loop().run_in_executor(None, self._attach)
        url, protocols = info["url"], list(info.get("protocols") or [])
        # 网关是本机回环对端：绝不能被 HTTP_PROXY / 代理软件接走。
        async with connect(url, subprotocols=protocols, open_timeout=20,
                           max_size=8 * 1024 * 1024, proxy=None) as ws:
            if protocols and ws.subprotocol != GATEWAY_WS_PROTOCOL:
                raise GatewayLinkError("协议不匹配（宿主需要更新）")
            self._ws = ws
            self._ready.set()
            reader = asyncio.create_task(self._read(ws))
            try:
                await asyncio.sleep(READY_GRACE_S)
                while not self._stop.is_set():
                    await asyncio.sleep(0.5)
                    if reader.done():
                        reader.result()  # 把读线程的异常抛出来，走退避重连
                        raise GatewayLinkError("连接已关闭")
            finally:
                reader.cancel()
                self._ws = None
                self._ready.clear()
                self._sessions.clear()
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(GatewayLinkError("连接已关闭"))
                self._pending.clear()

    async def _read(self, ws) -> None:
        async for raw in ws:
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            rid = frame.get("id")
            if isinstance(rid, int) and rid in self._pending:
                fut = self._pending.pop(rid)
                if not fut.done():
                    fut.set_result(frame)
            # 服务端→客户端的请求帧（clarify/sudo/…）这里不接：本连接不声明
            # client.capabilities，所以网关不会把它们发过来；真来了也不该由桌宠代答。

    # ── RPC ───────────────────────────────────────────────────────────
    def call(self, method: str, timeout: float = RPC_TIMEOUT, **params) -> Any:
        """同步调一条 RPC；连接没就绪直接抛 ``GatewayLinkError``。"""
        loop = self._loop
        if loop is None or not self.ready or loop.is_closed():
            raise GatewayLinkError(self._last_error or "网关连接未就绪")
        fut = asyncio.run_coroutine_threadsafe(self._call(method, params), loop)
        try:
            return fut.result(timeout)
        except GatewayLinkError:
            raise
        except TimeoutError as exc:
            raise GatewayLinkError(f"{method} 超时") from exc

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        ws = self._ws
        if ws is None:
            raise GatewayLinkError("连接已关闭")
        self._seq += 1
        rid = self._seq
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
            frame = await fut
        finally:
            self._pending.pop(rid, None)
        if "error" in frame:
            error = frame.get("error") or {}
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            reason = str(data.get("reason") or error.get("message") or "request_failed")
            raise GatewayLinkError(f"{method} 被拒：{reason}")
        return frame.get("result")

    def send_frame(self, frame: dict[str, Any]) -> None:
        """发一帧不带 id 应答的 JSON-RPC（客户端应答服务端请求的唯一形状）。"""
        loop = self._loop
        if loop is None or not self.ready or loop.is_closed():
            raise GatewayLinkError(self._last_error or "网关连接未就绪")
        asyncio.run_coroutine_threadsafe(self._send(json.dumps(frame)), loop).result(RPC_TIMEOUT)

    async def _send(self, text: str) -> None:
        ws = self._ws
        if ws is None:
            raise GatewayLinkError("连接已关闭")
        await ws.send(text)

    # ── 会话订阅与待答请求 ────────────────────────────────────────────
    def subscribe(self, session_id: str) -> _Session:
        """确保订阅了这个会话（resume 幂等：再 resume 只是多一个订阅者）。"""
        known = self._sessions.get(session_id)
        if known is not None:
            return known
        result = self.call("session.resume", timeout=RESUME_TIMEOUT, session_id=session_id,
                           defer_history=True, omit_messages=True) or {}
        if not isinstance(result, dict) or not result.get("session_id"):
            raise GatewayLinkError("session.resume 没返回会话")
        sub = _Session(str(result.get("session_id")), str(result.get("subscription_id") or ""),
                       result.get("replay_epoch"), result.get("last_sequence"))
        self._sessions[session_id] = sub
        return sub

    def open_requests(self, session_id: str) -> list[dict[str, Any]]:
        """这个会话还挂着的 server→client 请求（公开字段，来自 resume / events.since）。"""
        sub = self.subscribe(session_id)
        rows = None
        if sub.subscription_id:
            try:
                reply = self.call("session.events.since", session_id=session_id,
                                  last_sequence=sub.last_sequence, replay_epoch=sub.replay_epoch) or {}
                rows = reply.get("open_requests")
                if isinstance(reply.get("last_sequence"), int):
                    sub.last_sequence = reply["last_sequence"]
            except GatewayLinkError:
                rows = None
        if rows is None:
            # 会话刚被别的路径重置 / 这条连接是新的：退回 resume 拿一次全量。
            result = self.call("session.resume", timeout=RESUME_TIMEOUT, session_id=session_id,
                               defer_history=True, omit_messages=True) or {}
            rows = result.get("open_requests") if isinstance(result, dict) else None
        return [row for row in (rows or []) if isinstance(row, dict)]

    def detach(self, session_id: str) -> None:
        """放弃订阅。**不传 end_reason**：桌宠退出不该被当成「用户关了这个会话」。"""
        sub = self._sessions.pop(session_id, None)
        if sub is None or not sub.subscription_id:
            return
        try:
            self.call("session.detach", session_id=session_id, subscription_id=sub.subscription_id)
        except GatewayLinkError as exc:
            _log.debug("dsh-pet 取消订阅失败（忽略）：%s", exc)

    def lock(self, request_id: str, question_id: str, answer: str) -> Optional[list[str]]:
        """锁一题（``clarify.lock``）；``None`` = 请求已经不在了。"""
        reply = self.call("clarify.lock", request_id=request_id, question_id=question_id, answer=answer) or {}
        status = str(reply.get("status") or "")
        if status == "expired":
            return None
        remaining = reply.get("remaining")
        return [str(qid) for qid in remaining] if isinstance(remaining, list) else []

    def answer_frame(self, request_id: str, answers: dict[str, Any]) -> None:
        """非批量题：回一帧 ``{answers, outcome}``，与原生面板回的同一形状。"""
        self.send_frame({"jsonrpc": "2.0", "id": request_id,
                         "result": {"answers": dict(answers), "outcome": "submitted"}})


__all__ = ["GatewayLink", "GatewayLinkError", "ATTACH_TIMEOUT", "RPC_TIMEOUT"]
