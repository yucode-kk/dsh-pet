# Hermes HITL Interaction Center Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 Electron 桌宠中增加一个轻量 Hermes clarify Interaction Center，复用现有菜单快照和点击事件通道。

**Architecture:** 在 shared menu 层提供纯分组函数并用现有 TypeScript 测试覆盖；Electron Helper 新增内嵌面板，消费 `menuItems` 并通过现有 `/menu/click` 提交动作。菜单快照变化时就地刷新，不新增轮询器、服务或依赖。

**Tech Stack:** TypeScript、Electron Helper 原生 JavaScript、Node test runner、现有 DSH Pet shared menu 与 HTTP menu routes。

**Spec:** [2026-11-25-hermes-hitl-interaction-center-design.md](../specs/2026-11-25-hermes-hitl-interaction-center-design.md)

## Global Constraints

- 只处理 `Hermes 提问·<generation>` 与 `Hermes 待处理` 两类菜单 owner。
- 点击仍走 `POST /menu/click`，不得绕过 Python 桥或伪造答案。
- 不处理 sudo、secret、approval、开放式文本问题或消息平台 clarify。
- 不新增依赖、HTTP 服务、端口、持久化或 Hermes 核心改动。
- 保留现有点击穿透、窗口生命周期、菜单 owner generation 语义。
- 不执行 Git 提交或推送；用户明确要求不提交。
- 保留现有未跟踪文件 `docs/top.md`。

## Review Focus

- owner 分组必须严格匹配，不能误收其他第三方菜单。
- 面板点击必须使用现有 owner/label/pet payload，且不能把 label 截断后提交。
- 面板开关与关闭必须正确恢复点击穿透；面板开着时普通气泡渲染不得覆盖面板。
- `sections.menu` 更新应刷新面板，不应新增高频定时器。
- 面板不得呈现或处理敏感凭据请求。

## Files

- `src/shared/menu/tree.ts`: 增加 Hermes 菜单项分组纯函数。
- `src/shared/menu/tree.test.ts`: 对 owner 分组、顺序与无关菜单过滤写单测。
- `src/shared/menu.ts`: 导出分组函数。
- `runtime/electron-helper/sprite/hermes-inbox.js`: 面板 DOM、分组展示、点击提交、刷新与关闭。
- `runtime/electron-helper/sprite/menu.js`: 条件式入口和动作分发。
- `runtime/electron-helper/sprite/init.js`: 初始化面板状态并接入窗口事件守卫。
- `runtime/electron-helper/sprite/input.js`: 面板打开时保持交互。
- `runtime/electron-helper/sprite/bubble.js`: 面板打开时避免普通气泡覆盖面板。
- `runtime/electron-helper/events.js`: 新菜单快照到达时刷新面板。
- `runtime/electron-helper/index.html`: 加载新 Helper 脚本。

## Tasks

### Task 1 — Hermes 菜单项分组函数

**Interfaces:** 输入为 `MenuMoreItem[]`，输出为 inbox 与 active question 两组；不改变原数组和元素。

- [ ] 在 `src/shared/menu/tree.test.ts` 写失败测试：严格识别 `Hermes 待处理`、`Hermes 提问·<generation>`，保留各组原顺序并忽略无关 owner。
- [ ] 运行目标测试，确认因分组函数不存在而失败。
- [ ] 在 `src/shared/menu/tree.ts` 实现最小纯函数，并在 `src/shared/menu.ts` 导出。
- [ ] 运行目标测试，确认通过。
- [ ] 运行 shared menu 相关测试。

### Task 2 — Electron Helper 面板渲染与动作

**Interfaces:** 面板接收当前 `PetSprite` 实例和 `menuItems`；点击回调通过现有 `S.postAction(BASE + '/menu/click', payload)` 提交。

- [ ] 在 Helper 新脚本中实现面板渲染，分别展示当前选项与其他待处理会话。
- [ ] 添加关闭按钮、空状态和点击中状态；点击提交完整 owner/label/pet。
- [ ] 以可测试的纯函数或最小 DOM 测试覆盖面板分组与点击 payload。
- [ ] 运行新增测试，确认通过。

### Task 3 — 菜单入口、生命周期与实时刷新

**Interfaces:** 菜单快照由 `events.js` 的 `applyMenuLeaf` 写入 `sprite.menuItems`；Helper 面板通过实例方法刷新。

- [ ] 在 `menu.js` 仅当存在 Hermes owner 时显示「Hermes 提问中心」入口，并派发打开/关闭动作。
- [ ] 在 `init.js` 初始化面板状态；在 `input.js`、`bubble.js` 与窗口事件中接入交互守卫。
- [ ] 在 `events.js` 的菜单快照更新后刷新打开的面板。
- [ ] 在 `index.html` 加载新脚本，顺序放在 `sprite/menu.js` 后、`events.js` 前。
- [ ] 运行相关测试并检查 Helper 脚本语法与加载顺序。

### Task 4 — 全量验证与变更审查

- [ ] 在 `dsh-pet/` 运行 `npm run typecheck`。
- [ ] 运行 `npm run lint`、`npm run format:check`、`npm run check:cycles`、`npm run check:runtime`、`npm run check:openapi`。
- [ ] 运行 `npm test` 与 `npm run build`。
- [ ] 用工作区变更审查确认只修改本计划范围文件，且 `docs/top.md` 保持原样。
- [ ] 不提交 Git；报告所有未通过或未运行的门禁。
