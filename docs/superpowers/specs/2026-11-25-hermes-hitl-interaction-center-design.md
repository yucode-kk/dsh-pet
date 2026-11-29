# Hermes HITL Interaction Center 设计说明

日期：2026-11-25

## 意图

在 DSH Pet 的 Electron 桌面 Helper 中提供一个轻量的 Hermes 人机协作面板，让用户不必反复打开右键菜单，也能查看当前可回答的 clarify 选项并切换其他待处理会话。

## 目标

- 在桌宠右键菜单中提供「Hermes 提问中心」入口；只有检测到 Hermes 菜单项时才显示。
- 面板分开展示当前请求的可选答案，以及其他会话的待处理入口。
- 点击选项或会话时复用现有 `POST /menu/click` 事件通道。
- 面板随 `/state` 的 `sections.menu` 快照更新，不另起轮询器。
- 面板关闭后恢复桌宠原有点击穿透与气泡行为。

## 非目标与安全边界

- 不修改 Hermes 核心源码，也不改变 `HumanInputBridge` 的请求队列、owner generation、FIFO 或答案提交逻辑。
- 不通过桌宠处理 sudo、secret、approval 或开放式文本问题；这些仍在 Hermes 原生界面处理。
- 不读取、缓存或传输密码、密钥、token 等凭据。
- 不新增 HTTP 服务、端口、依赖或持久化存储。
- 不改造 Telegram/QQ 等消息平台的 clarify 通道。

## 现状与约束

Hermes 的 `HumanInputBridge` 已将可回答的 clarify 选项注册为 `Hermes 提问·<generation>` owner，将其他待处理会话注册为 `Hermes 待处理` owner。DSH Pet 已通过 `/state` 同步菜单快照到 Electron Helper 的 `menuItems`，并通过 `POST /menu/click` 上报点击；Python 桥通过 `GET /menu/events` 消费点击。

`readMenuItems` 已把网络快照规范化为 `{ owner, label }`。因此，面板只需在客户端分组这些菜单项，提交时调用原有点击端点即可。

## 方案比较

1. **桌面 Helper 内嵌面板（采用）**：复用 `menuItems`、`/menu/click`、现有气泡槽和点击穿透控制。改动集中在 Electron Helper 与 shared menu helper，无新服务和依赖，且保留现有 owner 防迟到点击机制。
2. **新增 Python/TypeScript HTTP 数据 API**：可以展示 `inbox()` 的完整 request/session 元数据，但需要新增数据同步协议、路由、认证边界和双向状态管理，超出当前轻量面板所需。
3. **独立浏览器/桌面窗口**：可以提供更完整的管理体验，但引入新窗口、生命周期与焦点管理，且与现有单窗 DOM 面板架构重复。

按当前目标与既有通道，方案 1 是最小且完整的实现。

## 交互设计

- 从桌宠右键菜单打开面板。
- 「当前可回答」区域展示 `Hermes 提问·<generation>` owner 下的选项。
- 「其他待处理会话」区域展示 `Hermes 待处理` owner 下的标签。
- 点击任一条目，向现有 `/menu/click` 发送相同的 owner、label、pet 字段；请求真正是否仍有效由 Python 桥的现有 generation 与队列逻辑裁定。
- 菜单快照更新时刷新已打开的面板；条目消失时显示空状态，不保留陈旧按钮。
- 关闭按钮收起面板；面板只处理可点选的 clarify。

## 实现范围

预计修改：
- `dsh-pet/src/shared/menu/tree.ts` 与对应测试：增加 Hermes 菜单项分组的纯函数。
- `dsh-pet/src/shared/menu.ts`：导出该函数供 shared-core 使用。
- `dsh-pet/runtime/electron-helper/sprite/hermes-inbox.js`：新增面板挂载、刷新、点击与关闭逻辑。
- `dsh-pet/runtime/electron-helper/sprite/menu.js`：增加条件式菜单入口与动作派发。
- `dsh-pet/runtime/electron-helper/sprite/init.js`、`input.js`、`bubble.js`、`events.js`：接入面板生命周期、点击穿透守卫和菜单快照刷新。
- `dsh-pet/runtime/electron-helper/index.html`：加载新脚本。
- 如测试设计需要，在现有 shared menu 测试中补充纯函数行为测试。

不修改 `hermes/hermes_adapter/human_input.py`、Hermes 核心或依赖清单。

## 验收标准

- 有 Hermes 菜单项时显示入口，无 Hermes 菜单项时不显示入口。
- 当前 clarify 选项和其他待处理会话被正确分组，非 Hermes 菜单项被忽略。
- 点击面板选项与点击原菜单产生相同的 `/menu/click` payload。
- 菜单快照变化能更新打开的面板；过期项不被继续展示。
- 面板打开期间可正常点击，关闭后恢复原有穿透行为。
- 相关单测、项目门禁与构建通过。
