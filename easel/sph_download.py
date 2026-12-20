"""视频号分享链接下载（不依赖微信客户端）。

链路（逆向自 wx_channels_download 的 share 通道）：
  1. POST https://yuanbao.tencent.com/api/weixin/get_parse_result
     body {"type":"video_channel_url","url":<分享链接>,"scene":1}
     带 Yuanbao 登录 cookie，返回 playable_url（含 token / eid）；
  2. POST https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info
     body {"baseReq":{"generalToken":<token>},"exportId":<eid>}
     返回 feedInfo.videoUrl（明文 mp4 直链）；
  3. 下载直链到 outputs/下载素材。

不需要微信客户端、不需要解密：finder 的 stodownload 直链给的就是明文 mp4。
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from pathlib import Path

import httpx

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36")

YUANBAO_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "content-type": "application/json",
    "origin": "https://yuanbao.tencent.com",
    "referer": "https://yuanbao.tencent.com/chat/naQivTmsDa/cf4d0079-ed1b-4c55-a3f3-2ca1379727d1",
    "user-agent": UA,
    "x-agentid": "naQivTmsDa/cf4d0079-ed1b-4c55-a3f3-2ca1379727d1",
    "x-commit-tag": "72282a0d",
    "x-device-id": "1921b001708100d7fa31002b9646bd0cc15a3e2e1f",
    "x-hy92": "e963067ffa31002b9646bd0c03000008b1951a",
    "x-hy93": "1921b001708100d7fa31002b9646bd0cc15a3e2e1f",
    "x-id": "b9575f6b0a8c4a55a08096904a5ef20a",
    "x-instance-id": "5",
    "x-language": "zh-CN",
    "x-platform": "mac",
    "x-requested-with": "XMLHttpRequest",
    "x-source": "web",
    "x-webversion": "2.69.0",
}

SHARE_PATTERN = re.compile(r"^https://weixin\.qq\.com/sph/[A-Za-z0-9_-]+/?")


DEBUG_LOG = Path.home() / ".easel" / "wx_channels" / "sph-debug.log"


def _trace(step: str, started: float, extra: str = "") -> None:
    """把每一步耗时写进调试日志，方便定位「解析不动」卡在哪。"""
    try:
        DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DEBUG_LOG.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} {step} {int((time.monotonic()-started)*1000)}ms {extra}\n")
    except OSError:
        pass


class SphError(Exception):
    """用户可读的失败原因。"""


def is_share_url(url: str) -> bool:
    return bool(SHARE_PATTERN.match((url or "").strip()))


def _rid() -> str:
    return f"{int(time.time()):x}-{os.urandom(4).hex()}"


def safe_filename(title: str, fallback: str) -> str:
    text = (title or "").strip().splitlines()[0] if (title or "").strip() else ""
    text = re.sub(r'[\\/:*?"<>|\r\n]+', "_", text)
    text = re.sub(r"\s+", " ", text).strip(" ._")
    if not text:
        text = fallback or "视频号视频"
    return text[:80]


def resolve(share_url: str, cookie: str) -> dict:
    """分享链接 → {title, video_url, cover_url}。"""
    if not is_share_url(share_url):
        raise SphError("这不是视频号分享链接（应形如 https://weixin.qq.com/sph/xxxx）")
    if not (cookie or "").strip():
        raise SphError("还没有登录腾讯元宝：解析分享链接需要它，需要时告诉我开一次登录窗口")

    step = time.monotonic()
    _trace("yuanbao.start", step, share_url)
    with httpx.Client(timeout=httpx.Timeout(connect=10.0, read=20.0, write=20.0, pool=10.0),
                       follow_redirects=True) as client:
        resp = client.post(
            "https://yuanbao.tencent.com/api/weixin/get_parse_result",
            headers={**YUANBAO_HEADERS, "cookie": cookie},
            json={"type": "video_channel_url", "url": share_url, "scene": 1},
        )
        if resp.status_code == 401:
            raise SphError("元宝登录已失效，请重新登录")
        if resp.status_code != 200:
            raise SphError(f"解析失败（HTTP {resp.status_code}）")
        _trace("yuanbao.parse", step, f"status={resp.status_code}")
        payload = resp.json()
        data = payload.get("data") or {}
        playable = data.get("playable_url") or ""
        if not playable:
            raise SphError(payload.get("msg") or "拿不到播放地址")

        parsed = urllib.parse.urlparse(playable)
        query = urllib.parse.parse_qs(parsed.query)
        token = (query.get("token") or [""])[0]
        eid = (query.get("eid") or [""])[0]
        if not token or not eid:
            raise SphError("播放地址缺少 token / eid")

        referer = ("https://channels.weixin.qq.com/finder-preview/pages/feed"
                   f"?entry_card_type=48&comment_scene=39&appid=0"
                   f"&token={urllib.parse.quote(token)}&entry_scene=0"
                   f"&eid={urllib.parse.quote(eid)}")
        api = ("https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info"
               f"?_rid={_rid()}&_pageUrl="
               + urllib.parse.quote("https://channels.weixin.qq.com/finder-preview/pages/feed", safe=""))
        step = time.monotonic()
        _trace("finder.start", step, eid)
        feed_resp = client.post(api, headers={
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "origin": "https://channels.weixin.qq.com",
            "referer": referer,
            "user-agent": UA,
        }, json={"baseReq": {"generalToken": token}, "exportId": eid})

        _trace("finder.feed_info", step, f"status={feed_resp.status_code}")
        if feed_resp.status_code not in (200, 201):
            raise SphError(f"获取视频信息失败（HTTP {feed_resp.status_code}）")
        feed_payload = feed_resp.json()
        feed = (feed_payload.get("data") or {}).get("feedInfo") or {}
        err = ((feed_payload.get("data") or {}).get("errMsg") or {})
        if not feed.get("videoUrl"):
            raise SphError(err.get("title") or "这个视频暂时拿不到播放地址")

        return {
            "title": feed.get("description") or data.get("desc") or "",
            "video_url": feed["videoUrl"],
            "cover_url": feed.get("coverUrl") or data.get("cover_url") or "",
        }


def download(video_url: str, dest_dir: Path, filename: str, on_progress=None) -> Path:
    """下载明文 mp4 到 dest_dir，支持断点续传与卡顿重试。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"{filename}.mp4"
    if target.exists() and target.stat().st_size > 0:
        index = 2
        while target.exists():
            target = dest_dir / f"{filename}_{index}.mp4"
            index += 1
    part = target.with_suffix(".mp4.part")

    timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)
    headers = {"user-agent": UA, "referer": "https://channels.weixin.qq.com/",
               "accept": "*/*"}

    total = 0
    attempts = 0
    deadline = time.monotonic() + 30 * 60
    while attempts < 8 and time.monotonic() < deadline:
        attempts += 1
        have = part.stat().st_size if part.exists() else 0
        req_headers = dict(headers)
        if have:
            req_headers["range"] = f"bytes={have}-"
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                with client.stream("GET", video_url, headers=req_headers) as resp:
                    if resp.status_code not in (200, 206):
                        raise SphError(f"下载失败（HTTP {resp.status_code}）")
                    if resp.status_code == 200:
                        have = 0  # 服务器不支持续传，从头来
                    length = int(resp.headers.get("content-length") or 0)
                    if length:
                        total = have + length if resp.status_code == 206 else length
                    with part.open("ab" if have else "wb") as handle:
                        last_data = time.monotonic()
                        for chunk in resp.iter_bytes(256 * 1024):
                            handle.write(chunk)
                            have += len(chunk)
                            last_data = time.monotonic()
                            if on_progress and total:
                                on_progress(min(99, int(have * 100 / total)))
                            if time.monotonic() - last_data > 20:
                                raise SphError("stalled")
            if total == 0 or have >= total:
                break
            raise SphError("incomplete")
        except SphError as error:
            # 一次都没拿到数据：多半是视频地址过期了，直接给可操作的提示，
            # 不要反复重试让界面一直停在 0%。
            if have == 0 and attempts >= 2:
                raise SphError("拿不到视频数据（链接可能已过期），请重新复制分享链接再试") from None
            # 断流/不完整都换新连接从断点续传：CDN 常按单连接掐流，
            # 重连后往往能接着下完。
            if str(error) in ("stalled", "incomplete") and attempts < 8:
                time.sleep(2)
                continue
            if str(error) == "stalled":
                raise SphError("下载反复被服务器中断，请稍后再试") from None
            raise
        except Exception:
            if attempts < 8 and time.monotonic() < deadline:
                time.sleep(1.5)
                continue
            raise

    if not part.exists() or part.stat().st_size == 0:
        raise SphError("下载失败：没有拿到数据")
    part.replace(target)
    if on_progress:
        on_progress(100)
    return target
