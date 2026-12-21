"""Generate a report from pending messages, then consume only that batch."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from uuid import uuid4

from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage
from .backend import make_adapter
from .cc import split_copies
from .history import CHINA, consume_snapshot, discard_before, now_text, snapshot, write_json
from .messages import NO_REPLY

log = logging.getLogger(__name__)


class DailyBriefing:
    def __init__(self, settings, adapter=None, *, server=None):
        self.settings = settings
        self.options = settings.daily_briefing
        self.directory = settings.state_dir / 'briefings'
        self.path = self.directory / 'state.json'
        self.current_native = None
        self.request_path = self.directory / 'request'
        self.state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        self.adapter = adapter or make_adapter(
            settings, settings.prompt_for('daily-briefing', self.options.instructions), server=server, title='每日简报')

    async def reset_session(self):
        native_id = self.current_native or self.state.get("session_id")
        archive_failed = []
        if native_id:
            try:
                await asyncio.wait_for(self.adapter.archive_session(native_id), 60)
            except Exception as exc:
                archive_failed.append(native_id)
                log.warning('Daily session archive failed during reset: session=%s type=%s detail=%s',
                            native_id, type(exc).__name__, str(exc))
        self.current_native = None
        if self.state.get("status") == "正在生成":
            self.state["status"] = "已重置对话，范围未推进"
        self.state.pop("session_id", None)
        self.save()
        return archive_failed

    def save(self):
        write_json(self.path, self.state)

    def initialize(self, recorded_since):
        if 'cursors' in self.state:
            local = self.settings.state_dir / 'messages.jsonl'
            if self.state.get('cutoff') and str(local.resolve()) in self.state['cursors']:
                discard_before(local, self.state['cutoff'])
            self.state.pop('cursors')
            self.state.pop('range_file', None)
            self.save()
        if self.state.get('status') == '正在生成':
            self.state['status'] = '上次生成被中断，范围未推进'
            self.save()
        if 'start' not in self.state:
            self.state['start'] = self.options.start_at or recorded_since
            self.save()

    def due(self, now=None):
        if self.request_path.exists():
            return True
        now = now or datetime.now(CHINA)
        return bool(self.options.time and now.strftime('%H:%M') >= self.options.time
                    and self.state.get('last_attempt_date') != now.date().isoformat())

    async def run_request(self, prompt, run_id):
        native_id = self.state.get('session_id')
        if native_id:
            native = NativeSession('daily-briefing', 'daily-briefing', self.settings.backend, native_id,
                str(self.settings.working_directory), model=self.settings.active_model)
        else:
            if self.current_native:
                await asyncio.wait_for(self.adapter.archive_session(self.current_native), 60)
                self.current_native = None
            native = await self.adapter.create_session('daily-briefing',
                str(self.settings.working_directory))
        self.current_native = native.native_session_id
        message = UnifiedMessage('daily-briefing', self.settings.account, 'daily-briefing',
            ConversationType.PRIVATE, 'relay', run_id, prompt)
        request = AgentRequest(prompt, AgentContext('', (), message), run_id)
        result = await self.adapter.run(native, request)
        self.state['session_id'] = native.native_session_id
        self.save()
        return result

    async def generate(self):
        self.request_path.unlink(missing_ok=True)
        cutoff = now_text()
        run_id = uuid4().hex[:12]
        directory = self.directory / (datetime.now(CHINA).strftime('%Y%m%d-%H%M%S') + '-' + run_id)
        range_file = directory / 'range.json'
        self.state.update(last_attempt_date=datetime.now(CHINA).date().isoformat(), status='正在生成', pid=os.getpid())
        self.save()
        try:
            manifest = snapshot(
                [self.settings.state_dir / 'messages.jsonl', *self.options.additional_histories],
                self.state.get('cutoff', self.state['start']), cutoff, directory)
            manifest['configured_sources'] = [dict(conversation=s.conversation, label=s.label)
                                              for s in self.settings.sources]
            write_json(range_file, manifest)
            prompt = self.settings.added('daily_request', 'daily-briefing', briefing=dict(range_file=range_file))
            result = await self.run_request(prompt, run_id)
            # The configured recipient group is fixed. Validate the actual report
            # before consuming the only copy of this batch of pending messages.
            text, _, _ = split_copies(getattr(result.final_result, 'final_response', None) or '')
            if not text or text == NO_REPLY:
                raise ValueError('Empty daily briefing')
            report = directory / 'briefing.md'
            report.write_text(text, encoding='utf-8')
            consume_snapshot(self.settings.state_dir / 'messages.jsonl', manifest)
            self.state.update(status='已生成', cutoff=cutoff, report=str(report), delivery='尚未发送')
            self.state.pop('range_file', None)
            self.save()
            return run_id, text
        except Exception:
            self.state['status'] = '生成失败，范围未推进'
            self.save()
            raise
        finally:
            for path in directory.glob('messages-*.jsonl'):
                path.unlink(missing_ok=True)
            range_file.unlink(missing_ok=True)

    def start_delivery(self):
        self.state.update(status='已提交推送', delivery='正在发送')
        self.save()

    def delivered(self, status):
        self.state['delivery'] = status
        self.save()
