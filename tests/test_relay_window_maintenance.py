import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

from agent_bridge.relay import window_maintenance as maintenance
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.settings import Source
from agent_bridge.relay.wechat_windows import PENDING
from tests.helpers import Adapter

SOURCES = [Source('wxid_a', '甲', reply_to='ilink:a'), Source('g@chatroom', '乙'), Source('wxid_b', '丙')]
TARGETS = {'wxid_a': '甲', 'g@chatroom': '乙'}


def setup(service, monkeypatch):
    monitor = service.health.windows
    adapter = Adapter()
    adapter.name_session = AsyncMock()
    adapter.close = AsyncMock()
    monitor.adapter = adapter
    scan, sdk = Mock(return_value=({}, True)), Mock()
    monkeypatch.setattr(maintenance, 'inspect_windows', scan)
    monkeypatch.setattr(maintenance, 'open_missing_windows', sdk)
    monkeypatch.setattr(maintenance, 'maintenance_targets', Mock(wraps=maintenance.maintenance_targets))
    return monitor, adapter, scan, sdk


async def test_only_inspect_the_image_source_and_skip_open_windows(service, monkeypatch):
    monitor, adapter, scan, sdk = setup(service, monkeypatch)
    db = object()
    monitor.image(db, SOURCES, 'wxid_b')
    monitor.image(db, SOURCES, 'ilink:a')
    assert monitor.task is None
    monitor.image(db, SOURCES, 'wxid_a')
    await monitor.task
    scan.assert_called_once_with(db, TARGETS, {'wxid_a'})
    sdk.assert_not_called()
    assert not adapter.created and not monitor.pending
    await monitor.close()


async def test_sdk_rechecks_after_error_and_does_not_wake_for_recovered_window(service, monkeypatch):
    monitor, adapter, scan, sdk = setup(service, monkeypatch)
    db = object()
    missing = {'wxid_a': '新备注'}
    sdk.side_effect = RuntimeError('interrupted')
    scan.side_effect = [(missing, True), ({}, True)]
    monitor.image(db, SOURCES, 'wxid_a')
    monitor.image(db, SOURCES, 'wxid_a')
    await monitor.task
    assert scan.call_args_list == [call(db, TARGETS, {'wxid_a'})] * 2
    sdk.assert_called_once_with(db, missing)
    assert not adapter.created and not monitor.pending
    await monitor.close()


async def test_only_remaining_images_use_private_thread_and_reuse_it(service, monkeypatch):
    monitor, adapter, scan, sdk = setup(service, monkeypatch)
    db = object()
    both = {'wxid_a': '新备注', 'g@chatroom': '乙'}
    group = {'g@chatroom': '乙'}
    scan.side_effect = [(both, True), (group, True)]
    for key in both:
        monitor.image(db, SOURCES, key)
    await monitor.task
    sdk.assert_called_once_with(db, both)
    maintenance.maintenance_targets.assert_called_once_with(service.settings.state_dir, group)
    assert not (service.settings.state_dir / PENDING).exists()
    native, request = adapter.calls[0]
    adapter.name_session.assert_awaited_once_with(native.native_session_id, maintenance.TITLE)
    assert 'dx-workspace-setup/SKILL.md' in request.prompt
    assert not any(s in request.prompt for s in ('新备注', '乙', 'wxid_a', 'g@chatroom'))
    assert not request.transport_instructions and not request.include_context
    await monitor.close()
    restarted = maintenance.WindowMaintenance(service.settings)
    restarted.adapter = adapter
    scan.side_effect = [(group, True), (group, True)]
    sdk.side_effect = RuntimeError()
    restarted.image(db, SOURCES, 'g@chatroom')
    await restarted.task
    assert len(adapter.calls) == 2 and len(adapter.created) == 1
    assert adapter.calls[-1][0].native_session_id == native.native_session_id
    assert not service.sessions.bindings and not service.bot.calls and not service.adapter.calls
    await restarted.close()


async def test_opencode_window_maintenance_uses_configured_model_and_shared_server(service, monkeypatch):
    prompts = replace(service.settings.added_prompts, window_role='微信窗口管理员', window_request='检查独立窗口')
    settings = replace(service.settings, backend='opencode', opencode_model='example/model', added_prompts=prompts)
    sessions = Sessions(settings.state_dir / 'wechat-window-session.json', settings.account)
    sessions.bind(maintenance.THREAD, 'ses_window')
    adapter, server = Adapter(), object()
    factory = Mock(return_value=adapter)
    monkeypatch.setattr(maintenance, 'make_adapter', factory)

    monitor = maintenance.WindowMaintenance(settings, server=server)
    assert factory.call_args.args[1] == '微信窗口管理员'
    assert factory.call_args.kwargs['server'] is server
    await monitor.repair(TARGETS)
    native, request = adapter.calls[0]
    assert (native.provider, native.model, native.native_session_id) == ('opencode', 'example/model', 'ses_window')
    assert request.prompt == '检查独立窗口'


async def test_images_during_repair_are_serialized_and_deduplicated(service, monkeypatch):
    monitor, adapter, scan, sdk = setup(service, monkeypatch)
    db = object()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def busy(*args):
        entered.set()
        await finish.wait()

    adapter.run = AsyncMock(side_effect=busy)
    one, two = {'wxid_a': '甲'}, {'g@chatroom': '乙'}
    scan.side_effect = [(one, True), (one, True), (two, True), ({}, True)]
    monitor.image(db, SOURCES, 'wxid_a')
    await asyncio.wait_for(entered.wait(), 1)
    first = monitor.task
    monitor.image(db, SOURCES, 'wxid_a')
    monitor.image(db, SOURCES, 'g@chatroom')
    assert monitor.task is first and sdk.call_count == 1
    finish.set()
    await first
    assert sdk.call_args_list == [call(db, one), call(db, two)]
    assert adapter.run.await_count == 1 and not monitor.pending
    await monitor.close()


async def test_no_main_window_reports_once_without_starting_wechat_or_polling(service, monkeypatch):
    monitor, adapter, scan, sdk = setup(service, monkeypatch)
    sleep = AsyncMock()
    monkeypatch.setattr(maintenance.asyncio, 'sleep', sleep)
    db = object()
    missing = {'wxid_a': '甲'}
    scan.return_value = missing, False
    monitor.image(db, SOURCES, 'wxid_a')
    await monitor.task
    sleep.assert_not_awaited()
    scan.assert_called_once_with(db, TARGETS, {'wxid_a'})
    sdk.assert_not_called()
    assert len(adapter.calls) == 1 and not monitor.pending
    await monitor.close()


async def test_detection_error_can_wake_once_and_shutdown_interrupts(service, monkeypatch):
    monitor, adapter, scan, sdk = setup(service, monkeypatch)
    scan.side_effect = RuntimeError('private data')
    started = asyncio.Event()

    async def busy(native, request):
        assert 'private data' not in request.prompt
        assert 'RuntimeError' not in request.prompt and '微信独立窗口维护' in request.prompt
        started.set()
        await asyncio.Event().wait()

    adapter.run = busy
    monitor.image(object(), SOURCES, 'g@chatroom')
    await asyncio.wait_for(started.wait(), 1)
    path = service.settings.state_dir / PENDING
    assert json.loads(path.read_text(encoding='utf8')) == ['g@chatroom']
    await monitor.close()
    assert not path.exists()
    sdk.assert_not_called()
    assert monitor.task.cancelled()
    adapter.close.assert_awaited_once()


async def test_health_loop_never_starts_window_scans(service, monkeypatch):
    monitor, _, scan, sdk = setup(service, monkeypatch)
    service.listener = SimpleNamespace(db=object())
    service.health.check = AsyncMock()
    monitor.check = AsyncMock()
    task = asyncio.create_task(service.health.run())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert monitor.task is None
    monitor.check.assert_not_awaited()
    scan.assert_not_called()
    sdk.assert_not_called()
    monitor.adapter.close.assert_awaited_once()
