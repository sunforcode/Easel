'use strict';

/**
 * 预加载脚本：只暴露只读的桌面环境信息 + 一个受控的内置浏览器入口。
 *
 * 不开 nodeIntegration：渲染进程拿不到 require，只能调用这里显式白名单的
 * 能力。`openUrl` 由主进程校验 scheme/host 后开一个应用内窗口。
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('easelDesktop', {
  isDesktop: true,
  platform: process.platform,
  arch: process.arch,
  versions: {
    electron: process.versions.electron,
    chrome: process.versions.chrome,
    node: process.versions.node,
  },
  /** 在应用内置浏览器窗口里打开一个地址（例如视频号服务的 127.0.0.1:2022）。 */
  openUrl: (url, title) => ipcRenderer.send('easel:open-internal-url', { url, title }),
});
