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
from tests.test_relay import config, service, event, raw
from tests.test_relay_daily import daily
from tests.test_relay_followup import configure, frame


@pytest.mark.parametrize('override,expected', [('', '默认'), ('  ', '默认'),
    ('专属', '专属'), ('前\n<default promot>\n后', '前\n默认\n后')])
def test_effective_prompt(override, expected):
    assert effective_instructions('默认', override) == expected


def test_source_prompt_uses_separate_adapter(service):
    service.injected_adapter = None
    service.sources['wxid_test'] = replace(service.sources['wxid_test'], instructions='<default promot>\n精简')
    chosen = service.adapter_for('wxid_test')
    assert chosen.settings.base_instructions == service.settings.private_instructions + '\n精简'
    assert chosen is service.adapter_for('wxid_test')
    service.sources['other'] = Source('other', '其他')
    assert service.adapter_for('other').settings.base_instructions == service.settings.private_instructions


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
    service.last_send = None
    await service.handle(event(service, content='新问题', local_id=2))
    assert service.adapter.created == ['wxid_test']


async def test_archive_failure_keeps_binding(service):
    service.sessions.bind('wxid_test', 'old')
    service.adapter.archive_session = AsyncMock(side_effect=RuntimeError('offline'))
    await service.handle(event(service, content='/new'))
    assert service.sessions.get('wxid_test') == 'old'
    assert '重置未完成' in service.sender.calls[-1][1]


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
    from PySide6.QtWidgets import QApplication
    from agent_bridge.relay.panel import RelayPanel
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(config[0])
    try:
        window.sources.item(0, 6).setText('<default promot>\n来源专属')
        window.daily_enabled.setChecked(True)
        window.daily_instructions.setPlainText('简报专属')
        result = window.form_data()
        assert result['sources'][0]['instructions'] == '<default promot>\n来源专属'
        assert result['daily_briefing']['instructions'] == '简报专属'
        window.populate(result)
        assert window.sources.item(0, 6).text() == '<default promot>\n来源专属'
        assert window.daily_instructions.toPlainText() == '简报专属'
    finally:
        window.dirty = False; window.close()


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
    assert len(service.sender.calls) == 1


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


async def test_daily_reset_keeps_summary_cursor_and_date(daily):
    briefing, _, adapter = daily
    briefing.state.update(session_id='old', cutoff='unchanged', cursors={'file': 123}, last_attempt_date='2026-12-04')
    adapter.archive_session = AsyncMock()
    await briefing.reset_session()
    adapter.archive_session.assert_awaited_once_with('old')
    assert 'session_id' not in briefing.state
    assert briefing.state['cutoff'] == 'unchanged' and briefing.state['cursors'] == {'file': 123}
    assert briefing.state['last_attempt_date'] == '2026-12-04'


def test_removing_source_archives_saved_and_pinned_threads(config, monkeypatch):
    path, data = config
    data['sources'].append(dict(conversation='wxid_keep', label='保留', webhook_env='TEST_WEBHOOK'))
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
