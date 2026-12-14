import asyncio
import base64
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_bridge.relay.ilink import ILinkClient, checked_base
from agent_bridge.relay.history import MessageHistory
from agent_bridge.relay.settings import Source
from tests.helpers import CREDS


async def test_poll_filters_source_and_self_deduplicates_and_saves_cursor(tmp_path):
    msg = dict(message_type=1, message_id=1, from_user_id='peer', context_token='secret-context',
        item_list=[{'type': 1, 'text_item': {'text': '你好。'}}])
    count = 0
    def response(req):
        nonlocal count
        assert req.headers['Authorization'] == 'Bearer secret-token'
        count += 1
        if count > 1: raise asyncio.CancelledError()
        return httpx.Response(200, json={'ret': 0, 'get_updates_buf': 'cursor',
            'msgs': [dict(msg, from_user_id='other'), dict(msg, message_type=2), msg, msg]})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(response)))
    events = []
    with pytest.raises(asyncio.CancelledError):
        await client.receive(events.append, {'ilink:peer'})
    await client.close()
    assert len(events) == 1 and events[0][1] == 'ilink:peer'
    assert events[0][2]['content'] == '你好。'
    assert events[0][2]['has_text'] is True
    assert json.loads(client.path.read_text())['cursor'] == 'cursor'
    assert 'secret-context' not in client.path.read_text()


async def test_send_uses_event_context_and_does_not_retry(tmp_path):
    calls = []
    def response(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={'ret': -1, 'errcode': -14})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(response)))
    assert await client.send('peer', '回答', 'context') == ('unknown', 'ilink_delivery_unconfirmed')
    assert len(calls) == 1 and calls[0]['msg']['context_token'] == 'context'
    assert calls[0]['msg']['to_user_id'] == 'peer'
    await client.close()


@pytest.mark.parametrize('context', [None, 'context'])
async def test_typing_requests_use_peer_ticket_status_and_short_timeout(tmp_path, context):
    calls = []
    def response(req):
        calls.append((req.url.path.rsplit('/', 1)[-1], json.loads(req.content)))
        assert req.extensions['timeout']['read'] == 5
        return httpx.Response(200, json={'typing_ticket': 'ticket'})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(response)))
    try:
        ticket = await client.typing_ticket('peer', context)
        await client.send_typing('peer', ticket, 1)
        await client.send_typing('peer', ticket, 2)
        assert [name for name, _ in calls] == ['getconfig', 'sendtyping', 'sendtyping']
        assert calls[0][1]['ilink_user_id'] == 'peer'
        assert calls[0][1].get('context_token') == context
        assert ('context_token' in calls[0][1]) == (context is not None)
        assert [(body['ilink_user_id'], body['typing_ticket'], body['status'])
                for _, body in calls[1:]] == [('peer', 'ticket', 1), ('peer', 'ticket', 2)]
    finally:
        await client.close()


@pytest.mark.parametrize('quoted', [
    {'message_item': {'type': 1, 'text_item': {'text': '此前订单\n金额 100 元'}}, 'title': '备用标题'},
    {'title': '此前订单\n金额 100 元'},
])
async def test_text_reference_is_separate_from_current_message(tmp_path, quoted):
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: pytest.fail('Text references must not make network requests'))))
    try:
        data = await client.message_data(dict(from_user_id='peer', context_token='context', item_list=[
            {'type': 1, 'text_item': {'text': '这笔金额对吗？'}, 'ref_msg': quoted}]), 'event')
        assert data['content'] == '这笔金额对吗？\n[引用背景] 此前订单\n金额 100 元'
        assert data['attachments'] == []
        assert data['has_text'] is True
    finally:
        await client.close()


async def test_voice_transcript_counts_as_text_but_media_and_quotes_do_not(tmp_path):
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient())
    client.download = AsyncMock(side_effect=[
        dict(kind='image', name='photo.png', path='photo.png'),
        dict(kind='file', name='drawing.pdf', path='drawing.pdf'),
        ValueError('download failed'),
    ])
    async def parse(item):
        return await client.message_data(dict(from_user_id='peer', context_token='context',
            item_list=[item]), 'event')
    try:
        transcript = await parse({'type': 3, 'voice_item': {'text': '检查图纸'}})
        assert transcript['has_text'] is True and transcript['content'] == '[语音转写] 检查图纸'
        for kind in [2, 4, 2]:
            media = await parse({'type': kind})
            assert media['has_text'] is False
        assert not media['attachments'] and '下载或解密失败' in media['content']
        quote = await parse({'type': 1, 'text_item': {'text': ''}, 'ref_msg': {'title': '引用内容'}})
        assert quote['has_text'] is False and '[引用背景] 引用内容' in quote['content']
        voice = await parse({'type': 3, 'voice_item': {}})
        assert voice['has_text'] is False
    finally:
        await client.close()


async def test_ilink_text_submits_pending_media_and_uses_latest_reply_context(service, tmp_path):
    service.sources['ilink:peer'] = Source('ilink:peer', 'iLink 微信')
    service.ilinks['default'] = type('Bot', (), {'send': AsyncMock(return_value=('sent', None))})()
    service.history = MessageHistory(tmp_path / 'journal.jsonl', 'test-account')
    service.enqueue(('a', 'ilink:peer', dict(kind='文本', content='[已接收图片附件]',
        sender='peer', origin='ilink', context_token='older', has_text=False,
        attachments=[dict(kind='image', name='photo.png', path='photo.png')])))
    timer = service.private_timers['ilink:peer']
    assert service.pending.empty()
    service.enqueue(('b', 'ilink:peer', dict(kind='文本', content='检查图片',
        sender='peer', origin='ilink', context_token='new-context', has_text=True)))
    assert timer.cancelled() and service.pending.qsize() == 1
    assert not service.private_buffers and not service.private_timers
    await service.handle(await service.next_event())
    assert service.bot.calls == []
    service.ilinks['default'].send.assert_awaited_once_with('peer', '回答', 'new-context')
    assert service.adapter.calls[0][1].prompt.startswith('[已接收图片附件]\n\n检查图片')
    assert service.adapter.calls[0][1].input_attachments[0].name == 'photo.png'
    assert service.adapter.calls[0][1].transport_instructions == ""
    assert service.sessions.get('ilink:peer') == 'test-thread'
    assert 'new-context' not in (tmp_path / 'journal.jsonl').read_text(encoding='utf-8')
    service.adapter.archive_session = AsyncMock()
    service.enqueue(('reset', 'ilink:peer', dict(kind='文本', content='/new', sender='peer',
        origin='ilink', context_token='reset-context')))
    await service.reset_tasks['ilink:peer']
    service.adapter.archive_session.assert_awaited_once_with('test-thread')
    assert service.sessions.get('ilink:peer') is None
    assert service.ilinks['default'].send.call_args.args[0] == 'peer'
    assert service.bot.calls == []


async def test_file_decrypt_preserves_display_name_without_path_traversal(tmp_path):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7
    key = b'a' * 16
    pad = PKCS7(128).padder(); padded = pad.update(b'file body') + pad.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor(); data = enc.update(padded) + enc.finalize()
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, content=data))))
    result = await client.message_data(dict(from_user_id='peer', context_token='context', item_list=[
        {'type': 4, 'file_item': {'file_name': '../../report.txt', 'media': {
            'aes_key': base64.b64encode(key).decode(), 'encrypt_query_param': 'param'}}}]), 'event')
    from pathlib import Path
    path = Path(result['attachments'][0]['path'])
    assert path.is_relative_to(tmp_path) and path.read_bytes() == b'file body'
    assert result['attachments'][0]['name'] == 'report.txt'
    assert result['has_text'] is False
    await client.close()


@pytest.mark.parametrize('url', ['http://ilinkai.weixin.qq.com', 'https://evil.test',
    'https://ilinkai.weixin.qq.com@evil.test', 'https://ilinkai.weixin.qq.com.evil.test'])
def test_credentials_only_go_to_ilink_host(url):
    with pytest.raises(ValueError): checked_base(url)


def test_accounts_store_separately_and_preserve_legacy_binding(tmp_path, monkeypatch):
    from agent_bridge.relay import ilink
    saved = {}
    monkeypatch.setattr(ilink, 'save_login', lambda root, value: saved.update({str(root): value}))
    first = ilink.store_account(tmp_path, CREDS)
    second = ilink.store_account(tmp_path, {**CREDS, 'ilink_bot_id': 'bot2', 'bot_token': 'token2'})
    assert first['account'] != second['account'] and len(saved) == 2
    assert ilink.store_account(tmp_path, CREDS)['account'] == first['account']
    (tmp_path / 'login.dpapi').touch()
    monkeypatch.setattr(ilink, 'load_login', lambda root: CREDS)
    legacy = ilink.store_account(tmp_path, CREDS)
    assert legacy == {'account': 'default', 'peer': 'peer'}
    assert ilink.conversation_id('default', 'peer') == 'ilink:peer'
    assert ilink.conversation_id(first['account'], 'peer') != ilink.conversation_id(second['account'], 'peer')


async def test_same_peer_on_two_accounts_has_independent_buffer_context_and_reply(service):
    for account in ['first', 'second']:
        user = f'ilink:{account}:peer'
        service.sources[user] = Source(user, account, ilink_account=account)
        service.ilinks[account] = type('Bot', (), {'send': AsyncMock(return_value=('sent', None))})()
        service.enqueue((account + '-media', user, dict(kind='文本', content=account + '资料', sender='peer',
            origin='ilink', context_token=account + '-old', has_text=False)))
    assert len(service.private_buffers) == 2
    for account in ['first', 'second']:
        service.enqueue((account, f'ilink:{account}:peer', dict(kind='文本', content=account, sender='peer',
            origin='ilink', context_token=account + '-context', has_text=True)))
        await service.handle(await service.next_event())
        service.ilinks[account].send.assert_awaited_once_with('peer', '回答', account + '-context')
        if account == 'first': assert 'ilink:second:peer' in service.private_buffers
    assert [request.prompt for _, request in service.adapter.calls] == ['first资料\n\nfirst', 'second资料\n\nsecond']
    assert not service.private_buffers and not service.private_timers
    assert service.adapter.created == ['ilink:first:peer', 'ilink:second:peer']
    assert service.bot.calls == []


async def test_one_account_failure_does_not_stop_other_accounts(service, monkeypatch):
    from agent_bridge.relay import ilink
    seen = []
    class Client:
        def __init__(self, root, account):
            if account == 'bad': raise ValueError('expired')
            self.credentials = {'ilink_bot_id': account}
            self.account, self.root = account, root
        async def receive(self, callback, allowed):
            seen.append((self.account, self.root, allowed))
    monkeypatch.setattr(ilink, 'ILinkClient', Client)
    for account in ['bad', 'first', 'second']:
        user = f'ilink:{account}:peer'
        service.sources[user] = Source(user, account, ilink_account=account)
    await service.start_ilinks()
    await asyncio.gather(*service.ilink_tasks)
    assert set(service.ilinks) == {'first', 'second'}
    assert [allowed for _, _, allowed in seen] == [{'ilink:first:peer'}, {'ilink:second:peer'}]
    assert seen[0][1] != seen[1][1]


async def test_poll_emits_account_scoped_conversation(tmp_path):
    requests = 0
    def response(req):
        nonlocal requests
        requests += 1
        if requests > 1: raise asyncio.CancelledError()
        return httpx.Response(200, json={'msgs': [dict(message_type=1, message_id=1,
            from_user_id='peer', context_token='context', item_list=[])]})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(response)), account='first')
    events = []
    with pytest.raises(asyncio.CancelledError):
        await client.receive(events.append, {'ilink:first:peer'})
    assert len(events) == 1 and events[0][1] == 'ilink:first:peer'
    await client.close()


async def test_poll_reconnect_preserves_cursor_and_can_cancel(tmp_path, monkeypatch):
    from agent_bridge.relay import ilink
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient())
    client.cursor = 'existing-cursor'
    client.ready = True
    client.post = AsyncMock(side_effect=[httpx.ReadError('offline'),
        {'get_updates_buf': 'next-cursor', 'msgs': []}])
    waits = []
    async def delay(seconds):
        waits.append(seconds)
        if seconds == 30:
            assert not client.ready
        else:
            raise asyncio.CancelledError()
    monkeypatch.setattr(ilink.asyncio, 'sleep', delay)
    events = []
    try:
        with pytest.raises(asyncio.CancelledError):
            await client.receive(events.append, {'ilink:peer'})
        assert waits == [30, .2]
        assert client.post.call_args_list[1].args[1] == {'get_updates_buf': 'existing-cursor'}
        assert client.cursor == 'next-cursor' and not client.ready and not events
    finally:
        await client.close()
