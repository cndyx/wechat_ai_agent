import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.relay.health import Outages
from agent_bridge.relay.settings import Source


def test_half_hour_continuous_once_and_recovery_rearms():
    state = Outages()
    assert state.observe({'bot': False}, 0) == []
    assert state.observe({'bot': False}, 1799) == []
    assert state.observe({'bot': False}, 1800) == ['bot']
    state.notified.add('bot')
    assert state.observe({'bot': False}, 3600) == []
    assert state.observe({'bot': True}, 3601) == []
    assert state.observe({'bot': False}, 4000) == []
    assert state.observe({'bot': False}, 5800) == ['bot']


def test_brief_recovery_resets_elapsed_and_removed_component_clears():
    state = Outages()
    state.observe({'bot': False}, 0)
    state.observe({'bot': True}, 1700)
    assert state.observe({'bot': False}, 1800) == []
    assert state.observe({}, 4000) == [] and not state.since


def setup_admin(service):
    service.accounts.read = lambda: [{'name': 'Admin', 'wechat_id': 'wxid_admin',
        'wecom_userid': 'admin', 'bridge_admin': True}]
    user = 'ilink:first:peer'
    service.sources = {'wxid_admin': Source('wxid_admin', 'Admin', reply_to=user),
                       user: Source(user, 'Admin iLink', ilink_account='first')}
    service.bot = SimpleNamespace(ready=True, send=AsyncMock(return_value=('sent', None)))
    service.ilinks = {'first': SimpleNamespace(ready=True, send=AsyncMock(return_value=('sent', None)))}
    return service.health


async def test_alert_to_admin_wecom_once(service, monkeypatch):
    health = setup_admin(service)
    popup = []
    monkeypatch.setattr('agent_bridge.relay.health.local_alert', popup.append)
    await health.check({'iLink': False}, 0)
    await health.check({'iLink': False}, 1799)
    service.bot.send.assert_not_awaited()
    await health.check({'iLink': False}, 1800)
    await health.check({'iLink': False}, 1900)
    assert service.bot.send.await_count == 1
    assert service.bot.send.call_args.args[1] == 'admin'
    service.ilinks['first'].send.assert_not_awaited()
    assert not popup


async def test_wecom_failure_uses_only_admin_context(service, monkeypatch):
    health = setup_admin(service)
    service.bot.send.return_value = ('failed', 'offline')
    other = 'ilink:first:other'
    service.sources[other] = Source(other, 'Other iLink', ilink_account='first')
    health.remember(('id', other, {'origin': 'ilink', 'context_token': 'other-secret'}))
    assert not health.contexts
    health.remember(('id', 'ilink:first:peer', {'origin': 'ilink', 'context_token': 'admin-secret'}))
    monkeypatch.setattr('agent_bridge.relay.health.local_alert', lambda _: pytest.fail('unexpected popup'))
    await health.notify('alert')
    service.ilinks['first'].send.assert_awaited_once_with('peer', 'alert', 'admin-secret')


async def test_all_remote_unavailable_uses_local_and_does_not_spam(service, monkeypatch):
    health = setup_admin(service)
    service.bot.ready = False
    popup = []
    monkeypatch.setattr('agent_bridge.relay.health.local_alert', popup.append)
    await health.check({'bot': False}, 0)
    await health.check({'bot': False}, 1801)
    await health.check({'bot': False}, 5000)
    assert len(popup) == 1
    service.ilinks['first'].send.assert_not_awaited()


async def test_ilink_rejection_uses_local(service, monkeypatch):
    health = setup_admin(service)
    service.bot.ready = False
    health.contexts['ilink:first:peer'] = 'expired'
    service.ilinks['first'].send.return_value = ('unknown', 'rejected')
    popup = []
    monkeypatch.setattr('agent_bridge.relay.health.local_alert', popup.append)
    await health.notify('alert')
    assert len(popup) == 1


async def test_monitor_cancel_stops(service):
    service.health.check = AsyncMock()
    task = asyncio.create_task(service.health.run())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and service.health.check.await_count == 1


def test_panel_reports_unexpected_exit_but_not_intentional_stop(config, monkeypatch):
    from agent_bridge.relay.panel_control import PanelControl
    from agent_bridge.relay import health
    control = PanelControl(config[0])
    state = control.settings().state_dir
    state.mkdir(parents=True, exist_ok=True)
    (state / 'service.expected').touch()
    monkeypatch.setattr(control, 'processes', lambda: [])
    monkeypatch.setattr(control, 'tail', lambda: '')
    now = [0]
    monkeypatch.setattr(health.time, 'monotonic', lambda: now[0])
    alerts = []
    monkeypatch.setattr(health, 'local_alert', alerts.append)
    assert control.snapshot()['state'] == '服务异常退出'
    now[0] = 1799
    control.snapshot()
    assert not alerts
    now[0] = 1800
    control.snapshot()
    assert len(alerts) == 1
    now[0] = 4000
    control.snapshot()
    assert len(alerts) == 1
    control.stop()
    assert control.snapshot()['state'] == '已停止'
    assert not control.service_outages.since


def test_detects_missing_configured_ilink_and_dead_listener(service, monkeypatch):
    setup_admin(service)
    service.ilinks.clear()
    service.listener = SimpleNamespace(_thread=SimpleNamespace(is_alive=lambda: False))
    monkeypatch.setattr('agent_bridge.relay.health.psutil.process_iter', lambda _: [])
    states = service.health.states()
    assert not states['iLink first']
    assert not states['个人微信监听线程']
    assert not states['个人微信客户端进程']
    assert states['企微机器人']
