"""Offline copies: fake senders only; no model chats or real messages."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_bridge.relay.cc import CC_NOTICE, split_copies, named_targets, source_location
from agent_bridge.relay.ilink import ILinkClient
from agent_bridge.relay.log_view import log_text
from agent_bridge.relay.settings import Source
from agent_bridge.models import ProviderRun
from tests.helpers import CREDS, event


def test_opencode_source_location():
    quote = CC_NOTICE + '来源：测试来源\n源对话 ID：ses_abc123\n\n通知正文'
    assert source_location(quote) == 'opencode session export --standalone ses_abc123'
    assert not source_location(quote.replace('ses_abc123', 'ses_abc123 & other'))


def copy_header(source, session_id):
    return (f'【抄送】这是一条来自👤{source}对话中的抄送消息。如需追问，请引用本条消息。\n'
            f'源对话 ID：{session_id}\n━━━━━━━━━━\n')


def setup_target(service):
    target = 'ilink:second:peer'
    service.sources[target] = Source(target, '李四 iLink', ilink_account='second')
    service.ilinks['second'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    return service.ilinks['second'].send


async def test_copy_isolated_from_original_and_context(service):
    send = setup_target(service)
    status = await service.send_model_reply('原正文\n[[CC:李四]]指定文字[[/CC]]',
        '标题\n', 'test', 'wxid_test', {'origin': 'wecom_private', 'reply_target': 'test-group', 'context_token': 'source-secret'}, session_id='test-thread')
    assert status == 'sent'
    assert service.bot.calls == [('test-group', '标题\n原正文')]
    send.assert_awaited_once_with('peer', copy_header('测试来源', 'test-thread') + '指定文字',
                                  None, cc_session_id='test-thread')


async def test_final_model_output_routes_copy_with_editable_prompt(service):
    send = setup_target(service)
    async def run(native, request, **kwargs):
        assert '[[CC:' not in request.transport_instructions
        assert '可抄送的真实姓名' not in request.prompt
        return ProviderRun((), SimpleNamespace(final_response='[[CC:李四]]通知正文[[/CC]]'), native.native_session_id)
    service.adapter.run = run
    await service.handle(event(service))
    send.assert_awaited_once_with('peer', copy_header('测试来源', 'test-thread') + '通知正文', None, cc_session_id='test-thread')
    assert not service.bot.calls


async def test_copy_only_no_placeholder_and_unknown_name_not_leaked(service, caplog):
    send = setup_target(service)
    assert await service.send_model_reply('[[CC:李四]]正文[[/CC]]', '', 'a', 'wxid_test', {}, session_id='test-thread') == 'sent'
    assert not service.bot.calls
    assert await service.send_model_reply('[[CC:不存在]]不能发回原群[[/CC]]', '', 'b', 'wxid_test', {}, session_id='test-thread') == 'failed'
    assert send.await_count == 1
    assert len(service.bot.calls) == 1
    assert '未找到唯一对应的 iLink 联系人' in service.bot.calls[0][1]
    assert '不能发回原群' not in service.bot.calls[0][1]
    assert 'unknown_or_ambiguous_name' in caplog.text


async def test_copy_rejection_preserves_codes_and_keeps_detail_local(service, tmp_path, caplog):
    setup_target(service)
    def respond(request):
        return httpx.Response(200, json={'ret': -1, 'errcode': -14, 'errmsg': '测试拒绝原因'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        service.ilinks['second'] = ILinkClient(tmp_path, CREDS, http, 'second')
        status = await service.send_model_reply('[[CC:李四]]私密正文[[/CC]]', '', 'copy', 'wxid_test', {'reply_target': 'test-group'}, session_id='test-thread')
    assert status == 'failed'
    assert service.bot.calls == [('test-group', '❌抄送未完成（李四）：iLink 拒绝发送（ret=-1 errcode=-14）。')]
    assert 'iLink CC delivery: id=copy' in caplog.text
    assert 'account=second status=failed code=ilink_rejected ret=-1 errcode=-14' in caplog.text
    diagnostic = log_text(caplog.text, 'iLink 请求失败', errors_only=True)
    assert 'http=200' in diagnostic and 'errmsg=测试拒绝原因' in diagnostic
    assert '私密正文' not in caplog.text


async def test_ambiguous_name_and_no_retry(service):
    send = setup_target(service)
    service.sources['ilink:other'] = Source('ilink:other', '李四 iLink')
    assert await service.send_model_reply('[[CC:李四]]正文[[/CC]]', '', 'a', 'wxid_test', {}, session_id='test-thread') == 'failed'
    send.assert_not_awaited()
    del service.sources['ilink:other']
    send.return_value = ('unknown', 'failed')
    assert await service.send_model_reply('[[CC:李四]]正文[[/CC]]', '', 'b', 'wxid_test', {}, session_id='test-thread') == 'unknown'
    send.assert_awaited_once()
    assert '发送结果未确认' in service.bot.calls[-1][1]


def test_short_ilink_label_as_copy_target(service):
    service.sources['ilink:short'] = Source('ilink:short', '李四 iLink')
    service.sources['ilink:auto'] = Source('ilink:auto', 'iLink 微信 2')
    service.sources['ilink:legacy'] = Source('ilink:legacy', '李四 iLink 微信')
    service.sources['ilink:other'] = Source('ilink:other', '其他')
    assert named_targets(service.accounts, service.sources) == {'李四': {'ilink:short'}}


def test_accounts_and_bound_private_use_exact_name(service):
    setup_target(service)
    service.sources['wxid_test'] = Source('wxid_test', '别名', reply_to='ilink:second:peer')
    service.accounts = SimpleNamespace(read=lambda: [{'name': '李四', 'wechat_id': 'wxid_test'}])
    assert named_targets(service.accounts, service.sources) == {'李四': {'ilink:second:peer'}}
    assert split_copies('正文[[CC:李四]]甲[[/CC]][[CC:张三]]乙[[/CC]]') == ('正文', [('李四', '甲'), ('张三', '乙')], [])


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
    assert adapter.settings.base_instructions.startswith(service.settings.added('protocol', 'ilink:second:peer'))
    assert adapter.settings.base_instructions.endswith(service.settings.private_instructions)
    assert adapter._sdk_options()['base_instructions'] == adapter.settings.base_instructions


async def test_received_copy_is_not_injected_into_unquoted_requests(service):
    setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:李四]]请核对缺件[[/CC]]', '', 'copy', 'wxid_test', {}, session_id='copy-thread')
    assert service.ilinks['second'].send.call_args.args[1] == copy_header('测试来源', 'copy-thread') + '请核对缺件'
    await service.handle(event(service))
    assert '请核对缺件' not in service.adapter.calls[-1][1].prompt
    await service.handle(('answer', target, dict(kind='文本', sender='peer', content='OK', origin='ilink', context_token='token')))
    assert service.adapter.calls[-1][1].prompt == 'OK'
    await service.handle(('next', target, dict(kind='文本', sender='peer', content='新问题', origin='ilink', context_token='token')))
    assert service.adapter.calls[-1][1].prompt == '新问题'


async def test_quoted_copy_reaches_model_only_when_incoming_message_quotes_it(service, tmp_path):
    send = setup_target(service)
    target = 'ilink:second:peer'
    await service.send_model_reply('[[CC:李四]]请核对缺件[[/CC]]', '', 'copy', 'wxid_test', {}, session_id='copy-thread')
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


@pytest.mark.parametrize('archived', [False, True])
@pytest.mark.parametrize('custom', [False, True])
async def test_copy_id_only_reaches_private_batch_with_original_thread(service, tmp_path, monkeypatch, archived, custom):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    sender, recipient = 'ilink:sender', 'ilink:second:peer'
    original_id = '00000000-1234-5678-9abc-000000000001'
    rollouts = tmp_path / ('archived_sessions' if archived else 'sessions/2026/12/15')
    rollouts.mkdir(parents=True)
    path = rollouts / f'rollout-2026-12-15T15-17-24-{original_id}.jsonl'
    path.write_text('unrelated-private-text', encoding='utf-8')
    setup_target(service)
    service.sources[sender] = Source(sender, '甲 iLink')
    service.sessions.bind(sender, original_id)
    service.sessions.bind(recipient, 'receiver-thread')
    service.accounts.read = lambda: [dict(name='甲', ilink_conversation=sender)]
    sent = []
    def respond(req):
        if req.url.path.endswith('/sendmessage'):
            sent.append(json.loads(req.content)['msg'])
        return httpx.Response(200, json={'ret': 0, 'message_id': 2**63 + len(sent)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        service.ilinks['second'] = ILinkClient(tmp_path, CREDS, http, 'second')
        original = service.settings
        if custom:
            service.settings = replace(original, added_prompts=replace(original.added_prompts,
                cc_message='<message.text>（<source.name> · <session.id>）'))
        assert await service.send_model_reply('[[CC:李四]]请核对到货[[/CC]]', '', 'copy', sender, {}, session_id=original_id) == 'sent'
        copy = sent[0]['item_list'][0]['text_item']['text']
        if custom:
            assert copy == f'请核对到货（甲 · {original_id}）'
            service.settings = original  # Reply arrives after another format change.
        else:
            assert copy == copy_header('甲', original_id) + '请核对到货'
        service.sessions.bind(sender, 'after-new')
        client = ILinkClient(tmp_path, CREDS, http, 'second')
        data = await client.message_data(dict(from_user_id='peer', context_token='reply-token', item_list=[
            dict(type=1, text_item={'text': '这是谁发的'}, ref_msg={'svr_id': str(2**63 + 1)})]), 'follow')
        service.enqueue(('follow', recipient, data))
        await service.handle(service.pending.get_nowait())
    native, request = service.adapter.calls[-1]
    assert native.native_session_id == 'receiver-thread'
    assert '这是谁发的\n[引用背景] ' + copy in request.prompt
    assert str(path) in request.prompt and 'unrelated-private-text' not in request.prompt
    assert 'after-new' not in request.prompt
    assert len(sent) == 2 and sent[1]['to_user_id'] == 'peer'


async def test_daily_copy_identifies_briefing_session(service):
    send = setup_target(service)
    await service.send_copy('daily', 'daily-briefing', '每日简报', 'briefing-thread', '李四', 'ilink:second:peer', '提醒')
    first, last = send.await_args_list
    assert first.args[1] == '📊每日简报\n源对话 ID：briefing-thread\n━━━━━━━━━━\n提醒'
    assert last.args[1] == '以上为每日简报，无需回复。'
    assert first.kwargs == last.kwargs == {'cc_session_id': 'briefing-thread'}


async def test_active_task_does_not_receive_unquoted_copy_background(service):
    setup_target(service)
    target = 'ilink:second:peer'
    await service.send_copy('a', 'daily-briefing', '每日简报', 'briefing-thread', '李四', target, '新增背景')
    service.adapter.steer = AsyncMock(return_value=True)
    service.live_requests[target] = dict(adapter=service.adapter, event_id='running', data={})
    assert await service.route_active(('b', target, dict(kind='文本', sender='peer', content='2', origin='ilink')))
    assert service.adapter.steer.call_args.args[1] == '2'


async def test_malformed_copy_preserves_reply_and_generated_attachment(service):
    setup_target(service)
    service.send_reply = AsyncMock(return_value='sent')
    assert await service.send_model_reply('可发送正文\n[[CC:李四]]未闭合内容', '', 'a', 'wxid_test', {},
                                         generated=['result.png'], session_id='test-thread') == 'failed'
    assert service.send_reply.await_args_list[0].args[0] == '可发送正文'
    assert service.send_reply.await_args_list[0].kwargs['generated'] == ['result.png']
    assert service.send_reply.await_args_list[1].args[0] == '❌抄送未完成（李四）：抄送标记未闭合。'
    service.ilinks['second'].send.assert_not_awaited()


async def test_each_copy_part_has_notice_and_send_exception_is_reported(service):
    send = setup_target(service)
    service.sessions.bind('wxid_test', 'source-thread')
    notice = copy_header('测试来源', 'source-thread')
    text = '材料已到。' * 200
    await service.send_model_reply('[[CC:李四]]' + text + '[[/CC]]', '', 'a', 'wxid_test', {}, session_id='source-thread')
    parts = [call.args[1] for call in send.await_args_list]
    assert len(parts) > 1 and all(p.startswith(notice) and len(p.encode('utf-8')) <= 1800 for p in parts)
    assert ''.join(p.removeprefix(notice) for p in parts) == text
    send.reset_mock()
    send.side_effect = ConnectionError('unavailable')
    assert await service.send_model_reply('[[CC:李四]]正文[[/CC]]', '', 'b', 'wxid_test', {}, session_id='test-thread') == 'unknown'
    send.assert_awaited_once()
    assert '发送结果未确认' in service.bot.calls[-1][1]


async def test_custom_cc_hint_requires_verified_source(service):
    from dataclasses import replace
    templates = replace(service.settings.added_prompts, cc_source='来源 <cc.location>')
    service.settings = replace(service.settings, added_prompts=templates)
    quote = CC_NOTICE + '来源：测试来源\n源对话 ID：ses_abc123\n\n通知正文'
    data = dict(origin='ilink', kind='文本', content=quote)
    for verified in [False, True]:
        if verified:
            data['verified_quote'] = quote
        prepared, _ = await service.prepare_message('event', 'ilink:first:peer', data)
        assert ('来源 opencode session export --standalone ses_abc123' in prepared['content']) == verified


async def test_recipient_and_reason_share_one_failure_template(service):
    send = setup_target(service)
    service.settings = replace(service.settings, added_prompts=replace(
        service.settings.added_prompts, cc_failed='<recipient.name> / <error.reason>'))
    text = '正文[[CC:李四]]  [[/CC]][[CC:李四]]正常[[/CC]][[CC:张三]]未闭合'
    send.return_value = ('failed', 'ilink_rejected ret=-1 errcode=-14')
    status = await service.send_model_reply(text, '', 'id', 'wxid_test', {}, session_id='test-thread')
    assert status == 'failed'
    assert service.bot.calls[0][1] == '正文'
    assert service.bot.calls[1][1].splitlines() == [
        '李四 / 抄送正文为空', '张三 / 抄送标记未闭合', '李四 / iLink 拒绝发送（ret=-1 errcode=-14）']
    send.assert_awaited_once()
    assert send.call_args.kwargs == {'cc_session_id': 'test-thread'}
