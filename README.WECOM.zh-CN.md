# 微信只读 → Codex → 企业微信群

基于 hcr707305003/wechat_ai_agent 0.1.7（568a1ea），当前开发版 `0.1.8.dev1`。保留上游代码和版权，尚无新版安装包。

新版入口 `python -m agent_bridge.relay` 读取白名单微信消息，交给对应 Codex 对话，生成后直接调用企业微信群机器人 Webhook。它不创建个人微信发送器、不操作微信窗口，本分支原版 `run` 入口禁用。原版管理面板不适用于新版。

## 保留什么

- YAML 配置：明确账号、白名单联系人／群、工作目录和企微目标。Webhook URL 只放在对应环境变量中。
- `relay-data/sessions.json`：微信联系人与 Codex 会话 ID 的绑定，重启后接着同一对话。
- `relay-data/listener-watermark.json`：沿用监听器的读取进度，首次启动从后续新消息开始。
- `relay.log`：轮转日志，只记录错误类型和发送结果，不记录消息正文或 Webhook key。读取器仍会生成本地数据库解密缓存。

没有持久化收件箱／发件箱、自动重试或任务恢复。接收与处理之间只做内存交接，依次处理。处理失败只记日志；企微发送每段只尝试一次，失败或结果不明则停止本次剩余分段，由人检查后重新触发。保留简单的发送间隔和文字分段。

**读取进度表示已接收，不表示已回复。** 进程崩溃可能丢失正在处理或内存中等待的消息；读取进度尚未落盘时也可能重复读取。不承诺消息可靠交付或绝不重复。这是当前个人测试版有意接受的取舍。

只处理文字。图片、文件、视频、语音只提示未处理，不解析、不上传附件。过滤自发、系统及发送者不明的消息；群聊需要前缀触发。Codex 默认只读、禁止自动授权。该入口不会发送个人微信消息，但不限制人工或其他应用的行为。

## 配置和运行

在固定源码目录安装依赖，使用独立于现有运行版本的环境：

```powershell
python -m pip install -e ".[wechat,codex]"
New-Item -ItemType Directory -Force agent-workspace
Copy-Item config.wecom.example.yaml config.wecom.yaml
```

编辑账号目录名、会话白名单和目标群环境变量名，将真实 Webhook 存入本机用户环境变量，例如 `WECOM_NOTIFY_WEBHOOK`。不要提交真实配置、会话绑定、缓存或密钥。

```powershell
python -m agent_bridge.relay --config config.wecom.yaml check
python -m agent_bridge.relay --config config.wecom.yaml run
```

`check` 不读微信、不调用模型、不发消息。`run` 持续运行，Ctrl+C 停止；同一状态目录只允许一个实例。运行失败查看日志，已移除原来的队列 `status` 命令。此前开发版尚未启用；旧 `relay.db` 不被读取、回放或自动迁移。

切换前停止原版自动回复。用手机发测试文字，确认只有企微收到回复；断开 RDP 后应在重连前从手机确认送达。当前尚未配置真实企微 Webhook，未完成这两项实机测试。

需要长期运行时可用任务计划程序启动固定目录的上述命令、使用微信所属 Windows 用户；这不增加任务可靠交付保证，也不自动改变登录、锁屏或休眠设置。

## 离线测试

```powershell
python -m pytest tests/test_relay.py tests/test_cli.py tests/test_real_sdk_contracts.py tests/test_parsers.py tests/test_wechat_database.py -q
```

测试使用模型和网络替身，验证会话恢复、直接发送、失败不重试、无消息落库、过滤规则及个人微信发送隔离。结果不代表真实微信、Codex、企微连通性已验证。
