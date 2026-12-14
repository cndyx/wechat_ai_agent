"""Forward public commentary and maintain iLink typing for the active task."""
import asyncio
import logging
import re

log = logging.getLogger(__name__)


async def typing(client, peer, context_token=None):
    """Refresh until the owning task cancels us, including while it awaits input."""
    ticket = None
    try:
        ticket = await client.typing_ticket(peer, context_token)
        if not ticket:
            return
        while True:
            await client.send_typing(peer, ticket, 1)
            await asyncio.sleep(5)
    except Exception as exc:
        log.warning('iLink typing unavailable: peer=%s type=%s', peer, type(exc).__name__)
    finally:
        if ticket:
            try:
                await client.send_typing(peer, ticket, 2)
            except Exception as exc:
                log.warning('iLink typing cancel failed: peer=%s type=%s', peer, type(exc).__name__)


class Progress:
    def __init__(self, send):
        self.send = send
        self.closed = False
        self.lock = asyncio.Lock()

    async def deliver(self, text):
        try:
            await self.send(text)
        except Exception as exc:
            log.warning('Progress unavailable: type=%s', type(exc).__name__)

    async def update(self, text):
        text = re.sub(r'^\s*::[\w-]+\{[^\n]*\}\s*$', '', text, flags=re.M).strip()
        if self.closed or not text:
            return
        async with self.lock:
            if not self.closed:
                await self.deliver(text)

    async def close(self):
        self.closed = True
