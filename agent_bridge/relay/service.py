from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path

from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
from agent_bridge.models import AgentContext, AgentRequest, ConversationType, NativeSession, UnifiedMessage
from agent_bridge.parsers.codex import CodexParser

from .settings import Settings, Source
from .sessions import Sessions
from .wecom import WeComSender, split_text

log = logging.getLogger(__name__)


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
    def __init__(self, settings: Settings, sessions: Sessions, adapter=None, sender=None):
        self.settings, self.sessions = settings, sessions
        self.adapter = adapter or CodexAdapter(CodexAdapterSettings(
            model=settings.model, sandbox="read-only", approval_mode="deny_all",
            base_instructions=settings.instructions))
        self.sender = sender or WeComSender()
        self.sources: dict[str, Source] = {}
        self.self_id = ""
        self.loop = None
        self.pending = asyncio.Queue()
        self.last_send = None

    def ingest(self, raw, _listener):
        # Listener callbacks run in another thread. Only hand off in memory;
        # acknowledgment means received, not successfully replied.
        try:
            event = accept(raw, self.sources, self.self_id, self.settings.account)
            if event and self.loop is not None:
                self.loop.call_soon_threadsafe(self.pending.put_nowait, event)
        except Exception as exc:
            log.error("Message skipped: type=%s", type(exc).__name__)

    async def handle(self, event):
        event_id, user, data = event
        source = self.sources.get(user)
        if source is None:
            return
        try:
            if data["kind"] != "文本":
                text = f"收到{data['kind']}消息。本版仅处理文字，未读取或解析该媒体内容。"
            else:
                native_id = self.sessions.get(user)
                if source.session_id and native_id and native_id != source.session_id:
                    raise RuntimeError("Configured session conflicts with saved binding")
                native_id = native_id or source.session_id
                if native_id:
                    native = NativeSession(user, user, "codex", native_id,
                        str(self.settings.working_directory), model=self.settings.model)
                else:
                    native = await asyncio.wait_for(self.adapter.create_session(user,
                        str(self.settings.working_directory)), self.settings.timeout)
                self.sessions.bind(user, native.native_session_id)
                message = UnifiedMessage("wechat-readonly", self.settings.account, user,
                    ConversationType.GROUP if user.endswith("@chatroom") else ConversationType.PRIVATE,
                    data["sender"], event_id, data["content"])
                request = AgentRequest(data["content"], AgentContext("", (), message), event_id,
                    transport_instructions="回复由程序转发到指定企业微信群。不要自行调用消息发送工具。")
                result = await asyncio.wait_for(self.adapter.run(native, request), self.settings.timeout)
                text = CodexParser().parse_final(result).text
            header = f"来源：{source.label}\n任务：{event_id[:12]}\n"
            for part in split_text(text, 1800 - len(header.encode("utf-8"))):
                loop = asyncio.get_running_loop()
                if self.last_send is not None:
                    await asyncio.sleep(max(0, 3.2 - (loop.time() - self.last_send)))
                self.last_send = loop.time()
                status, error = await asyncio.to_thread(self.sender.send, source.webhook_env, header + part)
                log.info("WeCom delivery: id=%s status=%s code=%s", event_id[:12], status, error)
                if status != "sent":
                    break  # One attempt only; do not send the remaining fragments.
        except Exception as exc:
            log.error("Reply failed: id=%s type=%s; resubmit manually", event_id[:12], type(exc).__name__)

    async def run(self):
        from agent_bridge.channels.wechat_database import open_wechat_database
        from wechatauto.db import Listener
        listener = None
        try:
            db = await asyncio.to_thread(open_wechat_database, self.settings.account)
            db.workdir = str(self.settings.state_dir / "database-cache")
            Path(db.workdir).mkdir(parents=True, exist_ok=True)
            self.self_id = db.get_self_info()["username"]
            self.sources = resolve_sources(db, self.settings.sources)
            self.loop = asyncio.get_running_loop()
            listener = Listener(db, interval=0.5,
                watermark_file=str(self.settings.state_dir / "listener-watermark.json"))
            for user in self.sources:
                listener.add_listener(user, self.ingest)
            listener.save_watermark(force=True)
            listener.start()
            log.info("Relay ready: sources=%d personal_wechat_sender=absent", len(self.sources))
            while True:
                await self.handle(await self.pending.get())
        finally:
            self.loop = None
            if listener is not None:
                await asyncio.to_thread(listener.stop)
            await self.adapter.close()
