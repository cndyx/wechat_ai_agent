"""Small, explicit WeCom commands over the relay's existing source configuration."""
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
/whoami 当前企微账号与绑定
/bind 姓名或个人微信ID（机器人私聊中绑定本人账号）
引用新群通知或来源回复后：
/enable 接入群聊
/prompt 查看提示词；/prompt set 内容 设置；/prompt default 恢复默认
/new 重置对应 Codex 对话
提示词中 <DP> 引用公司私聊默认，<DPG> 引用群聊默认，<GPT> 引用通用助手。
群内使用指令请 @机器人。'''


def save_source(service, source):
    path = service.settings.config_path
    if path:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        items = raw.setdefault('sources', [])
        item = {k: v for k, v in asdict(source).items() if v not in ('', None)}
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
    if body.get('msgtype') != 'text': return None
    private = body.get('chattype') == 'single'
    if not private and (body.get('chattype') != 'group' or body.get('chatid') != service.settings.aibot.chat_id):
        return None
    sender = (body.get('from') or {}).get('userid', '')
    msgid = body.get('msgid', '')
    text = (body.get('text') or {}).get('content', '')
    if not all(isinstance(x, str) and x.strip() for x in (sender, msgid, text)): return None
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


async def command(service, event):
    event_id, user, data = event
    # Accept a newline after /prompt as well.
    pieces = data['content'].split(maxsplit=1)
    name, argument = pieces[0], pieces[1] if len(pieces) > 1 else ''
    source = service.sources.get(user)
    try:
        if name == '/help': result = HELP
        elif name == '/sources':
            result = '\n\n'.join(f'来源：{s.label}\n来源ID：{u}' for u, s in service.sources.items()) or '尚无来源'
        elif name == '/groups':
            result = '\n\n'.join(f'群：{label}\n来源ID：{u}\n状态：{"已接入" if u in service.sources else "待接入"}'
                                  for u, label in service.discovered_groups.items()) or '尚未发现群'
        elif name == '/whoami':
            names = [p['name'] for p in service.accounts.read() if p.get('wecom_userid') == data['sender']]
            result = f"企微 userid：{data['sender']}\n绑定：{', '.join(names) or '尚未绑定'}"
        elif name == '/bind':
            if data['origin'] != 'wecom_private': raise ValueError('请在机器人私聊中使用 /bind 姓名或个人微信ID')
            person = service.accounts.bind(argument, data['sender'])
            wxid = person['wechat_id']
            if wxid not in service.sources:
                save_source(service, Source(wxid, person['name']))
                if service.listener: service.listener.add_listener(wxid, service.ingest)
            result = f"已绑定 {person['name']}：个人微信消息的回复将发送到你的企微私聊。"
        elif name == '/status':
            result = ('监听运行中；正在处理：' + (service.active_user or '无')) if not source else (
                f'来源：{source.label}\n来源ID：{user}\nCodex：{service.sessions.get(user) or source.session_id or "尚未创建"}\n'
                f'提示词：{"独立" if source.instructions.strip() else "群聊默认" if user.endswith("@chatroom") else "私聊默认"}')
        elif name == '/enable':
            if user not in service.discovered_groups: raise ValueError('请引用新群通知后发送 /enable')
            if not source:
                source = Source(user, service.discovered_groups[user], prefix='/ai')
                save_source(service, source)
                if service.listener: service.listener.add_listener(user, service.ingest)
            result = f'已接入：{source.label}\n来源ID：{user}\n普通消息作为背景，/ai 立即请求，静默3分钟后处理。'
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
                source = Source(user, service.discovered_groups[user], prefix='/ai')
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
    await service.deliver(result, '', event_id, target=data.get('reply_target', ''))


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
