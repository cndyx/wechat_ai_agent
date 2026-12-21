import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agent_bridge.agents.codex import CodexAdapter
from agent_bridge.models import Attachment, ProviderRun
from agent_bridge.relay.ilink import ILinkClient
from agent_bridge.relay.settings import Source
from tests.helpers import CREDS, message


def setup(service):
    user = 'ilink:peer'
    service.sources[user] = Source(user, '私聊')
    service.send_reply = AsyncMock(return_value='sent')
    service.adapter.steer = AsyncMock(return_value=True)
    return user


async def test_running_task_receives_each_ilink_text_immediately_without_second_run(service):
    user = setup(service)
    started, finish = asyncio.Event(), asyncio.Event()
    async def run(native, request, **kwargs):
        service.adapter.calls.append((native, request))
        started.set(); await finish.wait()
        return ProviderRun((), SimpleNamespace(final_response='完成'), native.native_session_id)
    service.adapter.run = run
    original = service.dispatch(message(user, '建模', 'original'))
    await started.wait()
    service.enqueue(message(user, '检测镜头不管', 'change1'))
    assert service.pending.qsize() == 1 and not service.private_timers
    await service.dispatch(await service.next_event())
    service.adapter.steer.assert_awaited_once_with('original', '检测镜头不管', ())
    service.enqueue(message(user, '其余继续。', 'change2'))
    await service.dispatch(await service.next_event())
    assert service.adapter.steer.await_count == 2
    service.adapter.steer.assert_awaited_with('original', '其余继续。', ())
    assert len(service.adapter.calls) == 1 and not original.done()
    assert service.live_requests[user]['data']['context_token'] == 'change2'
    finish.set(); await original
    assert not service.live_requests


async def test_definitely_ended_task_falls_back_to_one_normal_request(service):
    user = setup(service)
    service.adapter.steer.return_value = False
    service.live_requests[user] = dict(adapter=service.adapter, event_id='old', data={})
    await service.dispatch(message(user, '下一任务', 'next'))
    assert service.adapter.steer.await_count == 1
    assert len(service.adapter.calls) == 1
    assert service.adapter.calls[0][1].prompt == '下一任务'


async def test_uncertain_steer_failure_is_not_replayed(service, caplog):
    user = setup(service)
    service.adapter.steer.side_effect = ConnectionError('lost response')
    service.live_requests[user] = dict(adapter=service.adapter, event_id='old', data={})
    await service.dispatch(message(user, '补充', 'next'))
    assert service.adapter.steer.await_count == 1 and not service.adapter.calls
    assert 'not resubmitted' in caplog.text


async def test_group_background_never_steers_and_other_user_does_not_cross_route(service):
    user = setup(service)
    service.live_requests[user] = dict(adapter=service.adapter, event_id='old', data={})
    background = ('bg', user, dict(kind='文本', content='闲聊', sender='a', context_only=True))
    assert not await service.route_active(background)
    assert not await service.route_active(message('ilink:other', '别人的话'))
    service.adapter.steer.assert_not_awaited()


async def test_steer_includes_files_and_personal_background(service):
    user = setup(service)
    service.live_requests[user] = dict(adapter=service.adapter, event_id='old', data={})
    service.sources['wxid_other'] = Source('wxid_other', '个微来源', reply_to=user)
    service.personal_context['wxid_other'] = [dict(message_id='wx', text='客户新要求', attachments=())]
    event = message(user, '按新图处理')
    event[2]['attachments'] = [dict(kind='file', name='图纸.pdf', path='local.pdf')]
    assert await service.route_active(event)
    args = service.adapter.steer.await_args.args
    assert args[1].splitlines() == [
        '按新图处理', '[图纸.pdf|local.pdf]', '', '📎 用户预先发送的资料: {', '    客户新要求', '}']
    assert args[2] == (Attachment('file', '图纸.pdf', 'local.pdf'),)
    assert not service.personal_context


async def test_steer_passes_native_images_from_ilink_and_personal_chat(service):
    user = setup(service)
    service.live_requests[user] = dict(adapter=service.adapter, event_id='original', data={})
    service.sources['wxid_other'] = Source('wxid_other', '甲', reply_to=user)
    photo = Attachment('image', '现场.jpg', 'img.jpg')
    service.personal_context['wxid_other'] = [dict(message_id='wx', text='[图片]', attachments=(photo,))]
    event = message(user, '比较两张图')
    event[2]['attachments'] = [dict(kind='image', name='照片.png', path='img.png')]
    assert await service.route_active(event)
    _, prompt, attachments = service.adapter.steer.await_args.args
    assert prompt.splitlines() == ['比较两张图', '', '📎 用户预先发送的资料: {', '    [1 张图片]', '}']
    assert attachments == (Attachment('image', '照片.png', 'img.png'), photo)
    assert not service.personal_context


async def test_attachment_reminder_waits_for_voice_instruction_before_steer(service, monkeypatch, tmp_path):
    monkeypatch.setattr('agent_bridge.relay.service.ATTACHMENT_REMINDER_SECONDS', .01)
    user = setup(service)
    service.live_requests[user] = dict(adapter=service.adapter, event_id='original', data={})
    reminded = asyncio.Event()

    def on_reply(*args, **kwargs):
        reminded.set()
        return 'sent'

    service.send_reply.side_effect = on_reply
    media = message(user, '', 'media')
    media[2].update(has_text=False, attachments=[dict(kind='file', name='图纸.pdf', path='local.pdf')])
    service.enqueue(media)
    await asyncio.wait_for(reminded.wait(), 1)
    service.send_reply.assert_awaited_once()
    assert service.pending.empty() and not service.adapter.calls
    service.adapter.steer.assert_not_awaited()

    client = ILinkClient(tmp_path, CREDS, client=AsyncMock())
    voice = await client.message_data(dict(from_user_id='peer', context_token='voice',
        item_list=[dict(type=3, voice_item=dict(text='改为检查尺寸'))]), 'voice')
    service.enqueue(('voice', user, voice))
    assert service.pending.qsize() == 1
    await service.dispatch(await service.next_event())
    service.adapter.steer.assert_awaited_once_with('original', '[图纸.pdf|local.pdf]\n[🗣️语音转写] 改为检查尺寸',
                                                    (Attachment('file', '图纸.pdf', 'local.pdf'),))
    assert service.live_requests[user]['data']['context_token'] == 'voice'
    assert not service.adapter.calls and not service.private_buffers


async def test_prepare_finishes_after_original_task_ended(service):
    user = setup(service)
    service.live_requests[user] = dict(adapter=service.adapter, event_id='old', data={})
    original_prepare = service.prepare_event
    async def prepare(*args):
        result = await original_prepare(*args)
        service.live_requests.pop(user, None)
        return result
    service.prepare_event = prepare
    await service.dispatch(message(user, '新要求', 'next'))
    service.adapter.steer.assert_not_awaited()
    assert len(service.adapter.calls) == 1


async def test_adapter_steer_targets_exact_turn_and_passes_image():
    adapter = CodexAdapter()
    turn = SimpleNamespace(steer=AsyncMock())
    adapter._turns['job'] = turn
    assert await adapter.steer('job', '说明', (Attachment('image','photo.png','local.png'),))
    value = turn.steer.await_args.args[0]
    assert len(value) == 2
    assert not await adapter.steer('missing', 'next')


async def test_adapter_only_falls_back_on_confirmed_no_active_turn():
    from openai_codex.errors import InvalidRequestError
    adapter = CodexAdapter()
    turn = SimpleNamespace(steer=AsyncMock(side_effect=InvalidRequestError(-32600, 'no active turn to steer')))
    adapter._turns['job'] = turn
    assert not await adapter.steer('job', 'next')
    turn.steer.side_effect = InvalidRequestError(-32600, 'expected turn does not match')
    with pytest.raises(InvalidRequestError): await adapter.steer('job', 'next')
    turn.steer.side_effect = ConnectionError('response lost')
    with pytest.raises(ConnectionError): await adapter.steer('job', 'next')
