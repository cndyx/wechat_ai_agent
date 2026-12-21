"""Delivery targets for WeChat group replies, notifications and daily reports."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.relay.settings import Source, load
from tests.helpers import frame, personal_event

GROUP = 'group@chatroom'
ILINK = 'ilink:account:peer'
WECOM_GROUP = 'wecom:group:test-group'


def configured(config, **changes):
    path, data = config
    data.update(daily_briefing={'recipients': [ILINK]}, discover_groups=True,
                group_notice_to='wecom:employee', group_reply_to=ILINK)
    data.update(changes)
    data['sources'].extend([dict(conversation=GROUP, label='群聊', prefix='/ai'),
                            dict(conversation=ILINK, label='测试 iLink', ilink_account='account'),
                            dict(conversation='wecom:employee', label='企微私聊')])
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf8')
    return load(path)


def test_wecom_group_outlets_use_registered_sources(config):
    config[1]['sources'].append(dict(conversation=WECOM_GROUP, label='测试企微群'))
    settings = configured(config, group_notice_to=WECOM_GROUP, group_reply_to=WECOM_GROUP)
    assert settings.group_notice_to == settings.group_reply_to == WECOM_GROUP
    assert settings.daily_briefing.recipients == (ILINK,)


def test_no_wecom_group_needed(config):
    settings = configured(config)
    assert not settings.prefer_group_sender
    assert settings.group_notice_to == 'wecom:employee'
    assert settings.group_reply_to == ILINK


@pytest.mark.parametrize('change', [dict(group_notice_to='wxid_test'), dict(group_reply_to='ilink:missing:peer'),
                                    dict(group_reply_to=WECOM_GROUP), dict(group_reply_to='daily-briefing'),
                                    dict(group_notice_to='daily-briefing')])
def test_only_registered_outlets(config, change):
    with pytest.raises(ValueError, match='请选择'):
        configured(config, **change)


@pytest.mark.parametrize('recipients', [[], ILINK, [ILINK, ILINK], ['ilink:missing:peer'], ['daily-briefing'],
                                        ['wxid_test'], ['wecom:employee'], [ILINK, WECOM_GROUP]])
def test_daily_recipients_require_unique_registered_ilink_ids(config, recipients):
    config[1]['sources'].append(dict(conversation=WECOM_GROUP, label='测试企微群'))
    with pytest.raises(ValueError, match='简报'):
        configured(config, daily_briefing={'recipients': recipients})


async def test_ilink_group_reply_and_wecom_override(service):
    service.settings = replace(service.settings, group_reply_to=ILINK)
    service.sources[GROUP] = source = Source(GROUP, '测试群', prefix='/ai')
    service.sources[ILINK] = Source(ILINK, '测试 iLink', ilink_account='account')
    header = service.reply_frame('task', source)
    assert await service.send_reply('未连接', header, 'task', GROUP, {}) == 'failed'
    client = service.ilinks['account'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    await service.send_reply('处理中', service.reply_frame('task', source, progress=True), 'task', GROUP, {}, progress=True)
    await service.send_reply('回' * 900, header, 'task', GROUP, {})
    assert not service.bot.calls and client.send.await_count == 3
    for delivery in client.send.await_args_list:
        peer, text, token = delivery.args
        assert peer == 'peer' and token is None and '测试群' in text and len(text.encode()) <= 1800
    service.sources[GROUP] = replace(source, reply_to='wecom:employee')
    await service.send_reply('回复', header, 'task', GROUP, {})
    service.sources[GROUP] = replace(source, reply_to=WECOM_GROUP)
    await service.send_reply('回复', header, 'task', GROUP, {})
    assert [target for target, _ in service.bot.calls] == ['employee', 'test-group']


async def test_group_request_sends_progress_and_reply_to_bound_sender(service, config):
    config[1]['sources'][0]['reply_to'] = ILINK
    config[1]['sources'].append(dict(conversation=WECOM_GROUP, label='指定出口'))
    service.settings = configured(config, prefer_group_sender=True, group_reply_to='wecom:employee')
    service.sources = {s.conversation: s for s in service.settings.sources}
    service.sources[GROUP] = replace(service.sources[GROUP], reply_to=WECOM_GROUP)
    client = service.ilinks['account'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    run = service.adapter.run

    async def report(native, request, on_progress):
        await on_progress('核对中')
        return await run(native, request)

    service.adapter.run = report
    await service.handle(personal_event(service, username=GROUP, content='/ai 核对'))
    assert [(call.args[0], call.args[1].splitlines()[-1]) for call in client.send.await_args_list] == [
        ('peer', '核对中'), ('peer', '回答')]
    assert not service.bot.calls
    assert service.sessions.get(GROUP) and not service.sessions.get(ILINK)
    client.send.return_value = ('failed', 'rejected')
    await service.handle(personal_event(service, username=GROUP, content='/ai 再核对', local_id=2))
    assert client.send.await_count == 4
    assert not service.bot.calls


async def test_group_sender_preference_keeps_existing_fallbacks(service):
    service.settings = replace(service.settings, group_reply_to='wecom:employee')
    service.sources[GROUP] = Source(GROUP, '测试群', prefix='/ai', reply_to=WECOM_GROUP)
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], reply_to=ILINK)
    service.sources[ILINK] = Source(ILINK, '测试 iLink', ilink_account='account')
    client = service.ilinks['account'] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    await service.handle(personal_event(service, username=GROUP, content='/ai 默认关闭'))
    service.settings = replace(service.settings, prefer_group_sender=True)
    await service.handle(personal_event(service, username=GROUP, sender_username='wxid_guest', content='/ai 未绑定'))
    service.sources[GROUP] = replace(service.sources[GROUP], reply_to='')
    await service.handle(personal_event(service, username=GROUP, content='普通消息'))
    service.group_deadlines[GROUP] = 0
    await service.handle(await service.next_event())
    service.sources[WECOM_GROUP] = Source(WECOM_GROUP, '企微群')
    service.ingest_wecom(frame(chatid='test-group', quote=None, **{'from': {'userid': 'wxid_test'}}))
    await service.handle(service.pending.get_nowait())
    assert [target for target, _ in service.bot.calls] == ['test-group', 'test-group', 'employee', 'test-group']
    client.send.assert_not_awaited()


async def test_group_commands_only_steer_the_same_senders_request(service):
    service.settings = replace(service.settings, prefer_group_sender=True)
    service.sources[GROUP] = Source(GROUP, '测试群', prefix='/ai')
    service.adapter.steer = AsyncMock(return_value=True)
    service.live_requests[GROUP] = dict(adapter=service.adapter, event_id='first', data={'sender': 'wxid_test'})
    other = personal_event(service, username=GROUP, content='/ai 另一条请求', sender_username='wxid_other')
    assert not await service.route_active(other)
    followup = personal_event(service, username=GROUP, content='/ai 补充说明')
    assert await service.route_active(followup)
    service.adapter.steer.assert_awaited_once()


async def test_daily_copies_do_not_take_wecom_group_questions(daily_service):
    service = daily_service
    service.ingest_wecom(frame(chatid='test-group', quote=None))
    assert service.pending.get_nowait()[1] == WECOM_GROUP
    await service.handle_daily()
    assert not service.bot.calls
    report = service.ilinks['first'].send.await_args_list[0]
    peer, text, token = report.args
    assert peer == 'peer' and token is None and '简报正文' in text
    assert report.kwargs['cc_session_id'] == service.daily.state['session_id']
