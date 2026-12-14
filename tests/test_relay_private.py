import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.relay import service as module
from agent_bridge.relay.settings import Source
from tests.helpers import event, message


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
    assert len(service.bot.calls) == 1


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
    service.sources['wxid_other'] = Source('wxid_other', '其他')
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


async def test_manual_collect_waits_past_merge_timer_and_submits_once(service, monkeypatch):
    monkeypatch.setattr(module, 'PRIVATE_MERGE_SECONDS', .01)
    service.enqueue(event(service, content='。'))
    service.enqueue(event(service, content='第一条', local_id=2))
    await asyncio.sleep(.03)
    assert service.pending.empty() and not service.private_timers
    service.enqueue(event(service, content='第二条。', local_id=3))
    assert not service.private_collecting
    await service.handle(await service.next_event())
    assert service.adapter.calls[0][1].prompt == '第一条\n\n第二条。'
    assert len(service.adapter.calls) == 1


async def test_second_single_stop_ends_instead_of_restarting(service):
    service.enqueue(event(service, content='。'))
    service.enqueue(event(service, content='正文', local_id=2))
    service.enqueue(event(service, content='。', local_id=3))
    assert not service.private_collecting
    await service.handle(await service.next_event())
    assert service.adapter.calls[0][1].prompt == '正文'
    service.enqueue(event(service, content='下一批', local_id=4))
    assert 'wxid_test' in service.private_timers
    service.clear_private('wxid_test')


@pytest.mark.parametrize('origin', ['ilink', 'wecom_private'])
async def test_empty_manual_batch_does_not_call_model(service, origin):
    user = 'ilink:peer' if origin == 'ilink' else 'wecom:peer'
    service.sources[user] = Source(user, '私聊')
    def stop(ident):
        return str(ident), user, dict(kind='文本', content='。', sender='peer', origin=origin,
            context_token=f'token-{ident}', reply_target='peer')
    service.enqueue(stop(1))
    service.enqueue(stop(2))
    assert not service.private_collecting and service.pending.empty()
    assert not service.adapter.calls
    service.enqueue(stop(3))
    assert service.private_collecting == {user}
    service.clear_private(user)


async def test_enter_manual_mode_keeps_pending_messages_and_cancels_timer(service):
    service.enqueue(event(service, content='已收背景'))
    timer = service.private_timers['wxid_test']
    service.enqueue(event(service, content='。', local_id=2))
    assert timer.cancelled() and service.pending.empty()
    service.enqueue(event(service, content='完成。', local_id=3))
    await service.handle(await service.next_event())
    assert service.adapter.calls[0][1].prompt == '已收背景\n\n完成。'


async def test_reset_leaves_manual_mode(service):
    service.enqueue(event(service, content='。'))
    service.enqueue(event(service, content='尚未提交', local_id=2))
    service.adapter.archive_session = AsyncMock()
    service.enqueue(event(service, content='/new', local_id=3))
    await service.reset_tasks['wxid_test']
    assert not service.private_collecting and not service.private_buffers


@pytest.mark.parametrize('origin', ['ilink', 'wecom_private'])
async def test_manual_collect_keeps_media_and_uses_end_message_reply_context(service, origin):
    user = 'ilink:peer' if origin == 'ilink' else 'wecom:peer'
    service.sources[user] = Source(user, '私聊')
    def incoming(i, text, **extra):
        return str(i), user, dict(kind='文本', content=text, sender='peer', origin=origin,
            context_token=f'token-{i}', reply_target='peer', **extra)
    service.enqueue(incoming(1, '。'))
    service.enqueue(incoming(2, '[文件]', has_text=False,
        attachments=[{'kind': 'file', 'name': 'test.pdf', 'path': 'test.pdf'}]))
    service.enqueue(incoming(3, '。'))
    _, _, data = await service.next_event()
    assert len(data['batch']) == 1 and data['batch'][0][2]['attachments'][0]['name'] == 'test.pdf'
    if origin == 'ilink': assert data['context_token'] == 'token-3'
    else: assert data['reply_target'] == 'peer'
    assert not service.private_collecting


async def test_ilink_text_is_immediate(service):
    user = 'ilink:peer'
    service.sources[user] = Source(user, 'iLink')
    service.enqueue(message(user, '立即检查', 'text'))
    assert service.pending.qsize() == 1
    assert not service.private_buffers and not service.private_timers and not service.private_collecting
    event_id, owner, data = await service.next_event()
    prepared, _ = await service.prepare_event(event_id, owner, data)
    assert prepared['content'] == '立即检查'


@pytest.mark.parametrize('ending', ['。', '开始处理。'])
async def test_ilink_manual_collect_cancels_media_timer_and_waits_for_full_stop(service, monkeypatch, ending):
    monkeypatch.setattr(module, 'ILINK_MEDIA_MERGE_SECONDS', .01)
    user = 'ilink:peer'
    service.sources[user] = Source(user, 'iLink')
    def incoming(ident, text, has_text=True):
        value = message(user, text, ident)
        value[2]['has_text'] = has_text
        return value
    service.enqueue(incoming('first-media', '[图片一]', False))
    timer = service.private_timers[user]
    service.enqueue(incoming('start', '。'))
    assert timer.cancelled() and user in service.private_collecting
    service.enqueue(incoming('text', '文字补充'))
    service.enqueue(incoming('voice', '[语音转写] 语音补充'))
    service.enqueue(incoming('second-media', '[图片二]', False))
    await asyncio.sleep(.03)
    assert service.pending.empty() and not service.private_timers
    assert len(service.private_buffers[user]) == 4
    service.enqueue(incoming('ending', ending))
    event_id, owner, data = await service.next_event()
    assert data['context_token'] == 'ending'
    prepared, _ = await service.prepare_event(event_id, owner, data)
    assert prepared['content'] == '[图片一]\n\n文字补充\n\n[语音转写] 语音补充\n\n[图片二]' + (
        '\n\n开始处理。' if ending != '。' else '')
    assert not service.private_collecting and not service.private_buffers and not service.private_timers


async def test_ilink_media_waits_twenty_seconds_and_resets_deadline(service):
    user = 'ilink:peer'
    service.sources[user] = Source(user, 'iLink')
    def incoming(ident):
        value = message(user, '[已接收图片附件]', ident)
        value[2]['has_text'] = False
        return value
    service.enqueue(incoming('first'))
    first = service.private_timers[user]
    assert module.ILINK_MEDIA_MERGE_SECONDS == 20
    assert 19.9 < first.when() - asyncio.get_running_loop().time() <= 20
    service.enqueue(incoming('second'))
    assert first.cancelled() and service.private_timers[user].when() >= first.when()
    assert service.pending.empty() and len(service.private_buffers[user]) == 2
    service.clear_private(user)


async def test_ilink_media_timeout_submits_without_following_text(service, monkeypatch):
    monkeypatch.setattr(module, 'ILINK_MEDIA_MERGE_SECONDS', .03)
    user = 'ilink:peer'
    service.sources[user] = Source(user, 'iLink')
    service.ilinks['default'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    waiting = asyncio.create_task(service.next_event())
    media = message(user, '[已接收文件：drawing.pdf]', 'media')
    media[2].update(has_text=False, attachments=[dict(kind='file', name='drawing.pdf', path='drawing.pdf')])
    service.enqueue(media)
    await service.handle(await asyncio.wait_for(waiting, .5))
    assert len(service.adapter.calls) == 1
    assert service.adapter.calls[0][1].input_attachments[0].name == 'drawing.pdf'
    assert not service.private_buffers and not service.private_timers
