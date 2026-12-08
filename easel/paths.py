"""可重定位的用户数据目录（``outputs/``、``profiles/``）。

开发态这两个目录就在项目根，行为和以前完全一致。
打包成 ``.app`` / ``.exe`` 之后，程序目录是只读的（签名也不允许写），
所以桌面外壳会用环境变量把它们指向应用数据目录：

    EASEL_OUTPUTS_DIR   产物、会话台账、热点缓存
    EASEL_PROFILES_DIR  账号画像

只在未设置环境变量时回退到项目根，避免影响 CLI 与测试。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _resolve(env_key: str, default_name: str) -> Path:
    configured = os.environ.get(env_key, "").strip()
    if configured:
        path = Path(configured).expanduser()
    else:
        path = PROJECT_ROOT / default_name
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        # 只读位置（例如误把包内目录当数据目录）时不要在这里炸，
        # 由调用方在实际写入时报出可读错误。
        pass
    return path


OUTPUTS_DIR = _resolve("EASEL_OUTPUTS_DIR", "outputs")
PROFILES_DIR = _resolve("EASEL_PROFILES_DIR", "profiles")
