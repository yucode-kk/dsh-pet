# Task 1 基线记录（Interaction Center v2）

执行时间：2026-11-25 10:43–10:52（Asia/Shanghai）
工作区：E:\dsh-pr，分支 main，HEAD 2623b2a，未提交 MVP 改动仍在（9 文件，+103/−6，另有未跟踪 hermes-inbox.js、desktop-hermes-inbox.test.ts）。

## 1. 执行环境

| 项 | 值 |
|---|---|
| Node | v24.22.0（package.json engines: >=22.12.0，满足） |
| npm | 11.6.1 |
| Electron | 已就位 C:\Users\20817\.dsh\electron\electron.exe（无需下载） |
| pytest | `uv run --with pytest --with pytest-asyncio python -m pytest`（Python 3.14） |
| 已有监听端口 | 3080、3081（真实实例，未触碰） |

WSL 的 execvpe(/bin/bash) 问题在 Windows 侧完全不存在，本轮全部验证都在 Windows 原生 shell 完成，未绕 allowlist、未改全局环境。

## 2. 测试与构建结果（真实退出码）

| 命令（cwd） | 结果 |
|---|---|
| `npm test`（dsh-pet） | tests 2459 / pass 2458 / fail 0 / skipped 1 / 24.5s → exit 0 |
| `pytest tests/hermes_plugin -q`（仓库根） | 274 passed, 1 warning → exit 0 |
| `npm run typecheck` | exit 0 |
| `npm run check:runtime` | exit 0 |
| `npm run build`（scripts/prepare.js） | exit 0，lib/ 与 runtime/electron-helper/shared-core.js 均为 11-25 10:43 产物 |

基线只是"改动前工作区本身不红"，不构成 MVP 已验收。

## 3. 发现的两个阻塞项

### F1（P0，会让后续所有 GUI 验收失效）：已安装插件跑的是旧构建

`hermes_adapter/sidecar.py::_resolve_package_dir()` 的优先级是：

1. `DSH_PET_HOME` 环境变量
2. 设置项 `dsh_pet_path`
3. **`<plugin_root>/dsh-pet`（安装脚本复制进来的 vendored 副本）**
4. `runtime/node_modules/dsh-pet`
5. `package-path.json` 的 packageRoot
6. 仓库同级目录、插件 node_modules

第 3 项压过第 5 项，所以 `package-path.json` 里写的 `E:\dsh-pr\dsh-pet` 根本不会生效。实测：

- vendored `dsh-pet/lib/{app,index,client,chat-panel,standalone}.js` 与仓库新构建 **全部 DIFF**
- vendored `runtime/electron-helper/sprite/hermes-inbox.js` **不存在**（新面板代码缺失）
- vendored `sprite/menu.js`、`init.js`、`input.js`、`events.js`、`index.html`、`shared-core.js` 全部与仓库不同

结论：不设 `DSH_PET_HOME` 时，任何面板/菜单 QA 测的都是 11-09 的旧包。QA 必须显式 `set DSH_PET_HOME=E:\dsh-pr\dsh-pet`，或重跑 `scripts/hermes-plugin-install.ps1 -Force` 同步副本。计划里"确认 QA 实际启动的是本次构建产物"这一步是硬门禁，不是提醒。

### F2（计划文本错误，已修正）

`shared-core.js` 不在 `lib/` 下，构建产物路径是 `runtime/electron-helper/shared-core.js`（`scripts/build-desktop-core.mjs` 的 OUT，挂 `window.PetShared`）。原计划 Task 1 写的 `lib/shared-core.js` 会导致"文件不存在"的误判。

## 4. QA 运行时探测（Task 1 第 3 项，已闭合一半）

用隔离 home 从仓库新构建直接起独立模式，未触碰真实 3081：

```
DSH_HOME=E:/dsh-pr/temp/qa-dsh node lib/standalone.js --check
  → 插件 dsh-pet@0.4.7  E:\dsh-pr\dsh-pet｜Electron C:\Users\20817\.dsh\electron\electron.exe
  → 配置与 Electron 就绪，可以直接启动

DSH_HOME=E:/dsh-pr/temp/qa-dsh node lib/standalone.js --port 3092
  → 独立模式服务已监听 http://127.0.0.1:3092/（PID 41324）
  → dsh-pet desktop helper started
GET /dsh-pet-7340/state → 200，334 字节，sections = balance/workStatus/notify/config/menu/focusSession
  → 尚无 hermesInteraction 叶子（Task 3 才加），公开 /state 无题面
POST /shutdown → 403（需令牌），改用 Stop-Process 结束，3092 已释放
```

`runtime/electron-helper/index.html` 第 404 行已加载 `./sprite/hermes-inbox.js`（本地 file:// 加载，不走 HTTP，所以 HTTP 400 是正常的）。

剩余未闭合：Hermes 插件实际 spawn 的命令行与 standalone.js hash（需要起 QA Gateway 才能取证），以及真 GUI 点击。

## 5. 尚未完成

- Task 1 第 4 项：真实 Electron GUI 验收（两条 clarify、按钮/切换/关闭/穿透/原生作答撤卡）。需要：隔离 QA（`temp/hermes-dsh-pet-qa` + 3082）拉起 Gateway → 用 `DSH_PET_HOME` 指向新构建 → 真 GUI 点击。未做，不作为已验收。
- Task 1 第 3 项剩余：QA 环境进程路径与文件 hash 的运行时取证（拿到实际 spawn 的命令行与 standalone.js hash）。

## 5. 下一动作

1. 用 `DSH_PET_HOME=E:\dsh-pr\dsh-pet` 起 QA，取 spawn 命令行 + hash，闭合 Task 1 第 3 项。
2. 真 GUI 双 clarify 验收，闭合第 4 项。
3. 通过后再进 Task 2（旧菜单代次安全加固，纯代码 + TDD，不依赖 GUI）。
