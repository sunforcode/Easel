"""素材下载模块的契约测试：URL 校验、标题清洗、目录命名、任务状态机。

不触网：真实下载由 yt-dlp 完成，这里只测本地可判定的边界与状态流转。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from easel import download as dl


@pytest.mark.parametrize("url,ok", [
    ("https://www.bilibili.com/video/BV1xx411c7mD", True),
    ("http://example.com/clip.m3u8", True),
    ("https://x.com/u/status/1234?s=20", True),
    ("ftp://example.com/a.mp4", False),
    ("file:///etc/passwd", False),
    ("javascript:alert(1)", False),
    ("http://localhost:7860/api/status", False),
    ("http://127.0.0.1/clip.mp4", False),
    ("http://192.168.0.9/a.mp4", False),
    ("http://169.254.169.254/latest/meta-data", False),
    ("https://user:pw@example.com/a.mp4", False),
    ("", False),
    ("not a url", False),
])
def test_valid_url(url, ok):
    if ok:
        assert dl.valid_url(url) == url
    else:
        with pytest.raises(dl.DownloadError):
            dl.valid_url(url)


def test_valid_url_rejects_oversize_and_control_chars():
    with pytest.raises(dl.DownloadError):
        dl.valid_url("https://example.com/" + "a" * 2100)
    with pytest.raises(dl.DownloadError):
        dl.valid_url("https://example.com/a\x00b")


@pytest.mark.parametrize("raw,expected", [
    ('a/b:c*d?"e"|f', "a b c d e f"),
    ("  多个   空格  ", "多个 空格"),
    (".隐藏", "隐藏"),
    ("", "未命名素材"),
    ("   ", "未命名素材"),
])
def test_sanitize_title(raw, expected):
    assert dl.sanitize_title(raw) == expected


def test_sanitize_title_caps_length():
    assert len(dl.sanitize_title("超" * 200)) == dl.MAX_TITLE


def test_target_dir_avoids_collision(tmp_path):
    first = dl._target_dir(tmp_path, "标题", "abc123")
    first.mkdir()
    second = dl._target_dir(tmp_path, "标题", "abc123")
    assert first.name == "下载-标题-abc123"
    assert second.name != first.name
    assert second.name.startswith("下载-标题-abc123")


def test_explain_maps_known_failures():
    assert "不认识这个链接" in dl._explain(["ERROR: Unsupported URL: https://channels.weixin.qq.com/x"])
    assert "需要登录" in dl._explain(["ERROR: Sign in to confirm your age"])
    assert "未安装 yt-dlp" in dl._explain(["No module named yt_dlp"])
    assert "403" in dl._explain(["ERROR: unable to download: HTTP Error 403"])
    # 未知错误不泄露原始输出
    assert "ERROR" not in dl._explain(["ERROR: something odd happened"])


def test_job_success_writes_result(tmp_path, monkeypatch):
    outputs = tmp_path / "outputs"
    outputs.mkdir()

    def fake_download(url, out, *, audio_only=False, timeout=None, on_progress=None):
        if on_progress:
            on_progress(50, "下载中 50%")
        return {"directory": "下载-示例-abc123", "path": "outputs/下载-示例-abc123",
                "title": "示例", "platform": "BiliBili", "files": ["示例.mp4"]}

    monkeypatch.setattr(dl, "download", fake_download)
    job_id = dl.start_job(outputs, "https://www.bilibili.com/video/BV1")
    assert len(job_id) == 12

    # 后台线程是 daemon：轮询等它落终态
    import time
    for _ in range(100):
        job = dl.read_job(outputs, job_id)
        if job and job.get("state") in ("success", "error"):
            break
        time.sleep(0.05)

    job = dl.read_job(outputs, job_id)
    assert job["state"] == "success"
    assert job["path"] == "outputs/下载-示例-abc123"
    assert job["progress"] == 100


def test_job_error_keeps_message(tmp_path, monkeypatch):
    outputs = tmp_path / "outputs"
    outputs.mkdir()

    def boom(url, out, **kwargs):
        raise dl.DownloadError("该视频需要登录才能下载")

    monkeypatch.setattr(dl, "download", boom)
    job_id = dl.start_job(outputs, "https://example.com/a.mp4")

    import time
    for _ in range(100):
        job = dl.read_job(outputs, job_id)
        if job and job.get("state") in ("success", "error"):
            break
        time.sleep(0.05)

    job = dl.read_job(outputs, job_id)
    assert job["state"] == "error"
    assert "需要登录" in job["error"]


def test_job_rejects_bad_url_before_spawning(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    with pytest.raises(dl.DownloadError):
        dl.start_job(outputs, "ftp://example.com/a.mp4")
    # 不应留下任何任务文件
    assert not list((outputs / "_downloads").glob("*.json")) if (outputs / "_downloads").is_dir() else True


def test_read_job_missing_returns_none(tmp_path):
    assert dl.read_job(tmp_path, "deadbeef0000") is None


def test_write_display_header_shape(tmp_path):
    directory = tmp_path / "下载-示例-abc123"
    directory.mkdir()
    video = directory / "示例.mp4"
    video.write_bytes(b"x")
    dl.write_display_header(directory, title="示例", platform="BiliBili", audio_only=False,
                            files=[video], source="https://example.com/v",
                            info={"uploader": "某UP"}, probed={"duration": 12.5, "width": 1920, "height": 1080, "bytes": 1})
    header = json.loads((directory / ".easel.json").read_text(encoding="utf-8"))
    assert header["title"] == "示例"
    assert header["platform"] == "BiliBili"
    assert header["kind"] == "video"
    assert header["cover"] == "示例.mp4"
    assert header["deliverables"] == ["示例.mp4"]
    assert header["source"] == "https://example.com/v"
    assert header["duration"] == 12.5


def test_media_files_filters_non_media(tmp_path):
    for name in ("a.mp4", "b.info.json", "c.part", "d.mp3", "e.jpg"):
        (tmp_path / name).write_bytes(b"")
    names = [p.name for p in dl._media_files(tmp_path)]
    assert names == ["a.mp4", "d.mp3"]
