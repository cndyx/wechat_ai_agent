import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_bridge.relay.management import command, private_help
from agent_bridge.relay.settings import Source


def setup(service):
    users = ['ilink:first:admin', 'ilink:first:other']
    service.sources['wxid_test'] = Source('wxid_test', '管理员', reply_to=users[0])
    service.accounts = SimpleNamespace(read=lambda: [dict(name='管理员', bridge_admin=True, wechat_id='wxid_test')])
    for user in users:
        service.sources[user] = Source(user, user, ilink_account='first')
        service.sessions.bind(user, 'old-' + user)
    service.sessions.bind('group@chatroom', 'keep-group')
    service.adapter.archive_session = AsyncMock()
    service.ilinks['first'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    return users


def request(user):
    return 'reset-all', user, dict(kind='文本', content='/newall', sender=user, origin='ilink', management_command=True)


async def test_only_admin_can_reset_all(service):
    admin, other = setup(service)
    await command(service, request(other))
    assert service.sessions.get(admin) and service.sessions.get(other)
    service.adapter.archive_session.assert_not_awaited()
    assert '仅管理员' in service.ilinks['first'].send.await_args.args[1]


async def test_reset_all_notifies_once_each_and_preserves_non_ilink(service):
    users = setup(service)
    service.self_nickname = 'DX助理'
    event = request(users[0])
    event[2]['context_token'] = 'admin-only'
    send = service.ilinks['first'].send
    await command(service, event)
    assert all(service.sessions.get(u) is None for u in users)
    assert service.sessions.get('group@chatroom') == 'keep-group'
    assert service.adapter.archive_session.await_count == 2
    admin, other, summary = send.await_args_list
    prefix = '🔔管理员已重置全部 iLink 对话。\n\n'
    assert admin.args == ('admin', prefix + private_help('ilink', bound=True, nickname='DX助理'), 'admin-only')
    assert other.args == ('other', prefix + private_help('ilink', nickname='DX助理'), None)
    assert summary.args[0] == 'admin' and '2/2' in summary.args[1]
    assert not service.reset_tasks
    assert not service.adapter.calls


async def test_reset_all_reports_unsent_guides_to_admin(service):
    admin, other = setup(service)
    send = service.ilinks['first'].send
    send.side_effect = [('unknown', 'timeout'), ('failed', 'rejected'), ('sent', None)]
    await command(service, request(admin))
    assert send.await_count == 3
    peer, summary, _ = send.await_args.args
    assert peer == 'admin' and '0/2' in summary
    assert '发送未确认：' + admin in summary
    assert '发送失败：' + other in summary


async def test_newall_interrupts_active_ilink_without_waiting_for_worker_lock(service):
    admin, other = setup(service)
    started = asyncio.Event()
    async def run(native, req, **kwargs):
        started.set()
        await asyncio.Event().wait()
    service.adapter.run = run
    task = service.dispatch(('running', other, dict(kind='文本', content='处理', sender=other, origin='ilink')))
    await started.wait()
    service.enqueue(request(admin))
    await asyncio.wait_for(service.newall_task, 2)
    assert task.cancelled()
    assert not service.sessions.get(admin) and not service.sessions.get(other)
    assert not service.processing_lock.locked()


async def test_reset_failure_does_not_broadcast_success(service):
    admin, other = setup(service)
    service.reset_conversation = AsyncMock(side_effect=[True, False])
    await command(service, request(admin))
    send = service.ilinks['first'].send
    assert send.await_count == 1
    assert '部分重置失败' in send.await_args.args[1]
