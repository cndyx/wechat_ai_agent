"""Local panel operations over the existing config, process and session files."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import psutil
import yaml

from .settings import load
from .sessions import Sessions


def python_executable():
    path = Path(sys.executable)
    return str(path.with_name('python.exe') if path.name.lower() == 'pythonw.exe' else path)


def user_environment(name):
    if os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                return winreg.QueryValueEx(key, name)[0]
        except FileNotFoundError:
            pass
    return os.environ.get(name, '')


def save_environment(name, value):
    if not name or not name.replace('_', '').isalnum():
        raise ValueError('环境变量名称只能包含字母、数字和下划线')
    if os.name != 'nt':
        raise ValueError('持久保存凭据目前仅支持 Windows 用户环境变量')
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    os.environ[name] = value


class PanelControl:
    def __init__(self, config):
        self.config = Path(config).resolve()
        self.root = Path(__file__).resolve().parents[2]

    def read(self):
        value = yaml.safe_load(self.config.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('配置必须是 YAML 对象')
        return value

    def environment(self, raw=None):
        raw = raw or self.read()
        names = [s.get('webhook_env', '') for s in raw.get('sources', [])]
        bot = raw.get('aibot', {})
        names += [bot.get('bot_id_env', 'WECOM_BOT_ID'), bot.get('secret_env', 'WECOM_BOT_SECRET')]
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        for name in names:
            if name:
                env[name] = user_environment(name)
                os.environ[name] = env[name]
        return env

    def validate(self, raw, credentials=False):
        self.environment(raw)
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', dir=self.config.parent,
                                         encoding='utf-8', delete=False) as file:
            yaml.safe_dump(raw, file, allow_unicode=True, sort_keys=False)
            temporary = Path(file.name)
        try:
            settings = load(temporary, validate_credentials=credentials)
            if any(not (s.conversation.startswith('wxid_') or s.conversation.endswith('@chatroom')) for s in settings.sources):
                raise ValueError('面板请使用会话 ID；可用“查找微信会话”选择联系人或群')
            Sessions(settings.state_dir / 'sessions.json', settings.account)
            return settings
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, raw):
        settings = self.validate(raw)
        if self.processes():
            raise ValueError('请先停止服务，或使用“保存并重启”')
        temporary = self.config.with_suffix(self.config.suffix + '.tmp')
        temporary.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding='utf-8')
        temporary.replace(self.config)
        sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
        for source in settings.sources:
            if source.session_id:
                sessions.bind(source.conversation, source.session_id)

    def processes(self):
        found = []
        for process in psutil.process_iter(['cmdline', 'cwd', 'create_time']):
            try:
                args = process.info['cmdline'] or []
                if '-m' not in args or args[args.index('-m') + 1] != 'agent_bridge.relay' or 'run' not in args:
                    continue
                name = args[args.index('--config') + 1] if '--config' in args else 'config.wecom.yaml'
                path = Path(process.info['cwd'] or '.') / name
                if path.resolve() == self.config:
                    found.append(process)
            except (psutil.Error, IndexError, OSError):
                continue
        return found

    def start(self):
        self.environment()
        settings = load(self.config)
        if self.processes():
            return
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        with (settings.state_dir / 'relay.stdout.log').open('ab') as out, (settings.state_dir / 'relay.stderr.log').open('ab') as err:
            subprocess.Popen([python_executable(), '-u', '-m', 'agent_bridge.relay', '--config', str(self.config), 'run'],
                cwd=self.root, env=self.environment(), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)

    def stop(self):
        processes = self.processes()
        for process in processes:
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(processes, timeout=5)
        if alive:
            raise RuntimeError('服务尚未退出，请查看进程状态')

    def save_restart(self, raw):
        self.validate(raw, credentials=True)
        self.stop()
        self.save(raw)
        self.start()

    def settings(self):
        return load(self.config, validate_credentials=False)

    def bindings(self):
        settings = self.settings()
        return Sessions(settings.state_dir / 'sessions.json', settings.account).bindings

    def reset_session(self, source):
        if self.processes():
            raise ValueError('请先停止服务再重置会话')
        raw = self.read()
        for item in raw['sources']:
            if item['conversation'] == source:
                item.pop('session_id', None)
        self.save(raw)
        settings = self.settings()
        sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
        sessions.bindings.pop(source, None)
        if sessions.path.exists():
            temporary = sessions.path.with_suffix('.tmp')
            temporary.write_text(json.dumps({'account': sessions.account, 'sessions': sessions.bindings},
                                           ensure_ascii=False, indent=2), encoding='utf-8')
            temporary.replace(sessions.path)

    def tail(self, name='relay.log'):
        path = self.settings().state_dir / name
        if not path.exists():
            return ''
        with path.open('rb') as file:
            file.seek(max(0, path.stat().st_size - 40_000))
            text = file.read().decode('utf-8', errors='replace')
        raw = self.read()
        bot = raw.get('aibot', {})
        names = [bot.get('bot_id_env', 'WECOM_BOT_ID'), bot.get('secret_env', 'WECOM_BOT_SECRET')]
        names += [s.get('webhook_env', '') for s in raw.get('sources', [])]
        for name in names:
            value = user_environment(name) if name else ''
            if value:
                text = text.replace(value, '[已隐藏凭据]')
        return text

    def snapshot(self):
        from datetime import datetime
        processes = self.processes()
        log = self.tail()
        state = '已停止'
        recent = ''
        if processes:
            started = min(p.create_time() for p in processes)
            mark = datetime.fromtimestamp(started).strftime('%Y-%m-%d %H:%M:%S')
            recent = '\n'.join(line for line in log.splitlines() if line[:19] >= mark)
            state = '启动中'
            if 'Relay ready:' in recent:
                state = '监听中'
            if 'WeCom bot disconnected' in recent:
                state = '企微连接断开，请重启'
        return {'state': state, 'running': bool(processes), 'log': log, 'recent': recent,
                'bindings': self.bindings()}
