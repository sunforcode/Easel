# Easel 桌面外壳（Electron）

把本地 Easel 服务装进一个原生窗口：用户双击就开，不需要浏览器、不需要终端。

## 现在能做什么（P0）

- 原生窗口 + 菜单，窗口里是现有 Easel 界面
- 自动选空闲端口启动后端（不占用 7860，避免和已开的 Easel 冲突）
- 启动时显示等待页；失败时显示可读的错误页 + 日志路径
- 退出时杀掉后端进程树（含 uvicorn 子进程），不留孤儿
- 顺带拉起 OpenClaw gateway（失败不阻塞）

## 怎么跑

```bash
cd desktop
npm install          # 只装 electron，约 100MB
npm start
```

日志位置：

- macOS：`~/Library/Application Support/easel-desktop/logs/`
- Windows：`%APPDATA%\easel-desktop\logs\`
- 菜单「帮助 → 打开日志目录」可直接跳转

## 目录

```
desktop/
├── main.js           窗口 + 生命周期 + 启动编排
├── preload.js        只读的桌面环境信息（不开 nodeIntegration）
└── lib/
    ├── platform.js   平台差异唯一收敛点（路径/命令名/杀进程/编码）
    ├── runtime.js    定位用哪个 Python（内置运行时优先，其次项目 .venv）
    └── procs.js      子进程：起后端、探活、拉起 gateway、退场清理
```

## 跨平台约定

外壳里不写散落的 `process.platform` 分支，全部收敛到 `lib/platform.js`：

| 差异点 | macOS | Windows |
|---|---|---|
| 用户数据目录 | `~/Library/Application Support/...` | `%APPDATA%\...`（由 Electron 统一给出） |
| 可执行文件名 | `python3` | `python.exe` |
| 杀进程 | 负 PID 杀进程组 | `taskkill /PID x /T /F` |
| detached | `true` | `false` |
| 子进程编码 | UTF-8 | 强制 `PYTHONUTF8=1` |

Windows 分支已按此实现，但**尚未在 Windows 上验证**（按约定本轮只做 macOS 验收）。

## 还没做（后续阶段）

| 阶段 | 内容 |
|---|---|
| P1 | 内置运行时（Python + 依赖 + Node/OpenClaw + Chromium），出 `.dmg` |
| P2 | Windows `.exe` |
| P3 | 视频号图形界面（旁挂服务检测/引导/提交/自动导入） |
| P4 | 签名与公证 |

## 已知边界

- 本轮不做打包，`electron-builder` 未接入。
- 后端仍沿用项目 `.venv`；P1 会切到包内运行时，`runtime.js` 无需改动。
- 对话需要模型 API Key，与外壳无关（未配置时界面照常可用，只有对话会报错）。
