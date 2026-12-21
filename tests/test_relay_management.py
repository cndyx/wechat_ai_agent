import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.relay.accounts import Accounts
from agent_bridge.relay.aibot import BotSender
from agent_bridge.relay.management import command, discover, incoming
from agent_bridge.relay.settings import Source
from tests.helpers import Client, event, frame, message, personal_event


def setup(service, tmp_path):
    path = tmp_path / 'accounts.yaml'
    path.write_text(yaml.safe_dump({'people': [dict(name='员工', wechat_id='wxid_test', wecom_userid='employee')]}), encoding='utf-8')
    service.settings = replace(service.settings, accounts_file=path, group_reply_to='wecom:group:destination',
                               group_notice_to='wecom:group:destination')
    service.accounts = Accounts(path)
    service.bot = BotSender(service.settings.aibot, Client(ack={'errcode': 0}))
    service.bot.ready = True
    return path


async def test_wecom_private_auto_source_merge_and_reply_to_sender(service, tmp_path):
    setup(service, tmp_path)
    f = frame(chattype='single', chatid='', quote=None, text={'content': '你好。'})
    service.ingest_wecom(f)
    service.ingest_wecom(f)
    await service.handle(service.pending.get_nowait())
    assert len(service.adapter.calls) == 1
    req = service.adapter.calls[0][1]
    assert req.prompt == '你好。' and req.transport_instructions == ''
    assert service.bot.client.calls[0][0] == 'operator'
    raw = yaml.safe_load(service.settings.config_path.read_text(encoding='utf-8'))
    assert any(s['conversation'] == 'wecom:operator' for s in raw['sources'])
    assert service.sessions.get('wecom:operator') == 'test-thread'


async def test_wechat_private_waits_for_ilink_and_never_replies(service, tmp_path):
    path = setup(service, tmp_path)
    await service.handle(personal_event(service))
    assert not service.adapter.calls and not service.bot.client.calls
    path.write_text('people: []', encoding='utf-8')
    await service.handle(personal_event(service, local_id=2))
    assert len(service.personal_context['wxid_test']) == 2
    assert not service.bot.client.calls


async def test_group_prompt_only_changes_current_group_even_when_quoting_other_source(service, tmp_path):
    setup(service, tmp_path)
    service.discovered_groups['123@chatroom'] = '新群'
    f = frame(text={'content': '@机器人 /prompt set <role.private>\n精简回答'},
              quote={'msgtype': 'text', 'text': {'content': '发现微信群：新群\n来源ID：123@chatroom\n说明'}})
    e = incoming(service, f)
    await command(service, e)
    assert not service.adapter.calls
    assert '123@chatroom' not in service.sources
    assert service.bot.client.calls[0][0] == 'destination'
    raw = yaml.safe_load(service.settings.config_path.read_text(encoding='utf-8'))
    group = next(s for s in raw['sources'] if s['conversation'] == 'wecom:group:destination')
    assert group['instructions'] == '<role.private>\n精简回答'


async def test_group_commands_reply_to_invoking_group_and_require_mention(service, tmp_path):
    setup(service, tmp_path)
    assert incoming(service, frame(text={'content': '/sources'})) is None
    service.ingest_wecom(frame(chatid='other', text={'content': '@机器人 /status'},
                                quote={'text': {'content': '来源ID：wxid_test'}}))
    await service.handle(service.pending.get_nowait())
    [(target, answer)] = service.bot.client.calls
    assert target == 'other'
    assert '群聊默认' in answer['markdown']['content']
    assert not service.adapter.calls


def test_defaults_are_separate_and_override_expands_matching_default(service):
    service.settings = replace(service.settings, instructions='群', private_instructions='私')
    service.injected_adapter = None
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], instructions='<role.private>具体')
    service.sources['g@chatroom'] = Source('g@chatroom', '群', instructions='<role.group>具体')
    service.sources['ilink:p'] = Source('ilink:p', 'iLink')
    service.sources['wecom:p'] = Source('wecom:p', '企微')
    for user in ('wxid_test', 'g@chatroom', 'ilink:p', 'wecom:p'):
        prompt = service.adapter_for(user).settings.base_instructions
        assert prompt.startswith(service.settings.added('protocol', user))
        assert prompt.endswith(service.settings.effective_for(user, service.sources[user].instructions))
    assert service.adapter_for('wxid_test').settings.base_instructions.endswith('私具体')
    assert service.adapter_for('g@chatroom').settings.base_instructions.endswith('群具体')


async def test_discovery_announces_once_and_keeps_group_disabled(service, tmp_path):
    setup(service, tmp_path)
    service.deliver = AsyncMock(return_value='sent')
    db = SimpleNamespace(get_groups=lambda: [{'username': 'g@chatroom', 'name': '新群'}])
    for _ in range(2):
        task = asyncio.create_task(discover(service, db))
        for _ in range(100):
            await asyncio.sleep(.005)
            if (service.settings.state_dir / 'groups.json').exists(): break
        await asyncio.sleep(.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert service.deliver.await_count == 1
    assert 'g@chatroom' not in service.sources


async def test_busy_reply_is_explicit_and_does_not_expose_raw_error(service):
    service.adapter.error = RuntimeError('thread secret already has an active writer')
    await service.handle(event(service))
    assert len(service.bot.calls) == 1
    text = service.bot.calls[0][1]
    assert '占用' in text and 'secret' not in text


async def test_enable_without_quote_uses_shared_hint(service, tmp_path):
    setup(service, tmp_path)
    templates = replace(service.settings.added_prompts, command_quote='请引用后发送 <command.name>')
    service.settings = replace(service.settings, added_prompts=templates)
    service.ingest_wecom(frame(text={'content': '@机器人 /enable'}, quote=None))
    await service.handle(service.pending.get_nowait())
    assert service.bot.client.calls[0][1]['markdown']['content'] == '请引用后发送 /enable'


async def test_new_with_arguments_keeps_the_conversation(service, tmp_path):
    setup(service, tmp_path)
    service.sessions.bind('wecom:group:destination', 'original-thread')
    service.ingest_wecom(frame(text={'content': '@机器人 /new 误输入'}, quote=None))
    await service.handle(service.pending.get_nowait())
    assert service.sessions.get('wecom:group:destination') == 'original-thread'
    assert service.bot.client.calls[0][1]['markdown']['content'] == service.settings.message('command_unknown')


@pytest.mark.parametrize('admin,key', [(True, 'command_unknown'), (False, 'newall_admin')])
async def test_newall_with_arguments_never_resets(service, admin, key):
    user = 'ilink:account:peer'
    service.accounts.read = lambda: [dict(bridge_admin=admin, ilink_conversation=user)]
    service.send_reply = AsyncMock(return_value='sent')
    service.reset_all_ilink = AsyncMock()
    await command(service, message(user, '/newall 误输入'))
    service.reset_all_ilink.assert_not_awaited()
    assert service.send_reply.await_args.args[0] == service.settings.message(key)


@pytest.mark.parametrize('argument', ['set', '旧式正文'])
async def test_invalid_prompt_set_does_not_enable_group(service, tmp_path, argument):
    setup(service, tmp_path)
    service.discovered_groups['new@chatroom'] = '待接入群'
    e = incoming(service, frame(text={'content': '@机器人 /prompt ' + argument},
        quote={'text': {'content': '来源ID：new@chatroom'}}))
    await command(service, e)
    assert 'new@chatroom' not in service.sources
    assert '/prompt set 内容' in service.bot.client.calls[0][1]['markdown']['content']


async def test_usage_guides_and_bind_messages_use_channel_templates(service):
    user = 'ilink:account:peer'
    service.self_nickname = '接收助手'
    service.sources[user] = Source(user, '张三 iLink', ilink_account='account')
    service.sources['123@chatroom'] = Source('123@chatroom', '同出口群', reply_to=user, prefix='/ai')
    templates = replace(service.settings.added_prompts, usage_ilink='绑定 <wechat_bot.name>',
                        usage_ilink_bound='已绑定 <wechat_bot.name>', usage_wecom='企微用法',
                        bind_guide='发给<wechat_bot.name>', command_help='示例 <role.private>',
                        clear_ilink='已清空', status_unbound='请先绑定')
    service.settings = replace(service.settings, added_prompts=templates)
    service.send_reply = AsyncMock(return_value='sent')
    assert service.usage_guide(user, 'ilink') == '绑定 接收助手'
    assert service.usage_guide('wecom:employee', 'wecom_private') == '企微用法'
    await command(service, message(user, '/bind'))
    assert [c.args[0] for c in service.send_reply.await_args_list] == ['发给接收助手', '/bind ' + user]
    await command(service, message(user, '/bind ' + user))
    assert service.send_reply.await_args.args[0] == '请把这条绑定指令发给👤"接收助手"。'
    await command(service, message(user, '/status'))
    unbound = service.send_reply.await_args.args[0]
    assert unbound.endswith('\n请先绑定')
    await command(service, message(user, '/whoami'))
    assert '尚未绑定' in service.send_reply.await_args.args[0]
    service.sources['wxid_test'] = Source('wxid_test', '张三', reply_to=user)
    assert service.usage_guide(user, 'ilink') == '已绑定 接收助手'
    await command(service, message(user, '/status'))
    assert service.send_reply.await_args.args[0] == unbound.removesuffix('\n请先绑定')
    await command(service, message(user, '/whoami'))
    assert '绑定来源：张三' in service.send_reply.await_args.args[0]
    assert '同出口群' not in service.send_reply.await_args.args[0]
    await command(service, message(user, '/help'))
    assert service.send_reply.await_args.args[0] == '示例 <role.private>'
    await command(service, message(user, '/clear'))
    assert service.send_reply.await_args.args[0] == '已清空'
    assert not service.adapter.calls


@pytest.mark.parametrize('include_qr', [True, False])
async def test_bind_qr_uses_only_the_template_marker(service, tmp_path, include_qr):
    user = 'ilink:account:peer'
    service.sources[user] = Source(user, '张三 iLink', ilink_account='account')
    service.self_nickname = '助手<wechat_bot.qr>'
    qr = tmp_path / 'wechat-contact-qr.png'
    qr.write_bytes(b'image')
    guide = '发给<wechat_bot.name>' + ('\n<wechat_bot.qr>' if include_qr else '')
    templates = replace(service.settings.added_prompts, bind_guide=guide)
    service.settings = replace(service.settings, state_dir=tmp_path, added_prompts=templates)
    service.send_reply = AsyncMock(return_value='sent')
    event = message(user, '/bind')
    event[2]['context_token'] = 'test'
    await command(service, event)
    calls = service.send_reply.await_args_list
    assert [c.args[0] for c in calls] == ['发给助手<wechat_bot.qr>', '/bind ' + user] + ([''] if include_qr else [])
    if include_qr:
        assert calls[2].kwargs['generated'] == (str(qr),)
