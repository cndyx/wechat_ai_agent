import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from agent_bridge.agents.codex import CodexAdapter
from agent_bridge.relay.progress import Progress, typing
from tests.helpers import event, group_event


async def test_typing_refreshes_every_five_seconds_until_cancelled(monkeypatch):
    from agent_bridge.relay import progress as module
    waiting, resume = asyncio.Queue(), asyncio.Queue()
    async def sleep(delay):
        await waiting.put(delay)
        await resume.get()
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    client = SimpleNamespace(typing_ticket=AsyncMock(return_value='ticket'), send_typing=AsyncMock())
    task = asyncio.create_task(typing(client, 'peer', 'context'))
    try:
        assert await asyncio.wait_for(waiting.get(), 1) == 5
        resume.put_nowait(None)
        assert await asyncio.wait_for(waiting.get(), 1) == 5
        client.typing_ticket.assert_awaited_once_with('peer', 'context')
        assert client.send_typing.await_args_list == [call('peer', 'ticket', 1)] * 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert client.send_typing.await_args_list[-1] == call('peer', 'ticket', 2)


@pytest.mark.parametrize('stage', ['ticket', 'start', 'refresh'])
async def test_typing_failure_is_logged_without_retry(monkeypatch, caplog, stage):
    from agent_bridge.relay import progress as module
    monkeypatch.setattr(module.asyncio, 'sleep', AsyncMock())
    starts = 0
    async def send(peer, ticket, status):
        nonlocal starts
        if status == 1:
            starts += 1
            if starts == (1 if stage == 'start' else 2):
                raise ConnectionError('offline')
    client = SimpleNamespace(typing_ticket=AsyncMock(return_value='ticket'),
        send_typing=AsyncMock(side_effect=send))
    if stage == 'ticket':
        client.typing_ticket.side_effect = ConnectionError('offline')
    await typing(client, 'peer', 'context')
    assert client.typing_ticket.await_count == 1
    assert starts == {'ticket': 0, 'start': 1, 'refresh': 2}[stage]
    if stage != 'ticket':
        assert client.send_typing.await_args_list[-1] == call('peer', 'ticket', 2)
    assert 'iLink typing unavailable' in caplog.text


async def test_missing_typing_ticket_skips_send():
    client = SimpleNamespace(typing_ticket=AsyncMock(return_value=''), send_typing=AsyncMock())
    await typing(client, 'peer')
    client.send_typing.assert_not_awaited()


async def test_typing_cancel_interrupts_pending_start_and_logs_cancel_failure(caplog):
    started = asyncio.Event()
    async def send(peer, ticket, status):
        if status == 2:
            raise ConnectionError('offline')
        started.set()
        await asyncio.Event().wait()
    client = SimpleNamespace(typing_ticket=AsyncMock(return_value='ticket'),
        send_typing=AsyncMock(side_effect=send))
    task = asyncio.create_task(typing(client, 'peer'))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert client.send_typing.await_args_list == [call('peer', 'ticket', 1), call('peer', 'ticket', 2)]
    assert 'iLink typing cancel failed' in caplog.text


async def test_typing_tasks_keep_accounts_and_peers_independent():
    clients, tasks, started = [], [], []
    for account, peer in [('first', 'peer'), ('second', 'peer'), ('first', 'other')]:
        ready = asyncio.Event()
        async def send(peer, ticket, status, ready=ready):
            if status == 1:
                ready.set()
        client = SimpleNamespace(account=account, typing_ticket=AsyncMock(return_value=account + ':' + peer),
            send_typing=AsyncMock(side_effect=send))
        clients.append((client, peer))
        started.append(ready.wait())
        tasks.append(asyncio.create_task(typing(client, peer, account + '-context')))
    try:
        await asyncio.wait_for(asyncio.gather(*started), 1)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert not tasks[1].done() and not tasks[2].done()
        for client, peer in clients[1:]:
            assert client.send_typing.await_args_list == [call(peer, client.account + ':' + peer, 1)]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for client, peer in clients:
        client.typing_ticket.assert_awaited_once_with(peer, client.account + '-context')
        assert client.send_typing.await_args_list[-1] == call(peer, client.account + ':' + peer, 2)


async def test_ilink_typing_continues_during_question_and_final_delivery(service, monkeypatch):
    from agent_bridge.relay import progress as module
    from agent_bridge.relay.settings import Source
    waiting, resume = asyncio.Queue(), asyncio.Queue()
    async def sleep(delay):
        await waiting.put(delay)
        await resume.get()
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    user = 'ilink:first:peer'
    source = service.sources[user] = Source(user, 'iLink', ilink_account='first')
    client = SimpleNamespace(typing_ticket=AsyncMock(return_value='ticket'), send_typing=AsyncMock(),
        send=AsyncMock(return_value=('sent', None)))
    service.ilinks['first'] = client
    incoming = ('event', user, dict(kind='文本', content='帮我确认。', sender='peer',
        origin='ilink', context_token='context'))
    original_run = service.adapter.run
    async def run(native, request, on_progress=None):
        answer = await service.request_input({'questions': [{'id': 'choice', 'question': '需要哪一种？'}]},
            'event', user, incoming[2], source)
        assert answer == {'answers': {'choice': {'answers': ['第二种']}}}
        return await original_run(native, request, on_progress=on_progress)
    service.adapter.run = run
    final_started, release_final = asyncio.Event(), asyncio.Event()
    original_send = service.send_model_reply
    async def send_final(*args, **kwargs):
        final_started.set()
        await release_final.wait()
        return await original_send(*args, **kwargs)
    service.send_model_reply = send_final
    task = asyncio.create_task(service.handle(incoming))
    try:
        assert await asyncio.wait_for(waiting.get(), 1) == 5
        assert user in service.input_waiters
        resume.put_nowait(None)
        assert await asyncio.wait_for(waiting.get(), 1) == 5
        assert client.send_typing.await_args_list == [call('peer', 'ticket', 1)] * 2
        assert await service.route_active(('answer', user, dict(kind='文本', content='第二种',
            sender='peer', origin='ilink', context_token='new-context')))
        await asyncio.wait_for(final_started.wait(), 1)
        resume.put_nowait(None)
        assert await asyncio.wait_for(waiting.get(), 1) == 5
        assert client.send_typing.await_args_list == [call('peer', 'ticket', 1)] * 3
        release_final.set()
        await asyncio.wait_for(task, 1)
        assert client.send_typing.await_args_list[-1] == call('peer', 'ticket', 2)
        assert client.send.await_args_list[-1] == call('peer', '回答', 'new-context')
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_progress_forwards_every_update_immediately_before_final():
    sent = []
    async def send(text): sent.append(text)
    progress = Progress(send)
    for text in ['进度 1/3', '进度 2/3', '进度 3/3']:
        await progress.update(text)
        assert sent[-1] == text
    await progress.close()
    await progress.update('关闭后忽略')
    assert sent == ['进度 1/3', '进度 2/3', '进度 3/3']


async def test_progress_send_failure_does_not_abort_turn():
    async def fail(text): raise ConnectionError()
    progress = Progress(fail)
    await progress.update('检查中')
    await asyncio.sleep(.01)
    await progress.close()


async def test_only_completed_commentary_is_progress():
    from openai_codex.generated.v2_all import (AgentMessageThreadItem, ItemCompletedNotification,
        MessagePhase, ThreadItem, Turn, TurnCompletedNotification, TurnStatus)
    from openai_codex.models import Notification
    events = []
    for i, phase in enumerate([MessagePhase.commentary, MessagePhase.partial_answer, MessagePhase.final_answer]):
        events.append(Notification(method='item/completed', payload=ItemCompletedNotification(
            completedAtMs=1, item=ThreadItem(root=AgentMessageThreadItem(id=str(i), text=phase.value,
                phase=phase, type='agentMessage')), threadId='thread', turnId='turn')))
    events.append(Notification(method='turn/completed', payload=TurnCompletedNotification(threadId='thread',
        turn=Turn(id='turn', items=[], status=TurnStatus.completed))))
    class Stream:
        id = 'turn'
        async def stream(self):
            for item in events: yield item
    sent = []
    async def capture(text): sent.append(text)
    result = await CodexAdapter._run_stream(Stream(), None, capture)
    assert sent == ['commentary']
    assert result.final_response == 'final_answer'


async def test_relay_explicit_has_progress_but_silent_review_does_not(service):
    callbacks = []
    original = service.adapter.run
    async def run(native, request, on_progress=None):
        callbacks.append(on_progress)
        if on_progress: await on_progress('短任务进度')
        return await original(native, request)
    service.adapter.run = run
    await service.handle(event(service))
    assert callbacks[-1] is not None
    assert len(service.bot.calls) == 2  # Even short turns forward completed commentary.
    await service.handle(group_event(service, '群内背景'))
    service.group_deadlines['test@chatroom'] = 0
    await service.handle(await service.next_event())
    assert callbacks[-1] is None


async def test_interface_directives_do_not_replace_pending_progress():
    sent = []
    async def send(text): sent.append(text)
    progress = Progress(send)
    await progress.update('正在处理，请稍候。')
    await progress.update('::browser-complete{title="Checked Excel"}')
    await asyncio.sleep(.025)
    await progress.close()
    assert sent == ['正在处理，请稍候。']


async def test_long_ilink_turn_without_commentary_sends_pending_notice_then_final(service, monkeypatch):
    from unittest.mock import AsyncMock
    from agent_bridge.relay.settings import Source
    from agent_bridge.relay import progress as module
    class FastNotice(Progress):
        def start_notice(self, delay=.01): super().start_notice(delay)
    monkeypatch.setattr(module, 'Progress', FastNotice)
    user = 'ilink:first:peer'
    service.sources[user] = Source(user, 'iLink', ilink_account='first')
    notice_sent = asyncio.Event()
    async def sent(peer, text, token):
        if text.startswith('进度：'): notice_sent.set()
        return 'sent', None
    bot = SimpleNamespace(send=AsyncMock(side_effect=sent))
    service.ilinks['first'] = bot
    original = service.adapter.run
    async def run(native, request, on_progress=None):
        await asyncio.wait_for(notice_sent.wait(), 1)
        return await original(native, request)
    service.adapter.run = run
    service.enqueue(('test', user, dict(kind='文本', content='检查。', sender='peer', origin='ilink', context_token='ctx')))
    await service.handle(await service.next_event())
    assert [call.args for call in bot.send.await_args_list] == [
        ('peer', '进度：正在处理，请稍候。', 'ctx'), ('peer', '回答', 'ctx')]


async def test_real_progress_prevents_generic_notice_and_short_turn_stays_quiet():
    sent = []
    async def send(text): sent.append(text)
    progress = Progress(send)
    progress.start_notice(.02)
    await progress.update('正在检查加载项')
    await asyncio.sleep(.03)
    await progress.close()
    assert sent == ['正在检查加载项']
    progress = Progress(send)
    progress.start_notice(.02)
    await progress.close()
    assert sent == ['正在检查加载项']
