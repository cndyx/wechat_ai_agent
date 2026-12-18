"""Identity reaches model inputs without changing routing or private message text."""
import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.relay.accounts import Accounts
from agent_bridge.relay.service import accept
from agent_bridge.relay.settings import Source
from tests.helpers import configure, frame, raw


@pytest.fixture
def known_accounts(service, tmp_path):
    path = tmp_path / 'accounts.yaml'
    path.write_text(yaml.safe_dump({'people': [
        dict(name='张三', wechat_id='wxid_test', wecom_userid='owner', ilink_conversation='ilink:first:peer'),
        dict(name='李四', wechat_id='wxid_other', wecom_userid='operator', ilink_conversation='ilink:second:peer'),
    ]}, allow_unicode=True), encoding='utf-8')
    service.accounts = Accounts(path)
    service.settings = replace(service.settings, accounts_file=path)
    return path


def current_sender(prompt):
    value = prompt.split('【Bridge 本次发送者】', 1)[1].lstrip()
    return json.JSONDecoder().raw_decode(value)[0]


@pytest.mark.parametrize('user,channel,identifier', [
    ('wxid_test', '个人微信', 'wxid_test'),
    ('ilink:first:peer', 'iLink 微信', 'ilink:first:peer'),
    ('wecom:owner', '企业微信', 'owner'),
])
def test_private_base_instructions_identify_owner_and_channel(service, known_accounts, user, channel, identifier):
    service.sources[user] = Source(user, '来源显示名', instructions='身份测试角色')
    service.injected_adapter = None
    instructions = service.adapter_for(user).settings.base_instructions
    assert instructions.startswith('身份测试角色')
    assert '【Bridge 会话信息】' in instructions
    assert '会话所属人：张三' in instructions
    assert f'渠道：{channel}' in instructions and f'渠道标识：{identifier}' in instructions
    assert '来源显示名' not in instructions
    assert service.accounts.identity(user) == {'姓名': '张三', '渠道': channel, '渠道标识': identifier}


@pytest.mark.parametrize('user,origin,sender', [
    ('ilink:first:peer', 'ilink', 'peer'),
    ('wecom:owner', 'wecom_private', 'owner'),
])
async def test_ordinary_private_body_does_not_repeat_identity(service, known_accounts, user, origin, sender):
    service.sources[user] = Source(user, '张三')
    service.send_reply = AsyncMock(return_value='sent')
    await service.handle(('plain', user, dict(kind='文本', content='只核对这项尺寸。',
        sender=sender, origin=origin, context_token='token', reply_target=sender)))
    request = service.adapter.calls[-1][1]
    assert request.prompt == '只核对这项尺寸。'
    assert request.context.incoming.sender_id == sender


def test_ilink_owner_falls_back_to_admin_label(service, known_accounts):
    assert service.accounts.identity('wecom:visitor', '现场访客') == {
        '渠道': '企业微信', '渠道标识': 'visitor', '显示名': '现场访客'}
    target = 'ilink:legacy:peer'
    service.sources[target] = Source(target, '王五 iLink')
    assert service.identity_for(target, '微信昵称') == {'渠道': 'iLink 微信', '渠道标识': target, '姓名': '王五'}
    service.injected_adapter = None
    assert '会话所属人：王五\n' in service.adapter_for(target).settings.base_instructions
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], reply_to=target)
    assert service.identity_for(target)['姓名'] == '张三'
    assert service.identity_for('ilink:second:peer')['姓名'] == '李四'


@pytest.mark.parametrize('label', ['iLink 微信', 'iLink 微信 2', '王五 iLink 微信', '王五'])
def test_ilink_owner_requires_configured_name_suffix(service, label):
    user = 'ilink:first:peer'
    service.sources[user] = Source(user, label)
    assert '姓名' not in service.identity_for(user, '微信昵称')


def test_ilink_label_does_not_grant_admin(service, monkeypatch):
    from agent_bridge.relay.management import is_admin
    monkeypatch.setattr(service.accounts, 'read', lambda: [dict(name='王五', bridge_admin=True)])
    user = 'ilink:first:peer'
    service.sources[user] = Source(user, '王五 iLink')
    assert service.identity_for(user)['姓名'] == '王五'
    assert not is_admin(service, user, dict(origin='ilink'))


async def test_ilink_rename_refreshes_prompt_before_next_turn(service, config, monkeypatch):
    from agent_bridge.relay.settings import load
    path, raw_config = config
    user = 'ilink:first:peer'
    raw_config['sources'].append(dict(conversation=user, label='iLink 微信 2', ilink_account='first'))
    path.write_text(yaml.safe_dump(raw_config), encoding='utf-8')
    service.settings = load(path)
    service.sources = {s.conversation: s for s in service.settings.sources}
    service.injected_adapter = None
    service.sessions.bind(user, 'keep-thread')
    old = service.adapter_for(user)
    old.close = AsyncMock()
    service.start_ilinks = AsyncMock()
    service.send_reply = AsyncMock(return_value='sent')
    raw_config['sources'][-1]['label'] = '王五 iLink'
    path.write_text(yaml.safe_dump(raw_config), encoding='utf-8')
    await service.reload_sources(None)
    old.close.assert_not_awaited()

    async def run(adapter, native, request, **kwargs):
        return await service.adapter.run(native, request)
    monkeypatch.setattr(type(old), 'run', run)
    await service.handle(('msg', user, dict(kind='文本', origin='ilink', sender='peer', content='我的电脑')))
    old.close.assert_awaited_once()
    assert '会话所属人：王五\n' in service.adapter_for(user).settings.base_instructions
    assert service.adapter.calls[0][0].native_session_id == 'keep-thread'


async def test_group_background_and_request_keep_each_actual_sender(service, known_accounts):
    group = 'production@chatroom'
    service.sources[group] = Source(group, '生产群', prefix='/ai')
    for index, sender, name, content in [
        (1, 'wxid_test', '旧备注', '第一项已完成'),
        (2, 'wxid_guest', '现场访客', '第二项尚未到货'),
    ]:
        value = accept(raw(username=group, sender_username=sender, sender_name=name,
            content=content, local_id=index), service.sources, service.self_id, service.settings.account)
        await service.handle(value)
    background = list(service.group_context[group])
    assert background[0]['sender'] == 'wxid_test' and background[0]['identity']['姓名'] == '张三'
    assert background[1]['sender'] == 'wxid_guest'
    assert background[1]['identity'] == {'渠道': '个人微信', '渠道标识': 'wxid_guest', '显示名': '现场访客'}
    request = accept(raw(username=group, sender_username='wxid_other', content='/ai 汇总这两项',
        local_id=3), service.sources, service.self_id, service.settings.account)
    await service.handle(request)
    prompt = service.adapter.calls[-1][1].prompt
    assert current_sender(prompt) == {'姓名': '李四', '渠道': '个人微信', '渠道标识': 'wxid_other'}
    for item in background:
        assert item['text'] in prompt and json.dumps(item['identity'], ensure_ascii=False) in prompt
    assert '汇总这两项' in prompt
    await service.handle(('later', group, dict(kind='文本', sender='wxid_test',
        content='后续进展', context_only=True)))
    await service.handle(('review', group, dict(kind='文本', sender='relay',
        content='检查待处理进展', silent_review=True)))
    review = service.adapter.calls[-1][1].prompt
    assert '后续进展' in review and '张三' in review
    assert '【Bridge 本次发送者】' not in review


async def test_management_followup_identifies_requester_not_conversation_owner(service, known_accounts):
    await configure(service)
    service.ingest_wecom(frame())
    await service.handle(await service.next_event())
    native, request = service.adapter.calls[-1]
    assert native.native_session_id == 'original-thread'
    assert service.identity_for('wxid_test')['姓名'] == '张三'
    assert current_sender(request.prompt) == {'姓名': '李四', '渠道': '企业微信', '渠道标识': 'operator'}
    assert request.context.incoming.sender_id == 'operator'
    assert '此前的回复' in request.prompt and '请把结论压缩成一句话' in request.prompt


async def test_active_group_reply_resolves_option_before_identifying_sender(service, known_accounts):
    user = 'wxid_test'
    future = asyncio.get_running_loop().create_future()
    service.input_waiters[user] = dict(future=future, options=[{'label': '取消'}, {'label': '继续处理'}],
        data={}, question='choice')
    quoted = '此前回复：是否继续核对尺寸？'
    answer = dict(kind='文本', sender='operator', content='2', origin='wecom', quoted=quoted)
    assert await service.route_active(('answer', user, answer))
    assert json.dumps({'引用回复': quoted, '本次明确要求': '继续处理'}, ensure_ascii=False) in future.result()
    expected = {'姓名': '李四', '渠道': '企业微信', '渠道标识': 'operator'}
    assert current_sender(future.result()) == expected
    service.input_waiters.pop(user)
    service.adapter.steer = AsyncMock(return_value=True)
    service.live_requests[user] = dict(adapter=service.adapter, event_id='original', data={})
    assert await service.route_active(('supplement', user,
        dict(kind='文本', sender='operator', content='尺寸按新图', origin='wecom', quoted=quoted)))
    event_id, content, attachments = service.adapter.steer.await_args.args
    assert event_id == 'original' and '尺寸按新图' in content and attachments == ()
    assert quoted in content
    assert current_sender(content) == expected
    assert not service.adapter.calls


async def test_daily_followup_identifies_human_but_generation_has_no_sender(daily, known_accounts):
    briefing, _, adapter = daily
    briefing.settings = replace(briefing.settings, accounts_file=known_accounts)
    await briefing.generate()
    assert '【Bridge 本次发送者】' not in adapter.calls[-1][1].prompt
    await briefing.respond('followup', dict(sender='operator', content='核对这一项', quoted='上一份简报'))
    prompt = adapter.calls[-1][1].prompt
    assert current_sender(prompt) == {'姓名': '李四', '渠道': '企业微信', '渠道标识': 'operator'}
    assert '核对这一项' in prompt and '上一份简报' in prompt


def test_new_adapter_reads_current_account_mapping(service, known_accounts):
    user = 'ilink:first:peer'
    service.sources[user] = Source(user, '旧来源标签')
    service.injected_adapter = None
    original = service.adapter_for(user)
    data = yaml.safe_load(known_accounts.read_text(encoding='utf-8'))
    data['people'][0]['name'] = '王五'
    known_accounts.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    assert service.adapter_for(user) is original
    service.source_adapters.pop(user)
    instructions = service.adapter_for(user).settings.base_instructions
    assert '王五' in instructions and '张三' not in instructions
