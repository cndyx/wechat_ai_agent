from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections import deque
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage, Attachment
from agent_bridge.parsers.codex import CodexParser

from .settings import Settings, Source
from .sessions import Sessions
from .text import split_text
from .history import MessageHistory

log = logging.getLogger(__name__)
GROUP_IDLE_SECONDS = 180
PRIVATE_MERGE_SECONDS = 5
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
        self.adapter = adapter or CodexAdapter(CodexAdapterSettings(
            model=settings.model, sandbox="full-access", approval_mode="never",
            base_instructions=settings.instructions))
        self.bot = None
        self.ilinks = {}
        self.ilink_tasks = []
        self.send_lock = asyncio.Lock()
        if settings.aibot:
            from .aibot import BotSender
            self.bot = BotSender(settings.aibot) if sender is None else sender
        self.sources: dict[str, Source] = {}
        self.self_id = ""
        self.loop = None
        self.pending = asyncio.Queue()
        self.personal_context = {}
        self.private_buffers = {}
        self.private_timers = {}
        self.group_context = {}
        self.group_deadlines = {}
        self.media = None
        self.wecom_seen = {}
        self.history = None
        self.daily = None
        self.source_adapters = {}
        self.injected_adapter = adapter
        self.active_task = None
        self.active_user = None
        self.reset_tasks = {}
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
            self.source_adapters[user] = CodexAdapter(CodexAdapterSettings(
                model=self.settings.model, sandbox='full-access', approval_mode='never',
                base_instructions=self.settings.effective_for(user, source.instructions)))
        return self.source_adapters[user]

    @staticmethod
    def is_personal(user, data):
        return user.startswith('wxid_') and not data.get('origin')

    @staticmethod
    def is_reset(data):
        content = data.get('content', '').strip()
        if data.get('origin') == 'wecom':
            content = re.sub(r'(?<!\S)@\S+\s*', '', content).strip()
        return data.get('kind') == '文本' and content == '/new'

    async def reset_conversation(self, event, interrupted=None):
        event_id, user, data = event
        source = self.sources.get(user)
        header = f'来源：{source.label}\n任务：{event_id[:12]}\n' if source else f'每日简报助手\n任务：{event_id[:12]}\n'
        try:
            if interrupted is not None:
                with suppress(asyncio.CancelledError):
                    await interrupted
            self.group_context.pop(user, None)
            self.group_deadlines.pop(user, None)
            if user == 'daily-briefing':
                await self.daily.reset_session()
            else:
                ids = {self.sessions.get(user), source.session_id, self.inflight_native.get(user)} - {None}
                for native_id in ids:
                    await asyncio.wait_for(self.adapter_for(user).archive_session(native_id), 60)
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
            self.record('session_reset', event_id=event_id, conversation=user)
            log.info('Session reset: id=%s', event_id[:12])
            await self.send_reply('已重置；旧对话已归档，下一条请求使用新对话。', header, event_id, user, data, source)
        except Exception as exc:
            log.error('Session reset failed: id=%s type=%s', event_id[:12], type(exc).__name__)
            await self.send_reply('重置未完成，请查看运行日志后重试。', header, event_id, user, data, source)

    def record(self, kind, **data):
        if self.history is not None:
            self.history.append(kind, **data)

    def clear_private(self, user):
        timer = self.private_timers.pop(user, None)
        if timer is not None: timer.cancel()
        self.private_buffers.pop(user, None)

    def flush_private(self, user):
        timer = self.private_timers.pop(user, None)
        if timer is not None: timer.cancel()
        batch = self.private_buffers.pop(user, [])
        if not batch: return
        event_id = hashlib.sha256(('private:' + ':'.join(item[0] for item in batch)).encode()).hexdigest()
        data = dict(kind='文本', content='', sender=batch[-1][2]['sender'], batch=batch)
        if batch[-1][2].get('origin') == 'wecom_private':
            data.update(origin='wecom_private', reply_target=batch[-1][2]['reply_target'])
        if batch[-1][2].get('origin') == 'ilink':
            data.update(origin='ilink', context_token=batch[-1][2]['context_token'])
        self.record('private_batch', event_id=event_id, conversation=user, message_ids=[item[0] for item in batch])
        log.info('Private batch queued: id=%s messages=%d', event_id[:12], len(batch))
        self.pending.put_nowait((event_id, user, data))

    def enqueue(self, event):
        self.health.remember(event)
        source = self.sources.get(event[1])
        self.record('received', event_id=event[0], conversation=event[1],
                    label=source.label if source else event[1],
                    data={k: v for k, v in event[2].items() if k != 'context_token'})
        event[2]["received_at"] = asyncio.get_running_loop().time()
        user, data = event[1], event[2]
        if self.is_personal(user, data):
            self.pending.put_nowait(event)
            return
        if data.get('origin') in {'ilink', 'wecom_private'}:
            content = data.get('content', '').strip()
            if data.get('kind') == '文本' and content.startswith('/'):
                if content != '/new':
                    data['management_command'] = True

        if event[2].get('management_command'):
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
            interrupted = self.active_task if self.active_user == event[1] else None
            if interrupted is not None: interrupted.cancel()
            self.reset_tasks[event[1]] = asyncio.create_task(self.reset_conversation(event, interrupted))
        elif (source and not event[1].endswith('@chatroom')
              and event[2].get('origin') != 'wecom' and not event[2].get('context_only')):
            user, data = event[1], event[2]
            self.private_buffers.setdefault(user, []).append(event)
            timer = self.private_timers.pop(user, None)
            if timer is not None: timer.cancel()
            if data['kind'] == '文本' and data['content'].rstrip().endswith('。'):
                self.flush_private(user)
            else:
                self.private_timers[user] = asyncio.get_running_loop().call_later(
                    PRIVATE_MERGE_SECONDS, self.flush_private, user)
        else:
            self.pending.put_nowait(event)

    async def next_event(self):
        # Drain received messages first, so new activity supersedes an idle deadline.
        while True:
            if not self.pending.empty():
                return self.pending.get_nowait()
            if self.daily and self.daily.due():
                return '', '', {'daily_briefing': True}
            if not self.group_deadlines:
                try:
                    return await asyncio.wait_for(self.pending.get(), 1 if self.daily else None)
                except asyncio.TimeoutError:
                    continue
            user = min(self.group_deadlines, key=self.group_deadlines.get)
            deadline = self.group_deadlines[user]
            delay = deadline - asyncio.get_running_loop().time()
            if delay <= 0:
                self.group_deadlines.pop(user)
                event_id = hashlib.sha256(f"idle:{user}:{deadline}".encode()).hexdigest()
                return event_id, user, {"kind": "文本", "sender": "relay",
                    "content": self.settings.added("idle_request", user), "silent_review": True}
            try:
                return await asyncio.wait_for(self.pending.get(), min(delay, 1) if self.daily else delay)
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
            direct = incoming(self, frame)
            if direct:
                if direct[0] in self.wecom_seen: return
                self.wecom_seen[direct[0]] = None
                if len(self.wecom_seen) > 512: self.wecom_seen.pop(next(iter(self.wecom_seen)))
                self.enqueue(direct)
                return
            request = quoted_instruction(frame, self.settings.aibot.chat_id)
            if request is None:
                request = unquoted_instruction(frame, self.settings.aibot.chat_id)
                if request is None or self.daily is None:
                    log.info('WeCom followup ignored: reason=no_matching_route')
                    return
                user = 'daily-briefing'
                data = dict(kind='文本', sender=request['sender'], content=request['content'],
                            origin='wecom', briefing_request=True)
            elif request.get('briefing_request'):
                if self.daily is None:
                    log.info('WeCom followup ignored: reason=briefing_disabled')
                    return
                user = 'daily-briefing'
                data = dict(kind='文本', sender=request['sender'], content=request['content'],
                            origin='wecom', briefing_request=True, quoted=request['quoted'])
            else:
                matches = [user for user, source in self.sources.items() if source.label == request['label']]
                if len(matches) != 1:
                    log.warning('WeCom followup ignored: reason=source_missing_or_ambiguous')
                    return
                user = matches[0]
                native_id = self.sessions.get(user) or self.sources[user].session_id
                if not native_id and not self.is_reset(dict(kind='文本', content=request['content'], origin='wecom')):
                    log.warning('WeCom followup ignored: reason=no_existing_session')
                    return
                data = dict(kind='文本', sender=request['sender'], content=request['content'],
                            origin='wecom', quoted=request['quoted'], native_id=native_id)
            event_id = hashlib.sha256(('wecom:' + self.settings.aibot.chat_id + ':' + request['msgid']).encode()).hexdigest()
            if event_id in self.wecom_seen:
                return
            self.wecom_seen[event_id] = None
            if len(self.wecom_seen) > 512:
                self.wecom_seen.pop(next(iter(self.wecom_seen)))
            self.enqueue((event_id, user, data))
            log.info('WeCom followup queued: id=%s quoted_task=%s', event_id[:12], request.get('quoted_task', 'daily-briefing'))
        except Exception as exc:
            log.warning('WeCom followup ignored: type=%s', type(exc).__name__)

    async def prepare_message(self, event_id, user, data):
        attachments = ()
        if data.get('origin') == 'ilink':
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
        if self.is_personal(user, data):
            if user not in self.sources: return
            content = data.get('content', '').strip()
            if data.get('kind') == '文本' and content.split(maxsplit=1)[:1] == ['/bind']:
                from .management import bind_personal
                try:
                    bind_personal(self, user, content)
                    log.info('Personal binding saved: id=%s source=%s', event_id[:12], json.dumps(self.sources[user].label, ensure_ascii=False))
                except ValueError as exc:
                    log.warning('Personal binding rejected: id=%s reason=%s', event_id[:12], exc)
                return
            prepared, attachments = await self.prepare_message(event_id, user, data)
            content = prepared['content'] if prepared['kind'] == '文本' else f"[{prepared['kind']}：未读取或解析该媒体内容]"
            self.personal_context.setdefault(user, []).append({
                'message_id': event_id, 'text': content, 'attachments': attachments,
                'create_time': data.get('create_time')})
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
        reset_task = self.reset_tasks.get(user)
        if reset_task is not None:
            await reset_task
            self.reset_tasks.pop(user, None)
        if self.is_reset(data):
            self.clear_private(user)
            await self.reset_conversation(event)
            return
        if data.get('daily_briefing'):
            await self.handle_daily()
            return
        if data.get('briefing_request'):
            try:
                text = await self.daily.respond(event_id, data)
                self.record('reply', event_id=event_id, conversation='daily-briefing',
                    label='每日简报', content=text, session_id=self.daily.state['session_id'])
                if text and text != NO_REPLY:
                    await self.deliver(text, f'每日简报助手\n任务：{event_id[:12]}\n', event_id)
            except Exception as exc:
                log.error('Reply failed: id=%s type=%s; resubmit manually', event_id[:12], type(exc).__name__)
            return
        source = self.sources.get(user)
        if source is None:
            return
        if data.get('batch'):
            contents, attachments = [], ()
            for item_id, _, item in data['batch']:
                prepared, media = await self.prepare_message(item_id, user, item)
                contents.append(prepared['content'] if prepared['kind'] == '文本' else
                                f"[{prepared['kind']}：已收到，未读取或解析该媒体内容]")
                attachments += media
            data = {**data, 'content': '\n\n'.join(contents)}
        else:
            data, attachments = await self.prepare_message(event_id, user, data)
        if data.get("context_only"):
            item = {"sender": data["sender"], "text": data["content"][:1000]}
            if attachments:
                item['attachments'] = attachments
            self.group_context.setdefault(user, deque(maxlen=50)).append(item)
            self.group_deadlines[user] = data.get("received_at", asyncio.get_running_loop().time()) + GROUP_IDLE_SECONDS
            return
        silent_review = data.get("silent_review", False)
        if silent_review and not self.group_context.get(user):
            return
        background = ()
        followup = data.get('origin') == 'wecom'
        if data["kind"] == "文本" and not followup:
            self.group_deadlines.pop(user, None)
            background = self.group_context.pop(user, ())
        log.info("Reply processing: id=%s source=%s mode=%s", event_id[:12], json.dumps(source.label, ensure_ascii=False),
                 "wecom_followup" if followup else "idle_review" if silent_review else "explicit")
        try:
            if data["kind"] != "文本":
                text = f"收到{data['kind']}消息。本版仅处理文字，未读取或解析该媒体内容。"
            else:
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
                    native = NativeSession(user, user, "codex", native_id,
                        str(self.settings.working_directory), model=self.settings.model)
                else:
                    if self.inflight_native.get(user):
                        await adapter.archive_session(self.inflight_native[user])
                        self.inflight_native.pop(user)
                    native = await asyncio.wait_for(adapter.create_session(user,
                        str(self.settings.working_directory)), self.settings.timeout)
                self.inflight_native[user] = native.native_session_id
                message = UnifiedMessage("wecom" if followup else "wechat-readonly", self.settings.account, user,
                    ConversationType.GROUP if user.endswith("@chatroom") else ConversationType.PRIVATE,
                    data["sender"], event_id, data["content"])
                prompt = data["content"]
                if followup:
                    prompt = (self.settings.added('wecom_followup', user) + '\n'
                              + json.dumps({'引用回复': data['quoted'], '本次明确要求': data['content']}, ensure_ascii=False))
                if background:
                    attachments += tuple(a for item in background for a in item.get('attachments', ()))
                    records = [{k: v for k, v in item.items() if k != 'attachments'} for item in background]
                    prompt = (self.settings.added('group_background', user) + '\n'
                              + json.dumps(records, ensure_ascii=False)
                              + "\n本次处理要求：\n" + prompt)
                if data.get('origin') == 'ilink':
                    for wxid, private_source in self.sources.items():
                        if not wxid.startswith('wxid_') or private_source.reply_to != user: continue
                        context = self.personal_context.pop(wxid, [])
                        if context:
                            records = [{k: v for k, v in item.items() if k != 'attachments'} for item in context]
                            prompt = (self.settings.added('personal_background', user) + '\n'
                                      + json.dumps({'来源': private_source.label, '消息': records}, ensure_ascii=False)
                                      + '\n本次 iLink 请求：\n' + prompt)
                            attachments += tuple(a for item in context for a in item['attachments'])
                            self.record('personal_context_submitted', event_id=event_id, conversation=user,
                                        source=wxid, message_ids=[item['message_id'] for item in context])
                if attachments:
                    prompt += ('\n' + self.settings.added('attachments', user) + '\n'
                        + json.dumps([{'kind': a.kind, 'name': a.name, 'path': a.path} for a in attachments], ensure_ascii=False))
                transport_instructions = ""
                if not silent_review and data.get("origin") != "ilink" and (user.endswith("@chatroom") or followup):
                    suffix = self.settings.added('group_explicit', user)
                    transport_instructions = "\n" + suffix if suffix else ""
                request = AgentRequest(prompt, AgentContext("", (), message), event_id,
                    transport_instructions=transport_instructions,
                    input_attachments=attachments)
                from .progress import Progress
                progress = Progress(lambda text: self.send_reply(text,
                    f"来源：{source.label}\n任务：{event_id[:12]}\n进度：\n", event_id, user, data, source, progress=True))
                try:
                    if data.get('origin') == 'ilink' and not silent_review:
                        progress.start_notice()
                    kwargs = {} if silent_review else {'on_progress': progress.update}
                    result = await asyncio.wait_for(adapter.run(native, request, **kwargs), self.settings.timeout)
                    self.health.request_errors.discard("Codex 请求异常（恢复待确认）：" + user)
                finally:
                    await progress.close()
                # An empty thread may not have a resumable rollout yet.
                # Persist a new binding only after its first successful turn.
                self.sessions.bind(user, native.native_session_id)
                if silent_review and not (getattr(result.final_result, "final_response", "") or "").strip():
                    log.info("WeCom suppressed: id=%s reason=empty_review", event_id[:12])
                    return
                text = CodexParser().parse_final(result).text
                self.record('reply', event_id=event_id, conversation=user,
                    label=source.label, content=text, session_id=native.native_session_id)
                if text.strip() == NO_REPLY:
                    log.info("WeCom suppressed: id=%s reason=no_reply", event_id[:12])
                    return
            header = f"来源：{source.label}\n任务：{event_id[:12]}\n"
            await self.send_reply(text, header, event_id, user, data, source)
        except Exception as exc:
            reason = 'conversation_busy' if 'active writer' in str(exc).lower() else type(exc).__name__
            log.error("Reply failed: id=%s type=%s; resubmit manually", event_id[:12], reason)
            self.record('error', event_id=event_id, conversation=user, reason=reason)
            if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
                self.health.request_errors.add("Codex 请求异常（恢复待确认）：" + user)
            if reason == 'conversation_busy' and not silent_review:
                await self.send_reply('对话被其他进程占用，请在管理面板检查并解除占用。',
                                      f'来源：{source.label}\n任务：{event_id[:12]}\n',
                                      event_id, user, data, source)

    async def send_reply(self, text, header, event_id, user, data, source=None, progress=False):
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
        async with self.send_lock:
            for part in split_text(('进度：' if progress and not text.startswith('进度') else '') + text, 1800):
                status, error = await client.send(peer, part, data.get('context_token'))
                self.record('progress' if progress else 'delivery', event_id=event_id,
                    conversation=user, content=part, status=status, platform='ilink')
                log.info('iLink delivery: account=%s id=%s source=%s kind=%s status=%s code=%s',
                    account, event_id[:12], json.dumps(source.label if source else user, ensure_ascii=False),
                    'progress' if progress else 'delivery', status, error)
                if status != 'sent': break
        return status

    async def deliver(self, text, header, event_id, record_kind='delivery', target=''):
        async with self.send_lock:
            return await self._deliver(text, header, event_id, record_kind, target)

    async def _deliver(self, text, header, event_id, record_kind, target):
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
            event_id, text, complete = await self.daily.generate()
            self.health.request_errors.discard("Codex 每日简报请求异常（恢复待确认）")
            header = f"每日简报{'（未完成）' if not complete else ''}\n任务：{event_id}\n"
            status = await self.deliver(text, header, event_id)
            self.daily.delivered(status)
            log.info('Daily briefing finished: complete=%s delivery=%s', complete, status)
        except Exception as exc:
            if self.daily.state.get('delivery') == '尚未发送' and self.daily.state.get('status') in {'已生成', '未完成，范围未推进'}:
                self.daily.delivered('unknown')
            log.error('Daily briefing failed: type=%s; retry manually', type(exc).__name__)
            if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
                self.health.request_errors.add('Codex 每日简报请求异常（恢复待确认）')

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
        from .ilink import ILinkClient, account_directory
        bot_ids = set()
        for account in sorted(accounts):
            client = None
            try:
                client = ILinkClient(account_directory(self.settings.state_dir / 'ilink', account), account=account)
                bot_id = client.credentials['ilink_bot_id']
                if bot_id in bot_ids:
                    raise ValueError('Duplicate iLink bot login')
                bot_ids.add(bot_id)
                allowed = {u for u, s in self.sources.items() if u.startswith('ilink:')
                           and (s.ilink_account or 'default') == account}
                self.ilinks[account] = client
                self.ilink_tasks.append(asyncio.create_task(client.receive(self.enqueue, allowed)))
            except Exception as exc:
                if client is not None: await client.close()
                log.error('iLink startup failed: account=%s type=%s; login again manually', account, type(exc).__name__)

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
            self.self_id = db.get_self_info()["username"]
            self.sources = resolve_sources(db, tuple(s for s in self.settings.sources
                if s.ilink_account or self.settings.ilink or not s.conversation.startswith('ilink:')))
            from .management import save_source
            for person in self.accounts.read():
                wxid = person.get('wechat_id')
                if wxid and (person.get('wecom_userid') or person.get('ilink_conversation')) and wxid not in self.sources:
                    save_source(self, Source(wxid, person['name']))
            await self.reconcile_sessions()
            self.history = MessageHistory(self.settings.state_dir / 'messages.jsonl', self.settings.account)
            self.record('service_start', sources=[{'conversation': u, 'label': s.label} for u, s in self.sources.items()])
            if self.settings.daily_briefing:
                from .daily import DailyBriefing
                self.daily = DailyBriefing(self.settings, progress_sender=lambda text, run_id:
                    self.deliver(text, f'每日简报助手\n任务：{run_id[:12]}\n进度：\n', run_id, record_kind='progress'))
                self.daily.initialize(self.history.header['recorded_at'])
            from .media import MediaReader
            self.media = MediaReader(db, self.settings.state_dir / 'media', forward_instructions=self.settings.added('forward_record'))
            self.loop = asyncio.get_running_loop()
            if self.bot:
                self.bot.on_text(self.ingest_wecom)
            listener = Listener(db, interval=0.5, persist_interval=0,
                watermark_file=str(self.settings.state_dir / "listener-watermark.json"))
            self.listener = listener
            for user in self.sources:
                if not user.startswith(('ilink:', 'wecom:')):
                    listener.add_listener(user, self.ingest)
            listener.save_watermark(force=True)
            listener.start()
            await self.start_ilinks()
            self.health_task = asyncio.create_task(self.health.run())
            if self.bot and self.settings.discover_groups:
                from .management import discover
                self.discovery_task = asyncio.create_task(discover(self, db))
            log.info("Relay ready: sources=%d personal_wechat_sender=absent sandbox=full-access approval=never", len(self.sources))
            while True:
                event = await self.next_event()
                self.active_user = 'daily-briefing' if event[2].get('daily_briefing') else event[1]
                self.active_task = asyncio.create_task(self.handle(event))
                try:
                    await self.active_task
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling(): raise
                finally:
                    self.active_task = None
                    self.active_user = None
        finally:
            if self.health_task:
                self.health_task.cancel()
                await asyncio.gather(self.health_task, return_exceptions=True)
            self.loop = None
            if self.discovery_task:
                self.discovery_task.cancel()
                await asyncio.gather(self.discovery_task, return_exceptions=True)
            for user in list(self.private_buffers): self.clear_private(user)
            for task in self.reset_tasks.values():
                if not task.done(): task.cancel()
            await asyncio.gather(*self.reset_tasks.values(), return_exceptions=True)
            for task in self.ilink_tasks: task.cancel()
            await asyncio.gather(*self.ilink_tasks, return_exceptions=True)
            for client in self.ilinks.values(): await client.close()
            if listener is not None:
                await asyncio.to_thread(listener.stop)
            if self.bot:
                self.bot.close()
            if self.daily:
                await self.daily.adapter.close()
            self.record('service_stop')
            for adapter in self.source_adapters.values():
                await adapter.close()
            await self.adapter.close()
