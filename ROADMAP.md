# Bridge 2.0 路线图

Bridge 2.0 的服务和 WinUI 3 管理面板均用 Rust 实现，仅个人微信渠道通过独立 Python 子进程沿用上游 SDK。模型继续使用本机 CLI（Codex / OpenCode），业务技能独立维护。遇到更简洁的设计时直接采用 2.0 新结构，不再背负 1.x 历史包袱。

**2026-12-25 当前阶段**　已完成 Bridge 2.0 主线开发：2.0 领域模型、纯模板引擎、统一 `Runner` 主线运行时（完全废弃并移除 `trial.rs`）、Codex + OpenCode 双后端统一调度、虚拟会话定时/巡检/手动调度器，以及原生 WinUI 3 管理面板（配置文件统一为 `bridge.yaml` + `templates.yaml`）。下一阶段聚焦真机端到端实测与平滑生产切换。

## 程序与界面

`rust/` 下单个 Cargo 包构建服务与面板，共享同一套配置、路由、模板与运行时代码：

| 入口 | 职责 |
| --- | --- |
| `bridge.exe` | 主线正式服务（`run`）、只读预检与离线工具（`preflight`、`check`、`preview`、`replay`、`defaults`）、虚拟会话手动触发与会话重置（`trigger`、`reset`）、账号配对与个人微信绑定（`pair`、`bind-wechat`）、双后端模型探测（`probe`）。 |
| `bridge-ui.exe` | 原生 WinUI 3 管理面板，负责渠道接入、联系人与虚拟会话管理（含手动触发与重置会话）、模型与额度查询、模板与预设角色编辑、服务启停与日志查看。 |

### 个人微信沿用上游 SDK

开发时按本机 [wechatauto-replica](https://pypi.org/project/wechatauto-replica/) 核对接口，优先调用公开接口，不在 Bridge 内维护 SDK 副本：

- **Python 进程**按需启动，读取联系人与群聊列表、监听新消息并维护 `listener-watermark.json`、下载缓存附件；个人微信停用或仅配置 iLink 时不启动 Python。
- **Rust 服务**通过子进程标准输入输出逐行交换 JSON，附件传递本机路径，诊断写标准错误；保持只读、资料暂存与提交前复查。

## 已完成 · Bridge 2.0 主线架构

### 1. 领域模型（`rust/src/model.rs` & `config.rs`）

- **`Platform`**：统一定义 `ilink`、`wechat`、`wecom` 的读写能力、资料并入与单条文本字节上限（iLink 6000 字节；企微 1800 字节）。
- **共享 Bot 与一对一渠道分离**：`wechat: WeChatConfig`（本机微信小号、二维码名片、群聊规则）与 `wecom: WeComConfig` 管理一对多共享机器人；一对一扫码配对的 iLink 渠道归属各自 `Contact`。
- **`Contact` → 独占 `Channel`**：个人和群聊统一由 `Contact` 组织，渠道分别保存独立会话（`SessionConfig`）、私聊资料并入（`merge_enabled` / `merge_into`）、回复目标（`reply_to`）及通知/抄送开关（`notifications`）；未接入草稿留在 `pending_channels`。
- **`VirtualChannel`（系统虚拟会话）**：内置 `virtual:briefing`（每日简报）与 `virtual:self-ops`（Bridge 自我运维），支持自定义图标、触发器（`Manual` / `Daily` / `Health`）、单人抄送对象 `cc_to` 与独立 `SessionConfig`。虚拟会话无入站回复目标，有意义的结果统一走 `cc_message` 抄送单人（支持引用追问），`<bridge:no_reply/>` 静默无输出。
- **严格 Schema**：全部 2.0 配置结构启用 `#[serde(deny_unknown_fields)]`，配置与 `templates.yaml` 分离保存。

### 2. 纯模板引擎与输入输出规范（`rust/src/templates/` & `prompt.rs` & `service.rs`）

- **单一真相源**：39 条默认模板（用户消息 11 · 模型提示词 16 · 自助菜单 12）与变量元数据集中在 `defaults.yaml`，`templates/` 对业务模型零依赖。
- **统一单遍替换**：`engine.rs` 提供模板严格校验渲染与 `expand_known_tokens`（供会话 `base_instructions` 复用，未知 `<...>` 原样透传）；业务层通过只读受控 `Scope` 解析字段。
- **分节与附件输出**：对外模板支持 `<message.split>` 在变量替换前切分为多条独立消息，并统一通过 `OutboundPart::{Text, Attachment}` 按声明顺序发送 `<wechat_bot.qr>` 及静态 `<bridge:file path="本地路径"/>`；支持按来源自动匹配的 `<contact.icon>`。
- **原生单层 JSON 媒体输入**：语音转写、文件、图片占位、读取失败及个微结构化消息均组装为单层 JSON 对象（零双重转义），同时保持纯文本消息为普通字符串；`omit_empty_json` 全局开关默认开启。

### 3. 正式运行主循环、双后端与虚拟会话调度（`runner.rs` & `backend.rs` & `opencode_client.rs` & `scheduler.rs`）

- **彻底废弃 `trial.rs`**：全部试验期模板覆写与硬编码命令拦截已删除，39 条模板、`/bind` 三段式引导、`/prompt`、`/status`、`/clear`、`/new`、未知命令均由 `Service` 原生驱动。
- **统一运行锁与安全边界**：单锁 `<state_dir>/relay.lock` 与配置写入互斥；先落盘游标再处理消息避免崩溃重复投递；模型 `<bridge:file path="..."/>` 附件严格限定在当前会话接收附件及 `working_directory` 内，禁止外泄 `bridge.yaml`、`state/` 或其他账号附件。
- **双后端统一调度（`BackendClient`）**：同时支持 **Codex**（stdio JSON-RPC `app-server`）与 **OpenCode**（v2 HTTP + SSE `/api/event`），支持会话创建/恢复、中途补充（`steer`）、中断、归档及模型列表探测。
- **虚拟会话调度与控制队列（`Scheduler`）**：
  - `TriggerConfig::Daily` 按北京时间每日定时触发，并在 `state_dir/virtual_state.json` 持久化 `last_run_date` 防止重启重复触发。
  - `TriggerConfig::Health` 支持定时巡检周期与运行期异常事件触发，并遵守告警冷却时间避免刷屏。
  - 文件控制队列（`state_dir/control/*.json`）连接运行中的 `bridge.exe`、CLI（`trigger` / `reset`）与 WinUI 3 管理面板，支持「立即执行一次」与「重置会话」。

### 4. 原生 WinUI 3 管理面板（`rust/src/bin/bridge-ui/`）

基于 [windows-reactor](https://docs.rs/windows-reactor/0.101.0/windows-reactor/) 构建，采用 Windows 11 原生设置页风格：

| 页面 | 职责与核心交互 |
| --- | --- |
| 运行概览 | 服务进程状态（`bridge.exe run`）、启停/重启控制、配置预检、渠道就绪摘要、虚拟会话调度摘要与常用目录 |
| 渠道接入 | iLink 摘要、个人微信 Bot（实时客户端在线检测、折叠式账户与二维码名片设置、只读开关占位、折叠式群聊规则）、企业微信 Bot |
| 联系人与会话 › 联系人 | 搜索联系人与群聊，管理渠道接入/绑定/删除、独立会话、资料并入、回复出口与新对话基础指令词（中文变量芯片 + 预览） |
| 联系人与会话 › 虚拟会话 | 管理每日简报与 Bridge 自我运维（大号自定义 emoji 图标、启停、上次运行状态、立即执行一次、重置会话、触发器参数、单人抄送下拉选择、基础指令词与预览） |
| 模型与消耗 | 后端选择（Codex / OpenCode）、双后端模型枚举、推理强度、本机 Codex CLI 实时额度查询（后续接入按量 API Token 消耗统计） |
| 消息与提示词 | 「用户消息」「模型提示词」「预设角色」「自助菜单」四分组编辑、中文变量芯片、`<message.split>` 快捷插入、跨组搜索与实时样例预览 |
| 运行日志 | 日志文件切换（`bridge-*.log` 等）、错误过滤、暂停刷新与打开源文件 |

## 下一阶段 · 真机实测与生产切换

1. **真机端到端实测**：使用独立测试 iLink 账号 + 本机微信 + 真 Codex / OpenCode 实测私聊收发、原生 JSON 媒体输入、`/bind` 三段式绑定、`<message.split>` 分节、群聊触发与回复、每日简报定时/手动触发及引用追问。
2. **生产平滑切换**：演练 `relay.lock` 互斥接管与无损回切，核对 100%/150%/200% DPI 缩放与中文输入法体验。
3. **后续增量增强**：按量 API 的 Token 与费用统计、企业微信收发适配器按需回归。
