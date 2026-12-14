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
        service.ilinks[account] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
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


async def test_personal_text_images_and_commands_wait_for_bound_ilink_request(service, tmp_path):
    configure(service, tmp_path)
    attachment = Attachment('image', 'photo.png', 'local.png')
    service.media = SimpleNamespace(prepare=lambda *args: ('图片正文', (attachment,)))
    service.settings = replace(service.settings, added_prompts=AddedPrompts(personal_background='自定义个人背景'))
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
    assert '3 条待提交' in service.ilinks['first'].send.call_args.args[1]
    await run_event(service, ilink('/help', 'help'))
    assert len(service.personal_context['wxid_test']) == 3
    await run_event(service, ilink('请处理以上内容。'))
    request = service.adapter.calls[0][1]
    assert request.prompt.startswith('自定义个人背景')
    assert all(x in request.prompt for x in ['现场变更。', '图片正文', '/new', '请处理以上内容。'])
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
    await run_event(service, ilink('/bind', 'start'))
    assert '/bind ilink:first:peer' in service.ilinks['first'].send.call_args.args[1]
    await run_event(service, personal_event(service, content='/bind unknown'))
    assert not service.sources['wxid_test'].reply_to
    assert not service.personal_context and not service.adapter.calls and not service.bot.calls
    await bind(service, '张三')
    assert service.sources['wxid_test'].reply_to == 'ilink:first:peer'
    stored = yaml.safe_load(service.settings.config_path.read_text(encoding='utf-8'))
    assert next(s for s in stored['sources'] if s['conversation']=='wxid_test')['reply_to']=='ilink:first:peer'
    await run_event(service, ilink('/whoami', 'who'))
    assert service.sources['wxid_test'].label in service.ilinks['first'].send.call_args.args[1]
    assert not service.bot.calls


async def test_ilink_prompt_and_new_commands_use_current_token_without_model(service, tmp_path):
    configure(service, tmp_path)
    await run_event(service, ilink('/prompt set <GPT>', 'prompt'))
    assert service.sources['ilink:first:peer'].instructions == '<GPT>'
    await run_event(service, ilink('/prompt', 'view'))
    assert service.ilinks['first'].send.call_args.args[1].endswith(service.settings.general_instructions)
    assert not service.adapter.calls and not service.bot.calls
    service.sessions.bind('ilink:first:peer', 'old-thread')
    service.adapter.archive_session = AsyncMock()
    service.enqueue(ilink('/new', 'reset'))
    await service.reset_tasks['ilink:first:peer']
    service.adapter.archive_session.assert_awaited_once_with('old-thread')
    assert service.sessions.get('ilink:first:peer') is None
    assert service.ilinks['first'].send.call_args.args[-1] == 'reset-token'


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
    service.deliver = AsyncMock(return_value='sent')
    await service.send_reply('正文', '', 'task', 'test@chatroom', {})
    assert service.deliver.call_args.kwargs['target']=='employee'


def test_manual_outlet_rejects_unknown_and_cross_transport(config):
    from agent_bridge.relay.panel_control import PanelControl
    path, raw = config
    control = PanelControl(path)
    raw['sources'][0]['reply_to']='ilink:missing'
    with pytest.raises(ValueError, match='完整 iLink'): control.validate(raw)
    raw['sources'].append(dict(conversation='ilink:peer', label='iLink'))
    raw['sources'][0]['reply_to']='ilink:peer'
    assert control.validate(raw).sources[0].reply_to=='ilink:peer'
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
    media[2]['has_text'] = False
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


async def test_wecom_clear_cancels_merge_timer_without_reset(service, tmp_path):
    configure(service, tmp_path)
    user = 'wecom:person'
    service.sources[user] = Source(user, '企微私聊')
    service.send_reply = AsyncMock()
    def message(text):
        return text, user, dict(kind='文本', content=text, sender='person', origin='wecom_private', reply_target='person')
    service.enqueue(message('未提交'))
    timer = service.private_timers[user]
    service.enqueue(message('/clear'))
    assert timer.cancelled() and not service.private_buffers
    await service.handle(await service.next_event())
    assert not service.adapter.calls
    service.adapter.archive_session.assert_not_awaited()
    service.send_reply.assert_awaited_once()
