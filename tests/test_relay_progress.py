import asyncio
from types import SimpleNamespace

from agent_bridge.agents.codex import CodexAdapter
from agent_bridge.relay.progress import Progress
from tests.helpers import event, group_event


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
