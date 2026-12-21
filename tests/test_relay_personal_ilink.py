import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.models import Attachment
from agent_bridge.relay.accounts import Accounts
from agent_bridge.relay.settings import Source, AddedPrompts
from tests.helpers import personal_event


def configure(service, tmp_path):
    path = tmp_path / 'accounts.yaml'
    path.write_text(yaml.safe_dump({'people': [
        {'name': '张三', 'wechat_id': 'wxid_test'},
        {'name': '李四', 'wechat_id': 'wxid_other'},
    ]}, allow_unicode=True), encoding='utf-8')
    service.adapter.archive_session = AsyncMock()
    service.accounts = Accounts(path)
    service.settings = replace(service.settings, accounts_file=path)
    for account, peer in [('first', 'peer'), ('second', 'peer')]:
        user = f'ilink:{account}:{peer}'
        service.sources[user] = Source(user, account, ilink_account=account)
        service.ilinks[account] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)),
                                                 send_file=AsyncMock(return_value=('sent', None)))
    service.sources['wxid_other'] = Source('wxid_other', '李四')
    return path


def ilink(text, ident='request', account='first'):
    return ident, f'ilink:{account}:peer', dict(kind='文本', content=text, sender='peer',
        origin='ilink', context_token=ident + '-token')


async def run_event(service, value):
    service.enqueue(value)
    await service.handle(await asyncio.wait_for(service.next_event(), 1))


async def bind(service, name, account='first'):
    await run_event(service, ilink('/bind', 'bind-' + account, account))
    wxid = 'wxid_test' if name == '张三' else 'wxid_other'
    await run_event(service, personal_event(service, username=wxid, content=f'/bind ilink:{account}:peer', local_id=99))


async def test_personal_photos_keep_native_order_without_sender_or_message_metadata(service, tmp_path):
    configure(service, tmp_path)
    await bind(service, '张三')
    photos = [Attachment('image', f'{i}_thumb.jpg', str(tmp_path / f'{i}_thumb.jpg')) for i in range(4)]
    service.media = SimpleNamespace(prepare=lambda event, user, data: ('[缩略图]', (photos[data['local_id'] - 1],)))
    for i in range(4):
        await run_event(service, personal_event(service, type='图片', local_id=i + 1, create_time=1797318108 + i))
    await run_event(service, ilink('保存发货照片。'))
    request = service.adapter.calls[-1][1]
    assert request.prompt.splitlines() == [
        '保存发货照片。', '', '📎 用户预先发送的资料: {', '    [4 张缩略图]', '}']
    assert request.input_attachments == tuple(photos)
    assert not service.personal_context


async def test_personal_mixed_media_keeps_text_between_photos(service, tmp_path):
    configure(service, tmp_path)
    await bind(service, '张三')
    photo = Attachment('image', 'photo.png', 'photo.png')
    file = Attachment('file', '装箱单.pdf', '0.pdf')
    service.media = SimpleNamespace(prepare=lambda event, user, data:
        ('[图片]', (photo,)) if data['kind'] == '图片' else ('[文件]', (file,)))
    for i, (kind, content) in enumerate([('图片', ''), ('文本', '这是第一批。'), ('图片', ''), ('文件', '')]):
        await run_event(service, personal_event(service, type=kind, content=content, local_id=i + 1))
    await run_event(service, ilink('核对装箱单。'))
    request = service.adapter.calls[-1][1]
    assert request.prompt.splitlines() == [
        '核对装箱单。', '', '📎 用户预先发送的资料: {', '    [1 张图片]', '    这是第一批。',
        '    [1 张图片]', '    [装箱单.pdf|0.pdf]', '}']
    assert request.input_attachments == (photo, photo, file)


async def test_personal_text_images_and_commands_wait_for_bound_ilink_request(service, tmp_path):
    configure(service, tmp_path)
    attachment = Attachment('image', 'photo.png', 'local.png')
    service.media = SimpleNamespace(prepare=lambda *args: ('图片正文', (attachment,)))
    service.settings = replace(service.settings,
        added_prompts=AddedPrompts(personal_background='自定义个人背景: {\n    <source.materials>\n}'))
    for value in [personal_event(service, content='现场变更。'),
                  personal_event(service, type='图片', local_id=2),
                  personal_event(service, content='/new', local_id=3)]:
        await run_event(service, value)
    assert not service.adapter.calls and not service.bot.calls
    assert not service.private_timers and not service.reset_tasks
    assert len(service.personal_context['wxid_test']) == 3
    await bind(service, '张三')
    assert service.sources['wxid_test'].reply_to == 'ilink:first:peer'
    assert not service.adapter.calls and len(service.personal_context['wxid_test']) == 3
    await run_event(service, ilink('/status', 'status'))
    status = service.ilinks['first'].send.call_args.args[1]
    assert '待提交' not in status and '绑定来源' not in status and '/bind' not in status
    await run_event(service, ilink('/help', 'help'))
    assert len(service.personal_context['wxid_test']) == 3
    await run_event(service, ilink('请处理以上内容。'))
    request = service.adapter.calls[0][1]
    assert request.prompt.splitlines() == [
        '请处理以上内容。', '', '自定义个人背景: {', '    现场变更。', '    图片正文', '    /new', '}']
    assert request.input_attachments == (attachment,)
    assert not service.personal_context and not service.bot.calls
    service.ilinks['first'].send.assert_awaited_with('peer', '回答', 'request-token')
    await run_event(service, ilink('新问题。', 'next'))
    assert service.adapter.calls[-1][1].prompt == '新问题。'


async def test_two_users_same_peer_on_different_services_never_mix_context(service, tmp_path):
    configure(service, tmp_path)
    await bind(service, '张三', 'first')
    await bind(service, '李四', 'second')
    await run_event(service, personal_event(service, content='张三的资料'))
    await run_event(service, personal_event(service, username='wxid_other', content='李四的资料', local_id=2))
    await run_event(service, ilink('处理。', 'second-request', 'second'))
    assert '李四的资料' in service.adapter.calls[-1][1].prompt
    assert '张三的资料' not in service.adapter.calls[-1][1].prompt
    assert 'wxid_test' in service.personal_context
    await run_event(service, ilink('处理。', 'first-request'))
    assert '张三的资料' in service.adapter.calls[-1][1].prompt
    assert '李四的资料' not in service.adapter.calls[-1][1].prompt


@pytest.mark.parametrize('initial,latest,selected', [
    ('缩略图', '图片', '图片'), ('图片', '原图', '原图'), ('缩略图', '原图', '原图'),
    ('图片', '缩略图', '图片'), ('缩略图', None, '缩略图'), (None, '图片', '图片')])
async def test_personal_photo_rechecks_local_best_on_submit(service, tmp_path, initial, latest, selected):
    from unittest.mock import Mock
    configure(service, tmp_path)
    await bind(service, '张三')
    def result(level):
        if not level:
            return '[图片：本地缓存不可用]', ()
        name = {'缩略图': '7_thumb.jpg', '图片': '7.jpg', '原图': '7_h.jpg'}[level]
        return f'[{level}]', (Attachment('image', name, str(tmp_path / name)),)
    prepare = Mock(side_effect=[result(initial), result(latest)])
    service.media = SimpleNamespace(prepare=prepare)
    await run_event(service, personal_event(service, type='图片', local_id=7))
    assert prepare.call_count == 1
    await run_event(service, ilink('核对照片。'))
    assert prepare.call_count == 2 and prepare.call_args_list[0] == prepare.call_args_list[1]
    request = service.adapter.calls[-1][1]
    assert request.input_attachments == result(selected)[1]
    assert f'[1 张{selected}]' in request.prompt and '.jpg' not in request.prompt


@pytest.mark.parametrize('template,current,prior', [
    (AddedPrompts.attachments, '[订单.pdf|1.pdf]', '[图纸.pdf|0.pdf]'),
    ('<file.type> <file.path>（<file.display_name>）', '文件 1.pdf（订单.pdf）', '文件 0.pdf（图纸.pdf）'),
])
async def test_personal_file_alone_is_inside_background(service, tmp_path, template, current, prior):
    service.settings = replace(service.settings, added_prompts=AddedPrompts(attachments=template))
    configure(service, tmp_path)
    await bind(service, '张三')
    file = Attachment('file', '图纸.pdf', '0.pdf')
    service.media = SimpleNamespace(prepare=lambda *a: ('[文件]', (file,)))
    await run_event(service, personal_event(service, type='文件', local_id=2))
    event = ilink('核对图纸。')
    event[2]['attachments'] = [dict(kind='file', name='订单.pdf', path='1.pdf')]
    await run_event(service, event)
    prompt = service.adapter.calls[-1][1].prompt
    assert prompt.count('图纸.pdf') == 1
    assert prompt.splitlines() == [
        '核对图纸。', current, '', '📎 用户预先发送的资料: {',
        '    ' + prior, '}']


async def test_missing_personal_file_is_checked_again_before_ilink_request(service, tmp_path):
    from unittest.mock import Mock
    configure(service, tmp_path)
    await bind(service, '张三')
    attachment = Attachment('file', '图纸.pdf', str(tmp_path / '图纸.pdf'))
    prepare = Mock(side_effect=[('文件未下载', ()), ('文件已接收', (attachment,))])
    service.media = SimpleNamespace(prepare=prepare)
    await run_event(service, personal_event(service, type='文件/链接/卡片', local_id=2))
    assert prepare.call_count == 1
    assert not service.adapter.calls
    await run_event(service, ilink('处理图纸。'))
    request = service.adapter.calls[-1][1]
    assert prepare.call_count == 2
    assert request.input_attachments == (attachment,)
    assert '文件已接收' in request.prompt and '文件未下载' not in request.prompt
    assert 'pending_media' not in request.prompt
    assert not service.personal_context


async def test_binding_uses_ilink_id_and_rejects_unknown_target(service, tmp_path):
    configure(service, tmp_path)
    service.self_nickname = '接收助手'
    await run_event(service, ilink('/bind', 'start'))
    guide, command = [c.args[1] for c in service.ilinks['first'].send.await_args_list]
    assert guide == '请复制下一条指令，发给👤"接收助手"。\n回这里发 /whoami 查看绑定结果。'
    assert command == '/bind ilink:first:peer'
    service.ilinks['first'].send_file.assert_not_awaited()
    await run_event(service, personal_event(service, content='/bind unknown'))
    assert not service.sources['wxid_test'].reply_to
    assert not service.personal_context and not service.adapter.calls and not service.bot.calls
    await run_event(service, personal_event(service, content=command, local_id=2))
    assert service.sources['wxid_test'].reply_to == 'ilink:first:peer'
    stored = yaml.safe_load(service.settings.config_path.read_text(encoding='utf-8'))
    assert next(s for s in stored['sources'] if s['conversation']=='wxid_test')['reply_to']=='ilink:first:peer'
    await run_event(service, ilink('/whoami', 'who'))
    assert service.sources['wxid_test'].label in service.ilinks['first'].send.call_args.args[1]
    assert not service.bot.calls


@pytest.mark.parametrize('ext', ['jpg', 'png', 'jpeg'])
async def test_bind_sends_guide_command_and_contact_qr_to_requesting_account_only(service, tmp_path, ext):
    configure(service, tmp_path)
    service.settings.state_dir.mkdir(exist_ok=True)
    qr = service.settings.state_dir / f'wechat-contact-qr.{ext}'
    qr.write_bytes(b'contact-qr')
    client = service.ilinks['second']
    calls = []

    async def send(peer, text, token):
        calls.append((peer, text, token))
        return 'sent', None

    client.send.side_effect = client.send_file.side_effect = send
    await run_event(service, ilink('/bind', 'bind-id', 'second'))
    guide, command, image = calls
    assert '/bind' not in guide[1] and '下一条指令' in guide[1]
    assert command == ('peer', '/bind ilink:second:peer', 'bind-id-token')
    assert image == ('peer', str(qr), 'bind-id-token')
    await run_event(service, personal_event(service, content=command[1]))
    assert service.sources['wxid_test'].reply_to == 'ilink:second:peer'
    await run_event(service, ilink('/help', 'help', 'second'))
    await run_event(service, ilink('/status', 'status', 'second'))
    await run_event(service, ilink('/bind other', 'bad', 'second'))
    await service.handle(ilink('/new', 'new', 'second'))
    client.send_file.assert_awaited_once()
    service.ilinks['first'].send.assert_not_awaited()
    service.ilinks['first'].send_file.assert_not_awaited()
    assert not service.bot.calls


@pytest.mark.parametrize('outcomes', [['unknown'], ['sent', 'failed']])
async def test_bind_stops_when_a_text_is_not_confirmed(service, tmp_path, outcomes):
    configure(service, tmp_path)
    service.settings.state_dir.mkdir(exist_ok=True)
    (service.settings.state_dir / 'wechat-contact-qr.jpg').write_bytes(b'contact-qr')
    client = service.ilinks['first']
    client.send.side_effect = [(status, None) for status in outcomes]
    await run_event(service, ilink('/bind'))
    assert client.send.await_count == len(outcomes)
    client.send_file.assert_not_awaited()


async def test_new_help_tracks_rebinding_across_accounts_with_the_same_peer(service, tmp_path):
    configure(service, tmp_path)
    first = 'ilink:first:peer'
    service.self_nickname = '接收助手'
    service.sources[first] = replace(service.sources[first], reply_to=first)

    async def new_help(account, ident):
        await service.handle(ilink('/new', ident, account))
        tip = service.ilinks[account].send.await_args_list[-2].args[1]
        assert '转发给👤"接收助手"' in tip and '张三' not in tip
        return tip

    await bind(service, '张三', 'first')
    assert '/bind' not in await new_help('first', 'bound')
    assert '/bind' in await new_help('second', 'unbound')
    await bind(service, '张三', 'second')
    assert '/bind' in await new_help('first', 'old-target')
    assert '/bind' not in await new_help('second', 'new-target')


async def test_ilink_prompt_skips_model_and_new_greets_with_current_token(service, tmp_path):
    configure(service, tmp_path)
    await run_event(service, ilink('/prompt set <role.general>', 'prompt'))
    assert service.sources['ilink:first:peer'].instructions == '<role.general>'
    await run_event(service, ilink('/prompt', 'view'))
    assert service.ilinks['first'].send.call_args.args[1].endswith(service.settings.general_instructions)
    assert not service.adapter.calls and not service.bot.calls
    send = service.ilinks['first'].send
    send.reset_mock()
    service.sessions.bind('ilink:first:peer', 'old-thread')
    service.adapter.archive_session = AsyncMock()
    service.enqueue(ilink('/new', 'reset'))
    await service.reset_tasks['ilink:first:peer']
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    service.adapter.archive_session.assert_awaited_once_with('old-thread')
    assert service.sessions.get('ilink:first:peer') == 'test-thread'
    assert len(service.adapter.calls) == 1
    confirmation, help_text, greeting = [call.args[1] for call in send.await_args_list]
    assert '已重置' in confirmation
    assert '/help' in help_text and '/new' in help_text
    assert greeting == '回答'
    assert all(c.args[0] == 'peer' and c.args[2] == 'reset-token' for c in send.await_args_list)
    service.ilinks['second'].send.assert_not_awaited()
    assert not service.bot.calls


async def test_wecom_bind_redirects_to_ilink_without_name_binding(service, tmp_path):
    configure(service, tmp_path)
    user = 'wecom:employee'
    service.sources[user] = Source(user, '企微私聊')
    await run_event(service, ('bind', user, dict(kind='文本', content='/bind', sender='employee', origin='wecom_private', reply_target='employee')))
    assert 'iLink' in service.bot.calls[-1][1]
    assert 'wecom_userid' not in service.accounts.read()[0]
    count = len(service.bot.calls)
    await run_event(service, personal_event(service, content='仅作背景。'))
    assert len(service.bot.calls)==count and not service.adapter.calls


async def test_failure_consumes_once_without_automatic_retry(service, tmp_path):
    configure(service, tmp_path)
    await bind(service, '张三')
    await run_event(service, personal_event(service, content='一次资料'))
    service.adapter.error = RuntimeError('offline')
    await run_event(service, ilink('处理。'))
    assert not service.personal_context and not service.bot.calls
    service.adapter.error = None
    await run_event(service, ilink('新问题。', 'next'))
    assert service.adapter.calls[-1][1].prompt == '新问题。'


async def test_unbound_ilink_cannot_consume_another_persons_context(service, tmp_path):
    configure(service, tmp_path)
    await run_event(service, personal_event(service, content='尚未绑定的资料'))
    await run_event(service, ilink('你好。'))
    assert service.adapter.calls[-1][1].prompt == '你好。'
    assert len(service.personal_context['wxid_test']) == 1


async def test_manual_group_outlet_routes_to_wecom_private(service, tmp_path):
    configure(service, tmp_path)
    service.sources['test@chatroom'] = Source('test@chatroom', '测试群', prefix='/ai', reply_to='wecom:employee')
    await service.send_reply('正文', '', 'task', 'test@chatroom', {})
    assert service.bot.calls == [('employee', '正文')]


def test_manual_outlet_rejects_unknown_and_cross_transport(config):
    from agent_bridge.relay.panel_control import PanelControl
    path, raw = config
    control = PanelControl(path)
    raw['sources'][0]['reply_to']='ilink:missing'
    with pytest.raises(ValueError, match='完整 iLink'): control.validate(raw)
    raw['sources'].append(dict(conversation='ilink:first:peer', label='iLink', ilink_account='first'))
    raw['sources'][0]['reply_to']='ilink:first:peer'
    assert control.validate(raw).sources[0].reply_to=='ilink:first:peer'
    raw['sources'][1]['reply_to']='wxid_test'
    with pytest.raises(ValueError, match='原会话'): control.validate(raw)


async def test_clear_ilink_removes_bound_context_and_batches_only(service, tmp_path):
    configure(service, tmp_path)
    await bind(service, '张三')
    await bind(service, '李四', 'second')
    await run_event(service, personal_event(service, content='已暂存'))
    await run_event(service, personal_event(service, username='wxid_other', content='别人的资料', local_id=2))
    service.sessions.bind('ilink:first:peer', 'existing-chat')
    service.enqueue(ilink('已排队。', 'queued'))
    media = ilink('[图片]', 'buffer')
    media[2].update(has_text=False, attachments=[dict(kind='image', name='test.png', path='test.png')])
    service.enqueue(media)
    timer = service.private_timers['ilink:first:peer']
    service.enqueue(personal_event(service, content='还在排队', local_id=3))
    service.enqueue(ilink('/clear', 'clear'))
    assert timer.cancelled() and not service.private_buffers and not service.private_timers
    assert 'wxid_test' not in service.personal_context
    assert service.personal_context['wxid_other'][0]['text'] == '别人的资料'
    assert service.pending.qsize() == 1
    # Messages arriving after /clear must survive its delayed acknowledgement.
    service.enqueue(ilink('清除后的内容', 'after'))
    await service.handle(await service.next_event())
    assert not service.adapter.calls
    assert service.sessions.get('ilink:first:peer') == 'existing-chat'
    assert '已清空' in service.ilinks['first'].send.call_args.args[1]
    await service.handle(await service.next_event())
    assert service.adapter.calls[-1][1].prompt == '清除后的内容'


async def test_personal_clear_is_readonly_and_not_staged(service, tmp_path):
    configure(service, tmp_path)
    await run_event(service, personal_event(service, content='旧资料'))
    service.enqueue(personal_event(service, content='排队资料', local_id=2))
    service.enqueue(personal_event(service, content='/clear', local_id=3))
    assert not service.personal_context and service.pending.empty()
    assert not service.adapter.calls and not service.bot.calls
    await run_event(service, personal_event(service, content='新资料', local_id=4))
    assert [m['text'] for m in service.personal_context['wxid_test']] == ['新资料']


async def test_clear_during_personal_attachment_read_does_not_restore_it(service, tmp_path):
    configure(service, tmp_path)
    started, finish = asyncio.Event(), asyncio.Event()
    async def prepare(*args):
        started.set()
        await finish.wait()
        return {'kind': '文本', 'content': '旧附件'}, ()
    service.prepare_message = prepare
    task = asyncio.create_task(service.handle(personal_event(service, type='图片')))
    await started.wait()
    service.enqueue(personal_event(service, content='/clear', local_id=2))
    finish.set()
    await task
    assert not service.personal_context


async def test_wecom_clear_cancels_attachment_reminder_without_reset(service, tmp_path):
    configure(service, tmp_path)
    user = 'wecom:person'
    service.sources[user] = Source(user, '企微私聊')
    service.send_reply = AsyncMock()
    def message(text):
        return text, user, dict(kind='文本', content=text, sender='person', origin='wecom_private', reply_target='person')
    media = message('[图片]')
    media[2].update(has_text=False, attachments=[dict(kind='image', name='img.png', path='img.png')])
    service.enqueue(media)
    timer = service.private_timers[user]
    service.enqueue(message('/clear'))
    assert timer.cancelled() and not service.private_buffers
    await service.handle(await service.next_event())
    assert not service.adapter.calls
    service.adapter.archive_session.assert_not_awaited()
    service.send_reply.assert_awaited_once()


@pytest.mark.parametrize('conversation,account', [('ilink:peer', ''), ('ilink:first:peer', 'second')])
def test_ilink_requires_matching_account(config, conversation, account):
    from agent_bridge.relay.panel_control import PanelControl
    path, raw = config
    raw['sources'].append(dict(conversation=conversation, label='iLink', ilink_account=account))
    with pytest.raises(ValueError, match='matching account'):
        PanelControl(path).validate(raw)


async def test_custom_binding_instruction_roundtrip(service, tmp_path):
    configure(service, tmp_path)
    service.settings = replace(service.settings, added_prompts=AddedPrompts(
        bind_guide='转发下一条。', bind_command='/bind 接入「<source.id>」', ilink_reply='答：<message.text>'))
    await run_event(service, ilink('/bind', 'new-bind'))
    guide, command = [call.args[1] for call in service.ilinks['first'].send.await_args_list]
    assert guide == '转发下一条。' and command == '/bind 接入「ilink:first:peer」'
    await run_event(service, personal_event(service, content=command, local_id=78))
    assert service.sources['wxid_test'].reply_to == 'ilink:first:peer'
