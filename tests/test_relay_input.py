import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_bridge.agents.codex_input import install_input_handler
from agent_bridge.relay.settings import Source
from tests.helpers import message


async def reply(service, user, text, ident):
    service.enqueue(message(user, text, ident))
    await service.dispatch(await service.next_event())


async def test_question_releases_worker_and_answer_resumes_original_task(service):
    first, second = 'ilink:a', 'ilink:b'
    for user in (first, second): service.sources[user] = Source(user, user)
    service.send_reply = AsyncMock(return_value='sent')
    got_question, second_done = asyncio.Event(), asyncio.Event()
    answers = []
    data = message(first, 'task')[2]
    async def handle(event):
        if event[1] == first:
            got_question.set()
            answers.append(await service.request_input({'questions': [dict(id='choice', question='选择格式',
                options=[dict(label='PDF', description='文档'), dict(label='STP', description='模型')])]},
                event[0], first, data, service.sources[first]))
        else: second_done.set()
    service.handle = handle
    task = service.dispatch(message(first, 'task'))
    await got_question.wait()
    await asyncio.sleep(0)
    other = service.dispatch(message(second, 'other'))
    await asyncio.wait_for(second_done.wait(), 1)
    assert not task.done()
    await reply(service, first, '2', 'answer')
    assert service.pending.empty() and not service.private_buffers
    await asyncio.wait_for(task, 1)
    await other
    assert answers == [{'answers': {'choice': {'answers': ['STP']}}}]
    assert data['context_token'] == 'answer'
    assert not service.processing_lock.locked() and not service.input_waiters


async def test_same_user_work_stays_ordered_while_waiting(service):
    user = 'ilink:a'; service.sources[user] = Source(user, user)
    service.send_reply = AsyncMock(return_value='sent')
    requested, order = asyncio.Event(), []
    async def handle(event):
        order.append(event[0])
        if event[0] == 'first':
            requested.set()
            await service.request_input({'questions': [dict(id='q', question='补充内容')]},
                'first', user, event[2], service.sources[user])
            order.append('answered')
    service.handle = handle
    first = service.dispatch(message(user, 'task', 'first'))
    await requested.wait(); await asyncio.sleep(0)
    command = message(user, '/status', 'second')
    command[2]['management_command'] = True
    second = service.dispatch(command)
    await asyncio.sleep(0)
    assert order == ['first']
    await reply(service, user, '自由文本答案', 'answer')
    await asyncio.wait_for(asyncio.gather(first, second), 1)
    assert order == ['first', 'answered', 'second']


async def test_new_cancels_waiting_question_and_cleans_gate(service):
    user = 'ilink:a'; service.sources[user] = Source(user, user)
    service.send_reply = AsyncMock(return_value='sent')
    original_handle = service.handle
    service.reset_conversation = AsyncMock(return_value=True)
    asked = asyncio.Event()
    async def handle(event):
        asked.set()
        await service.request_input({'questions': [dict(id='q', question='问题')]},
            'task', user, event[2], service.sources[user])
    service.handle = handle
    task = service.dispatch(message(user, 'task'))
    await asked.wait(); await asyncio.sleep(0)
    service.handle = original_handle
    service.enqueue(message(user, '/new', 'reset'))
    reset = service.reset_tasks[user]
    await asyncio.gather(task, return_exceptions=True)
    await reset
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    assert len(service.adapter.calls) == 1
    assert not service.input_waiters and not service.processing_lock.locked()
    service.reset_conversation.assert_awaited_once()


async def test_sdk_question_does_not_block_reader_and_preserves_request_id():
    result_ready = asyncio.Event()
    async def answer(params):
        assert params['threadId'] == 'thread'
        await result_ready.wait()
        return {'answers': {'q': {'answers': ['A']}}}
    messages = iter([
        {'id': 17, 'method': 'item/tool/requestUserInput', 'params': {'threadId': 'thread'}},
        {'id': 'normal-response', 'result': {}},
    ])
    written = []
    sync = SimpleNamespace(_read_message=lambda: next(messages), _write_message=written.append)
    client = SimpleNamespace(_client=SimpleNamespace(_sync=sync))
    pending = set()
    install_input_handler(client, answer, pending)
    assert await asyncio.to_thread(sync._read_message) == {'id': 'normal-response', 'result': {}}
    await asyncio.sleep(0)
    assert not written
    result_ready.set()
    await asyncio.gather(*list(pending))
    assert written == [{'id': 17, 'result': {'answers': {'q': {'answers': ['A']}}}}]


async def test_cancelling_waiter_does_not_unlock_another_running_chat(service):
    for user in ('ilink:a', 'ilink:b'): service.sources[user] = Source(user, user)
    service.send_reply = AsyncMock(return_value='sent')
    original_handle = service.handle
    service.reset_conversation = AsyncMock(return_value=True)
    asked, other_started, release_other = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def handle(event):
        if event[1] == 'ilink:a':
            asked.set()
            await service.request_input({'questions': [dict(id='q', question='问题')]},
                event[0], event[1], event[2], service.sources[event[1]])
        else:
            other_started.set()
            await release_other.wait()
    service.handle = handle
    first = service.dispatch(message('ilink:a', 'task'))
    await asked.wait(); await asyncio.sleep(0)
    second = service.dispatch(message('ilink:b', 'task'))
    await other_started.wait()
    service.handle = original_handle
    service.enqueue(message('ilink:a', '/new', 'reset'))
    reset = service.reset_tasks['ilink:a']
    await asyncio.gather(first, return_exceptions=True)
    await reset
    assert service.processing_lock.locked() and service.lock_owner is second
    assert not service.adapter.calls
    release_other.set(); await second
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    assert len(service.adapter.calls) == 1
    assert not service.processing_lock.locked()


async def test_multiple_questions_receive_independent_text_answers(service):
    user = 'ilink:a'; service.sources[user] = Source(user, user)
    prompts = asyncio.Queue()
    async def send(text, *args, **kwargs):
        prompts.put_nowait(text)
        return 'sent'
    service.send_reply = send
    task = asyncio.create_task(service.request_input({'questions': [
        dict(id='first', question='名称'), dict(id='second', question='数量')]},
        'event', user, message(user, 'task')[2], service.sources[user]))
    assert '名称' in await prompts.get()
    await reply(service, user, '零件A', 'one')
    assert '数量' in await prompts.get()
    await reply(service, user, '5', 'two')
    assert await task == {'answers': {'first': {'answers': ['零件A']}, 'second': {'answers': ['5']}}}
