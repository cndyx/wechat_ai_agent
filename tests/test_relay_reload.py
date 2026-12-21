import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from agent_bridge.relay.panel_control import PanelControl
from agent_bridge.relay.settings import check_source_update, load


def write_sources(path, raw, sources):
    value = {**raw, 'sources': [*raw['sources'], *sources]}
    path.write_text(yaml.safe_dump(value, allow_unicode=True), encoding='utf-8')
    return value


def test_running_panel_save_adds_source_without_stopping_or_archiving(config, monkeypatch):
    path, raw = config
    control = PanelControl(path)
    monkeypatch.setattr(control, 'processes', lambda: [object()])
    monkeypatch.setattr(control, 'stop', lambda: pytest.fail('must not stop'))
    monkeypatch.setattr(control, 'archive_sessions', lambda _: pytest.fail('must not archive'))
    control.save({**raw, 'sources': [*raw['sources'], dict(conversation='wxid_new', label='New')]})
    assert len(control.settings().sources) == 2


@pytest.mark.parametrize('change', ['remove', 'prompt', 'directory', 'session'])
def test_restart_only_changes_leave_running_config_unchanged(config, monkeypatch, change):
    path, raw = config
    control = PanelControl(path)
    monkeypatch.setattr(control, 'processes', lambda: [object()])
    settings = load(path)
    old = settings.sources[0]
    updated = {'remove': replace(settings, sources=()),
               'prompt': replace(settings, instructions='new'),
               'directory': replace(settings, state_dir=path.parent / 'other'),
               'session': replace(settings, sources=(replace(old, session_id='other'),))}[change]
    with pytest.raises(ValueError, match='重启'):
        check_source_update(settings, updated)
    assert control.read() == raw


async def test_reload_adds_personal_source_while_model_is_busy(service, config):
    path, raw = config
    service.listener = SimpleNamespace(add_listener=Mock())
    service.sources = {s.conversation: s for s in service.settings.sources}
    service.active_task = asyncio.create_task(asyncio.Event().wait())
    service.sessions.bind('wxid_test', 'keep-session')
    write_sources(path, raw, [dict(conversation='wxid_new', label='New')])
    try:
        await service.reload_sources(None)
        service.listener.add_listener.assert_called_once_with('wxid_new', service.ingest)
        assert not service.active_task.done()
        assert service.sessions.get('wxid_test') == 'keep-session'
        await service.reload_sources(None)
        assert service.listener.add_listener.call_count == 1
    finally:
        service.active_task.cancel()
        await asyncio.gather(service.active_task, return_exceptions=True)


async def test_ilink_adds_peer_and_account_without_reconnecting_existing(service, config, monkeypatch):
    from agent_bridge.relay import ilink
    path, raw = config
    clients = []
    class Client:
        def __init__(self, root, account, *, settings):
            self.credentials = {'ilink_bot_id': account}
            self.account = account
            clients.append(self)
        async def receive(self, callback, allowed):
            self.allowed = allowed
            await asyncio.Event().wait()
        async def close(self): pass
    monkeypatch.setattr(ilink, 'ILinkClient', Client)
    one = dict(conversation='ilink:first:peer', label='First', ilink_account='first')
    raw = write_sources(path, raw, [one])
    service.settings = load(path)
    service.sources = {s.conversation: s for s in service.settings.sources}
    await service.start_ilinks()
    await asyncio.sleep(0)
    original = service.ilinks['first']
    task = service.ilink_tasks[0]
    write_sources(path, raw, [dict(conversation='ilink:first:new', label='Peer', ilink_account='first'),
        dict(conversation='ilink:second:peer', label='Second', ilink_account='second')])
    try:
        await service.reload_sources(None)
        await asyncio.sleep(0)
        assert len(clients) == 2 and service.ilinks['first'] is original
        assert original.allowed == {'ilink:first:peer', 'ilink:first:new'}
        assert not task.done()
        assert service.ilinks['second'].allowed == {'ilink:second:peer'}
    finally:
        for task in service.ilink_tasks: task.cancel()
        await asyncio.gather(*service.ilink_tasks, return_exceptions=True)


@pytest.mark.parametrize('during_startup', [True, False])
async def test_watcher_applies_saved_source(service, config, during_startup):
    path, raw = config
    service.sources = {s.conversation: s for s in service.settings.sources}
    attached = asyncio.Event()
    loop = asyncio.get_running_loop()
    service.listener = SimpleNamespace(add_listener=lambda *a: loop.call_soon_threadsafe(attached.set))
    added = [dict(conversation='wxid_new', label='New')]
    if during_startup:
        write_sources(path, raw, added)
    task = asyncio.create_task(service.watch_sources(None))
    await asyncio.sleep(0)
    try:
        if not during_startup:
            write_sources(path, raw, added)
        await asyncio.wait_for(attached.wait(), 3)
        assert 'wxid_new' in service.sources
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
