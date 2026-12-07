import pytest
import yaml

from agent_bridge.relay.aibot import BotSender, binding_candidate
from agent_bridge.relay.settings import BotSettings, load
from tests.test_relay import config, service, event


class Client:
    def __init__(self, error=None, ack=None):
        self.events, self.calls = {}, []
        self.error, self.ack, self.closed = error, ack, False

    def on(self, name, handler):
        self.events[name] = handler

    async def connect(self):
        if self.error:
            self.events['error'](self.error)
        else:
            self.events['authenticated']()

    async def send_message(self, chat_id, body):
        self.calls.append((chat_id, body))
        if isinstance(self.ack, Exception):
            raise self.ack
        return self.ack

    def disconnect(self):
        self.closed = True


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
