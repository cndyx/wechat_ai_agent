# Bridge 2.0 路线图

Bridge 2.0 的服务和 WinUI 3 管理面板均用 Rust 实现，仅个人微信渠道通过独立 Python 子进程沿用上游 SDK。模型继续使用本机 CLI（Codex / OpenCode），业务技能独立维护。遇到更简洁的设计时直接采用 2.0 新结构，不再背负 1.x 历史包袱。

**2026-12-25 当前阶段**　已完成 2.0 领域模型、纯模板引擎、虚拟会话模型与原生 WinUI 3 管理面板重构（配置文件统一为 `bridge.yaml` + `templates.yaml`，已移除旧 Win32 `bridge-panel` 与旧多接收组简报模块）。下一阶段将升级正式运行主循环、虚拟会话调度器与真机端到端验收。

## 程序与界面

`rust/` 下单个 Cargo 包构建服务与面板，共享同一套配置、路由与模板代码：

| 入口 | 职责 |
| --- | --- |
| `bridge.exe` | 离线校验与回放（`check`、`preview`、`replay`、`defaults`），独立试验（`pair`、`bind-wechat`、`trial`），后续演进为正式常驻服务与虚拟会话调度器。 |
| `bridge-ui.exe` | 原生 WinUI 3 管理面板，负责渠道接入、联系人与虚拟会话管理、模型与额度查询、模板与预设角色编辑、服务控制与日志查看。 |

### 个人微信沿用上游 SDK

开发时按本机 [wechatauto-replica](https://pypi.org/project/wechatauto-replica/) 核对接口，优先调用公开接口，不在 Bridge 内维护 SDK 副本：

- **Python 进程**按需启动，读取联系人与群聊列表、监听新消息并维护 `listener-watermark.json`、下载缓存附件；个人微信停用时 iLink 独立运行。
- **Rust 服务**通过子进程标准输入输出逐行交换 JSON，附件传递本机路径，诊断写标准错误；保持只读、资料暂存与提交前复查。

## 已完成 · 2.0 领域模型、模板引擎与 WinUI 3 面板

### 领域模型（`rust/src/model.rs` & `config.rs`）

- **`Platform`**：统一定义 `ilink`、`wechat`、`wecom` 的读写能力、资料并入与单条文本字节上限（iLink 6000 字节；企微 1800 字节）。
- **共享 Bot 与一对一渠道分离**：`wechat: WeChatConfig`（本机微信小号、二维码名片、群聊规则）与 `wecom: WeComConfig` 管理一对多共享机器人；一对一扫码配对的 iLink 渠道归属各自 `Contact`。
- **`Contact` → 独占 `Channel`**：个人和群聊统一由 `Contact` 组织，渠道分别保存独立会话（`SessionConfig`）、私聊资料并入（`merge_enabled` / `merge_into`）、回复目标（`reply_to`）及通知/抄送开关（`notifications`）；未接入草稿留在 `pending_channels`。
- **`VirtualChannel`（系统虚拟会话）**：替代旧版 `BriefingConfig` 与多接收组设计，内置 `virtual:briefing`（每日简报）与 `virtual:self-ops`（Bridge 自我运维），支持自定义图标、不同触发器（`Manual` / `Daily` / `Health`）、单人抄送对象 `cc_to` 与独立 `SessionConfig`。虚拟会话无入站回复目标，有意义的结果统一走 `cc_message` 抄送单人（支持引用追问），`[[NO_REPLY]]` 静默无输出。
- **严格 Schema**：全部 2.0 配置结构启用 `#[serde(deny_unknown_fields)]`，配置与 `templates.yaml` 分离保存。

### 纯模板引擎与输入输出规范（`rust/src/templates/` & `prompt.rs` & `service.rs`）

- **单一真相源**：39 条默认模板（用户消息 11 · 模型提示词 16 · 自助菜单 12）与变量元数据集中在 `defaults.yaml`，`templates/` 对业务模型零依赖。
- **统一单遍替换**：`engine.rs` 提供模板严格校验渲染与 `expand_known_tokens`（供会话 `base_instructions` 复用，未知 `<...>` 原样透传）；业务层通过只读受控 `Scope` 解析字段。
- **分节与附件输出**：对外模板支持 `<message.split>` 在变量替换前切分为多条独立消息，并统一通过 `OutboundPart::{Text, Attachment}` 在声明位置发送 `<wechat_bot.qr>` 及静态 `[[FILE:本地路径]]`；支持按来源自动匹配的 `<contact.icon>`。
- **原生单层 JSON 媒体输入**：语音转写、文件、图片占位、读取失败及个微结构化消息均组装为单层 JSON 对象（零双重转义），同时保持纯文本消息为普通字符串；`omit_empty_json` 全局开关默认开启。

### 原生 WinUI 3 管理面板（`rust/src/bin/bridge-ui/`）

基于 [windows-reactor](https://docs.rs/windows-reactor/0.101.0/windows-reactor/) 构建，采用 Windows 11 原生设置页风格：

| 页面 | 职责与核心交互 |
| --- | --- |
| 运行概览 | 服务进程状态、启停/重启控制、配置预检、渠道就绪摘要、联系人与虚拟会话统计及常用目录 |
| 渠道接入 | iLink 摘要、个人微信 Bot（实时客户端在线检测、折叠式账户与二维码名片设置、只读开关占位、折叠式群聊规则）、企业微信 Bot |
| 联系人与会话 › 联系人 | 搜索联系人与群聊，管理渠道接入/绑定/删除、独立会话、资料并入、回复出口与新对话基础指令词（中文变量芯片 + 预览） |
| 联系人与会话 › 虚拟会话 | 独立管理每日简报与 Bridge 自我运维（大号自定义 emoji 图标、启停、触发器参数、单人抄送下拉选择、基础指令词与预览） |
| 模型与消耗 | 后端选择（Codex / OpenCode）、模型枚举、推理强度、本机 Codex CLI 实时额度查询（后续接入 Token 消耗统计） |
| 消息与提示词 | 「用户消息」「模型提示词」「预设角色」「自助菜单」四分组编辑、中文变量芯片、`<message.split>` 快捷插入、跨组搜索与实时样例预览 |
| 运行日志 | 日志文件切换、错误过滤、暂停刷新与打开源文件 |

## 下一阶段 · 正式运行主循环与端到端验收

当前 [trial.rs](rust/src/trial.rs) 仍承担试验期轮询、模型调用与投递，且对部分提示模板做了试验覆写。后续重点推进：

1. **正式运行引擎（`Runner` + `ChannelAdapter`）**
   - 将接收、会话归属、模型执行、投递与平台发送解耦为正式运行主循环，移除 `trial.rs` 的模板覆写限制，让 `bridge.yaml` + `templates.yaml` 全量生效。
   - 接入 **Codex 与 OpenCode 双后端**统一调度，保持同一会话串行、多会话并发隔离，支持中途补充（`steer`）、中断与归档。
   - 接入 **统一发送适配器**：支持私聊跨渠道回复与单人/联系人抄送投递。
2. **虚拟会话调度器与面板联调**
   - 落地 `TriggerConfig::Daily`（北京时间定时触发 `virtual:briefing`）与 `TriggerConfig::Health`（定时巡检 + 告警冷却触发 `virtual:self-ops`，配套安全护栏与本地面板告警）。
   - 在「虚拟会话」页补齐「立即执行一次」「重置会话」与最近运行状态；在「模型与消耗」补齐 Token 消耗统计。
3. **真机端到端实测与生产切换**
   - 使用独立测试 iLink 账号 + 本机微信 + 真 Codex 实测全链路：私聊收发、原生 JSON 媒体输入、`/bind` 三段式绑定、`<message.split>` 分节、群聊触发与回复、每日简报触发及引用追问。
   - 演练 `relay.lock` 互斥接管与无损回切，确认 100%/150%/200% 缩放与中文输入法体验。
