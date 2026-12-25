# Bridge 2.0 · Rust 开发版

`bridge.exe` 提供本地配置校验、回放、默认模板导出，以及多账号 iLink 收发与可选的个人微信只读监听。`bridge-ui.exe` 是基于 Rust 与 WinUI 3 的原生桌面管理面板，与服务共用同一套[领域模型](src/model.rs)、[配置校验](src/config.rs)与[模板引擎](src/templates/mod.rs)。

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
- `runtime.json`：含三个绝对路径，分别用 `cli` 指定 Codex、`python` 指定安装了微信 SDK 的解释器、`listener` 指定 `wechat_listener.py`。
- 服务启动时写入 `bridge.pid` 和 `takeover-*.log`。首页核对进程路径，显示 iLink 就绪状态与个人微信监听状态。
- 运行期间可将新版服务放入运行目录并命名为 `bridge.next.exe`；从面板启动或重启时，在旧进程退出后自动替换 `bridge.exe`。

### 面板结构与配置模型

服务与面板共用 [model.rs](src/model.rs) 的 2.0 严格 Schema（`deny_unknown_fields`）：

| 模块 | 对应配置 | 说明 |
| --- | --- | --- |
| **运行概览** | 状态 / 进程 / 目录 | 服务启停、配置预检、渠道就绪状态与常用目录 |
| **渠道接入** | `wechat`、`wecom` | 管理一对多共享 Bot（个人微信小号客户端在线检测、Bot 账户与二维码名片、群聊规则；企微 Bot）；一对一扫码配对的 iLink 归属各自联系人 |
| **联系人与会话 › 联系人** | `contacts[].channels[]` | 每个 `Contact`（人/群）独占所属 `Channel`，支持新增/扫码/绑定/删除渠道、独立会话开关、私聊资料并入、回复出口与通知开关；未完成接入的草稿保存在 `pending_channels` |
| **联系人与会话 › 虚拟会话** | `virtual_channels[]` | 系统虚拟会话（如 `virtual:briefing` 每日简报、`virtual:self-ops` Bridge 自我运维），支持自定义会话图标、触发器（每日定时 / 健康巡检与冷却 / 手动）、单人抄送对象与基础指令词 |
| **模型与消耗** | `backend`、`model`、`reasoning_effort` | 选择 Codex / OpenCode、枚举模型、设置推理强度，并从本机 Codex CLI 查询账号实时额度 |
| **消息与提示词** | `templates.yaml`、`roles` | 分为「用户消息」「模型提示词」「预设角色」「自助菜单」4 组，带中文变量芯片、跨组搜索与实时样例预览 |
| **运行日志** | 日志文件 | 查看、筛选错误行、暂停自动刷新或打开原始日志文件 |

### 会话与基础指令词

- 每个会话（真实渠道或虚拟会话）在 `session.base_instructions` 中直接编排新对话基础指令，可引用 `<bridge.protocol>`、`<session.info>` 以及 `<role.private>` / `<role.group>` / `<role.general>`；留空使用对应会话类型（私聊 / 群聊 / 虚拟会话）的默认组合。
- 基础指令词与通用模板复用 [engine.rs](src/templates/engine.rs) 的同一套单遍非递归替换原语（`expand_known_tokens`），未知 `<...>` 标签在基础指令词中原样保留。
- 虚拟会话没有外部入站聊天对象（无主回复目标），有意义的结果统一按 `cc_message` 发给配置的单人抄送对象（或由模型显式 `[[CC:姓名]]...[[/CC]]` 抄送），支持在微信中直接引用追问；健康巡检输出 `[[NO_REPLY]]` 时静默无打扰。

## 模板引擎与消息格式

全部 **39 条**内置模板及变量元数据集中定义在单一真相源 [src/templates/defaults.yaml](src/templates/defaults.yaml)（用户消息 11 · 模型提示词 16 · 自助菜单 12），外加 `roles` 中 3 条预设角色。`templates/` 模块对业务领域零依赖，业务变量由 [service.rs](src/service.rs) 的受控 `Scope` 读取器和 [prompt.rs](src/prompt.rs) 按需提供。

- **单遍防注入替换**：首次展开后，用户输入、文件名与模型正文中的 `<...>`、`[[FILE:...]]`、`<message.split>` 均保持原文，绝不二次解析。
- **消息分节符 `<message.split>`**：适用于所有「用户消息」与「自助菜单」模板，在变量替换前将模板切分为多条独立消息依次发送；可与 `<wechat_bot.qr>` 及静态 `[[FILE:本地路径]]` 配合按声明顺序输出文字与附件（例如 `/bind` 依次发送说明文字 → 二维码名片 → 可复制的 `/bind <channel.id>`）。
- **会话图标 `<contact.icon>`**：自动匹配私聊 `👤`、群聊 `👥`、每日简报 `📊`、Bridge 自我运维 `🛠️`（虚拟会话可在面板自定义图标覆盖）。
- **原生单层 JSON 媒体输入**：语音转写、文件附件、图片占位、媒体读取失败及个微位置/卡片/待下载文件均序列化为单层 JSON 对象（零双重转义），图片序号为整数并与本轮原生图片输入顺序一致；纯文本消息仍保留字符串。
- **平台文本分段**：按目标出口平台区分单条 UTF-8 字节上限（iLink 6000 字节；企微 1800 字节）。
- **全局省略空 JSON 字段**：`omit_empty_json: true`（默认开启）递归清除单行 JSON 模板中的 `null`、空字符串、空数组和空对象，保留 `0` 和 `false`。

## 独立账号实测

以下命令会访问真实平台，请使用未接入生产的独立测试微信账号。先退出试验程序再追加账号或登记个人微信来源：

```powershell
$bridge = (Resolve-Path '.\target\release\bridge.exe').Path
$trial = Join-Path $env:LOCALAPPDATA 'Bridge-2-Trial'
$codex = (Get-Command codex.exe -CommandType Application | Select-Object -First 1).Source
& $bridge pair $trial '甲 iLink'
& $bridge pair $trial '乙 iLink'
& $bridge --config "$trial\trial.yaml" trial --codex $codex
```

`pair` 首次生成 `trial.yaml`、`state` 和 `workspace`，后续追加账号。登录凭据由 Windows 当前用户的 DPAPI 保护。

1. 两账号交错发送文字并追问，用 `/status`、`/whoami`、`/prompt`、`/help` 核对状态，重启后核对会话与游标。
2. 连续发送 PDF 和图片，等待约 10 秒检查附件提醒，再发文字或语音指令；用 `/clear` 清空暂存资料，`/new` 重置会话。
3. 请求模型通过 `[[FILE:绝对路径]]` 回传附件（限制在当前会话接收附件及工作目录范围内）。接收上限 500 MiB，同一回复中相同图片只发一次。

## 个人微信只读子进程

每个目录登记一个本机个人微信小号，可绑定多个私聊和群聊：

```powershell
& $bridge bind-wechat $trial 'wxid_demo_abcd' 'wxid_peer' 'ilink:账号:对端' '甲'
& $bridge bind-wechat $trial 'wxid_demo_abcd' '12345@chatroom' 'ilink:账号:对端' '试验群'
& $bridge --config "$trial\trial.yaml" trial --codex $codex --wechat $python .\python\wechat_listener.py
```

仅在启用 `--wechat` 时，[src/wechat.rs](src/wechat.rs) 启动 [python/wechat_listener.py](python/wechat_listener.py)。SDK 管理独立读取进度；个人微信只读，提交前复查本批图片与 74 型文件卡片。

使用模拟回调验证子进程协议与资料归属（无需安装 SDK）：

```powershell
$env:BRIDGE_TEST_PYTHON = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
& $env:BRIDGE_TEST_PYTHON -I -S -B -X utf8 -m unittest discover -s python
cargo test --locked --features winui --test trial --test wechat -- --ignored
```

## 接管现有服务与离线回放

- `preflight`：只读核对配置、登录、游标与会话映射，不轮询或写入状态。
- `takeover`：与旧服务共用 `relay.lock`，恢复原会话绑定并接管 iLink 与只读个人微信。
- `check` / `preview` / `replay`：完全离线，不发消息也不修改本地状态。[tests/fixtures/relay.jsonl](tests/fixtures/relay.jsonl) 覆盖私聊附件合入、中途追加、群聊触发、抄送与虚拟会话回放。
