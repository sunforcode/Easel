'use strict';

/**
 * 定位"要跑哪一份 Easel"。
 *
 * P0：直接用开发态的项目目录与 .venv。
 * P1：包内会出现 runtime/<platform>/python 与 app/，同一函数自动优先命中，
 *     主流程不需要改。
 */

const fs = require('node:fs');
const path = require('node:path');

const { platformKey, pythonCandidates } = require('./platform');

function isExecutable(file) {
  try {
    fs.accessSync(file, fs.constants.X_OK);
    return fs.statSync(file).isFile();
  } catch {
    return false;
  }
}

/**
 * 返回 { python, cwd, source }；找不到解释器时返回 null。
 * source 只用于日志，便于排查「到底用了哪个 python」。
 */
function resolve(projectRoot) {
  const candidates = pythonCandidates(projectRoot);
  for (const candidate of candidates) {
    if (isExecutable(candidate)) {
      return {
        python: candidate,
        cwd: projectRoot,
        source: candidate.includes(`${path.sep}runtime${path.sep}`) ? 'bundled' : 'project-venv',
      };
    }
  }
  return null;
}

/** 内置运行时目录（P1 填充后才有内容），用于日志与后续扩展。 */
function runtimeDir(projectRoot) {
  return path.join(projectRoot, 'runtime', platformKey());
}

/**
 * 打包态需要的额外环境变量。
 *
 * - PATH 前置包内 node/bin：Python 侧的 openclaw_cmd 靠 PATH 找 `openclaw`
 * - PLAYWRIGHT_BROWSERS_PATH：让 playwright 去包内找 Chromium，而不是用户缓存目录
 *
 * 开发态这两个目录不存在，返回空对象，不影响现有行为。
 */
function bundledEnv(projectRoot) {
  const dir = runtimeDir(projectRoot);
  const nodeBin = path.join(dir, 'node', 'bin');
  const browsers = path.join(dir, 'browsers');
  const env = {};
  if (fs.existsSync(nodeBin)) {
    env.PATH = `${nodeBin}${path.delimiter}${process.env.PATH || ''}`;
  }
  if (fs.existsSync(browsers)) {
    env.PLAYWRIGHT_BROWSERS_PATH = browsers;
  }
  return env;
}

/** 内置视频号旁挂服务（wx_channels_download）的二进制路径。 */
function channelsBinary(projectRoot) {
  const names = ['wx_video_download', 'wx_video_download.exe'];
  const roots = [
    projectRoot,                              // 打包态：Resources/app/vendor/...
    path.join(__dirname, '..', 'staging', 'app'),  // 开发态：desktop/staging/app/vendor/...
  ];
  const candidates = [];
  for (const root of roots) {
    for (const name of names) {
      candidates.push(path.join(root, 'vendor', 'wx_channels', name));
    }
  }
  for (const candidate of candidates) {
    if (isExecutable(candidate)) return candidate;
  }
  return null;
}

module.exports = { resolve, runtimeDir, bundledEnv, channelsBinary, isExecutable };
