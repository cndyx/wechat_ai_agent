"""Offline copies: fake senders only; no model chats or real messages."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_bridge.relay.cc import split_copies, named_targets
from agent_bridge.relay.ilink import ILinkClient
from agent_bridge.relay.settings import Source
from agent_bridge.relay.service import CC_NOTICE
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
    send.assert_awaited_once_with('peer', CC_NOTICE + '指定文字', None)


async def test_final_model_output_routes_copy_with_editable_prompt(service):
    send = setup_target(service)
    async def run(native, request, **kwargs):
        assert '[[CC:' not in request.transport_instructions
        assert '可抄送的真实姓名' not in request.prompt
        return ProviderRun((), SimpleNamespace(final_response='[[CC:杨飞]]通知正文[[/CC]]'), native.native_session_id)
    service.adapter.run = run
    await service.handle(event(service))
    send.assert_awaited_once_with('peer', CC_NOTICE + '通知正文', None)
    assert not service.bot.calls


async def test_copy_only_no_placeholder_and_unknown_name_not_leaked(service, caplog):
    send = setup_target(service)
    assert await service.send_model_reply('[[CC:杨飞]]正文[[/CC]]', '', 'a', 'wxid_test', {}) == 'sent'
    assert not service.bot.calls
    assert await service.send_model_reply('[[CC:不存在]]不能发回原群[[/CC]]', '', 'b', 'wxid_test', {}) == 'failed'
    assert send.await_count == 1
    assert len(service.bot.calls) == 1
    assert '未找到唯一对应的 iLink 联系人' in service.bot.calls[0][1]
    assert '不能发回原群' not in service.bot.calls[0][1]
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
    assert '发送结果未确认' in service.bot.calls[-1][1]


def test_accounts_and_bound_private_use_exact_name(service):
    setup_target(service)
    service.sources['wxid_test'] = Source('wxid_test', '别名', reply_to='ilink:second:peer')
    service.accounts = SimpleNamespace(read=lambda: [{'name': '杨飞', 'wechat_id': 'wxid_test'}])
    assert named_targets(service.accounts, service.sources) == {'杨飞': {'ilink:second:peer'}}
    assert split_copies('正文[[CC:杨飞]]甲[[/CC]][[CC:张三]]乙[[/CC]]') == ('正文', [('杨飞', '甲'), ('张三', '乙')], [])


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
    assert adapter.settings.base_instructions.startswith(service.settings.prompt_for('ilink:second:peer'))
    assert adapter._sdk_options()['base_instructions'] == adapter.settings.base_instructions


async def test_received_copy_is_not_injected_into_unquoted_requests(service):
    setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:杨飞]]请核对缺件[[/CC]]', '', 'copy', 'daily-briefing', {})
    assert service.ilinks['second'].send.call_args.args[1] == CC_NOTICE + '请核对缺件'
    await service.handle(event(service))
    assert '请核对缺件' not in service.adapter.calls[-1][1].prompt
    await service.handle(('answer', target, dict(kind='文本', sender='peer', content='OK', origin='ilink', context_token='token')))
    assert service.adapter.calls[-1][1].prompt == 'OK'
    await service.handle(('next', target, dict(kind='文本', sender='peer', content='新问题', origin='ilink', context_token='token')))
    assert service.adapter.calls[-1][1].prompt == '新问题'


async def test_quoted_copy_reaches_model_only_when_incoming_message_quotes_it(service, tmp_path):
    send = setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:杨飞]]请核对缺件[[/CC]]', '', 'copy', 'daily-briefing', {})
    quoted = send.call_args.args[1]
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={'ret': 0}))))
    try:
        data = await client.message_data(dict(from_user_id='peer', context_token='token', item_list=[
            dict(type=1, text_item={'text': '已经核对'}, ref_msg={'message_item': {'text_item': {'text': quoted}}})]), 'answer')
    finally:
        await client.close()
    await service.handle(('answer', target, data))
    prompt = service.adapter.calls[-1][1].prompt
    assert prompt.startswith('已经核对\n[引用背景] ')
    assert quoted in prompt


@pytest.mark.parametrize('answering', [False, True])
async def test_active_task_does_not_receive_unquoted_copy_background(service, answering):
    import asyncio
    setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:杨飞]]新增背景[[/CC]]', '', 'a', 'daily-briefing', {})
    service.adapter.steer = AsyncMock(return_value=True)
    service.live_requests[target] = dict(adapter=service.adapter, event_id='running', data={})
    if answering:
        future = asyncio.get_running_loop().create_future()
        service.input_waiters[target] = dict(future=future, options=[{'label': 'PDF'}, {'label': 'STP'}], data={}, question='format')
    content = '2' if answering else '一起处理'
    assert await service.route_active(('b', target, dict(kind='文本', sender='peer', content=content, origin='ilink')))
    if answering:
        assert future.result() == 'STP'
        service.adapter.steer.assert_not_awaited()
    else:
        assert service.adapter.steer.call_args.args[1] == content


async def test_malformed_copy_preserves_reply_and_generated_attachment(service):
    setup_target(service)
    service.send_reply = AsyncMock(return_value='sent')
    assert await service.send_model_reply('可发送正文\n[[CC:杨飞]]未闭合内容', '', 'a', 'wxid_test', {},
                                         generated=['result.png']) == 'failed'
    assert service.send_reply.await_args_list[0].args[0] == '可发送正文'
    assert service.send_reply.await_args_list[0].kwargs == {'generated': ['result.png']}
    assert '抄送格式错误' in service.send_reply.await_args_list[1].args[0]
    service.ilinks['second'].send.assert_not_awaited()


async def test_each_copy_part_has_notice_and_send_exception_is_reported(service):
    send = setup_target(service)
    text = '材料已到。' * 200
    await service.send_model_reply('[[CC:杨飞]]' + text + '[[/CC]]', '', 'a', 'wxid_test', {})
    parts = [call.args[1] for call in send.await_args_list]
    assert len(parts) > 1 and all(p.startswith(CC_NOTICE) and len(p.encode('utf-8')) <= 1800 for p in parts)
    assert ''.join(p.removeprefix(CC_NOTICE) for p in parts) == text
    send.reset_mock()
    send.side_effect = ConnectionError('unavailable')
    assert await service.send_model_reply('[[CC:杨飞]]正文[[/CC]]', '', 'b', 'wxid_test', {}) == 'unknown'
    send.assert_awaited_once()
    assert '发送结果未确认' in service.bot.calls[-1][1]
