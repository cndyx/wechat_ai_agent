import asyncio
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
import yaml
from PIL import Image

from agent_bridge.relay.aibot import BotSender, binding_candidate
from agent_bridge.relay.history import MessageHistory
from agent_bridge.relay.settings import BotSettings, load
from tests.helpers import Client, event


def test_bot_config_without_webhook(config, monkeypatch):
    path, data = config
    monkeypatch.setenv('WECOM_BOT_ID', 'test-id')
    monkeypatch.setenv('WECOM_BOT_SECRET', 'test-secret')
    data['aibot'] = {'chat_id': 'test-group'}
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    assert load(path).aibot.chat_id == 'test-group'
    monkeypatch.delenv('WECOM_BOT_SECRET')
    with pytest.raises(ValueError, match='credentials'):
        load(path)


@pytest.mark.parametrize('ack,status', [({'errcode': 0}, 'sent'), ({'errcode': 600}, 'failed'),
    ({'errcode': False}, 'unknown'), ({}, 'unknown'), (TimeoutError('secret'), 'unknown')])
async def test_bot_send_once_and_disconnect(ack, status):
    client = Client(ack=ack)
    sender = BotSender(BotSettings('test-group'), client)
    assert (await sender.send('hello'))[0] == 'failed'
    await sender.start()
    result = await sender.send('hello')
    assert result[0] == status and 'secret' not in str(result)
    assert client.calls == [('test-group', {'msgtype': 'markdown', 'markdown': {'content': 'hello'}})]
    client.events['disconnected']('secret')
    assert (await sender.send('next'))[0] == 'failed'
    assert len(client.calls) == 1
    sender.close()
    assert client.closed


async def test_auth_failure_closes_without_secret(caplog):
    client = Client(error=RuntimeError('secret'))
    sender = BotSender(BotSettings('test-group'), client)
    with pytest.raises(ConnectionError):
        await sender.start()
    assert client.closed and not client.calls and 'secret' not in caplog.text


def test_binding_only_explicit_code_in_group():
    body = {'chattype': 'group', 'chatid': 'test-group', 'msgtype': 'text',
            'text': {'content': '@bot bridge-test-123'}, 'from': {'userid': 'tester'}}
    assert binding_candidate({'body': body}, 'bridge-test-123') == {'chat_id': 'test-group', 'sender_id': 'tester'}
    for patch in ({'chattype': 'single'}, {'chatid': ''}, {'msgtype': 'image'},
                  {'text': {'content': 'bridge-test-123-extra'}}):
        assert binding_candidate({'body': dict(body, **patch)}, 'bridge-test-123') is None


async def test_service_sends_model_result_through_bot(service):
    bot = BotSender(BotSettings('test-group'), Client(ack={'errcode': 0}))
    await bot.start()
    service.bot = bot
    await service.handle(event(service))
    assert len(bot.client.calls) == 1
    assert '回答' in bot.client.calls[0][1]['markdown']['content']
    bot.close()


def test_official_sdk_contract(monkeypatch):
    monkeypatch.setenv('WECOM_BOT_ID', 'offline-id')
    monkeypatch.setenv('WECOM_BOT_SECRET', 'offline-secret')
    sender = BotSender(BotSettings('test-group'))
    assert callable(sender.client.send_message)
    assert sender.client._options.max_reconnect_attempts == 0
    assert sender.client._options.ws_url == ''


async def test_negative_sdk_ack_keeps_only_error_code():
    client = Client(ack=RuntimeError('Reply ack error: errcode=846607, errmsg=secret'))
    sender = BotSender(BotSettings('group'), client)
    await sender.start()
    assert await sender.send('test', 'employee') == ('failed', 'wecom_846607')
    assert len(client.calls) == 1
    sender.close()


async def test_reconnect_recovers_after_failed_attempt_without_resending(monkeypatch):
    import asyncio
    from agent_bridge.relay import aibot
    client = Client(ack={'errcode': 0})
    sender = BotSender(BotSettings('group'), client)
    await sender.start()
    delays = []
    async def delay(seconds):
        delays.append(seconds)
        client.error = RuntimeError('offline') if len(delays) == 1 else None
    monkeypatch.setattr(aibot.asyncio, 'sleep', delay)
    client.events['disconnected']('offline')
    task = sender.reconnect_task
    client.events['disconnected']('again')
    assert sender.reconnect_task is task
    await task
    assert delays == [30, 30] and sender.ready
    assert client.calls == []
    sender.close()
    client.events['disconnected']('shutdown')
    assert sender.reconnect_task is task


async def test_close_cancels_pending_reconnect():
    import asyncio
    sender = BotSender(BotSettings('group'), Client())
    await sender.start()
    sender.client.events['disconnected']('offline')
    task = sender.reconnect_task
    sender.close()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


def private_frame(msgid, kind, payload):
    return {'body': {'chattype': 'single', 'from': {'userid': 'employee'},
                     'msgid': msgid, 'msgtype': kind, kind: payload}}


IMAGE = {'url': 'https://media.example/image', 'aeskey': 'test-image-key'}
FILE = {'url': 'https://media.example/file', 'aeskey': 'test-file-key'}


@pytest.fixture
def media_client(service):
    png = BytesIO()
    Image.new('RGB', (3, 2)).save(png, 'PNG')

    async def download(url, aeskey):
        if url == IMAGE['url']:
            await asyncio.sleep(0)  # The following text must not overtake this download.
            return png.getvalue(), None
        return b'drawing', r'..\folder/图纸.pdf'

    client = Client(ack={'errcode': 0})
    client.download_file = AsyncMock(side_effect=download)
    service.bot = BotSender(service.settings.aibot, client)
    service.bot.ready = True
    return client


async def test_private_media_arrives_in_order_once_without_logging_download_details(service, media_client, caplog):
    caplog.set_level('DEBUG')
    root = service.settings.state_dir
    service.history = MessageHistory(root / 'messages.jsonl', service.settings.account)
    image = private_frame('1', 'image', IMAGE)
    service.ingest_wecom(image)
    service.ingest_wecom(image)
    service.ingest_wecom(private_frame('2', 'file', FILE))
    service.ingest_wecom(private_frame('3', 'text', {'content': '对比两份资料'}))
    await service.handle(await asyncio.wait_for(service.next_event(), 1))

    assert media_client.download_file.await_args_list == [
        call(IMAGE['url'], IMAGE['aeskey']), call(FILE['url'], FILE['aeskey'])]
    assert len(service.adapter.calls) == 1 and service.pending.empty()
    request = service.adapter.calls[0][1]
    photo, drawing = request.input_attachments
    assert (photo.kind, drawing.kind, drawing.name) == ('image', 'file', '图纸.pdf')
    assert all(Path(a.path).resolve().is_relative_to(root.resolve()) for a in (photo, drawing))
    with Image.open(photo.path) as saved:
        assert saved.size == (3, 2)
    assert Path(drawing.path).read_bytes() == b'drawing'
    assert request.prompt == f'[已接收文件：图纸.pdf | {drawing.path}]\n对比两份资料'
    assert [target for target, _ in media_client.calls] == ['employee']
    log = service.history.path.read_text(encoding='utf-8') + caplog.text
    for part in (IMAGE, FILE):
        assert part['url'] not in log and part['aeskey'] not in log


async def test_private_mixed_text_and_image_submit_together(service, media_client):
    parts = [{'msgtype': 'text', 'text': {'content': '检查这张图'}},
             {'msgtype': 'image', 'image': IMAGE}]
    service.ingest_wecom(private_frame('1', 'mixed', {'msg_item': parts}))
    await service.handle(await asyncio.wait_for(service.next_event(), 1))
    request = service.adapter.calls[0][1]
    assert request.prompt == '检查这张图'
    assert [a.kind for a in request.input_attachments] == ['image']
    media_client.download_file.assert_awaited_once_with(IMAGE['url'], IMAGE['aeskey'])
    assert not service.private_buffers and not service.private_timers


async def test_private_voice_transcript_submits_waiting_file(service, media_client):
    service.ingest_wecom(private_frame('1', 'file', FILE))
    service.ingest_wecom(private_frame('2', 'voice', {'content': '检查图纸'}))
    await service.handle(await asyncio.wait_for(service.next_event(), 1))
    request = service.adapter.calls[0][1]
    assert '检查图纸' in request.prompt
    assert [a.name for a in request.input_attachments] == ['图纸.pdf']
    assert [target for target, _ in media_client.calls] == ['employee']


async def test_group_image_is_not_downloaded_or_routed_to_private_chat(service, media_client):
    group = private_frame('1', 'image', IMAGE)
    group['body'].update(chattype='group', chatid=service.settings.aibot.chat_id)
    service.ingest_wecom(group)
    await asyncio.sleep(0)
    media_client.download_file.assert_not_awaited()
    assert 'wecom:employee' not in service.sources
    assert service.pending.empty() and not service.private_buffers and not media_client.calls


@pytest.mark.parametrize('command', ['/clear', '/new'])
async def test_reset_during_wecom_download_prevents_stale_attachment(service, media_client, command):
    started = asyncio.Event()

    async def downloading(url, key):
        started.set()
        await asyncio.Event().wait()

    media_client.download_file.side_effect = downloading
    service.bot.on_message(service.ingest_wecom)
    media_client.events['message.file'](private_frame('1', 'file', FILE))
    await asyncio.wait_for(started.wait(), 1)
    media_client.events['message.text'](private_frame('2', 'text', {'content': '上一次的指令'}))
    media_client.events['message.text'](private_frame('3', 'text', {'content': command}))
    if command == '/new':
        await service.reset_tasks['wecom:employee']
        await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    else:
        await service.handle(await asyncio.wait_for(service.next_event(), 1))
    await asyncio.sleep(0)
    assert not service.wecom_downloads and not service.private_buffers and not service.private_timers
    assert service.pending.empty()
    assert all('上一次的指令' not in req.prompt for _, req in service.adapter.calls)


async def test_slow_wecom_attachment_does_not_hold_other_users_text(service, media_client):
    release = asyncio.Event()

    async def downloading(url, key):
        await release.wait()
        return b'first', 'first.pdf'

    media_client.download_file.side_effect = downloading
    service.ingest_wecom(private_frame('1', 'file', FILE))
    service.ingest_wecom(private_frame('2', 'text', {'content': '看文件'}))
    other = private_frame('3', 'text', {'content': '新问题'})
    other['body']['from']['userid'] = 'other'
    service.ingest_wecom(other)
    await service.handle(await asyncio.wait_for(service.next_event(), 1))
    assert media_client.calls[0][0] == 'other'
    assert not service.adapter.calls[0][1].input_attachments
    release.set()
    await service.handle(await asyncio.wait_for(service.next_event(), 1))
    assert media_client.calls[1][0] == 'employee'
    assert [a.name for a in service.adapter.calls[1][1].input_attachments] == ['first.pdf']
