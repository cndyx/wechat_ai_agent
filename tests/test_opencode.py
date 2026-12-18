"""OpenCode v2 contract tests. No local account, server or model required."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from agent_bridge.agents.opencode import OpenCodeAdapter
from agent_bridge.models import AgentRequest, Attachment
from agent_bridge.relay.backend import make_adapter, reset_backend
from agent_bridge.relay.service import Service
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.settings import load
from tests.helpers import Sender


def event(kind, session='ses_1', **data):
    return {'type': kind, 'data': dict(sessionID=session, **data)}


class FakeServer:
    def __init__(self):
        self.calls = []
        self.events = []
        self.model = None
        self.client = httpx.AsyncClient(base_url='http://test', transport=httpx.MockTransport(self.request))

    async def connect(self):
        return self.client

    def request(self, req):
        path = req.url.path
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, path, body))
        if path == '/api/event':
            return httpx.Response(200, text=''.join('data: ' + json.dumps(e) + '\n\n' for e in self.events))
        if path == '/api/session':
            self.model = body.get('model')
            return httpx.Response(200, json={'data': {'id': 'ses_1'}})
        if req.method == 'GET' and path == '/api/session/ses_1':
            return httpx.Response(200, json={'data': {'id': 'ses_1', 'model': self.model or {}, 'time': {}}})
        if path.endswith('/prompt'):
            return httpx.Response(200, json={'data': {'id': 'msg_1'}})
        if path.endswith('/interrupt'):
            return httpx.Response(200, json={'interrupted': True})
        return httpx.Response(204)


@pytest.fixture
async def server():
    fake = FakeServer()
    async with fake.client:
        yield fake


def test_backend_settings(config):
    path, raw = config
    assert load(path).backend == 'codex'
    raw.update(backend='opencode', opencode_model='provider/name#high', model='codex-model')
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path)
    assert settings.active_model == 'provider/name#high'
    assert replace(settings, backend='codex').active_model == 'codex-model'
    assert isinstance(make_adapter(settings), OpenCodeAdapter)
    for change in (dict(backend='unknown'), dict(opencode_model='missing-provider')):
        path.write_text(yaml.safe_dump({**raw, **change}), encoding='utf-8')
        with pytest.raises(ValueError):
            load(path)


async def test_session_turn_uses_role_model_images_and_only_current_session(tmp_path, server):
    adapter = OpenCodeAdapter(tmp_path, 'test/model#high', 'role', server=server, title='示例对话')
    native = await adapter.create_session('user', str(tmp_path))
    await adapter.name_session(native.native_session_id, 'test title')
    assert server.calls[0][2] == {'location': {'directory': str(tmp_path)}, 'title': '示例对话',
                                  'model': {'providerID': 'test', 'id': 'model', 'variant': 'high'}}
    image = tmp_path / '带 空格.png'
    request = AgentRequest('question', None, 'job', transport_instructions='\nsuffix',
                           input_attachments=(Attachment('image', path=str(image)), Attachment('file', path='x.pdf')))
    server.events = [
        event('session.execution.succeeded', 'ses_other'),
        event('session.text.ended', 'ses_other', text='other user'),
        event('session.reasoning.ended', text='private reasoning'),
        event('session.tool.called'), event('session.text.ended', text='progress'),
        event('session.step.streamed'), event('session.text.ended', text='superseded'),
        event('session.inbox.delivered', inboxID='msg_2'),
        event('session.text.ended', text='final'), event('session.execution.succeeded'),
    ]
    progress = AsyncMock()
    result = await adapter.run(native, request, on_progress=progress)
    progress.assert_awaited_once_with('progress')
    assert result.final_result.final_response == 'final'
    assert ('PUT', '/api/experimental/session/ses_1/instructions/entries/bridge', {'value': 'role'}) in server.calls
    assert server.calls[-1] == ('POST', '/api/session/ses_1/prompt', {
        'text': 'question\nsuffix', 'files': [{'uri': image.as_uri(), 'name': image.name}]})
    await adapter.archive_session('ses_1')
    assert server.calls[-1] == ('PATCH', '/api/session/ses_1', {'archived': True})
    await adapter.close()
    assert not server.client.is_closed


async def test_open_question_and_tool_permission_are_distinct(tmp_path, server):
    adapter = OpenCodeAdapter(tmp_path, server=server)
    native = await adapter.create_session('user', str(tmp_path))
    fields = [dict(type='string', key='q0', title='type', description='选择格式',
                   options=[dict(label='文档', value='PDF')]),
              dict(type='multiselect', key='q1', title='范围',
                   options=[dict(label='甲', value='a'), dict(label='乙', value='b')])]
    server.events = [event('permission.asked', id='perm_1'),
                     event('form.created', form=dict(sessionID='ses_1', id='frm_1', fields=fields)),
                     event('session.text.ended', text='OK'), event('session.execution.succeeded')]
    ask = AsyncMock(return_value={'answers': {'q0': {'answers': ['文档']}, 'q1': {'answers': ['2，1']}}})
    await adapter.run(native, AgentRequest('x', None, 'job'), on_user_input=ask)
    assert ask.await_args.args[0]['questions'][0]['question'] == '选择格式'
    assert server.calls[-2][2] == {'decision': 'reject'}
    assert server.calls[-1] == ('POST', '/api/session/ses_1/form/frm_1/reply',
                                 {'answer': {'q0': 'PDF', 'q1': ['b', 'a']}})


async def test_steer_and_cancel_only_the_running_turn(tmp_path, server):
    adapter = OpenCodeAdapter(tmp_path, server=server)
    native = await adapter.create_session('user', str(tmp_path))
    waiting = asyncio.Event()

    async def answer(_):
        waiting.set()
        await asyncio.Future()

    server.events = [event('form.created', form=dict(sessionID='ses_1', id='frm_2', title='input',
                                                      fields=[dict(key='q', type='string')]))]
    job = asyncio.create_task(adapter.run(native, AgentRequest('x', None, 'job'), on_user_input=answer))
    await asyncio.wait_for(waiting.wait(), 2)
    assert await adapter.steer('job', 'follow up')
    assert server.calls[-1][2]['delivery'] == 'steer'
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert server.calls[-1] == ('POST', '/api/session/ses_1/interrupt', None)
    assert not await adapter.steer('job', 'late')


async def test_provider_failure_and_disconnection_do_not_return_partial_answer(server, tmp_path):
    adapter = OpenCodeAdapter(tmp_path, server=server)
    native = await adapter.create_session('user', str(tmp_path))
    request = AgentRequest('question', None, 'job')
    server.events = [event('session.text.ended', text='partial')]
    with pytest.raises(ConnectionError):
        await adapter.run(native, request)
    server.events.append(event('session.execution.failed', error={'type': 'ModelError', 'message': 'private'}))
    with pytest.raises(RuntimeError, match='ModelError') as failure:
        await adapter.run(native, request)
    assert 'private' not in str(failure.value)


async def test_manual_backend_switch_clears_all_conversations_only(config, monkeypatch):
    path, raw = config
    raw['sources'][0]['session_id'] = 'pin'
    raw['backend'] = 'opencode'
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path)
    sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
    sessions.bind('wxid_test', 'thread')
    window = Sessions(settings.state_dir / 'wechat-window-session.json', settings.account)
    window.bind('wechat-windows', 'maintenance')
    daily = settings.state_dir / 'briefings/state.json'
    daily.parent.mkdir()
    daily.write_text(json.dumps({'session_id': 'daily', 'cutoff': 'keep'}))
    old = SimpleNamespace(archive_session=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr('agent_bridge.relay.backend.make_adapter', lambda cfg: old)
    updated = await reset_backend(settings, sessions)
    assert {c.args[0] for c in old.archive_session.await_args_list} == {'thread', 'daily', 'maintenance', 'pin'}
    assert not updated.sources[0].session_id and not load(path).sources[0].session_id
    assert not Sessions(window.path, settings.account).bindings
    assert json.loads(daily.read_text()) == {'cutoff': 'keep'}
    assert not sessions.bindings
    sessions.bind('wxid_test', 'ses_new')
    restart = Sessions(sessions.path, settings.account)
    await reset_backend(updated, restart)
    assert restart.get('wxid_test') == 'ses_new'
    assert old.close.await_count == 1


async def test_service_uses_one_shared_server_and_distinct_instructions(config):
    settings = replace(load(config[0]), backend='opencode')
    sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
    app = Service(settings, sessions, sender=Sender())
    app.sources = {s.conversation: s for s in settings.sources}
    user = app.adapter_for('wxid_test')
    assert isinstance(user, OpenCodeAdapter)
    assert user.title == app.sources['wxid_test'].label
    assert user.server is app.adapter.server is app.health.windows.adapter.server
    assert user.instructions != app.health.windows.adapter.instructions
    assert settings.added_prompts.protocol in user.instructions
    await app.adapter.close()
