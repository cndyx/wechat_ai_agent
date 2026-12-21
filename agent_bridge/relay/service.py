from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections import deque
from contextlib import suppress
from dataclasses import replace
from itertools import groupby
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from .backend import make_adapter, reply_text, reset_backend
from agent_bridge.agents.codex_cli import resolve_codex_cli
from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage, Attachment

from .settings import Settings, Source, is_group
from .accounts import Accounts, session_instructions, source_identity
from .sessions import Sessions
from .text import split_text, channel_text, output_files
from .history import MessageHistory
from .ilink import attachment_kind
from .generated_images import generated_images
from .cc import named_targets, source_location, split_copies
from .messages import NO_REPLY

log = logging.getLogger(__name__)
IMAGE_QUALITY = {'[缩略图]': 1, '[图片]': 2, '[原图]': 3}
GROUP_IDLE_SECONDS = 180
ATTACHMENT_REMINDER_SECONDS = 10


def resolve_sources(db, sources: tuple[Source, ...]) -> dict[str, Source]:
    resolved = {}
    for source in sources:
        if source.conversation.startswith(("wxid_", "ilink:", "wecom:")) or source.conversation.endswith("@chatroom"):
            identifier = source.conversation
        else:
            matches = [c for c in db.search_contact(source.conversation)
                       if source.conversation in (c.get("username"), c.get("nick_name"), c.get("remark"))]
            if len(matches) != 1:
                raise ValueError("Allowlisted contact must resolve to exactly one identity")
            identifier = matches[0]["username"]
        if identifier in resolved:
            raise ValueError("Multiple sources resolve to the same identity")
        if identifier.endswith("@chatroom") and not source.prefix:
            raise ValueError("Resolved groups require a trigger prefix")
        resolved[identifier] = source
    return resolved


def accept(raw: dict, sources: dict[str, Source], self_id: str, account: str):
    user = str(raw.get("username", ""))
    source = sources.get(user)
    sender = str(raw.get("sender_username") or "")
    if not source or not sender or sender == self_id or raw.get("is_self"):
        return None
    kind = str(raw.get("type", ""))
    if kind not in {"文本", "图片", "文件", "文件/链接/卡片", "位置", "视频", "语音"}:
        return None
    content = str(raw.get("content", ""))
    if sender and content.startswith(sender + ":\n"):
        content = content[len(sender) + 2:]
    if kind == "文本" and content.strip() == "/new":
        context_only = False
    elif source.prefix:
        if not content.startswith(source.prefix):
            if not user.endswith("@chatroom"):
                return None
            context_only = True
        else:
            context_only = False
            content = content[len(source.prefix):].lstrip()
    else:
        context_only = False
    if not raw.get("sort_seq") or raw.get("local_id") is None:
        raise ValueError("Message identity missing")
    identity = [account, user, str(raw.get("shard", "")), str(raw["local_id"]), str(raw["sort_seq"])]
    event_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    data = {"content": content, "kind": kind, "sender": sender}
    for key in ('create_time', 'sender_name'):
        if raw.get(key) is not None:
            data[key] = raw[key]
    if kind != "文本":
        data.update(local_id=raw['local_id'], shard=raw.get('shard'))
    if context_only:
        data["context_only"] = True
    return event_id, user, data


class Service:
    def __init__(self, settings: Settings, sessions: Sessions, adapter=None, sender=None):
        self.settings, self.sessions = settings, sessions
        self.adapter = adapter or make_adapter(settings, settings.prompt_for('daily-briefing'))
        self.server = getattr(self.adapter, 'server', None)
        self.bot = None
        self.ilinks = {}
        self.ilink_tasks = []
        self.ilink_allowed = {}
        self.ilink_welcomes = {}
        self.config_task = None
        self.source_stamp = settings.config_path.stat().st_mtime_ns if settings.config_path else None
        self.send_lock = asyncio.Lock()
        if settings.aibot:
            from .aibot import BotSender
            self.bot = BotSender(settings.aibot) if sender is None else sender
        self.sources: dict[str, Source] = {}
        self.self_id = ""
        self.self_nickname = ""
        self.loop = None
        self.pending = asyncio.Queue()
        self.personal_context = {}
        self.private_buffers = {}
        self.private_timers = {}
        self.group_context = {}
        self.group_deadlines = {}
        self.media = None
        self.wecom_seen = {}
        self.wecom_downloads = {}
        self.history = None
        self.daily = None
        self.source_adapters = {}
        self.renamed_ilinks = set()
        self.injected_adapter = adapter
        self.active_task = None
        self.active_user = None
        self.processing_lock = asyncio.Lock()
        self.cli_ready = asyncio.Event()
        self.cli_ready.set()
        self.running_tasks = {}
        self.last_tasks = {}
        self.live_requests = {}
        self.input_locks = {}
        self.reset_tasks = {}
        self.newall_task = None
        self.inflight_native = {}
        self.accounts = Accounts(settings.accounts_file)
        self.listener = None
        self.discovered_groups = {}
        self.discovery_task = None
        from .health import HealthMonitor
        self.health = HealthMonitor(self)
        self.health_task = None


    def adapter_for(self, user):
        source = self.sources[user]
        if self.injected_adapter is not None:
            return self.adapter
        if user not in self.source_adapters:
            instructions = session_instructions(self.settings, self.accounts, self.sources, user)
            self.source_adapters[user] = make_adapter(self.settings, instructions, server=self.server, title=source.label)
        return self.source_adapters[user]

    def identity_for(self, user, display_name=''):
        return source_identity(self.accounts, self.sources, user, display_name)

    def sender_identity(self, user, data):
        sender = data.get('sender', '')
        if data.get('origin', '').startswith('wecom'):
            sender = 'wecom:' + sender
        elif data.get('origin') == 'ilink':
            sender = user
        return self.identity_for(sender, data.get('sender_name', ''))

    def with_sender(self, user, data, prompt):
        if not data.get('silent_review') and is_group(user):
            return self.settings.with_sender(user, self.sender_identity(user, data), prompt)
        return prompt

    @staticmethod
    def is_personal(user, data):
        return user.startswith('wxid_') and not data.get('origin')

    @staticmethod
    def is_reset(data):
        return data.get('kind') == '文本' and data.get('content', '').strip() == '/new'

    def welcome_data(self, data):
        prompt = self.settings.added('welcome').strip()
        return dict(kind='文本', content=prompt, sender='bridge', welcome=True,
                    origin=data['origin'], reply_target=data.get('reply_target', ''),
                    context_token=data.get('context_token'))

    def dispatch_welcome(self, event_id, user, route):
        data = self.welcome_data(route)
        task = self.dispatch((event_id, user, data))
        if data['origin'] == 'ilink':
            # New scans have no context token yet. Use one if the user writes meanwhile.
            self.ilink_welcomes[user] = data

            def finished(_):
                if self.ilink_welcomes.get(user) is data:
                    self.ilink_welcomes.pop(user)

            task.add_done_callback(finished)

    async def reset_conversation(self, event, interrupted=None, notify=True):
        event_id, user, data = event
        source = self.sources.get(user)
        header = self.reply_frame(event_id, source) if source else ''
        try:
            await self.cli_ready.wait()
            if interrupted is not None:
                with suppress(asyncio.CancelledError):
                    await interrupted
            self.group_context.pop(user, None)
            self.group_deadlines.pop(user, None)
            archive_failed = []
            archive_busy = False
            if user == 'daily-briefing':
                archive_failed = await self.daily.reset_session() or []
            else:
                ids = {self.sessions.get(user), source.session_id, self.inflight_native.get(user)} - {None}
                for native_id in ids:
                    try:
                        await asyncio.wait_for(self.adapter_for(user).archive_session(native_id), 60)
                    except Exception as exc:
                        archive_failed.append(native_id)
                        archive_busy |= 'active writer' in str(exc).lower()
                        log.warning('Session archive failed during reset: id=%s session=%s type=%s detail=%s',
                                    event_id[:12], native_id, type(exc).__name__, str(exc))
                # Remove a pinned ID too, otherwise a restart would resurrect it.
                if self.settings.config_path:
                    import yaml
                    path = self.settings.config_path
                    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
                    for item in raw['sources']:
                        if item['conversation'] == source.conversation:
                            item.pop('session_id', None)
                    temporary = path.with_suffix('.yaml.tmp')
                    temporary.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding='utf-8')
                    temporary.replace(path)
                self.sessions.unbind(user)
                self.sources[user] = replace(source, session_id=None)
                self.inflight_native.pop(user, None)
            self.record('session_reset', event_id=event_id, conversation=user, archive_failed=archive_failed)
            log.info('Session reset: id=%s', event_id[:12])
            if notify:
                if archive_busy:
                    reply = self.settings.message('reset_busy')
                elif archive_failed:
                    reply = self.settings.message('reset_archive_failed')
                else:
                    reply = self.settings.message('reset_success')
                await self.send_reply(reply, header, event_id, user, data, source)
            return True
        except Exception as exc:
            log.error('Session reset failed: id=%s type=%s detail=%s', event_id[:12], type(exc).__name__, str(exc))
            if notify:
                await self.send_reply(self.settings.message('reset_failed'), header, event_id, user, data, source)
            return False

    async def reset_all_ilink(self, event):
        event_id = event[0]
        users = [u for u in self.sources if u.startswith('ilink:')]
        current = asyncio.current_task()
        tasks = {t for t, owner in self.running_tasks.items() if owner in users and t is not current}
        tasks.update(t for u, t in self.reset_tasks.items() if u in users and t is not current)
        for task in tasks:
            task.cancel()
        for user in users:
            self.reset_tasks[user] = current
            self.clear_waiting(user)
        reset_failed = []
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for user in users:
                if not await self.reset_conversation((event_id, user, {'origin': 'ilink'}), notify=False):
                    reset_failed.append(self.sources[user].label)
            if reset_failed:
                return self.settings.message('reset_all_failed', reset=dict(names='、'.join(reset_failed)))
            notified = 0
            issues = {}
            for user in users:
                notice = self.settings.message('reset_all', message=dict(guide=self.usage_guide(user, 'ilink')))
                route = event[2] if user == event[1] else {'origin': 'ilink'}
                status = await self.send_reply(notice, '', event_id, user, route, self.sources[user])
                if status == 'sent':
                    notified += 1
                else:
                    label = '发送未确认' if status == 'unknown' else '发送失败'
                    issues.setdefault(label, []).append(self.sources[user].label)
            self.record('ilink_reset_all', event_id=event_id, conversations=users, notified=notified)
            log.info('iLink reset all: id=%s conversations=%d notified=%d', event_id[:12], len(users), notified)
            summary = self.settings.message('reset_summary', reset=dict(total=len(users), sent=notified))
            for status, names in issues.items():
                summary += '\n' + self.settings.message('reset_issue', reset=dict(status=status, names='、'.join(names)))
            return summary
        finally:
            for user in users:
                if self.reset_tasks.get(user) is current:
                    self.reset_tasks.pop(user, None)

    def record(self, kind, **data):
        if self.history is not None:
            self.history.append(kind, **data)

    async def run_event(self, event):
        task = asyncio.current_task()
        user = event[1]
        try:
            await self.cli_ready.wait()
            async with self.input_locks.setdefault(user, asyncio.Lock()):
                if await self.route_active(event):
                    return
                previous = self.last_tasks.get(user)
                self.last_tasks[user] = task
            if previous:
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(previous)
                if task.cancelling(): return
            # Archiving one user's old thread must not occupy the shared model worker.
            reset = self.reset_tasks.get(user)
            if reset is not None:
                success = await reset
                if self.reset_tasks.get(user) is reset:
                    self.reset_tasks.pop(user)
                if event[2].get('welcome') and not success:
                    return
            await self.processing_lock.acquire()
            self.active_task, self.active_user = task, user
            await self.handle(event)
        finally:
            if self.active_task is task:
                self.processing_lock.release()
                self.active_task = self.active_user = None
            self.running_tasks.pop(task, None)
            if self.last_tasks.get(user) is task:
                self.last_tasks.pop(user, None)

    def dispatch(self, event):
        user = event[1]
        task = asyncio.create_task(self.run_event(event))
        self.running_tasks[task] = user
        def finished(task):
            if task.cancelled():
                # Cancellation before the first step bypasses run_event's finally.
                self.running_tasks.pop(task, None)
            elif task.exception():
                log.error('Relay task failed: type=%s', type(task.exception()).__name__)
        task.add_done_callback(finished)
        return task

    async def wait_for_download(self, download):
        """Other conversations can run while WeChat downloads a file."""
        task = asyncio.current_task()
        future = asyncio.shield(asyncio.wrap_future(download))
        if task is not self.active_task:
            return await future
        user = self.active_user
        self.active_task = self.active_user = None
        self.processing_lock.release()
        try:
            return await future
        finally:
            if not task.cancelling():
                await self.processing_lock.acquire()
                self.active_task, self.active_user = task, user

    def attachment_lines(self, user, attachments):
        for item in attachments:
            if item.kind == 'image':
                continue  # Images are attached directly.
            name = PureWindowsPath(item.path).name
            file = dict(display_name=' '.join((item.name or name).splitlines()), name=name,
                        path=item.path, type='文件')
            yield self.settings.added('attachments', user, file=file)

    def with_attachments(self, user, text, attachments):
        files = '\n'.join(self.attachment_lines(user, attachments))
        if files and text:
            return self.settings.added('request_with_files', user, message=dict(attachments=files, text=text))
        return files or text

    async def prepare_event(self, event_id, user, data):
        if '_prepared_attachments' in data:
            return data, data['_prepared_attachments']
        if data.get('batch'):
            contents, attachments = [], ()
            for item_id, _, item in data['batch']:
                prepared, media = await self.prepare_message(item_id, user, item)
                contents.append(prepared['content'])
                attachments += media
            data['content'] = '\n\n'.join(filter(None, contents))
        else:
            prepared, attachments = await self.prepare_message(event_id, user, data)
            data.update(prepared)
        data['_prepared_attachments'] = attachments
        return data, attachments

    async def refresh_context_media(self, context):
        for item in context:
            event = item.pop('pending_media', None)
            if event:
                download = event[2].get('_file_result')
                if download and not download.done():
                    await self.wait_for_download(download)
                prepared, media = await self.prepare_message(*event)
                if not item.get('attachments') or (media and IMAGE_QUALITY.get(prepared['content'], 0)
                                                   > IMAGE_QUALITY.get(item['text'], 0)):
                    item['text'], item['attachments'] = prepared['content'], media

    async def personal_background(self, event_id, user, prompt, attachments):
        current_attachments = attachments
        background = []
        for wxid, private_source in list(self.sources.items()):
            if not wxid.startswith('wxid_') or private_source.reply_to != user: continue
            context = self.personal_context.pop(wxid, [])
            if context:
                await self.refresh_context_media(context)
                lines = []
                for marker, batch in groupby(context, lambda m: m['text'] if m['attachments'] else None):
                    if marker in IMAGE_QUALITY:
                        image = dict(count=sum(1 for _ in batch), quality=marker[1:-1])
                        summary = self.settings.added('image_summary', user, image=image)
                        if summary:
                            lines.append(summary)
                    else:
                        for item in batch:
                            if marker != '[文件]' and marker not in IMAGE_QUALITY:
                                lines.append(item['text'])
                            lines.extend(self.attachment_lines(user, item['attachments']))
                if lines:
                    background.append((private_source.label, '\n'.join(lines)))
                attachments += tuple(a for item in context for a in item['attachments'])
                self.record('personal_context_submitted', event_id=event_id, conversation=user,
                            source=wxid, message_ids=[item['message_id'] for item in context])
        if background:
            blocks = [body if len(background) == 1 else self.settings.added(
                'personal_source', user, source=dict(name=label, materials=body)) for label, body in background]
            section = self.settings.added('personal_background', user, source=dict(materials='\n'.join(blocks)))
            files = '\n'.join(self.attachment_lines(user, current_attachments))
            if files:
                prompt = self.settings.added('personal_files', user, message=dict(text=prompt, attachments=files))
            prompt = self.settings.added('personal_request', user, message=dict(text=prompt), source=dict(materials=section))
        else:
            prompt = self.with_attachments(user, prompt, current_attachments)
        return prompt, attachments

    async def route_active(self, event):
        event_id, user, data = event
        reset = self.reset_tasks.get(user)
        if (data.get('welcome') or (reset and not reset.done())
                or self.is_personal(user, data) or self.is_reset(data) or data.get('management_command')
                or data.get('context_only') or data.get('silent_review')
                or data.get('daily_briefing')):
            return False
        live = self.live_requests.get(user)
        if not live:
            return False
        if (self.settings.prefer_group_sender and user.endswith('@chatroom')
                and data.get('sender') != live['data'].get('sender')):
            # A different member's command needs its own reply in the same group session.
            return False
        data, attachments = await self.prepare_event(event_id, user, data)
        if self.live_requests.get(user) is not live:
            return False
        content = data['content'].strip()
        if data.get('origin') == 'wecom_group' and data.get('quoted'):
            content = self.settings.followup(user, data['quoted'], content)
        if data.get('origin') == 'ilink':
            content, attachments = await self.personal_background(event_id, user, content, attachments)
            # If steer declines, reuse the prepared input, including consumed personal context.
            data.update(content=content, _prepared_attachments=attachments, _personal_rendered=True)
        else:
            content = self.with_attachments(user, content, attachments)
        content = self.with_sender(user, data, content)
        if data.get('context_token'):
            live['data']['context_token'] = data['context_token']
        try:
            accepted = await live['adapter'].steer(live['event_id'], content, attachments)
        except Exception as exc:
            log.error('Active input unconfirmed: id=%s task=%s type=%s; not resubmitted',
                      event_id[:12], live['event_id'][:12], type(exc).__name__)
            self.record('input_unconfirmed', event_id=event_id, conversation=user,
                        task=live['event_id'], error=type(exc).__name__)
            return True
        if accepted:
            self.record('input_steered', event_id=event_id, conversation=user, task=live['event_id'])
            log.info('Active input submitted: id=%s task=%s', event_id[:12], live['event_id'][:12])
        return accepted

    def cancel_private_timer(self, user):
        timer = self.private_timers.pop(user, None)
        if timer is not None: timer.cancel()

    def clear_private(self, user):
        self.cancel_private_timer(user)
        return self.private_buffers.pop(user, [])

    def remind_attachments(self, event):
        event_id, user, data = event
        count = sum(len(item.get('attachments', ())) for _, _, item in self.private_buffers[user])
        text = self.settings.message('attachment_reminder', file=dict(count=count))
        if not text.strip():
            return

        async def send():
            try:
                await self.send_reply(text, '', event_id, user, data)
            except Exception as exc:
                log.error('Attachment reminder failed: id=%s type=%s', event_id[:12], type(exc).__name__)
            finally:
                if self.private_timers.get(user) is asyncio.current_task():
                    self.private_timers.pop(user)

        # A new instruction can still cancel the reminder while it waits for the send lock.
        self.private_timers[user] = asyncio.create_task(send())

    def clear_waiting(self, user):
        targets = {user}
        if user.startswith('ilink:'):
            targets.update(u for u, source in self.sources.items()
                           if u.startswith('wxid_') and source.reply_to == user)
        for target in targets:
            self.clear_private(target)
            self.personal_context.pop(target, None)
        kept = []
        while not self.pending.empty():
            queued = self.pending.get_nowait()
            data = queued[2]
            command = data.get('kind') == '文本' and data.get('content', '').strip().startswith('/')
            if queued[1] not in targets or command or data.get('management_command'):
                kept.append(queued)
        for queued in kept:
            self.pending.put_nowait(queued)
        self.record('waiting_cleared', conversation=user)
        log.info('Waiting messages cleared: source=%s', user)

    def flush_private(self, user):
        batch = self.clear_private(user)
        if not batch: return
        event_id = hashlib.sha256(('private:' + ':'.join(item[0] for item in batch)).encode()).hexdigest()
        last = batch[-1][2]
        data = dict(kind='文本', content='', sender=last['sender'], batch=batch)
        if last.get('origin') == 'wecom_private':
            data.update(origin='wecom_private', reply_target=last['reply_target'])
        if last.get('origin') == 'ilink':
            data.update(origin='ilink', context_token=last['context_token'])
        self.record('private_batch', event_id=event_id, conversation=user, message_ids=[item[0] for item in batch])
        log.info('Private batch queued: id=%s messages=%d', event_id[:12], len(batch))
        self.pending.put_nowait((event_id, user, data))

    def enqueue(self, event):
        if event[1] == 'daily-briefing':
            return
        self.health.remember(event)
        source = self.sources.get(event[1])
        self.record('received', event_id=event[0], conversation=event[1],
                    label=source.label if source else event[1],
                    data={k: v for k, v in event[2].items() if k not in ('context_token', 'verified_quote', 'verified_cc_session_id')})
        event[2]["received_at"] = asyncio.get_running_loop().time()
        user, data = event[1], event[2]
        if data.get('kind') == '图片' and not data.get('origin') and self.listener is not None and os.name == 'nt':
            self.health.windows.image(self.listener.db, self.sources.values(), user)
        if user in self.ilink_welcomes and data.get('origin') == 'ilink' and data.get('context_token'):
            self.ilink_welcomes[user]['context_token'] = data['context_token']
        if (source and not is_group(user)
                and data.get('kind') == '文本' and data.get('content', '').strip() == '/clear'):
            self.clear_waiting(user)
            data['waiting_cleared'] = True
            if not self.is_personal(user, data):
                data['management_command'] = True
                self.pending.put_nowait(event)
            return
        if self.is_personal(user, data):
            self.pending.put_nowait(event)
            return
        private = data.get('origin') in {'ilink', 'wecom_private'}
        content = data.get('content', '').strip()
        if private and data.get('kind') == '文本' and content.startswith('/') and content != '/new':
            data['management_command'] = True

        if event[2].get('management_command'):
            from .management import is_admin, command
            if data.get('content', '').strip() == '/newall' and is_admin(self, user, data):
                if self.newall_task is None or self.newall_task.done():
                    self.newall_task = asyncio.create_task(command(self, event))
                return
            self.pending.put_nowait(event)
        elif self.is_reset(event[2]):
            self.clear_private(event[1])
            if event[1] in self.reset_tasks and not self.reset_tasks[event[1]].done():
                return
            kept = []
            while not self.pending.empty():
                queued = self.pending.get_nowait()
                if queued[1] != event[1]: kept.append(queued)
            for queued in kept: self.pending.put_nowait(queued)
            tasks = [task for task, owner in self.running_tasks.items() if owner == user]
            if self.active_user == user and self.active_task not in tasks:
                tasks.append(self.active_task)
            for task in tasks: task.cancel()
            interrupted = asyncio.gather(*tasks, return_exceptions=True) if tasks else None
            self.reset_tasks[user] = asyncio.create_task(self.reset_conversation(event, interrupted))
            if private:
                # Reserve the first turn before a follow-up can enter the worker.
                self.dispatch_welcome(event[0], user, data)
        elif source and private:
            # Only user text or a voice transcript submits the batch.
            self.private_buffers.setdefault(user, []).append(event)
            if data.get('has_text', data.get('kind') == '文本' and bool(content)):
                self.flush_private(user)
            elif data.get('attachments'):
                self.cancel_private_timer(user)
                self.private_timers[user] = asyncio.get_running_loop().call_later(
                    ATTACHMENT_REMINDER_SECONDS, self.remind_attachments, event)
        else:
            self.pending.put_nowait(event)

    async def next_event(self):
        # Drain received messages first, so new activity supersedes an idle deadline.
        while True:
            if not self.pending.empty():
                return self.pending.get_nowait()
            if self.daily and self.daily.due() and 'daily-briefing' not in self.running_tasks.values():
                return '', 'daily-briefing', {'daily_briefing': True}
            delay = 1 if self.daily else None
            if self.group_deadlines:
                user = min(self.group_deadlines, key=self.group_deadlines.get)
                deadline = self.group_deadlines[user]
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    self.group_deadlines.pop(user)
                    event_id = hashlib.sha256(f"idle:{user}:{deadline}".encode()).hexdigest()
                    return event_id, user, {"kind": "文本", "sender": "relay",
                        "content": self.settings.added("idle_request", user), "silent_review": True}
                delay = min(remaining, 1) if self.daily else remaining
            try:
                return await asyncio.wait_for(self.pending.get(), delay)
            except asyncio.TimeoutError:
                pass

    def ingest(self, raw, _listener):
        # Listener callbacks run in another thread. Only hand off in memory;
        # acknowledgment means received, not successfully replied.
        try:
            event = accept(raw, self.sources, self.self_id, self.settings.account)
            if event and self.loop is not None:
                self.loop.call_soon_threadsafe(self.enqueue, event)
        except Exception as exc:
            log.error("Message skipped: type=%s", type(exc).__name__)

    def ingest_wecom(self, frame):
        # SDK callbacks and the existing serial worker share the asyncio loop.
        try:
            from .management import incoming
            event = incoming(self, frame)
            if not event:
                return
            event_id, user, data = event
            if event_id in self.wecom_seen:
                return
            self.wecom_seen[event_id] = None
            if len(self.wecom_seen) > 512:
                self.wecom_seen.pop(next(iter(self.wecom_seen)))
            body = frame['body']
            if data['content'] == '/new' or (data['origin'] == 'wecom_private' and data['content'] == '/clear'):
                active = self.wecom_downloads.pop(user, None)
                if active: active[1].cancel()
            elif user in self.wecom_downloads:
                self.wecom_downloads[user][0].append((event, body))
                return
            elif body['msgtype'] != 'text':
                # A follow-up text must not overtake its attachment download.
                items = deque([(event, body)])
                task = asyncio.create_task(self.receive_wecom_media(user, items))
                self.wecom_downloads[user] = items, task
                return
            self.enqueue(event)
        except Exception as exc:
            log.warning('WeCom message ignored: type=%s', type(exc).__name__)

    async def receive_wecom_media(self, user, items):
        try:
            while items:
                event, body = items.popleft()
                try:
                    if body['msgtype'] != 'text':
                        directory = self.settings.state_dir / 'media' / 'wecom' / event[0]
                        media = await self.bot.message_media(body, directory, self.settings)
                        if event[2]['origin'] != 'wecom_private':
                            media['content'] = re.sub(r'(?<!\S)@\S+\s*', '', media['content'], count=1).strip()
                        if not media['content'] and not media['attachments']: continue
                        event[2].update(media)
                    self.enqueue(event)
                except Exception as exc:
                    log.warning('WeCom message skipped: id=%s type=%s', event[0][:12], type(exc).__name__)
        finally:
            if user in self.wecom_downloads and self.wecom_downloads[user][0] is items:
                self.wecom_downloads.pop(user)

    async def prepare_message(self, event_id, user, data):
        attachments = ()
        if data['kind'] == '文本' and data.get('origin'):
            if data.get('verified_quote'):
                location = source_location(data['verified_quote'], session_id=data.get('verified_cc_session_id'))
                hint = self.settings.added('cc_source', user, cc=dict(location=location)) if location else ''
                if hint:
                    content = self.settings.added('cc_followup', user, message=dict(text=data['content']), cc=dict(hint=hint))
                    data = dict(data, content=content)
            return data, tuple(Attachment(**a) for a in data.get('attachments', []))
        if data['kind'] in {'图片', '文件', '文件/链接/卡片', '位置'}:
            if self.media is not None:
                content, attachments = await asyncio.to_thread(self.media.prepare, event_id, user, data)
            else:
                content = self.settings.added('media_unavailable', user, file=dict(type=data['kind'], reason='媒体读取器未就绪'))
            data = {**data, 'kind': '文本', 'content': content}
            self.record('media', event_id=event_id, conversation=user, content=content,
                attachments=[{'kind': a.kind, 'name': a.name, 'path': a.path} for a in attachments])
        elif data['kind'] != '文本':
            content = self.settings.added('media_unavailable', user, file=dict(type=data['kind'], reason='暂不支持'))
            data = {**data, 'content': content}
        return data, attachments

    async def handle(self, event):
        event_id, user, data = event
        if user == 'daily-briefing':
            if data.get('daily_briefing'):
                await self.handle_daily()
            return
        images = []
        if self.is_personal(user, data):
            if user not in self.sources: return
            content = data.get('content', '').strip()
            if data.get('kind') == '文本' and content == '/clear':
                self.clear_waiting(user)
                return
            if data.get('kind') == '文本' and content.split(maxsplit=1)[:1] == ['/bind']:
                from .management import bind_personal
                try:
                    bind_personal(self, user, content)
                    log.info('Personal binding saved: id=%s source=%s', event_id[:12], json.dumps(self.sources[user].label, ensure_ascii=False))
                except ValueError as exc:
                    log.warning('Personal binding rejected: id=%s reason=%s', event_id[:12], exc)
                return
            context = self.personal_context.setdefault(user, [])
            prepared, attachments = await self.prepare_message(event_id, user, data)
            if self.personal_context.get(user) is not context:
                return  # /clear arrived while the attachment was being read.
            content = prepared['content']
            context.append({'message_id': event_id, 'text': content, 'attachments': attachments})
            if ((data['kind'] == '图片' and content != '[原图]')
                    or (not attachments and data['kind'] in {'文件', '文件/链接/卡片'})):
                context[-1]['pending_media'] = event
            log.info('Personal context queued: id=%s source=%s messages=%d', event_id[:12],
                json.dumps(self.sources[user].label, ensure_ascii=False), len(self.personal_context[user]))
            return
        if data.get('management_command'):
            from .management import command
            try:
                await command(self, event)
            except Exception as exc:
                log.error('Management command failed: id=%s type=%s', event_id[:12], type(exc).__name__)
            return
        if self.is_reset(data):
            self.clear_private(user)
            if not await self.reset_conversation(event) or data.get('origin') not in {'ilink', 'wecom_private'}:
                return
            data = self.welcome_data(data)
        source = self.sources.get(user)
        if source is None:
            return
        if data.get("context_only"):
            prepared, attachments = await self.prepare_message(*event)
            item = {"sender": data["sender"], "text": prepared["content"],
                    "identity": self.sender_identity(user, data)}
            if attachments:
                item['attachments'] = attachments
            if '_file_result' in data or (data['kind'] == '图片' and prepared['content'] != '[原图]'):
                item['pending_media'] = event
            self.group_context.setdefault(user, deque()).append(item)
            self.group_deadlines[user] = data.get("received_at", asyncio.get_running_loop().time()) + GROUP_IDLE_SECONDS
            return
        data, attachments = await self.prepare_event(event_id, user, data)
        welcome = data.get("welcome", False)
        if welcome and not data["content"]:
            await self.send_reply(self.usage_guide(user, data['origin']), '', event_id, user, data, source)
            return
        help_pending = welcome
        silent_review = data.get("silent_review", False)
        report_progress = not (silent_review or welcome)
        if silent_review and not self.group_context.get(user):
            return
        background = ()
        if data["kind"] != "文本":
            return
        if not welcome:
            self.group_deadlines.pop(user, None)
            background = self.group_context.pop(user, ())
        log.info("Reply processing: id=%s source=%s mode=%s", event_id[:12], json.dumps(source.label, ensure_ascii=False),
                 "welcome" if welcome else "idle_review" if silent_review else "explicit")
        typing_task = None
        try:
            if data.get('origin') == 'ilink' and report_progress:
                from .progress import typing
                client = self.ilinks.get(source.ilink_account)
                if client is not None:
                    typing_task = asyncio.create_task(typing(client, source.ilink_peer, data.get('context_token')))
            # Rebuild the owner prompt between turns, keeping the same conversation.
            if user in self.renamed_ilinks:
                self.renamed_ilinks.remove(user)
                previous = self.source_adapters.pop(user, None)
                if previous:
                    await previous.close()
            adapter = self.adapter_for(user)
            native_id = self.sessions.get(user)
            if source.session_id and native_id and native_id != source.session_id:
                await adapter.archive_session(native_id)
                self.sessions.bind(user, source.session_id)
                native_id = source.session_id
            native_id = native_id or source.session_id
            if native_id:
                native = NativeSession(user, user, self.settings.backend, native_id,
                    str(self.settings.working_directory), model=self.settings.active_model)
            else:
                if self.inflight_native.get(user):
                    await adapter.archive_session(self.inflight_native[user])
                    self.inflight_native.pop(user)
                native = await adapter.create_session(user,
                    str(self.settings.working_directory))
            self.inflight_native[user] = native.native_session_id
            message = UnifiedMessage("wecom" if data.get("origin", "").startswith("wecom") else "wechat-readonly", self.settings.account, user,
                ConversationType.GROUP if is_group(user) else ConversationType.PRIVATE,
                data["sender"], event_id, data["content"])
            prompt = data["content"]
            if data.get('origin') == 'wecom_group' and data.get('quoted'):
                prompt = self.settings.followup(user, data['quoted'], prompt)
            prompt = self.with_sender(user, data, prompt)
            if background:
                await self.refresh_context_media(background)
                attachments += tuple(a for item in background for a in item.get('attachments', ()))
                records = [{k: v for k, v in item.items() if k != 'attachments'} for item in background]
                prompt = self.settings.added('group_background', user,
                                             group=dict(records=json.dumps(records, ensure_ascii=False)),
                                             message=dict(text=prompt))
            if data.get('origin') == 'ilink' and not welcome:
                if not data.get('_personal_rendered'):
                    prompt, attachments = await self.personal_background(event_id, user, prompt, attachments)
            else:
                prompt = self.with_attachments(user, prompt, attachments)
            transport_instructions = ""
            if not silent_review and is_group(user):
                suffix = self.settings.added('group_explicit', user)
                transport_instructions = "\n" + suffix if suffix else ""
            request = AgentRequest(prompt, AgentContext("", (), message), event_id,
                transport_instructions=transport_instructions,
                input_attachments=attachments)
            from .progress import Progress
            progress = Progress(lambda text: self.send_reply(text,
                self.reply_frame(event_id, source, progress=True), event_id, user, data, source, progress=True))
            try:
                kwargs = {'on_progress': progress.update} if report_progress else {}
                if not welcome and hasattr(adapter, 'steer'):
                    self.live_requests[user] = dict(adapter=adapter, event_id=event_id, data=data)
                result = await adapter.run(native, request, **kwargs)
                self.health.request_errors.discard(self.settings.backend_name + " 请求异常（恢复待确认）：" + user)
            finally:
                self.live_requests.pop(user, None)
                await progress.close()
            # An empty thread may not have a resumable rollout yet.
            # Persist a new binding only after its first successful turn.
            self.sessions.bind(user, native.native_session_id)
            if silent_review and not (getattr(result.final_result, "final_response", "") or "").strip():
                log.info("WeCom suppressed: id=%s reason=empty_review", event_id[:12])
                return
            if welcome:
                text = getattr(result.final_result, 'final_response', '') or ''
                help_pending = False
                await self.send_welcome(text, event_id, user, data, source)
                return
            if data.get('origin') == 'ilink':
                images = generated_images(result, self.settings.state_dir / 'ilink' / 'generated')
            text = ((getattr(result.final_result, 'final_response', None) or '') if images
                    else reply_text(result, self.settings))
            self.record('reply', event_id=event_id, conversation=user,
                label=source.label, content=text, session_id=native.native_session_id, images=images)
            if text.strip() == NO_REPLY:
                log.info("WeCom suppressed: id=%s reason=no_reply", event_id[:12])
                return
            header = self.reply_frame(event_id, source)
            await self.send_model_reply(text, header, event_id, user, data,
                                        session_id=native.native_session_id, generated=images)
        except Exception as exc:
            reason = 'conversation_busy' if 'active writer' in str(exc).lower() else type(exc).__name__
            log.error("Reply failed: id=%s type=%s; resubmit manually", event_id[:12], reason)
            self.record('error', event_id=event_id, conversation=user, reason=reason)
            if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
                self.health.request_errors.add(self.settings.backend_name + " 请求异常（恢复待确认）：" + user)
            if help_pending:
                # The usage tip is still useful when the model cannot greet the user.
                await self.send_welcome('', event_id, user, data, source)
            if reason == 'conversation_busy' and not silent_review:
                await self.send_reply(self.settings.message('session_busy'),
                                      self.reply_frame(event_id, source),
                                      event_id, user, data, source)
        finally:
            if typing_task is not None:
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)

    def usage_guide(self, user, origin):
        from .management import bound_personal_sources, private_help
        bound = origin == 'ilink' and bool(bound_personal_sources(self, user))
        return private_help(origin, bound=bound, nickname=self.self_nickname, settings=self.settings)

    async def send_welcome(self, text, event_id, user, data, source):
        # A greeting can only send plain text to this private chat.
        body, _, _ = split_copies(text)
        body, _ = output_files(body)
        body = body.strip()
        tip = self.usage_guide(user, data['origin'])
        status = await self.send_reply(tip, '', event_id, user, data, source)
        if status != 'sent' or not body or body == NO_REPLY:
            log.warning('Welcome incomplete: id=%s help=%s', event_id[:12], status)
            return
        self.record('reply', event_id=event_id, conversation=user, label=source.label,
                    content=body, session_id=self.sessions.get(user))
        await self.send_reply(body, '', event_id, user, data, source, model_reply=True)

    def reply_frame(self, event_id, source, *, progress=False):
        key = 'wecom_progress' if progress else 'wecom_reply'
        return self.settings.message_frame(key, task=dict(id=event_id[:12]), source=dict(name=source.label))

    def framed_parts(self, text, frame):
        prefix, suffix = frame if isinstance(frame, tuple) else (frame, '')
        room = 1800 - len((prefix + suffix).encode())
        for part in split_text(channel_text(text, self.settings), room):
            yield prefix + part + suffix

    async def send_copy(self, event_id, user, label, session_id, name, target, content):
        routed = self.sources.get(target)
        account = routed.ilink_account if routed else ''
        client = self.ilinks.get(account)
        copy_status, error = 'failed', 'unknown_or_ambiguous_name'
        if routed and client:
            daily = user == 'daily-briefing'
            frame = self.settings.message_frame('daily_report' if daily else 'cc_message',
                                                source=dict(name=label), session=dict(id=session_id),
                                                recipient=dict(name=name), task=dict(id=event_id[:12]))
            parts = list(self.framed_parts(content, frame))
            if daily and self.settings.added_prompts.daily_footer.strip():
                parts.append(self.settings.added_prompts.daily_footer.strip())
            async with self.send_lock:
                for part in parts:
                    try:
                        copy_status, error = await client.send(routed.ilink_peer, part, None, cc_session_id=session_id)
                    except Exception as exc:
                        copy_status, error = 'unknown', type(exc).__name__
                    self.record('delivery', event_id=event_id, conversation=target, content=part,
                                status=copy_status, platform='ilink', cc_name=name, cc_source=user,
                                cc_session_id=session_id)
                    if copy_status != 'sent':
                        break
        elif routed:
            error = 'ilink_unavailable'
        log.log(logging.INFO if copy_status == 'sent' else logging.WARNING,
                'iLink CC delivery: id=%s source=%s recipient=%s target=%s account=%s status=%s code=%s',
                event_id[:12], json.dumps(label, ensure_ascii=False),
                json.dumps(name, ensure_ascii=False), target, account, copy_status, error)
        return copy_status, error

    async def send_model_reply(self, text, header, event_id, user, data, *, session_id, generated=()):
        body, copies, failures = split_copies(text)
        status = 'sent'
        if body == NO_REPLY:
            body = ''
        if body or generated:
            status = await self.send_reply(body, header, event_id, user, data, generated=generated, model_reply=True)
        if copies:
            label = self.identity_for(user).get('姓名') or self.sources[user].label
            targets = named_targets(self.accounts, self.sources)
        for name, content in copies:
            candidates = targets.get(name, set())
            target = next(iter(candidates)) if len(candidates) == 1 else ''
            copy_status, error = await self.send_copy(event_id, user, label, session_id, name, target, content)
            if copy_status != 'sent':
                status = copy_status
                reason = {'unknown_or_ambiguous_name': '未找到唯一对应的 iLink 联系人',
                          'ilink_unavailable': 'iLink 未连接'}.get(error)
                if error and error.startswith('ilink_rejected '):
                    reason = 'iLink 拒绝发送（' + error.removeprefix('ilink_rejected ') + '）'
                if reason is None:
                    reason = ('发送结果未确认' if copy_status == 'unknown' else '发送失败')
                    if error:
                        reason += f'（{error}）'
                failures.append((name, reason))
        if failures:
            notices = [self.settings.message('cc_failed', recipient=dict(name=name or '收件人不明'),
                                             error=dict(reason=reason)) for name, reason in failures]
            await self.send_reply('\n'.join(notices), header, event_id, user, data)
            if status == 'sent':
                status = 'failed'
        return status

    async def send_reply(self, text, header, event_id, user, data, source=None, progress=False, generated=(), model_reply=False):
        if not text.strip() and not generated:
            return 'sent'  # A blank optional notice is disabled.
        if data.get('origin') != 'ilink':
            target = data.get('reply_target', '')
            if not target and user.endswith('@chatroom'):
                target = self.sources[user].reply_to or self.settings.group_reply_to
                if self.settings.prefer_group_sender and not data.get('silent_review') and not self.is_reset(data):
                    sender = self.sources.get(data.get('sender'))
                    if sender and sender.conversation.startswith('wxid_') and sender.reply_to:
                        target = sender.reply_to
                    data['reply_target'] = target  # Keep progress and final delivery together.
            return await self.deliver(text, header, event_id,
                                      record_kind='progress' if progress else 'delivery', target=target)
        source = self.sources.get(user)
        account = source.ilink_account if source else ''
        client = self.ilinks.get(account)
        if client is None:
            return 'failed'
        peer = source.ilink_peer
        status = 'unknown'
        text, files = (text, []) if progress or data.get('welcome') else output_files(text)
        if not progress:
            unique = {}
            for path in [*files, *generated]:
                unique.setdefault(os.path.normcase(os.path.abspath(path)), path)
            files = list(unique.values())
        text = channel_text(text, self.settings)
        if text.strip():
            if progress:
                prefix, suffix = self.settings.message_frame('ilink_progress')
                text = prefix + text.removeprefix(prefix).removesuffix(suffix) + suffix
            elif model_reply:
                text = self.settings.message('ilink_reply', message=dict(text=text))
        async with self.send_lock:
            parts = split_text(text) if text.strip() else []
            for part in parts:
                status, error = await client.send(peer, part, data.get('context_token'))
                self.record('progress' if progress else 'delivery', event_id=event_id,
                    conversation=user, content=part, status=status, platform='ilink')
                log.info('iLink delivery: account=%s id=%s source=%s kind=%s status=%s code=%s',
                    account, event_id[:12], json.dumps(source.label if source else user, ensure_ascii=False),
                    'progress' if progress else 'delivery', status, error)
                if status != 'sent': break
            options = {'sent_images': set()} if len(files) > 1 else {}
            for path in files:
                file_status, error = await client.send_file(peer, path, data.get('context_token'), **options)
                if file_status == 'skipped':
                    continue
                if not parts and (status == 'unknown' or status == 'sent'):
                    status = file_status
                log.info('iLink %s delivery: account=%s id=%s file=%s status=%s code=%s',
                    attachment_kind(path), account, event_id[:12], json.dumps(path, ensure_ascii=False), file_status, error)
        return status

    async def deliver(self, text, header, event_id, record_kind='delivery', target=''):
        async with self.send_lock:
            return await self._deliver(text, header, event_id, record_kind, target)

    async def _deliver(self, text, header, event_id, record_kind, target):
        status = 'unknown'
        recipient = target.removeprefix('wecom:').removeprefix('group:')
        for part in self.framed_parts(text, header):
            if target.startswith('ilink:'):
                source = self.sources[target]
                client = self.ilinks.get(source.ilink_account)
                status, error = await client.send(source.ilink_peer, part, None) if client else ('failed', 'not_connected')
                log.info('iLink delivery: account=%s id=%s source=%s kind=%s status=%s code=%s',
                         source.ilink_account, event_id[:12], json.dumps(source.label, ensure_ascii=False),
                         record_kind, status, error)
            else:
                status, error = await self.bot.send(part, recipient)
                log.info('WeCom delivery: id=%s kind=%s status=%s code=%s', event_id[:12], record_kind, status, error)
            self.record(record_kind, event_id=event_id, content=part, status=status, target=target)
            if status != 'sent':
                break
        return status

    async def handle_daily(self):
        try:
            log.info('Daily briefing started')
            event_id, body = await self.daily.generate()
            self.health.request_errors.discard(self.settings.backend_name + " 每日简报请求异常（恢复待确认）")
            self.daily.start_delivery()
            statuses = set()
            for target in self.settings.daily_briefing.recipients:
                recipient = self.sources[target]
                name = recipient.ilink_name or recipient.label
                result, _ = await self.send_copy(event_id, 'daily-briefing', '每日简报', self.daily.state['session_id'],
                                                 name, target, body)
                statuses.add(result)
            status = 'failed' if 'failed' in statuses else 'unknown' if 'unknown' in statuses else 'sent'
            self.daily.delivered(status)
            log.info('Daily briefing finished: delivery=%s', status)
        except Exception as exc:
            if self.daily.state.get('delivery') == '正在发送':
                self.daily.delivered('unknown')
            log.error('Daily briefing failed: type=%s; retry manually', type(exc).__name__)
            if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
                self.health.request_errors.add(self.settings.backend_name + ' 每日简报请求异常（恢复待确认）')

    async def restore_bound_sessions(self):
        # Resume through the same client that will handle requests and /new.
        # Otherwise a desktop resume after a restart can take the sole writer.
        bindings = {user: tid for user, tid in self.sessions.bindings.items()
                    if user in self.sources and not user.startswith('wxid_')}
        if self.daily and self.daily.state.get('session_id'):
            bindings['daily-briefing'] = self.daily.state['session_id']
        limit = asyncio.Semaphore(3)

        async def restore(user, native_id):
            async with limit:
                try:
                    adapter = self.daily.adapter if user == 'daily-briefing' else self.adapter_for(user)
                    native = NativeSession(user, user, self.settings.backend, native_id,
                                           str(self.settings.working_directory), model=self.settings.active_model)
                    await asyncio.wait_for(adapter.resume_session(native, unarchive=False), 20)
                except Exception as exc:
                    reason = 'active writer' if 'active writer' in str(exc).lower() else type(exc).__name__
                    log.warning('Session restore skipped: session=%s reason=%s', native_id, reason)

        await asyncio.gather(*(restore(user, tid) for user, tid in bindings.items()))

    async def reconcile_sessions(self):
        # Also cover configurations edited outside the panel.
        for user, old_id in list(self.sessions.bindings.items()):
            source = self.sources.get(user)
            if source is None or (source.session_id and source.session_id != old_id):
                await asyncio.wait_for(self.adapter.archive_session(old_id), 60)
                if source is None:
                    self.sessions.unbind(user)
                else:
                    self.sessions.bind(user, source.session_id)
        if not self.settings.daily_briefing:
            path = self.settings.state_dir / 'briefings/state.json'
            if path.exists():
                state = json.loads(path.read_text(encoding='utf-8'))
                if state.get('session_id'):
                    await asyncio.wait_for(self.adapter.archive_session(state['session_id']), 60)
                    state.pop('session_id')
                    from .history import write_json
                    write_json(path, state)

    @staticmethod
    def log_management_error(operation, exc):
        log.error('%s failed: type=%s', operation, type(exc).__name__)

    async def start_ilinks(self):
        from .ilink import ILinkClient, account_directory, take_welcome
        accounts = {}
        for user, source in self.sources.items():
            if source.ilink_account:
                accounts.setdefault(source.ilink_account, set()).add(user)
        bot_ids = {client.credentials['ilink_bot_id'] for client in self.ilinks.values()}
        for account, allowed in accounts.items():
            if account in self.ilinks:
                self.ilink_allowed[account].update(allowed)
                continue
            client = None
            try:
                root = account_directory(self.settings.state_dir / 'ilink', account)
                client = ILinkClient(root, account=account, settings=self.settings)
                bot_id = client.credentials['ilink_bot_id']
                if bot_id in bot_ids:
                    raise ValueError('Duplicate iLink bot login')
                bot_ids.add(bot_id)
                self.ilink_allowed[account] = allowed
                self.ilinks[account] = client
                user = take_welcome(root, client.credentials, account, allowed)
                if user and not (self.sessions.get(user) or self.sources[user].session_id):
                    self.dispatch_welcome(uuid4().hex, user, {'origin': 'ilink'})
                self.ilink_tasks.append(asyncio.create_task(client.receive(self.enqueue, allowed)))
            except Exception as exc:
                if client is not None: await client.close()
                log.error('iLink startup failed: account=%s type=%s', account, type(exc).__name__)

    async def reload_sources(self, db):
        from .settings import load, check_source_update
        updated = load(self.settings.config_path, validate_credentials=False)
        current = replace(self.settings, sources=tuple(self.sources.values()))
        check_source_update(current, updated)
        resolved = resolve_sources(db, updated.sources)
        added = set(resolved) - set(self.sources)
        for user, source in resolved.items():
            if user in self.source_adapters and self.sources[user].ilink_name != source.ilink_name:
                self.renamed_ilinks.add(user)
            self.sources[user] = source
            if user not in added:
                continue
            if not user.startswith(('ilink:', 'wecom:')):
                try:
                    await asyncio.to_thread(self.listener.add_listener, user, self.ingest)
                except Exception:
                    self.sources.pop(user)
                    raise
            if source.session_id:
                self.sessions.bind(user, source.session_id)
        self.settings = updated
        await self.start_ilinks()
        log.info('Source configuration applied: added=%d sources=%d', len(added), len(self.sources))

    async def refresh_codex_cli(self):
        if self.settings.backend != 'codex' or self.settings.codex_cli_source != 'desktop':
            return
        path = await asyncio.to_thread(resolve_codex_cli, 'desktop')
        windows = self.health.windows
        if self.running_tasks or any(not t.done() for t in self.reset_tasks.values()):
            return
        if windows.task and not windows.task.done():
            return
        adapters = [self.adapter, windows.adapter, *self.source_adapters.values()]
        if self.daily:
            adapters.append(self.daily.adapter)
        stale = [a for a in adapters if a.cli_path and a.cli_path != path]
        if not stale:
            return
        # Keep the listeners running. New turns and /new wait for the same thread IDs to reopen.
        self.cli_ready.clear()
        try:
            log.info('Codex CLI 已变更，空闲时重新加载 %d 个客户端：%s', len(stale), path)
            await asyncio.gather(*(a.close() for a in stale))
            await self.restore_bound_sessions()
        finally:
            self.cli_ready.set()

    async def watch_sources(self, db):
        path = self.settings.config_path
        if not path:
            return
        # Session restoration may take long enough for the panel to save new sources.
        stamp = self.source_stamp
        loop = asyncio.get_running_loop()
        next_check = loop.time() + 60
        while True:
            await asyncio.sleep(1)
            if loop.time() >= next_check:
                next_check = loop.time() + 60
                try:
                    await self.refresh_codex_cli()
                except Exception as exc:
                    log.error('Codex CLI 检查失败：%s', type(exc).__name__)
            try:
                changed = path.stat().st_mtime_ns
                if changed == stamp:
                    continue
                stamp = changed
                await self.reload_sources(db)
            except Exception as exc:
                log.error('Source configuration not applied: %s', exc)

    async def run(self):
        from agent_bridge.channels.wechat_database import open_wechat_database
        from wechatauto.db import Listener
        listener = None
        try:
            if self.bot:
                await self.bot.start()
            db = await asyncio.to_thread(open_wechat_database, self.settings.account)
            db.workdir = str(self.settings.state_dir / "database-cache")
            Path(db.workdir).mkdir(parents=True, exist_ok=True)
            info = db.get_self_info()
            self.self_id = info["username"]
            self.self_nickname = " ".join((info.get("nick_name") or "").split())
            self.settings = await reset_backend(self.settings, self.sessions)
            self.sources = resolve_sources(db, self.settings.sources)
            from .management import save_source
            for person in self.accounts.read():
                wxid = person.get('wechat_id')
                if wxid and (person.get('wecom_userid') or person.get('ilink_conversation')) and wxid not in self.sources:
                    save_source(self, Source(wxid, person['name']))
            await self.reconcile_sessions()
            self.history = MessageHistory(self.settings.state_dir / 'messages.jsonl', self.settings.account)
            self.record('service_start', backend=self.settings.backend, sources=[{'conversation': u, 'label': s.label} for u, s in self.sources.items()])
            if self.settings.daily_briefing:
                from .daily import DailyBriefing
                self.daily = DailyBriefing(self.settings, server=self.server)
                self.daily.initialize(self.history.header['recorded_at'])
            await self.restore_bound_sessions()
            from .media import MediaReader
            self.media = MediaReader(db, self.settings.state_dir / 'media', settings=self.settings)
            self.loop = asyncio.get_running_loop()
            if self.bot:
                self.bot.on_message(self.ingest_wecom)
            listener = Listener(db, interval=0.5, persist_interval=0,
                watermark_file=str(self.settings.state_dir / "listener-watermark.json"))
            self.listener = listener
            for user in self.sources:
                if not user.startswith(('ilink:', 'wecom:')):
                    listener.add_listener(user, self.ingest)
            listener.save_watermark(force=True)
            self.media.start_files(listener)
            listener.start()
            await self.start_ilinks()
            self.health_task = asyncio.create_task(self.health.run())
            self.config_task = asyncio.create_task(self.watch_sources(db))
            if self.bot and self.settings.discover_groups:
                from .management import discover
                self.discovery_task = asyncio.create_task(discover(self, db))
            log.info("Relay ready: sources=%d personal_wechat_sender=absent backend=%s", len(self.sources), self.settings.backend)
            while True:
                event = await self.next_event()
                self.dispatch(event)
        finally:
            tasks = list(self.running_tasks)
            for task in tasks: task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for task in (self.config_task, self.health_task):
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            self.loop = None
            if self.discovery_task:
                self.discovery_task.cancel()
                await asyncio.gather(self.discovery_task, return_exceptions=True)
            downloads = [task for _, task in self.wecom_downloads.values()]
            for task in downloads: task.cancel()
            await asyncio.gather(*downloads, return_exceptions=True)
            for user in list(self.private_buffers): self.clear_private(user)
            for task in self.reset_tasks.values():
                if not task.done(): task.cancel()
            await asyncio.gather(*self.reset_tasks.values(), return_exceptions=True)
            for task in self.ilink_tasks: task.cancel()
            await asyncio.gather(*self.ilink_tasks, return_exceptions=True)
            for client in self.ilinks.values(): await client.close()
            if listener is not None:
                # AutoFileDownloader.stop() also stops the shared Listener.
                await asyncio.to_thread((self.media.files or listener).stop)
            if self.bot:
                self.bot.close()
            if self.daily:
                await self.daily.adapter.close()
            self.record('service_stop')
            for adapter in self.source_adapters.values():
                await adapter.close()
            await self.adapter.close()
