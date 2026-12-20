"""用登录态浏览器解析出真实媒体直链（抖音这类 yt-dlp 拿不到 token 的站点）。"""

from __future__ import annotations

import time
from pathlib import Path

from easel.browser_cookies import PLATFORM_PROFILES, PROFILE_ROOT

# 这些站点 yt-dlp 解析不了（需要 msToken/a_bogus 等），改由浏览器读 video.currentSrc
RESOLVE_PLATFORMS = {"douyin", "kuaishou", "weibo"}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _profile(platform: str) -> Path | None:
    name = PLATFORM_PROFILES.get(platform)
    if not name:
        return None
    directory = PROFILE_ROOT / name
    return directory if (directory / "Default").is_dir() else None


def resolve_media_url(url: str, platform: str, timeout: float = 25.0) -> str | None:
    """打开视频页，轮询 <video> 的真实地址；拿不到返回 None。"""
    if platform not in RESOLVE_PLATFORMS:
        return None
    profile = _profile(platform)
    if not profile:
        return None
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile), headless=True,
                viewport={"width": 1280, "height": 900})
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                deadline = time.time() + timeout
                while time.time() < deadline:
                    src = page.evaluate(
                        "() => { const v = document.querySelector('video');"
                        " return v ? (v.currentSrc || v.src || '') : ''; }")
                    if src and src.startswith("http"):
                        return src
                    page.wait_for_timeout(1000)
                return None
            finally:
                context.close()
    except Exception:  # noqa: BLE001 - 解析失败退回原路径
        return None


def resolve_media_with_title(url: str, platform: str, timeout: float = 25.0) -> dict | None:
    """返回 {url, title}；拿不到返回 None。"""
    if platform not in RESOLVE_PLATFORMS:
        return None
    profile = _profile(platform)
    if not profile:
        return None
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile), headless=True,
                viewport={"width": 1280, "height": 900})
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                deadline = time.time() + timeout
                while time.time() < deadline:
                    src = page.evaluate(
                        "() => { const v = document.querySelector('video');"
                        " return v ? (v.currentSrc || v.src || '') : ''; }")
                    if src and src.startswith("http"):
                        title = page.title() or ""
                        return {"url": src, "title": title}
                    page.wait_for_timeout(1000)
                return None
            finally:
                context.close()
    except Exception:  # noqa: BLE001
        return None
