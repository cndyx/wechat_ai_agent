"""Small, explicit WeCom and iLink commands over the relay's existing source configuration."""
import asyncio
from dataclasses import asdict, replace
import hashlib
import json
import re
import yaml

from .history import write_json
from .messages import WECHAT_BOT_QR
from .settings import AddedPrompts, Source, render_template, ROLE_NAMES, split_source_role, is_group


def bound_personal_sources(service, user):
    return [s for s in service.sources.values() if s.conversation.startswith('wxid_') and s.reply_to == user]


def wechat_bot_fields(nickname, bound=False, state_dir=None):
    name = nickname or ('已绑定的个人微信私聊' if bound else '已接入的个人微信私聊')
    qr = None
    if state_dir:
        qr = next((p for ext in ('png', 'jpg', 'jpeg')
                   if (p := state_dir / f'wechat-contact-qr.{ext}').is_file()), None)
    return dict(name=name, qr=qr)


def private_help(origin, *, bound=False, nickname="", settings=None):
    key = 'usage_wecom'
    if origin == 'ilink':
        key = 'usage_ilink_bound' if bound else 'usage_ilink'
    wechat_bot = wechat_bot_fields(nickname, bound)
    if settings is None:
        return render_template(getattr(AddedPrompts, key), wechat_bot=wechat_bot)
    return settings.message(key, wechat_bot=wechat_bot)


def source_fields(service, user, label, **fields):
    reference = service.settings.message('source_ref', source=dict(id=user))
    return dict(name=label, reference=reference, **fields)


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
    target = next((u for u in service.sources if u.startswith('ilink:') and
                   service.settings.message('bind_command', source=dict(id=u)).strip() == content),
                  parts[1] if len(parts) == 2 else '')
    if target not in service.sources or not target.startswith('ilink:'):
        raise ValueError('未找到此 iLink 来源，请从 iLink 的 /bind 回复中复制完整指令')
    save_source(service, replace(service.sources[user], reply_to=target))


def quote_target(service, text):
    known = service.sources.keys() | service.discovered_groups.keys()
    ids = set(re.findall(r'^来源ID[：:]\s*(\S+)', text, re.M))
    marker = service.settings.added_prompts.source_ref
    if text and (not ids or marker != AddedPrompts.source_ref):
        # Match the configured ID in place, never a shorter ID with the same prefix.
        before, after = marker.split('<source.id>')
        start = re.escape(before) or r'(?<![a-zA-Z0-9_:@.-])'
        end = re.escape(after) or r'(?![a-zA-Z0-9_:@.-])'
        pattern = start + r'([a-zA-Z0-9_.-]+@chatroom)' + end
        ids = set(re.findall(pattern, text)) or ids
    return next(iter(ids)) if len(ids) == 1 and ids <= known else None


def incoming(service, frame):
    body = frame.get('body') or {}
    private = body.get('chattype') == 'single'
    sender = (body.get('from') or {}).get('userid', '')
    msgid = body.get('msgid', '')
    kind = body.get('msgtype')
    if not all(isinstance(x, str) and x.strip() for x in (sender, msgid)):
        return None
    text = (body.get('text') or {}).get('content', '')
    quoted = ((body.get('quote') or {}).get('text') or {}).get('content', '')
    if private:
        if kind not in ('text', 'image', 'file', 'mixed', 'voice'):
            return None
        if kind == 'text' and (not isinstance(text, str) or not text.strip()):
            return None
        channel = 'wecom:' + sender
        content = text.strip() if kind == 'text' else ''
        if channel not in service.sources:
            person = next((p for p in service.accounts.read() if p.get('wecom_userid') == sender), {})
            save_source(service, Source(channel, person.get('name', sender) + ' 企微私聊'))
    else:
        chat = body.get('chatid')
        if body.get('chattype') != 'group' or not chat or kind not in ('text', 'mixed'):
            return None
        if kind == 'mixed':
            text = '\n'.join(item['text']['content'] for item in body['mixed']['msg_item'] if item['msgtype'] == 'text')
        content, mentioned = re.subn(r'(?<!\S)@\S+\s*', '', text, count=1)
        content = content.strip()
        if not mentioned or (kind == 'text' and not content):
            return None
        channel = 'wecom:group:' + chat
        if channel not in service.sources:
            save_source(service, Source(channel, '企微群聊 · ' + chat[-6:]))
    data = dict(kind='文本', sender=sender, content=content, origin='wecom_private' if private else 'wecom_group',
                reply_target=sender if private else channel)
    if content == '/enable':
        data['enable_target'] = quote_target(service, quoted)
    elif not private and quoted:
        data['quoted'] = quoted
    if content.startswith('/') and content != '/new':
        data['management_command'] = True
    event_id = hashlib.sha256((channel + ':' + msgid).encode()).hexdigest()
    return event_id, channel, data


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
    message = service.settings.message
    try:
        if name == '/help': result = message('command_help')
        elif name == '/newall':
            if not is_admin(service, user, data):
                raise ValueError(message('newall_admin'))
            if argument:
                raise ValueError(message('command_unknown'))
            result = await service.reset_all_ilink(event)
        elif name == '/clear':
            if not source or data.get('origin') not in {'ilink', 'wecom_private'}:
                raise ValueError(message('clear_private'))
            if not data.get('waiting_cleared'):
                service.clear_waiting(user)
            result = message('clear_ilink' if data['origin'] == 'ilink' else 'clear_wecom')
        elif name == '/sources':
            result = '\n\n'.join(message('source_item', source=source_fields(service, u, s.label))
                                 for u, s in service.sources.items())
        elif name == '/groups':
            result = '\n\n'.join(
                message('group_item', source=source_fields(service, u, label, status='已接入' if u in service.sources else '待接入'))
                for u, label in service.discovered_groups.items()) or message('groups_empty')
        elif name == '/whoami':
            bound = [s.label for s in bound_personal_sources(service, user)]
            result = message('command_identity', source=dict(id=user), binding=dict(names=', '.join(bound) or '尚未绑定'))
        elif name == '/bind':
            if data['origin'] != 'ilink':
                raise ValueError(message('bind_channel'))
            wechat_bot = wechat_bot_fields(service.self_nickname, state_dir=service.settings.state_dir)
            if argument:
                raise ValueError(message('bind_redirect', wechat_bot=wechat_bot))
            template = service.settings.added_prompts.bind_guide
            text = '\n'.join(line for line in template.splitlines() if line.strip() != WECHAT_BOT_QR)
            guide = render_template(text, indent=False, wechat_bot=wechat_bot)
            if await service.send_reply(guide, '', event_id, user, data, source) != 'sent':
                return
            directive = message('bind_command', source=dict(id=user))
            status = await service.send_reply(directive, '', event_id, user, data, source)
            if status == 'sent' and WECHAT_BOT_QR in template and wechat_bot['qr'] and data.get('context_token'):
                await service.send_reply('', '', event_id, user, data, source, generated=(str(wechat_bot['qr']),))
            return
        elif name == '/status':
            if source:
                token, extra = split_source_role(source.instructions)
                role = ROLE_NAMES.get(token, '独立')
                if token == '<role.default>':
                    role = '群聊默认' if is_group(user) else '私聊默认'
                if token and extra.strip():
                    role += ' + 独立提示词'
                session = dict(backend=service.settings.backend_name, id=service.sessions.get(user) or source.session_id or '尚未创建')
                result = message('status_source', source=source_fields(service, user, source.label, role=role), session=session)
            else:
                result = message('status_active', service=dict(active_user=service.active_user or '无'))
            if data.get('origin') == 'ilink' and not bound_personal_sources(service, user):
                note = message('status_unbound')
                if note:
                    result += '\n' + note
        elif name == '/enable':
            target = None
            if user == service.settings.group_notice_to and not argument:
                target = (quote_target(service, data.get('verified_quote', ''))
                          if data['origin'] == 'ilink' else data.get('enable_target'))
            if target not in service.discovered_groups:
                raise ValueError(message('command_quote', command=dict(name=name)))
            group = service.sources.get(target)
            if not group:
                group = Source(target, service.discovered_groups[target], prefix=service.settings.group_prefix)
                save_source(service, group)
                if service.listener: service.listener.add_listener(target, service.ingest)
            result = message('group_enabled', source=source_fields(service, target, group.label, prefix=group.prefix))
        elif name == '/prompt':
            value = None
            if argument:
                parts = argument.split(maxsplit=1)
                if argument == 'default':
                    value = ''
                elif parts[0] == 'set' and len(parts) == 2 and parts[1].strip():
                    value = parts[1]
                else:
                    raise ValueError(message('prompt_usage'))
            if not source:
                raise ValueError(message('command_unknown'))
            if value is not None:
                source = replace(source, instructions=value)
                save_source(service, source)
                adapter = service.source_adapters.pop(user, None)
                if adapter: await adapter.close()
                result = message('prompt_saved')
            else:
                result = service.settings.effective_for(user, source.instructions)
            result = message('prompt_current', source=source_fields(service, user, source.label), message=dict(text=result))
        else: result = message('command_unknown')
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
                notice = service.settings.message('group_found', source=source_fields(service, user, label))
                await service.deliver(notice, '', 'group-' + user, target=service.settings.group_notice_to)
        except asyncio.CancelledError: raise
        except Exception as exc:
            service.log_management_error('Group discovery', exc)
        await asyncio.sleep(30)
