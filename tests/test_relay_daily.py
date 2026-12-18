import asyncio
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from agent_bridge.models import ProviderRun
from agent_bridge.relay.daily import DailyBriefing
from agent_bridge.relay.history import CHINA, MessageHistory, consume_snapshot, now_text, snapshot
from agent_bridge.relay.service import Service
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.settings import load
from tests.helpers import Adapter, frame, panel_window


async def test_dedicated_session_and_incremental_frozen_range(daily):
    briefing, history, adapter = daily
    history.append('received', event_id='first', content='完整正文' * 1001)
    real_run = adapter.run
    batches = []
    async def arrive_during_run(native, request):
        manifest = json.loads(Path(request.prompt.split('范围清单：')[1].strip()).read_text(encoding='utf-8'))
        batches.append((manifest, Path(manifest['sources'][0]['file']).read_text(encoding='utf-8')))
        history.append('received', event_id='second', content='生成过程中收到')
        return await real_run(native, request)
    adapter.run = arrive_during_run
    _, text = await briefing.generate()
    assert text == '简报正文'
    assert adapter.created == ['daily-briefing']
    _, first = batches[0]
    assert '完整正文' * 1001 in first and 'second' not in first
    pending = history.path.read_text(encoding='utf-8')
    assert 'second' in pending and 'first' not in pending
    assert not list(briefing.directory.rglob('messages-*.jsonl'))
    assert not list(briefing.directory.rglob('range.json'))
    assert 'range_file' not in briefing.state and 'cursors' not in briefing.state
    previous_cutoff = briefing.state['cutoff']
    briefing.start_delivery()
    assert briefing.state['cutoff'] == previous_cutoff
    assert history.path.read_text(encoding='utf-8') == pending
    # Reopen persisted state: no new thread and no repeated prior messages.
    resumed = DailyBriefing(briefing.settings, adapter)
    resumed.initialize(history.header['recorded_at'])
    async def read_next_batch(native, request):
        manifest = json.loads(Path(request.prompt.split('范围清单：')[1].strip()).read_text(encoding='utf-8'))
        batches.append((manifest, Path(manifest['sources'][0]['file']).read_text(encoding='utf-8')))
        return await real_run(native, request)
    adapter.run = read_next_batch
    await resumed.generate()
    manifest, second = batches[1]
    assert 'second' in second and 'first' not in second
    assert manifest['start'] == previous_cutoff and adapter.created == ['daily-briefing']
    assert 'second' not in history.path.read_text(encoding='utf-8')
    assert Path(resumed.state['report']).read_text(encoding='utf-8') == '简报正文'
    assert not list(briefing.directory.rglob('messages-*.jsonl'))
    assert not list(briefing.directory.rglob('range.json'))


@pytest.mark.parametrize('response', ['未能读取登记表', '未按约定返回标记'])
async def test_incomplete_report_consumed_on_generation_without_auto_retry(daily, response):
    briefing, history, adapter = daily
    history.append('received', content='业务消息')
    async def run(*args):
        return ProviderRun((), SimpleNamespace(final_response=response), 'test-thread')
    adapter.run = run
    await briefing.generate()
    assert briefing.state['cutoff'] and 'cursors' not in briefing.state
    assert '业务消息' not in history.path.read_text(encoding='utf-8')
    assert not briefing.due()
    briefing.request_path.touch()
    assert briefing.due()  # Explicit manual retry remains possible.


@pytest.mark.parametrize('empty_response', [False, True])
async def test_failed_generation_keeps_pending_and_successful_cutoff(daily, empty_response):
    briefing, history, adapter = daily
    await briefing.generate()
    cutoff = briefing.state['cutoff']
    history.append('received', event_id='before-failure', content='生成前消息')
    async def fail(*args):
        history.append('received', event_id='during-failure', content='生成中新消息')
        if empty_response:
            return ProviderRun((), SimpleNamespace(final_response=' \n '), 'test-thread')
        raise TimeoutError('provider failure')
    adapter.run = fail
    with pytest.raises(ValueError if empty_response else TimeoutError):
        await briefing.generate()
    assert briefing.state['cutoff'] == cutoff and 'cursors' not in briefing.state
    pending = history.path.read_text(encoding='utf-8')
    assert 'before-failure' in pending and 'during-failure' in pending
    assert briefing.state['status'] == '生成失败，范围未推进'


def test_all_sources_and_missing_journal_are_explicit(tmp_path):
    one, two = MessageHistory(tmp_path / 'a.jsonl', 'a'), MessageHistory(tmp_path / 'b.jsonl', 'b')
    one.append('received', conversation='one', content='A')
    two.append('received', conversation='two', content='B')
    manifest = snapshot([one.path, two.path, tmp_path / 'missing'],
        '2020-01-01T00:00:00+08:00', now_text(), tmp_path / 'snapshot')
    assert {s['account'] for s in manifest['sources']} == {'a', 'b'}
    assert manifest['records'] == 2 and manifest['read_errors']
    assert 'cursors' not in manifest
    assert all('offset' not in source for source in manifest['sources'])
    assert any('之前正文不可读取' in gap for gap in manifest['gaps'])
    assert any('missing' in gap for gap in manifest['gaps'])


def test_snapshot_consumes_only_local_copied_complete_lines(tmp_path, monkeypatch):
    clock = '2026-12-03T18:00:00+08:00'
    monkeypatch.setattr('agent_bridge.relay.history.now_text', lambda: clock)
    local = MessageHistory(tmp_path / 'local.jsonl', 'local')
    external = MessageHistory(tmp_path / 'external.jsonl', 'external')
    local.append('received', event_id='local-before-start')
    external.append('received', event_id='external-before-start')
    start = '2026-12-03T19:00:00+08:00'
    clock = '2026-12-03T20:00:00+08:00'
    local.append('received', event_id='local-in-range')
    external.append('received', event_id='external-in-range')
    external_before = external.path.read_bytes()
    manifest = snapshot([local.path, external.path], start, clock, tmp_path / 'snapshot')
    local_copy, external_copy = [Path(source['file']).read_text(encoding='utf-8') for source in manifest['sources']]
    assert 'local-before-start' in local_copy and 'local-in-range' in local_copy
    assert 'external-before-start' not in external_copy and 'external-in-range' in external_copy
    clock = '2026-12-03T21:00:00+08:00'
    local.append('received', event_id='during-generation')
    partial = b'{"type":"received","event_id":"unfinished'
    with local.path.open('ab') as file:
        file.write(partial)
    consume_snapshot(local.path, manifest)
    pending = local.path.read_bytes()
    assert b'local-before-start' not in pending and b'local-in-range' not in pending
    assert b'during-generation' in pending and pending.endswith(partial)
    assert json.loads(pending.splitlines()[0]) == local.header
    assert external.path.read_bytes() == external_before


async def test_missing_history_does_not_block_consuming_range(daily):
    briefing, history, _ = daily
    history.append('received', content='本地待总结消息')
    briefing.options = replace(briefing.options, additional_histories=(briefing.directory / 'missing',))
    await briefing.generate()
    assert briefing.state['cutoff']
    assert '本地待总结消息' not in history.path.read_text(encoding='utf-8')


async def test_normal_messages_kept_in_journal_and_context(daily):
    briefing, history, adapter = daily
    sender = SimpleNamespace()
    service = Service(briefing.settings, Sessions(briefing.settings.state_dir / 'sessions.json', 'test-account'), adapter, sender)
    service.history = history
    service.sources = {s.conversation: s for s in service.settings.sources}
    service.sources['test@chatroom'] = replace(service.sources['wxid_test'], conversation='test@chatroom', prefix='/ai')
    for index in range(55):
        event = str(index), 'test@chatroom', dict(content='长' * 1200, kind='文本', sender='employee', context_only=True)
        service.enqueue(event)
        await service.handle(service.pending.get_nowait())
    lines = [json.loads(s) for s in history.path.read_text(encoding='utf-8').splitlines()]
    records = [r for r in lines if r['type'] == 'received']
    assert len(records) == 55 and all(len(r['data']['content']) == 1200 for r in records)
    assert len(service.group_context['test@chatroom']) == 55


def test_beijing_schedule_once_per_day_and_manual_only(daily):
    briefing, _, _ = daily
    assert not briefing.due(datetime(2026, 12, 3, 19, 59, tzinfo=CHINA))
    assert briefing.due(datetime(2026, 12, 3, 20, 0, tzinfo=CHINA))
    briefing.state['last_attempt_date'] = '2026-12-03'
    assert not briefing.due(datetime(2026, 12, 3, 23, 0, tzinfo=CHINA))
    assert briefing.due(datetime(2026, 12, 4, 20, 0, tzinfo=CHINA))
    briefing.options = replace(briefing.options, time='')
    assert not briefing.due(datetime(2026, 12, 4, 20, 0, tzinfo=CHINA))


async def test_interruption_keeps_pending_without_advancing_or_retrying_today(daily):
    briefing, history, adapter = daily
    history.append('received', event_id='before-cancel')
    started = asyncio.Event()
    async def blocked(*args):
        history.append('received', event_id='during-cancel')
        started.set()
        await asyncio.Event().wait()
    adapter.run = blocked
    task = asyncio.create_task(briefing.generate())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    restarted = DailyBriefing(briefing.settings, adapter)
    restarted.initialize(history.header['recorded_at'])
    assert restarted.state['status'] == '上次生成被中断，范围未推进'
    assert 'cutoff' not in restarted.state and not restarted.due()
    pending = history.path.read_text(encoding='utf-8')
    assert 'before-cancel' in pending and 'during-cancel' in pending


@pytest.mark.parametrize('local_was_consumed', [True, False])
def test_legacy_cursors_migrate_once_using_cutoff(daily, monkeypatch, local_was_consumed):
    briefing, history, adapter = daily
    clock = '2026-12-03T18:00:00+08:00'
    monkeypatch.setattr('agent_bridge.relay.history.now_text', lambda: clock)
    history.append('received', event_id='already-summarized')
    cutoff = '2026-12-03T19:00:00+08:00'
    clock = '2026-12-03T20:00:00+08:00'
    history.append('received', event_id='still-pending')
    cursors = {str(history.path.resolve()): {'offset': 123}} if local_was_consumed else {}
    briefing.state.update(cutoff=cutoff, cursors=cursors, range_file='old-range.json')
    briefing.save()
    restarted = DailyBriefing(briefing.settings, adapter)
    restarted.initialize(history.header['recorded_at'])
    pending = history.path.read_text(encoding='utf-8')
    assert ('already-summarized' not in pending) == local_was_consumed
    assert 'still-pending' in pending
    assert 'cursors' not in restarted.state and 'range_file' not in restarted.state
    clock = '2026-12-03T18:00:00+08:00'
    history.append('received', event_id='later-import-with-old-time')
    restarted = DailyBriefing(briefing.settings, adapter)
    restarted.initialize(history.header['recorded_at'])
    assert 'later-import-with-old-time' in history.path.read_text(encoding='utf-8')


async def test_unquoted_mention_uses_briefing_session_without_advancing_range(daily):
    briefing, history, adapter = daily
    briefing.state.update(session_id='briefing-thread', cutoff=history.header['recorded_at'],
        last_attempt_date='2026-12-02')
    history.append('received', event_id='pending-before-followup')
    briefing.save()
    before = dict(briefing.state)
    sent = []
    class Bot:
        async def send(self, text):
            sent.append(text)
            return 'sent', None
    service = Service(briefing.settings, Sessions(briefing.settings.state_dir / 'sessions.json', 'test-account'), Adapter(), Bot())
    service.daily, service.history = briefing, history
    incoming = frame(chatid='target', quote=None)
    service.ingest_wecom(incoming)
    service.ingest_wecom(incoming)
    assert service.pending.qsize() == 1
    await service.handle(await service.next_event())
    assert adapter.calls[0][0].native_session_id == 'briefing-thread'
    assert '请把结论压缩成一句话' in adapter.calls[0][1].prompt
    assert not service.adapter.calls and not adapter.created
    assert briefing.state == before
    assert len(sent) == 1 and sent[0].startswith('每日简报助手\n任务：')
    records = history.path.read_text(encoding='utf-8')
    assert 'received' in records and 'reply' in records and 'delivery' in records
    assert 'pending-before-followup' in records


async def test_first_unquoted_request_creates_only_one_briefing_session(daily):
    briefing, _, adapter = daily
    await briefing.respond('request', dict(sender='operator', content='@机器人 你好'))
    await briefing.generate()
    assert adapter.created == ['daily-briefing']
    assert adapter.calls[0][0].native_session_id == adapter.calls[1][0].native_session_id


async def test_opencode_daily_uses_configured_model_and_shared_server(daily, monkeypatch):
    briefing, _, adapter = daily
    settings = replace(briefing.settings, backend='opencode', opencode_model='example/model')
    factory, server = Mock(return_value=adapter), object()
    monkeypatch.setattr('agent_bridge.relay.daily.make_adapter', factory)
    briefing.state['session_id'] = 'ses_daily'
    briefing.save()

    resumed = DailyBriefing(settings, server=server)
    factory.assert_called_once_with(settings, settings.prompt_for('daily-briefing'), server=server, title='每日简报')
    assert (await resumed.generate())[1] == '简报正文'
    assert await resumed.respond('followup', dict(sender='operator', content='核对这项')) == '简报正文'
    assert not adapter.created
    for native, _ in adapter.calls:
        assert (native.provider, native.model, native.native_session_id) == ('opencode', 'example/model', 'ses_daily')


async def test_service_reuses_delivery_and_does_not_rollback_on_send_failure(daily):
    briefing, history, adapter = daily
    history.append('received', event_id='before-failed-delivery')
    class Bot:
        async def send(self, text):
            assert text.startswith('每日简报\n任务：')
            return 'failed', 'test'
    service = Service(briefing.settings, Sessions(briefing.settings.state_dir / 'sessions.json', 'test-account'), adapter, Bot())
    service.daily = briefing
    await service.handle_daily()
    assert briefing.state['cutoff'] and briefing.state['delivery'] == 'failed'
    assert 'before-failed-delivery' not in history.path.read_text(encoding='utf-8')
    assert 'cursors' not in briefing.state
    assert not briefing.due()


def test_settings_and_panel_roundtrip(config, monkeypatch):
    path, raw = config
    raw['sources'][0].pop('webhook_env', None)
    raw['aibot'] = dict(chat_id='target')
    raw['daily_briefing'] = dict(time='20:00', start_at='', timeout=1800, additional_histories=[])
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    assert load(path, validate_credentials=False).daily_briefing.time == '20:00'
    raw['daily_briefing']['skills_directory'] = str(path.parent / 'removed-skills')
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    settings = load(path, validate_credentials=False)
    assert not hasattr(settings.daily_briefing, 'skills_directory')
    with panel_window(path, monkeypatch) as window:
        window.timer.stop()
        assert window.form_data()['daily_briefing'] == {k: v for k, v in raw['daily_briefing'].items() if k not in {'start_at', 'timeout', 'skills_directory'}}
        assert not hasattr(window, 'daily_skills')
        window.daily_time.setText('21:15')
        assert window.form_data()['daily_briefing']['time'] == '21:15'
        window.daily_enabled.setChecked(False)
        assert 'daily_briefing' not in window.form_data()
    raw['daily_briefing']['time'] = '25:00'
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    with pytest.raises(ValueError):
        load(path, validate_credentials=False)


@pytest.mark.parametrize('title', ['每日简报', '每日简报（未完成）', '每日简报助手'])
async def test_quoted_briefing_reuses_thread_and_preserves_range(daily, title):
    from unittest.mock import AsyncMock
    briefing, history, adapter = daily
    briefing.state.update(session_id='briefing-thread', cutoff='2026-12-03T20:00:00+08:00')
    history.append('received', event_id='pending-before-followup')
    pending = history.path.read_bytes()
    before = dict(briefing.state)
    service = Service(briefing.settings, Sessions(briefing.settings.state_dir / 'sessions.json', 'test-account'), Adapter())
    service.daily = briefing
    service.deliver = AsyncMock(return_value='sent')
    quoted = title + '\n任务：36d8bf3ebaba\n订单核查未完成'
    message = frame(chatid='target', quote={'msgtype':'text', 'text':{'content':quoted}})
    service.ingest_wecom(message); service.ingest_wecom(message)
    assert service.pending.qsize()==1
    await service.handle(await service.next_event())
    assert adapter.calls[-1][0].native_session_id=='briefing-thread'
    assert quoted.replace('\n', r'\n') in adapter.calls[-1][1].prompt
    assert '请把结论压缩成一句话' in adapter.calls[-1][1].prompt
    assert briefing.state==before and not service.adapter.calls
    assert history.path.read_bytes() == pending
    service.deliver.assert_awaited_once()


async def test_daily_model_run_has_no_task_deadline(daily, monkeypatch):
    briefing, _, adapter = daily
    original = adapter.run
    async def slow(*args, **kwargs):
        await asyncio.sleep(0.02)
        return await original(*args, **kwargs)
    adapter.run = slow
    async def no_deadline(*args, **kwargs):
        args[0].close()
        raise AssertionError('model task must not use wait_for')
    monkeypatch.setattr('agent_bridge.relay.daily.asyncio.wait_for', no_deadline)
    _, text = await briefing.generate()
    assert text == '简报正文'


async def test_push_exception_still_consumes_range_and_preserves_new_messages(daily):
    briefing, history, adapter = daily
    history.append('received', event_id='before-push', content='旧消息')
    class Bot:
        async def send(self, text):
            history.append('received', event_id='during-push', content='新消息')
            raise ConnectionError('send failed')
    service = Service(briefing.settings, Sessions(briefing.settings.state_dir / 'sessions.json', 'test-account'), adapter, Bot())
    service.daily = briefing
    await service.handle_daily()
    assert briefing.state['cutoff'] and briefing.state['delivery'] == 'unknown'
    pending = history.path.read_text(encoding='utf-8')
    assert 'during-push' in pending and 'before-push' not in pending
    real_run = adapter.run
    async def check_next_batch(native, request):
        manifest = json.loads(Path(request.prompt.split('范围清单：')[1].strip()).read_text(encoding='utf-8'))
        content = Path(manifest['sources'][0]['file']).read_text(encoding='utf-8')
        assert 'during-push' in content and 'before-push' not in content
        return await real_run(native, request)
    adapter.run = check_next_batch
    await briefing.generate()
    assert 'during-push' not in history.path.read_text(encoding='utf-8')
