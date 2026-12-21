import pytest

from agent_bridge.relay.settings import Source, load
from tests.helpers import frame


@pytest.mark.parametrize('patch', [
    dict(chatid=''), dict(msgid=''), dict(msgtype='image'), dict(text={'content': ''}),
    dict(text={'content': '普通消息'}), dict(text={'content': '@机器人'}),
])
def test_no_source_or_request_for_non_requests(service, patch):
    original = service.settings.config_path.read_bytes()
    service.ingest_wecom(frame(**patch))
    assert service.pending.empty() and not service.group_context and not service.group_deadlines
    assert service.settings.config_path.read_bytes() == original


async def test_first_mention_registers_each_group_once_and_answers_in_place(service):
    for number in ('first', 'second'):
        item = frame(chatid=number, quote=None, text={'content': '@机器人 联系 @同事 核对尺寸'})
        service.ingest_wecom(item)
        service.ingest_wecom(item)
        assert service.pending.qsize() == 1
        event = service.pending.get_nowait()
        key = 'wecom:group:' + number
        assert event[1] == event[2]['reply_target'] == key
        assert event[2]['origin'] == 'wecom_group'
        assert event[2]['content'] == '联系 @同事 核对尺寸'
        await service.handle(event)
        assert service.sessions.get(key) == 'test-thread'
    groups = ['wecom:group:first', 'wecom:group:second']
    assert service.adapter.created == groups
    assert [user for user, _ in service.bot.calls] == ['first', 'second']
    assert not service.group_deadlines and not service.group_context
    stored = load(service.settings.config_path)
    assert [s.conversation for s in stored.sources] == ['wxid_test', *groups]
    assert not any(s.prefix for s in stored.sources)


@pytest.mark.parametrize('quote', [
    '普通群成员说的内容',
    '来源：测试群\n任务：123456abcdef\n此前的回复',
    '每日简报\n任务：123456abcdef\n订单核查',
])
async def test_quote_is_context_for_current_group_only(service, daily, quote):
    user = 'wecom:group:destination'
    service.sources[user] = Source(user, '自定义群名')
    service.sessions.bind(user, 'group-thread')
    service.sources['test@chatroom'] = Source('test@chatroom', '测试群', prefix='/ai', reply_to=user)
    service.sessions.bind('test@chatroom', 'other-thread')
    service.daily = daily[0]
    service.settings = service.daily.settings
    service.ingest_wecom(frame(quote={'msgtype': 'text', 'text': {'content': quote}}))
    await service.handle(service.pending.get_nowait())
    native, request = service.adapter.calls[0]
    assert native.native_session_id == 'group-thread' and not daily[2].calls
    assert quote.splitlines()[-1] in request.prompt and '请把结论压缩成一句话' in request.prompt
    assert service.sources[user].label == '自定义群名'
    assert service.bot.calls[0][0] == 'destination'
