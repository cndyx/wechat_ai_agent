# Bridge 2.0 · Rust 开发版

`bridge.exe` 支持本地校验、回放及多账号 iLink 收发及可选的个人微信只读试验。`bridge-ui.exe` 使用 Rust 和 WinUI 3。`bridge-panel.exe` 暂时保留为 Win32 只读对照。新旧界面共用 [面板数据](src/panel_data.rs)。

## 快速验证

在 Windows 的 `rust` 目录执行下列 PowerShell 命令。使用 Rust 2024 工具链和与目标匹配的链接器。样例账号和消息为合成数据。

```powershell
cargo build --locked --release --bins --features winui
cargo test --locked --all-targets --features winui
cargo clippy --locked --all-targets --features winui -- -D warnings
$bridge = '.\target\release\bridge.exe'
$demo = '.\tests\fixtures\demo.yaml'
& $bridge --config $demo check
& $bridge --config $demo preview 'ilink:demo:peer'
& $bridge --config $demo replay '.\tests\fixtures\relay.jsonl'
& '.\target\release\bridge-ui.exe' --config $demo
```

WinUI 3 使用 [windows-reactor 0.101](https://docs.rs/windows-reactor/0.101.0/windows_reactor/) 和已安装的 Windows App Runtime 2.6.4。省略 `winui` 功能即可独立编译命令行。双击 `bridge-ui.exe` 默认打开同目录的 `demo.yaml` 和可选的 `templates.yaml`。

使用 `--config` 时，来源配置只读。加 `--templates 文件.yaml` 可编辑独立文件的对话、提示词、菜单与角色。编辑器接受单行文本和 `|-` 多行正文。其他有效 YAML 写法仍可载入来源并预览模板。保存前检查占位符和外部修改。

## WinUI 3 接管面板

运行 `bridge-ui.exe --runtime DIR` 打开运行概览。面板不自动启动服务。DIR 内放置以下文件。

- `bridge.exe`、`bridge2.yaml` 和 `templates.yaml`。使用独立的 2.0 配置副本，工作区与数据目录指向原绝对路径。独立模板取代旧版 added_prompts。
- `runtime.json` 含三个绝对路径，分别用 `cli` 指定 Codex、`python` 指定安装了微信 SDK 的解释器、`listener` 指定 wechat_listener.py。
- 面板启动服务时写入 `bridge.pid` 和 `takeover-*.log`。已手动启动的服务可在同一目录登记 PID。首页核对进程路径，显示 iLink 首次响应数和个人微信监听状态。绿色对勾表示已收到就绪记录，未持续探测网络。底部可打开运行日志。

「来源与会话」使用[面板配置对象](src/bin/bridge-ui/model.rs)。个人和群聊都用 `Contact` 表示，按 `person_id` 关联多个 `Channel`。未登记归属的旧个微私聊沿用原有的 `materials_to` 关系。群聊不按回复目标归组，每日简报作为定时任务单列。头像从本地缓存读取。

在「来源与会话」点「＋」新增 iLink 聊天或个微Bot私聊。展开「接入 微信 iLink」扫码，或展开「绑定 与个微Bot的私聊」选择联系人并核对头像。已接入或绑定的按钮灰显。iLink 发送 `/bind` 可获取个微Bot的二维码名片。未接入渠道保存在 `pending_channels`，不参与监听。接入后保存并重启服务才开始收消息。顶部垃圾桶删除渠道，历史会话与本地登录保留。

各聊天渠道共用「会话与回复」。

- 「消息接入独立 Codex 聊天」对应 `codex_enabled`，仅个微Bot私聊默认关闭。展开可查看会话 ID 与「Codex 回复到此渠道」。同一联系人有多个可发送渠道时，可为私聊选择其他回复目标（`reply_to`）。个微群聊可另选出口。iLink 和企微的跨渠道回复目前仅支持面板配置，试验服务尚未接入统一发送。
- 「消息并入其他渠道」对应 `merge_enabled`。箭头展开或收起目标设置，开关控制是否并入。开启后，个微私聊资料随本人目标渠道（`materials_to`）的下一条请求提交。开启独立聊天后隐藏并入开关及目标，保留原设置。两项均关闭时不收集该私聊的资料。
- 「通过此渠道向用户发送通知和抄送消息」对应 `notifications_enabled`。iLink 默认开启，关闭后不通过该出口发送抄送、简报或群巡检通知，正常回复与主动查询不受影响。各聊天共用 `ChannelType` 的接入模式，只读时禁用原路回复和通知，显示「此渠道目前为只读」。企微实时接入仍暂停。

左侧「提示词与消息」下分为「对话」「提示词」「菜单」。来源指令默认用 `<session.base_instructions>` 引用「提示词」中的「会话基础指令」，其中 `<role.effective>` 使用所选角色。可在引用前后加文字，预览展开结果。只写正文会完全替代共享模板，留空恢复引用。已有来源的自定义内容保留在引用下方。

配置和模板保存后需重启 2.0 才载入。重启时请保持面板打开，等旧进程退出后面板才启动新进程。停止或重启前先处理暂存资料。

运行期间可将新版服务程序放在运行目录，命名为 `bridge.next.exe`。面板用新版预检，从面板启动或重启时，在旧进程退出后替换 `bridge.exe`。

每日简报页可看上次报告、预设接收组和生成时间。接管期间企微与简报调度仍暂停。运行日志页可筛选接管日志与旧版日志。

`check`、`preview` 和 `replay` 不发消息，不更改账号、会话或读取进度。`preview` 会输出指定来源的提示词，`replay` 会输出回放消息和附件路径。`probe` 是单独的 CLI 连接诊断，会启动指定的 Codex 可执行文件。

## 接管现有 Python 服务

`preflight` 读取原配置、登录、游标和会话映射，不轮询或写入状态。使用 2.0 模板，移除模板中的 `role.*` 即可沿用原有角色。个人微信沿用原账号目录和 `listener-watermark.json`。

```powershell
& $bridge --config $config --templates $templates preflight
# 确认在途任务已结束并停稳旧服务，备份会话映射、微信读取进度及 iLink 游标和引用记录。
& $bridge --config $config --templates $templates takeover --codex $codex --wechat $python $listener
```

`takeover` 与旧服务共用 `relay.lock`。仅接管 iLink 和只读个人微信，企微及每日简报调度暂停。Codex 恢复原会话，沿用原模型、项目和共享工作区，使用 `workspace-write`。以每个账号首次成功轮询和个人微信只读监听就绪日志为准。

回切前先处理尚未提交的附件。在启动命令的当前目录创建 `stop.request`，待进程退出后删除该文件，再启动旧服务。两版共用最新读取进度，正常回切无需还原备份。旧面板只显示旧服务状态。

## 独立账号实测

以下命令会访问真实平台。用未接入生产的独立测试微信，避免影响原登录。先退出试验程序再追加账号或登记个人微信来源。只测一个账号时，省略第二条 `pair`。

```powershell
$bridge = (Resolve-Path '.\target\release\bridge.exe').Path
$trial = Join-Path $env:LOCALAPPDATA 'Bridge-2-Trial'
$codex = (Get-Command codex.exe -CommandType Application | Select-Object -First 1).Source
& $bridge pair $trial '甲 iLink'
& $bridge pair $trial '乙 iLink'
& $bridge --config "$trial\trial.yaml" trial --codex $codex
```

`pair` 首次生成 `trial.yaml`、`state` 和 `workspace`，后续追加账号。记录扫码后显示的完整入口 ID。每个账号分别保存登录、读取进度和引用记录。登录信息由 Windows 当前用户的 DPAPI 保护。一般重启只运行最后一行。需要自定义试验模板时，在 `trial` 前加 `--templates 路径.yaml`。

1. 两个账号交错发送不同代号，追问并检查回信。用 `/status` 查看状态。程序重启后核对代号和消息是否重复。`/new` 重置当前会话并发送使用指南和问候。
2. 连续发 PDF 和图片。约 10 秒后检查提醒，再发文字或带转写的语音指令。程序把资料随请求一起提交，图片使用原生输入。`/clear` 清空待交资料。
3. 在 iLink 私聊要求回传附件，或生成一份新文件并回传。模型用单独一行 `[[FILE:绝对路径]]` 指定文件，范围为该会话收到的附件及自己的试验工作目录。同一回复中相同图片只成功发送一次。接收上限 500 MiB，平台实际限制待测。

各账号和群聊分配独立工作目录与模型会话，共用一个 Codex 进程和当前用户的 CLI 配置、登录及默认模型。仅试验子进程用 `workspace-write` 并关闭记忆，便于生成文件。`--once` 等每个账号收到首批有效指令后退出。常驻时等最后一条回复和所有附件到达后再按 Ctrl+C。读取进度在处理前保存，停止后未提交的暂存资料和未完成的任务不会重放。投递以手机收件为准。

## 个人微信子进程

每个试验目录只登记一个个人微信小号，可绑定多个私聊和群聊。用账号文件夹名、真实联系人或群 ID、扫码后打印的完整 iLink 入口 ID 替换示例。`$python` 指向安装了上游 SDK 的解释器。

```powershell
& $bridge bind-wechat $trial 'wxid_demo_abcd' 'wxid_peer' 'ilink:账号:对端' '甲'
& $bridge bind-wechat $trial 'wxid_demo_abcd' '12345@chatroom' 'ilink:账号:对端' '试验群'
& $bridge --config "$trial\trial.yaml" trial --codex $codex --wechat $python .\python\wechat_listener.py
```

仅在 `--wechat` 启用时，[Rust 监听器](src/wechat.rs)才启动 [Python 适配器](python/wechat_listener.py)。SDK 管理独立读取进度。私聊按渠道设置转入资料或使用独立会话。群聊独立处理。个人微信只读。提交前复查本批图片和待下载文件，包括 74 型卡片。当前使用本地能取得的版本，未启用打开窗口下载图片的操作。合并转发只读取可用的文字和附件名称。

下列测试在 `rust` 目录运行，用模拟回调核对进程通信和资料归属，无需安装 SDK。

```powershell
$env:BRIDGE_TEST_PYTHON = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
& $env:BRIDGE_TEST_PYTHON -I -S -B -X utf8 -m unittest discover -s python
cargo test --locked --test wechat -- --include-ignored
```

## 模板及角色

通用模板在 [defaults.yaml](src/defaults.yaml)。`--templates 文件.yaml` 用单独的 2.0 字典替代旧配置里的 `added_prompts`，缺少的键使用通用模板。角色可单独覆盖，省略时沿用配置。旧版模板字典不可直接套用新版变量。

```yaml
omit_empty_json: true
role.private: 处理当前员工的请求。
private_request: |-
  <request.content>
  {"用户引用内容":<request.quote>}
  {"用户预先发送的资料":<session.pending_materials>}
material: |-
  <material.content>
file: |-
  [<file.display_name>|<file.path>]
```

同一类 `Message` 在三个位置分别叫 `request`、`material`、`group_message`。消息有多项内容，至多一条引用。单行 JSON 模板直接放占位符，程序处理引号和转义。首次展开后，资料、文件名和用户输入中的尖括号保持原文。图片序号与本轮原生输入的顺序一致。需要让模型回传图片时，可写 `[图片 <image.index>|<image.path>]`。

WinUI 3「提示词」页的「省略空 JSON 字段和空对象（全局）」控制当前模板文件，默认开启。带占位符的单行 JSON 对象统一递归清除 `null`、空字符串、空数组和空对象。非空字段、`0` 和 `false` 保留，整行为空才略去。关闭后可核对原始结构。消息内容中的 JSON 字符串不再解析。开关单独保存，试验程序下次启动时读取。

## 回放怎么读

[样本](tests/fixtures/relay.jsonl)每行一个事件，`now` 是从开始算起的秒数，`tick` 用于触发到期提醒和群聊巡检。`media` 只放已准备的本地附件信息。输出每行包含原行号、时间和 `effects`。

- `start` 里有本轮执行、模型输入和图片路径。`steer` 用来补充进行中的请求。
- `notice` 和 `deliver` 给出拟发送内容和目的地。`command` 表示仍需外部执行的指令。
- `completed`、`steered` 等输入事件模拟后端通知。一次回放内的绑定、暂存和重置只在内存中生效。

[会话测试](tests/relay.rs)覆盖跨入口资料、不同发言人、追加与结束事件交错、重置、抄送及简报。[简报测试](tests/briefing.rs)使用临时目录验证固定范围和保存顺序。[试验测试](tests/trial.rs)使用回环 HTTP、模拟模型进程及临时登录文件。真实平台收发、模型调用和生产接管需要另外验证。
