'use strict';

/**
 * Easel 桌面外壳（P0）
 *
 * 职责边界：本文件只做「窗口 + 进程守护」，不实现任何业务逻辑。
 * 界面仍是现有的 React 产物，通过本地 HTTP 加载；Python 后端照原样运行。
 *
 * 启动顺序：
 *   单实例锁 → 定位运行时 → 选空闲端口 → 起后端 → 探活 → 加载窗口
 * 退出顺序：
 *   拦截 quit → 杀后端进程树（含子进程）→ 真正退出
 */

const electron = require('electron');
const { BrowserWindow, Menu, dialog, shell, ipcMain } = electron;
const app = electron.app;

// 某些开发环境（编辑器内置终端、CI 包装脚本）会设置 ELECTRON_RUN_AS_NODE=1，
// 此时 Electron 退化成纯 Node 运行，require('electron') 只返回二进制路径，
// app 为 undefined，报错信息极难理解。这里提前拦下并给出可执行的修复命令。
if (!app) {
  console.error('[easel] 当前进程不是 Electron 主进程（环境变量 ELECTRON_RUN_AS_NODE 被设置）。');
  console.error('[easel] 请清除该变量后重新启动，例如：');
  console.error('[easel]   env -u ELECTRON_RUN_AS_NODE npm start');
  process.exit(1);
}

const fs = require('node:fs');
const path = require('node:path');

// 显示名改成了「星星工作台」，但用户数据目录必须保持原来的 easel-desktop，
// 否则已下载的素材、账号画像都会找不到。
app.setPath('userData', path.join(app.getPath('appData'), 'easel-desktop'));

const platform = require('./lib/platform');
const runtime = require('./lib/runtime');
const procs = require('./lib/procs');

const APP_TITLE = '星星工作台';

let mainWindow = null;
let backendChild = null;
let backendPort = 0;
let isQuitting = false;

/** 项目根：开发态是 desktop/ 的上一级；打包态是 Resources/app。 */
function projectRoot() {
  if (app.isPackaged) return path.join(process.resourcesPath, 'app');
  return path.resolve(__dirname, '..');
}

function logDir() {
  const dir = path.join(app.getPath('userData'), 'logs');
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (ch) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
  ));
}

/** 启动中的等待页，避免用户对着空白窗口。 */
function loadingPage() {
  const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
  <style>
    :root { color-scheme: light dark; }
    body { margin:0; height:100vh; display:flex; flex-direction:column; align-items:center;
           justify-content:center; gap:14px; font:14px/1.6 -apple-system,"PingFang SC",sans-serif;
           background:#f7f7f9; color:#444; }
    .spinner { width:26px; height:26px; border:2.5px solid #ddd; border-top-color:#f05a3c;
               border-radius:50%; animation:spin .8s linear infinite; }
    @keyframes spin { to { transform:rotate(360deg); } }
    .sub { font-size:12.5px; color:#999; }
  </style></head><body>
    <div class="spinner"></div>
    <div>正在启动 星星工作台…</div>
    <div class="sub">首次启动需要几十秒</div>
  </body></html>`;
  return 'data:text/html;charset=utf-8,' + encodeURIComponent(html);
}

function errorPage(title, detail, logPath) {
  const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
  <style>
    :root { color-scheme: light dark; }
    body { margin:0; padding:40px; font:14px/1.7 -apple-system,"PingFang SC",sans-serif;
           background:#f7f7f9; color:#333; }
    h1 { font-size:16px; margin:0 0 10px; color:#c0392b; }
    pre { background:#fff; border:1px solid #e5e5e5; border-radius:8px; padding:12px;
          white-space:pre-wrap; word-break:break-all; font-size:12.5px; color:#555; }
    code { font-family:ui-monospace,Menlo,monospace; }
  </style></head><body>
    <h1>${escapeHtml(title)}</h1>
    <pre>${escapeHtml(detail)}</pre>
    <p>日志：<code>${escapeHtml(logPath || '—')}</code></p>
  </body></html>`;
  return 'data:text/html;charset=utf-8,' + encodeURIComponent(html);
}

/**
 * 应用内置浏览器窗口。
 *
 * 视频号下载界面由旁挂服务自己提供（http://127.0.0.1:2022），页面里只有一个
 * 「启动」按钮和一个 URL 入口。点「打开」时走这里开一个应用内窗口，而不是
 * 甩给系统浏览器——用户要的是「一个应用里用完」。
 */
function openInternalWindow({ url, title } = {}) {
  let parsed;
  try {
    parsed = new URL(String(url || ''));
  } catch {
    return null;
  }
  if (!['http:', 'https:'].includes(parsed.protocol)) return null;
  // http 只允许本机：这个入口是给本地旁挂服务用的，不放任意站点
  if (parsed.protocol === 'http:' && !['127.0.0.1', 'localhost'].includes(parsed.hostname)) return null;

  const win = new BrowserWindow({
    width: 1180,
    height: 860,
    minWidth: 900,
    minHeight: 600,
    title: title || 'Easel',
    backgroundColor: '#f7f7f9',
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      spellcheck: false,
    },
  });
  win.loadURL(parsed.toString());
  win.on('closed', () => { /* 由 Electron 回收 */ });
  return win;
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 940,
    minWidth: 1024,
    minHeight: 700,
    title: APP_TITLE,
    backgroundColor: '#f7f7f9',
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      spellcheck: false,
      // 关键：窗口不在前台时 Chromium 会把定时器压到 ~1 次/分钟，
      // 前端轮询下载进度就会看起来「卡住」。显式关掉节流。
      backgroundThrottling: false,
    },
  });

  mainWindow.once('ready-to-show', () => mainWindow.show());
  mainWindow.on('closed', () => { mainWindow = null; });

  // 站内链接留在窗口里，外链交给系统浏览器
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: 'deny' };
  });

  return mainWindow;
}

/**
 * 微信视频号的图形界面。
 *
 * 这里不自己实现下载：直接加载旁挂服务（wx_channels_download）自带的管理页
 * http://127.0.0.1:2022 —— 它的服务端把前端资源内嵌在二进制里，GET / 就是管理界面。
 * Easel 只负责：探测端口 → 开窗口 → 未启动时给出安装/启动引导。
 *
 * 不内嵌、不分发该服务：它的许可证是 Commons Clause，且首次运行需要 sudo 装根证书。
 */
function channelsGuidePage() {
  const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
  <style>
    :root { color-scheme: light dark; }
    body { margin:0; padding:44px; font:14px/1.75 -apple-system,"PingFang SC",sans-serif;
           background:#f7f7f9; color:#333; }
    h1 { font-size:17px; margin:0 0 6px; }
    p.lead { color:#666; margin:0 0 22px; }
    .card { background:#fff; border:1px solid #e6e6e6; border-radius:10px; padding:18px 20px; margin-bottom:14px; }
    h2 { font-size:13.5px; margin:0 0 8px; color:#444; }
    pre { margin:8px 0 0; padding:11px 12px; background:#f2f2f4; border-radius:7px;
          font:12.5px/1.65 ui-monospace,Menlo,monospace; white-space:pre-wrap; word-break:break-all; }
    .warn { color:#a35b00; background:#fff8e6; border-color:#f0e0b8; }
    a { color:#c0492b; }
    button { margin-top:10px; padding:7px 14px; font-size:13px; border-radius:7px;
             border:1px solid #ddd; background:#fff; cursor:pointer; }
    button:hover { background:#f5f5f7; }
  </style></head><body>
    <h1>微信视频号下载</h1>
    <p class="lead">本功能由独立的旁挂服务提供，Easel 只负责打开它的界面。</p>

    <div class="card">
      <h2>1. 没有安装？先下载</h2>
      <p style="margin:0"><a href="${platform.isMac ? 'https://github.com/ltaoo/wx_channels_download/releases' : 'https://github.com/ltaoo/wx_channels_download/releases'}" target="_blank" rel="noreferrer">github.com/ltaoo/wx_channels_download/releases</a></p>
      <p style="margin:6px 0 0;color:#666">选 ${platform.isMac ? 'darwin_arm64（Apple 芯片）或 darwin_x86_64（Intel）' : 'windows_x86_64'}。</p>
    </div>

    <div class="card warn">
      <h2>2. 首次运行需要管理员权限（Easel 不会代你执行）</h2>
      <p style="margin:0 0 4px">它要安装根证书并设置系统代理，这是该服务的必要步骤。</p>
      <pre>chmod +x ./wx_video_download
sudo ./wx_video_download</pre>
    </div>

    <div class="card">
      <h2>3. 启动后回到这里，点「重新检测」</h2>
      <p style="margin:0;color:#666">服务默认监听 127.0.0.1:2022（界面）、127.0.0.1:2023（代理）。</p>
      <button onclick="location.href='easel-retry://'">重新检测</button>
    </div>
  </body></html>`;
  return 'data:text/html;charset=utf-8,' + encodeURIComponent(html);
}

function buildMenu() {
  const isMac = platform.isMac;
  const template = [
    ...(isMac ? [{ role: 'appMenu' }] : []),
    {
      label: '视图',
      submenu: [
        { label: '重新加载', accelerator: 'CmdOrCtrl+R', click: () => mainWindow?.reload() },
        { role: 'toggleDevTools', label: '开发者工具' },
        { type: 'separator' },
        { role: 'resetZoom', label: '实际大小' },
        { role: 'zoomIn', label: '放大' },
        { role: 'zoomOut', label: '缩小' },
        { type: 'separator' },
        { role: 'togglefullscreen', label: '全屏' },
      ],
    },
    {
      label: '帮助',
      submenu: [
        {
          label: '打开日志目录',
          click: () => shell.openPath(logDir()),
        },
        {
          label: '关于 Easel',
          click: () => {
            dialog.showMessageBox({
              type: 'info',
              title: '关于 Easel',
              message: `Easel 桌面版 ${app.getVersion()}`,
              detail: [
                `平台：${platform.platformKey()}`,
                `后端端口：${backendPort || '未启动'}`,
                `日志：${logDir()}`,
              ].join('\n'),
            });
          },
        },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

/**
 * 首次运行把包内自带的画像模板复制到用户数据目录。
 * 打包后程序目录只读，所以 profiles 必须放在可写位置。
 */
function seedProfiles(fromDir, toDir) {
  try {
    fs.mkdirSync(toDir, { recursive: true });
    const existing = fs.readdirSync(toDir);
    if (existing.length > 0) return;
    if (!fs.existsSync(fromDir)) return;
    fs.cpSync(fromDir, toDir, { recursive: true });
    console.log('[easel] 已初始化画像目录:', toDir);
  } catch (error) {
    console.warn('[easel] 初始化画像目录失败:', error.message);
  }
}

async function bootstrap() {
  const root = projectRoot();
  const logs = logDir();
  const backendLog = path.join(logs, 'backend.log');
  const gatewayLog = path.join(logs, 'gateway.log');

  const win = createWindow();
  win.loadURL(loadingPage());

  const resolved = runtime.resolve(root);
  if (!resolved) {
    win.loadURL(errorPage(
      '没有找到可用的 Python 运行时',
      [
        '外壳尝试了以下位置，均不可执行：',
        ...platform.pythonCandidates(root).map((p) => `  ${p}`),
        '',
        '开发态需要先在项目根执行过 setup.sh（生成 .venv）。',
      ].join('\n'),
      backendLog,
    ));
    return;
  }

  console.log(`[easel] python=${resolved.python} (${resolved.source})`);
  console.log(`[easel] cwd=${resolved.cwd}`);

  const extraEnv = runtime.bundledEnv(root);
  if (app.isPackaged) {
    // App 包是只读的（签名也不允许写）：产物与画像必须落到应用数据目录
    const dataRoot = app.getPath('userData');
    extraEnv.EASEL_OUTPUTS_DIR = path.join(dataRoot, 'outputs');
    extraEnv.EASEL_PROFILES_DIR = path.join(dataRoot, 'profiles');
    seedProfiles(path.join(root, 'profiles'), extraEnv.EASEL_PROFILES_DIR);
  }
  if (Object.keys(extraEnv).length) {
    console.log('[easel] 使用包内运行时', JSON.stringify(extraEnv).slice(0, 200));
  }

  backendPort = await procs.freePort();
  console.log(`[easel] 分配端口 ${backendPort}`);

  backendChild = procs.startBackend({
    python: resolved.python,
    cwd: resolved.cwd,
    port: backendPort,
    logFile: backendLog,
    extraEnv,
  });

  backendChild.on('exit', (code) => {
    if (isQuitting) return;
    console.error(`[easel] 后端意外退出 code=${code}`);
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.loadURL(errorPage(
        'Easel 后端已退出',
        [
          `退出码：${code}`,
          '',
          '常见原因：',
          '  · 端口被其他进程占用',
          '  · Python 依赖缺失（在项目根重跑 setup.sh）',
          '  · 配置文件损坏',
          '',
          '完整日志见下方路径。',
        ].join('\n'),
        backendLog,
      ));
    }
  });

  const healthy = await procs.waitForHealth(backendPort, { timeoutMs: 90000, child: backendChild });
  if (!healthy) {
    if (backendChild && backendChild.exitCode === null) {
      await procs.stopBackend(backendChild);
    }
    backendChild = null;
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.loadURL(errorPage(
        'Easel 启动超时',
        [
          '后端在 90 秒内没有响应 /api/status。',
          '',
          '可以尝试：',
          '  · 打开日志查看卡在哪一步',
          '  · 在项目根手动运行：python -m easel web',
        ].join('\n'),
        backendLog,
      ));
    }
    return;
  }

  console.log('[easel] 后端就绪，加载界面');

  // gateway 失败不阻塞主流程：界面会显示「网关离线」，非对话功能照常可用
  procs.ensureGateway({
    python: resolved.python,
    cwd: resolved.cwd,
    logFile: gatewayLog,
    extraEnv,
  }).then((ok) => console.log(`[easel] gateway ${ok ? '已就绪' : '未启动（不影响界面）'}`));

  if (mainWindow && !mainWindow.isDestroyed()) {
    await mainWindow.loadURL(`http://127.0.0.1:${backendPort}/`);
  }
}

// ---------------------------------------------------------------- 生命周期

if (!app.requestSingleInstanceLock()) {
  // 已有实例在跑：把已有窗口叫到前台，本进程直接退出
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.whenReady().then(() => {
    ipcMain.on('easel:open-internal-url', (_event, payload) => {
      try {
        openInternalWindow(payload || {});
      } catch (error) {
        console.error('[easel] 打开内置窗口失败', error);
      }
    });
    buildMenu();
    bootstrap().catch((error) => {
      console.error('[easel] 启动异常', error);
      dialog.showErrorBox('Easel 启动失败', String(error && error.message ? error.message : error));
      app.quit();
    });

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) {
        bootstrap().catch(() => {});
      }
    });
  });

  // 关闭窗口即退出：否则后端会变成孤儿进程，下次启动占端口
  app.on('window-all-closed', () => {
    app.quit();
  });

  // 退出前先把后端收干净，再真正退出
  app.on('before-quit', async (event) => {
    if (isQuitting) return;
    isQuitting = true;
    event.preventDefault();
    try {
      // 先请后端停掉视频号服务：它会接管系统代理，不停会把整机网络挂掉。
      // 后端自己在 lifespan 关机钩子里也会做一次，这里是双保险。
      if (backendPort) {
        try {
          await fetch(`http://127.0.0.1:${backendPort}/api/channels/stop`, { method: 'POST' });
        } catch { /* 后端可能已经不可达，交给它的关机钩子 */ }
      }
      if (backendChild) await procs.stopBackend(backendChild);
    } finally {
      backendChild = null;
      app.quit();
    }
  });
}
