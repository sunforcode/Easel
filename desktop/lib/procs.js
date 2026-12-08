'use strict';

/**
 * 子进程管理：起后端、探活、拉起 gateway、退出时干净收场。
 *
 * 设计约束：
 * - 端口动态分配（不写死 7860），避免和用户已开的 Easel 或其他服务撞车。
 * - 后端输出全部重定向到日志文件，外壳只留少量关键行到 stdout。
 * - 退出必须杀进程树，否则下次启动端口被占（见 platform.killTree 注释）。
 */

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');

const platform = require('./platform');

/** 让操作系统分配一个空闲端口。 */
function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

/**
 * 启动 Easel 后端：python -m easel web --port <port>。
 * 返回 child_process.ChildProcess（stdout/stderr 已接入日志文件）。
 */
function startBackend({ python, cwd, port, logFile, extraEnv = {} }) {
  fs.mkdirSync(path.dirname(logFile), { recursive: true });
  const log = fs.createWriteStream(logFile, { flags: 'a' });
  log.write(`\n===== ${new Date().toISOString()} 启动后端 =====\n`);
  log.write(`python: ${python}\ncwd: ${cwd}\nport: ${port}\n\n`);

  const child = spawn(python, ['-m', 'easel', 'web', '--port', String(port)], {
    cwd,
    env: platform.childEnv({ ...extraEnv, EASEL_DESKTOP: '1', EASEL_PORT: String(port) }),
    stdio: ['ignore', 'pipe', 'pipe'],
    ...platform.spawnOptions(),
  });

  child.stdout.on('data', (buf) => log.write(buf));
  child.stderr.on('data', (buf) => log.write(buf));
  child.on('exit', (code, signal) => {
    log.write(`\n===== 后端退出 code=${code} signal=${signal} =====\n`);
    log.end();
  });

  return child;
}

/**
 * 轮询 /api/status 直到返回 200。返回 true=就绪，false=超时或进程已退出。
 * child 用于提前发现「起不来」的情况（端口占用会立刻退出），不必等满超时。
 */
async function waitForHealth(port, { timeoutMs = 60000, child = null } = {}) {
  const deadline = Date.now() + timeoutMs;
  const url = `http://127.0.0.1:${port}/api/status`;
  while (Date.now() < deadline) {
    if (child && child.exitCode !== null) return false;
    try {
      const response = await fetch(url, { method: 'GET' });
      if (response.ok) return true;
    } catch {
      /* 还没起来，继续等 */
    }
    await new Promise((r) => setTimeout(r, 400));
  }
  return false;
}

/**
 * 确保 OpenClaw gateway 在跑（幂等：已在跑会直接返回）。
 * 失败不影响主流程——Web UI 会显示「网关离线」，用户仍能用非对话功能。
 */
function ensureGateway({ python, cwd, logFile, extraEnv = {} }) {
  return new Promise((resolve) => {
    fs.mkdirSync(path.dirname(logFile), { recursive: true });
    const log = fs.createWriteStream(logFile, { flags: 'a' });
    log.write(`\n===== ${new Date().toISOString()} 启动 gateway =====\n`);

    const child = spawn(python, ['-m', 'easel', 'gateway', 'start'], {
      cwd,
      env: platform.childEnv({ ...extraEnv, EASEL_DESKTOP: '1' }),
      stdio: ['ignore', 'pipe', 'pipe'],
      ...platform.spawnOptions(),
    });

    const timer = setTimeout(() => {
      platform.killTree(child);
      log.write('\n[gateway] 超时，已放弃\n');
      log.end();
      resolve(false);
    }, 90000);

    child.stdout.on('data', (buf) => log.write(buf));
    child.stderr.on('data', (buf) => log.write(buf));
    child.on('error', () => {
      clearTimeout(timer);
      log.end();
      resolve(false);
    });
    child.on('exit', (code) => {
      clearTimeout(timer);
      log.write(`\n[gateway] 结束 code=${code}\n`);
      log.end();
      resolve(code === 0);
    });
  });
}

/**
 * 结束后端：先礼后兵。
 * SIGTERM 后等最多 3 秒，还在就强杀。
 */
async function stopBackend(child, { graceMs = 3000 } = {}) {
  if (!child || !child.pid) return;
  if (child.exitCode !== null || child.signalCode !== null) return;

  await new Promise((resolve) => {
    const done = () => {
      clearTimeout(hard);
      resolve();
    };
    const hard = setTimeout(() => {
      platform.killTree(child, { force: true });
      setTimeout(resolve, 300);
    }, graceMs);

    child.once('exit', done);
    platform.killTree(child);
  });
}



/**
 * 启动内置的视频号旁挂服务。
 *
 * 二进制在只读的 App 包里，所以用 --config/--workdir 把配置与数据
 * 重定向到应用数据目录（该服务默认把两者都放在可执行文件旁边）。
 *
 * 首次运行需要管理员权限（装根证书 + 设系统代理）。这里先按普通权限启动；
 * 若起不来，调用方再引导用户走管理员授权（macOS 原生密码框，不是终端）。
 */
function startChannelsService({ binary, workDir, logFile, port = 2023, admin = false }) {
  fs.mkdirSync(workDir, { recursive: true });
  fs.mkdirSync(path.dirname(logFile), { recursive: true });

  // 首次运行：把随包附带的 config.yaml 复制成用户配置
  const sampleConfig = path.join(path.dirname(binary), 'config.yaml');
  const userConfig = path.join(workDir, 'config.yaml');
  if (!fs.existsSync(userConfig) && fs.existsSync(sampleConfig)) {
    try {
      fs.copyFileSync(sampleConfig, userConfig);
    } catch { /* 复制失败不致命，服务会自己创建默认配置 */ }
  }

  const args = [
    '--config', userConfig,
    '--workdir', workDir,
    '--port', String(port),
  ];

  if (admin && !platform.isWin) {
    // macOS 原生授权弹窗：不需要用户开终端
    const command = [
      `'${binary}'`,
      ...args.map((a) => `'${a}'`),
      `>>'${logFile}' 2>&1 &`,
    ].join(' ');
    const script = `do shell script ${JSON.stringify(command)} with administrator privileges`;
    const result = spawnSync('osascript', ['-e', script], { encoding: 'utf-8', windowsHide: true });
    if (result.status !== 0) {
      return { ok: false, error: (result.stderr || '授权被取消').trim().slice(0, 200) };
    }
    return { ok: true, detached: true };
  }

  const log = fs.createWriteStream(logFile, { flags: 'a' });
  log.write(`\n===== ${new Date().toISOString()} 启动视频号服务 =====\n${args.join(' ')}\n`);
  const child = spawn(binary, args, {
    cwd: workDir,
    env: platform.childEnv(),
    stdio: ['ignore', 'pipe', 'pipe'],
    ...platform.spawnOptions(),
  });
  child.stdout.on('data', (buf) => log.write(buf));
  child.stderr.on('data', (buf) => log.write(buf));
  child.on('exit', (code) => log.write(`\n[channels] 退出 code=${code}\n`));
  return { ok: true, child };
}

module.exports = { freePort, startBackend, waitForHealth, ensureGateway, stopBackend, startChannelsService };
