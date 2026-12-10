import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_bridge.relay.management import command
from agent_bridge.relay.settings import Source


def setup(service):
    users = ['ilink:admin', 'ilink:other']
    service.sources['wxid_test'] = Source('wxid_test', '管理员', reply_to=users[0])
    service.accounts = SimpleNamespace(read=lambda: [dict(name='管理员', bridge_admin=True, wechat_id='wxid_test')])
    for user in users:
        service.sources[user] = Source(user, user)
        service.sessions.bind(user, 'old-' + user)
        service.cc_context[user] = ['old background']
    service.sessions.bind('group@chatroom', 'keep-group')
    service.adapter.archive_session = AsyncMock()
    service.send_reply = AsyncMock(return_value='sent')
    return users


def request(user):
    return 'reset-all', user, dict(kind='文本', content='/newall', sender=user, origin='ilink', management_command=True)


async def test_only_admin_can_reset_all(service):
    admin, other = setup(service)
    await command(service, request(other))
    assert service.sessions.get(admin) and service.sessions.get(other)
    service.adapter.archive_session.assert_not_awaited()
    assert '仅管理员' in service.send_reply.call_args.args[0]


async def test_reset_all_notifies_once_each_and_preserves_non_ilink(service):
    users = setup(service)
    await command(service, request(users[0]))
    assert all(service.sessions.get(u) is None for u in users)
    assert service.sessions.get('group@chatroom') == 'keep-group'
    assert service.adapter.archive_session.await_count == 2
    notices = [c for c in service.send_reply.call_args_list if c.args[0] == '管理员已经重置所有对话。']
    assert [c.args[3] for c in notices] == users
    assert not service.cc_context and not service.reset_tasks
    assert not service.adapter.calls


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
    assert service.send_reply.await_count == 1
    assert '部分重置失败' in service.send_reply.call_args.args[0]
