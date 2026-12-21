import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from agent_bridge.agents.codex import CodexAdapter
from agent_bridge.relay.panel_control import PanelControl
from agent_bridge.relay.service import accept
from agent_bridge.relay.settings import Source, effective_instructions, load
from tests.helpers import event, frame, raw, panel_window


@pytest.mark.parametrize('override,expected', [('', '默认'), ('  ', '默认'),
    ('专属', '专属'), ('前\n<role.default>\n后', '前\n默认\n后')])
def test_effective_prompt(override, expected):
    assert effective_instructions('默认', override) == expected


def test_source_prompt_uses_separate_adapter(service):
    service.injected_adapter = None
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], instructions='<role.default>\n精简')
    chosen = service.adapter_for('wxid_test')
    assert chosen.settings.base_instructions.endswith(service.settings.private_instructions + '\n精简')
    assert chosen is service.adapter_for('wxid_test')
    service.sources['other'] = Source('other', '其他')
    assert service.adapter_for('other').settings.base_instructions.endswith(service.settings.private_instructions)


@pytest.mark.parametrize('text', ['/new', ' /new ', '/ai /new'])
def test_group_new_bypasses_prefix(text):
    source = Source('test@chatroom', '群', prefix='/ai')
    result = accept(raw(username=source.conversation, content=text), {source.conversation: source}, 'self', 'a')
    assert result[2]['content'].strip() == '/new'
    assert not result[2].get('context_only')


async def test_reset_archives_and_clears_pinned_id_and_background(service, config):
    path, data = config
    data['sources'][0]['session_id'] = 'old'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], session_id='old')
    service.sessions.bind('wxid_test', 'old')
    service.sessions.bind('other', 'keep')
    service.group_context['wxid_test'] = ['background']
    service.group_deadlines['wxid_test'] = 123
    service.adapter.archive_session = AsyncMock()
    await service.handle(event(service, content='/new'))
    service.adapter.archive_session.assert_awaited_once_with('old')
    assert service.sessions.get('wxid_test') == 'test-thread'
    assert service.sessions.get('other') == 'keep'
    assert not service.group_context and not service.group_deadlines
    assert load(path).sources[0].session_id is None
    assert len(service.adapter.calls) == 1
    confirmation, help_text, greeting = [text for _, text in service.bot.calls]
    assert '已重置' in confirmation
    assert '/help' in help_text and '/new' in help_text
    assert greeting.endswith('回答')
    await service.handle(event(service, content='新问题', local_id=2))
    assert service.adapter.created == ['wxid_test']
    assert len(service.adapter.calls) == 2


@pytest.mark.parametrize('error', ['already has an active writer', 'offline'])
async def test_archive_failure_still_resets_and_starts_new_session(service, config, caplog, error):
    path, data = config
    data['sources'][0]['session_id'] = 'old'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], session_id='old')
    service.sessions.bind('wxid_test', 'old')
    service.sessions.bind('other', 'keep')
    service.adapter.archive_session = AsyncMock(side_effect=RuntimeError(error))
    await service.handle(event(service, content='/new'))
    assert service.sessions.get('wxid_test') == 'test-thread'
    assert service.sessions.get('other') == 'keep'
    assert load(path).sources[0].session_id is None
    assert '已重置' in service.bot.calls[0][1]
    assert '未能归档' in service.bot.calls[0][1]
    assert ('占用' in service.bot.calls[0][1]) == ('active writer' in error)
    assert len(service.adapter.calls) == 1
    assert error in caplog.text and 'session=old' in caplog.text
    await service.handle(event(service, content='新问题', local_id=2))
    assert service.adapter.created == ['wxid_test']


async def test_reset_write_failure_does_not_report_success(service, monkeypatch):
    service.sessions.bind('wxid_test', 'old')
    service.adapter.archive_session = AsyncMock()
    def fail(source):
        raise OSError('write failed')
    monkeypatch.setattr(service.sessions, 'unbind', fail)
    await service.handle(event(service, content='/new'))
    assert service.sessions.get('wxid_test') == 'old'
    assert '重置未完成' in service.bot.calls[-1][1]
    assert len(service.bot.calls) == 1 and not service.adapter.calls


@pytest.mark.parametrize('quote', [None, '来源：测试来源\n任务：123456abcdef\n原文', '每日简报\n任务：123456abcdef\n昨日简报'])
async def test_wecom_new_only_resets_this_group(service, quote):
    user = 'wecom:group:destination'
    service.daily = SimpleNamespace(reset_session=AsyncMock())
    service.adapter.archive_session = AsyncMock()
    service.sessions.bind(user, 'current-group')
    service.sessions.bind('wxid_test', 'original-thread')
    service.ingest_wecom(frame(text={'content': '@机器人 /new'},
                               quote={'msgtype': 'text', 'text': {'content': quote}} if quote else None))
    await service.reset_tasks[user]
    service.adapter.archive_session.assert_awaited_once_with('current-group')
    service.daily.reset_session.assert_not_awaited()
    assert service.sessions.get('wxid_test') == 'original-thread'
    assert service.sessions.get(user) is None
    assert not service.adapter.calls and not service.running_tasks


def test_panel_roundtrip_independent_prompts(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.sources.item(0, 4).setText('<role.default>\n来源专属')
        window.daily_enabled.setChecked(True)
        assert window.sources.item(1, 0).text() == 'daily-briefing'
        window.sources.item(1, 4).setText('简报专属')
        result = window.form_data()
        assert result['sources'][0]['instructions'] == '<role.default>\n来源专属'
        assert result['daily_briefing']['instructions'] == '简报专属'
        window.populate(result)
        assert window.sources.item(0, 4).text() == '<role.default>\n来源专属'
        assert window.sources.item(1, 4).text() == '简报专属'


async def test_new_interrupts_active_turn_and_drops_older_pending_messages(service):
    started = asyncio.Event()
    async def blocked(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    original_run = service.adapter.run
    service.adapter.run = blocked
    service.adapter.archive_session = AsyncMock()
    service.active_user = 'wxid_test'
    active = service.active_task = asyncio.create_task(service.handle(event(service)))
    await started.wait()
    service.adapter.run = original_run
    service.enqueue(event(service, content='旧的排队请求', local_id=2))
    service.pending.put_nowait(('other-event', 'other', {'kind': '文本', 'content': '保留'}))
    service.enqueue(event(service, content='/new', local_id=3))
    await service.reset_tasks['wxid_test']
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)
    assert active.cancelled()
    service.adapter.archive_session.assert_awaited_once_with('test-thread')
    assert service.pending.qsize() == 1
    assert service.pending.get_nowait()[1] == 'other'
    assert len(service.bot.calls) == 3
    assert len(service.adapter.calls) == 1
    assert '旧的排队请求' not in service.adapter.calls[0][1].prompt


async def test_reset_does_not_wait_for_other_conversation(service):
    service.sessions.bind('wxid_test', 'old')
    service.adapter.archive_session = AsyncMock()
    service.active_user = 'other'
    other = service.active_task = asyncio.create_task(asyncio.Event().wait())
    service.enqueue(event(service, content='/new'))
    await asyncio.wait_for(service.reset_tasks['wxid_test'], 1)
    assert not other.done()
    other.cancel()
    await asyncio.gather(other, return_exceptions=True)
    await asyncio.wait_for(asyncio.gather(*service.running_tasks), 1)


async def test_daily_reset_keeps_pending_messages_cutoff_and_date(daily):
    briefing, history, adapter = daily
    history.append('received', event_id='pending-before-reset')
    pending = history.path.read_bytes()
    briefing.state.update(session_id='old', cutoff='unchanged', last_attempt_date='2026-12-04')
    adapter.archive_session = AsyncMock()
    await briefing.reset_session()
    adapter.archive_session.assert_awaited_once_with('old')
    assert 'session_id' not in briefing.state
    assert briefing.state['cutoff'] == 'unchanged'
    assert history.path.read_bytes() == pending
    assert briefing.state['last_attempt_date'] == '2026-12-04'


def test_removing_source_archives_saved_and_pinned_threads(config, monkeypatch):
    path, data = config
    data['sources'].append(dict(conversation='wxid_keep', label='保留'))
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    control = PanelControl(path)
    from agent_bridge.relay.sessions import Sessions
    sessions = Sessions(control.settings().state_dir / 'sessions.json', 'test-account')
    sessions.bind('wxid_test', 'retired'); sessions.bind('wxid_keep', 'keep')
    archived = []
    monkeypatch.setattr(control, 'archive_sessions', lambda ids: archived.extend(ids))
    data['sources'] = data['sources'][1:]
    control.save(data)
    assert archived == ['retired']
    assert control.bindings() == {'wxid_keep': 'keep'}


async def test_restart_restores_bound_thread_on_reset_client_without_sending(service):
    user = 'ilink:peer'
    service.sources[user] = Source(user, 'iLink')
    service.sources['wecom:unused'] = Source('wecom:unused', '未对话')
    service.sessions.bind(user, 'old')
    service.injected_adapter = None
    adapter = service.adapter_for(user)
    client = SimpleNamespace(thread_resume=AsyncMock(return_value=SimpleNamespace(id='old')),
                             thread_archive=AsyncMock(), thread_start=AsyncMock())
    adapter._client = client
    await service.restore_bound_sessions()
    assert list(service.source_adapters) == [user]
    assert service.sessions.get(user) == 'old' and 'old' in adapter._threads
    client.thread_resume.assert_awaited_once()
    assert client.thread_resume.await_args.args == ('old',)
    assert client.thread_resume.await_args.kwargs['include_turns'] is False
    assert not service.bot.calls and not client.thread_start.called
    assert await service.reset_conversation(('reset', user, {'origin': 'ilink'}), notify=False)
    client.thread_archive.assert_awaited_once_with('old')
    assert user not in service.sessions.bindings and 'old' not in adapter._threads


async def test_restore_leaves_archived_and_busy_threads_alone_and_continues(service, caplog):
    service.injected_adapter = None
    for name, reason in [('archived', 'session old is archived'), ('busy', 'already has an active writer')]:
        user = 'ilink:' + name
        service.sources[user] = Source(user, name)
        service.sessions.bind(user, name)
        service.adapter_for(user)._client = SimpleNamespace(
            thread_resume=AsyncMock(side_effect=RuntimeError(reason)), thread_unarchive=AsyncMock())
    service.daily = SimpleNamespace(state={'session_id': 'report'}, adapter=SimpleNamespace(resume_session=AsyncMock()))
    before = service.sessions.bindings.copy()
    await service.restore_bound_sessions()
    assert before == service.sessions.bindings and 'active writer' in caplog.text
    assert 'session=archived' not in caplog.text
    for adapter in service.source_adapters.values():
        adapter._client.thread_unarchive.assert_not_awaited()
        assert not adapter._threads
    service.daily.adapter.resume_session.assert_awaited_once()
    assert service.daily.adapter.resume_session.await_args.args[0].native_session_id == 'report'
    assert service.daily.adapter.resume_session.await_args.kwargs == {'unarchive': False}
    assert not service.bot.calls


async def test_adapter_archive_evicts_cached_thread():
    adapter = CodexAdapter()
    adapter._client = SimpleNamespace(thread_archive=AsyncMock())
    adapter._threads['old'] = object()
    adapter._thread_models['old'] = None
    await adapter.archive_session('old')
    adapter._client.thread_archive.assert_awaited_once_with('old')
    assert not adapter._threads and not adapter._thread_models


async def test_startup_archives_retired_bindings_from_manual_config_changes(service):
    service.sessions.bind('wxid_test', 'old')
    service.sessions.bind('removed', 'retired')
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], session_id='new')
    service.adapter.archive_session = AsyncMock()
    await service.reconcile_sessions()
    assert service.sessions.bindings == {'wxid_test': 'new'}
    assert {call.args[0] for call in service.adapter.archive_session.await_args_list} == {'old', 'retired'}


@pytest.mark.parametrize('already_archived', [True, False])
async def test_archive_only_accepts_missing_rollout_if_archive_is_confirmed(already_archived):
    adapter = CodexAdapter()
    adapter._client = SimpleNamespace(
        thread_archive=AsyncMock(side_effect=RuntimeError('no rollout found for thread id')),
        thread_list=AsyncMock(return_value=SimpleNamespace(
            data=[SimpleNamespace(id='old')] if already_archived else [], next_cursor=None)))
    if already_archived:
        await adapter.archive_session('old')
    else:
        with pytest.raises(RuntimeError): await adapter.archive_session('old')


def test_short_default_prompt_alias_is_single_pass():
    assert effective_instructions('默认', '前<role.private>后') == '前默认后'
    assert effective_instructions('默认', '<DF> / <role.private> / <role.default>') == '<DF> / 默认 / 默认'
    assert effective_instructions('原样<DF>与\\路径', '<role.default>') == '原样<DF>与\\路径'


async def test_daily_reset_archive_failure_preserves_summary_range(daily, caplog):
    briefing, history, adapter = daily
    history.append('received', event_id='pending-before-reset')
    pending = history.path.read_bytes()
    briefing.state.update(session_id='old', cutoff='unchanged')
    adapter.archive_session = AsyncMock(side_effect=RuntimeError('already has an active writer'))
    assert await briefing.reset_session() == ['old']
    assert 'session_id' not in briefing.state
    assert briefing.state['cutoff'] == 'unchanged'
    assert history.path.read_bytes() == pending
    assert 'active writer' in caplog.text
