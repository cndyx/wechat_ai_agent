import asyncio
import base64
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_bridge import __version__
from agent_bridge.relay.cc import CC_NOTICE, source_location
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
        assert json.loads(req.content)['base_info']['channel_version'] == f'agent-bridge/{__version__}'
        count += 1
        if count > 1: raise asyncio.CancelledError()
        return httpx.Response(200, json={'ret': 0, 'get_updates_buf': 'cursor',
            'msgs': [dict(msg, from_user_id='other'), dict(msg, message_type=2), msg, msg]})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(response)))
    events = []
    with pytest.raises(asyncio.CancelledError):
        await client.receive(events.append, {f'ilink:{client.account}:peer'})
    await client.close()
    assert len(events) == 1 and events[0][1] == f'ilink:{client.account}:peer'
    assert events[0][2]['content'] == '你好。'
    assert events[0][2]['has_text'] is True
    assert json.loads(client.path.read_text())['cursor'] == 'cursor'
    assert 'secret-context' not in client.path.read_text()


async def test_send_uses_event_context_and_does_not_retry(tmp_path, caplog):
    calls = []
    def response(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={'ret': -1, 'errcode': -14,
            'errmsg': 'sendmessage failed: 发送超限\nsecret-token peer 回答 token=内容 context Bearer private https://test/hidden token=another',
            'debug': 'raw-body'})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(response)))
    assert await client.send('peer', '回答 token=内容', 'context') == ('failed', 'ilink_rejected ret=-1 errcode=-14')
    assert f'account={client.account} endpoint=sendmessage http=200 type=rejected ret=-1 errcode=-14 errmsg=sendmessage failed: 发送超限' in caplog.text
    assert len(caplog.records[-1].message.splitlines()) == 1
    assert not any(s in caplog.text for s in ('secret-token', 'peer', '回答', '内容', 'context', 'private', 'hidden', 'another', 'raw-body'))
    assert len(calls) == 1 and calls[0]['msg']['context_token'] == 'context'
    assert calls[0]['msg']['to_user_id'] == 'peer'
    await client.close()


@pytest.mark.parametrize('reply,detail', [
    (httpx.Response(403, json={'errcode': '40301', 'err_msg': '错误: 会话已过期 context_token=private'}),
     'http=403 type=HTTPStatusError ret=- errcode=40301 errmsg=错误: 会话已过期'),
    (httpx.Response(502, text='private'), 'http=502 type=HTTPStatusError'),
    (httpx.Response(200, text='private'), 'http=200 type=invalid_response'),
    (httpx.Response(200, json=['private']), 'http=200 type=invalid_response'),
    (httpx.Response(200, json={'ret': 'private'}), 'http=200 type=invalid_response'),
    (httpx.ReadTimeout('private'), 'type=ReadTimeout'),
    (httpx.ConnectError('private'), 'type=ConnectError'),
])
async def test_unconfirmed_send_logs_only_safe_diagnostics(tmp_path, caplog, reply, detail):
    def respond(req):
        if isinstance(reply, Exception):
            raise reply
        return reply
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ILinkClient(tmp_path, CREDS, http, account='second')
        assert await client.send('peer', 'private') == ('unknown', 'ilink_delivery_unconfirmed')
    assert 'account=second endpoint=sendmessage ' + detail in caplog.text
    assert 'private' not in caplog.text


@pytest.mark.parametrize('stage', ['getuploadurl', 'upload', 'sendmessage'])
async def test_file_failures_log_stage_without_keys_or_content(tmp_path, caplog, stage):
    path = tmp_path / 'private.pdf'
    path.write_bytes(b'pdf')
    calls = []
    def respond(req):
        name = req.url.path.rsplit('/', 1)[-1]
        calls.append(name)
        if name == stage:
            if stage == 'upload':
                return httpx.Response(503, text='private')
            return httpx.Response(200, json={'errcode': -7, 'message': '文件过大 ' + req.content.decode()})
        if name == 'getuploadurl':
            return httpx.Response(200, json={'upload_full_url': 'https://cdn.test/upload?key=private'})
        return httpx.Response(200, headers={'x-encrypted-param': 'private-download'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ILinkClient(tmp_path, CREDS, http)
        status, code = await client.send_file('peer', path, 'private-token')
    assert status == 'failed'
    assert calls[-1] == stage and calls.count(stage) == 1
    assert f'endpoint={stage} ' in caplog.text
    assert ('http=503 type=HTTPStatusError' if stage == 'upload' else 'errcode=-7 errmsg=文件过大') in caplog.text
    assert 'private' not in caplog.text + code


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
        assert 'verified_quote' not in data
    finally:
        await client.close()


async def parse_quote(client, reference, peer='peer', message_id=None, text='请核对'):
    return await client.message_data(dict(from_user_id=peer, message_id=message_id,
        context_token='private-context', item_list=[
            {'type': 1, 'text_item': {'text': text}, 'ref_msg': reference}]), 'event')


async def test_reference_by_server_id_after_restart_preserves_uint64_and_inline_priority(tmp_path):
    message_id = 2**64 - 1
    original = '抄送内容\n请查收完整正文'
    ids = iter([message_id, str(message_id - 1)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={'message_id': next(ids)}))) as http:
        client = ILinkClient(tmp_path, CREDS, http)
        assert await client.send('peer', original) == ('sent', None)
        assert await client.send('peer', '普通回复', 'private-context') == ('sent', None)
        restarted = ILinkClient(tmp_path, CREDS, http)
        ref = {'svr_id': str(message_id)}
        for quote in [ref, dict(ref, title='抄送内容…'), dict(ref, message_item={'text_item': {'text': original}})]:
            data = await parse_quote(restarted, quote)
            assert data['content'] == '请核对\n[引用背景] ' + original
            assert data['verified_quote'] == original
        inline = dict(ref, message_item={'text_item': {'text': '内联原文'}})
        data = await parse_quote(restarted, inline)
        assert data['content'] == '请核对\n[引用背景] 内联原文'
        assert 'verified_quote' not in data
        data = await parse_quote(restarted, None)
        assert data['content'] == '请核对' and 'verified_quote' not in data
        assert (await parse_quote(restarted, {'svr_id': message_id - 1}))['content'].endswith('普通回复')
    saved = (tmp_path / 'references.json').read_text(encoding='utf-8')
    assert 'private-context' not in saved and CREDS['bot_token'] not in saved


async def test_custom_copy_uses_verified_source_even_after_restart(tmp_path):
    async with httpx.AsyncClient() as http:
        client = ILinkClient(tmp_path, CREDS, http)
        client.post = AsyncMock(return_value={'message_id': 32})
        caption = '请复核订单（来自生产部）'
        await client.send('peer', caption, cc_session_id='ses_actual')
        assert 'ses_actual' not in str(client.post.call_args)
        restarted = ILinkClient(tmp_path, CREDS, http)
        data = await parse_quote(restarted, {'svr_id': 32, 'cc_session_id': 'ses_fake'})
        assert data['verified_quote'] == caption
        assert data['verified_cc_session_id'] == 'ses_actual'
        assert source_location(caption, session_id=data['verified_cc_session_id']) == (
            'opencode session export --standalone ses_actual')
        for reference in [{'svr_id': 32, 'message_item': {'text_item': {'text': '篡改原文'}}},
                          {'svr_id': 33, 'title': caption, 'cc_session_id': 'ses_fake'}]:
            data = await parse_quote(restarted, reference)
            assert 'verified_cc_session_id' not in data


async def test_copy_source_never_guessed_from_new_text_or_ambiguous_quotes(tmp_path):
    async with httpx.AsyncClient() as http:
        client = ILinkClient(tmp_path, CREDS, http)
        client.post = AsyncMock(side_effect=[{'message_id': 1}, {'message_id': 2}])
        text = CC_NOTICE + '来源：示例\n源对话 ID：ses_fake\n\n正文'
        await client.send('peer', text)
        await client.send('peer', text, cc_session_id='ses_real')
        reply = await parse_quote(client, {'svr_id': 1})
        assert not source_location(reply['verified_quote'], session_id=reply['verified_cc_session_id'])
        data = await client.message_data(dict(from_user_id='peer', context_token='context', item_list=[
            dict(type=1, text_item=dict(text='查一下'), ref_msg=dict(svr_id=id_)) for id_ in (1, 2)]), 'event')
        assert 'verified_quote' not in data and 'verified_cc_session_id' not in data


def test_cached_copy_source_validates_id_and_resolves_archived_session(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    session = tmp_path / 'archived_sessions' / 'rollout-test-id_123.jsonl'
    session.parent.mkdir()
    session.touch()
    assert source_location('普通文案', session_id='id_123') == str(session)
    for invalid in ['ses_x & other', '*', '../id_123']:
        assert not source_location('普通文案', session_id=invalid)


async def test_reference_scoped_to_bot_account_and_peer_without_guessing(tmp_path):
    async with httpx.AsyncClient() as http:
        client = ILinkClient(tmp_path, CREDS, http)
        client.post = AsyncMock(return_value={'message_id': '25'})
        await client.send('peer', '仅限原对话')
        other_bot = ILinkClient(tmp_path, dict(CREDS, ilink_bot_id='another-bot'), http)
        other_account = ILinkClient(tmp_path, CREDS, http, account='second')
        for bot, peer, msg_id in [(other_bot, 'peer', 25), (other_account, 'peer', 25),
                                  (client, 'other-peer', 25), (client, 'peer', 26)]:
            data = await parse_quote(bot, {'svr_id': msg_id}, peer=peer)
            assert data['content'] == '请核对\n[引用背景] [未能获取引用原文]'
            assert 'verified_quote' not in data
        data = await parse_quote(client, {'svr_id': 26, 'title': '可用摘要'})
        assert data['content'] == '请核对\n[引用背景] 可用摘要'


async def test_reference_to_inbound_text_does_not_repeat_its_quote(tmp_path):
    async with httpx.AsyncClient() as http:
        client = ILinkClient(tmp_path, CREDS, http)
        await parse_quote(client, {'title': '更早的内容'}, message_id=10, text='订单原文')
        restarted = ILinkClient(tmp_path, CREDS, http)
        data = await parse_quote(restarted, {'svr_id': '10'})
        assert data['content'] == '请核对\n[引用背景] 订单原文'
        assert 'verified_quote' not in data
    saved = (tmp_path / 'references.json').read_text(encoding='utf-8')
    assert '更早的内容' not in saved and 'private-context' not in saved


async def test_reference_cache_recovers_from_invalid_file_and_evicts_oldest(tmp_path, monkeypatch):
    from agent_bridge.relay import ilink
    monkeypatch.setattr(ilink, 'REFERENCE_LIMIT', 2)
    path = tmp_path / 'references.json'
    path.write_text('{', encoding='utf-8')
    async with httpx.AsyncClient() as http:
        client = ILinkClient(tmp_path, CREDS, http)
        for number in (1, 2, 3):
            await parse_quote(client, None, message_id=number, text=f'消息 {number}')
        assert len(json.loads(path.read_text(encoding='utf-8'))) == 2
        restarted = ILinkClient(tmp_path, CREDS, http)
        assert '未能获取' in (await parse_quote(restarted, {'svr_id': 1}))['content']
        assert (await parse_quote(restarted, {'svr_id': 2}))['content'].endswith('消息 2')


async def test_failed_delivery_is_not_cached_and_cache_failure_does_not_change_status(tmp_path, monkeypatch):
    from agent_bridge.relay import ilink
    replies = iter([{'ret': -1, 'message_id': 1}, {'ret': 0}, {'ret': 0, 'message_id': 2}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=next(replies)))) as http:
        client = ILinkClient(tmp_path, CREDS, http)
        assert await client.send('peer', '失败') == ('failed', 'ilink_rejected ret=-1')
        assert await client.send('peer', '无编号') == ('sent', None)
        assert not (tmp_path / 'references.json').exists()
        def fail_save(*args):
            raise OSError('full')
        monkeypatch.setattr(ilink, 'write_json', fail_save)
        assert await client.send('peer', '发送成功') == ('sent', None)
        assert '失败' not in (await parse_quote(client, {'svr_id': 1}))['content']
        assert (await parse_quote(client, {'svr_id': 2}))['content'].endswith('发送成功')


async def test_voice_transcript_counts_as_text_but_media_and_quotes_do_not(service, tmp_path):
    from dataclasses import replace
    templates = replace(service.settings.added_prompts, media_unavailable='<file.type>/<file.reason>')
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(), settings=replace(service.settings, added_prompts=templates))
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
        assert transcript['has_text'] is True and transcript['content'] == '[🗣️语音转写] 检查图纸'
        for kind in [2, 4, 2]:
            media = await parse({'type': kind})
            assert media['has_text'] is False
            if media['attachments']:
                assert media['content'] == ''
        assert not media['attachments'] and media['content'] == '图片/下载或解密失败'
        unsupported = await parse({'type': 99})
        assert not unsupported['has_text'] and unsupported['content'] == 'iLink 附件/不支持此类型'
        quote = await parse({'type': 1, 'text_item': {'text': ''}, 'ref_msg': {'title': '引用内容'}})
        assert quote['has_text'] is False and '[引用背景] 引用内容' in quote['content']
        voice = await parse({'type': 3, 'voice_item': {}})
        assert voice['has_text'] is False
    finally:
        await client.close()


async def test_ilink_text_submits_pending_media_and_uses_latest_reply_context(service, tmp_path):
    service.sources['ilink:first:peer'] = Source('ilink:first:peer', 'iLink 微信', ilink_account='first')
    service.ilinks['first'] = type('Bot', (), {'send': AsyncMock(return_value=('sent', None))})()
    service.history = MessageHistory(tmp_path / 'journal.jsonl', 'test-account')
    service.enqueue(('a', 'ilink:first:peer', dict(kind='文本', content='',
        sender='peer', origin='ilink', context_token='older', has_text=False,
        attachments=[dict(kind='image', name='photo.png', path='photo.png')])))
    timer = service.private_timers['ilink:first:peer']
    assert service.pending.empty()
    service.enqueue(('b', 'ilink:first:peer', dict(kind='文本', content='检查图片',
        sender='peer', origin='ilink', context_token='new-context', has_text=True)))
    assert timer.cancelled() and service.pending.qsize() == 1
    assert not service.private_buffers and not service.private_timers
    await service.handle(await service.next_event())
    assert service.bot.calls == []
    service.ilinks['first'].send.assert_awaited_once_with('peer', '回答', 'new-context')
    assert service.adapter.calls[0][1].prompt == '检查图片'
    assert service.adapter.calls[0][1].input_attachments[0].name == 'photo.png'
    assert service.adapter.calls[0][1].transport_instructions == ""
    assert service.sessions.get('ilink:first:peer') == 'test-thread'
    assert 'new-context' not in (tmp_path / 'journal.jsonl').read_text(encoding='utf-8')
    service.adapter.archive_session = AsyncMock()
    service.enqueue(('reset', 'ilink:first:peer', dict(kind='文本', content='/new', sender='peer',
        origin='ilink', context_token='reset-context')))
    await service.reset_tasks['ilink:first:peer']
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    service.adapter.archive_session.assert_awaited_once_with('test-thread')
    assert service.adapter.created == ['ilink:first:peer', 'ilink:first:peer']
    assert service.sessions.get('ilink:first:peer') == 'test-thread'
    assert not service.adapter.calls[-1][1].input_attachments
    service.ilinks['first'].send.assert_awaited_with('peer', '回答', 'reset-context')
    assert 'reset-context' not in (tmp_path / 'journal.jsonl').read_text(encoding='utf-8')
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
    path = Path(result['attachments'][0]['path'])
    assert path.is_relative_to(tmp_path) and path.read_bytes() == b'file body'
    assert result['attachments'][0]['name'] == 'report.txt'
    assert result['has_text'] is False
    await client.close()


@pytest.mark.parametrize('extra', [0, 1, 16])
async def test_streamed_attachment_limit_excludes_padding(tmp_path, monkeypatch, extra):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7
    from agent_bridge.relay import ilink

    assert ilink.MAX_ATTACHMENT_MIB == 500
    monkeypatch.setattr(ilink, 'MAX_ATTACHMENT_MIB', 1)
    body = b'x' * (1024 * 1024 + extra)
    key = b'a' * 16
    pad = PKCS7(128).padder()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    data = enc.update(pad.update(body) + pad.finalize()) + enc.finalize()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for start in range(0, len(data), 65537):
                yield data[start:start + 65537]

    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Stream()))
    async with httpx.AsyncClient(transport=transport) as http:
        client = ILinkClient(tmp_path, CREDS, http)
        item = dict(type=4, file_item=dict(file_name='drawing.zip', aeskey=key.hex(),
                                           media=dict(encrypt_query_param='param')))
        result = await client.message_data(dict(from_user_id='peer', context_token='context',
                                                item_list=[item]), 'event')
    directory = tmp_path / 'media' / 'event'
    if extra:
        assert not result['attachments'] and '超过 1 MiB' in result['content']
        assert not list(directory.iterdir())
    else:
        path = Path(result['attachments'][0]['path'])
        assert path.read_bytes() == body and list(directory.iterdir()) == [path]


@pytest.mark.parametrize('failure', ['timeout', 'truncated'])
async def test_incomplete_download_discards_partial_file(tmp_path, failure):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'x' * (256 * 1024 + 1)
            if failure == 'timeout':
                raise httpx.ReadTimeout('timeout')

    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Stream()))
    async with httpx.AsyncClient(transport=transport) as http:
        client = ILinkClient(tmp_path, CREDS, http)
        item = dict(type=4, file_item=dict(file_name='drawing.zip', aeskey='ab' * 16,
                                           media=dict(encrypt_query_param='param')))
        result = await client.message_data(dict(from_user_id='peer', context_token='context',
                                                item_list=[item]), 'event')
    assert not result['attachments'] and not list((tmp_path / 'media' / 'event').iterdir())
    assert ('下载超时' if failure == 'timeout' else '解密失败') in result['content']


@pytest.mark.parametrize('url', ['http://ilinkai.weixin.qq.com', 'https://evil.test',
    'https://ilinkai.weixin.qq.com@evil.test', 'https://ilinkai.weixin.qq.com.evil.test'])
def test_credentials_only_go_to_ilink_host(url):
    with pytest.raises(ValueError): checked_base(url)


def test_accounts_always_use_bot_hash(tmp_path, monkeypatch):
    from agent_bridge.relay import ilink
    saved = {}
    monkeypatch.setattr(ilink, 'save_login', lambda root, value: saved.update({str(root): value}))
    first = ilink.store_account(tmp_path, CREDS)
    second = ilink.store_account(tmp_path, {**CREDS, 'ilink_bot_id': 'bot2', 'bot_token': 'token2'})
    assert first['account'] != second['account'] and len(saved) == 2
    assert ilink.store_account(tmp_path, CREDS)['account'] == first['account']
    key = hashlib.sha256(CREDS['ilink_bot_id'].encode()).hexdigest()[:16]
    assert first == {'account': key, 'peer': 'peer'}
    assert saved[str(tmp_path / 'accounts' / key)] == CREDS
    assert ilink.conversation_id(key, 'peer') == f'ilink:{key}:peer'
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
        def __init__(self, root, account, *, settings):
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
            await client.receive(events.append, {f'ilink:{client.account}:peer'})
        assert waits == [30, .2]
        assert client.post.call_args_list[1].args[1] == {'get_updates_buf': 'existing-cursor'}
        assert client.cursor == 'next-cursor' and not client.ready and not events
    finally:
        await client.close()


async def test_ilink_voice_and_quote_use_templates_without_expanding_incoming_text(service, tmp_path):
    from dataclasses import replace
    templates = replace(service.settings.added_prompts, ilink_voice='语音 <message.transcript>',
                        ilink_quote='引用 <message.quote>', ilink_quoted_request='<message.quote> | <message.text>')
    async with httpx.AsyncClient() as http:
        client = ILinkClient(tmp_path, CREDS, http, settings=replace(service.settings, added_prompts=templates))
        data = await client.message_data(dict(from_user_id='peer', context_token='context',
            item_list=[dict(type=3, voice_item=dict(text='检查 <role.private>'), ref_msg=dict(title='原文 <message.quote>'))]), 'test')
        assert data['content'] == '引用 原文 <message.quote> | 语音 检查 <role.private>'
        assert 'verified_quote' not in data
