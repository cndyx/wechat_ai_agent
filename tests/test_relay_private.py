import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.relay import service as module
from agent_bridge.relay.settings import Source
from tests.test_relay import config, service, event


async def test_private_waits_five_seconds_and_resets_deadline(service):
    service.enqueue(event(service, content='第一条'))
    first = service.private_timers['wxid_test']
    assert module.PRIVATE_MERGE_SECONDS == 5
    assert 4.9 < first.when() - asyncio.get_running_loop().time() <= 5
    service.enqueue(event(service, content='第二条', local_id=2))
    assert first.cancelled()
    assert service.private_timers['wxid_test'].when() >= first.when()
    assert service.pending.empty() and not service.adapter.calls
    service.clear_private('wxid_test')


async def test_timeout_wakes_worker_and_calls_model_once(service, monkeypatch):
    monkeypatch.setattr(module, 'PRIVATE_MERGE_SECONDS', .03)
    waiting = asyncio.create_task(service.next_event())
    service.enqueue(event(service, content='第一条'))
    service.enqueue(event(service, content='第二条', local_id=2))
    batch = await asyncio.wait_for(waiting, .5)
    await service.handle(batch)
    assert len(service.adapter.calls) == 1
    assert service.adapter.calls[0][1].prompt == '第一条\n\n第二条'
    assert service.adapter.calls[0][1].transport_instructions == ""
    assert not service.private_buffers and not service.private_timers
    assert len(service.sender.calls) == 1


async def test_chinese_full_stop_flushes_existing_messages_immediately(service):
    service.enqueue(event(service, content='先补充背景'))
    timer = service.private_timers['wxid_test']
    service.enqueue(event(service, content='现在回答。 \n', local_id=2))
    assert timer.cancelled() and service.pending.qsize() == 1
    assert not service.private_buffers
    await service.handle(await service.next_event())
    assert '先补充背景\n\n现在回答。' in service.adapter.calls[0][1].prompt
    service.enqueue(event(service, content='下一批', local_id=3))
    assert service.pending.empty() and len(service.private_buffers['wxid_test']) == 1
    service.clear_private('wxid_test')


@pytest.mark.parametrize('text', ['还没说完。继续补充', 'English.', '问题？'])
async def test_only_trailing_chinese_full_stop_flushes(service, text):
    service.enqueue(event(service, content=text))
    assert service.pending.empty()
    service.clear_private('wxid_test')


async def test_private_contacts_have_independent_buffers(service):
    service.sources['wxid_other'] = Source('wxid_other', '其他', 'TEST_WEBHOOK')
    service.enqueue(event(service, content='第一个人的背景'))
    service.enqueue(event(service, username='wxid_other', content='第二个人。', local_id=2))
    batch = await service.next_event()
    assert batch[1] == 'wxid_other'
    assert 'wxid_test' in service.private_buffers
    service.clear_private('wxid_test')


async def test_media_is_prepared_and_combined_in_receive_order(service):
    attachment = SimpleNamespace(kind='image', name='图片', path='local.png')
    service.media = SimpleNamespace(prepare=lambda *args: ('图片正文', (attachment,)))
    service.enqueue(event(service, type='图片', content='image', local_id=1))
    service.enqueue(event(service, content='解释这张图。', local_id=2))
    await service.handle(await service.next_event())
    request = service.adapter.calls[0][1]
    assert request.prompt.startswith('图片正文\n\n解释这张图。')
    assert request.input_attachments == (attachment,)


async def test_new_discards_private_buffer_without_waiting(service):
    service.enqueue(event(service, content='重置前的内容'))
    timer = service.private_timers['wxid_test']
    service.adapter.archive_session = AsyncMock()
    service.enqueue(event(service, content='/new', local_id=2))
    await service.reset_tasks['wxid_test']
    assert timer.cancelled() and not service.private_buffers
    assert service.pending.empty() and not service.adapter.calls


async def test_wecom_followup_is_not_delayed(service):
    incoming = event(service, content='立即追问')
    incoming[2]['origin'] = 'wecom'
    service.enqueue(incoming)
    assert service.pending.qsize() == 1 and not service.private_buffers
