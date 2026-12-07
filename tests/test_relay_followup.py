from dataclasses import replace

import pytest

from agent_bridge.relay.aibot import BotSender, quoted_instruction, unquoted_instruction
from agent_bridge.relay.settings import BotSettings, Source
from tests.test_relay import config, service
from tests.test_relay_aibot import Client
from tests.test_relay_context import group_event


def frame(**changes):
    body = dict(chattype='group', chatid='destination', msgtype='text', msgid='incoming-1',
                text={'content': '@机器人 请把结论压缩成一句话'},
                quote={'msgtype': 'text', 'text': {'content': '来源：测试来源\n任务：123456abcdef\n此前的回复'}},
                **{'from': {'userid': 'operator'}})
    body.update(changes)
    return {'body': body}


def test_parse_official_text_quote_structure():
    result = quoted_instruction(frame(), 'destination')
    assert result['label'] == '测试来源'
    assert result['quoted_task'] == '123456abcdef'
    assert result['content'] == '@机器人 请把结论压缩成一句话'
    assert result['quoted'].endswith('此前的回复')


@pytest.mark.parametrize('patch', [dict(chatid='other'), dict(chattype='single'), dict(msgtype='image'),
    dict(msgid=''), dict(text={'content': '普通消息'}), dict(text={'content': '@机器人'}),
    dict(quote={'msgtype': 'text', 'text': {'content': '未知引用'}})])
def test_unquoted_mentions_do_not_guess_other_routes(patch):
    message = frame(quote=None)
    message['body'].update(patch)
    assert unquoted_instruction(message, 'destination') is None


async def test_unquoted_disabled_daily_is_ignored(service):
    await configure(service)
    service.ingest_wecom(frame(quote=None))
    assert service.pending.empty()


@pytest.mark.parametrize('patch', [dict(chatid='other'), dict(chattype='single'), dict(msgtype='image'),
    dict(quote=None), dict(quote={'msgtype': 'image'}), dict(msgid=''),
    dict(text={'content': ''}), dict(text={'content': '@机器人'}),
    dict(quote={'msgtype': 'text', 'text': {'content': '其他人的普通消息'}})])
def test_ignore_unroutable_callbacks(patch):
    assert quoted_instruction(frame(**patch), 'destination') is None


async def configure(service):
    service.settings = replace(service.settings, aibot=BotSettings('destination'))
    bot = BotSender(service.settings.aibot, Client(ack={'errcode': 0}))
    await bot.start()
    service.bot = bot
    bot.on_text(service.ingest_wecom)
    service.sessions.bind('wxid_test', 'original-thread')
    return bot


async def test_quote_routes_same_session_once_and_returns_to_wecom(service):
    bot = await configure(service)
    bot.client.events['message.text'](frame())
    bot.client.events['message.text'](frame())
    assert service.pending.qsize() == 1
    await service.handle(await service.next_event())
    native, request = service.adapter.calls[0]
    assert native.native_session_id == 'original-thread'
    assert not service.adapter.created
    assert '此前的回复' in request.prompt and '请把结论压缩成一句话' in request.prompt
    assert '引用仅作背景' in request.prompt
    assert len(bot.client.calls) == 1 and bot.client.calls[0][0] == 'destination'


async def test_followup_keeps_waiting_group_context_and_deadline(service):
    await configure(service)
    await service.handle(group_event(service, '尚未提交的群聊背景'))
    service.sessions.bind('test@chatroom', 'group-thread')
    deadline = service.group_deadlines['test@chatroom']
    message = frame(quote={'msgtype': 'text', 'text': {'content': '来源：test@chatroom\n任务：123456abcdef\n旧回复'}})
    service.ingest_wecom(message)
    await service.handle(await service.next_event())
    assert service.group_deadlines['test@chatroom'] == deadline
    assert service.group_context['test@chatroom'][0]['text'] == '尚未提交的群聊背景'
    assert '尚未提交的群聊背景' not in service.adapter.calls[0][1].prompt
    assert service.adapter.calls[0][0].native_session_id == 'group-thread'


async def test_missing_or_duplicate_source_or_missing_session_never_guessed(service):
    await configure(service)
    service.sources['other'] = Source('other', '测试来源')
    service.ingest_wecom(frame())
    assert service.pending.empty()
    del service.sources['other']
    service.sessions.bindings.clear()
    service.ingest_wecom(frame())
    assert service.pending.empty()
    assert not service.adapter.calls


async def test_new_binding_does_not_receive_already_queued_followup(service):
    await configure(service)
    service.ingest_wecom(frame())
    service.sessions.bind('wxid_test', 'different-thread')
    await service.handle(await service.next_event())
    assert not service.adapter.calls and not service.bot.client.calls


@pytest.mark.parametrize('changes', [dict(chatid='other'), dict(text={'content':'请总结'}),
    dict(text={'content':'@机器人'}), dict(quote={'msgtype':'text','text':{'content':'每日简报\n任务：invalid\n正文'}})])
def test_daily_quote_does_not_guess_routes(changes):
    message=frame(quote={'msgtype':'text','text':{'content':'每日简报（未完成）\n任务：36d8bf3ebaba\n正文'}})
    message['body'].update(changes)
    assert quoted_instruction(message,'destination') is None


async def test_quoted_briefing_disabled_is_ignored(service):
    await configure(service)
    service.ingest_wecom(frame(quote={'msgtype':'text','text':{'content':'每日简报助手\n任务：36d8bf3ebaba\n正文'}}))
    assert service.pending.empty()
