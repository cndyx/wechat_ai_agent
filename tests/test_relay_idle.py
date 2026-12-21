import asyncio
from types import SimpleNamespace

import pytest

from agent_bridge.models import ProviderRun
from agent_bridge.relay.service import GROUP_IDLE_SECONDS
from tests.helpers import group_event


async def test_new_message_resets_three_minute_deadline(service):
    first = group_event(service, "first")
    first[2]['received_at'] = 100
    await service.handle(first)
    assert GROUP_IDLE_SECONDS == 180
    assert service.group_deadlines['test@chatroom'] == 280
    second = group_event(service, "second")
    second[2]['received_at'] = 200
    await service.handle(second)
    assert service.group_deadlines['test@chatroom'] == 380
    assert not service.adapter.calls


async def test_due_review_once_and_no_repeat_without_new_messages(service):
    await service.handle(group_event(service, "需要确认预算"))
    service.group_deadlines['test@chatroom'] = 0
    review = await service.next_event()
    assert review[2]['silent_review']
    await service.handle(review)
    assert len(service.adapter.calls) == len(service.bot.calls) == 1
    request = service.adapter.calls[0][1]
    assert '需要确认预算' in request.prompt
    assert request.prompt.count(service.settings.added('idle_request', 'test@chatroom')) == 1
    assert request.prompt.endswith('本次处理要求：\n' + service.settings.added('idle_request', 'test@chatroom'))
    assert '指定出口' not in request.prompt
    instructions = service.settings.prompt_for('test@chatroom')
    assert '指定出口' in instructions and '发回原群' in instructions
    assert '实际更新进度、记录或记忆后简短报告完成内容' in instructions
    assert request.transport_instructions == ''
    assert not service.group_context and not service.group_deadlines
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(service.next_event(), .02)


@pytest.mark.parametrize('reply', ['[[NO_REPLY]]', ' \n[[NO_REPLY]]\n', '', '   '])
async def test_silent_review_does_not_send_even_header(service, reply):
    async def respond(native, request):
        return ProviderRun((), SimpleNamespace(final_response=reply), native.native_session_id)
    service.adapter.run = respond
    await service.handle(group_event(service, "哈哈"))
    service.group_deadlines['test@chatroom'] = 0
    await service.handle(await service.next_event())
    assert service.bot.calls == []
    assert not service.group_context and not service.group_deadlines
    assert service.sessions.get('test@chatroom')


async def test_queued_message_wins_over_expired_deadline(service):
    await service.handle(group_event(service, "old"))
    service.group_deadlines['test@chatroom'] = 0
    service.enqueue(group_event(service, "new"))
    next_message = await service.next_event()
    assert next_message[2].get('context_only')
    await service.handle(next_message)
    assert service.group_deadlines['test@chatroom'] > asyncio.get_running_loop().time()


async def test_explicit_request_wakes_wait_and_cancels_review(service):
    await service.handle(group_event(service, "背景"))
    waiting = asyncio.create_task(service.next_event())
    await asyncio.sleep(0)
    service.enqueue(group_event(service, "/ai 回答"))
    await service.handle(await asyncio.wait_for(waiting, .5))
    request = service.adapter.calls[0][1]
    assert '明确请求' in request.transport_instructions and '背景' in request.prompt
    assert not service.group_deadlines and not service.group_context
    assert len(service.bot.calls) == 1


async def test_idle_wakeup_and_group_isolation(service):
    await service.handle(group_event(service, "first group"))
    await service.handle(group_event(service, "second group", 'other@chatroom'))
    service.group_deadlines['test@chatroom'] = asyncio.get_running_loop().time() + .01
    review = await asyncio.wait_for(service.next_event(), .5)
    await service.handle(review)
    assert 'first group' in service.adapter.calls[0][1].prompt
    assert 'second group' not in service.adapter.calls[0][1].prompt
    assert 'other@chatroom' in service.group_deadlines


async def test_review_failure_is_consumed_without_retry(service):
    service.adapter.error = RuntimeError('test failure')
    await service.handle(group_event(service, "待处理"))
    service.group_deadlines['test@chatroom'] = 0
    await service.handle(await service.next_event())
    assert not service.group_context and not service.group_deadlines
    assert not service.bot.calls
