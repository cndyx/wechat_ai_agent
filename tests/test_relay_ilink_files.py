import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from agent_bridge.relay.ilink import ILinkClient
from agent_bridge.relay.text import output_files
from agent_bridge.relay.settings import Source
from tests.helpers import CREDS


@pytest.mark.parametrize('full_url', [False, True])
async def test_file_upload_and_send_round_trip(tmp_path, full_url):
    path = tmp_path / '图纸.stp'
    path.write_bytes(b'STEP file body' * 30)
    calls, key = [], None
    def respond(req):
        nonlocal key
        calls.append(req)
        if req.url.path.endswith('getuploadurl'):
            body = json.loads(req.content)
            assert body['media_type'] == 3 and body['to_user_id'] == 'peer'
            assert body['rawfilemd5'] == hashlib.md5(path.read_bytes()).hexdigest()
            key = bytes.fromhex(body['aeskey'])
            return httpx.Response(200, json={'upload_full_url': 'https://cdn.test/upload'} if full_url else {'upload_param': 'a+/='})
        if req.url.path.endswith('/upload'):
            assert 'Authorization' not in req.headers
            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            padded = dec.update(req.content) + dec.finalize()
            unpad = PKCS7(128).unpadder()
            assert unpad.update(padded) + unpad.finalize() == path.read_bytes()
            return httpx.Response(200, headers={'x-encrypted-param': 'download-ref'})
        body = json.loads(req.content)['msg']
        assert body['context_token'] == 'context' and body['to_user_id'] == 'peer'
        item = body['item_list'][0]
        assert item['type'] == 4 and item['file_item']['file_name'] == path.name
        assert item['file_item']['len'] == str(path.stat().st_size)
        assert base64.b64decode(item['file_item']['media']['aes_key']).decode() == key.hex()
        return httpx.Response(200, json={'ret': 0})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    assert await client.send_file('peer', path, 'context') == ('sent', None)
    assert len(calls) == 3
    await client.close()


async def test_upload_failure_never_sends_or_retries(tmp_path):
    path = tmp_path / 'test.pdf'; path.write_bytes(b'pdf')
    requests = []
    def respond(req):
        requests.append(req)
        return httpx.Response(200, json={'ret': -2})
    client = ILinkClient(tmp_path, CREDS, httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    assert await client.send_file('peer', path, 'token') == ('failed', 'upload_url:ilink_rejected ret=-2')
    assert len(requests) == 1
    await client.close()


def test_output_markers_only_and_deduplicated():
    text = ':codex-file-citation{path="Z:/a.pdf" purpose="output"} [[FILE:Z:/a.pdf]]'
    result, files = output_files(text)
    assert files == ['Z:/a.pdf'] and not result.strip()
    text = ':codex-file-citation{path="Z:/b.pdf" purpose="source"} [资料](Z:/b.pdf)'
    assert output_files(text) == (text, [])


async def test_file_delivery_is_same_account_and_logs_only(service, caplog):
    user = 'ilink:second:peer'
    source = Source(user, '用户', ilink_account='second')
    service.sources[user] = source
    client = SimpleNamespace(send=AsyncMock(return_value=('sent', None)),
                             send_file=AsyncMock(return_value=('failed', 'upload:HTTPStatusError')))
    service.ilinks['second'] = client
    data = dict(origin='ilink', context_token='ctx')
    import logging
    with caplog.at_level(logging.INFO):
        await service.send_reply('文件 [[FILE:Z:/test.pdf]]', '', 'event', user, data, source)
    client.send_file.assert_awaited_once_with('peer', 'Z:/test.pdf', 'ctx')
    assert client.send.await_count == 1 and not service.bot.calls
    assert 'iLink file delivery:' in caplog.text and 'status=failed' in caplog.text
    client.send_file.reset_mock()
    await service.send_reply('[[FILE:Z:/test.pdf]]', '', 'progress', user, data, source, progress=True)
    client.send_file.assert_not_awaited()


@pytest.mark.parametrize('body', ['', '这是模型正文。'])
async def test_attachment_marker_removed_and_file_sent_once(service, body):
    user = 'ilink:second:peer'
    source = Source(user, '用户', ilink_account='second')
    service.sources[user] = source
    client = SimpleNamespace(send=AsyncMock(return_value=('sent', None)),
                             send_file=AsyncMock(return_value=('sent', None)))
    service.ilinks['second'] = client
    text = body + '\n[[FILE:Z:/test.pdf]]\n[[FILE:Z:/test.pdf]]'
    status = await service.send_reply(text, '', 'event', user,
                                     dict(origin='ilink', context_token='ctx'), source)
    assert status == 'sent'
    client.send_file.assert_awaited_once_with('peer', 'Z:/test.pdf', 'ctx')
    if body:
        client.send.assert_awaited_once_with('peer', body + '\n\n', 'ctx')
    else:
        client.send.assert_not_awaited()


@pytest.mark.parametrize('first_fails', [False, True])
async def test_only_successful_images_are_deduplicated_per_reply(service, tmp_path, first_fails):
    a, b, copy = [tmp_path / name for name in ('a.png', 'b.png', 'copy.png')]
    a.write_bytes(b'first')
    b.write_bytes(b'other')
    copy.write_bytes(a.read_bytes())
    uploads, sends = [], []

    def respond(req):
        if req.url.path.endswith('getuploadurl'):
            uploads.append(json.loads(req.content)['rawfilemd5'])
            return httpx.Response(200, json={'upload_full_url': 'https://cdn.test/upload'})
        if req.url.path.endswith('/upload'):
            return httpx.Response(200, headers={'x-encrypted-param': 'download-ref'})
        sends.append(json.loads(req.content)['msg']['item_list'][0]['type'])
        return httpx.Response(200, json={'ret': -2 if first_fails and len(sends) == 1 else 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        user = 'ilink:first:peer'
        service.sources[user] = Source(user, '用户', ilink_account='first')
        service.ilinks['first'] = ILinkClient(tmp_path, CREDS, http, account='first')
        data = dict(origin='ilink', context_token='ctx')
        for event in ('one', 'two'):
            status = await service.send_reply(f'[[FILE:{a}]]\n[[FILE:{b}]]', '', event, user,
                                              data, generated=[str(copy)])
            assert status == ('failed' if first_fails and event == 'one' else 'sent')

    expected = [a, b] + ([copy] if first_fails else []) + [a, b]
    assert uploads == [hashlib.md5(p.read_bytes()).hexdigest() for p in expected]
    assert sends == [2] * len(expected)
