'use strict';

/**
 * 预加载脚本：只暴露只读的桌面环境信息。
 *
 * 页面本身是现有的 React 产物，不依赖这里的任何东西——保留它只是为了让
 * 前端将来可以显示「当前是桌面版」，同时明确不开 nodeIntegration。
 */

const { contextBridge } = require('electron');

contextBridge.exposeInMainWorld('easelDesktop', {
  isDesktop: true,
  platform: process.platform,
  arch: process.arch,
  versions: {
    electron: process.versions.electron,
    chrome: process.versions.chrome,
    node: process.versions.node,
  },
});
