"""Employee-facing message templates. Protocol markers are parsed before formatting."""
from dataclasses import dataclass

WECHAT_BOT_QR = '<wechat_bot.qr>'
NO_REPLY = '[[NO_REPLY]]'


@dataclass(frozen=True)
class MessageTemplates:
    cc_message: str = '【抄送】这是一条来自👤<source.name>对话中的抄送消息。如需追问，请引用本条消息。\n源对话 ID：<session.id>\n━━━━━━━━━━\n<message.text>'
    cc_failed: str = '❌抄送未完成（<recipient.name>）：<error.reason>。'
    ilink_reply: str = '<message.text>'
    ilink_progress: str = '✍️正在处理中：<message.text>'
    wecom_reply: str = '💬来源：<source.name>\n任务：<task.id>\n━━━━━━━━━━\n<message.text>'
    wecom_progress: str = '💬来源：<source.name>\n任务：<task.id>\n━━━━━━━━━━\n✍️正在处理中：\n<message.text>'
    daily_report: str = '📊每日简报\n源对话 ID：<session.id>\n━━━━━━━━━━\n<message.text>'
    daily_footer: str = '以上为每日简报，无需回复。'
    file_citation: str = '（来源：<file.reference>）'
    attachment_reminder: str = '已收到<file.count>个📎图片/文件，请给出指令开始处理或继续增加附件。'
    reset_all: str = '🔔管理员已重置全部 iLink 对话。\n\n<message.guide>'
    reset_success: str = '✅已重置，旧对话已归档。'
    reset_busy: str = '⚠️已重置，旧对话被其他 Codex 进程占用，未能归档。请在占用该对话的客户端归档。'
    reset_archive_failed: str = '⚠️已重置，旧对话未能归档，详情已记录日志。'
    reset_failed: str = '❌重置未完成，请查看运行日志后重试。'
    reset_all_failed: str = '❌部分重置失败：<reset.names>；未广播完成通知，请查看日志。'
    reset_summary: str = '📋已重置全部 <reset.total> 个 iLink 对话，通知发送成功 <reset.sent>/<reset.total>。'
    reset_issue: str = '⚠️<reset.status>：<reset.names>'
    session_busy: str = '⚠️对话被其他进程占用，请在管理面板检查并解除占用。'
    health_alert: str = '⚠️Bridge 报警：以下部分已连续异常至少 30 分钟：\n<service.failures>'
    local_alert: str = '<message.text>\n⚠️远程通知未确认送达，请检查管理面板。'
    service_stopped: str = '⚠️Bridge 报警：服务进程异常退出已超过 30 分钟，请重新启动服务。'
    no_model_text: str = '⚠️Agent 已完成任务，但没有返回文本结果。'

    usage_ilink: str = """📌【使用提示】
━━━━━━━━━━
打字或发语音提问、下指令。

📎【批量处理图片和文件】
━━━━━━━━━━
可连续发图或文件，发文字/语音指令后一起处理。

📥【想转发资料进来？】
━━━━━━━━━━
发送 /bind，添加👤DX助理的微信小号到联系人。
绑定后，把资料转发给👤"<wechat_bot.name>"，回这里提问。

⚡【常用指令】
━━━━━━━━━━
/new 新建对话
/bind 开始绑定流程
/prompt set 内容　设置提示词
/help 全部指令"""
    usage_ilink_bound: str = """📌【使用提示】
━━━━━━━━━━
打字或发语音提问、下指令。

📎【批量处理图片和文件】
━━━━━━━━━━
可连续发图或文件，发文字/语音指令后一起处理。

📥【想转发资料进来？】
━━━━━━━━━━
把资料转发给👤"<wechat_bot.name>"，回这里提问。
注：合并转发中的文件可能无法读取。

⚡【常用指令】
━━━━━━━━━━
/new 新建对话
/clear 清空待提交内容
/prompt set 内容　设置提示词
/help 全部指令"""
    usage_wecom: str = """**📌使用提示**
打字或发语音提问、下指令。

**📎批量处理图片和文件**
可连续发图或文件，发文字/语音指令后一起处理。

**⚡常用指令**
/new 新建对话
/clear 清空待提交内容
/prompt set 内容　设置提示词
/help 全部指令"""
    command_help: str = """📋【指令菜单】
━━━━━━━━━━
/help 帮助
/status 查看当前会话状态
/whoami 当前账号与绑定
/bind 获取绑定指令，复制到个人微信私聊发送
/clear 清空待提交内容及绑定的个微暂存资料，保留对话
/new 重置对话，私聊会收到使用提示
/prompt 查看提示词
/prompt set 内容　设置提示词
/prompt default 恢复默认提示词

👥【来源与群聊】
━━━━━━━━━━
/sources 来源列表
/groups 已发现的群
/enable 引用新群通知接入群聊
/newall 管理员重置全部 iLink 对话并通知各用户
企微群内使用指令请 @机器人。

💡【角色】
━━━━━━━━━━
<role.private> 公司私聊
<role.group> 群聊
<role.general> 通用助手"""
    bind_guide: str = '请复制下一条指令，发给👤"<wechat_bot.name>"。\n回这里发 /whoami 查看绑定结果。\n' + WECHAT_BOT_QR
    bind_command: str = '/bind <source.id>'
    bind_redirect: str = '请把这条绑定指令发给👤"<wechat_bot.name>"。'
    bind_channel: str = '💡请先在 iLink 中发送 /bind，再将返回的指令发送到已接入的个人微信私聊。'
    clear_ilink: str = '✅已清空待提交消息及绑定的个微暂存内容；对话未重置。'
    clear_wecom: str = '✅已清空待提交消息；对话未重置。'
    clear_private: str = '💡请在私聊中发送 /clear。'
    command_identity: str = '👤账号：<source.id>\n绑定来源：<binding.names>'
    source_ref: str = '来源ID：<source.id>'
    status_active: str = '✅监听运行中；正在处理：<service.active_user>'
    status_source: str = '📋来源：<source.name>\n<source.reference>\n<session.backend>：<session.id>\n提示词：<source.role>'
    status_unbound: str = '💡尚未绑定个人微信，请发送 /bind。'
    source_item: str = '💬来源：<source.name>\n<source.reference>'
    group_item: str = '👥群：<source.name>\n<source.reference>\n状态：<source.status>'
    groups_empty: str = '👥尚未发现群'
    group_found: str = '🔔发现微信群：<source.name>\n<source.reference>\n引用此消息发送 /enable 接入群聊。企微群内请 @机器人。'
    group_enabled: str = '✅已接入：<source.name>\n<source.reference>\n👥群聊静默 3 分钟后，集中处理新消息。\n💬在群内发送「<source.prefix> 提示词」可立即提交指令。'
    command_quote: str = '💡请在收到新群通知的会话中引用该通知，发送 <command.name>。'
    prompt_current: str = '📝来源：<source.name>\n<source.reference>\n<message.text>'
    prompt_saved: str = '✅提示词已保存，下次请求生效。'
    prompt_usage: str = """💡【提示词设置】
/prompt 查看
/prompt set 内容　设置
/prompt default 恢复默认

<role.private> 公司私聊
<role.group> 群聊
<role.general> 通用助手"""
    newall_admin: str = '⚠️仅管理员可使用 /newall。'
    command_unknown: str = '💡指令或参数有误。发送 /help 查看菜单。'


DIALOG_LABELS = {
    'usage_ilink': '使用提示 · iLink 未绑定',
    'usage_ilink_bound': '使用提示 · iLink 已绑定',
    'usage_wecom': '使用提示 · 企微私聊',

    'attachment_reminder': '附件提醒 · 10 秒',
    'ilink_progress': 'iLink 进度',
    'ilink_reply': 'iLink 回复',
    'wecom_progress': '群聊与企微进度',
    'wecom_reply': '群聊与企微回复',
    'file_citation': '文件来源标注',

    'cc_message': '抄送消息',
    'cc_failed': '抄送未完成',

    'daily_report': '每日简报抄送',
    'daily_footer': '简报后缀',

    'session_busy': '对话占用提醒',
    'no_model_text': '模型没有返回文字',

    'health_alert': '服务异常报警',
    'local_alert': '本机报警附言',
    'service_stopped': '服务退出报警',
}

MENU_LABELS = {
    'command_help': '/help 指令菜单',

    'bind_guide': '/bind 绑定说明',
    'bind_command': '/bind 绑定指令',
    'bind_redirect': '/bind 发错位置',
    'bind_channel': '/bind 企微说明',

    'reset_success': '/new 归档完成',
    'reset_busy': '/new 旧对话占用',
    'reset_archive_failed': '/new 归档失败',
    'reset_failed': '/new 重置失败',

    'clear_ilink': '/clear 清空 · iLink',
    'clear_wecom': '/clear 清空 · 企微私聊',
    'clear_private': '/clear 私聊限定',

    'prompt_current': '/prompt 提示词回复',
    'prompt_saved': '/prompt 保存结果',
    'prompt_usage': '/prompt 用法',

    'command_identity': '/whoami 当前账号',
    'status_active': '/status 监听状态',
    'status_source': '/status 来源状态',
    'status_unbound': '/status 未绑定附言',

    'source_ref': '管理消息 · 来源标识',
    'source_item': '/sources 来源条目',

    'group_found': '发现微信群通知',
    'group_item': '/groups 群条目',
    'groups_empty': '/groups 未发现群',
    'group_enabled': '/enable 接入成功',

    'reset_all': '/newall 重置通知',
    'reset_summary': '/newall 通知汇总',
    'reset_issue': '/newall 通知异常',
    'reset_all_failed': '/newall 重置失败',
    'newall_admin': '/newall 权限提示',

    'command_quote': '指令缺少引用',
    'command_unknown': '指令或参数有误',
}

MESSAGE_LABELS = {**DIALOG_LABELS, **MENU_LABELS}

MESSAGE_HINTS = {
    'cc_message': '每段抄送均包含正文和源对话 ID。\n<source.name> 是发送者或来源，<recipient.name> 是收件人。',
    'cc_failed': '抄送未完成时向发起人说明原因。\n<error.reason> 是标记、联系人匹配或发送环节的错误信息。',
    'ilink_reply': 'LLM 的回复正文发回 iLink 时使用的格式。',
    'ilink_progress': '每次进度更新时向用户发送一次。\n长消息分段时不重复前缀。',
    'wecom_reply': '个人微信群和企微会话的回复格式。\n每段保留来源名、任务 ID 和正文。',
    'wecom_progress': '个人微信群和企微会话的进度格式。\n每段保留来源名、任务 ID 和正文。',
    'daily_report': '逐一抄送至简报接收组，每段附源对话 ID。\n<recipient.name> 是收件人，<source.name> 是每日简报。',
    'daily_footer': '简报正文全部发出后，另发一条消息。留空不发。',
    'file_citation': '将模型的文件引用显示为文件名、工作表和单元格范围。',
    'attachment_reminder': 'iLink 或企微私聊连续接收附件，10 秒未收到新内容时发送。\n留空关闭提醒。',
    'reset_all': '重置全部 iLink 对话后逐人发送。\n<message.guide> 按个人微信绑定情况选择使用提示。',
    'reset_success': '重置且旧会话归档成功。',
    'reset_busy': '重置成功，原会话仍被其他客户端占用。',
    'reset_archive_failed': '重置成功，旧会话未能归档。',
    'reset_failed': '无法完成单个会话重置时发送。',
    'reset_all_failed': '重置未全部完成时返回给管理员。',
    'reset_summary': '发送全部重置通知后返回给管理员。',
    'reset_issue': '按发送失败、发送未确认分别列出通知对象。',
    'session_busy': '当前会话被其他进程占用时发送。',
    'health_alert': '连续异常达到 30 分钟时通知管理员。\n每行一个异常项目。',
    'local_alert': '远程报警未确认送达时显示在本机。',
    'service_stopped': '服务进程退出超过 30 分钟时由管理面板在本机显示。',
    'no_model_text': '模型结束任务但未返回文字时使用。\n仅有图片时直接发送图片。',
    'usage_ilink': '未绑定个人微信时，首次接入、/new 或 /newall 后发送。\n<wechat_bot.name> 是接收转发的个人微信小号昵称。',
    'usage_ilink_bound': '已绑定个人微信时，/new 或 /newall 后发送。\n<wechat_bot.name> 是接收转发的个人微信小号昵称。',
    'usage_wecom': '企微私聊 /new 后发送，支持 Markdown。',
    'command_help': '用户查询全部指令。\n这里的 <role.private> 等写法会原样显示。',
    'bind_guide': '先发说明，再单发绑定指令。\n<wechat_bot.name> 是个人微信小号昵称。\n<wechat_bot.qr> 单独占一行，指令后另发二维码图片。删除该行可关闭图片。',
    'bind_command': '单独发送，便于复制到个人微信。\n以 /bind 和空格开头，保留 <source.id>。',
    'bind_redirect': '完整绑定指令误发回 iLink 时提示正确的接收账号。',
    'bind_channel': '在企微使用 /bind 时发送。',
    'clear_ilink': '清空 iLink 待提交内容和绑定的个人微信资料后发送。',
    'clear_wecom': '清空企微私聊的待提交内容后发送。',
    'clear_private': '在不能执行清空的会话中使用 /clear 时发送。',
    'command_identity': '显示当前账号及已绑定的来源。\n<source.id> 是入口 ID，<binding.names> 是已绑定的来源名称。',
    'source_ref': '在管理消息中标注来源的入口 ID。\n<source.reference> 由此模板生成。',
    'status_active': '未指定来源时显示当前处理中的会话。',
    'status_source': '显示来源的模型后端、会话 ID 和角色。\niLink 未绑定时附加绑定提示。',
    'status_unbound': 'iLink 未绑定个人微信时附加。',
    'source_item': '每个来源一条，条目之间空一行。',
    'group_item': '每个群一条，条目之间空一行。',
    'groups_empty': '群列表为空时发送。',
    'group_found': '发现新群时通知所选出口。\n只通知尚未接入的个人微信群。',
    'group_enabled': '群聊接入后发送。\n<source.prefix> 是群聊触发前缀。',
    'command_quote': '使用 /enable 时未识别到新群通知。',
    'prompt_current': '查看或修改来源提示词时发送。\n<message.text> 是当前提示词或保存结果。',
    'prompt_saved': '设置或恢复提示词后填入提示词回复正文。',
    'prompt_usage': '/prompt 参数有误时发送。\n角色变量原样显示。',
    'newall_admin': '非管理员请求重置全部 iLink 会话时发送。',
    'command_unknown': '未识别的指令或多余参数使用同一条提示。',
}

MESSAGE_REQUIRED = {
    'cc_message': ('session.id', 'message.text'),
    'cc_failed': ('error.reason',),
    'ilink_reply': ('message.text',),
    'ilink_progress': ('message.text',),
    'wecom_reply': ('source.name', 'task.id', 'message.text'),
    'wecom_progress': ('source.name', 'task.id', 'message.text'),
    'daily_report': ('session.id', 'message.text'),
    'health_alert': ('service.failures',),
    'local_alert': ('message.text',),
    'bind_command': ('source.id',),
    'source_ref': ('source.id',),
    'status_source': ('source.reference',),
    'source_item': ('source.reference',),
    'group_item': ('source.reference',),
    'group_found': ('source.reference',),
    'group_enabled': ('source.reference',),
    'prompt_current': ('source.reference', 'message.text'),
}

MESSAGE_EXAMPLES = {
    'session': dict(backend='Codex', id='01234567-89ab-7cde-8012-3456789abcde'),
    'task': dict(id='8ab421f3d962'),
    'recipient': dict(name='李四'),
    'source': dict(reference='来源ID：123@chatroom', role='群聊默认', status='已接入', prefix='/ai', id='123@chatroom'),
    'error': dict(reason='iLink 未连接'),
    'message': dict(guide='📌【使用提示】\n打字或发语音提问、下指令。'),
    'file': dict(count=3, reference='装箱单.xlsx · 清单 · A1:D5'),
    'command': dict(name='/enable'),
    'reset': dict(status='发送失败', names='李四、王五', total=5, sent=3),
    'service': dict(active_user='123@chatroom', failures='企微机器人\n个人微信监听线程'),
    'wechat_bot': dict(name='DX助理', qr='（绑定指令后另发微信二维码图片）'),
    'binding': dict(names='张三'),
}
