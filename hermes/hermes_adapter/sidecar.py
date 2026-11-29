"""dsh-pet 独立运行时的进程管理。

Hermes 侧只做三件事：用独立的 ``DSH_HOME`` 拉起 dsh-pet 现成的独立模式进程（``lib/standalone.js``）、
按运行时状态文件确认它真的起来了、在插件被停用/卸载时把它关掉。桌宠内部逻辑一律不重写。

始终成立：
- 只认自己数据目录下的 ``standalone-runtime.json``，绝不按端口盲杀别的实例；
- 启动幂等：已经在跑就直接复用，不会再起第二只；
- 任何一步失败都抛 ``SidecarError`` 或返回带原因的状态，不 silence 掉“没起来”这件事。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import api

_log = logging.getLogger("dsh_pet_hermes")

PLUGIN_ID = "dsh-pet"
DEFAULT_PORT = 3080
#: 探测邻居实例的端口跨度（含起始端口本身）；独立模式被占用时逐端口顺延。
PROBE_SPAN = 10

#: 首次拉起时等待“服务监听 + 健康检查”的总时长；Electron 下载不在这条路径上等。
START_TIMEOUT = 45.0
#: 收尾等待进程退出的时长（正常是 POST /quit 后的优雅退出）。
STOP_TIMEOUT = 15.0

#: 市场安装只 clone 仓库、不跑安装脚本，插件目录里没有自带运行时；首次启动按锁文件钉住的版本补一份。
#: 版本不是自更新：升级要新 PR，reviewer 才看得见 sha 与版本一起 bump。
RUNTIME_PACKAGE = "dsh-pet"
#: npm install 的等待上限：80 MB 左右，慢网络下也够用。
RUNTIME_NPM_TIMEOUT = 600.0
#: 随插件发布的运行时锁文件（``hermes/runtime-lock/``）：dsh-pet@<固定版本> 及全部间接依赖的
#: 精确版本 + tarball integrity。装运行时用 ``npm ci`` 读这份锁，而不是 ``npm install <包>``——
#: 后者会照 dsh-pet 自己声明的 ``^`` 范围在每次首启重新解析依赖树，pin 住的只有顶层那一个包。
RUNTIME_LOCK_DIR = Path(__file__).resolve().parent.parent / "runtime-lock"
#: 锁文件读不出来时的兜底版本（仓库被裁剪/损坏才会走到这里）。
FALLBACK_RUNTIME_VERSION = "0.4.7"


def _pinned_runtime_version() -> str:
    """从 ``runtime-lock/package.json`` 读 dsh-pet 钉死的版本。

    版本只留一处：锁文件。代码里再写一遍常量迟早漂——锁文件升了、日志还报旧版本，
    首启日志与实际装出来的东西对不上号。
    """
    try:
        manifest = json.loads((RUNTIME_LOCK_DIR / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return FALLBACK_RUNTIME_VERSION
    pinned = (manifest.get("dependencies") or {}).get(RUNTIME_PACKAGE)
    return pinned if isinstance(pinned, str) and pinned else FALLBACK_RUNTIME_VERSION


RUNTIME_VERSION = _pinned_runtime_version()

#: 传给 node / Electron / npm 的环境白名单：子进程只需要“能跑起来”的路径、临时目录和用户目录。
#: Hermes 进程自己的整套环境一律不继承——那份环境里有各家 provider 的 key，而运行时是 npm 现取的代码。
_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "TEMP",
        "TMP",
        "TMPDIR",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "LANG",
        "LC_ALL",
    }
)
#: 显式 opt-in 的运行时定位/调试开关（用户/宿主自己设的），不是凭据，按需透传。
#: DSH_PET_HELPER_DEBUG_PORT 是文档里给的 CDP 调试口，排查桌面菜单/动画时要用。
_ENV_RUNTIME_KEYS = frozenset(
    {"DSH_PET_ELECTRON_PATH", "DSH_PET_ELECTRON_MIRROR", "DSH_PET_HELPER_DEBUG_PORT"}
)
#: npm 的 proxy / registry / cache 配置是工具配置，不是凭据，装运行时的时候照原样透传。
_ENV_NPM_PREFIX = "NPM_CONFIG_"


def _child_env(extra: Optional[dict[str, str]] = None, *, npm: bool = False) -> dict[str, str]:
    """构造给 node / Electron / npm 的最小环境。

    只带白名单里的变量（路径、临时目录、用户目录）加 ``extra`` 显式给出的那几项；
    调用方永远不该把 ``os.environ`` 整份塞给子进程。变量名按原样复制——Windows 上环境变量
    大小写不敏感，改写大小写反而可能弄坏 ``PATH`` 这类键。
    """
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _ENV_KEYS or upper in _ENV_RUNTIME_KEYS or (npm and upper.startswith(_ENV_NPM_PREFIX)):
            env[key] = value
    if extra:
        for key, value in extra.items():
            # 显式给的键先清掉继承来的同名项（Windows 上键名大小写不敏感），
            # 空值等于“这一项不要”，而不是“留一份从宿主继承来的旧值”。
            upper = key.upper()
            for inherited in [existing for existing in env if existing.upper() == upper]:
                env.pop(inherited, None)
            if value:
                env[key] = value
    return env


class SidecarError(RuntimeError):
    """拉起或收尾失败，消息可直接给用户看。"""


@dataclass(frozen=True)
class Runtime:
    """运行时状态文件的内容（只取这里用得上的字段）。"""

    pid: int
    port: int
    token: str
    settings_url: str
    plugin_root: str


def _pid_alive(pid: int) -> bool:
    """进程是否还活着；权限不足按“活着”处理，避免误判后重复拉起。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # Windows 上直接问内核：OpenProcess + GetExitCodeProcess 比 os.kill(pid, 0) 靠谱
        # （后者在 CPython 里对某些状态会抛 SystemError）。
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # ERROR_ACCESS_DENIED = 5：进程还在，只是不让我们查
            return kernel32.GetLastError() == 5
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, SystemError):
        return False
    return True


def _port_open(port: int, timeout: float = 0.2) -> bool:
    """回环端口上还有人在监听吗（只连不写，用来判断实例是否真的退干净）。"""
    if not 1 <= port <= 65535:
        return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def _electron_rel_path() -> Path:
    """$DSH_HOME/electron 下可执行文件的相对位置（与 dsh-pet 的 electron.ts 一致）。"""
    if sys.platform == "win32":
        return Path("electron.exe")
    if sys.platform == "darwin":
        return Path("Electron.app") / "Contents" / "MacOS" / "Electron"
    return Path("electron")


def _shared_electron_hint() -> Optional[Path]:
    """本机 DSH 已经下过 Electron 时直接借用，别让插件数据目录再存一份 350MB。

    只给「提示」：dsh-pet 的解析器只认存在且非空的文件，指错了它会自己回落去下载，
    所以这里判断失败也不影响启动，只是多下一次。
    """
    base = os.environ.get("DSH_HOME", "").strip()
    home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
    candidate = (Path(base) if base else home / ".dsh") / "electron" / _electron_rel_path()
    try:
        return candidate if candidate.is_file() and candidate.stat().st_size > 0 else None
    except OSError:
        return None


def _plugin_data_dir() -> Path:
    """Hermes 的 profile 专属插件数据根；拿不到时退回 HERMES_HOME 约定路径。"""
    try:
        from plugins.plugin_storage import plugin_data_dir  # type: ignore

        return plugin_data_dir(PLUGIN_ID)
    except Exception:
        home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
        path = Path(home) / "plugin-data" / PLUGIN_ID
        path.mkdir(parents=True, exist_ok=True)
        return path


class Sidecar:
    """一只 Hermes 专属的 dsh-pet 进程。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._cleanup_on_exit = False

        self.root = Path(__file__).resolve().parents[1]  # = 插件根（hermes/）
        self.data_dir = _plugin_data_dir()
        #: 市场安装（只 clone 插件子目录）时用的运行时落地处：npm install --prefix 到这里。
        self.runtime_dir = self.data_dir / "runtime"
        self.package_dir = self._resolve_package_dir()
        self.script = self.package_dir / "lib" / "standalone.js"
        self.home = self.data_dir / "runtime-home"
        self.state_dir = self.home / "dsh-pet"
        self.state_file = self.state_dir / "standalone-runtime.json"
        self.log_file = self.state_dir / "hermes-launch.log"
        self.dsh_log = self.state_dir / "logs.txt"

    def _resolve_package_dir(self) -> Path:
        """找到 dsh-pet 包根（含 lib/standalone.js）。

        本层不携带桌宠代码，只指路，按优先级：
        环境变量 DSH_PET_HOME / 设置 dsh_pet_path / 插件自带的 dsh-pet/ /
        首启自举的 npm 运行时 / 安装时写入的 package-path.json / 仓库同级目录 / 插件目录下 node_modules。
        """
        env = os.environ.get("DSH_PET_HOME", "").strip()
        configured = str(self._setting("dsh_pet_path", "") or "").strip()
        candidates: list[Path] = []
        if env:
            candidates.append(Path(env))
        if configured:
            candidates.append(Path(configured))
        # 插件自带的一份运行时：安装脚本把 dsh-pet 的可分发部分复制到插件目录下的 dsh-pet/，
        # 装完的插件不依赖仓库还在不在原路径（复制安装、可整体卸载）。
        vendored = self.root / "dsh-pet"
        candidates.append(vendored)
        # 市场安装不跑安装脚本，插件目录里没有 dsh-pet/；首次启动由 ensure_runtime() 装到这里。
        candidates.append(self.runtime_dir / "node_modules" / RUNTIME_PACKAGE)
        # 安装脚本把仓库里 dsh-pet 的真实位置写在这里：插件被复制到
        # <HERMES_HOME>/plugins 之后，自己已经不在仓库里了，靠相对路径找不到。
        pointer = self.root / "package-path.json"
        try:
            recorded = json.loads(pointer.read_text("utf-8-sig")).get("packageRoot", "")
            if recorded:
                candidates.append(Path(str(recorded)))
        except (OSError, ValueError):
            pass
        candidates.append(self.root.parent / "dsh-pet")
        candidates.append(self.root / "node_modules" / "dsh-pet")
        for candidate in candidates:
            if (candidate / "lib" / "standalone.js").exists():
                return candidate
        return vendored

    # ── 配置 ───────────────────────────────────────────────────────────
    def _setting(self, key: str, default: Any) -> Any:
        try:
            value = self._ctx.get_config(key, default)
        except Exception:
            return default
        return default if value is None else value

    @property
    def autostart(self) -> bool:
        return bool(self._setting("autostart", True))

    @property
    def port(self) -> int:
        # 环境变量优先：多实例并存时（QA 隔离环境与日常实例同机）必须能钉死端口，
        # 否则默认端口被占会自动顺延到别人的端口段上，误绑别的实例。
        for source in (os.environ.get("DSH_PET_PORT"), self._setting("port", DEFAULT_PORT)):
            try:
                value = int(str(source).strip())
            except (TypeError, ValueError):
                continue
            if 1 <= value <= 65535:
                return value
        return DEFAULT_PORT

    def node_path(self) -> Optional[str]:
        """优先用设置里的路径，其次 PATH 里的 node。"""
        configured = str(self._setting("node_path", "") or "").strip()
        if configured:
            return configured if Path(configured).exists() else None
        found = shutil.which("node")
        if found:
            return found
        for candidate in (
            r"C:\Program Files\nodejs\node.exe",
            r"C:\Program Files (x86)\nodejs\node.exe",
            "/usr/local/bin/node",
            "/usr/bin/node",
        ):
            if Path(candidate).exists():
                return candidate
        return None

    def npm_path(self) -> Optional[str]:
        """PATH 里的 npm（Windows 上是 npm.cmd）。"""
        for name in ("npm", "npm.cmd"):
            found = shutil.which(name)
            if found:
                return found
        return None

    def ensure_runtime(self) -> Path:
        """确保有可用的 dsh-pet 包根；市场安装没有自带运行时，首次启动补一份固定版本。

        安装走 ``npm ci`` + 仓库自带的 ``runtime-lock/package-lock.json``：dsh-pet@<固定版本>
        连同它全部间接依赖的精确版本、tarball integrity 都钉死在锁文件里，每次首启装出来的是
        同一棵依赖树。失败就把 npm 的原话抛给用户，不吞成“找不到入口”。这不是自更新——版本
        与锁文件由仓库写死，升级要提 PR（catalog 的信任模型是固定 SHA + 固定版本）。
        """
        if self.script.exists():
            return self.package_dir
        npm = self.npm_path()
        if not npm:
            raise SidecarError(
                "没有找到 dsh-pet 运行时，也找不到 npm；先跑一次 scripts/hermes-plugin-install.ps1"
                "（自带运行时），或把 npm 放进 PATH 后重试。"
            )
        manifest = RUNTIME_LOCK_DIR / "package.json"
        lockfile = RUNTIME_LOCK_DIR / "package-lock.json"
        if not (manifest.is_file() and lockfile.is_file()):
            raise SidecarError(
                f"插件目录里缺运行时锁文件（{lockfile} 不存在），插件不完整或版本太旧；"
                "用 `hermes plugins install dsh-pet --force` 重装一次再来。"
            )
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        # 锁文件复制进运行时目录：npm ci 只认 cwd 里的 package.json + package-lock.json。
        shutil.copy2(manifest, self.runtime_dir / manifest.name)
        shutil.copy2(lockfile, self.runtime_dir / lockfile.name)
        _log.info(
            "dsh-pet 运行时缺失，按锁文件装 %s@%s 到 %s（首次启动需要联网，约 80 MB）",
            RUNTIME_PACKAGE,
            RUNTIME_VERSION,
            self.runtime_dir,
        )
        cmd = [
            npm,
            "ci",
            "--omit=dev",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
        ]
        try:
            done = subprocess.run(  # noqa: S603 - 固定 argv，无 shell
                cmd,
                cwd=str(self.runtime_dir),
                env=_child_env(npm=True),
                capture_output=True,
                text=True,
                timeout=RUNTIME_NPM_TIMEOUT,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SidecarError(f"安装 dsh-pet 运行时失败：{exc}") from exc
        if done.returncode != 0:
            tail = ((done.stderr or "") or (done.stdout or "")).strip()[-400:]
            raise SidecarError(f"安装 dsh-pet 运行时失败（npm 退出码 {done.returncode}）：{tail}")
        self.package_dir = self._resolve_package_dir()
        self.script = self.package_dir / "lib" / "standalone.js"
        if not self.script.exists():
            raise SidecarError(
                f"npm 装完仍然找不到 {self.script}；把插件数据目录 {self.runtime_dir} 删掉后重试，"
                "或在插件设置 dsh_pet_path 里指定一份 dsh-pet 包目录。"
            )
        self._apply_overlay()
        return self.package_dir

    def _apply_overlay(self) -> None:
        """把 ``hermes/overlay/`` 里的 fork 核心产物覆盖到刚装好的上游包上。

        交互中心（``/hermes/*`` 路由、动作邮箱、桌面面板）是 fork 对 dsh-pet 核心的改动，
        编译进 ``lib/standalone.js`` 与 ``runtime/electron-helper/`` 的几份产物里；市场安装
        用 ``npm ci`` 装的是上游 npm 包，不含这些。overlay 随插件子目录一起分发，首启覆盖后
        市场版和仓库根版功能一致。仓库根安装（自带 vendored）不经过 npm ci，自然也不会走到这里。
        """
        overlay = self.root / "overlay"
        if not overlay.is_dir():
            return
        applied = 0
        for source in overlay.rglob("*"):
            if not source.is_file():
                continue
            relative = source.relative_to(overlay)
            target = self.package_dir / relative
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                applied += 1
            except OSError:
                _log.warning("dsh-pet overlay 覆盖失败：%s", source, exc_info=True)
        if applied:
            _log.info("dsh-pet overlay：覆盖 %d 个文件到 %s", applied, self.package_dir)

    # ── 运行时状态 ─────────────────────────────────────────────────────
    def read_runtime(self) -> Optional[Runtime]:
        """读运行时状态文件；进程已死或文件损坏都返回 None。"""
        try:
            raw = json.loads(self.state_file.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        try:
            runtime = Runtime(
                pid=int(raw["pid"]),
                port=int(raw["port"]),
                token=str(raw["token"]),
                settings_url=str(raw.get("settingsUrl", "")),
                plugin_root=str(raw.get("pluginRoot", "")),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if not self._alive(runtime.pid):
            return None
        return runtime

    def _alive(self, pid: int) -> bool:
        """进程是否还活着。

        Windows 上 ``os.kill(pid, 0)`` 对“已退出但句柄还开着”的自己人仍报存在，
        所以自己拉起的那个必须走 ``Popen.poll()`` 回收，别的 pid 才用系统探测。
        """
        proc = self._proc
        if proc is not None and proc.pid == pid:
            return proc.poll() is None
        return _pid_alive(pid)

    def health(self, port: int) -> Optional[dict]:
        try:
            status, body = api.request(port, "GET", "/health", with_route=False, timeout=1.0)
        except Exception:
            return None
        return body if status == 200 and isinstance(body, dict) else None

    def current(self) -> Optional[Runtime]:
        """正在跑并且真的能应答的那只；不可应答的当没跑。"""
        runtime = self.read_runtime()
        if runtime is None:
            return None
        return runtime if self.health(runtime.port) else None

    def status(self) -> dict:
        runtime = self.current()
        return {
            "running": runtime is not None,
            "pid": runtime.pid if runtime else None,
            "port": runtime.port if runtime else None,
            "settingsUrl": runtime.settings_url if runtime else None,
            "home": str(self.home),
            "packageRoot": str(self.package_dir),
            "script": str(self.script),
            "scriptExists": self.script.exists(),
            "node": self.node_path(),
            "log": str(self.log_file),
        }

    # ── 邻居实例 ───────────────────────────────────────────────────────
    def probe_instances(self, span: int = PROBE_SPAN) -> list[dict]:
        """扫 port..port+span，找出还活着的 dsh-pet 独立实例。

        ``/health`` 是运维端点、不要令牌，回包里带 name 和 pid，正好能区分
        「桌宠服务」和「别的程序恰好占了这个端口」。DSH 自己那只也会被找出来。
        """
        found: list[dict] = []
        base = self.port
        for port in range(base, min(base + span, 65535) + 1):
            try:
                status, body = api.request(port, "GET", "/health", with_route=False, timeout=0.25)
            except Exception:
                continue
            if status != 200 or not isinstance(body, dict):
                continue
            if body.get("name") != "dsh-pet-standalone":
                continue
            try:
                pid = int(body.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            found.append({"port": port, "pid": pid, "root": str(body.get("pluginRoot") or "")})
        return found

    def leftover_instances(self) -> list[dict]:
        """除自己这只以外的实例（非自己 pid 的都算）。"""
        own = self.read_runtime()
        own_pid = own.pid if own else 0
        return [item for item in self.probe_instances() if item["pid"] != own_pid]

    def pid_alive(self, pid: int) -> bool:
        """对外暴露的存活判断（卸载后复查用）。"""
        return _pid_alive(pid)

    def port_open(self, port: int) -> bool:
        """对外暴露的端口判断（卸载后复查用）。"""
        return _port_open(port)

    def terminate_pid(self, pid: int) -> None:
        """按 pid 连子进程一起结束（Windows 走 taskkill /T）。"""
        self._force_kill(pid)

    # ── 启停 ───────────────────────────────────────────────────────────
    def start(self, *, cleanup_on_exit: bool = True, timeout: float = START_TIMEOUT) -> dict:
        """拉起桌宠；已经在跑就复用，不会起第二只。"""
        with self._lock:
            existing = self.current()
            if existing is not None:
                return {"ok": True, "reused": True, "others": self.leftover_instances(), **self.status()}
            # 拉起前先看邻居：端口段里已经有人（DSH 那只、或上次没退干净的）也要说出来，
            # 否则屏幕上多出一只窗口，用户会以为是同一只宠物不听话。
            others = self.leftover_instances()
            if others:
                _log.warning(
                    "dsh-pet 桌宠：端口 %s 上还有别的实例在跑（pid %s），会各弹一个窗口",
                    ", ".join(str(item["port"]) for item in others),
                    ", ".join(str(item["pid"]) for item in others),
                )
            # 自带运行时 / npm 自举 / 设置里的路径都没命中时，这里会抛出可读的错误。
            self.ensure_runtime()
            node = self.node_path()
            if not node:
                raise SidecarError("找不到 node 可执行文件；请在插件设置里填 node_path，或把 node 放进 PATH。")

            self.state_dir.mkdir(parents=True, exist_ok=True)
            # 借本机 DSH 已下好的 Electron（若存在），避免每次重装都把 350MB 重新拉一遍。
            shared_electron = _shared_electron_hint()
            # 最小环境：只有路径/临时目录/用户目录，加 DSH_HOME（和显式给的 Electron 定位）。
            # 不整份继承 Hermes 的环境——桌宠跑的是 npm 取回来的代码，不该看到宿主的 provider key。
            env = _child_env({"DSH_HOME": str(self.home)})
            if shared_electron is not None and not env.get("DSH_PET_ELECTRON_PATH"):
                env["DSH_PET_ELECTRON_PATH"] = str(shared_electron)

            creationflags = 0
            if sys.platform == "win32":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            log = open(self.log_file, "ab")
            try:
                proc = subprocess.Popen(  # noqa: S603 - 固定 argv，无 shell
                    [node, str(self.script), "--port", str(self.port)],
                    cwd=str(self.package_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                    close_fds=True,
                )
            finally:
                log.close()

            self._proc = proc
            self._cleanup_on_exit = cleanup_on_exit

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                code = proc.poll()
                if code is not None:
                    self._proc = None
                    raise SidecarError(
                        f"桌宠进程启动即退出（退出码 {code}）；日志尾巴：{self._log_tail()}"
                    )
                runtime = self.read_runtime()
                if runtime is not None and runtime.pid == proc.pid and self.health(runtime.port):
                    return {
                        "ok": True,
                        "reused": False,
                        "others": others,
                        "electron": str(shared_electron) if shared_electron is not None else None,
                        **self.status(),
                    }
                time.sleep(0.25)

            # 超时不能把半启动的进程丢在后台：先收掉这次拉起的这只，再报错。
            self._force_kill(proc.pid)
            self._proc = None
            self._cleanup_on_exit = False
            raise SidecarError(
                f"等了 {int(timeout)} 秒桌宠仍未就绪，已结束这次启动的进程；日志尾巴：{self._log_tail()}"
            )

    def stop(self, timeout: float = STOP_TIMEOUT) -> dict:
        """优雅收尾自己这一份；没有在跑就返回 ``stopped: False``。"""
        with self._lock:
            runtime = self.read_runtime()
            if runtime is None:
                return self._stop_owned_proc()

            # 动手之前先确认这个 pid 真是桌宠：状态文件可能来自上次崩溃前的运行，
            # pid 早被系统分配给了别的进程，按它强杀会误伤。
            verified = self._proc is not None and self._proc.pid == runtime.pid
            if not verified:
                verified = self._owned_by_runtime(runtime)

            # 严格按状态文件里的凭据请求退出，不按端口猜、不按名字杀。
            try:
                api.request(
                    runtime.port,
                    "POST",
                    "/quit",
                    token=runtime.token,
                    payload={},
                    timeout=2.0,
                )
            except Exception:
                pass  # 响应不保证送达（发起者通常就是即将被停掉的 Helper），以进程是否消失为准

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not self._alive(runtime.pid):
                    self._proc = None
                    self._cleanup_on_exit = False
                    return {"ok": True, "stopped": True, "pid": runtime.pid}
                time.sleep(0.2)

            if not verified:
                # 对不上号：只清掉过期的状态文件，绝不对别人的 pid 动手。
                self._proc = None
                self._cleanup_on_exit = False
                try:
                    self.state_file.unlink()
                except OSError:
                    pass
                return {"ok": True, "stopped": False, "reason": "unverified-pid", "pid": runtime.pid}

            self._force_kill(runtime.pid)
            self._proc = None
            self._cleanup_on_exit = False
            return {"ok": True, "stopped": True, "pid": runtime.pid, "forced": True}

    def _stop_owned_proc(self) -> dict:
        """状态文件没了，但本次进程确实拉起过一只：直接收自己这只，别留孤儿窗口。"""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self._proc = None
            return {"ok": True, "stopped": False, "reason": "not-running"}
        pid = proc.pid
        self._force_kill(pid)
        self._proc = None
        self._cleanup_on_exit = False
        return {"ok": True, "stopped": True, "pid": pid, "forced": True}

    def _owned_by_runtime(self, runtime: Runtime) -> bool:
        """健康检查回的 pid 与状态文件一致，才算“这只进程是我们的”。"""
        body = self.health(runtime.port)
        try:
            return bool(body) and int(body.get("pid", -1)) == runtime.pid
        except (TypeError, ValueError):
            return False

    def _force_kill(self, pid: int) -> None:
        """兜底：优雅退出超时才动手，且只动状态文件里那个 pid。"""
        if self._proc is not None and self._proc.pid == pid:
            self._proc.terminate()
            try:
                self._proc.wait(3)
                return
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(3)
                except subprocess.TimeoutExpired:
                    pass
                return
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
            else:
                os.kill(pid, 15)
        except Exception:
            pass
        try:
            self.state_file.unlink()
        except OSError:
            pass

    def _log_tail(self, lines: int = 6) -> str:
        for candidate in (self.log_file, self.dsh_log):
            try:
                text = candidate.read_text("utf-8", errors="replace").strip()
            except OSError:
                continue
            if text:
                tail = [line for line in text.splitlines() if line.strip()][-lines:]
                return f"{candidate.name}: " + " | ".join(tail)
        return "（没有日志）"

    def stop_if_owned(self) -> None:
        """只在“这个进程自己拉起的”情况下收尾，避免任意 CLI 进程误停网关那只。"""
        if not self._cleanup_on_exit:
            return
        try:
            self.stop()
        except Exception:
            pass