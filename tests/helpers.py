"""Shared relay test doubles, message builders and panel lifecycle."""
from contextlib import contextmanager
from dataclasses import replace
import os
from types import SimpleNamespace

from agent_bridge.models import NativeSession, ProviderRun
from agent_bridge.relay.aibot import BotSender
from agent_bridge.relay.service import accept
from agent_bridge.relay.settings import BotSettings, Source

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

CREDS = dict(bot_token='secret-token', ilink_bot_id='bot', ilink_user_id='peer')


class Adapter:
    def __init__(self, error=None):
        self.created, self.calls, self.error = [], [], error

    async def create_session(self, key, cwd):
        self.created.append(key)
        return NativeSession(key, key, "codex", "test-thread", cwd)

    async def run(self, native, request, on_progress=None):
        self.calls.append((native, request))
        if self.error:
            raise self.error
        return ProviderRun((), SimpleNamespace(final_response="回答"), native.native_session_id)


class Sender:
    def __init__(self, status="sent"):
        self.calls, self.status = [], status

    async def start(self): pass

    def on_message(self, callback): pass

    def close(self): pass

    async def send(self, text, route="test-group"):
        self.calls.append((route, text))
        return self.status, None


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


def raw(**changes):
    return dict(dict(username="wxid_test", sender_username="wxid_test", type="文本",
                     content="你好", shard="message_0", sort_seq=123, local_id=1), **changes)


def personal_event(service, **changes):
    return accept(raw(**changes), service.sources, service.self_id, service.settings.account)


def event(service, **changes):
    # Shared worker contracts use a replying transport. Database ingress is tested
    # with personal_event and must never trigger a model response on its own.
    value = personal_event(service, **changes)
    value[2].update(origin='wecom_private', reply_target='test-group')
    return value


def group_event(service, content, group="test@chatroom"):
    service.sources[group] = Source(group, group, prefix="/ai")
    return accept(raw(username=group, content=content), service.sources, service.self_id, service.settings.account)


def frame(**changes):
    body = dict(chattype='group', chatid='destination', msgtype='text', msgid='incoming-1',
                text={'content': '@机器人 请把结论压缩成一句话'},
                quote={'msgtype': 'text', 'text': {'content': '来源：测试来源\n任务：123456abcdef\n此前的回复'}},
                **{'from': {'userid': 'operator'}})
    body.update(changes)
    return {'body': body}


async def configure(service):
    service.settings = replace(service.settings, aibot=BotSettings('destination'))
    bot = BotSender(service.settings.aibot, Client(ack={'errcode': 0}))
    await bot.start()
    service.bot = bot
    bot.on_message(service.ingest_wecom)
    service.sessions.bind('wxid_test', 'original-thread')
    return bot


def message(user, text, ident='event'):
    return ident, user, dict(kind='文本', content=text, sender='peer', origin='ilink', context_token=ident)


@contextmanager
def panel_window(path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from agent_bridge.relay.panel import RelayPanel

    app = QApplication.instance() or QApplication([])
    with monkeypatch.context() as patch:
        patch.setattr(RelayPanel, 'refresh', lambda self: None)
        window = RelayPanel(path)
        try:
            yield window
        finally:
            window.future = window.status_future = None
            window.quitting = True
            window.dirty = False
            window.close()
            app.processEvents()
