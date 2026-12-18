"""Small in-memory outage timer and best-effort administrator notifications."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

import psutil

from .window_maintenance import WindowMaintenance

log = logging.getLogger(__name__)
ALERT_AFTER = 30 * 60
CHECK_INTERVAL = 30


class Outages:
    def __init__(self):
        self.since = {}
        self.notified = set()

    def observe(self, states, now):
        for name in set(self.since) - {k for k, online in states.items() if not online}:
            self.since.pop(name, None)
            self.notified.discard(name)
        for name, online in states.items():
            if not online:
                self.since.setdefault(name, now)
        return [name for name, start in self.since.items()
                if now - start >= ALERT_AFTER and name not in self.notified]


def local_alert(text):
    """Do not block the listener or require the management panel to be open."""
    log.error('Administrator alert: %s', text)
    if os.name == 'nt':
        def show():
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, 'Agent Bridge 报警', 0x40 | 0x10000)
        threading.Thread(target=show, name='bridge-alert', daemon=True).start()


class HealthMonitor:
    def __init__(self, service):
        self.service = service
        self.outages = Outages()
        self.windows = WindowMaintenance(service.settings, server=getattr(service.adapter, 'server', None))
        self.request_errors = set()
        self.contexts = {}  # Only administrator iLink reply contexts, never persisted.

    def admins(self):
        return [p for p in self.service.accounts.read() if p.get('bridge_admin') is True]

    def admin_ilinks(self):
        return {s.reply_to for p in self.admins()
                if (s := self.service.sources.get(p.get('wechat_id'))) and s.reply_to.startswith('ilink:')}

    def remember(self, event):
        if event[2].get('origin') == 'ilink' and event[1] in self.admin_ilinks():
            self.contexts[event[1]] = event[2].get('context_token')

    def states(self):
        s = self.service
        states = {'企微机器人': bool(s.bot and s.bot.ready)}
        accounts = {v.ilink_account or 'default' for u, v in s.sources.items() if u.startswith('ilink:')}
        for account in accounts:
            states['iLink ' + account] = bool(s.ilinks.get(account) and s.ilinks[account].ready)
        if any(not u.startswith(('wecom:', 'ilink:')) for u in s.sources):
            thread = getattr(s.listener, '_thread', None)
            states['个人微信监听线程'] = bool(thread and thread.is_alive())
            states['个人微信客户端进程'] = any(
                (p.info['name'] or '').lower() in {'weixin.exe', 'wechat.exe'}
                for p in psutil.process_iter(['name']))
        states.update({name: False for name in self.request_errors})
        return states

    async def notify(self, text):
        s = self.service
        for person in self.admins():
            if s.bot and s.bot.ready and person.get('wecom_userid'):
                try:
                    async with s.send_lock:
                        status, _ = await asyncio.wait_for(s.bot.send(text, person['wecom_userid']), 20)
                    if status == 'sent':
                        log.warning('Administrator alert sent: channel=wecom')
                        return
                except Exception as exc:
                    log.warning('Administrator alert failed: channel=wecom type=%s', type(exc).__name__)
        for user in self.admin_ilinks():
            source = s.sources.get(user)
            account = source.ilink_account or 'default'
            client = s.ilinks.get(account)
            token = self.contexts.get(user)
            if client and client.ready and token:
                prefix = 'ilink:' if account == 'default' else 'ilink:' + account + ':'
                try:
                    async with s.send_lock:
                        status, _ = await asyncio.wait_for(client.send(user.removeprefix(prefix), text, token), 20)
                    if status == 'sent':
                        log.warning('Administrator alert sent: channel=ilink')
                        return
                except Exception as exc:
                    log.warning('Administrator alert failed: channel=ilink type=%s', type(exc).__name__)
        local_alert(text + '\n远程通知未确认送达，请检查管理面板。')

    async def check(self, states=None, now=None):
        due = self.outages.observe(self.states() if states is None else states, time.monotonic() if now is None else now)
        if due:
            text = 'Bridge 报警：以下部分已连续异常至少 30 分钟：\n' + '\n'.join(due)
            log.error('Health alert: components=%s', ', '.join(due))
            await self.notify(text)
            self.outages.notified.update(due)

    async def run(self):
        try:
            while True:
                try:
                    await self.check()
                except Exception as exc:
                    log.error('Health monitor failed: type=%s', type(exc).__name__)
                await asyncio.sleep(CHECK_INTERVAL)
        finally:
            await self.windows.close()
