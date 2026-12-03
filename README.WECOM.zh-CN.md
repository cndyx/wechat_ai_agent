# 微信只读 → Codex → 企业微信群

本分支基于 hcr707305003/wechat_ai_agent 0.1.7（568a1ea）开发。上游许可证与版权保留。

开发版本：`0.1.8.dev0`，尚未发布安装包。

新入口 `python -m agent_bridge.relay` 不创建个人微信发送器、UIA 控制器或工作台，不调用原版媒体下载界面。原版 CLI 的 `run` 在此分支禁用，避免误启动个人微信发送。独立 SQLite 保存待处理消息、Codex 会话绑定、企微发送队列；重启后继续处理。**当前尚未切换任何已有部署。**

## 首版范围

- 从显式指定的微信账号读取白名单联系人／群消息；群消息必须使用配置的前缀触发。
- 自己发出的消息、无法识别发送者的消息和系统消息不进入任务队列。
- 只处理文字；图片、文件、视频、语音在企微群提示“未处理媒体”，不把占位符交给模型冒充内容。只发送文字回复，暂不上传附件。
- 回复正文包含来源标签、任务标识。不同来源使用各自持久化的 Codex 对话；可指定现有 session_id。
- Codex 默认只读沙箱，禁止自动授权。依赖本机已有 Codex 登录。
- 仅调用官方企业微信群机器人 Webhook；不操作微信窗口。企业微信群的接收范围由机器人决定，请确认群成员有权看到对应来源的输出。
- “个人微信不发送”指此入口不包含个人微信发送路径，不是对人工操作或其他应用的系统级限制。

## 安装与配置

在固定目录安装源码和 Python 依赖（Windows，64 位 Python 3.11 或更新版）：

```powershell
python -m pip install -e ".[wechat,codex]"
New-Item -ItemType Directory -Force agent-workspace
Copy-Item config.wecom.example.yaml config.wecom.yaml
```

修改账号完整目录名、白名单会话及工作目录。Webhook URL 放入 `WECOM_NOTIFY_WEBHOOK` 环境变量，不写入仓库、日志或聊天。需要持久化时，在本机用户环境变量中设置；程序重启后读取。

```powershell
python -m agent_bridge.relay --config config.wecom.yaml check
python -m agent_bridge.relay --config config.wecom.yaml run
python -m agent_bridge.relay --config config.wecom.yaml status
```

`check` 仅校验配置与环境变量，不登录微信、不调用模型、不发送消息。`run` 会监听后续新消息，不补发首次启动前的历史消息。Ctrl+C 停止。`status` 只读查看收发队列数量。

## 持久化与交付语义

- `relay-data/relay.db`：收件去重、会话映射、企微发件队列。不要与原版 bridge.db 混用。
- `listener-watermark.json`：监听进度；消息先进入持久化收件箱，回调再确认。
- 收件持久化失败时冻结确认进度并停止服务；同一状态目录绑定一个微信账号，禁止跨账号复用。
- `relay.log`：按大小轮转；不记录原文、Webhook key 或服务端错误正文。数据库仍包含任务原文和回复，须保存在受信任本机。
- 每 3.2 秒至多尝试一次发件；明确的限流错误延迟重试，最多 3 次。
- 超时、响应无法解析、发送途中进程中断均记为 `unknown`，不会盲目重发。HTTP 成功且 API `errcode=0` 才记为已发送。
- 没有端到端 exactly-once 承诺。模型运行期间崩溃可能再次调用模型；网络结果未知需人工核对。首版不提供批量重发未知消息，以免重复通知。
- 当前配置移除的来源任务不会继续执行；移除的输出路由不会继续发送。
- 同一状态目录有进程锁。不要为同一个微信账号同时启动两份 relay，也不要同时让原版自动回复运行。

## 切换与验证

先在测试内部群创建机器人，将 URL 存入本机环境变量；使用一个已授权测试联系人。
切换前停止原版工作台，确认没有旧发送任务，保留原版配置和数据库以便回滚。
然后启动新版，从手机发送唯一标记文字，确认只有企微收到回复，个人微信没有新发送记录。
断开 RDP 后再测一次，只有重连前手机已收到企微通知才算通过。数据库读取在不同 Windows/RDP 环境的可用性须实测。

持久运行可由任务计划程序启动固定目录下的 `pythonw.exe -m agent_bridge.relay ... run`，设置失败重启；应使用微信所属的同一 Windows 用户。登录会话是否存在、微信是否保持登录仍影响读取。本分支不自动开启 Windows 自动登录或更改锁屏策略。

没有目标 Webhook 时只能完成离线测试，不能宣称企微实际送达。新版没有接管旧工作台的 UI 设置；配置与启动均使用上述独立入口。

## 离线验证

```powershell
python -m pytest tests/test_relay.py tests/test_cli.py tests/test_real_sdk_contracts.py tests/test_parsers.py tests/test_wechat_database.py -q
```

测试覆盖只读入口不加载个人微信发送／UI 模块、白名单和自发消息过滤、会话持久化、重复消息、重启恢复、发送结果未知、限流上限、UTF-8 分段、媒体不冒充文字输入、单实例锁和监听故障停机。模型与 HTTP 均使用替身；这些结果不代表真实微信／Codex／企微连通性已通过。
