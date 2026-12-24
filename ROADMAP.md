# Bridge 2.0 路线图

Bridge 2.0 的服务和 WinUI 3 管理面板均用 Rust 实现。仅个人微信渠道保留上游 Python SDK。模型继续使用本机 CLI，业务技能独立维护。旧版用于核对业务流程、数据与迁移结果。遇到更简单的方案，可以更换内部结构、配置和交互，无需逐项复刻旧版。

**2026-12-22 当前阶段**　生产使用 Python 1.2，2.0 接管服务已停止。本轮只开发 WinUI 3 面板及其配置对象，使用独立的 2.0 配置核对界面和保存结果。后续再改收发、模型调度和投递逻辑。

**验收目标**　先用 [1.1 离线样本](tests/fixtures/v1.1/sample.yaml)核对旧账号、会话及读取进度，再用独立账号实测。面板应能清楚展示消息从哪里进入、从哪里回复、关联哪个会话。

## 程序与界面

`rust/` 下的一个 Cargo 包构建服务和面板。二者复用同一份配置、路由和模板代码。下表列出完整版本的职责。

| 入口 | 职责 |
| --- | --- |
| `bridge.exe` | 本地检查与回放使用 `check`、`preview`、`replay`。独立试验使用 `pair`、`bind-wechat`、`trial`。正式版再接入简报和服务管理。 |
| `bridge-ui.exe` | WinUI 3 面板。查看来源和会话、编辑模板和角色，再逐步接入渠道设置与服务控制。 |

面板沿用本地文件和进程控制，复用 `briefings/request`。服务提供渠道状态，面板分别显示进程是否运行及各账号是否连通。

### 个人微信沿用上游 SDK

开发时按本机 [wechatauto-replica](https://pypi.org/project/wechatauto-replica/) 1.3.0.12 核对接口。跟随上游发布升级，优先调用公开接口，避免在 Bridge 内维护 SDK 的副本或 Rust 移植版。

- **Python 进程**按需启动，使用上游 `WeChatDB` 查询联系人和群，`db.Listener` 按来源监听并独占 `listener-watermark.json`，`MediaDownloader` 读取缓存附件。窗口操作继续使用 SDK 的 UI 自动化与 OCR。
- **Rust 服务**配置监听来源、处理消息、管理模型会话和回复出口。通过子进程标准输入输出逐行交换 JSON，附件传本机路径，诊断写入标准错误。个人微信停用时 iLink 独立运行。
- **Bridge 适配**保留只读、来图才查窗、资料暂存与提交前复查。文件先交给上游，只有未成功读取的 74 型卡片才按普通文件卡片适配。上游补齐后以同一组样本验证并删除兼容逻辑。

### 本轮 · 面板配置对象

| 对象 | 配置归属 |
| --- | --- |
| `ChannelType` | 「渠道接入」管理 `ILink`、`WeChatBot`、`WeComBot` 的全局配置。同一类型的渠道共用 `read_only` 等属性。 |
| `Contact` | 「来源与会话」按联系人展示名称、头像和渠道列表。个人和群聊均可关联多个渠道。每日简报是独立任务，单列管理。 |
| `Channel` | 一条具体聊天入口。通过 `channel_type` 引用全局配置，接入后用唯一的 `channel_id` 定位平台、账号与聊天。分别保存独立会话、并入目标、回复目标及通知和抄送开关。 |

[面板对象](rust/src/bin/bridge-ui/model.rs)由[配置读写层](rust/src/bin/bridge-ui/settings.rs)映射到现有 YAML。个人与群聊分开按归属分组。配置里的 `channel_id` 对应具体聊天入口 `sources[].id`，与模板中表示接入账号的 `channel.id` 分开。独立会话的启用状态、角色和基础指令归入 `SessionSettings`，会话 ID 直接按聊天入口查阅 `state`。

接入或绑定区按平台显示。所有聊天渠道共用「会话与回复」和基础指令编辑区，控件根据渠道能力和当前设置显示。

- 开启独立聊天时隐藏「消息并入其他渠道」及其子项，保留原目标。展开独立聊天查看会话 ID 和回复设置。已启用但尚未创建会话时单独提示。
- 关闭独立聊天后，支持并入的渠道显示并入开关。开启并入后，目标下拉框仅列出同一联系人的可用渠道。调整并入目标不改变回复出口。
- 通知和抄送独立设置。只读渠道禁用向本渠道发送的开关，统一提示「此渠道目前为只读」。
- 「Codex 回复到此渠道」由 `reply_target == channel_id` 推导。可发送渠道默认原路回复，私聊可改选同一联系人的其他可发送渠道。并入目标与回复目标分别保存。iLink 与企微的新出口先在面板预设，实际投递随统一发送接入。

### 后续 · 消息链路

当前 [Trial](rust/src/trial.rs) 仍负责接收、调用模型和投递。后续将它保留为测试入口，由 `Service` 调度正式流程。路由规则归入 `Channel` 和 `Contact`，无需独立的 Router 服务。

1. **接收**　各平台的 `ChannelAdapter` 维护登录、监听和通信上下文，将发送者、文字、引用和附件统一为 `Message`，调用 `receive(channel_id, message)`。
2. **归属**　`Service` 调用 `Channel.input_target()`。独立聊天进入本渠道的 `Session`，并入资料进入目标会话的 `pending_materials`，两项均关闭时忽略聊天输入。
3. **处理**　本地指令由 `Service` 直接处理。`Session` 暂存附件与群聊背景，收到用户请求时固定本批资料。`templates` 展开 `request`、`material`、`group_message`，按出现顺序编号图片。`AgentBackend` 将 `AgentRequest` 交给 Codex 或 OpenCode，返回进度、`AgentResponse` 或错误。同一会话同时只执行一轮。
4. **投递**　`delivery` 解析结果并生成投递计划。`reply(channel_id, message)` 按发起请求的 `Channel.reply_target()` 回复。`cc(contact, message)` 和 `notify(contact, message)` 经 `Contact.notification_targets()` 投递到该联系人所有可发送且已开启通知的渠道。
5. **发送**　所有出口统一调用 `send(channel_id, message)`。对应的 `ChannelAdapter` 转换平台格式、实际发送并返回回执。更换出口不移动模型会话。

`state` 维护会话绑定、iLink 游标和本地记录。`briefing` 读取固定快照，独立生成报告并按接收组指定的出口抄送。待提交资料与问答保留在内存，不增加持久化消息队列。

### Rust + WinUI 3

参考 OneDrive 设置的布局，优先采用 WinUI 3 原生控件和主题资源。用 TitleBar 显示应用图标和标题，窗口按钮与拖动行为交给系统。左侧 NavigationView 在常用宽度显示图标和文字，窄窗可折叠。相关设置放在浅描边卡片内，随系统主题变化。

首选微软 [windows-reactor](https://docs.rs/windows-reactor/0.101.0/windows_reactor/) 声明式构建原生 WinUI 3 界面。界面状态、布局和回调直接使用 Rust，沿用 Cargo，无需 C# 项目。Reactor 仍处于预览阶段，锁定依赖版本。开发机优先使用已安装的 Windows App Runtime，发布前再决定是否随程序分发运行时。

先验证「来源与会话」的长 ID、筛选和选择，再验证「提示词与消息」的中文多行编辑、变量校验及保存。切换主题、缩放、跨屏拖动列入真机验收。`bridge-panel.exe` 是现有 Win32 只读对照，WinUI 3 满足上述需求后移除，避免长期维护两套界面。

| 页面 | 关键交互 |
| --- | --- |
| 运行概览 | 优先展示服务、模型和渠道状态，提供启停操作、会话管理和常用目录。底部进入运行日志。 |
| 来源与会话 | 可按名称、角色、入口、出口或会话 ID 搜索。选中联系人后切换、添加或删除渠道，在对应渠道扫码或绑定。 |
| 渠道接入 | 依次管理 iLink、个人微信 Bot、企业微信 Bot 的共享设置。企微凭据留在企微区域。 |
| 提示词与消息、模型与角色 | 对话、提示词、菜单分组。统一多行编辑和预览，公共协议与首次问候可编辑。Ctrl+K 搜索提示词。模型下拉按当前后端枚举。 |
| 每日简报、运行日志 | 在每日简报页选择接收组，按出口抄送。简报有独立会话，不收聊天输入。手动生成、查看最近报告。日志支持筛选、暂停、手动刷新和中文/原文切换。 |

底部只用一行展示修改状态、重新加载、保存配置和保存并重启。Ctrl+S 保存。问号悬停立即显示，移开收起。按 100%、150%、200% 缩放及跨屏拖动验收，检查中文输入法、键盘焦点、长 ID 和按钮遮挡。

## 开发顺序与验收

**独立账号实测**　用一个 iLink 账号发送文字请求，确认 Codex 只收到一次、原私聊收到结果。追问后重启测试程序，核对会话和游标。再用两个测试账号交错收发文件和图片，检查个人微信私聊资料归属、群聊回复出口与重启续读。试验独立保存登录、工作目录和状态，生产服务继续运行。区分模拟验证、实测和待验项。

**12 月 21 日进度**　[独立试验入口](rust/README.md#独立账号实测)支持多个 iLink 账号并行轮询、同一 Codex 进程分会话处理。每个账号分别保存游标、登录、引用和工作目录。回环测试覆盖逆序回复、单账号失败、重启恢复、原生图片输入、文件和图片回传。单件 500 MiB 已在本地验证。试验先提交读取进度，处理中途退出不会重放。

[个人微信只读子进程](rust/python/wechat_listener.py)显式启用。私聊资料暂存至绑定入口，群请求使用群会话，提交前复查本批的微信图片和 74 型文件卡片。当前只读 SDK 本地可取得的版本。真实扫码、模型调用、平台投递、微信重启续读和窗口唤回待验。

[WinUI 3 编辑器](rust/src/bin/bridge-ui.rs)支持来源搜索、模板和角色编辑。「提示词」页使用一个全局开关控制模板中的空 JSON 字段及空对象，默认开启。私聊、群聊、会话信息与消息拼接共用一条规则。实际中文输入、缩放和跨屏待验。

| 阶段 | 交付及通过条件 | 业务参考 |
| --- | --- | --- |
| 1 · 离线原型 | 实现 `check`、离线回放、只读来源页和模板页。读取下方样本，展示四个来源、一个绑定，退出后所有文件不变。 | [配置](agent_bridge/relay/settings.py)、[面板](tests/test_relay_panel.py) |
| 2 · 首条完整链路 | iLink 文本进入，Codex 新建或恢复会话，回复原账号。再覆盖补充、中断、`/new`、`/bind`、附件和抄送引用。先用模拟渠道与模型验证收发次数。 | [首次问候](tests/test_relay_ilink_welcome.py)、[中途补充](tests/test_relay_steer.py)、[抄送](tests/test_relay_cc.py) |
| 3 · 接入上游 SDK | 验证 Python 进程传递消息和附件路径、重启续读，停用后其他渠道仍可用。用合成凭据验证当前 Windows 用户下的 iLink 登录数据双向读写。 | [读取](tests/test_wechat_database.py)、[附件](tests/test_relay_media.py)、[窗口](tests/test_relay_wechat_window_sdk.py) |
| 4 · 其余渠道与面板 | 接入企微私聊与群引用、个人微信转入与群巡检、OpenCode、简报和连接告警。企微群只接收 @，一群一对话。完成面板编辑、热更新和重启，记录切换后端前后的状态差异。 | [企微](tests/test_relay_aibot.py)、[OpenCode](tests/test_opencode.py)、[简报](tests/test_relay_daily.py)、[热更新](tests/test_relay_reload.py) |
| 5 · 试运行与回退 | 用一份测试数据演练从当前部署版切换到 2.0 后再退回，核对登录、游标、会话、未总结记录和发送次数。只启用 iLink 和企微时无需 Python 和 Qt。启用个人微信时增加 Python 与上游 SDK。 | [后端绑定](tests/test_relay_backend_bindings.py)、[启动入口](agent_bridge/relay/__main__.py) |

### 最早要验证的依赖

- **个人微信。** 首次监听跳过历史，重启沿用 `listener-watermark.json`。私聊按渠道设置独立处理或并入资料，提交前复查原图、普通图、缩略图。来图才查对应窗口，按备注或昵称全字匹配，必要时用 Ctrl+Alt+W 唤回已登录窗口。保留 [`--pending` 诊断](agent_bridge/relay/wechat_windows.py)并同步更新配套运维技能。
- **模型。** Codex 经 [app-server 标准输入输出](https://developers.openai.com/codex/app-server/)连接，验证项目归属、会话占用、恢复、归档、原生图片和流式事件。OpenCode 沿用[本机 v2 API](https://opencode.ai/docs/build/api/)与事件流，按会话分发进度与取消。两个后端都验证同一来源的中途补充、不同来源互不串话。
- **消息。** 企微和 iLink 先对照现有协议测试。私聊附件等文字指令再提交，最后一件到达 10 秒后只提醒一次。iLink 单件上限 500 MiB，企微 30 MiB。同一回复仅跳过已发成功的同哈希图片。HTTP 200 仍检查业务码，保留脱敏错误。连接断开恢复监听，业务发送失败或结果未知时记录并停止，由人重新触发。

## 兼容与回退

1. 配置路径相对 YAML 所在目录解析。保持 `state_dir` 和账号隔离。新增来源、改名和改出口可热更新。其他修改先校验，再按需重启。
2. 两版对同一 `relay.lock` 的首字节互斥，双向测试第二个进程无法开始监听。升级前等正在进行的任务和内存暂存资料处理完毕。面板、登录启动项和服务一起切换，保留原配置路径。
3. 升级或同后端重启保留绑定。切换 Codex / OpenCode 时才全量重置，尝试归档后清除来源、固定会话、窗口运维和简报的会话 ID。保留渠道绑定、提示词、历史和简报进度。
4. iLink 统一使用 `ilink/accounts/<id>/`，保留 `login.dpapi`、`cursor.json` 与 `references.json` 的业务数据。已取消的默认账号布局无需恢复。已有登录不重复触发首次问候。回退前先停掉 2.0，核对当前部署版能识别最新游标和会话。
5. 简报生成前固定快照。报告落盘成功后仅移除本批本地记录和临时快照、范围文件，推送失败不回滚。生成失败或取消保留本批，新消息留给下次。额外日志只读。沿用[现有项目约定](AGENTS.md)。

## 首个离线验收样本

[样本目录](tests/fixtures/v1.1)全部使用虚构数据，状态由 1.1 写出。将目录复制到临时位置，测试进程为 `BRIDGE_FIXTURE_BOT_ID` 和 `BRIDGE_FIXTURE_BOT_SECRET` 设置虚构值，只执行配置检查和离线读取。先由 1.1 读回，再用 Rust 对照以下结果。

| 检查 | 预期 |
| --- | --- |
| 来源 | `wxid_fixture_peer` 的资料转给 `ilink:demo:peer`。`wecom:peer` 的回复发回原会话。`10001@chatroom` 经 `/ai` 触发并发往 `wecom:fixture_ops`。 |
| 会话 | 缺少 `backend` 时使用 Codex。只有 `ilink:demo:peer` 绑定 `thread-demo`，显示名称可解析出“样例甲”。 |
| 登录状态 | 模拟账号 `demo`，Bot ID 为 `demo-bot`，游标为 `page-7`。无首次问候标记。样本未包含登录文件。 |
| 引用 | 联系人 `peer` 引用 `18446744073709551615`，数字和十进制字符串均命中“来自测试群的抄送”。换联系人后不命中。 |

[1.1 引用键](agent_bridge/relay/ilink.py)按账号、Bot ID、联系人、十进制消息 ID 四个字符串组成的数组计算 SHA-256。保留 Python `json.dumps` 的默认分隔空格与转义。直接用紧凑 JSON 会使旧引用失效。

## SDK 升级验证

先在开发环境安装候选版本，运行[消息监听](tests/test_wechat_database.py)、[文件卡片和合并转发](tests/test_relay_media.py)、[个人微信转入](tests/test_relay_personal_ilink.py)、[窗口操作](tests/test_relay_wechat_window_sdk.py)测试。用测试账号复查真实图片、跨桌面开窗和重启后的接收进度，再决定生产升级。

1.1 的 [Service.run](agent_bridge/relay/service.py) 会先导入微信监听器，缺少 SDK 时其他渠道也无法启动。上述按渠道隔离是 2.0 的验收目标。

[Rust 窗口枚举示例](rust/examples/wechat-window-check.rs)只供比对现有窗口，保留在 `examples/`，不随服务发布。可从仓库根目录运行 `cargo run --manifest-path rust/Cargo.toml --example wechat-window-check`。
