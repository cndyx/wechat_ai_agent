import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.relay import service as module
from agent_bridge.relay.settings import AddedPrompts, Source
from tests.helpers import event, message


@pytest.fixture(params=['ilink', 'wecom_private'])
def private(service, request):
    if request.param == 'ilink':
        user = 'ilink:first:peer'
        service.sources[user] = Source(user, '私聊', ilink_account='first')
        service.ilinks['first'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    else:
        user = 'wecom:peer'
        service.sources[user] = Source(user, '私聊')

    def incoming(ident, text='', files=()):
        data = dict(kind='文本', content=text, has_text=bool(text.strip()), sender='peer',
                    origin=request.param, attachments=[
                        dict(kind='image' if name.endswith('.png') else 'file', name=name, path=name)
                        for name in files])
        if request.param == 'ilink':
            data['context_token'] = ident
        else:
            data['reply_target'] = 'peer'
        return ident, user, data

    def replies():
        if request.param == 'ilink':
            return [c.args for c in service.ilinks['first'].send.await_args_list]
        return [(peer, text, None) for peer, text in service.bot.calls]

    return user, incoming, replies


async def test_files_are_listed_once_and_images_use_native_input(service, private):
    _, incoming, _ = private
    event = incoming('a', files=['文件 1.pdf', '示例.png', '文件2.pdf'])
    for i, a in enumerate(event[2]['attachments']):
        a['path'] = rf'C:\资料\{i}' + ('.png' if i == 1 else '.pdf')
    service.enqueue(event)
    service.enqueue(incoming('b', '检查日期'))
    await service.handle(await service.next_event())
    request = service.adapter.calls[0][1]
    assert request.prompt.splitlines() == [
        r'[文件 1.pdf|C:\资料\0.pdf]',
        r'[文件2.pdf|C:\资料\2.pdf]',
        '检查日期',
    ]
    assert [a.kind for a in request.input_attachments] == ['file', 'image', 'file']


async def test_private_file_template_interpolates_role_and_attachment_only(service, private):
    _, incoming, _ = private
    service.settings = replace(service.settings, private_instructions='私聊',
        added_prompts=AddedPrompts(attachments='<role.private> <file.type> <file.display_name> → <file.name> | <file.path>'))
    event = incoming('file', '查看 <file.path>', ['图纸.pdf', '现场.png'])
    event[2]['attachments'][0]['path'] = r'C:\资料\0.pdf'
    await service.handle(event)
    request = service.adapter.calls[0][1]
    assert request.prompt.splitlines() == [r'私聊 文件 图纸.pdf → 0.pdf | C:\资料\0.pdf', '查看 <file.path>']


async def test_private_text_always_submits_without_a_mode_or_timer(service, private):
    user, incoming, _ = private
    for i, text in enumerate(['第一条', '。', '第二条', '继续。']):
        service.enqueue(incoming(str(i), text))
        assert service.pending.qsize() == 1 and not service.private_timers and not service.private_buffers
        queued = await service.next_event()
        assert queued[1] == user
        prepared, _ = await service.prepare_event(*queued)
        assert prepared['content'] == text


async def test_attachment_deadline_restarts_and_text_cancels_it(service, private):
    user, incoming, replies = private
    service.enqueue(incoming('a', files=['a.png']))
    first = service.private_timers[user]
    assert module.ATTACHMENT_REMINDER_SECONDS == 10
    assert 9.8 < first.when() - asyncio.get_running_loop().time() <= 10
    service.enqueue(incoming('b', files=['b.pdf']))
    last = service.private_timers[user]
    assert first.cancelled() and last.when() >= first.when()
    assert service.pending.empty() and not replies()
    service.enqueue(incoming('c', '比较这两份资料'))
    assert last.cancelled() and not service.private_timers and not service.private_buffers
    assert service.pending.qsize() == 1
    await service.handle(await service.next_event())
    assert len(service.adapter.calls) == 1
    request = service.adapter.calls[0][1]
    assert request.prompt == '[b.pdf|b.pdf]\n比较这两份资料'
    assert [a.name for a in request.input_attachments] == ['a.png', 'b.pdf']
    assert len(replies()) == 1 and replies()[0][0] == 'peer'
    assert replies()[0][2] == ('c' if user.startswith('ilink:') else None)


async def test_reminder_counts_attachments_once_per_pause_and_keeps_them(service, private, monkeypatch):
    monkeypatch.setattr(module, 'ATTACHMENT_REMINDER_SECONDS', .01)
    user, incoming, replies = private
    service.enqueue(incoming('a', files=['a.png', 'b.pdf']))
    service.enqueue(incoming('b', files=['c.png']))
    await asyncio.sleep(.045)
    token = 'b' if user.startswith('ilink:') else None
    assert replies() == [('peer', '已收到3个📎图片/文件，请给出指令开始处理或继续增加附件。', token)]
    assert len(service.private_buffers[user]) == 2 and not service.private_timers
    assert not service.adapter.calls and service.pending.empty()
    service.enqueue(incoming('c', files=['d.pdf']))
    await asyncio.sleep(.04)
    assert len(replies()) == 2
    assert replies()[1][1] == '已收到4个📎图片/文件，请给出指令开始处理或继续增加附件。'
    assert not service.adapter.calls and service.pending.empty()
    service.enqueue(incoming('d', '按顺序整理'))
    await service.handle(await service.next_event())
    assert len(service.adapter.calls) == 1 and len(replies()) == 3
    assert [a.name for a in service.adapter.calls[0][1].input_attachments] == ['a.png', 'b.pdf', 'c.png', 'd.pdf']
    assert not service.private_buffers and not service.private_timers
    service.enqueue(incoming('e', '另一个问题'))
    await service.handle(await service.next_event())
    assert not service.adapter.calls[-1][1].input_attachments


async def test_quoted_text_or_failed_download_does_not_count_or_submit(service, private, monkeypatch):
    monkeypatch.setattr(module, 'ATTACHMENT_REMINDER_SECONDS', .01)
    user, incoming, replies = private
    service.enqueue(incoming('1', files=['a.png']))
    for ident, text in [('2', '[引用背景] 这份资料。'), ('3', '[图片/文件：下载或解密失败，未读取内容]')]:
        value = incoming(ident)
        value[2]['content'] = text
        service.enqueue(value)
    await asyncio.sleep(.04)
    assert service.pending.empty() and len(replies()) == 1
    assert replies()[0][1].startswith('已收到1个📎图片/文件')
    service.enqueue(incoming('4', '核对', files=['b.pdf']))
    await service.handle(await service.next_event())
    assert [a.name for a in service.adapter.calls[0][1].input_attachments] == ['a.png', 'b.pdf']
    assert not service.private_timers


async def test_management_commands_do_not_submit_and_clear_cancels_reminder(service, private):
    user, incoming, replies = private
    service.enqueue(incoming('a', files=['a.png']))
    timer = service.private_timers[user]
    for command in ['/help', '/status']:
        service.enqueue(incoming(command, command))
        await service.handle(await service.next_event())
        assert service.private_timers[user] is timer and len(service.private_buffers[user]) == 1
    service.enqueue(incoming('clear', '/clear'))
    assert timer.cancelled() and not service.private_timers and not service.private_buffers
    await service.handle(await service.next_event())
    assert len(replies()) == 3 and not service.adapter.calls


async def test_new_discards_attachments_and_cancels_reminder(service, private):
    user, incoming, replies = private
    service.enqueue(incoming('a', files=['a.png']))
    timer = service.private_timers[user]
    service.adapter.archive_session = AsyncMock()
    service.enqueue(incoming('new', '/new'))
    await service.reset_tasks[user]
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    assert timer.cancelled() and not service.private_buffers and not service.private_timers
    assert len(service.adapter.calls) == 1 and not service.adapter.calls[0][1].input_attachments
    assert not any('已收到1个' in text for _, text, _ in replies())


async def test_instruction_cancels_reminder_waiting_for_send_lock(service, private, monkeypatch):
    monkeypatch.setattr(module, 'ATTACHMENT_REMINDER_SECONDS', .01)
    user, incoming, replies = private
    async with service.send_lock:
        service.enqueue(incoming('a', files=['a.png']))
        await asyncio.sleep(.04)
        assert isinstance(service.private_timers[user], asyncio.Task)
        service.enqueue(incoming('b', '看看'))
    await asyncio.sleep(0)
    assert not replies() and service.pending.qsize() == 1
    assert not service.private_timers and not service.private_buffers


async def test_private_attachments_are_isolated_even_with_same_peer(service, monkeypatch):
    monkeypatch.setattr(module, 'ATTACHMENT_REMINDER_SECONDS', .01)
    for account in ('one', 'two'):
        user = f'ilink:{account}:peer'
        service.sources[user] = Source(user, account, ilink_account=account)
        service.ilinks[account] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
        media = message(user, '[文件]', account)
        media[2].update(has_text=False, attachments=[dict(kind='file', name=account, path=account)])
        service.enqueue(media)
    service.enqueue(message('ilink:one:peer', '处理第一份', 'now'))
    await asyncio.sleep(.04)
    service.ilinks['one'].send.assert_not_awaited()
    service.ilinks['two'].send.assert_awaited_once_with(
        'peer', '已收到1个📎图片/文件，请给出指令开始处理或继续增加附件。', 'two')
    await service.handle(await service.next_event())
    assert [a.name for a in service.adapter.calls[0][1].input_attachments] == ['one']
    assert list(service.private_buffers) == ['ilink:two:peer']


async def test_wecom_followup_is_not_delayed(service):
    incoming = event(service, content='立即追问')
    incoming[2]['origin'] = 'wecom_group'
    service.enqueue(incoming)
    assert service.pending.qsize() == 1 and not service.private_buffers
