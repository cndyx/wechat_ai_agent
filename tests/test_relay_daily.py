import asyncio
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agent_bridge.models import ProviderRun
from agent_bridge.relay.daily import DailyBriefing
from agent_bridge.relay.history import CHINA, MessageHistory, now_text, snapshot
from agent_bridge.relay.service import Service
from agent_bridge.relay.sessions import Sessions
from agent_bridge.relay.settings import load
from tests.helpers import Adapter, frame, panel_window


async def test_dedicated_session_and_incremental_frozen_range(daily):
    briefing, history, adapter = daily
    history.append('received', event_id='first', content='完整正文' * 1001)
    real_run = adapter.run
    async def arrive_during_run(native, request):
        history.append('received', event_id='second', content='生成过程中收到')
        return await real_run(native, request)
    adapter.run = arrive_during_run
    _, text = await briefing.generate()
    assert text == '简报正文'
    briefing.start_delivery()
    assert adapter.created == ['daily-briefing']
    manifest = json.loads(Path(briefing.state['range_file']).read_text(encoding='utf-8'))
    first = Path(manifest['sources'][0]['file']).read_text(encoding='utf-8')
    assert '完整正文' * 1001 in first and 'second' not in first
    previous_cutoff = briefing.state['cutoff']
    # Reopen persisted state: no new thread and no repeated prior messages.
    resumed = DailyBriefing(briefing.settings, adapter)
    adapter.run = real_run
    await resumed.generate()
    manifest = json.loads(Path(resumed.state['range_file']).read_text(encoding='utf-8'))
    second = Path(manifest['sources'][0]['file']).read_text(encoding='utf-8')
    assert 'second' in second and 'first' not in second
    assert manifest['start'] == previous_cutoff and adapter.created == ['daily-briefing']
    assert str(Path(briefing.state['range_file'])) in adapter.calls[0][1].prompt


@pytest.mark.parametrize('response', ['未能读取登记表', '未按约定返回标记'])
async def test_incomplete_consumed_on_push_without_auto_retry(daily, response):
    briefing, history, adapter = daily
    history.append('received', content='业务消息')
    async def run(*args):
        return ProviderRun((), SimpleNamespace(final_response=response), 'test-thread')
    adapter.run = run
    await briefing.generate()
    assert 'cutoff' not in briefing.state
    briefing.start_delivery()
    assert briefing.state['cutoff'] and briefing.state['cursors']
    assert not briefing.due()
    briefing.request_path.touch()
    assert briefing.due()  # Explicit manual retry remains possible.


async def test_exception_keeps_successful_range(daily):
    briefing, _, adapter = daily
    await briefing.generate()
    briefing.start_delivery()
    cutoff, cursors = briefing.state['cutoff'], briefing.state['cursors'].copy()
    async def fail(*args):
        raise TimeoutError('provider failure')
    adapter.run = fail
    with pytest.raises(TimeoutError):
        await briefing.generate()
    assert briefing.state['cutoff'] == cutoff and briefing.state['cursors'] == cursors
    assert briefing.state['status'] == '生成失败，范围未推进'


def test_all_sources_and_missing_journal_are_explicit(tmp_path):
    one, two = MessageHistory(tmp_path / 'a.jsonl', 'a'), MessageHistory(tmp_path / 'b.jsonl', 'b')
    one.append('received', conversation='one', content='A')
    two.append('received', conversation='two', content='B')
    manifest, cursors = snapshot([one.path, two.path, tmp_path / 'missing'], {},
        '2020-01-01T00:00:00+08:00', now_text(), tmp_path / 'snapshot')
    assert {s['account'] for s in manifest['sources']} == {'a', 'b'}
    assert len(cursors) == 2 and manifest['read_errors']
    assert any('之前正文不可读取' in gap for gap in manifest['gaps'])
    assert any('missing' in gap for gap in manifest['gaps'])


async def test_missing_history_does_not_block_consuming_range(daily):
    briefing, _, _ = daily
    briefing.options = replace(briefing.options, additional_histories=(briefing.directory / 'missing',))
    await briefing.generate()
    briefing.start_delivery()
    assert briefing.state['cutoff']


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


def test_interruption_does_not_advance_or_retry_today(daily):
    briefing, history, adapter = daily
    briefing.state.update(status='正在生成', last_attempt_date=datetime.now(CHINA).date().isoformat())
    briefing.save()
    restarted = DailyBriefing(briefing.settings, adapter)
    restarted.initialize(history.header['recorded_at'])
    assert restarted.state['status'] == '上次生成被中断，范围未推进'
    assert 'cutoff' not in restarted.state and not restarted.due()


async def test_unquoted_mention_uses_briefing_session_without_advancing_range(daily):
    briefing, history, adapter = daily
    briefing.state.update(session_id='briefing-thread', cutoff=history.header['recorded_at'],
        cursors={'existing': {'offset': 123}}, last_attempt_date='2026-12-02')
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


async def test_first_unquoted_request_creates_only_one_briefing_session(daily):
    briefing, _, adapter = daily
    await briefing.respond('request', dict(sender='operator', content='@机器人 你好'))
    await briefing.generate()
    assert adapter.created == ['daily-briefing']
    assert adapter.calls[0][0].native_session_id == adapter.calls[1][0].native_session_id


async def test_service_reuses_delivery_and_does_not_rollback_on_send_failure(daily):
    briefing, _, adapter = daily
    class Bot:
        async def send(self, text):
            assert text.startswith('每日简报\n任务：')
            return 'failed', 'test'
    service = Service(briefing.settings, Sessions(briefing.settings.state_dir / 'sessions.json', 'test-account'), adapter, Bot())
    service.daily = briefing
    await service.handle_daily()
    assert briefing.state['cutoff'] and briefing.state['delivery'] == 'failed'
    assert not briefing.due()


def test_settings_and_panel_roundtrip(config, monkeypatch):
    path, raw = config
    for name in ('dx-project-overview',):
        skill = path.parent / 'skills' / name / 'SKILL.md'
        skill.parent.mkdir(parents=True); skill.write_text('rules', encoding='utf-8')
    raw['sources'][0].pop('webhook_env', None)
    raw['aibot'] = dict(chat_id='target')
    raw['daily_briefing'] = dict(skills_directory=str(path.parent), time='20:00', start_at='', timeout=1800, additional_histories=[])
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    assert load(path, validate_credentials=False).daily_briefing.time == '20:00'
    with panel_window(path, monkeypatch) as window:
        window.timer.stop()
        assert window.form_data()['daily_briefing'] == {k: v for k, v in raw['daily_briefing'].items() if k not in {'start_at', 'timeout'}}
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
    briefing.state.update(session_id='briefing-thread', cutoff='2026-12-03T20:00:00+08:00',
                         cursors={'existing': {'offset': 123}})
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
    assert history.path.exists()
    await briefing.generate()
    manifest = json.loads(Path(briefing.state['range_file']).read_text(encoding='utf-8'))
    content = Path(manifest['sources'][0]['file']).read_text(encoding='utf-8')
    assert 'during-push' in content and 'before-push' not in content
