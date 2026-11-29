# 多会话 Interaction Center v2 — 设计与验收规范

日期：2026-11-25。现有 MVP 设计：`2026-11-25-hermes-hitl-interaction-center-design.md`。

## 范围

把已实现的菜单型面板升级为完整的单 Gateway、多 Session 的 Interaction Center。保留 Python HumanInputBridge、_GatewayResolver、原生 Hermes 界面和右键菜单兼容路径。支持 Clarify 单选、多题逐题、原生先答、手动切换、前台保护、会话状态及固定前台；sudo/secret/approval/开放题/真正多选继续明确为原生处理或未支持。跨独立 Gateway/Profile 聚合不在本版本承诺范围，但身份字段预留。不得将后台菜单数量冒充全部待处理数量。

## 关键决策

1. 先修复旧菜单安全性。每个问题或菜单映射变化产生新的 owner（含进程 epoch + 单调序号），Inbox 映射变化也换代。旧 owner 立即失效；快照内的映射不能被新映射替换后再用于旧点击。Gateway 请求解析失败、歧义、已结束或原生抢先结算时一律拒绝，不自动重试。不得把本地点击送达当成 Gateway 确认。
2. 结构化状态不放到公开 /state：当前 standalone request-security.ts 的 publicRead 对普通插件 GET 路径默认放行。使用现有认证保护的同一宿主 HTTP 服务，新增 /hermes/snapshot、/hermes/action、/hermes/actions；在 /state 仅发布不含会话、问题、答案、令牌的变化信号，Renderer 按变化获取私有快照。不新建端口、服务、轮询循环或依赖。认证不能打通时停在菜单兼容模式，禁止放开鉴权。
3. Python 桥为唯一请求及前台调度权威；宿主保存内存快照和有界 action 邮箱，不结算 Hermes 请求。所有写操作沿现有后台线程串行化，绑定 bridge_epoch/profile_id/session_id/request_id/question_id/revision/option_id。只在当前有效的 active 问题接收 answer；选择权在 Python 映射，客户端不传答案原文。focus 仅改变当前展示，不作答。明确用户点击才允许切换；后台事件只更新统计。
4. 状态不持久化、不记录敏感 prompt、密钥、密码、原始对话、工具参数。只传必要的普通 Clarify 题面和选项；有疑似敏感字段时降级原生提示。仅保存有界、会话期的状态。可展示已观察到的会话，不声称发现所有历史会话。
5. 区分宿主送达、桥提交、Gateway 确认与超时/未知；断线禁用作答，重连必须重新读取完整快照。Electron 重启而 Gateway 仍活着时恢复有效请求；Gateway 重启旧请求失效，不伪造恢复。action 不自动重试，原生始终可用。
6. 使用现有 Electron 窗口和现有长轮询；面板内呈现当前题面、全部可见待处理请求（超容量时明确总数与截断/分页）、已观察会话状态、固定会话和清晰原生处理标记。普通后台事件不得改写前台显示；固定会话不压制 HITL。
7. 运行时验证必须确认实际启动的是本次本地构建，而非 sidecar.py 锁定的 dsh-pet@0.4.7。QA 用独立 HERMES_HOME、3082、隔离平台凭据；真实 3081 不动，不连任何真实机器人。发布时再单独确定版本/锁文件策略，不擅自 publish。
8. 不改 Hermes 核心，不重构已验证桥，不 Git add/commit/push，不覆盖 docs/top.md。全部验证区分隔离单测、工作区测试、真实 Gateway/API、真实 Electron GUI。
