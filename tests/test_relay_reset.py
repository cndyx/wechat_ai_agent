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
from tests.helpers import configure, event, frame, raw, panel_window


@pytest.mark.parametrize('override,expected', [('', '默认'), ('  ', '默认'),
    ('专属', '专属'), ('前\n<default promot>\n后', '前\n默认\n后')])
def test_effective_prompt(override, expected):
    assert effective_instructions('默认', override) == expected


def test_source_prompt_uses_separate_adapter(service):
    service.injected_adapter = None
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], instructions='<default promot>\n精简')
    chosen = service.adapter_for('wxid_test')
    assert chosen.settings.base_instructions.startswith(service.settings.prompt_for('wxid_test', '<default promot>\n精简'))
    assert chosen is service.adapter_for('wxid_test')
    service.sources['other'] = Source('other', '其他')
    assert service.adapter_for('other').settings.base_instructions.startswith(service.settings.prompt_for('other'))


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
    assert service.sessions.get('wxid_test') is None
    assert service.sessions.get('other') == 'keep'
    assert not service.group_context and not service.group_deadlines
    assert load(path).sources[0].session_id is None
    assert not service.adapter.calls
    await service.handle(event(service, content='新问题', local_id=2))
    assert service.adapter.created == ['wxid_test']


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
    assert service.sessions.get('wxid_test') is None
    assert service.sessions.get('other') == 'keep'
    assert load(path).sources[0].session_id is None
    assert '已重置' in service.bot.calls[-1][1]
    assert '未能归档' in service.bot.calls[-1][1]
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


async def test_wecom_quoted_new_with_mention_resets_original_source(service):
    await configure(service)
    service.adapter.archive_session = AsyncMock()
    service.ingest_wecom(frame(text={'content': '@机器人 /new'}))
    await service.reset_tasks['wxid_test']
    service.adapter.archive_session.assert_awaited_once_with('original-thread')
    assert service.sessions.get('wxid_test') is None


async def test_wecom_unquoted_new_resets_daily_chat(service):
    await configure(service)
    service.daily = SimpleNamespace(reset_session=AsyncMock())
    service.ingest_wecom(frame(quote=None, text={'content': '@机器人 /new'}))
    await service.reset_tasks['daily-briefing']
    service.daily.reset_session.assert_awaited_once()
    assert service.sessions.get('wxid_test') == 'original-thread'


def test_panel_roundtrip_independent_prompts(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.sources.item(0, 4).setText('<default promot>\n来源专属')
        window.daily_enabled.setChecked(True)
        window.daily_instructions.setPlainText('简报专属')
        result = window.form_data()
        assert result['sources'][0]['instructions'] == '<default promot>\n来源专属'
        assert result['daily_briefing']['instructions'] == '简报专属'
        window.populate(result)
        assert window.sources.item(0, 4).text() == '<default promot>\n来源专属'
        assert window.daily_instructions.toPlainText() == '简报专属'


async def test_new_interrupts_active_turn_and_drops_older_pending_messages(service):
    started = asyncio.Event()
    async def blocked(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    service.adapter.run = blocked
    service.adapter.archive_session = AsyncMock()
    service.active_user = 'wxid_test'
    service.active_task = asyncio.create_task(service.handle(event(service)))
    await started.wait()
    service.enqueue(event(service, content='旧的排队请求', local_id=2))
    service.pending.put_nowait(('other-event', 'other', {'kind': '文本', 'content': '保留'}))
    service.enqueue(event(service, content='/new', local_id=3))
    await service.reset_tasks['wxid_test']
    assert service.active_task.cancelled()
    service.adapter.archive_session.assert_awaited_once_with('test-thread')
    assert service.pending.qsize() == 1
    assert service.pending.get_nowait()[1] == 'other'
    assert len(service.bot.calls) == 1


async def test_reset_does_not_wait_for_other_conversation(service):
    service.sessions.bind('wxid_test', 'old')
    service.adapter.archive_session = AsyncMock()
    service.active_user = 'other'
    service.active_task = asyncio.create_task(asyncio.Event().wait())
    service.enqueue(event(service, content='/new'))
    await asyncio.wait_for(service.reset_tasks['wxid_test'], 1)
    assert not service.active_task.done()
    service.active_task.cancel()
    await asyncio.gather(service.active_task, return_exceptions=True)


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
    assert effective_instructions('默认', '前<DP>后') == '前默认后'
    assert effective_instructions('默认', '<DF> / <DP> / <default promot>') == '<DF> / 默认 / 默认'
    assert effective_instructions('原样<DF>与\\路径', '<default promot>') == '原样<DF>与\\路径'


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
