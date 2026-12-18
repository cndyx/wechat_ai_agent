"""Local OpenCode v2 server shared by the relay's conversation adapters."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess

import httpx


def opencode_command() -> list[str]:
    path = shutil.which('opencode')
    if not path:
        raise FileNotFoundError('未找到 OpenCode CLI，请安装 OpenCode 2 并加入 PATH。')
    # Run the npm executable directly so the process handle belongs to the server.
    if Path(path).suffix.lower() == '.cmd':
        binary = Path(path).parent / 'node_modules/@opencode/cli/bin/opencode.exe'
        if binary.is_file():
            path = str(binary)
    return [path]


def _windows_job(pid):
    # The Windows panel stops the relay with TerminateProcess, bypassing finally.
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, '')
    kind = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, kind)
    limits['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, kind, limits)
    process = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
    win32job.AssignProcessToJobObject(job, process)
    return job


class OpenCodeServer:
    def __init__(self, directory):
        self.directory = directory
        self.lock = asyncio.Lock()
        self.process = self.client = self.job = None

    async def connect(self):
        async with self.lock:
            if self.client and self.process.returncode is None:
                return self.client
            await self.close()
            password = secrets.token_urlsafe(32)
            self.process = await asyncio.create_subprocess_exec(
                *opencode_command(), 'serve', '--hostname', '127.0.0.1', '--port', '0',
                cwd=self.directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                env=dict(os.environ, OPENCODE_SERVER_USERNAME='opencode', OPENCODE_SERVER_PASSWORD=password),
            )
            try:
                if os.name == 'nt':
                    self.job = _windows_job(self.process.pid)
                url = await asyncio.wait_for(self._address(), 30)
                self.client = httpx.AsyncClient(base_url=url, auth=('opencode', password),
                                                trust_env=False, timeout=30)
                return self.client
            except BaseException:
                await self.close()
                raise

    async def _address(self):
        async for line in self.process.stdout:
            match = re.search(rb'http://127\.0\.0\.1:\d+', line)
            if match:
                return match[0].decode()
        raise RuntimeError('OpenCode 服务启动失败，请检查本机 OpenCode 2 配置。')

    async def close(self):
        if self.client:
            await self.client.aclose()
            self.client = None
        if self.process and self.process.returncode is None:
            self.process.terminate()
            await self.process.wait()
        self.job = self.process = None
