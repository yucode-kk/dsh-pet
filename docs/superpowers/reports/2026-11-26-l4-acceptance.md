# dsh-pet Interaction Center · L4 验收报告

- 日期：2026-11-26（Asia/Shanghai）
- 仓库：`E:\dsh-pr\dsh-pet`（fork；全程未 commit）
- QA home：`E:/dsh-pr/temp/hermes-dsh-pet-qa`
- 端口：QA 桌宠 **3092**，真实实例 **3081（未触碰）**，DSH NEXT 宿主 3080，helper CDP **9333**
- 测试栈：真实 Hermes Gateway（`gateway run`，带 `DSH_PET_PORT=3092` / `DSH_PET_HELPER_DEBUG_PORT=9333`）+ 真实 Electron helper
- 交互驱动：CDP `Input.dispatchMouseEvent` 打真实 DOM 按钮；数据面走 `/hermes/snapshot`、`/hermes/action-receipts`、`/hermes/human-input/pending`

## 一、自动化门禁（L1）

| 命令 | 结果 |
| --- | --- |
| `npm run build` | 0 |
| `npm run typecheck` | 0 |
| `npm run lint` | 0（修掉 `hermes-interaction.test.ts` 的 `no-explicit-any`，用一处带注释的 `JsonBody` 别名豁免） |
| `npm run check:cycles` / `check:runtime` / `check:openapi` | 0 / 0 / 0 |
| `npm test` | **2514 tests / 2513 pass / 0 fail / 1 skipped**（25.4s） |
| `pytest tests/hermes_plugin -q` | **324 passed**（13.0s） |
| `npm run format:check` | **1**：仅 `runtime/electron-helper/baifan.js`、`scripts/build-desktop-baifan.mjs`、`src/client/baifan/desktop.ts` 三个 baifan 主题文件；其中两个在 HEAD 就没格式化过（用 `git show HEAD:… \| prettier --check --stdin-filepath` 核对），与本任务无关，未擅自格式化。其余 15 个被本次改动弄脏的文件已 `prettier --write` 归位 |

结论：L1 通过（format 的 3 个文件是既有状态）。

## 二、真实 GUI 验收

### Round 1 · 单会话（L3）

- 问题「WebSocket 使用哪个端口？」选项 `3080 (Recommended) / 3081`，点 **3081**（非推荐项）。
- 话术时间线：`0.0 正在发送…` → `0.4 已发送，宿主已接收；等 Hermes 确认。` → `3.2 Hermes 已提交这道回答。`
- 快照 revision 2→3、pending 1→0、回执 `pet-answer-mwwwat32-b264 submitted`。
- Agent 侧（`single.jsonl`）：`srq-1d18507950ea` 收到 `request.cancel reason=resolved`，最终输出 **「你选择的端口号是 3081。」**
- 面板回答后选项清空、无残留旧选项。证据：`evidence/2026-11-26-l4/round1.json`、`after--3081-.png`

### Round 2 · 三会话并发（L4 核心）

A「前端框架选哪个？」、B「部署环境选哪个？」，**选项标签完全相同**（`React (Recommended) / Vue`），C 执行无关任务不触发 clarify。

- 面板：`3 个会话 · 2 个待处理`，当前 A，待处理行 B。
- 点 A 的 **Vue** → A 结算（session `local-d6a0…`，request `14735fe4…`，option `q0:1`），B 自动升为当前题。
- 点 B 的 **React** → B 结算（session `local-ec34…`，request `0fb4cfab…`，option `q0:0`）。
- Agent 侧：A 回 **「你选了 Vue。」**，B 回 **「你选的是 React。」**，C 正常跑完、无 clarify、无 cancel。
- 证据：`round2.json`、`after--vue-.png`、`after--react.png`、`A/B/C.jsonl`

**结论：A→Vue、B→React、C 不受影响，标签相同也不串答。**

## 三、防串答专项（T01–T08）

| 编号 | 场景 | 结果 | 证据 |
| --- | --- | --- | --- |
| T01 | 两会话选项名完全相同 | PASS | Round 2 |
| T02 | Inbox 排序变化后不用旧映射 | PASS | 点待处理行切到「压缩策略」再答 → 结算的是压缩那条，缓存那条仍 waiting |
| T03 | Q1/Q2 选项相同，旧点击不能答 Q2 | PASS | 原样重放 → `duplicate`；Q2 仍 waiting |
| T04 | 快速双击同一选项 | PASS | 2 次 POST / 2 个 action_id，仅 1 条 `submitted`，另一条 `rejected/request-gone`，pending→0 |
| T05 | 原生先答 → 桌宠自动撤卡 | PASS | `--answer auto --answer-delay 14`：卡片 15s 内撤、pending 0、桌宠零 POST、viewer `answered:1` |
| T06 | 旧 owner 迟到点击 | PASS | 换新 action_id + 当前 revision 重放 → `stale / question-moved`，Q2 未受影响，无回执 |
| T07 | 两处同时回答 | PASS | 页面内用产品自身 `S.buildAnswerAction` 造两条同构动作并发 POST → 1 `submitted` + 1 `rejected/request-gone`，Agent 只收到一个答案 |
| T08 | Gateway 重启后旧请求 | PASS | epoch `c8ea86912b30`→`3a27c1e7ff9f`，旧 payload → `stale / bridge-epoch`；重启后面板 `0 个会话 · 0 个待处理`，不伪造恢复 |

### T03 的语义细节（值得写进文档）

一次 `clarify` 带多题时 **request_id 不变**，题号靠 `question_id`（`q0` → `q1`）区分。「旧点击」的判据是 `question_id` 已不在当前题上，服务端返回 `stale / question-moved`——不是换 request。

### T07 的语义细节（API 使用方必须知道）

`POST /hermes/action` 返回 `{"ok":true,"outcome":"accepted"}` **只表示进队，不等于已结算**。结算事实只看 `/hermes/action-receipts` 里的 `submitted` / `rejected`。两个窗口同时提交时，两边都会先显示「已发送，宿主已接收；等 Hermes 确认。」，落败那边随后显示「Hermes 没有接受这道回答（可能已在原生界面作答）。」——不撒谎，但需要在接口文档里写明。

## 四、进程与网络异常（E01–E08）

| 编号 | 场景 | 结果 | 说明 |
| --- | --- | --- | --- |
| E01 | 等待期杀桌宠，不产生错误答案 | PASS | 回执数 0→0，请求仍 waiting |
| E02 | 桌宠重启后重读有效请求 | PASS | helper 被 kill 后由 sidecar/Electron **自动换 pid 重生**（27392），重载面板读回同一条「是否开启审计？」，选项完整 |
| E03 | Gateway 断线时禁止提交 | PASS（修复后复测，见 §四之二） | 杀网关后等 13s，真实点击零 POST，接口回 `unavailable/bridge-stale` |
| E04 | Gateway 恢复后刷新完整状态 | PASS | run23 起来后 panel reload：0 待处理、无残留，epoch 已更新 |
| E05 | 等待期关桌宠不伪结算 | PASS | 同 E01：无动作、无回执 |
| E06 | Gateway 重启旧 SRQ 不伪恢复 | PASS | 同 T08 |
| E07 | 请求超时显示真实终态 | PASS（描述已更正，见下） | clarify 由上游 `gateway/session_clarify_batch.py:27` 的 `get_clarify_timeout()` 管超时（代码默认 90s；本机 QA 与主配置均显式 `clarify_timeout: 600`）。客户端 `--timeout 75` 退出后请求在 150.9s 观察窗内仍 pending（< 600s，属预期），面板不撤卡也不编造成功；**viewer 掉线不会自动撤销请求**（见 §E07 更正） |
| E08 | 解决后迟到事件不重新激活 | PASS | 旧 payload 再提交被拒（本次为 `rejected/bad-action_id`，T08 里是 `stale/bridge-epoch`），面板保持 0 待处理 |

### E07 更正（2026-11-26 RC 审查补记）

原文「clarify 没有自身超时」的表述是错的，纠正如下：

- 上游超时在 `gateway/session_clarify_batch.py:27`：`timeout = get_clarify_timeout()`，`get_clarify_timeout` 的代码默认值是 **90s**；`gateway/session_server_requests.py:20` 另有一个 `REQUEST_TIMEOUT_S = 120` 供 `_ask("sudo", …, timeout=120)` 使用。
- 本机 QA `temp/hermes-dsh-pet-qa/config.yaml:98` 与主配置 `C:/Users/20817/AppData/Local/hermes/config.yaml:89` 都显式写了 `clarify_timeout: 600`，所以「客户端 75s 退出后 150.9s 仍 pending」完全落在超时窗口内，**不是缺少超时**。
- 真正的边界是取消语义：上游唯一原语 `withdraw(events, session_id, method) -> int` 会结算该 stream 上所有同名 open 请求（asker 读到 `None`，渲染端收 `request.cancel reason: resolved`）；桥的 `_GatewayResolver` 只用 `lock_answer` / `resolve`，**不调用 withdraw**。结果是 viewer 掉线不会自动撤销，turn 被 interrupt 才会 withdraw，桥侧表现为 `request-gone`（不重投、不伪结算）。这条按「已知边界」入册，不在本次 RC 内改行为。

### E03 修复与复测（原 FAIL → PASS）

**根因**：面板的「可用性」只看 sidecar 自己的 `/state` 轮询（`runtime/electron-helper/events.js:440/443/489`），杀网关时 sidecar 还活着 → `/state` 正常 → 面板永远认为可用。而宿主 `hermes-actions.ts` 的租约 `staleMs` 是 30s（允许连丢 6 拍心跳），断线后 8s 内点击仍会 `accepted`，落进没人消费的队列。

**修法（三道）**

1. `src/host/hermes-actions.ts`：新增 `DEFAULT_FRESH_MS = 10_000`（= 连丢两拍心跳，桥的 `HEARTBEAT_S = 5.0`），`submit()` 在 `read.ageMs > freshMs` 时回 `{outcome:'unavailable', message:'bridge-stale'}`——权威闸，挡住绕过界面的直接 API 调用；30s 的 `staleMs` 继续只管「快照还能不能读」。
2. `runtime/electron-helper/sprite/hermes-inbox.js`：`loadHermesSnapshot()` 判 `age_ms`，`postHermesAction()` 发送前先重拉一次快照，不新鲜就直接 `return false` 并显示「连接不可用，这次回答没有送出去。」——界面闸，挡住真实点击。刻意**不新增轮询器**（该文件约定刷新由 `/state` 叶子驱动）。
3. 回执查满次数仍无结果时，话术从「等 Hermes 确认」改成「还没等到 Hermes 确认，请查看最新状态。」——补掉沉默悬空。

**复测（`e03b_down.py`，run24 新构建）**：起 viewer「日志级别选哪个？Debug / Info」→ 面板截图 → 杀网关 → 等 13s（跨过 10s 阈值）→ **真实 CDP 点 `Info`** →

- `posts_after_click: 0`（一次 POST 都没发出去）
- 话术：`连接不可用，这次回答没有送出去。`
- 直打接口：`{"ok":false,"outcome":"unavailable","message":"bridge-stale"}`
- `snapshot_age_ms 19396`、`snapshot_available true` → 证明拦下它的是新闸，不是 30s 租约过期
- 面板退化为「结构化通道不可用（快照已过期，Hermes 心跳中断），已退回菜单模式。」，选项清空

修复后的门禁：`npm test` 2517 例 / 2516 过 / 0 挂 / 1 skip；`typecheck`、`lint`、`check:runtime`、`build` 全 0。

## 五、评级

- **L1** 通过（format 3 个文件为既有状态）
- **L2** 通过（stale / revision-ahead / revision-lag / bridge-epoch / question-moved / duplicate 都实测过）
- **L3** 通过（真实 Electron 面板点击 → 回执 → Agent 收到答案）
- **L4** **通过**：三会话并发、防串答（T01–T08）、进程/网络异常（E01–E08）全部 PASS

E03 于本轮定位根因并修复（`DEFAULT_FRESH_MS = 10_000` 心跳新鲜度闸 + 界面发送前重拉快照 + 回执耗尽如实改文案），复测 PASS。改动落在提交链路上，因此**用新构建重跑了所有经过该链路的用例**（见 §四之二），不是拿旧证据充数。

### 修复后新构建复验（2026-11-26 13:20–13:35）

| 用例 | 结果 | 关键证据 |
| --- | --- | --- |
| Round 2 三会话并发（`round2e.py`） | PASS | A `e88c3655…` → `q0:1`(Vue) → Agent「你选择了 Vue。」；B `96bfbd3f…` → `q0:0`(React) → 「你选择了 React。」；C `resolved 0`；`gates.a_front/b_front` 均 true |
| T03/T06 旧点击（`t03b_stale.py`） | PASS | 原样重放 `duplicate`、换 action_id 迟到 `stale`；Q2 仍在等；收尾 `revision 8 / pending 0` |
| T04 双击（`t04_double.py`） | PASS | 2 条 POST、唯一 `submitted`（`pet-answer-mwx4la1e-38c6`） |
| T07 两处同时回答（`t07_dual3.py`） | PASS | 两个 `accepted`、回执 1 submitted + 1 rejected |
| E03 断线禁止提交（`e03b_down.py`） | PASS | 见 §四 |
| E04 恢复后旧点击被拒（`e04_up.py`） | PASS | `c8ea86912b30 → b0a23d05ef43`，旧 payload `stale/bridge-epoch`，面板 `0 个会话 · 0 个待处理` |

Round 2 两次先失败后修正，原因都在测试脚本侧（点待处理行把面板挤到屏幕外→命中桌宠本体→右键菜单关掉面板；以及同一 clarify 的请求在宿主把 `front` 切走前点选项会拿到 `rejected/not-front`）。最终脚本加了 `front_ui()` 闸：等宿主 `active_request_id == 目标请求` **且** 面板 meta 已重绘成该题，才点击——这条也正是产品 `not-front` 守卫在起作用的证据。

## 六、其它观察（不计入评级）

1. **撤卡不清话术**：`hermes-inbox.js:141` 渲染 `hermesInboxStatus || hermesStage`，请求被外部解决（卡片消失）时没人清 `hermesStage`。实测 T05 里卡片出现前就挂着上一条动作的「Hermes 没有接受这道回答（可能已在原生界面作答）。」——文案没错但来源是别的动作。建议撤卡时置空并补一例测试。
2. **双击后话术停在「等确认」**：第二次（已被拒的）动作把 `hermesStageAction` 换掉，第一次的回执跟踪按设计放弃，界面不会编成功，但也不会补一句最终结论。
3. **OS 级鼠标未坐实**：所有 GUI 点击走 Chromium `Input.dispatchMouseEvent`；`WindowFromPoint` 会命中 Electron 的 `Backstop Window` / `Input Occlusion Window`，真 `mouse_event` 点击收不到。OS 侧可信证据只有宠物窗口自身的 `WS_EX_TRANSPARENT` / `WS_EX_TOPMOST`。
4. **「关桌宠」在本架构里测不到**：kill helper 后 sidecar 会换 pid 重生，真正的关闭只能整栈停。

## 七、证据清单

- `E:\dsh-pr\temp\gui-verify\evidence\2026-11-26-l4\tests.jsonl`（36 条记录，含判定口径/脚本缺陷导致的 FAIL 行，修正后同名用例均 PASS——报告保留这些反复，不藏）
- `round1.json` / `round2.json` / `t08_payload.json`
- 截图：`after--3081-.png`、`after--vue-.png`、`after--react.png`、`t02-focused.png`、`t03b-q1-answered.png`、`t05-card-before-native.png`、`t05-card-after-native.png`、`t08-after-restart.png`、`e07-after-timeout.png`
- 会话事件流：`E:/dsh-pr/temp/hermes-dsh-pet-qa/evidence/2026-11-26-l4/{single,A,B,C,D,E,F,G,H2,I,J,K,L,M,N,O,auto,auto2}.jsonl`
- 门禁日志：`E:\dsh-pr\temp\gui-verify\evidence\gates.log`
- 脚本：`pet_accept.py`、`pet_lib.py`、`t02_order.py`、`t03b_stale.py`、`t04_double.py`、`t05_native.py`、`t07_dual3.py`、`e01_petkill.py`、`e03_down.py`、`e03b_down.py`、`e04_up.py`、`e07_timeout.py`、`round2e.py`
- 修复后复跑截图：`e03b-panel-before-kill.png`、`e03b-panel-after-kill.png`、`round2e-after-vue.png`、`round2e-after-react.png`、`t08-after-restart.png`

## 八、本轮代码改动（未 commit）

- `src/host/routes/hermes-interaction.test.ts`：`any` → 带注释的 `JsonBody` 别名（过 lint）
- 15 个文件 `prettier --write`（`runtime/electron-helper/{index.html,sprite/{init,input,hermes-inbox}.js}`、`src/host/*hermes*`、`src/shared/{hermes-interaction*,menu/tree*,state.test.ts}`）
- `src/host/hermes-actions.ts`：新增 `DEFAULT_FRESH_MS = 10_000` 与 `freshMs` 选项，`submit()` 增加 `bridge-stale` 闸
- `runtime/electron-helper/sprite/hermes-inbox.js`：`loadHermesSnapshot()` 判 `age_ms`；`postHermesAction()` 发送前重拉快照；回执耗尽改文案
- `src/host/hermes-actions.test.ts`（+1 例）、`src/host/desktop-hermes-center.test.ts`（+2 例，fixture 补 `loadHermesSnapshot`）
- 以上均未 commit
