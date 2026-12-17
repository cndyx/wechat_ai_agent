"""Typing belongs to the original task, through final file delivery and cleanup."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.models import ProviderRun
from agent_bridge.relay.settings import Source
from tests.helpers import message


def setup(service):
    user = 'ilink:second:peer'
    service.sources[user] = Source(user, '当前用户', ilink_account='second')
    started = asyncio.Event()
    states = []

    async def state(peer, ticket, status):
        states.append((peer, ticket, status))
        if status == 1:
            started.set()

    client = SimpleNamespace(typing_ticket=AsyncMock(return_value='ticket'),
        send_typing=AsyncMock(side_effect=state), send=AsyncMock(return_value=('sent', None)),
        send_file=AsyncMock(return_value=('sent', None)))
    service.ilinks['second'] = client
    return user, client, started, states


async def test_typing_survives_steer_and_stays_until_last_attachment(service):
    user, client, started, states = setup(service)
    finish_model, uploading, finish_upload = asyncio.Event(), asyncio.Event(), asyncio.Event()
    service.adapter.steer = AsyncMock(return_value=True)

    async def run(native, request, **kwargs):
        await finish_model.wait()
        return ProviderRun((), SimpleNamespace(final_response='完成\n[[FILE:result.png]]'), native.native_session_id)

    async def send_file(*args):
        uploading.set()
        await finish_upload.wait()
        return 'sent', None

    service.adapter.run, client.send_file.side_effect = run, send_file
    task = service.dispatch(message(user, '处理文件', 'original'))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await service.dispatch(message(user, '补充要求', 'steer'))
        assert states == [('peer', 'ticket', 1)] and not task.done()
        service.adapter.steer.assert_awaited_once_with('original', '补充要求', ())
        finish_model.set()
        await asyncio.wait_for(uploading.wait(), 1)
        assert states[-1][2] == 1 and not task.done()
        finish_upload.set()
        await asyncio.wait_for(task, 1)
        assert states == [('peer', 'ticket', 1), ('peer', 'ticket', 2)]
        client.typing_ticket.assert_awaited_once_with('peer', 'original')
        client.send_file.assert_awaited_once_with('peer', 'result.png', 'steer')
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('ending', ['error', 'cancel', 'new'])
async def test_typing_stops_when_original_task_fails_or_is_cancelled(service, ending):
    user, client, started, states = setup(service)
    fail = asyncio.Event()

    async def run(native, request, **kwargs):
        await fail.wait()
        raise RuntimeError('model failure')

    original_run = service.adapter.run
    service.adapter.run = run
    service.adapter.archive_session = AsyncMock()
    task = service.dispatch(message(user, '处理任务', 'original'))
    try:
        await asyncio.wait_for(started.wait(), 1)
        if ending == 'error':
            fail.set()
        elif ending == 'new':
            service.adapter.run = original_run
            service.enqueue(message(user, '/new', 'reset'))
            reset = service.reset_tasks[user]
        else:
            task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        if ending == 'new':
            await asyncio.wait_for(reset, 1)
            await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
            assert len(service.adapter.calls) == 1
        assert states == [('peer', 'ticket', 1), ('peer', 'ticket', 2)]
        assert not service.live_requests and not service.processing_lock.locked()
        assert client.typing_ticket.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
