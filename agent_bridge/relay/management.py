"""Small, explicit WeCom and iLink commands over the relay's existing source configuration."""
import asyncio
from dataclasses import asdict, replace
import hashlib
import json
import re
import yaml

from .history import write_json
from .settings import Source

HELP = '''指令菜单
/help 帮助
/status 运行状态；引用来源消息可查看对应会话
/sources 来源列表
/groups 已发现的群
/whoami 当前账号与绑定
/bind 获取绑定指令；复制到个人微信私聊中发送
/clear 清空私聊待提交消息及绑定个微暂存内容，不重置对话
/new 重置对话，私聊会收到使用提示和问候
引用新群通知或来源回复后：
/enable 接入群聊
/prompt 查看提示词；/prompt set 内容 设置；/prompt default 恢复默认
/newall 管理员重置全部 iLink 对话，逐人发送重置通知和使用提示
提示词中 <DP> 引用公司私聊默认，<DPG> 引用群聊默认，<GPT> 引用通用助手。
群内使用指令请 @机器人。'''


def bound_personal_sources(service, user):
    return [s for s in service.sources.values() if s.conversation.startswith('wxid_') and s.reply_to == user]


def personal_chat(nickname, bound=False):
    if nickname:
        return f"「{nickname}」"
    return "已绑定的个人微信私聊" if bound else "已接入的个人微信私聊"


def private_help(origin, *, bound=False, nickname=""):
    def heading(icon, label):
        # iLink can display the literal text, so the heading must work without Markdown.
        return f"{icon}【{label}】\n━━━━━━━━━━" if origin == 'ilink' else f"**{label}**"

    usage = "打字或发语音提问、下指令。"
    batch = (heading("📎", "批量处理图片和文件") + "\n"
             "可连续发图或文件，发文字指令后一起处理。\n"
             "停顿 10 秒会提示已收数量，可继续添加。")

    sections = [heading("📌", "使用提示") + "\n" + usage, batch]
    if origin == 'ilink':
        chat = personal_chat(nickname, bound)
        if bound:
            forwarding = f"把资料转发给{chat}，回这里提问。"
        else:
            forwarding = (f"发 /bind，把完整绑定指令发给{chat}。\n"
                          f"绑定后，把资料转发给{chat}，回这里提问。")
        sections.append(heading("📥", "想转发资料进来？") + "\n" + forwarding
                        + "\n注：暂不支持读取合并转发中的文件。")
    sections.append(heading("⚡", "常用指令") + "\n"
                    "/new 新建对话\n"
                    "/clear 清空待提交内容\n"
                    "/prompt set 内容　设置提示词\n"
                    "/help 全部指令")
    return "\n\n".join(sections)


def save_source(service, source):
    path = service.settings.config_path
    if path:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        items = raw.setdefault('sources', [])
        item = {k: v for k, v in asdict(source).items() if v not in ('', None)}
        if 'group_prefix' in raw: item.pop('prefix', None)
        for i, old in enumerate(items):
            if old['conversation'] == source.conversation:
                items[i] = item
                break
        else:
            items.append(item)
        temp = path.with_suffix('.yaml.tmp')
        temp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding='utf-8')
        temp.replace(path)
    service.sources[source.conversation] = source


def bind_personal(service, user, content):
    parts = content.split()
    if len(parts) != 2:
        raise ValueError('用法：/bind 完整的iLink会话ID')
    target = parts[1]
    if target not in service.sources or not target.startswith('ilink:'):
        raise ValueError('未找到此 iLink 来源，请从 iLink 的 /bind 回复中复制完整指令')
    source = service.sources.get(user)
    if source is None or not user.startswith('wxid_'):
        raise ValueError('请在已接入的个人微信私聊中绑定')
    save_source(service, replace(source, reply_to=target))


def quote_target(service, body):
    quote = body.get('quote') or {}
    text = (quote.get('text') or {}).get('content', '')
    ids = set(re.findall(r'^来源ID[：:]\s*(\S+)', text, re.M))
    if len(ids) == 1:
        user = next(iter(ids))
        return user if user in service.sources or user in service.discovered_groups else ''
    if ids: return ''
    label = re.match(r'^来源[：:]\s*([^\r\n]+)\r?\n任务[：:]\s*[0-9a-f]{12}', text.strip())
    if label:
        matches = [u for u, s in service.sources.items() if s.label == label[1].strip()]
        if len(matches) == 1: return matches[0]
    return ''


def incoming(service, frame):
    body = frame.get('body') or {}
    private = body.get('chattype') == 'single'
    media = private and body.get('msgtype') in ('image', 'file', 'mixed', 'voice')
    if not media and body.get('msgtype') != 'text': return None
    if not private and (body.get('chattype') != 'group' or body.get('chatid') != service.settings.aibot.chat_id):
        return None
    sender = (body.get('from') or {}).get('userid', '')
    msgid = body.get('msgid', '')
    text = '' if media else (body.get('text') or {}).get('content', '')
    if not all(isinstance(x, str) and x.strip() for x in (sender, msgid)): return None
    if not media and (not isinstance(text, str) or not text.strip()): return None
    content = re.sub(r'(?<!\S)@\S+\s*', '', text).strip() if not private else text.strip()
    if not private and not re.search(r'(?:^|\s)@\S+', text): return None
    if not private and not content.startswith('/'): return None
    if not private and content == '/new' and not re.search(r'^来源ID[：:]', ((body.get('quote') or {}).get('text') or {}).get('content', ''), re.M):
        return None  # Preserve immediate source/daily reset handling.
    user = 'wecom:' + sender if private else quote_target(service, body)
    if private and user not in service.sources:
        person = next((p for p in service.accounts.read() if p.get('wecom_userid') == sender), {})
        save_source(service, Source(user, person.get('name', sender) + ' 企微私聊'))
    event_id = hashlib.sha256(('wecom:' + (sender if private else service.settings.aibot.chat_id) + ':' + msgid).encode()).hexdigest()
    data = dict(kind='文本', content=content, sender=sender,
                origin='wecom_private' if private else 'wecom', reply_target=sender if private else '')
    if content.startswith('/') and (content != '/new' or user not in service.sources):
        data['management_command'] = True
    return event_id, user, data


def is_admin(service, user, data):
    for person in service.accounts.read():
        if person.get('bridge_admin') is not True:
            continue
        if data.get('origin') == 'wecom_private' and user == 'wecom:' + person.get('wecom_userid', ''):
            return True
        if data.get('origin') == 'ilink':
            bound = service.sources.get(person.get('wechat_id', ''))
            if user == person.get('ilink_conversation') or (bound and bound.reply_to == user):
                return True
    return False


async def command(service, event):
    event_id, user, data = event
    # Accept a newline after /prompt as well.
    pieces = data['content'].split(maxsplit=1)
    name, argument = (pieces[0] if pieces else ''), pieces[1] if len(pieces) > 1 else ''
    source = service.sources.get(user)
    try:
        if name == '/help': result = HELP
        elif name == '/newall':
            if not is_admin(service, user, data):
                raise ValueError('仅管理员可使用 /newall。')
            if argument:
                raise ValueError('用法：/newall')
            result = await service.reset_all_ilink(event)
        elif name == '/clear':
            if not source or data.get('origin') not in {'ilink', 'wecom_private'}:
                raise ValueError('请在私聊中发送 /clear。')
            if not data.get('waiting_cleared'):
                service.clear_waiting(user)
            result = '已清空待提交消息及绑定的个微暂存内容；对话未重置。' if data.get('origin') == 'ilink' else '已清空待提交消息；对话未重置。'
        elif name == '/sources':
            result = '\n\n'.join(f'来源：{s.label}\n来源ID：{u}' for u, s in service.sources.items()) or '尚无来源'
        elif name == '/groups':
            result = '\n\n'.join(f'群：{label}\n来源ID：{u}\n状态：{"已接入" if u in service.sources else "待接入"}'
                                  for u, label in service.discovered_groups.items()) or '尚未发现群'
        elif name == '/whoami':
            bound = [s.label for s in service.sources.values() if s.reply_to == user]
            result = f"账号：{user}\n绑定来源：{', '.join(bound) or '尚未绑定'}"
        elif name == '/bind':
            if data['origin'] != 'ilink':
                raise ValueError('请先在 iLink 中发送 /bind，再将返回的指令发送到已接入的个人微信私聊。')
            chat = personal_chat(service.self_nickname)
            if argument:
                raise ValueError(f'请把这条绑定指令发给{chat}。')
            # Only the recipient's contact QR belongs here, never an iLink login QR.
            qr = next((p for ext in ('png', 'jpg', 'jpeg')
                       if (p := service.settings.state_dir / f'wechat-contact-qr.{ext}').is_file()), None)
            guide = f'请复制下一条指令，发给{chat}。\n回这里发 /status 查看绑定结果。'
            if await service.send_reply(guide, '', event_id, user, data, source) != 'sent':
                return
            status = await service.send_reply(f'/bind {user}', '', event_id, user, data, source)
            if status == 'sent' and qr and data.get('context_token'):
                await service.send_reply('', '', event_id, user, data, source, generated=(str(qr),))
            return
        elif name == '/status':
            result = ('监听运行中；正在处理：' + (service.active_user or '无')) if not source else (
                f'来源：{source.label}\n来源ID：{user}\n{service.settings.backend_name}：{service.sessions.get(user) or source.session_id or "尚未创建"}\n'
                f'提示词：{"独立" if source.instructions.strip() else "群聊默认" if user.endswith("@chatroom") else "私聊默认"}')
            if data.get('origin') == 'ilink':
                bound = bound_personal_sources(service, user)
                count = sum(len(service.personal_context.get(s.conversation, [])) for s in bound)
                result += ('\n绑定来源：' + '、'.join(s.label for s in bound) + f'\n个人微信背景：{count} 条待提交') if bound else '\n尚未绑定个人微信，请发送 /bind。'
        elif name == '/enable':
            if user not in service.discovered_groups: raise ValueError('请引用新群通知后发送 /enable')
            if not source:
                source = Source(user, service.discovered_groups[user], prefix=service.settings.group_prefix)
                save_source(service, source)
                if service.listener: service.listener.add_listener(user, service.ingest)
            result = f'已接入：{source.label}\n来源ID：{user}\n普通消息作为背景，{source.prefix} 立即请求，静默3分钟后处理。'
        elif name == '/prompt':
            value = None
            if argument:
                parts = argument.split(maxsplit=1)
                if argument == 'default':
                    value = ''
                elif parts[0] == 'set' and len(parts) == 2 and parts[1].strip():
                    value = parts[1]
                else:
                    raise ValueError('用法：/prompt 查看；/prompt set 内容 设置；/prompt default 恢复默认。<DP> 为公司私聊默认，<DPG> 为群聊默认，<GPT> 为通用助手。')
            if not source and user in service.discovered_groups and value is not None:
                source = Source(user, service.discovered_groups[user], prefix=service.settings.group_prefix)
                save_source(service, source)
                if service.listener: service.listener.add_listener(user, service.ingest)
            if not source: raise ValueError('请引用新群通知或来源回复后使用 /prompt')
            if value is not None:
                source = replace(source, instructions=value)
                save_source(service, source)
                adapter = service.source_adapters.pop(user, None)
                if adapter: await adapter.close()
                result = '提示词已保存，下次请求生效。'
            else:
                result = service.settings.effective_for(user, source.instructions)
            result = f'来源：{source.label}\n来源ID：{user}\n' + result
        elif name == '/new':
            if not source: raise ValueError('请引用要重置的来源回复')
            service.clear_private(user)
            await service.reset_conversation(event)
            return
        else: result = '未知指令。发送 /help 查看菜单。'
    except ValueError as exc:
        result = str(exc)
    await service.send_reply(result, '', event_id, user, data, source)


async def discover(service, db):
    path = service.settings.state_dir / 'groups.json'
    service.discovered_groups = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    while True:
        try:
            groups = await asyncio.to_thread(db.get_groups)
            for group in groups:
                user, label = group['username'], group['name']
                if user in service.discovered_groups: continue
                service.discovered_groups[user] = label
                write_json(path, service.discovered_groups)
                if user in service.sources: continue
                await service.deliver(f'发现微信群：{label}\n来源ID：{user}\n引用此消息并 @机器人：/enable 接入；接入后 /prompt set 内容 设置提示词；/help 查看指令。', '', 'group-' + user)
        except asyncio.CancelledError: raise
        except Exception as exc:
            service.log_management_error('Group discovery', exc)
        await asyncio.sleep(30)
