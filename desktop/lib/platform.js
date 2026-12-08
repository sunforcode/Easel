'use strict';

/**
 * 平台差异的唯一收敛点。
 *
 * 外壳代码里不允许散落 `if (process.platform === ...)`；新增平台适配只改这里。
 * 现有 Python 侧已经处理过 Windows（taskkill 杀进程树、os.name != 'nt' 分支、
 * PYTHONUTF8），这里照同样的约定来，保证 macOS 与 Windows 行为一致。
 */

const path = require('node:path');
const { spawnSync } = require('node:child_process');

const isWin = process.platform === 'win32';
const isMac = process.platform === 'darwin';

/** 例如 darwin-arm64 / win32-x64，用于定位内置运行时目录。 */
function platformKey() {
  return `${process.platform}-${process.arch}`;
}

/** Windows 上可执行文件必须带 .exe 后缀。 */
function exeName(base) {
  return isWin ? `${base}.exe` : base;
}

/**
 * 按优先级列出 Python 解释器候选路径。
 * 1) 打包后的内置运行时（P1 起生效）
 * 2) 开发态的项目 .venv
 */
function pythonCandidates(root) {
  const key = platformKey();
  return [
    path.join(root, 'runtime', key, 'python', 'bin', exeName('python3')),
    path.join(root, 'runtime', key, 'python', exeName('python3')),
    path.join(root, 'runtime', key, 'python', exeName('python')),
    path.join(root, '.venv', 'bin', exeName('python3')),
    path.join(root, '.venv', 'bin', exeName('python')),
    path.join(root, '.venv', 'Scripts', exeName('python')),
  ];
}

/**
 * 子进程环境变量。
 *
 * Windows 控制台默认 GBK，不强制 UTF-8 会让中文日志与技能输出变成乱码；
 * macOS/Linux 强制也无害，两边用同一套。
 */
function childEnv(extra = {}) {
  const env = { ...process.env, ...extra };
  env.PYTHONUTF8 = '1';
  env.PYTHONIOENCODING = 'utf-8';
  if (isWin) env.PYTHONLEGACYWINDOWSSTDIO = '0';
  return env;
}

/**
 * spawn 选项。
 * POSIX 下开 detached 让子进程自成进程组，退出时可以整组杀掉；
 * Windows 没有进程组语义，靠 taskkill /T 处理，不用 detached。
 */
function spawnOptions(extra = {}) {
  return { detached: !isWin, windowsHide: true, ...extra };
}

/**
 * 杀掉子进程及其整棵进程树。
 *
 * 只杀父进程是不够的：uvicorn 会再拉起子进程，残留下来会占住端口，
 * 下次启动直接失败。Windows 用 taskkill /T，POSIX 用负 PID 杀进程组。
 */
function killTree(child, { force = false } = {}) {
  if (!child || !child.pid) return;
  if (child.exitCode !== null || child.signalCode !== null) return;

  const pid = child.pid;
  const signal = force ? 'SIGKILL' : 'SIGTERM';

  if (isWin) {
    spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], {
      windowsHide: true,
      stdio: 'ignore',
    });
    return;
  }

  // 先按进程组杀（detached 时子进程是组长），失败再退回单进程
  try {
    process.kill(-pid, signal);
  } catch {
    try {
      process.kill(pid, signal);
    } catch {
      /* 已经退出 */
    }
  }
}

/** 微信视频号旁挂服务的端口（源码 internal/config/config.go 默认值）。 */
const CHANNELS_API_PORT = 2022;
const CHANNELS_PROXY_PORT = 2023;

/** 探测本机端口是否有服务在监听（用于检测旁挂服务是否已启动）。 */
function portListening(port, host = '127.0.0.1') {
  const net = require('node:net');
  return new Promise((resolve) => {
    const socket = new net.Socket();
    const done = (ok) => { socket.destroy(); resolve(ok); };
    socket.setTimeout(600);
    socket.once('connect', () => done(true));
    socket.once('timeout', () => done(false));
    socket.once('error', () => done(false));
    socket.connect(port, host);
  });
}

// ---- 系统代理快照与还原 --------------------------------------------------
// 视频号服务启动时会把系统代理指向自己（127.0.0.1:2023）。它异常退出时不会还原，
// 结果就是整机断网。这里在启动前快照、退出时按快照还原；只动「当前确实指向该服务」
// 的项，用户中途自己改过的不碰。

const _PROXY_SKIP = /^(?:An asterisk|\*)/;

function _networksetup(args) {
  if (isWin) return '';
  const result = spawnSync('networksetup', args, { encoding: 'utf-8', windowsHide: true });
  return result.status === 0 ? (result.stdout || '') : '';
}

/** 列出已启用的网络服务（Wi-Fi、以太网等）。 */
function listNetworkServices() {
  return _networksetup(['-listallnetworkservices'])
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line && !_PROXY_SKIP.test(line));
}

function _readProxy(service, kind) {
  const output = _networksetup([`-get${kind}proxy`, service]);
  if (!output) return { enabled: false, server: '', port: 0 };
  return {
    enabled: /Enabled:\s*Yes/i.test(output),
    server: (output.match(/Server:\s*(\S+)/) || [])[1] || '',
    port: Number((output.match(/Port:\s*(\d+)/) || [])[1] || 0),
  };
}

function _pointsAtChannels(state) {
  const local = state.server === '127.0.0.1' || state.server === 'localhost';
  return Boolean(state.enabled) && local && state.port === CHANNELS_PROXY_PORT;
}

/** 快照所有已启用服务的 web / secure 代理状态。 */
function snapshotProxies() {
  if (isWin) return null;
  const snapshot = {};
  for (const service of listNetworkServices()) {
    snapshot[service] = {
      web: _readProxy(service, 'web'),
      secure: _readProxy(service, 'secureweb'),
    };
  }
  return snapshot;
}

/**
 * 还原代理：只处理「现在仍指向视频号服务」的项。
 * 这样即使用户中途手动改了代理，也不会被我们覆盖。
 */
function restoreProxies(snapshot) {
  if (isWin || !snapshot) return [];
  const touched = [];
  for (const [service, before] of Object.entries(snapshot)) {
    for (const kind of ['web', 'secure']) {
      const current = _readProxy(service, kind);
      if (!_pointsAtChannels(current)) continue;
      const previous = before[kind] || { enabled: false, server: '', port: 0 };
      const setter = kind === 'web' ? 'setwebproxy' : 'setsecurewebproxy';
      const stater = kind === 'web' ? 'setwebproxystate' : 'setsecurewebproxystate';
      if (previous.enabled && previous.server && previous.port) {
        _networksetup([`-${setter}`, service, previous.server, String(previous.port)]);
        _networksetup([`-${stater}`, service, 'on']);
      } else {
        _networksetup([`-${stater}`, service, 'off']);
      }
      if (!touched.includes(service)) touched.push(service);
    }
  }
  return touched;
}

module.exports = {
  isWin,
  isMac,
  CHANNELS_API_PORT,
  listNetworkServices,
  snapshotProxies,
  restoreProxies,
  CHANNELS_PROXY_PORT,
  portListening,
  platformKey,
  exeName,
  pythonCandidates,
  childEnv,
  spawnOptions,
  killTree,
};
