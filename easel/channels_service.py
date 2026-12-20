"""封装本机视频号旁挂服务（wx_channels_download）。

Easel 不实现任何视频号下载逻辑，只做四件事：

1. 找到随包附带的二进制（`vendor/wx_channels/`）
2. 用独立的工作目录启动 / 停止它
3. 启动前**快照系统代理**，停止后**还原**——它会把系统代理指向
   `127.0.0.1:2023`，异常退出时不还原会导致整机断网
4. 把它的下载目录指到 `outputs/下载素材`，产物直接进内容库

界面只保留「启动 → 粘贴链接 → 开始下载」这一条路径：后端用服务自己的
`/api/scraper/fetch` 解析链接、`/api/v1/download_task/*` 建任务并跟踪进度，
所以不需要打开服务自带的管理页。
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API_PORT = 2022
PROXY_PORT = 2023

MIN_START_SECONDS = 1.0
MAX_START_SECONDS = 25.0
LOCAL_SERVERS = ("127.0.0.1", "localhost")


class ServiceError(Exception):
    """用户可读的失败原因；不携带内部细节。"""


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def binary() -> Path | None:
    """随包附带的二进制。

    打包态：<app>/vendor/wx_channels/
    开发态：<repo>/desktop/staging/app/vendor/wx_channels/（构建脚本的产物）
    """
    roots = [project_root(), project_root() / "desktop" / "staging" / "app"]
    for root in roots:
        base = root / "vendor" / "wx_channels"
        for name in ("wx_video_download", "wx_video_download.exe"):
            candidate = base / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
    return None


def data_dir() -> Path:
    """配置 / 数据库 / 日志 / 代理快照。必须在可写位置（App 包是只读的）。"""
    path = Path.home() / ".easel" / "wx_channels"
    path.mkdir(parents=True, exist_ok=True)
    return path


def download_dir() -> Path:
    """产物落点：Easel 内容库下的素材目录（跟随可重定位的 outputs）。"""
    from easel.paths import OUTPUTS_DIR

    path = OUTPUTS_DIR / "下载素材"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".writable"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return path
    except OSError:
        fallback = Path.home() / "Downloads"
        return fallback


def config_path() -> Path:
    return data_dir() / "config.yaml"


def _write_config() -> Path:
    """首次运行生成配置：固定端口 + 下载目录指向素材库。

    已存在的配置不覆盖（用户可能自己改过）。
    """
    path = config_path()
    if path.is_file():
        return path
    target = download_dir().as_posix()
    path.write_text(
        "# Easel 生成的视频号服务配置。删掉此文件会在下次启动时重新生成。\n"
        "download:\n"
        f'  dir: "{target}"\n'
        "api:\n"
        f"  port: {API_PORT}\n"
        "proxy:\n"
        "  enabled: true\n"
        "  system: true\n"
        f"  port: {PROXY_PORT}\n",
        encoding="utf-8")
    return path


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.35)
        return sock.connect_ex(("127.0.0.1", port)) == 0


# --- 系统代理：Windows（WinINET 注册表） ------------------------------------

_WIN_INET_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _win_proxy_state() -> dict:
    """读取当前用户的 WinINET 代理设置（Windows）。

    macOS 用 networksetup 按网络服务读写；Windows 只有一个用户级开关，
    对应的就是注册表这三项。
    """
    import winreg

    state = {"enabled": False, "server": "", "autoConfig": ""}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_INET_KEY) as key:
            for name, field in (("ProxyEnable", "enabled"),
                                ("ProxyServer", "server"),
                                ("AutoConfigURL", "autoConfig")):
                try:
                    value = winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    continue
                state[field] = bool(value) if field == "enabled" else str(value or "")
    except OSError:
        pass
    return state


def _win_apply_proxy(enabled: bool, server: str, auto_config: str = "") -> None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_INET_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1 if enabled else 0)
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server or "")
            winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, auto_config or "")
    except OSError:
        return
    _win_notify_proxy_changed()


def _win_notify_proxy_changed() -> None:
    """通知 WinINET 设置已变，让已在运行的浏览器不要沿用旧连接。

    尽力而为：调用失败不影响还原本身。
    """
    try:
        import ctypes

        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(None, 39, None, 0)  # SETTINGS_CHANGED
        wininet.InternetSetOptionW(None, 37, None, 0)  # REFRESH
    except Exception:  # noqa: BLE001 - 纯尽力而为，不向上抛
        pass


def _win_ensure_local_bypass() -> None:
    """保证 127.0.0.1 / localhost 永远不走代理。

    服务把系统代理指向自己后，如果 ProxyOverride 里没有本地例外，应用自己
    调用 127.0.0.1 的接口也会被塞进代理，服务一卡整个应用就没反应。
    """
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_INET_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                current = str(winreg.QueryValueEx(key, "ProxyOverride")[0] or "")
            except FileNotFoundError:
                current = ""
            parts = [part.strip() for part in current.split(";") if part.strip()]
            changed = False
            for item in ("127.0.0.1", "localhost", "<local>"):
                if item not in parts:
                    parts.append(item)
                    changed = True
            if changed:
                winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, ";".join(parts))
    except OSError:
        return
    if changed:
        _win_notify_proxy_changed()


def _win_points_at_service(state: dict) -> bool:
    if not state.get("enabled"):
        return False
    server = str(state.get("server") or "")
    return any(f"{host}:{PROXY_PORT}" in server for host in LOCAL_SERVERS)


# --- 系统代理：快照与还原 ---------------------------------------------------

def _networksetup(args: list[str]) -> str:
    if os.name == "nt":
        return ""
    try:
        result = subprocess.run(["networksetup", *args], capture_output=True,
                                text=True, timeout=15)
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _services() -> list[str]:
    out = _networksetup(["-listallnetworkservices"])
    return [line.strip() for line in out.splitlines()
            if line.strip() and not line.startswith("An asterisk") and not line.startswith("*")]


def _read_proxy(service: str, kind: str) -> dict:
    out = _networksetup([f"-get{kind}proxy", service])
    if not out:
        return {"enabled": False, "server": "", "port": 0}
    enabled = "enabled: yes" in out.lower()
    server = ""
    port = 0
    for line in out.splitlines():
        if line.lower().startswith("server:"):
            server = line.split(":", 1)[1].strip()
        elif line.lower().startswith("port:"):
            try:
                port = int(line.split(":", 1)[1].strip())
            except ValueError:
                port = 0
    return {"enabled": enabled, "server": server, "port": port}


def _points_at_service(state: dict) -> bool:
    return (bool(state.get("enabled"))
            and str(state.get("server", "")).lower() in LOCAL_SERVERS
            and int(state.get("port") or 0) == PROXY_PORT)


def snapshot_proxies() -> dict:
    """记录当前系统代理状态，落盘以便跨进程还原。"""
    if os.name == "nt":
        snapshot = {"windows": _win_proxy_state()}
    else:
        snapshot = {}
        for service in _services():
            snapshot[service] = {"web": _read_proxy(service, "web"),
                                 "secure": _read_proxy(service, "secureweb")}
    path = data_dir() / "proxy.json"
    try:
        path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return snapshot


def restore_proxies() -> list[str]:
    """按快照还原，只动仍指向本服务的项（用户中途改过的不碰）。"""
    path = data_dir() / "proxy.json"
    if not path.is_file():
        return []
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(snapshot, dict):
        return []

    if os.name == "nt":
        if not _win_points_at_service(_win_proxy_state()):
            return []
        before = snapshot.get("windows") if isinstance(snapshot.get("windows"), dict) else {}
        if before.get("enabled") and before.get("server"):
            _win_apply_proxy(True, str(before["server"]), str(before.get("autoConfig") or ""))
        else:
            # 原来是「直连」：关掉代理即可，ProxyServer 的值在关闭时无意义
            _win_apply_proxy(False, "", str(before.get("autoConfig") or ""))
        return ["windows"]

    touched = []
    for service, before in snapshot.items():
        if not isinstance(before, dict):
            continue
        for kind in ("web", "secure"):
            current = _read_proxy(service, kind)
            if not _points_at_service(current):
                continue
            previous = before.get(kind) or {}
            setter = "setwebproxy" if kind == "web" else "setsecurewebproxy"
            stater = "setwebproxystate" if kind == "web" else "setsecurewebproxystate"
            if previous.get("enabled") and previous.get("server") and previous.get("port"):
                _networksetup([f"-{setter}", service, str(previous["server"]), str(previous["port"])])
                _networksetup([f"-{stater}", service, "on"])
            else:
                _networksetup([f"-{stater}", service, "off"])
            if service not in touched:
                touched.append(service)
    return touched


# --- 状态 / 启停 ------------------------------------------------------------

def status() -> dict:
    exe = binary()
    return {
        "installed": exe is not None,
        "running": _port_open(API_PORT),
        "proxyListening": _port_open(PROXY_PORT),
        "apiPort": API_PORT,
        "proxyPort": PROXY_PORT,
        "embedUrl": f"http://127.0.0.1:{API_PORT}/",
        "downloadDir": str(download_dir()),
        "configPath": str(config_path()),
        "binaryPath": str(exe) if exe else "",
    }


def start() -> dict:
    """启动服务：快照代理 → 起进程 → 等端口。"""
    if _port_open(API_PORT):
        return {"ok": True, "alreadyRunning": True, **status()}

    exe = binary()
    if exe is None:
        raise ServiceError("安装包里没有视频号服务（vendor/wx_channels 缺失）")

    # 上次异常退出（进程被强杀、应用崩溃）可能把系统代理留在本服务上。
    # 启动前先按上次的快照还原，否则这台机器的浏览器会一直连不上网。
    if os.name == "nt" and _win_points_at_service(_win_proxy_state()):
        try:
            restore_proxies()
        except Exception:  # noqa: BLE001 - 还原失败不应阻断启动
            pass

    _write_config()
    snapshot_proxies()

    log = data_dir() / "service.log"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 =====\n")
        handle.flush()
        # Windows 上它是控制台程序：不设 CREATE_NO_WINDOW 会额外弹一个黑框 cmd，
        # 用户只想要「点一下按钮、界面里出结果」，所以这里强制无窗口。
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            subprocess.Popen(
                [str(exe), "--config", str(config_path()), "--workdir", str(data_dir()),
                 "--port", str(PROXY_PORT)],
                cwd=str(data_dir()), stdin=subprocess.DEVNULL,
                stdout=handle, stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=creationflags,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            )
        except OSError as error:
            raise ServiceError(f"无法启动视频号服务：{error.strerror or '未知错误'}") from None

    deadline = time.monotonic() + MAX_START_SECONDS
    while time.monotonic() < deadline:
        if _port_open(API_PORT):
            if os.name == "nt":
                _win_ensure_local_bypass()
            return {"ok": True, "alreadyRunning": False, **status()}
        time.sleep(0.4)

    # 起不来：还原代理，别把用户网络挂掉
    restore_proxies()
    raise ServiceError("视频号服务启动超时。日志见 ~/.easel/wx_channels/service.log")


def stop() -> dict:
    """停止服务并还原代理。按工作目录精确匹配，不误杀用户手动开的实例。"""
    marker = str(data_dir())
    stopped = 0
    if os.name != "nt":
        try:
            found = subprocess.run(["pgrep", "-f", marker], capture_output=True,
                                   text=True, timeout=10)
            for line in found.stdout.splitlines():
                pid = line.strip()
                if not pid.isdigit():
                    continue
                try:
                    subprocess.run(["kill", "-TERM", pid], timeout=5)
                    stopped += 1
                except (OSError, subprocess.SubprocessError):
                    pass
        except (OSError, subprocess.SubprocessError):
            pass
    else:  # Windows：按镜像名结束（服务只由 Easel 启动）
        try:
            subprocess.run(["taskkill", "/IM", "wx_video_download.exe", "/T", "/F"],
                           capture_output=True, timeout=15)
            stopped += 1
        except (OSError, subprocess.SubprocessError):
            pass

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _port_open(PROXY_PORT):
        time.sleep(0.3)

    restored = restore_proxies()
    return {"ok": True, "stopped": stopped, "proxyRestored": restored, **status()}


# --- 按 URL 下载：抓取 → 建任务 → 跟踪进度 ---------------------------------
#
# 旁挂服务自带两个能力：
#   /api/scraper/fetch            按 URL 解析出 content（平台、标题、媒体地址）
#   /api/v1/download_task/*       建任务、查列表、看进度
# 这里只做编排，让界面能「粘贴链接 → 看到开始下载」，不必打开服务自带页面。

STATUS_NAMES = {
    0: "waiting", 1: "preparing", 2: "downloading", 3: "paused",
    4: "merging", 5: "finished", 6: "failed", 7: "cancelled",
}

_jobs: dict = {}
_jobs_lock = threading.Lock()


def _api(method: str, path: str, payload=None, params=None, timeout: float = 30.0) -> dict:
    url = f"http://127.0.0.1:{API_PORT}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except OSError as error:
        raise ServiceError(f"视频号服务不可达：{error}") from None
    try:
        body = json.loads(raw or "{}")
    except ValueError:
        raise ServiceError("视频号服务返回了无法解析的数据") from None
    if body.get("code") not in (0, None):
        raise ServiceError(str(body.get("msg") or "视频号服务返回错误"))
    return body.get("data") or {}


def _tasks(limit: int = 50) -> list:
    data = _api("GET", "/api/v1/download_task/list", params={"page": 1, "page_size": limit})
    items = data.get("list")
    return items if isinstance(items, list) else []


def _task_by_id(task_id: str) -> dict | None:
    for task in _tasks():
        if str(task.get("id")) == str(task_id):
            return task
    return None


def _task_state(task: dict) -> str:
    raw = task.get("status")
    if isinstance(raw, int):
        return STATUS_NAMES.get(raw, "unknown")
    if isinstance(raw, str):
        if raw.isdigit():
            return STATUS_NAMES.get(int(raw), raw)
        return raw
    return "unknown"


def _task_percent(task: dict) -> int:
    for key in ("percent", "percentage", "progress_percent"):
        value = task.get(key)
        if isinstance(value, (int, float)):
            return max(0, min(100, int(value)))
    progress = task.get("progress")
    if isinstance(progress, dict):
        for key in ("percent", "percentage"):
            value = progress.get(key)
            if isinstance(value, (int, float)):
                return max(0, min(100, int(value)))
    if isinstance(progress, (int, float)):
        return max(0, min(100, int(progress)))
    return 0


def _task_name(task: dict) -> str:
    for key in ("name", "title", "filename", "file_name"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""



def _friendly_error(message: str) -> str:
    """把服务端的英文内部错误换成用户能照做的提示。"""
    lowered = message.lower()
    if "client socket" in lowered:
        return ("服务还没和微信建立连接：请在微信里打开任意一条视频号内容（或重启微信）后，再点一次下载。")
    if "unsupported channels url" in lowered:
        return "这条链接不被视频号服务支持：请在微信里用「分享 → 复制链接」重新取一条再试。"
    return message

def _job_set(job_id: str, **fields) -> None:
    with _jobs_lock:
        _jobs.setdefault(job_id, {}).update(fields)


def _job_get(job_id: str) -> dict:
    with _jobs_lock:
        return dict(_jobs.get(job_id) or {})


from easel import sph_download


def _sph_cookie() -> str:
    """从服务配置里读元宝登录 cookie（cloudflare.sphCookie）。"""
    try:
        text = config_path().read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r'sphCookie:\s*"([^"]*)"', text)
    return match.group(1) if match else ""


def quick_download(url: str) -> dict:
    """解析分享链接并下载，返回可轮询的 jobId。"""
    job_id = uuid.uuid4().hex[:10]
    _job_set(job_id, state="scraping", percent=0, message="正在解析链接…", url=url)
    threading.Thread(target=_quick_worker, args=(job_id, url), daemon=True).start()
    threading.Thread(target=_parse_watchdog, args=(job_id,), daemon=True).start()
    return {"jobId": job_id}


def _parse_watchdog(job_id: str, timeout: float = 75.0) -> None:
    """解析阶段卡死时的兜底：到点还没进入下载就直接判失败。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(2)
        job = _job_get(job_id)
        if not job or job.get("state") != "scraping":
            return
    job = _job_get(job_id)
    if job and job.get("state") == "scraping":
        _job_set(job_id, state="error",
                 message="解析超时（链接可能失效或网络不稳），请重新复制分享链接再试")


def quick_job(job_id: str) -> dict:
    job = _job_get(job_id)
    if not job:
        raise ServiceError("找不到该下载任务")
    return job


def _quick_worker(job_id: str, url: str) -> None:
    def step(name: str, extra: str = "") -> None:
        try:
            from easel.sph_download import DEBUG_LOG
            DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
            with DEBUG_LOG.open("a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%H:%M:%S')} worker.step {name} {extra}\n")
        except OSError:
            pass

    step("start")
    try:
        # DNS/连接抖动很常见：解析本身是可重试的，重试几次再报错
        info = None
        for resolve_retry in range(3):
            try:
                info = sph_download.resolve(url, _sph_cookie())
                break
            except sph_download.SphError:
                raise
            except Exception as connect_error:  # noqa: BLE001
                step("resolve_retry", f"{resolve_retry + 1}: {connect_error}"[:120])
                if resolve_retry == 2:
                    raise
                time.sleep(2)
        step("resolved", str(len((info or {}).get("video_url") or "")))
        lines = (info.get("title") or "").strip().splitlines()
        title = lines[0] if lines else "视频号视频"

        _job_set(job_id, state="downloading", percent=0, title=title,
                 message="开始下载…")
        filename = sph_download.safe_filename(title, "")
        step("download.start", filename)
        path = sph_download.download(
            info["video_url"], download_dir(), filename,
            on_progress=lambda pct: _job_set(
                job_id, percent=pct, message=f"下载中… {pct}%"),
        )
        step("download.done", path.name)
        _job_set(job_id, state="done", percent=100, name=path.name,
                 message="下载完成")
    except sph_download.SphError as error:
        step("error", str(error)[:120])
        _job_set(job_id, state="error", message=str(error))
    except Exception as error:  # noqa: BLE001
        step("exception", f"{type(error).__name__}: {error}"[:160])
        _job_set(job_id, state="error", message=f"下载失败：{error}")


def heal_stale_proxy() -> bool:
    """启动自愈：代理还指着本服务、但服务没在跑时恢复它。

    上次非正常退出（强杀应用、崩溃）会留下这种状态：系统代理指向
    127.0.0.1:2023 而后端服务已经没了，结果整机网络和应用都像卡死。
    """
    if os.name != "nt":
        return False
    if not _win_points_at_service(_win_proxy_state()):
        return False
    if _port_open(API_PORT):
        return False
    restored = restore_proxies()
    if not restored:
        _win_apply_proxy(False, "", "")
    return True
