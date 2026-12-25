# Bridge 2.0 · Rust 主线版

`bridge.exe` 是 Bridge 2.0 的正式运行时与命令行工具，提供双后端（Codex / OpenCode）调度、多账号 iLink 收发、可选的个人微信只读监听、虚拟会话定时/手动调度，以及离线校验与回放。`bridge-ui.exe` 是基于 Rust 与 WinUI 3 的原生桌面管理面板，与服务共用同一套[领域模型](src/model.rs)、[配置校验](src/config.rs)、[模板引擎](src/templates/mod.rs)与[调度控制](src/scheduler.rs)。

## 快速验证

在 Windows 的 `rust` 目录执行下列 PowerShell 命令（Rust 2024 工具链）：

```powershell
cargo build --locked --release --bins --features winui
cargo test --locked --all-targets --features winui
cargo clippy --locked --all-targets --features winui -- -D warnings
$bridge = '.\target\release\bridge.exe'
$demo = '.\tests\fixtures\demo.yaml'
& $bridge --config $demo check
& $bridge --config $demo preview 'ilink:demo:peer'
& $bridge --config $demo preview 'virtual:briefing'
& $bridge --config $demo replay '.\tests\fixtures\relay.jsonl'
& $bridge defaults > templates.yaml
& '.\target\release\bridge-ui.exe' --config $demo --templates templates.yaml
```

WinUI 3 使用 [windows-reactor 0.101](https://docs.rs/windows-reactor/0.101.0/windows_reactor/) 和 Windows App Runtime 2.6.4。省略 `--features winui` 可单独编译命令行程序。双击 `bridge-ui.exe` 默认打开同目录的 `demo.yaml` 和可选的 `templates.yaml`。

使用 `--config` 时，主配置只读；加 `--templates 文件.yaml` 可编辑模板与预设角色正文。编辑器支持单行文本和 `|-` 多行正文，保存前执行变量白名单校验与外部修改冲突检测。

## WinUI 3 管理面板

运行 `bridge-ui.exe --runtime DIR` 打开管理面板（不自动启动服务）。运行目录 `DIR` 包含：

- `bridge.exe`、`bridge.yaml` 和 `templates.yaml`。
- `runtime.json`：含绝对路径 `cli`（Codex 可执行文件）、可选 `opencode_cli`（OpenCode 可执行文件）、`python`（安装了微信 SDK 的解释器）、`listener`（`wechat_listener.py`）。
- 服务启动时写入 `bridge.pid` 和 `bridge-*.log`（日志页同时兼容读取历史 `takeover-*.log`）。首页核对进程路径，显示 iLink 就绪状态、个人微信监听状态与虚拟会话调度摘要。
- 运行期间可将新版服务放入运行目录并命名为 `bridge.next.exe`；从面板启动或重启时，在旧进程退出后自动替换 `bridge.exe`。

### 面板结构与配置模型

服务与面板共用 [model.rs](src/model.rs) 的 2.0 严格 Schema（`deny_unknown_fields`）：

| 模块 | 对应配置 | 说明 |
| --- | --- | --- |
| **运行概览** | 状态 / 进程 / 目录 | 服务启停（`bridge.exe run`）、配置预检、渠道就绪状态、虚拟会话摘要与常用目录 |
| **渠道接入** | `wechat`、`wecom` | 管理一对多共享 Bot（个人微信小号客户端在线检测、Bot 账户与二维码名片、群聊规则；企微 Bot）；一对一扫码配对的 iLink 归属各自联系人 |
| **联系人与会话 › 联系人** | `contacts[].channels[]` | 每个 `Contact`（人/群）独占所属 `Channel`，支持新增/扫码/绑定/删除渠道、独立会话开关、私聊资料并入、回复出口与通知开关；未完成接入的草稿保存在 `pending_channels` |
| **联系人与会话 › 虚拟会话** | `virtual_channels[]` | 系统虚拟会话（`virtual:briefing` 每日简报、`virtual:self-ops` Bridge 自我运维），支持自定义图标、触发器（每日定时 / 健康巡检与冷却 / 手动）、单人抄送对象、上次执行状态与「立即执行一次」「重置会话」控制 |
| **模型与消耗** | `backend`、`model`、`reasoning_effort` | 选择 Codex / OpenCode、枚举模型、设置推理强度，并从本机 Codex CLI 查询账号实时额度 |
| **消息与提示词** | `templates.yaml`、`roles` | 分为「用户消息」「模型提示词」「预设角色」「自助菜单」4 组，带中文变量芯片、跨组搜索与实时样例预览 |
| **运行日志** | 日志文件 | 查看 `bridge-*.log` 等日志、筛选错误行、暂停自动刷新或打开原始日志文件 |

### 会话与基础指令词

- 每个会话（真实渠道或虚拟会话）在 `session.base_instructions` 中直接编排新对话基础指令，可引用 `<bridge.protocol>`、`<session.info>` 以及 `<role.private>` / `<role.group>` / `<role.general>`；留空使用对应会话类型（私聊 / 群聊 / 虚拟会话）的默认组合。
- 基础指令词与通用模板复用 [engine.rs](src/templates/engine.rs) 的同一套单遍非递归替换原语（`expand_known_tokens`），未知 `<...>` 标签在基础指令词中原样保留。
- 虚拟会话没有外部入站聊天对象（无主回复目标），有意义的结果统一按 `cc_message` 发给配置的单人抄送对象（或由模型显式 `<bridge:cc to="姓名">...</bridge:cc>` 抄送），支持在微信中直接引用追问；输出 `<bridge:no_reply/>` 时静默无打扰。

## 模板引擎与消息格式

全部 **41 条**内置模板及变量元数据集中定义在单一真相源 [src/templates/defaults.yaml](src/templates/defaults.yaml)（用户消息 11 · 模型提示词 16 · 自助菜单 14），外加 `roles` 中 3 条预设角色。`templates/` 模块对业务领域零依赖，业务变量由 [service.rs](src/service.rs) 的受控 `Scope` 读取器和 [prompt.rs](src/prompt.rs) 按需提供。

- **单遍防注入替换**：首次展开后，用户输入、文件名与模型正文中的 `<...>`、`<bridge:file path="..."/>`、`<message.split>` 均保持原文，绝不二次解析。
- **消息分节符 `<message.split>`**：适用于所有「用户消息」与「自助菜单」模板，在变量替换前将模板切分为多条独立消息依次发送；可与 `<wechat_bot.qr>` 及静态 `<bridge:file path="本地路径"/>` 配合按声明顺序输出文字与附件（例如 `/bind` 依次发送说明文字 → 二维码名片 → 可复制的 `/bind <channel.id>`）。
- **会话图标 `<contact.icon>`**：自动匹配私聊 `👤`、群聊 `👥`、每日简报 `📊`、Bridge 自我运维 `🛠️`（虚拟会话可在面板自定义图标覆盖）。
- **原生单层 JSON 媒体输入**：语音转写、文件附件、图片占位、媒体读取失败及个微位置/卡片/待下载文件均序列化为单层 JSON 对象（零双重转义），图片序号为整数并与本轮原生图片输入顺序一致；纯文本消息仍保留字符串。
- **平台文本分段**：按目标出口平台区分单条 UTF-8 字节上限（iLink 6000 字节；企微 1800 字节）。
- **全局省略空 JSON 字段**：`omit_empty_json: true`（默认开启）递归清除单行 JSON 模板中的 `null`、空字符串、空数组和空对象，保留 `0` 和 `false`。

## 主线服务部署与命令行用法

```powershell
$bridge = (Resolve-Path '.\target\release\bridge.exe').Path
$work = Join-Path $env:LOCALAPPDATA 'Bridge-2'
$codex = (Get-Command codex.exe -CommandType Application | Select-Object -First 1).Source

# 1. 逐一扫码接入 iLink 账号（首次生成 bridge.yaml、state 与 workspace）
& $bridge pair $work '甲 iLink'
& $bridge pair $work '乙 iLink'

# 2. 可选：登记个人微信小号与私聊/群聊来源
& $bridge bind-wechat $work 'wxid_demo_abcd' 'wxid_peer' 'ilink:账号:对端' '甲'
& $bridge bind-wechat $work 'wxid_demo_abcd' '12345@chatroom' 'ilink:账号:对端' '项目群'

# 3. 只读预检与正式启动（--codex / --opencode 均为 --backend-bin 的别名）
& $bridge --config "$work\bridge.yaml" preflight
& $bridge --config "$work\bridge.yaml" run --backend-bin $codex --wechat $python .\python\wechat_listener.py
```

### 常用子命令

- `preflight`：只读核对配置、模板、DPAPI 登录、游标与提示词，不写盘、不加锁。
- `run`：获取 `state/relay.lock` 并启动正式主循环（支持 `--backend-bin EXE`、`--wechat PYTHON SCRIPT`、`--sandbox-workspace`、`--once`）。
- `trigger VIRTUAL_ID [--backend-bin EXE] [--reason TEXT]`：服务运行时写入控制队列由主循环立即执行；离线时传入 `--backend-bin` 执行单次虚拟会话并投递抄送。
- `reset SESSION_ID`：通过控制队列向运行中的服务请求中止并归档指定会话（支持真实渠道或虚拟会话）。
- `reload`：预检配置后向运行中的服务发送配置热更新请求（面板保存与磁盘编辑亦会自动触发热更新，模板、角色、模型、路由、虚拟会话及新增/移除 iLink 渠道立即生效；仅切换后端、数据/工作目录或微信账号目录需重启）。
- `probe [--backend codex|opencode] EXE`：独立启动后端子进程枚举可用模型（Codex 同时尝试读取实时额度）。
- `check` / `preview` / `replay`：完全离线，不发消息也不修改本地状态。[tests/fixtures/relay.jsonl](tests/fixtures/relay.jsonl) 覆盖私聊附件合入、中途追加、群聊触发、抄送与虚拟会话回放。

### 个人微信模拟回调测试

使用模拟回调验证子进程协议与资料归属（无需安装 SDK）：

```powershell
$env:BRIDGE_TEST_PYTHON = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
& $env:BRIDGE_TEST_PYTHON -I -S -B -X utf8 -m unittest discover -s python
cargo test --locked --features winui --test runner --test wechat -- --ignored
```
