"""Thin official SDK adapter with connection-only reconnects; no message retries."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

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
        self.settings = settings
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

    async def send(self, text, chat_id=None):
        if not self.ready:
            return "failed", "bot_disconnected"
        try:
            result = await asyncio.wait_for(self.client.send_message(chat_id or self.settings.chat_id,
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

    async def private_media(self, body, directory):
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
                    lines.append(('[语音转写] ' if kind == 'voice' else '') + text)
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
                    lines.append('[图片/文件：下载或解密失败，未读取内容]')
        return dict(content='\n'.join(lines), attachments=attachments, has_text=has_text)


def quoted_instruction(frame, chat_id):
    """Parse only a text quote of our existing reply header in the configured group."""
    body = frame.get('body')
    if not isinstance(body, dict) or body.get('chattype') != 'group' or body.get('chatid') != chat_id:
        return None
    if body.get('msgtype') != 'text':
        return None
    quote = body.get('quote')
    if not isinstance(quote, dict) or quote.get('msgtype') != 'text':
        return None
    quoted = (quote.get('text') or {}).get('content', '')
    content = (body.get('text') or {}).get('content', '')
    sender = (body.get('from') or {}).get('userid', '')
    msgid = body.get('msgid', '')
    if not all(isinstance(value, str) and value.strip() for value in (quoted, content, sender, msgid)):
        return None
    header = re.match(r'^来源[：:]\s*([^\r\n]+)\r?\n任务[：:]\s*([0-9a-f]{12})\s*(?:\r?\n|$)', quoted.strip())
    daily_header = re.match(r'^每日简报(?:（未完成）|助手)?\r?\n任务[：:]\s*([0-9a-f]{12})\s*(?:\r?\n|$)', quoted.strip())
    if daily_header and re.search(r'(?:^|\s)@\S+', content) and not re.fullmatch(r'(?:@\S+\s*)+', content.strip()):
        return dict(briefing_request=True, quoted_task=daily_header[1], quoted=quoted,
                    content=content.strip(), sender=sender, msgid=msgid)
    if not header or re.fullmatch(r'(?:@\S+\s*)+', content.strip()):
        return None
    return dict(label=header[1].strip(), quoted_task=header[2], quoted=quoted,
                content=content.strip(), sender=sender, msgid=msgid)


def unquoted_instruction(frame, chat_id):
    """Unquoted group mentions go to the briefing chat, never to a guessed source."""
    body = frame.get('body')
    if not isinstance(body, dict) or body.get('chattype') != 'group' or body.get('chatid') != chat_id:
        return None
    if body.get('msgtype') != 'text' or body.get('quote'):
        return None
    content = (body.get('text') or {}).get('content', '')
    sender = (body.get('from') or {}).get('userid', '')
    msgid = body.get('msgid', '')
    if not all(isinstance(v, str) and v.strip() for v in (content, sender, msgid)):
        return None
    if not re.search(r'(?:^|\s)@\S+', content) or re.fullmatch(r'(?:@\S+\s*)+', content.strip()):
        return None
    return dict(content=content.strip(), sender=sender, msgid=msgid)


def binding_candidate(frame, code):
    body = frame.get("body", {})
    if (body.get("chattype") == "group" and body.get("chatid")
            and body.get("msgtype") == "text"
            and code in body.get("text", {}).get("content", "").split()):
        return {"chat_id": body["chatid"], "sender_id": body.get("from", {}).get("userid", "")}
    return None


async def probe(output: Path, code: str, timeout: float):
    """Require an explicit group test code before storing or sending to any destination."""
    sender = BotSender(BotSettings("pending"))
    target = asyncio.get_running_loop().create_future()
    def receive(frame):
        candidate = binding_candidate(frame, code)
        if candidate and not target.done():
            target.set_result(candidate)
    sender.client.on("message.text", receive)
    try:
        await sender.start()
        print("AUTHENTICATED; waiting for group test code", flush=True)
        binding = await asyncio.wait_for(target, timeout)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(binding, ensure_ascii=False), encoding="utf-8")
        sender.settings = BotSettings(binding["chat_id"])
        status, error = await sender.send("连接测试成功：企业微信智能机器人已接通。此为测试消息，个人微信未发送任何消息。")
        print(f"GROUP_BOUND; delivery={status}; code={error}", flush=True)
        return 0 if status == "sent" else 1
    finally:
        sender.close()
        await asyncio.sleep(0)  # Allow SDK disconnect task to run.


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Authenticate and bind one WeCom test group")
    parser.add_argument("--output", type=Path, default=Path("relay-data/bot-target.json"))
    parser.add_argument("--code", required=True)
    parser.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args()
    if len(args.code) < 8:
        parser.error("Use a unique test code of at least 8 characters")
    try:
        return asyncio.run(probe(args.output, args.code, args.timeout))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"Probe stopped: {type(exc).__name__}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
