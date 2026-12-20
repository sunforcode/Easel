"""腾讯元宝扫码登录：弹窗 → 用户扫码 → 抓 cookie → 写入服务配置。

用于视频号分享链接解析（sph_download.resolve 需要 cloudflare.sphCookie）。
登录窗口由 Playwright 打开，扫码完成后自动关闭并把 cookie 写进
`~/.easel/wx_channels/config.yaml`。
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from pathlib import Path

import httpx

from easel import sph_download

PROFILE_DIR = Path.home() / ".easel" / "yuanbao-login"
PROBE_SHARE = "https://weixin.qq.com/sph/AdAgEkP5l4"

_jobs: dict = {}
_lock = threading.Lock()


def _set(job_id: str, **fields) -> None:
    with _lock:
        _jobs.setdefault(job_id, {}).update(fields)


def start() -> dict:
    """打开登录窗口，返回可轮询的 jobId。"""
    job_id = uuid.uuid4().hex[:10]
    _set(job_id, state="waiting", message="请在弹出的窗口里扫码登录")
    threading.Thread(target=_worker, args=(job_id,), daemon=True).start()
    return {"jobId": job_id}


def status(job_id: str) -> dict:
    with _lock:
        job = dict(_jobs.get(job_id) or {})
    if not job:
        raise KeyError(job_id)
    return job


def _probe(cookie: str) -> bool:
    """用当前 cookie 调一次解析，能返回 export id 就算登录完成。"""
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.post(
                "https://yuanbao.tencent.com/api/weixin/get_parse_result",
                headers={**sph_download.YUANBAO_HEADERS, "cookie": cookie},
                json={"type": "video_channel_url", "url": PROBE_SHARE, "scene": 1},
            )
        if resp.status_code != 200:
            return False
        data = (resp.json() or {}).get("data") or {}
        return bool(data.get("wx_export_id"))
    except Exception:  # noqa: BLE001 - 探测失败继续等
        return False


def _worker(job_id: str, timeout: float = 300.0) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as error:  # noqa: BLE001
        _set(job_id, state="error", message=f"登录组件不可用：{error}")
        return

    _set(job_id, state="waiting", message="请在弹出的窗口里扫码登录")
    try:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                viewport={"width": 1000, "height": 760},
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://yuanbao.tencent.com/", wait_until="domcontentloaded", timeout=60000)

            deadline = time.time() + timeout
            while time.time() < deadline:
                time.sleep(3)
                cookies = ctx.cookies()
                jar = {c["name"]: c["value"] for c in cookies
                       if ("tencent.com" in c["domain"] or "yuanbao" in c["domain"]) and c.get("value")}
                if not jar:
                    continue
                header = "; ".join(f"{k}={v}" for k, v in jar.items())
                if _probe(header):
                    saved = _save_cookie(header)
                    _set(job_id, state="done", message="登录成功" + ("" if saved else "（写入配置失败）"))
                    ctx.close()
                    return
            _set(job_id, state="timeout", message="登录超时，请重试")
            ctx.close()
    except Exception as error:  # noqa: BLE001
        _set(job_id, state="error", message=f"登录失败：{error}")


def _save_cookie(cookie: str) -> bool:
    """把 cookie 写进服务配置的 cloudflare.sphCookie。"""
    from easel import channels_service

    path = channels_service.config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    escaped = cookie.replace('"', '\\"')
    block = f'cloudflare:\n  sphCookie: "{escaped}"\n'
    if re.search(r"(?m)^cloudflare:", text):
        text = re.sub(r"(?ms)^cloudflare:\n(?:  .*\n?)*", block, text)
    else:
        text = text.rstrip("\n") + "\n" + block
    try:
        path.write_text(text, encoding="utf-8")
        return True
    except OSError:
        return False
