"""Offline copies: fake senders only; no model chats or real messages."""
import json
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_bridge.relay.cc import split_copies, named_targets
from agent_bridge.relay.ilink import ILinkClient
from agent_bridge.relay.settings import Source
from agent_bridge.models import ProviderRun
from tests.helpers import CREDS, event


def setup_target(service):
    target = 'ilink:second:peer'
    service.sources[target] = Source(target, '杨飞 iLink 微信', ilink_account='second')
    service.ilinks['second'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    return service.ilinks['second'].send


async def test_copy_isolated_from_original_and_context(service):
    send = setup_target(service)
    status = await service.send_model_reply('原正文\n[[CC:杨飞]]指定文字[[/CC]]',
        '标题\n', 'test', 'wxid_test', {'origin': 'wecom_private', 'context_token': 'source-secret'})
    assert status == 'sent'
    assert service.bot.calls == [('test-group', '标题\n原正文')]
    send.assert_awaited_once_with('peer', '指定文字\n\n以上为测试来源的抄送消息，仅用于告知，无需回复。但可以引用本消息来向机器人发起提问。', None)


async def test_final_model_output_routes_copy_with_editable_prompt(service):
    send = setup_target(service)
    async def run(native, request, **kwargs):
        assert '[[CC:' not in request.transport_instructions
        assert '可抄送的真实姓名' not in request.prompt
        return ProviderRun((), SimpleNamespace(final_response='[[CC:杨飞]]通知正文[[/CC]]'), native.native_session_id)
    service.adapter.run = run
    await service.handle(event(service))
    send.assert_awaited_once_with('peer', '通知正文\n\n以上为测试来源的抄送消息，仅用于告知，无需回复。但可以引用本消息来向机器人发起提问。', None)
    assert not service.bot.calls


async def test_copy_only_no_placeholder_and_unknown_name_not_leaked(service, caplog):
    send = setup_target(service)
    assert await service.send_model_reply('[[CC:杨飞]]正文[[/CC]]', '', 'a', 'wxid_test', {}) == 'sent'
    assert not service.bot.calls
    assert await service.send_model_reply('[[CC:不存在]]不能发回原群[[/CC]]', '', 'b', 'wxid_test', {}) == 'failed'
    assert send.await_count == 1 and not service.bot.calls
    assert 'unknown_or_ambiguous_name' in caplog.text


async def test_ambiguous_name_and_no_retry(service):
    send = setup_target(service)
    service.sources['ilink:other'] = Source('ilink:other', '杨飞 iLink 微信')
    assert await service.send_model_reply('[[CC:杨飞]]正文[[/CC]]', '', 'a', 'wxid_test', {}) == 'failed'
    send.assert_not_awaited()
    del service.sources['ilink:other']
    send.return_value = ('unknown', 'failed')
    assert await service.send_model_reply('[[CC:杨飞]]正文[[/CC]]', '', 'b', 'wxid_test', {}) == 'unknown'
    send.assert_awaited_once()


def test_accounts_and_bound_private_use_exact_name(service):
    setup_target(service)
    service.sources['wxid_test'] = Source('wxid_test', '别名', reply_to='ilink:second:peer')
    service.accounts = SimpleNamespace(read=lambda: [{'name': '杨飞', 'wechat_id': 'wxid_test'}])
    assert named_targets(service.accounts, service.sources) == {'杨飞': {'ilink:second:peer'}}
    assert split_copies('正文[[CC:杨飞]]甲[[/CC]][[CC:张三]]乙[[/CC]]') == ('正文', [('杨飞', '甲'), ('张三', '乙')])
    with pytest.raises(ValueError):
        split_copies('[[CC:杨飞]]未闭合')


async def test_text_send_without_context_omits_field(tmp_path):
    calls = []
    def respond(request):
        calls.append(json.loads(request.content)['msg'])
        return httpx.Response(200, json={'ret': 0})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    try:
        assert await client.send('recipient', '正文') == ('sent', None)
    finally:
        await client.close()
    assert len(calls) == 1 and calls[0]['to_user_id'] == 'recipient'
    assert 'context_token' not in calls[0]


def test_cc_format_is_in_initial_instructions(service):
    setup_target(service)
    service.injected_adapter = None
    adapter = service.adapter_for('ilink:second:peer')
    assert '[[CC:真实姓名]]' in adapter.settings.base_instructions
    assert adapter.settings.base_instructions == service.settings.private_instructions
    assert adapter._sdk_options()['base_instructions'] == adapter.settings.base_instructions


async def test_received_copy_enters_next_request_once_and_only_for_recipient(service):
    setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:杨飞]]请核对缺件[[/CC]]', '', 'copy', 'daily-briefing', {})
    assert service.ilinks['second'].send.call_args.args[1] == (
        '请核对缺件\n\n以上为每日简报的抄送消息，仅用于告知，无需回复。但可以引用本消息来向机器人发起提问。')
    service.settings = replace(service.settings, added_prompts=replace(
        service.settings.added_prompts, cc_background='已发给此人的背景：'))
    await service.handle(event(service))
    assert '请核对缺件' not in service.adapter.calls[-1][1].prompt
    assert target in service.cc_context
    await service.handle(('answer', target, dict(kind='文本', sender='peer', content='OK', origin='ilink', context_token='token')))
    prompt = service.adapter.calls[-1][1].prompt
    assert prompt.startswith('已发给此人的背景：')
    assert '请核对缺件' in prompt and 'daily-briefing' in prompt and 'sent_at' in prompt
    assert '以上为每日简报的抄送消息' in prompt
    assert prompt.endswith('本次用户消息：\nOK')
    assert not service.cc_context
    await service.handle(('next', target, dict(kind='文本', sender='peer', content='新问题', origin='ilink', context_token='token')))
    assert service.adapter.calls[-1][1].prompt == '新问题'


async def test_unknown_send_not_added_and_clear_removes_pending_context(service):
    send = setup_target(service)
    target = 'ilink:second:peer'
    send.return_value = ('unknown', 'unconfirmed')
    await service.send_model_reply('[[CC:杨飞]]未确认[[/CC]]', '', 'a', 'daily-briefing', {})
    assert not service.cc_context
    send.return_value = ('sent', None)
    await service.send_model_reply('[[CC:杨飞]]已发送[[/CC]]', '', 'b', 'daily-briefing', {})
    assert service.cc_context[target]
    service.clear_waiting(target)
    assert not service.cc_context


async def test_active_task_receives_copy_background(service):
    setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:杨飞]]新增背景[[/CC]]', '', 'a', 'daily-briefing', {})
    service.adapter.steer = AsyncMock(return_value=True)
    service.live_requests[target] = dict(adapter=service.adapter, event_id='running', data={})
    assert await service.route_active(('b', target, dict(kind='文本', sender='peer', content='一起处理', origin='ilink')))
    assert '新增背景' in service.adapter.steer.call_args.args[1]
    assert not service.cc_context
