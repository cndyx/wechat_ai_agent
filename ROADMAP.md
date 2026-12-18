# Bridge 2.0 路线图

基线为 [v1.1](https://github.com/cndyx/wechat_ai_agent/releases/tag/v1.1)（`54695e5`）。当前处于规划阶段。2.0 的交付目标是用 Rust 实现消息服务和 Windows 原生面板，Bridge 自身无需安装 Python 或 Qt。Codex 和 OpenCode 继续使用用户已配置的本机 CLI。业务技能独立维护。

**第一版原型先回答两个问题。** Rust 能否接续 1.1 的账号、会话和读取进度？原生面板能否清楚展示每条消息从哪里进入、从哪里回复、关联哪个会话？先用[离线样本](tests/fixtures/v1.1/sample.yaml)验证，再接入真实渠道。

## 程序与界面

拟在 `rust/` 下使用一个 Cargo 包，输出两个可执行文件，在登录微信的 Windows 用户会话中运行。关闭面板后，后台继续监听。

| 入口 | 职责 |
| --- | --- |
| `bridge.exe --config <文件> <操作>` | `check` 校验、`run` 监听、`briefing` 请求简报。服务独占渠道和会话写入，负责路由、模型任务、附件、回执和简报。 |
| `bridge-panel.exe --config <文件>` | 查看状态、编辑配置、控制启停。配置解析、校验和来源展示规则与命令行共用。 |

面板沿用本地文件和进程控制，复用 `briefings/request`。服务提供渠道状态，面板分别显示进程是否运行及各账号是否连通。

### Rust 服务内的一条消息

先把 [service.py](agent_bridge/relay/service.py) 的收发、调度和后端调用分开。每个环节都能用本地样本单独测试。

1. `channels` 解析 iLink、企微和个人微信事件，分别保留来源 ID、发送者、正文、引用与附件。
2. `relay` 按 `config` 确定对话和回复出口。先处理命令，再区分暂存资料、回答提问、补充进行中的任务和开始新一轮。同一对话只允许一个在执行的回合，不同对话可并行。
3. `agents` 管理 Codex 和 OpenCode 的会话，向 `relay` 交回进度、问题、最终结果或错误。由 `channels` 发送并返回平台回执。
4. `state` 维护配置对应的会话绑定、游标和本地记录。`briefing` 读取固定快照，独立生成报告。待提交资料与问答保留在内存，不增加持久化消息队列。

### 原生面板草案

为让服务和面板共用 Rust 类型与构建工具，首版拟通过微软 [windows crate](https://learn.microsoft.com/zh-cn/windows/dev-environment/rust/rust-for-windows) 调用 [Win32 通用控件](https://learn.microsoft.com/zh-cn/windows/win32/controls/common-controls-intro)。先做“来源与会话”和“运行概览”两个页面，验证中文编辑、表格密度和[跨屏缩放](https://learn.microsoft.com/zh-cn/windows/win32/hidpi/high-dpi-desktop-application-development-on-windows)，再确定其余页面的控件方案。

| 页面 | 关键交互 |
| --- | --- |
| 来源与会话 | 原生 ListView，左起为头像与显示名称、消息入口 ID、消息出口 ID、当前后端会话 ID、独立提示词。支持搜索、右键复制完整 ID、双击编辑。自动值用灰色显示，保存时不写成手动绑定。 |
| 运行概览 | 显示后端、渠道连接、最近 12 项任务及启停操作。刷新状态时保留未保存的编辑。 |
| 渠道接入 | 依次为 iLink 扫码和账号、只读个人微信 Bot、企业微信 Bot。企微凭据留在企微区域。 |
| Bridge 附加提示词、模型与角色 | 统一多行编辑和预览，公共协议与首次问候可编辑。Ctrl+K 搜索提示词。模型下拉按当前后端枚举。 |
| 每日简报、运行日志 | 手动生成、查看最近报告。日志支持筛选、暂停、手动刷新和中文/原文切换。 |

保留无独立标题栏的设计，侧栏提供窗口控制。底部只用一行展示修改状态、重新加载、保存配置和保存并重启。Ctrl+S 保存。问号悬停立即显示，移开收起。按 100%、150%、200% 缩放及跨屏拖动验收，检查中文输入法、键盘焦点、长 ID 和按钮遮挡。

## 开发顺序与验收

| 阶段 | 交付及通过条件 | 1.1 对照 |
| --- | --- | --- |
| 1 · 离线原型 | 实现 `check`、只读来源页和运行概览。读取下方样本，展示四个来源、一个绑定，退出后所有文件不变。模拟服务停止和部分渠道断开。 | [配置](agent_bridge/relay/settings.py)、[面板](tests/test_relay_panel.py) |
| 2 · 提前验证微信依赖 | 在隔离环境验证个人微信增量读取、附件复查与独立窗口操作。用合成凭据验证当前 Windows 用户下的 iLink 登录数据双向读写。 | [读取](tests/test_wechat_database.py)、[附件](tests/test_relay_media.py)、[窗口](tests/test_relay_wechat_window_sdk.py) |
| 3 · 首条完整链路 | iLink 文本进入，Codex 新建或恢复会话，回复原账号。再覆盖补充、中断、提问、`/new`、`/bind`、附件和抄送引用。先用模拟渠道与模型验证收发次数。 | [首次问候](tests/test_relay_ilink_welcome.py)、[中途补充](tests/test_relay_steer.py)、[抄送](tests/test_relay_cc.py) |
| 4 · 其余渠道与面板 | 接入企微私聊与群引用、个人微信转入与群巡检、OpenCode、简报和连接告警。完成面板编辑、热更新和重启，记录切换后端前后的状态差异。 | [企微](tests/test_relay_aibot.py)、[OpenCode](tests/test_opencode.py)、[简报](tests/test_relay_daily.py)、[热更新](tests/test_relay_reload.py) |
| 5 · 试运行与回退 | 在同一测试账号上依次完成 1.1 → 2.0 → 1.1 接管，核对登录、最新游标、会话、未总结记录和发送次数。在未安装 Python 和 Qt 的测试环境独立运行 Bridge。 | [后端绑定](tests/test_relay_backend_bindings.py)、[启动入口](agent_bridge/relay/__main__.py) |

### 最早要验证的依赖

- **个人微信。** 1.1 启动时在 iLink 监听前打开微信库。读取、附件和开窗依赖 `wechatauto-replica` 的 Python 接口，需尽早验证独立实现。首次监听跳过历史，重启沿用 `listener-watermark.json`。私聊只收资料，提交前复查原图、普通图、缩略图。来图才查对应窗口，按备注或昵称全字匹配，必要时用 Ctrl+Alt+W 唤回已登录窗口。保留 [`--pending` 诊断](agent_bridge/relay/wechat_windows.py)并同步更新配套运维技能。
- **模型。** Codex 经 [app-server 标准输入输出](https://developers.openai.com/codex/app-server/)连接，验证项目归属、会话占用、恢复、归档、原生图片和流式事件。OpenCode 沿用[本机 v2 API](https://opencode.ai/docs/build/api/)与事件流，按会话分发提问和取消。两个后端都验证同一来源的中途补充、不同来源互不串话。
- **消息。** 企微和 iLink 先对照现有协议测试。私聊附件等文字指令再提交，最后一件到达 10 秒后只提醒一次。iLink 单件上限 500 MiB，企微 30 MiB。同一回复仅跳过已发成功的同哈希图片。HTTP 200 仍检查业务码，保留脱敏错误。连接断开恢复监听，业务发送失败或结果未知时记录并停止，由人重新触发。

## 兼容与回退

1. 配置路径相对 YAML 所在目录解析。保持 `state_dir` 和账号隔离。新增来源、改名和改出口可热更新。其他修改先校验，再按需重启。
2. 两版对同一 `relay.lock` 的首字节互斥，双向测试第二个进程无法开始监听。升级前等正在进行的任务和内存暂存资料处理完毕。面板、登录启动项和服务一起切换，保留原配置路径。
3. 升级或同后端重启保留绑定。切换 Codex / OpenCode 时才全量重置，尝试归档后清除来源、固定会话、窗口运维和简报的会话 ID。保留渠道绑定、提示词、历史和简报进度。
4. 保持 `ilink/` 和 `ilink/accounts/<id>/` 两种布局，兼容 `login.dpapi`、`cursor.json` 与 `references.json`。已有登录不再触发首次问候。回退时停掉 2.0，用 1.1 接管最新兼容状态，避免倒退游标。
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
