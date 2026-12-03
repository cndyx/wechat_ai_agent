from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from pathlib import Path

from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage
from agent_bridge.parsers.codex import CodexParser

from .settings import Settings, Source
from .store import Store
from .wecom import WeComSender, split_text

log = logging.getLogger(__name__)


def durable_listener(listener_type, db, fatal, watermark_file):
    # Upstream acknowledges even after exhausting callback retries. Freeze
    # all acknowledgments after an inbox write failure until a clean restart.
    class DurableListener(listener_type):
        def _commit_watermark(self, user, seq):
            if not fatal.is_set():
                super()._commit_watermark(user, seq)
    return DurableListener(db, interval=0.5, watermark_file=watermark_file)


def resolve_sources(db, sources: tuple[Source, ...]) -> dict[str, Source]:
    resolved = {}
    for source in sources:
        if source.conversation.startswith("wxid_") or source.conversation.endswith("@chatroom"):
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
    if kind not in {"文本", "图片", "文件", "视频", "语音"}:
        return None
    content = str(raw.get("content", ""))
    if sender and content.startswith(sender + ":\n"):
        content = content[len(sender) + 2:]
    if source.prefix:
        if not content.startswith(source.prefix):
            return None
        content = content[len(source.prefix):].lstrip()
    if not raw.get("sort_seq") or raw.get("local_id") is None:
        raise ValueError("Message identity missing")
    identity = [account, user, str(raw.get("shard", "")), str(raw["local_id"]), str(raw["sort_seq"])]
    event_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return event_id, user, {"content": content, "kind": kind, "sender": sender}


class Service:
    def __init__(self, settings: Settings, store: Store, adapter=None, sender=None):
        self.settings, self.store = settings, store
        store.ensure_account(settings.account)
        # No GUI channel, personal sender, dispatcher desktop commands, or companion.
        self.adapter = adapter or CodexAdapter(CodexAdapterSettings(
            model=settings.model, sandbox="read-only", approval_mode="deny_all",
            base_instructions=settings.instructions))
        self.sender = sender or WeComSender()
        self.sources: dict[str, Source] = {}
        self.self_id = ""
        self.listener = None
        self.fatal = threading.Event()

    def ingest(self, raw, _listener):
        try:
            if self.fatal.is_set():
                raise RuntimeError("Ingress halted")
            event = accept(raw, self.sources, self.self_id, self.settings.account)
            if event:
                self.store.enqueue(*event)  # Durable commit BEFORE listener acknowledgment.
        except Exception:
            self.fatal.set()
            raise RuntimeError("Inbox persistence failed; relay must stop") from None

    async def process_one(self):
        event = self.store.next_inbox()
        if not event:
            return False
        source = self.sources.get(event["source"])
        if source is None:
            self.store.finish(event, "", [], "source_removed")
            return True
        data = json.loads(event["payload"])
        error = None
        if data["kind"] != "文本":
            text = f"收到{data['kind']}消息。本版仅处理文字，未读取或解析该媒体内容。"
        else:
            try:
                native_id = self.store.native(event["source"])
                if source.session_id and native_id and native_id != source.session_id:
                    raise RuntimeError("Configured session conflicts with saved binding")
                native_id = native_id or source.session_id
                if native_id:
                    native = NativeSession(event["source"], event["source"], "codex", native_id,
                                           str(self.settings.working_directory), model=self.settings.model)
                else:
                    native = await asyncio.wait_for(self.adapter.create_session(event["source"],
                        str(self.settings.working_directory)), self.settings.timeout)
                    self.store.bind(event["source"], native.native_session_id)
                message = UnifiedMessage("wechat-readonly", self.settings.account, event["source"],
                    ConversationType.GROUP if event["source"].endswith("@chatroom") else ConversationType.PRIVATE,
                    data["sender"], event["id"], data["content"])
                request = AgentRequest(data["content"], AgentContext("", (), message), event["id"],
                    transport_instructions="\n回复将由程序转发到指定企业微信群。不要自行调用消息发送工具。")
                result = await asyncio.wait_for(self.adapter.run(native, request), self.settings.timeout)
                self.store.bind(event["source"], native.native_session_id)
                text = CodexParser().parse_final(result).text
            except asyncio.TimeoutError:
                error, text = "agent_timeout", "Codex 处理超时，请稍后重新提交。"
            except Exception as exc:
                error = type(exc).__name__
                text = "Codex 处理失败，请检查本机日志中的错误类型和会话是否被桌面端占用。"
                log.error("Agent job failed: event=%s type=%s", event["id"][:12], error)
        # Route keys refer to environment variables; secrets never enter the database.
        header = f"来源：{source.label}\n任务：{event['id'][:12]}\n"
        chunks = [header + part for part in split_text(text, max(4, 1800 - len(header.encode('utf-8'))))]
        self.store.finish(event, source.webhook_env, chunks, error)
        return True

    async def deliver_one(self):
        item = self.store.next_outbox()
        if not item:
            return False
        if item["route"] not in {s.webhook_env for s in self.sources.values()}:
            self.store.delivery(item, "failed", "route_removed")
            return True
        status, error = await asyncio.to_thread(self.sender.send, item["route"], item["text"])
        if status == "retry":
            status = "pending" if item["attempts"] < 3 else "failed"
        self.store.delivery(item, status, error)
        log.info("WeCom delivery: id=%s status=%s code=%s", item["id"][:16], status, error)
        return True

    async def run(self):
        # Imported lazily: --check, --status and offline tests never touch WeChat.
        from agent_bridge.channels.wechat_database import open_wechat_database
        from wechatauto.db import Listener
        db = await asyncio.to_thread(open_wechat_database, self.settings.account)
        db.workdir = str(self.settings.state_dir / "database-cache")
        Path(db.workdir).mkdir(parents=True, exist_ok=True)
        self.self_id = db.get_self_info()["username"]
        self.sources = resolve_sources(db, self.settings.sources)
        self.listener = durable_listener(Listener, db, self.fatal,
            str(self.settings.state_dir / "listener-watermark.json"))
        for user in self.sources:
            self.listener.add_listener(user, self.ingest)
        self.listener.save_watermark(force=True)
        self.listener.start()
        log.info("Relay ready: sources=%d personal_wechat_sender=absent", len(self.sources))
        async def generate():
            while not self.fatal.is_set():
                if not await self.process_one():
                    await asyncio.sleep(0.25)
        async def deliver():
            while not self.fatal.is_set():
                if not await self.deliver_one():
                    await asyncio.sleep(0.25)
        async def watch_ingress():
            while not self.fatal.is_set():
                await asyncio.sleep(0.1)
            raise RuntimeError("Relay stopped after inbox persistence error")
        tasks = [asyncio.create_task(generate()), asyncio.create_task(deliver()),
                 asyncio.create_task(watch_ingress())]
        try:
            await asyncio.gather(*tasks)
            if self.fatal.is_set():
                raise RuntimeError("Relay stopped after inbox persistence error")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.to_thread(self.listener.stop)
            await self.adapter.close()
