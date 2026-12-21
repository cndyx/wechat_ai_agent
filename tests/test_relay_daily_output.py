from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.models import ProviderRun
from agent_bridge.relay.settings import Source


async def test_generation_omits_progress_and_keeps_final_on_each_run(daily):
    briefing, _, adapter = daily
    briefing.settings = replace(briefing.settings, added_prompts=replace(
        briefing.settings.added_prompts, daily_request='自定义汇总要求\n清单=<briefing.range_file>'))
    calls = []

    async def run(native, request, **kwargs):
        range_path = Path(request.prompt.split('清单=')[1])
        assert range_path.exists()
        calls.append((request, kwargs))
        return ProviderRun((), SimpleNamespace(final_response='简报最终正文'), native.native_session_id)

    adapter.run = run
    for _ in range(2):
        _, text = await briefing.generate()
        assert text == '简报最终正文'
        assert Path(briefing.state['report']).read_text(encoding='utf-8') == text
        request, kwargs = calls[-1]
        assert 'on_progress' not in kwargs
        assert request.context.incoming.conversation_id == 'daily-briefing'
        range_path = Path(briefing.state['report']).with_name('range.json')
        assert request.prompt == f'自定义汇总要求\n清单={range_path}'
        assert not range_path.exists()
        assert 'range_file' not in briefing.state
    assert adapter.created == ['daily-briefing']


@pytest.fixture
def copies(daily_service):
    service = daily_service
    for account, name in [('second', '李四'), ('extra', '王五')]:
        user = f'ilink:{account}:peer'
        service.sources[user] = Source(user, f'{name} iLink', ilink_account=account)
        service.ilinks[account] = SimpleNamespace(send=AsyncMock(return_value=('sent', None)))
    options = replace(service.settings.daily_briefing, recipients=('ilink:first:peer', 'ilink:second:peer'))
    service.daily.options = options
    service.settings = service.daily.settings = replace(service.settings, daily_briefing=options,
                                                        sources=tuple(service.sources.values()))
    service.send_reply = AsyncMock()
    return service


async def test_daily_chunks_are_copies_with_independent_footer_and_clean_archive(copies):
    service = copies
    prompts = replace(service.settings.added_prompts,
                      daily_report='<source.name> → <recipient.name>\n<session.id>\n<message.text>',
                      daily_footer='仅供查阅。')
    service.settings = service.daily.settings = replace(service.settings, added_prompts=prompts)
    text = '📦进度确认' * 260
    service.daily.adapter.run = AsyncMock(return_value=ProviderRun((), SimpleNamespace(final_response=text), 'test-thread'))
    await service.handle_daily()
    assert service.daily.state['delivery'] == 'sent'
    assert Path(service.daily.state['report']).read_text(encoding='utf-8') == text
    for account, recipient in [('first', '张三'), ('second', '李四')]:
        calls = service.ilinks[account].send.await_args_list
        assert all(c.args[0] == 'peer' and c.args[2] is None and c.kwargs['cc_session_id'] == 'test-thread' for c in calls)
        *parts, footer = [c.args[1] for c in calls]
        assert footer == '仅供查阅。' and len(parts) > 1
        header = f'每日简报 → {recipient}\ntest-thread\n'
        assert all(part.startswith(header) and len(part.encode('utf8')) <= 1800 for part in parts)
        assert ''.join(part.removeprefix(header) for part in parts) == text
    service.ilinks['extra'].send.assert_not_awaited()
    service.send_reply.assert_not_awaited()
    assert not service.bot.calls


async def test_failed_recipient_gets_no_footer_and_does_not_block_next(copies):
    service = copies
    service.ilinks['first'].send.return_value = ('failed', 'rejected')
    await service.handle_daily()
    assert service.daily.state['delivery'] == 'failed'
    service.ilinks['first'].send.assert_awaited_once()
    body, footer = service.ilinks['second'].send.await_args_list
    assert 'test-thread' in body.args[1] and '简报正文' in body.args[1]
    assert footer.args[1] == '以上为每日简报，无需回复。'
    service.ilinks['extra'].send.assert_not_awaited()
    service.send_reply.assert_not_awaited()
    assert not service.bot.calls


async def test_daily_blank_footer_and_model_copy_marker_cannot_add_recipients(copies):
    service = copies
    prompts = replace(service.settings.added_prompts, daily_footer='')
    service.settings = service.daily.settings = replace(service.settings, added_prompts=prompts)
    text = '进度摘要\n[[CC:王五]]额外抄送[[/CC]]'
    service.daily.adapter.run = AsyncMock(return_value=ProviderRun((), SimpleNamespace(final_response=text), 'test-thread'))
    await service.handle_daily()
    assert Path(service.daily.state['report']).read_text(encoding='utf-8') == '进度摘要'
    for account in ('first', 'second'):
        service.ilinks[account].send.assert_awaited_once()
        body = service.ilinks[account].send.await_args.args[1]
        assert '进度摘要' in body and '额外抄送' not in body
    service.ilinks['extra'].send.assert_not_awaited()
    service.send_reply.assert_not_awaited()
