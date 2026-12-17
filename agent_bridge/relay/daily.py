"""Generate a report from pending messages, then consume only that batch."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from uuid import uuid4

from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage
from agent_bridge.parsers.codex import CodexParser
from .accounts import Accounts
from .history import CHINA, consume_snapshot, discard_before, now_text, snapshot, write_json

log = logging.getLogger(__name__)




class DailyBriefing:
    def __init__(self, settings, adapter=None, progress_sender=None):
        self.progress_sender = progress_sender
        self.settings = settings
        self.options = settings.daily_briefing
        self.directory = settings.state_dir / 'briefings'
        self.path = self.directory / 'state.json'
        self.current_native = None
        self.request_path = self.directory / 'request'
        self.state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        self.adapter = adapter or CodexAdapter(CodexAdapterSettings(model=settings.model, project_id=settings.codex_project_id,
            sandbox='full-access', approval_mode='never', base_instructions=settings.prompt_for('daily-briefing', self.options.instructions)))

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

    async def run_request(self, prompt, run_id, sender, transport, *, forward_progress=True):
        native_id = self.state.get('session_id')
        if native_id:
            native = NativeSession('daily-briefing', 'daily-briefing', 'codex', native_id,
                str(self.settings.working_directory), model=self.settings.model)
        else:
            if self.current_native:
                await asyncio.wait_for(self.adapter.archive_session(self.current_native), 60)
                self.current_native = None
            native = await self.adapter.create_session('daily-briefing',
                str(self.settings.working_directory))
        self.current_native = native.native_session_id
        message = UnifiedMessage('daily-briefing', self.settings.account, 'daily-briefing',
            ConversationType.PRIVATE, sender, run_id, prompt)
        request = AgentRequest(prompt, AgentContext('', (), message), run_id,
            transport_instructions=transport)
        from .progress import Progress
        progress = Progress(lambda text: self.progress_sender(text, run_id))
        try:
            kwargs = {'on_progress': progress.update} if forward_progress and self.progress_sender else {}
            result = await self.adapter.run(native, request, **kwargs)
        finally:
            await progress.close()
        self.state['session_id'] = native.native_session_id
        self.save()
        return result

    async def respond(self, event_id, data):
        content = data['content']
        if data.get('quoted'):
            content = (self.settings.added('wecom_followup', 'daily-briefing') + '\n'
                       + json.dumps({'引用回复': data['quoted'], '本次明确要求': content}, ensure_ascii=False))
        identity = Accounts(self.settings.accounts_file).identity('wecom:' + data['sender'], data.get('sender_name', ''))
        content = '【Bridge 本次发送者】\n' + json.dumps(identity, ensure_ascii=False) + '\n' + content
        prompt = (f'最近简报：{self.state.get("report", "尚未生成")}\n'
            f'本 bridge 待总结消息：{self.settings.state_dir / "messages.jsonl"}\n'
            f'其他 bridge 消息记录：{json.dumps([str(p) for p in self.options.additional_histories], ensure_ascii=False)}\n'
            '本次请求：\n' + content)
        result = await self.run_request(prompt, event_id, data['sender'],
            self.settings.added('daily_chat', 'daily-briefing'))
        return CodexParser().parse_final(result).text.strip()

    async def generate(self):
        self.request_path.unlink(missing_ok=True)
        cutoff = now_text()
        run_id = uuid4().hex[:12]
        directory = self.directory / (datetime.now(CHINA).strftime('%Y%m%d-%H%M%S') + '-' + run_id)
        self.state.update(last_attempt_date=datetime.now(CHINA).date().isoformat(), status='正在生成', pid=os.getpid())
        self.save()
        try:
            manifest = snapshot(
                [self.settings.state_dir / 'messages.jsonl', *self.options.additional_histories],
                self.state.get('cutoff', self.state['start']), cutoff, directory)
            manifest['configured_sources'] = [dict(conversation=s.conversation, label=s.label)
                                              for s in self.settings.sources]
            write_json(directory / 'range.json', manifest)
            prompt = (
                self.settings.added('daily_request', 'daily-briefing') + '\n' +
                '本轮先读取角色提示词指定的当前业务技能，按其中的每日总结流程执行。\n' +
                f'范围清单：{directory / "range.json"}\n'
            )
            result = await self.run_request(prompt, run_id, 'relay', '', forward_progress=False)
            if not (getattr(result.final_result, 'final_response', None) or '').strip():
                raise ValueError('Empty daily briefing')
            text = CodexParser().parse_final(result).text.strip()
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
            (directory / 'range.json').unlink(missing_ok=True)

    def start_delivery(self):
        self.state.update(status='已提交推送', delivery='正在发送')
        self.save()

    def delivered(self, status):
        self.state['delivery'] = status
        self.save()
