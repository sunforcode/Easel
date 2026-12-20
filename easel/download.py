"""Download media from a URL into the content library (``outputs/``).

One shared implementation for three entry points: the Web API, the CLI
(``python -m easel.download``) and the ``skill-video-download`` SKILL.

Boundaries (consistent with ``easel/trends``): the URL is user supplied and the
transport is an external process. No shell, literal-URL checks only (DNS
rebinding is out of scope for a local single-user tool), bounded time, a byte
ceiling per download, and every write stays under ``outputs/``.

Every finished download becomes a library project with an ``.easel.json``
display header, so the content library renders it as a normal card.
"""

from __future__ import annotations

import json
import ipaddress
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from easel.timeouts import TIMEOUT_DOWNLOAD

# --- public contract -------------------------------------------------------

LIBRARY_PREFIX = "下载-"
MAX_TITLE = 60
MAX_BYTES = 2 * 1024 ** 3          # 2 GiB per download
MAX_URL = 2048
MEDIA_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv", ".ts", ".avi",
    ".mp3", ".m4a", ".wav", ".opus", ".aac", ".flac",
}
STATES = ("queued", "running", "success", "error")

# Sites with a yt-dlp extractor. Kept as a hint for the UI, not a whitelist:
# direct .mp4/.m3u8 links work everywhere.
KNOWN_SITES = (
    ("bilibili", "B站"), ("douyin", "抖音"), ("xiaohongshu", "小红书"),
    ("zhihu", "知乎"), ("weibo", "微博"), ("toutiao", "头条"), ("ixigua", "西瓜"),
    ("twitter", "X"), ("youtube", "YouTube"),
)

UNSUPPORTED_HINT = (
    "该链接需要登录态或私有接口（如微信视频号、快手），yt-dlp 无法直接解析。"
    "可在浏览器打开视频页，复制 .m3u8 / .mp4 直链后再粘贴。"
)


class DownloadError(Exception):
    """User-facing reason; never carries raw tool output or credentials."""


# 短链域名：跳到真实页面后才可能被 yt-dlp 识别
SHORT_LINK_HOSTS = ("xhslink.com", "xhslink.cn", "v.douyin.com", "b23.tv",
                    "v.kuaishou.com")
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _resolve_short_link(url: str) -> str:
    """展开短链，并把小红书 /discovery/item/ 规范成 yt-dlp 认识的 /explore/。

    xhslink.com 这类分享短链会 302 到登录页（redirectPath 里带真实笔记地址），
    yt-dlp 拿到登录页就报 Unsupported URL。这里自己跟一次跳转再把真实地址
    交给它。
    """
    normalized = url.replace("/discovery/item/", "/explore/")
    host = (urlsplit(url).hostname or "").lower()
    if not any(host == item or host.endswith("." + item) for item in SHORT_LINK_HOSTS):
        return normalized
    try:
        request = urllib.request.Request(url, headers={"user-agent": _UA})
        with urllib.request.urlopen(request, timeout=15) as response:
            final = response.geturl()
    except Exception:  # noqa: BLE001 - 展开失败就按原链接交给 yt-dlp
        return normalized
    query = urllib.parse.parse_qs(urlsplit(final).query)
    redirect = (query.get("redirectPath") or [""])[0]
    if redirect:
        final = urllib.parse.unquote(redirect)
    return final.replace("/discovery/item/", "/explore/")


def valid_url(value: object) -> str:
    """Validate and normalise a user-supplied URL, or raise DownloadError."""
    if not isinstance(value, str):
        raise DownloadError("链接必须是文本")
    url = value.strip()
    if not url:
        raise DownloadError("请粘贴视频链接")
    if len(url) > MAX_URL:
        raise DownloadError(f"链接过长（上限 {MAX_URL} 字符）")
    if any(ord(c) < 32 for c in url):
        raise DownloadError("链接包含控制字符")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise DownloadError("链接格式无法解析") from None
    if parts.scheme not in ("http", "https"):
        raise DownloadError("只接受 http/https 链接")
    if parts.username or parts.password:
        raise DownloadError("链接不能包含账号密码")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise DownloadError("链接缺少域名")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise DownloadError("不允许下载本机地址")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            raise DownloadError("不允许下载内网或本机地址")
    return _resolve_short_link(url)


_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def sanitize_title(value: str) -> str:
    """Filesystem-safe, length-capped title; keeps CJK instead of transliterating."""
    text = _UNSAFE.sub(" ", (value or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        return "未命名素材"
    return text[:MAX_TITLE].rstrip(" .") or "未命名素材"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def probe(path: Path) -> dict:
    """Best-effort ffprobe metadata; an empty dict when ffprobe is unavailable."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30)
        if proc.returncode:
            return {}
        data = json.loads(proc.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})

    def number(value):
        try:
            return round(float(value), 3)
        except (TypeError, ValueError):
            return None

    try:
        size = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {
        "duration": number(fmt.get("duration")),
        "width": video.get("width"),
        "height": video.get("height"),
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
        "bytes": size or path.stat().st_size,
    }


def ytdlp_command(url: str, target: Path, audio_only: bool,
                  *, direct: bool = False, title_hint: str = "") -> list[str]:
    """Build the yt-dlp argv. ``sys.executable -m yt_dlp`` avoids PATH surprises."""
    command = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-warnings", "--newline", "--no-mtime",
        "--retries", "3", "--socket-timeout", "20",
        "--max-filesize", str(MAX_BYTES),
    ]
    if direct:
        # 直链模式下 yt-dlp 会把整条 URL 当标题，含 ? | 等非法字符导致写文件失败；
        # 用页面标题做文件名，并跳过 info json。
        safe = sanitize_title(title_hint) or "video"
        command += ["-o", str(target / f"{safe}.%(ext)s")]
        command += ["--add-header", "Referer: https://www.douyin.com/"]
    else:
        command += ["--write-info-json",
                    "-o", str(target / "%(title).80B [%(id)s].%(ext)s")]
    # 需要登录态的站点（抖音/小红书/快手…）：用账号页的登录 cookie
    try:
        from easel.browser_cookies import cookies_for_url

        cookie_file = cookies_for_url(url)
        if cookie_file:
            command += ["--cookies", str(cookie_file)]
    except Exception:  # noqa: BLE001 - 没有登录态就按匿名下载
        pass
    if audio_only:
        command += ["-f", "ba/b", "-x", "--audio-format", "mp3"]
    else:
        command += ["-f", "bv*+ba/b", "--merge-output-format", "mp4"]
    command.append(url)
    return command


_PERCENT = re.compile(r"\[download\]\s+(\d{1,3}(?:\.\d+)?)%")


def _target_dir(outputs: Path, title: str, token: str) -> Path:
    """Fresh project directory under outputs/; never reuses an existing one."""
    base = f"{LIBRARY_PREFIX}{sanitize_title(title)}-{token}"
    candidate = outputs / base
    suffix = 2
    while candidate.exists():
        candidate = outputs / f"{base}-{suffix}"
        suffix += 1
    return candidate


def _media_files(directory: Path) -> list[Path]:
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() in MEDIA_EXTS
    )


def _read_info(directory: Path, stem: str) -> dict:
    info = directory / f"{stem}.info.json"
    if not info.is_file():
        found = sorted(directory.glob("*.info.json"))
        info = found[0] if found else None
    if info is None:
        return {}
    try:
        data = json.loads(info.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_display_header(directory: Path, *, title: str, platform: str,
                         audio_only: bool, files: list[Path],
                         source: str, info: dict, probed: dict) -> None:
    """Write ``.easel.json`` so the content library shows a normal project card."""
    primary = files[0].name if files else ""
    header = {
        "title": title,
        "platform": platform or "下载",
        "kind": "audio" if audio_only else "video",
        "status": "ready",
        "tags": ["下载素材"],
        "deliverables": [f.name for f in files],
        "cover": primary,
        "source": source,
        "downloadedAt": _now(),
    }
    for key, value in (("duration", probed.get("duration")),
                       ("width", probed.get("width")),
                       ("height", probed.get("height")),
                       ("bytes", probed.get("bytes")),
                       ("uploader", info.get("uploader"))):
        if value not in (None, "", 0):
            header[key] = value
    try:
        (directory / ".easel.json").write_text(
            json.dumps(header, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def download(url: str, outputs: Path, *, audio_only: bool = False,
             timeout: float | None = None, on_progress=None) -> dict:
    """Download one URL into ``outputs/`` and return a result dict.

    Raises DownloadError with a user-facing message on any failure. Partial
    output is removed so a failed download never leaves a half project behind.
    """
    url = valid_url(url)
    budget = TIMEOUT_DOWNLOAD if timeout is None else timeout
    outputs = Path(outputs)
    outputs.mkdir(parents=True, exist_ok=True)

    token = uuid.uuid4().hex[:6]
    # 先落到隐藏暂存区：下载途中内容库里不会出现半成品项目，失败即整体丢弃
    work = jobs_dir(outputs) / f"work-{token}"
    work.mkdir(parents=True, exist_ok=False)

    direct_url = ""
    title_hint = ""
    try:
        from easel.browser_cookies import platform_for_url
        from easel.browser_resolver import RESOLVE_PLATFORMS, resolve_media_with_title

        platform_id = platform_for_url(url)
        if platform_id in RESOLVE_PLATFORMS:
            resolved = resolve_media_with_title(url, platform_id)
            if resolved:
                direct_url = resolved["url"]
                title_hint = resolved.get("title") or ""
    except Exception:  # noqa: BLE001 - 解析失败继续走 yt-dlp 原生解析
        pass

    command = ytdlp_command(direct_url or url, work, audio_only,
                            direct=bool(direct_url), title_hint=title_hint)
    lines: list[str] = []
    try:
        proc = subprocess.Popen(
            command, cwd=str(outputs.parent), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    except OSError:
        _cleanup(work)
        raise DownloadError("无法启动 yt-dlp，请确认已安装依赖") from None

    percent = 0
    deadline = time.monotonic() + budget
    timed_out = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            lines.append(line)
            match = _PERCENT.search(line)
            if match:
                percent = int(float(match.group(1)))
                if on_progress:
                    on_progress(percent, line)
            elif on_progress and line.startswith("[download] Destination"):
                on_progress(percent, "正在接收文件…")
            if time.monotonic() > deadline:
                timed_out = True
                proc.kill()
                break
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
    finally:
        if proc.poll() is None:
            proc.kill()

    files = _media_files(work)
    if timed_out:
        _cleanup(work)
        raise DownloadError(f"下载超时（超过 {int(budget)} 秒），已清理未完成文件")
    if proc.returncode != 0 or not files:
        _cleanup(work)
        raise DownloadError(_explain(lines))

    info = _read_info(work, files[0].stem)
    title = sanitize_title(str(info.get("title") or files[0].stem))
    platform = str(info.get("extractor_key") or info.get("extractor") or "下载")
    probed = probe(files[0])
    if probed.get("bytes", 0) > MAX_BYTES:
        _cleanup(work)
        raise DownloadError("文件超过 2GB 上限，已清理")

    # 媒体文件已完整落地，才把暂存区提升为内容库里的正式项目（标题此时才可知）
    final = _target_dir(outputs, title, token)
    try:
        work.rename(final)
    except OSError:
        _cleanup(work)
        raise DownloadError("无法写入素材目录，请检查磁盘空间与权限") from None
    files = _media_files(final)
    write_display_header(final, title=title, platform=platform, audio_only=audio_only,
                         files=files, source=url, info=info, probed=probed)
    try:
        for leftover in final.glob("*.info.json"):
            leftover.unlink()
    except OSError:
        pass
    return {
        "directory": final.name,
        "path": str(final.relative_to(outputs.parent)),
        "title": title,
        "platform": platform,
        "files": [f.name for f in files],
        "bytes": probed.get("bytes"),
        "duration": probed.get("duration"),
        "width": probed.get("width"),
        "height": probed.get("height"),
        "source": url,
    }


def _cleanup(directory: Path) -> None:
    try:
        for entry in sorted(directory.rglob("*"), reverse=True):
            if entry.is_file():
                entry.unlink()
        for entry in sorted(directory.rglob("*"), reverse=True):
            if entry.is_dir():
                entry.rmdir()
        directory.rmdir()
    except OSError:
        pass


def _explain(lines: list[str]) -> str:
    """Map yt-dlp failures to a short user-facing reason (no raw output)."""
    text = "\n".join(lines[-40:]).lower()
    if "no module named yt_dlp" in text:
        return "未安装 yt-dlp，请运行 pip install -e . 重新安装依赖"
    if "unsupported url" in text:
        return "yt-dlp 不认识这个链接。" + UNSUPPORTED_HINT
    if "login" in text or "cookies" in text or "sign in" in text:
        return "该视频需要登录才能下载。" + UNSUPPORTED_HINT
    if "private" in text or "not available" in text:
        return "该视频不可访问（可能是私密、已删除或地区限制）"
    if "unsupported" in text or "no video formats" in text:
        return "没有找到可下载的视频流。" + UNSUPPORTED_HINT
    if "http error 403" in text:
        return "平台拒绝访问（403），通常需要登录态或更换网络"
    if "http error 404" in text:
        return "链接指向的内容不存在（404）"
    return "下载失败，请确认链接可访问，或换一条更短的直链重试"


# --- job bookkeeping shared by the Web API and the CLI ---------------------

def jobs_dir(outputs: Path) -> Path:
    return Path(outputs) / "_downloads"


def job_file(outputs: Path, job_id: str) -> Path:
    return jobs_dir(outputs) / f"{job_id}.json"


def write_job(outputs: Path, job_id: str, **fields) -> dict:
    payload = {"jobId": job_id, "updatedAt": _now(), **fields}
    path = job_file(outputs, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return payload


def read_job(outputs: Path, job_id: str) -> dict | None:
    path = job_file(outputs, job_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def run_job(outputs: Path, job_id: str, url: str, *, audio_only: bool = False) -> None:
    """Background worker: one download, with state written to the job file."""
    outputs = Path(outputs)
    write_job(outputs, job_id, state="running", url=url, progress=0, message="正在解析链接…")

    def progress(percent: int, text: str) -> None:
        write_job(outputs, job_id, state="running", url=url, progress=percent,
                  message=f"下载中 {percent}%")

    try:
        result = download(url, outputs, audio_only=audio_only, on_progress=progress)
    except DownloadError as error:
        write_job(outputs, job_id, state="error", url=url, progress=0, error=str(error))
        return
    except Exception:  # noqa: BLE001 — never leak internals or credentials to the UI
        write_job(outputs, job_id, state="error", url=url, progress=0,
                  error="下载过程异常，请重试或换链接")
        return
    write_job(outputs, job_id, state="success", url=url, progress=100,
              message="下载完成", **result)


def start_job(outputs: Path, url: str, *, audio_only: bool = False) -> str:
    """Validate, create the job record and start a daemon thread. Returns job id."""
    url = valid_url(url)
    job_id = uuid.uuid4().hex[:12]
    write_job(outputs, job_id, state="queued", url=url, progress=0, message="排队中…")
    threading.Thread(target=run_job, args=(outputs, job_id, url),
                     kwargs={"audio_only": audio_only}, daemon=True).start()
    return job_id


# --- CLI -------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m easel.download",
        description="把链接里的视频/音频下载到 outputs/ 素材库")
    parser.add_argument("url", help="视频页面链接，或 .mp4/.m3u8 直链")
    parser.add_argument("--audio", action="store_true", help="只提取音频（mp3）")
    parser.add_argument("--outputs", default=None, help="输出根目录（默认项目根/outputs）")
    args = parser.parse_args(argv)

    if args.outputs:
        outputs = Path(args.outputs)
    else:
        from easel.paths import OUTPUTS_DIR
        outputs = OUTPUTS_DIR
    try:
        result = download(args.url, outputs, audio_only=args.audio,
                          on_progress=lambda pct, _t: print(f"\r下载中 {pct}%", end="", flush=True))
    except DownloadError as error:
        print(f"\n✗ {error}", file=sys.stderr)
        return 1
    print()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n✓ 已保存到 {result['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
