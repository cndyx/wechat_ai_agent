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
from pathlib import Path
from textwrap import indent
from uuid import uuid4

from .backend import make_adapter, reply_text, reset_backend
from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage, Attachment

from .settings import Settings, Source, WELCOME_PROMPT
from .sessions import Sessions
from .text import split_text, channel_text, output_files
from .history import MessageHistory
from .ilink import attachment_kind
from .generated_images import generated_images
from .cc import CC_NOTICE, named_targets, source_hint, split_copies

log = logging.getLogger(__name__)
IMAGE_QUALITY = {'[缩略图]': 1, '[图片]': 2, '[原图]': 3}
GROUP_IDLE_SECONDS = 180
ATTACHMENT_REMINDER_SECONDS = 10
NO_REPLY = "[[NO_REPLY]]"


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
        self.lock_owner = None
        self.running_tasks = {}
        self.last_tasks = {}
        self.input_waiters = {}
        self.live_requests = {}
        self.input_locks = {}
        self.reset_tasks = {}
        self.newall_task = None
        self.inflight_native = {}
        from .accounts import Accounts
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
            instructions = self.settings.prompt_for(user, source.instructions)
            if not user.endswith('@chatroom'):
                identity = self.identity_for(user)
                instructions += ('\n\n【Bridge 会话信息】\n会话所属人：' + identity.get('姓名', '未登记姓名')
                    + '\n渠道：' + identity['渠道'] + '\n渠道标识：' + identity['渠道标识'])
            self.source_adapters[user] = make_adapter(self.settings, instructions, server=self.server, title=source.label)
        return self.source_adapters[user]

    def identity_for(self, user, display_name=''):
        identity = self.accounts.identity(user, display_name)
        if user.startswith('ilink:') and '姓名' not in identity:
            names = {self.accounts.identity(wxid).get('姓名') for wxid, source in self.sources.items()
                     if wxid.startswith('wxid_') and source.reply_to == user} - {None}
            if not names and user in self.sources and self.sources[user].ilink_name:
                names.add(self.sources[user].ilink_name)
            if len(names) == 1:
                identity.pop('显示名', None)
                identity['姓名'] = names.pop()
        return identity

    def sender_identity(self, user, data):
        sender = data.get('sender', '')
        if data.get('origin', '').startswith('wecom'):
            sender = 'wecom:' + sender
        elif data.get('origin') == 'ilink':
            sender = user
        return self.identity_for(sender, data.get('sender_name', ''))

    def with_sender(self, user, data, prompt):
        if not data.get('silent_review') and (user.endswith('@chatroom') or data.get('origin') == 'wecom'):
            return ('【Bridge 本次发送者】\n'
                    + json.dumps(self.sender_identity(user, data), ensure_ascii=False) + '\n\n' + prompt)
        return prompt

    @staticmethod
    def is_personal(user, data):
        return user.startswith('wxid_') and not data.get('origin')

    @staticmethod
    def is_reset(data):
        content = data.get('content', '').strip()
        if data.get('origin') == 'wecom':
            content = re.sub(r'(?<!\S)@\S+\s*', '', content).strip()
        return data.get('kind') == '文本' and content == '/new'

    def welcome_data(self, data):
        prompt = self.settings.added('welcome').strip() or WELCOME_PROMPT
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
        header = f'来源：{source.label}\n任务：{event_id[:12]}\n' if source else f'每日简报助手\n任务：{event_id[:12]}\n'
        try:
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
                    reply = '已重置，旧对话被其他 Codex 进程占用，未能归档。请在占用该对话的客户端归档。'
                elif archive_failed:
                    reply = '已重置，旧对话未能归档，详情已记录日志。'
                else:
                    reply = '已重置，旧对话已归档。'
                if data.get('origin') not in {'ilink', 'wecom_private'}:
                    reply += '下一条请求使用新对话。'
                await self.send_reply(reply, header, event_id, user, data, source)
            return True
        except Exception as exc:
            log.error('Session reset failed: id=%s type=%s detail=%s', event_id[:12], type(exc).__name__, str(exc))
            if notify:
                await self.send_reply('重置未完成，请查看运行日志后重试。', header, event_id, user, data, source)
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
                return '部分重置失败：' + '、'.join(reset_failed) + '；未广播完成通知，请查看日志。'
            notified = 0
            failed, unconfirmed = [], []
            for user in users:
                notice = '管理员已经重置所有对话。\n\n' + self.usage_guide(user, 'ilink')
                route = event[2] if user == event[1] else {'origin': 'ilink'}
                status = await self.send_reply(notice, '', event_id, user, route, self.sources[user])
                if status == 'sent':
                    notified += 1
                elif status == 'unknown':
                    unconfirmed.append(self.sources[user].label)
                else:
                    failed.append(self.sources[user].label)
            self.record('ilink_reset_all', event_id=event_id, conversations=users, notified=notified)
            log.info('iLink reset all: id=%s conversations=%d notified=%d', event_id[:12], len(users), notified)
            summary = f'已重置全部 {len(users)} 个 iLink 对话，通知发送成功 {notified}/{len(users)}。'
            if failed:
                summary += '\n发送失败：' + '、'.join(failed)
            if unconfirmed:
                summary += '\n发送未确认：' + '、'.join(unconfirmed)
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
        user = 'daily-briefing' if event[2].get('daily_briefing') else event[1]
        try:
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
            self.lock_owner = task
            self.active_task, self.active_user = task, user
            await self.handle(event)
        finally:
            waiter = self.input_waiters.get(user)
            if waiter and waiter['owner'] is task:
                waiter['future'].cancel()
                self.input_waiters.pop(user, None)
            if self.lock_owner is task:
                self.lock_owner = None
                self.processing_lock.release()
                self.active_task = self.active_user = None
            self.running_tasks.pop(task, None)
            if self.last_tasks.get(user) is task:
                self.last_tasks.pop(user, None)

    def dispatch(self, event):
        user = 'daily-briefing' if event[2].get('daily_briefing') else event[1]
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

    async def wait_without_worker(self, owner, future):
        """Let other conversations run while waiting for input or a WeChat file."""
        if owner is None or self.lock_owner is not owner:
            return await future
        user = self.active_user
        self.lock_owner = self.active_task = self.active_user = None
        self.processing_lock.release()
        try:
            return await future
        finally:
            if not owner.done() and not owner.cancelling():
                await self.processing_lock.acquire()
                if owner.done() or owner.cancelling():
                    self.processing_lock.release()
                else:
                    self.lock_owner = owner
                    self.active_task, self.active_user = owner, user

    async def request_input(self, params, event_id, user, data, source):
        owner = self.active_task
        answers = {}
        for question in params.get('questions', []):
            future = asyncio.get_running_loop().create_future()
            options = question.get('options') or []
            text = question['question']
            for index, option in enumerate(options, 1):
                text += f"\n{index}. {option['label']}"
                if option.get('description'): text += '：' + option['description']
            text += '\n回复序号或直接输入答案。' if options else '\n请直接回复答案。'
            waiter = dict(future=future, owner=owner, options=options, data=data,
                          origin=data.get('origin'), question=question['id'])
            self.input_waiters[user] = waiter
            try:
                status = await self.send_reply(text, f'来源：{source.label}\n任务：{event_id[:12]}\n',
                    event_id, user, data, source)
                if status != 'sent':
                    raise RuntimeError('Question delivery failed')
                self.record('input_requested', event_id=event_id, conversation=user,
                            question=question['question'], options=options)
                value = await self.wait_without_worker(owner, future)
                answers[question['id']] = {'answers': [value]}
            finally:
                if self.input_waiters.get(user) is waiter:
                    self.input_waiters.pop(user, None)
        return {'answers': answers}

    @staticmethod
    def attachment_lines(attachments, text_only):
        for item in attachments:
            if item.kind == 'image' and not text_only:
                continue  # Images are attached directly.
            kind = '图片' if item.kind == 'image' else '文件'
            name = ' '.join((item.name or Path(item.path).name).splitlines())
            yield f'[已接收{kind}：{name} | {item.path}]'

    def with_attachments(self, user, text, attachments, *, text_only=False):
        if not attachments:
            return text
        # Mixed iLink requests already list each file beside its own source.
        lines = [line for line in self.attachment_lines(attachments, text_only) if line not in text]
        return '\n'.join(filter(None, (self.settings.added('attachments', user), *lines, text)))

    async def prepare_event(self, event_id, user, data):
        if '_prepared_attachments' in data:
            return data, data['_prepared_attachments']
        if data.get('batch'):
            contents, attachments = [], ()
            for item_id, _, item in data['batch']:
                prepared, media = await self.prepare_message(item_id, user, item)
                contents.append(prepared['content'] if prepared['kind'] == '文本' else
                                f"[{prepared['kind']}：已收到，未读取或解析该媒体内容]")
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
                    await self.wait_without_worker(asyncio.current_task(), asyncio.shield(asyncio.wrap_future(download)))
                prepared, media = await self.prepare_message(*event)
                if not item.get('attachments') or (media and IMAGE_QUALITY.get(prepared['content'], 0)
                                                   > IMAGE_QUALITY.get(item['text'], 0)):
                    item['text'], item['attachments'] = prepared['content'], media

    async def personal_background(self, event_id, user, prompt, attachments, *, text_only=False):
        current_attachments = attachments
        background = []
        for wxid, private_source in list(self.sources.items()):
            if not wxid.startswith('wxid_') or private_source.reply_to != user: continue
            context = self.personal_context.pop(wxid, [])
            if context:
                await self.refresh_context_media(context)
                lines = []
                for marker, batch in groupby(context, lambda m: m['text'] if m['attachments'] else None):
                    if marker in IMAGE_QUALITY and not text_only:
                        lines.append(f'[{sum(1 for _ in batch)} 张{marker[1:-1]}]')
                    else:
                        for item in batch:
                            if marker != '[文件]' and marker not in IMAGE_QUALITY:
                                lines.append(item['text'])
                            lines.extend(self.attachment_lines(item['attachments'], text_only))
                if lines:
                    background.append((private_source.label, '\n'.join(lines)))
                attachments += tuple(a for item in context for a in item['attachments'])
                self.record('personal_context_submitted', event_id=event_id, conversation=user,
                            source=wxid, message_ids=[item['message_id'] for item in context])
        if background:
            title = self.settings.added('personal_background', user)
            blocks = [body if len(background) == 1 else f'【{label}】\n{body}' for label, body in background]
            heading = f'{title}: {{' if title else '{'
            files = self.attachment_lines(current_attachments, text_only)
            prompt = '\n'.join((prompt, *files, '', heading, indent('\n'.join(blocks), '    '), '}'))
        return prompt, attachments

    async def route_active(self, event):
        event_id, user, data = event
        reset = self.reset_tasks.get(user)
        if (data.get('welcome') or (reset and not reset.done())
                or self.is_personal(user, data) or self.is_reset(data) or data.get('management_command')
                or data.get('context_only') or data.get('silent_review')
                or data.get('daily_briefing') or data.get('briefing_request')):
            return False
        waiter = self.input_waiters.get(user)
        live = self.live_requests.get(user)
        if not waiter and not live:
            return False
        data, attachments = await self.prepare_event(event_id, user, data)
        # Preparation may finish after the task or its question ended.
        waiter = self.input_waiters.get(user)
        live = self.live_requests.get(user)
        if not waiter and not live:
            return False
        content = data['content'].strip()
        if waiter and not waiter['future'].done():
            options = waiter['options']
            if content.isdecimal() and 1 <= int(content) <= len(options):
                content = options[int(content) - 1]['label']
        if data.get('origin') == 'wecom' and data.get('quoted'):
            content = (self.settings.added('wecom_followup', user) + '\n'
                       + json.dumps({'引用回复': data['quoted'], '本次明确要求': content}, ensure_ascii=False))
        text_only = bool(waiter and not waiter['future'].done())
        if data.get('origin') == 'ilink':
            content, attachments = await self.personal_background(event_id, user, content, attachments,
                                                                   text_only=text_only)
            data['content'], data['_prepared_attachments'] = content, attachments
        # A request_input answer is a string, while steer accepts native images.
        content = self.with_attachments(user, content, attachments, text_only=text_only)
        content = self.with_sender(user, data, content)
        if data.get('context_token'):
            for target in (waiter, live):
                if target: target['data']['context_token'] = data['context_token']
        if waiter and not waiter['future'].done():
            waiter['future'].set_result(content)
            self.record('input_answered', event_id=event_id, conversation=user,
                        question=waiter['question'], answer=content)
            return True
        if not live:
            return False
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
        text = f'已收到{count}个图片/文件，请给出文字指令开始处理或继续增加附件。'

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
        self.health.remember(event)
        source = self.sources.get(event[1])
        self.record('received', event_id=event[0], conversation=event[1],
                    label=source.label if source else event[1],
                    data={k: v for k, v in event[2].items() if k not in ('context_token', 'verified_quote')})
        event[2]["received_at"] = asyncio.get_running_loop().time()
        user, data = event[1], event[2]
        if data.get('kind') == '图片' and not data.get('origin') and self.listener is not None and os.name == 'nt':
            self.health.windows.image(self.listener.db, self.sources.values(), user)
        if user in self.ilink_welcomes and data.get('origin') == 'ilink' and data.get('context_token'):
            self.ilink_welcomes[user]['context_token'] = data['context_token']
        if (source and not user.endswith('@chatroom') and data.get('origin') != 'wecom'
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
                return '', '', {'daily_briefing': True}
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
        from .aibot import quoted_instruction, unquoted_instruction
        try:
            from .management import incoming
            event = incoming(self, frame)
            request = None
            if not event:
                request = quoted_instruction(frame, self.settings.aibot.chat_id)
                if request is None:
                    request = unquoted_instruction(frame, self.settings.aibot.chat_id)
                    if request is None or self.daily is None:
                        log.info('WeCom followup ignored: reason=no_matching_route')
                        return
                    request['briefing_request'] = True
                data = dict(kind='文本', sender=request['sender'], content=request['content'],
                            origin='wecom')
                if 'quoted' in request:
                    data['quoted'] = request['quoted']
                if request.get('briefing_request'):
                    if self.daily is None:
                        log.info('WeCom followup ignored: reason=briefing_disabled')
                        return
                    user = 'daily-briefing'
                    data['briefing_request'] = True
                else:
                    matches = [user for user, source in self.sources.items() if source.label == request['label']]
                    if len(matches) != 1:
                        log.warning('WeCom followup ignored: reason=source_missing_or_ambiguous')
                        return
                    user = matches[0]
                    native_id = self.sessions.get(user) or self.sources[user].session_id or self.inflight_native.get(user)
                    if not native_id and not self.is_reset(data):
                        log.warning('WeCom followup ignored: reason=no_existing_session')
                        return
                    data['native_id'] = native_id
                event_id = hashlib.sha256(('wecom:' + self.settings.aibot.chat_id + ':' + request['msgid']).encode()).hexdigest()
                event = event_id, user, data
            event_id = event[0]
            if event_id in self.wecom_seen:
                return
            self.wecom_seen[event_id] = None
            if len(self.wecom_seen) > 512:
                self.wecom_seen.pop(next(iter(self.wecom_seen)))
            if event[2].get('origin') == 'wecom_private':
                user = event[1]
                body = frame['body']
                if event[2]['content'] in ('/new', '/clear'):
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
            if request is not None:
                log.info('WeCom followup queued: id=%s quoted_task=%s', event_id[:12], request.get('quoted_task', 'daily-briefing'))
        except Exception as exc:
            log.warning('WeCom followup ignored: type=%s', type(exc).__name__)

    async def receive_wecom_media(self, user, items):
        try:
            while items:
                event, body = items.popleft()
                try:
                    if body['msgtype'] != 'text':
                        directory = self.settings.state_dir / 'media' / 'wecom' / event[0]
                        media = await self.bot.private_media(body, directory)
                        if not media['content'] and not media['attachments']: continue
                        event[2].update(media)
                    self.enqueue(event)
                except Exception as exc:
                    log.warning('WeCom private message skipped: id=%s type=%s', event[0][:12], type(exc).__name__)
        finally:
            if user in self.wecom_downloads and self.wecom_downloads[user][0] is items:
                self.wecom_downloads.pop(user)

    async def prepare_message(self, event_id, user, data):
        attachments = ()
        if data.get('origin') in {'ilink', 'wecom_private'} and data['kind'] == '文本':
            if data.get('verified_quote'):
                data = dict(data, content=data['content'] + source_hint(data['verified_quote']))
            return data, tuple(Attachment(**a) for a in data.get('attachments', []))
        if data['kind'] in {'图片', '文件', '文件/链接/卡片', '位置'}:
            if self.media is not None:
                content, attachments = await asyncio.to_thread(self.media.prepare, event_id, user, data)
            else:
                content = f"[{data['kind']}：已收到，但媒体读取器未就绪，正文未提供]"
            data = {**data, 'kind': '文本', 'content': content}
            self.record('media', event_id=event_id, conversation=user, content=content,
                attachments=[{'kind': a.kind, 'name': a.name, 'path': a.path} for a in attachments])
        elif data.get('context_only') and data['kind'] != '文本':
            data = {**data, 'content': f"[{data['kind']}：已收到，当前不解析该媒体正文]"}
        return data, attachments

    async def handle(self, event):
        event_id, user, data = event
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
            content = prepared['content'] if prepared['kind'] == '文本' else f"[{prepared['kind']}：未读取或解析该媒体内容]"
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
        if data.get('daily_briefing'):
            await self.handle_daily()
            return
        if data.get('briefing_request'):
            try:
                text = await self.daily.respond(event_id, data)
                self.record('reply', event_id=event_id, conversation='daily-briefing',
                    label='每日简报', content=text, session_id=self.daily.state['session_id'])
                if text and text != NO_REPLY:
                    await self.send_model_reply(text, f'每日简报助手\n任务：{event_id[:12]}\n', event_id,
                                                'daily-briefing', {})
            except Exception as exc:
                log.error('Reply failed: id=%s type=%s; resubmit manually', event_id[:12], type(exc).__name__)
            return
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
        help_pending = welcome
        silent_review = data.get("silent_review", False)
        interactive = not (silent_review or welcome)
        if silent_review and not self.group_context.get(user):
            return
        background = ()
        followup = data.get('origin') == 'wecom'
        if data["kind"] == "文本" and not followup and not welcome:
            self.group_deadlines.pop(user, None)
            background = self.group_context.pop(user, ())
        log.info("Reply processing: id=%s source=%s mode=%s", event_id[:12], json.dumps(source.label, ensure_ascii=False),
                 "welcome" if welcome else "wecom_followup" if followup else "idle_review" if silent_review else "explicit")
        typing_task = None
        try:
            if data["kind"] != "文本":
                text = f"收到{data['kind']}消息。本版仅处理文字，未读取或解析该媒体内容。"
            else:
                if data.get('origin') == 'ilink' and interactive:
                    from .progress import typing
                    account = source.ilink_account or 'default'
                    client = self.ilinks.get(account)
                    if client is not None:
                        prefix = 'ilink:' if account == 'default' else 'ilink:' + account + ':'
                        typing_task = asyncio.create_task(typing(client, user.removeprefix(prefix), data.get('context_token')))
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
                if followup and native_id != data['native_id']:
                    raise RuntimeError('Source session changed before followup')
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
                message = UnifiedMessage("wecom" if followup else "wechat-readonly", self.settings.account, user,
                    ConversationType.GROUP if user.endswith("@chatroom") else ConversationType.PRIVATE,
                    data["sender"], event_id, data["content"])
                prompt = data["content"]
                if followup:
                    prompt = (self.settings.added('wecom_followup', user) + '\n'
                              + json.dumps({'引用回复': data['quoted'], '本次明确要求': data['content']}, ensure_ascii=False))
                prompt = self.with_sender(user, data, prompt)
                if background:
                    await self.refresh_context_media(background)
                    attachments += tuple(a for item in background for a in item.get('attachments', ()))
                    records = [{k: v for k, v in item.items() if k != 'attachments'} for item in background]
                    prompt = (self.settings.added('group_background', user) + '\n'
                              + json.dumps(records, ensure_ascii=False)
                              + "\n本次处理要求：\n" + prompt)
                if data.get('origin') == 'ilink' and not welcome:
                    prompt, attachments = await self.personal_background(event_id, user, prompt, attachments)
                prompt = self.with_attachments(user, prompt, attachments)
                transport_instructions = ""
                if not silent_review and data.get("origin") != "ilink" and (user.endswith("@chatroom") or followup):
                    suffix = self.settings.added('group_explicit', user)
                    transport_instructions = "\n" + suffix if suffix else ""
                request = AgentRequest(prompt, AgentContext("", (), message), event_id,
                    transport_instructions=transport_instructions,
                    input_attachments=attachments)
                from .progress import Progress
                progress = Progress(lambda text: self.send_reply(text,
                    f"来源：{source.label}\n任务：{event_id[:12]}\n正在处理中：\n", event_id, user, data, source, progress=True))
                try:
                    kwargs = {'on_progress': progress.update} if interactive else {}
                    if interactive and getattr(adapter, 'supports_user_input', False):
                        kwargs['on_user_input'] = lambda params: self.request_input(params, event_id, user, data, source)
                    if not welcome and hasattr(adapter, 'steer'):
                        self.live_requests[user] = dict(adapter=adapter, event_id=event_id, data=data)
                    try:
                        result = await adapter.run(native, request, **kwargs)
                    finally:
                        self.live_requests.pop(user, None)
                        waiter = self.input_waiters.get(user)
                        if waiter and waiter['owner'] is asyncio.current_task():
                            waiter['future'].cancel()
                            self.input_waiters.pop(user, None)
                    self.health.request_errors.discard(self.settings.backend_name + " 请求异常（恢复待确认）：" + user)
                finally:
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
                        else reply_text(result))
                self.record('reply', event_id=event_id, conversation=user,
                    label=source.label, content=text, session_id=native.native_session_id, images=images)
                if text.strip() == NO_REPLY:
                    log.info("WeCom suppressed: id=%s reason=no_reply", event_id[:12])
                    return
            header = f"来源：{source.label}\n任务：{event_id[:12]}\n"
            await self.send_model_reply(text, header, event_id, user, data, source, generated=images)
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
                await self.send_reply('对话被其他进程占用，请在管理面板检查并解除占用。',
                                      f'来源：{source.label}\n任务：{event_id[:12]}\n',
                                      event_id, user, data, source)
        finally:
            if typing_task is not None:
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)

    def usage_guide(self, user, origin):
        from .management import bound_personal_sources, private_help
        bound = origin == 'ilink' and bool(bound_personal_sources(self, user))
        return private_help(origin, bound=bound, nickname=self.self_nickname)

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
        await self.send_reply(body, '', event_id, user, data, source)

    async def send_model_reply(self, text, header, event_id, user, data, source=None, generated=()):
        body, copies, errors = split_copies(text)
        notice = CC_NOTICE
        if copies:
            if user == 'daily-briefing':
                session_id = self.daily.state.get('session_id') if self.daily else None
                label = '每日简报'
            else:
                session_id = self.sessions.get(user)
                origin = source or self.sources.get(user)
                label = self.identity_for(user).get('姓名') or (origin.label if origin else '项目助理')
            if session_id:
                notice += f'来源：{label}\n源对话 ID：{session_id}\n\n'
        status = 'failed' if errors else 'sent'
        if (body and body != NO_REPLY) or generated:
            kwargs = {'generated': generated} if generated else {}
            reply_status = await self.send_reply(body if body != NO_REPLY else '', header, event_id,
                                                 user, data, source, **kwargs)
            if reply_status != 'sent':
                status = reply_status
        targets = named_targets(self.accounts, self.sources) if copies else {}
        failures = ['抄送格式错误：' + error for error in errors]
        for name, content in copies:
            candidates = targets.get(name, set())
            target = next(iter(candidates)) if len(candidates) == 1 else ''
            routed = self.sources.get(target)
            account = (routed.ilink_account or 'default') if routed else ''
            client = self.ilinks.get(account)
            copy_status, error = 'failed', 'unknown_or_ambiguous_name'
            if routed and client and content:
                prefix = 'ilink:' if account == 'default' else 'ilink:' + account + ':'
                async with self.send_lock:
                    for part in split_text(channel_text(content), 1800 - len(notice.encode('utf-8'))):
                        part = notice + part
                        try:
                            copy_status, error = await client.send(target.removeprefix(prefix), part, None)
                        except Exception as exc:
                            copy_status, error = 'unknown', type(exc).__name__
                        self.record('delivery', event_id=event_id, conversation=target, content=part,
                                    status=copy_status, platform='ilink', cc_name=name, cc_source=user,
                                    cc_session_id=session_id)
                        if copy_status != 'sent':
                            break
            elif routed:
                error = 'ilink_unavailable' if not client else 'empty_copy'
            if copy_status != 'sent':
                status = copy_status
                reason = {'unknown_or_ambiguous_name': '未找到唯一对应的 iLink 联系人',
                          'ilink_unavailable': 'iLink 未连接', 'empty_copy': '抄送正文为空'}.get(error)
                if error and error.startswith('ilink_rejected '):
                    reason = 'iLink 拒绝发送（' + error.removeprefix('ilink_rejected ') + '）'
                if reason is None:
                    reason = ('发送结果未确认' if copy_status == 'unknown' else '发送失败')
                    if error:
                        reason += f'（{error}）'
                failures.append(f'抄送给{name}未完成：{reason}。')
            log.log(logging.INFO if copy_status == 'sent' else logging.WARNING,
                    'iLink CC delivery: id=%s source=%s recipient=%s target=%s account=%s status=%s code=%s',
                    event_id[:12], json.dumps(source.label if source else user, ensure_ascii=False),
                    json.dumps(name, ensure_ascii=False), target, account, copy_status, error)
        if failures:
            await self.send_reply('\n'.join(failures), header, event_id, user, data, source)
        return status

    async def send_reply(self, text, header, event_id, user, data, source=None, progress=False, generated=()):
        if data.get('origin') != 'ilink':
            target = data.get('reply_target', '')
            routed = self.sources.get(user)
            if routed and routed.reply_to and user.endswith('@chatroom') and not target:
                target = routed.reply_to.removeprefix('wecom:')
            return await self.deliver(text, header, event_id,
                                      record_kind='progress' if progress else 'delivery', target=target)
        source = self.sources.get(user)
        account = (source.ilink_account or 'default') if source else 'default'
        client = self.ilinks.get(account)
        if client is None:
            return 'failed'
        prefix = 'ilink:' if account == 'default' else 'ilink:' + account + ':'
        peer = user.removeprefix(prefix)
        status = 'unknown'
        text, files = (text, []) if progress or data.get('welcome') else output_files(text)
        if not progress:
            unique = {}
            for path in [*files, *generated]:
                unique.setdefault(os.path.normcase(os.path.abspath(path)), path)
            files = list(unique.values())
        text = channel_text(text)
        async with self.send_lock:
            parts = split_text(('正在处理中：' if progress and not text.startswith('正在处理中：') else '') + text, 1800) if text.strip() or not files else []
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
        text = channel_text(text)
        status = 'unknown'
        for part in split_text(text, 1800 - len(header.encode('utf-8'))):
            status, error = await self.bot.send(header + part, target) if target else await self.bot.send(header + part)
            self.record(record_kind, event_id=event_id, content=header + part, status=status, target=target or self.settings.aibot.chat_id)
            log.info('WeCom delivery: id=%s kind=%s status=%s code=%s', event_id[:12], record_kind, status, error)
            if status != 'sent':
                break
        return status

    async def handle_daily(self):
        try:
            log.info('Daily briefing started')
            event_id, text = await self.daily.generate()
            self.health.request_errors.discard(self.settings.backend_name + " 每日简报请求异常（恢复待确认）")
            header = f"每日简报\n任务：{event_id}\n"
            self.daily.start_delivery()
            status = await self.send_model_reply(text, header, event_id, 'daily-briefing', {})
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
        accounts = {s.ilink_account or 'default' for s in self.sources.values()
                    if s.conversation.startswith('ilink:')}
        if not accounts: return
        from .ilink import ILinkClient, account_directory, take_welcome
        bot_ids = {client.credentials['ilink_bot_id'] for client in self.ilinks.values()}
        for account in sorted(accounts):
            allowed = {u for u, source in self.sources.items() if u.startswith('ilink:')
                       and (source.ilink_account or 'default') == account}
            if account in self.ilinks:
                self.ilink_allowed[account].update(allowed)
                continue
            client = None
            try:
                root = account_directory(self.settings.state_dir / 'ilink', account)
                client = ILinkClient(root, account=account)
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
                log.error('iLink startup failed: account=%s type=%s; login again manually', account, type(exc).__name__)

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

    async def watch_sources(self, db):
        path = self.settings.config_path
        if not path:
            return
        # Session restoration may take long enough for the panel to save new sources.
        stamp = self.source_stamp
        while True:
            await asyncio.sleep(1)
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
            self.sources = resolve_sources(db, tuple(s for s in self.settings.sources
                if s.ilink_account or self.settings.ilink or not s.conversation.startswith('ilink:')))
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
                self.daily = DailyBriefing(self.settings, server=self.server, progress_sender=lambda text, run_id:
                    self.deliver(text, f'每日简报助手\n任务：{run_id[:12]}\n正在处理中：\n', run_id, record_kind='progress'))
                self.daily.initialize(self.history.header['recorded_at'])
            await self.restore_bound_sessions()
            from .media import MediaReader
            self.media = MediaReader(db, self.settings.state_dir / 'media', forward_instructions=self.settings.added('forward_record'))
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
