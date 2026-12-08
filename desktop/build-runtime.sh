#!/usr/bin/env bash
# 自给自足的运行时组装：一切依赖都自己下载，不假设任何预装环境。
#
# 前置条件只有三样，都是 macOS 自带或极常见：
#   - bash、curl、tar、unzip
#   - 一次联网
#
# 刻意不依赖：
#   ✗ 项目 .venv（不需要先跑 setup.sh）
#   ✗ 系统 Python / Homebrew Python
#   ✗ 全局 npm / 全局 openclaw
#   ✗ 用户的 ~/Library/Caches/ms-playwright
#
# 产物：desktop/staging/app/
#   ├── <Easel 源码>
#   ├── runtime/<platform>/
#   │   ├── python/       CPython（python-build-standalone）
#   │   ├── node/         Node + openclaw + openclaw 启动器
#   │   └── browsers/     Playwright Chromium
#   └── vendor/wx_channels/wx_video_download   视频号旁挂服务
#
# 下载物缓存在 desktop/.cache/，重跑不再重复下载。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DESKTOP="$ROOT/desktop"
CACHE="$DESKTOP/.cache"
STAGE="$DESKTOP/staging"
APP="$STAGE/app"

# ---- 版本锁定（改这里升级）--------------------------------------------------
PY_SERIES="3.12"
PBS_TAG="20261201"
PBS_VER="3.12.16"
NODE_VER="22.14.0"
WX_VERSION="v261123"
WX_ASSET="wx_video_download_${WX_VERSION}_darwin_arm64.zip"

# ---- 平台判定 ---------------------------------------------------------------
case "$(uname -m)" in
  arm64)  ARCH_TRIPLE="aarch64-apple-darwin"; NODE_ARCH="darwin-arm64";  KEY="darwin-arm64"; WX_ARCH="darwin_arm64" ;;
  x86_64) ARCH_TRIPLE="x86_64-apple-darwin";  NODE_ARCH="darwin-x64";    KEY="darwin-x64";   WX_ARCH="darwin_x86_64" ;;
  *) echo "✗ 不支持的架构：$(uname -m)" >&2; exit 1 ;;
esac
WX_ASSET="wx_video_download_${WX_VERSION}_${WX_ARCH}.zip"

RT="$APP/runtime/$KEY"
say() { printf '\n\033[1;36m▶ %s\033[0m\n' "$1"; }
ok()  { printf '  \033[32m✓\033[0m %s\n' "$1"; }
warn(){ printf '  \033[33m!\033[0m %s\n' "$1"; }

mkdir -p "$CACHE"

# 通用下载：带缓存与断点续传
fetch() {
  local url="$1" out="$2"
  if [ -s "$out" ]; then ok "使用缓存 $(basename "$out")"; return; fi
  echo "    下载 $(basename "$out")"
  curl -fSL --retry 3 --retry-delay 2 --connect-timeout 20 --max-time 900 \
       -o "$out.part" "$url" || { rm -f "$out.part"; echo "✗ 下载失败：$url" >&2; return 1; }
  mv "$out.part" "$out"
  ok "$(basename "$out")"
}

# ============================================================================
say "0/7 准备"
echo "  平台: $KEY    Python: $PY_SERIES ($PBS_VER)    Node: $NODE_VER    视频号服务: $WX_VERSION"
rm -rf "$STAGE"; mkdir -p "$APP" "$RT"

# ============================================================================
say "1/7 复制 Easel 源码"
rsync -a \
  --exclude='/.venv/' --exclude='/.git/' --exclude='node_modules/' --exclude='/assets/' \
  --exclude='/web/static/showcase/' --exclude='/outputs/' --exclude='.pytest_cache/' \
  --exclude='__pycache__/' --exclude='*.pyc' --exclude='easel.egg-info/' --exclude='/desktop/' \
  --exclude='.DS_Store' \
  "$ROOT/" "$APP/"
ok "源码 $(du -sh "$APP" | cut -f1)"

# ============================================================================
say "2/7 下载 Python 运行时（python-build-standalone）"
PBS_ASSET="cpython-${PBS_VER}+${PBS_TAG}-${ARCH_TRIPLE}-install_only_stripped.tar.gz"
fetch "https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/${PBS_ASSET}" \
      "$CACHE/$PBS_ASSET"
tar -xzf "$CACHE/$PBS_ASSET" -C "$RT"
# 解压得到 python/ 目录
[ -d "$RT/python" ] || { echo "✗ Python 解压后目录异常" >&2; exit 1; }
PY="$RT/python/bin/python3"
"$PY" -c "import sys; print('    ', sys.version.split()[0], '| prefix:', sys.prefix)"
ok "Python 就绪 $(du -sh "$RT/python" | cut -f1)"

# ============================================================================
say "3/7 安装 Python 依赖（装进包内解释器）"
# 用包内 pip，不碰系统/项目环境；--no-warn-script-location 避免往系统 bin 写脚本
"$PY" -m pip install --quiet --upgrade pip 2>&1 | tail -1 || true
"$PY" -m pip install --quiet --no-warn-script-location --prefer-binary "$APP" 2>&1 | tail -5
ok "依赖安装完成 $(du -sh "$RT/python" | cut -f1)"

# ============================================================================
say "4/7 下载 Node 并安装 openclaw"
NODE_TAR="node-v${NODE_VER}-${NODE_ARCH}.tar.gz"
fetch "https://nodejs.org/dist/v${NODE_VER}/${NODE_TAR}" "$CACHE/$NODE_TAR"
mkdir -p "$RT/node"
tar -xzf "$CACHE/$NODE_TAR" -C "$RT/node" --strip-components=1
NODE="$RT/node/bin/node"
"$NODE" --version | sed 's/^/     node /'

echo "    安装 openclaw（包内 node_modules）"
mkdir -p "$RT/node/lib/app"
( cd "$RT/node/lib/app" \
  && cat > package.json <<'JSON'
{"name":"easel-runtime","private":true,"dependencies":{}}
JSON
  PATH="$RT/node/bin:$PATH" "$RT/node/bin/npm" install --no-audit --no-fund --loglevel=error openclaw 2>&1 | tail -3 )
OC_PKG="$RT/node/lib/app/node_modules/openclaw"
[ -d "$OC_PKG" ] || { echo "✗ openclaw 安装失败" >&2; exit 1; }

cat > "$RT/node/bin/openclaw" <<'SHIM'
#!/bin/sh
# 包内 openclaw 启动器：固定使用同目录 node，不受用户 PATH 影响
DIR=$(cd "$(dirname "$0")" && pwd)
exec "$DIR/node" "$DIR/../lib/app/node_modules/openclaw/openclaw.mjs" "$@"
SHIM
chmod +x "$RT/node/bin/openclaw"
"$RT/node/bin/openclaw" --version 2>&1 | head -1 | sed 's/^/     openclaw /' || warn 'openclaw 自检未通过'
ok "Node + openclaw $(du -sh "$RT/node" | cut -f1)"

# ============================================================================
say "5/7 下载 Chromium（装进包内，不碰用户缓存）"
mkdir -p "$RT/browsers"
PLAYWRIGHT_BROWSERS_PATH="$RT/browsers" "$PY" -m playwright install chromium 2>&1 | tail -4
ok "Chromium $(du -sh "$RT/browsers" | cut -f1)"

# ============================================================================
say "6/7 下载视频号旁挂服务（含 SHA256 校验）"
WX_DIR="$APP/vendor/wx_channels"
mkdir -p "$WX_DIR"
WX_BASE="https://github.com/ltaoo/wx_channels_download/releases/download/${WX_VERSION}"
fetch "$WX_BASE/$WX_ASSET" "$CACHE/$WX_ASSET"
fetch "$WX_BASE/wx_video_download_${WX_VERSION}_checksums.txt" "$CACHE/wx_checksums.txt"

EXPECT="$(grep -F "$WX_ASSET" "$CACHE/wx_checksums.txt" | awk '{print $1}')"
ACTUAL="$(shasum -a 256 "$CACHE/$WX_ASSET" | awk '{print $1}')"
if [ -z "$EXPECT" ]; then
  warn "校验文件里没有 $WX_ASSET，跳过校验"
elif [ "$EXPECT" != "$ACTUAL" ]; then
  echo "✗ SHA256 不匹配！" >&2
  echo "  期望: $EXPECT" >&2
  echo "  实际: $ACTUAL" >&2
  exit 1
else
  ok "SHA256 校验通过"
fi

unzip -o -q "$CACHE/$WX_ASSET" -d "$WX_DIR"
[ -f "$WX_DIR/wx_video_download" ] || { echo "✗ 解压后没有 wx_video_download" >&2; exit 1; }
chmod +x "$WX_DIR/wx_video_download"
# 附带默认配置样本，首次运行时复制到用户目录
[ -f "$WX_DIR/config.yaml" ] && ok "含默认 config.yaml"
ok "视频号服务 $(du -sh "$WX_DIR" | cut -f1)"

# ============================================================================
say "7/7 自检"
"$PY" - <<'PY'
import sys
print("   python:", sys.version.split()[0])
import fastapi, uvicorn, yt_dlp, playwright, requests, PIL  # noqa: F401
print("   依赖导入: ok")
print("   yt-dlp:", yt_dlp.version.__version__)
PY
( cd "$APP" && "$PY" -c "
import easel
assert '/staging/app/' in easel.__file__, f'easel 未指向包内目录：{easel.__file__}'
print('   easel 来源: 包内 ✓')
" )
PLAYWRIGHT_BROWSERS_PATH="$RT/browsers" "$PY" -c "
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch()
    print('   Chromium 可启动:', b.version)
    b.close()
"
"$RT/node/bin/openclaw" --version >/dev/null 2>&1 && echo "   openclaw 可执行: ✓" || warn "openclaw 自检未通过"
[ -x "$WX_DIR/wx_video_download" ] && echo "   视频号服务可执行: ✓"

echo
echo "✓ 运行时组装完成（全部依赖均为本次下载，未使用任何预装环境）"
du -sh "$RT/python" "$RT/node" "$RT/browsers" "$WX_DIR" 2>/dev/null | sed 's/^/   /'
echo "   合计: $(du -sh "$APP" | cut -f1)"
