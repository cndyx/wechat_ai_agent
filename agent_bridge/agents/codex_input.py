"""Adapt SDK server questions without blocking its stdout reader."""
import asyncio
import logging

log = logging.getLogger(__name__)


def install_input_handler(client, handler, pending):
    # This SDK version handles server requests synchronously on its reader thread.
    # Intercept only questions; keep the SDK's routing for all other messages.
    sync = client._client._sync
    read = sync._read_message
    loop = asyncio.get_running_loop()

    async def answer(message):
        try:
            result = await handler(message.get('params') or {})
        except asyncio.CancelledError:
            result = {'answers': {}}
        except Exception as exc:
            log.error('Codex input failed: type=%s', type(exc).__name__)
            result = {'answers': {}}
        try:
            sync._write_message({'id': message['id'], 'result': result})
        except Exception as exc:
            log.warning('Codex input response unavailable: type=%s', type(exc).__name__)

    def schedule(message):
        task = asyncio.create_task(answer(message))
        pending.add(task)
        task.add_done_callback(pending.discard)

    def read_message():
        while True:
            message = read()
            if message.get('method') != 'item/tool/requestUserInput' or 'id' not in message:
                return message
            loop.call_soon_threadsafe(schedule, message)

    sync._read_message = read_message
