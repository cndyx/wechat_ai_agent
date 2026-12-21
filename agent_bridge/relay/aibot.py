"""Thin official SDK adapter with connection-only reconnects; no message retries."""
from __future__ import annotations

import asyncio
import json
import logging
import re

from .settings import BotSettings

log = logging.getLogger(__name__)


class QuietSDKLogger:
    # SDK debug logs contain complete received frames; never forward them.
    def debug(self, *args): pass
    def info(self, *args): pass
    def warn(self, *args): pass
    def error(self, *args): pass


class BotSender:
    def __init__(self, settings: BotSettings, client=None):
        if client is None:
            from aibot import WSClient, WSClientOptions
            bot_id, secret = settings.credentials()
            client = WSClient(WSClientOptions(bot_id=bot_id, secret=secret,
                max_reconnect_attempts=0, logger=QuietSDKLogger()))
        self.client = client
        self.ready = False
        self.auth = None
        self.reconnect_task = None
        self.closed = False
        self.client.on("authenticated", self._authenticated)
        self.client.on("error", self._error)
        self.client.on("disconnected", self._disconnected)

    def _authenticated(self):
        self.ready = True
        if self.auth is not None and not self.auth.done():
            self.auth.set_result(None)
        log.info("WeCom bot authenticated")

    def _error(self, error):
        log.error("WeCom bot error: type=%s", type(error).__name__)
        if self.auth is not None and not self.auth.done():
            self.auth.set_exception(ConnectionError("WeCom bot authentication/connection failed"))

    def _disconnected(self, *args):
        self.ready = False
        if not self.closed:
            log.warning("WeCom bot disconnected; reconnecting every 30s")
            if self.reconnect_task is None or self.reconnect_task.done():
                self.reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self):
        while not self.closed and not self.ready:
            await asyncio.sleep(30)
            if self.closed: return
            try:
                await self.start()
            except Exception as exc:
                log.warning('WeCom reconnect failed: type=%s; retry in 30s', type(exc).__name__)

    async def start(self):
        self.auth = asyncio.get_running_loop().create_future()
        try:
            await asyncio.wait_for(self.client.connect(), 20)
            await asyncio.wait_for(self.auth, 15)
        except BaseException:
            self.ready = False
            self.client.disconnect()
            if self.auth.done() and not self.auth.cancelled():
                self.auth.exception()
            raise

    async def send(self, text, chat_id):
        if not self.ready:
            return "failed", "bot_disconnected"
        try:
            result = await asyncio.wait_for(self.client.send_message(chat_id,
                {"msgtype": "markdown", "markdown": {"content": text}}), 15)
        except Exception as exc:
            # The SDK turns negative server ACKs into RuntimeError; keep only the code.
            match = re.search(r"Reply ack error: errcode=(-?\d+),", str(exc))
            if match and int(match[1]) != 0:
                return "failed", f"wecom_{match[1]}"
            return "unknown", "bot_delivery_unconfirmed"
        code = result.get("errcode") if isinstance(result, dict) else None
        if type(code) is not int:
            return "unknown", "invalid_api_response"
        return ("sent", None) if code == 0 else ("failed", f"wecom_{code}")

    def close(self):
        self.closed = True
        if self.reconnect_task is not None:
            self.reconnect_task.cancel()
        self.ready = False
        self.client.disconnect()

    def on_message(self, handler):
        for kind in ('text', 'image', 'file', 'mixed', 'voice'):
            self.client.on('message.' + kind, handler)

    async def message_media(self, body, directory, settings):
        from .media import store_attachment
        items = (body.get('mixed') or {}).get('msg_item', []) if body['msgtype'] == 'mixed' else [body]
        lines, attachments = [], []
        has_text = False
        for index, item in enumerate(items):
            kind = item.get('msgtype')
            part = item.get(kind) or {}
            if kind in ('text', 'voice'):
                text = (part.get('content') or '').strip()
                if text:
                    lines.append(settings.added('ilink_voice', message=dict(transcript=text))
                                 if kind == 'voice' else text)
                    has_text = True
            elif kind in ('image', 'file'):
                try:
                    url = part['url']
                    if not url.startswith('https://'):
                        raise ValueError('Invalid WeCom attachment URL')
                    plain, name = await self.client.download_file(url, part.get('aeskey'))
                    attachment = await asyncio.to_thread(store_attachment, directory, index, plain, kind, name)
                    attachments.append(attachment)
                except Exception as exc:
                    log.warning('WeCom attachment unavailable: type=%s', type(exc).__name__)
                    lines.append(settings.added('media_unavailable', file=dict(type='图片/文件', reason='下载或解密失败')))
        return dict(content='\n'.join(lines), attachments=attachments, has_text=has_text)
