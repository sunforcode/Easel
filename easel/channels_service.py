"""封装本机视频号旁挂服务（wx_channels_download）。

Easel 不实现任何视频号下载逻辑，只做四件事：

1. 找到随包附带的二进制（`vendor/wx_channels/`）
2. 用独立的工作目录启动 / 停止它
3. 启动前**快照系统代理**，停止后**还原**——它会把系统代理指向
   `127.0.0.1:2023`，异常退出时不还原会导致整机断网
4. 把它的下载目录指到 `outputs/下载素材`，产物直接进内容库

界面侧用 iframe 承载它自带的管理页（实测无 CSP / X-Frame-Options，可嵌入），
所以不存在「Easel 另开一个应用」这回事。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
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
    """记录所有网络服务当前的 web/secure 代理状态，落盘以便跨进程还原。"""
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

    _write_config()
    snapshot_proxies()

    log = data_dir() / "service.log"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 =====\n")
        handle.flush()
        try:
            subprocess.Popen(
                [str(exe), "--config", str(config_path()), "--workdir", str(data_dir()),
                 "--port", str(PROXY_PORT)],
                cwd=str(data_dir()), stdin=subprocess.DEVNULL,
                stdout=handle, stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            )
        except OSError as error:
            raise ServiceError(f"无法启动视频号服务：{error.strerror or '未知错误'}") from None

    deadline = time.monotonic() + MAX_START_SECONDS
    while time.monotonic() < deadline:
        if _port_open(API_PORT):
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
