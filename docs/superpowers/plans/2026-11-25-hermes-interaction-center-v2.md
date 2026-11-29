# 多会话 Interaction Center v2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有菜单型 MVP 上形成可真实验收、不会串答的多会话 Hermes Interaction Center。

**Architecture:** Python 桥继续负责请求真相和前台调度，DSH 宿主提供认证后的内存投影与有界 action 中转。Electron 复用现有 /state 长轮询监听变化，按需读取私有快照；旧右键菜单仍可用。先闭合 MVP 验证和身份竞态，再实现结构化协议、会话及面板。

**Tech Stack:** Python、pytest、TypeScript、Node test runner、Electron Helper、现有 HTTP routes 和 Gateway Resolver。

**Spec:** [2026-11-25-hermes-interaction-center-v2-design.md](../specs/2026-11-25-hermes-interaction-center-v2-design.md)

## Global Constraints

- 继续 E:\\dsh-pr，HEAD 2623b2a；保留已有未提交 MVP 与 docs/top.md。不得 checkout/reset/clean 覆盖它们。
- 不修改 Hermes 核心，不新增服务、端口、依赖、独立高频轮询，不收集敏感信息。
- QA 仅用独立 HERMES_HOME 与 3082；禁止占用真实 3081、连接真实 Telegram/Feishu/QQ/Discord 等。
- 本版本仅承诺单 Gateway、多 Session；跨 Gateway 聚合、approval、自由文本、多选、sudo/secret 作答另立 spec。
- Git add/commit/push、发布、升级用户实际 runtime 需用户明确授权；每阶段用 diff + 测试记录做检查点替代 commit。
- 不把报告中的 274 passed 或隔离 Node 5 passed 当作本轮工作区绿灯；不要为覆盖率造假。ACP 压缩失败调整预算，不原样重试。

## Review Focus

- A 的 Q1 与 Q2 选项都为 Yes，Q1 迟到点击不能回答 Q2（Task 2）。
- Inbox 重排且标题相同、旧点击到达，新映射绝不能被用于旧事件（Task 2）。
- 无凭据 GET、跨站/错误 token、编码路径、敏感数据进入公开 /state（Task 3）。
- 原生先答、并发双击、宿主已收但响应丢失、bridge epoch 变化，最多一次有效结算（Task 4）。
- 旧 npm runtime 误启动、断线重连 counter 回退、超过 20 请求、未观察会话、进程退出后的状态恢复（Tasks 1/5/6/7）。

---

### Task 1: 修复执行环境并验证当前 MVP（P0，停止线）

**Files:** 现有 `dsh-pet/package.json`、`src/shared/menu/tree.test.ts`、`src/host/desktop-hermes-inbox.test.ts`、`runtime/electron-helper/sprite/hermes-inbox.js`；`hermes/hermes_adapter/sidecar.py`（仅核对路径）；现有 progress.md。

- [ ] 检查 WSL execvpe(/bin/bash) 错误。由本机操作者恢复 CodexPro 的可用 Bash/Git Bash 或在可信 PowerShell 中运行验证；不得绕开工具 allowlist，不擅改全局环境。确认 Node 版本符合 package.json engines。
- [ ] 从仓库实际目录运行 `npm test`、`npm run typecheck`、`npm run check:runtime`、`npm run build`（cwd=dsh-pet）；仓库根运行 `pytest tests/hermes_plugin`。保存退出码和完整失败名称；修复本轮相关错误再继续。
- [ ] QA 配置 DSH_PET_HOME 或 dsh_pet_path 指向本次构建产物（`lib/standalone.js` 与 `runtime/electron-helper/shared-core.js` 均存在；注意 sidecar 解析优先级中 `<plugin_root>/dsh-pet` 的 vendored 副本排在 `package-path.json` 之前，必须用 DSH_PET_HOME 覆盖才可靠），验证进程路径、文件 hash、QA 端口和平台禁用日志。不得使用真实运行时。基线证据见 reports/2026-11-25-task1-baseline.md。
- [ ] 真实 Electron 打开面板，触发两条 clarify；验证按钮、切换、关闭、穿透、原生作答撤卡。使用实际 GUI 点击作为 GUI 证据；/menu/click 仅算 API E2E。
- [ ] 记录基线差异。无法运行本地测试则明确阻塞，不宣称后续阶段已验收。

### Task 2: 旧菜单代次安全加固（P0，独立可交付）

**Files:** `hermes/hermes_adapter/human_input.py`；`tests/hermes_plugin/test_human_input.py`、`test_human_input_sessions.py`；`dsh-pet/src/shared/menu/tree.ts`、`tree.test.ts`、`runtime/electron-helper/sprite/hermes-inbox.js`、`src/host/desktop-hermes-inbox.test.ts`。

**Interfaces:** 保留 `_answer(runtime,item,label,owner)` 与 `_focus(runtime,request_id)`；新增桥实例随机 epoch（8–16 ASCII hex）、单调 generation；新 owner 格式 `Hermes 提问·<epoch>.<generation>` 和 `Hermes 待处理·<epoch>.<generation>`，总长 ≤64。现有 UI 解析兼容旧纯数字和固定 Inbox owner（旧 runtime 仅兼容，不能声称安全）。Inbox generation 在 label→request 映射变化才更新。问题 owner 每次 qid/选项映射变化或重新激活时更新。绑定 immutable mapping，清理只针对自身 owner。

- [ ] 写失败测试：`test_same_label_previous_question_rejected`（两题 Yes，旧 owner→resolver 调用数不增加）、`test_inbox_reorder_same_label_rejected`（旧 label 不 focus 新请求）、`test_new_epoch_rejects_old_click`、`test_native_resolve_before_click`、`test_duplicate_request_does_not_reset`。运行 `pytest tests/hermes_plugin/test_human_input.py tests/hermes_plugin/test_human_input_sessions.py -q`，确认失败原因。
- [ ] 实现 per-question owner 轮换、Inbox 按代映射、旧代清理、解析前检查 active/qid/epoch/live request；_sweep 捕获同代映射，禁止读取新 _inbox 映射解释旧事件。核实 Gateway 原子 lock_answer/settle 行为；没有安全原子能力的兼容路径只能原生作答。防御性 tombstone 有界（256 条/10 分钟，过期后仍以 Gateway live identity 为准）。
- [ ] TS 先写 owner 识别测试（两种新格式、旧格式、无关 owner、混合代次时禁答）；再更新 groupHermesMenuItems 和面板。仅无歧义活跃 owner 可提交；旧菜单仍由桥裁决。
- [ ] 运行上述 pytest 和 `npm test`；验收旧菜单/native 首答/多题未回归，日志无跨题提交。未通过不得进入结构化写通道。

### Task 3: 认证结构化快照通道（P1）

**Files:** Create `hermes/hermes_adapter/interaction_state.py`、`dsh-pet/src/shared/hermes-interaction.ts`、`dsh-pet/src/host/hermes-interaction.ts`、`dsh-pet/src/host/routes/hermes-interaction.ts` 及同级 .test.ts、`tests/hermes_plugin/test_interaction_state.py`；Modify `human_input.py`、`src/host/routes/index.ts`、`types.ts`、`src/host/plugin/setup.ts`、`src/host/state.ts`、`src/standalone/request-security.ts` 及其测试、`API.md`、`openapi.yaml`（以仓库实际路径为准）。

**Interfaces:** JSON schema v1：
```ts
type Identity = { bridge_epoch: string; profile_id: string; session_id: string; request_id: string };
type RequestView = Identity & { kind: string; status: 'waiting'|'submitting'|'native_only'; created: number; active: boolean; title: string; question?: { question_id: string; text: string; index: number; total: number; options: { option_id: string; label: string }[] }; revision: number };
type SessionView = { profile_id: string; session_id: string; title: string; status: 'working'|'waiting'|'success'|'error'|'unknown'; pending_count: number; last_event_time: number };
type Snapshot = { version: 1; bridge_epoch: string; revision: number; sessions: SessionView[]; requests: RequestView[]; pending_total: number; truncated: boolean; active_request_id: string|null; pinned_session_id: string|null };
```
Python `snapshot() -> dict` 返回一致不可变投影；宿主 `GET /hermes/snapshot` 读取、`POST /hermes/snapshot` 由适配器发布，返回 {ok:true}；`/state.sections.hermesInteraction` 仅 {available:boolean, revision:number}，不含请求内容。新 bridge 注册使用宿主分配的 lease，后续写入必须匹配 lease/epoch/revision；旧生产者快照不覆盖新实例。无快照/过期返回 unavailable。最多 64 pending requests、256 sessions，文本限制 2048 Unicode 字符/问题、512/选项、128 KiB/快照；超限显示明确截断并降级原生处理，不静默把截断文本当完整题面。

- [ ] 写失败测试：未授权 GET/POST（含编码路径）403；错 token/跨站 403；有效现有认证可读写；旧 epoch 或 revision 不覆盖；公开 /state 不含题面、身份、secret；过期快照不可操作；超过上限返回错误或明确 truncated。
- [ ] 先验证 standalone 与 Electron bridge 对新路由的真实鉴权/令牌注入路径。publicRead 默认放行 GET，必须显式排除 hermes/*；其他宿主模式未证明具备等价认证时禁用该功能。不得把 token 置于 DOM、URL、日志。
- [ ] 实现内存 store + 路由依赖装配 + /state 变化叶子；Python 在后台线程按语义变化发布快照，心跳/lease 续期走既有 worker（≤10 秒一次，不新建轮询器）；15–30 秒未确认失联则 fail closed，以真实 MENU_WAIT_MS/网络预算校准并记录值。普通问题和选项按白名单导出，sudo/secret 一律仅 kind + native_only，不导出 prompt。
- [ ] 运行 `pytest tests/hermes_plugin`、`npm test`、`npm run typecheck`、`npm run check:openapi`。验证旧 runtime 不识别新接口时回退菜单模式，不循环报错。

### Task 4: 结构化操作与唯一结算（P1）

**Files:** Create `hermes/hermes_adapter/interaction_actions.py`、`tests/hermes_plugin/test_interaction_actions.py`；Modify Task 3 store/route/schema/tests、`human_input.py`。

**Interfaces:** `POST /hermes/action` 接收 `{action_id, bridge_epoch, revision, profile_id, session_id, request_id, question_id, kind:'answer'|'focus'|'pin'|'unpin', option_id?}`；按 kind 区分必填字段（pin/unpin 不要求 question_id/request_id，unpin 可不指定 session）。宿主返回 accepted/duplicate/stale/unavailable，不代表结算。适配器经认证 `GET /hermes/actions` 读取当前 lease 的有界 FIFO（64），使用 action_id + lease ack；执行结果通过下一快照的有界 receipts（最多 128 条）回传 submitted/resolved/rejected/unknown。不得使用任意答案文本、命令、密码。 `apply_action(action) -> receipt` 与旧菜单共同走同一串行校验/结算函数。

- [ ] 测试先行：两 session 同 request_id 不混淆（跨 profile/epoch）；相同 qid 下非法 option_id 拒绝；旧 revision 拒绝；后台请求直接 answer 拒绝；两 action 同时答同题 resolver 最多一次；原生先答不再提交；HTTP accepted 不显示 resolved；响应丢失不自动重投；mailbox 满返回 busy。
- [ ] 实现内存 action 邮箱、同一 action_id 幂等、带 lease 的取出/确认及过期处理；Python worker 按 full identity、revision、实际 Gateway live request、当前 qid、完整选项映射核对后调用原有 Resolver，禁止用最近活动 session 或 label 反推目标。Gateway 不具备安全原子结算的类型降级 native_only。
- [ ] 将回执与原生 resolved 事件关联；原生已解决是终态，晚到回执不得重新激活。旧菜单 click 走相同校验，不能绕过。
- [ ] 运行专项和全量 pytest / npm test；保存双客户端竞争记录。

### Task 5: 真正多会话状态与前台调度（P2）

**Files:** `hermes/hermes_adapter/notifier.py`、`__init__.py`、`interaction_state.py`、`human_input.py`，对应 `test_notifier.py`（以实际文件为准）与 `test_interaction_state.py`。

**Interfaces:** `observe_session(profile_id, session_id, *, event, title=None, at=None)` 消费已有 session start/end、pre/post tool、interim hooks；`select_front() -> session_id|null`。只有实际用户交互更新 last_user_activity；未知不造。HITL 当前交互 > 用户 pin > 最近可证实主动交互 > 稳定默认；FIFO 按 created + 稳定 identity 排序。Session status waiting 由 pending_count 派生，不被工具完成覆盖；不把一次工具结束等同任务成功。

- [ ] 写失败测试：A 正在答，B 工具事件不抢占；A/B/C 同时等待 FIFO；原生先答 B 仅移除 B；同 title 不混淆；pin A 后 B 请求出现仍显示 B HITL，结算后回 A；超过 20 请求结构化 Inbox 仍可选；历史状态有界淘汰且不丢 pending。
- [ ] 复用 notifier 钩子和现有事件，不重新实现 Agent 生命周期，不扫描所有历史会话。未知 session 保持 unknown；不改变 Hermes core；前台气泡和工作动画的显示对象与 panel 权威一致，后台正常事件不抢占。若现有 notifier 仅能合并全局工作状态，则增量增加 per-session 投影，保持旧行为兼容。
- [ ] 运行 pytest；检查 _lock 范围，不在锁内做网络 I/O；session 无可靠用户活动时显示稳定默认而非假设。

### Task 6: 完整 Electron Interaction Center（P2）

**Files:** `dsh-pet/runtime/electron-helper/sprite/hermes-inbox.js`、`events.js`、`sprite/init.js`、`sprite/input.js`、`index.html`、`src/shared/hermes-interaction.ts`、`src/host/desktop-hermes-inbox.test.ts`。

- [ ] 写测试：完整题面/题号/选项映射；运行中与 pending 会话分组、pin/unpin；只显示普通题面；提交中禁答、回执未知不重投；过期快照和 counter 回退强制全量刷新；脱离 DOM 的旧按钮不能提交；键盘 Escape/滚动/小窗位置/关闭穿透；状态更新不重建正在操作的表单。
- [ ] 实现现有菜单入口的扩展版；有 v1 snapshot 用结构化视图，旧 runtime 用现有 menu MVP 并标注功能受限；无请求也能查看已观察会话。渲染 textContent，不插入未信任 HTML。当前请求 full identity + revision 绑定按钮，背景更新只改对应卡片。通过 /state 标记触发私有 fetch，丢弃乱序响应；断线/过期禁用，重连后以新快照为准。
- [ ] 面板内直接显示普通 Clarify 题面、完整选项（超出上限标注原生处理）、已观察会话列表、真实待处理总数、当前题进度及原生处理提示。保留右键菜单；不新增 Web UI 或外部服务。
- [ ] 运行 `npm test`、`npm run typecheck`、`npm run check:runtime`、`npm run build`；使用 QA Electron 实际验证样式、点击穿透、移动、多显示器/小窗口。禁止把脚本语法检查称为 GUI 验收。

### Task 7: 真实并发、恢复、发布前验证（P0 交付门禁）

**Files:** QA 仅 `temp/hermes-dsh-pet-qa/`（不进发布包），现有 viewer、pet_ctl、jsonl；`docs/hermes-plugin.md`，新增 `docs/superpowers/reports/2026-11-25-hermes-interaction-center-v2-acceptance.md`（日期按执行实际更新）。

- [ ] 真 Gateway 同时启动 A/B/C 三会话，产生相同文案/不同题 ID；GUI 先答 A、原生先答 B、GUI 切换并答 C；记录真实 session/request/qid、菜单或结构化状态、Gateway outcome。至少一组多题相同选项 + 旧点击复现；确认无串答。
- [ ] 桌宠关闭、重启、连接中断、恢复、Gateway 重启、超时终态（完整等待真实 timeout）、已结算迟到事件、重复点击。分别记录未提交错误答案、终态和恢复能力。Gateway 重启旧 srq 不存活则显示失效；不能恢复就如实标记。
- [ ] 运行 `pytest tests/hermes_plugin`，以及 dsh-pet 下 `npm test`、`npm run typecheck`、`npm run lint`、`npm run format:check`、`npm run check:cycles`、`npm run check:runtime`、`npm run check:openapi`、`npm run build`。检查包的 files 白名单与 prepack 检查；只在隔离 QA 验证分发产物，不发布，不改固定 npm 锁。
- [ ] 更新支持矩阵、版本/启动路径、运行限制、回退与安装方式；Windows sudo/secret 未真测写未验证；区分真实 GUI、API E2E、fake gateway、隔离 Node、全量测试。
- [ ] 输出 Git diff 文件清单、工作区测试通过/失败数、证据路径、尚未解决问题、建议 commit message。保持未提交。新增源码未通过验证则不得宣称完整可发布。

## 后续独立项目（本计划不实现）

- 原生自由文本与 multi_select：核实 Gateway schema 和合法响应协议，单独 TDD。
- Tool approval：核实实际原生审批 API，明确命令/范围/风险确认，不伪造成功。
- Sudo/Secret：经独立安全设计与 Unix 真实测试后决定是否支持；禁止进入日志/快照/持久化。
- 多 Gateway/Profile 聚合：独立协调器与隔离身份、租约，不将本计划的单 Gateway 多会话称作多 Gateway。
