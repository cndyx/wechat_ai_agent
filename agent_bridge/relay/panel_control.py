"""Local panel operations over the existing config, process and session files."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import psutil
import yaml

from .backend import check_backend
from .settings import load, check_source_update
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
        from .health import Outages
        self.service_outages = Outages()

    def read(self):
        value = yaml.safe_load(self.config.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('配置必须是 YAML 对象')
        return value

    def environment(self, raw=None):
        raw = raw or self.read()
        bot = raw.get('aibot', {})
        names = [bot.get('bot_id_env', 'WECOM_BOT_ID'), bot.get('secret_env', 'WECOM_BOT_SECRET')]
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
            check_backend(settings)
            if any(not (s.conversation.startswith(('wxid_', 'ilink:', 'wecom:')) or s.conversation.endswith('@chatroom')) for s in settings.sources):
                raise ValueError('请填写消息入口 ID，或用“查找微信会话”选择联系人或群')
            Sessions(settings.state_dir / 'sessions.json', settings.account)
            return settings
        finally:
            temporary.unlink(missing_ok=True)

    def archive_sessions(self, native_ids):
        ids = set(native_ids) - {None, ''}
        if not ids: return
        from .backend import make_adapter
        settings = self.settings()
        async def archive():
            adapter = make_adapter(settings)
            try:
                for native_id in ids:
                    await asyncio.wait_for(adapter.archive_session(native_id), 60)
            finally:
                await adapter.close()
        asyncio.run(archive())

    def _write(self, raw):
        temporary = self.config.with_suffix(self.config.suffix + '.tmp')
        temporary.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding='utf-8')
        temporary.replace(self.config)

    def save(self, raw):
        settings = self.validate(raw)
        previous = self.settings()
        if self.processes():
            check_source_update(previous, settings)
            return self._write(raw)  # The running service attaches new listeners.
        sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
        if previous.backend != settings.backend or sessions.backend != settings.backend:
            from .backend import reset_backend
            for item in raw['sources']:
                item.pop('session_id', None)
            self._write(raw)
            pins = {s.session_id for s in previous.sources if s.session_id} if previous.state_dir == settings.state_dir else set()
            asyncio.run(reset_backend(self.settings(), sessions, pinned_ids=pins))
            return
        old_sessions = self._current_sessions(previous)
        next_sources = {s.conversation: s for s in settings.sources}
        retired = set()
        for old in previous.sources:
            replacement = next_sources.get(old.conversation)
            old_ids = {old.session_id, old_sessions.get(old.conversation)} - {None}
            if replacement is None or previous.state_dir != settings.state_dir or previous.account != settings.account:
                retired.update(old_ids)
            else:
                retired.update(old_ids - {replacement.session_id or old_sessions.get(old.conversation)})
        old_daily_path = previous.state_dir / 'briefings/state.json'
        retire_daily = previous.daily_briefing and (not settings.daily_briefing or previous.state_dir != settings.state_dir)
        old_daily = json.loads(old_daily_path.read_text(encoding='utf-8')) if retire_daily and old_daily_path.exists() else {}
        if old_daily.get('session_id'): retired.add(old_daily['session_id'])
        self.archive_sessions(retired)
        if old_daily.get('session_id'):
            old_daily.pop('session_id')
            from .history import write_json
            write_json(old_daily_path, old_daily)
        self._write(raw)
        for old in previous.sources:
            if old.conversation not in next_sources: sessions.unbind(old.conversation)
        for source in settings.sources:
            if source.session_id:
                sessions.bind(source.conversation, source.session_id)

    def processes(self):
        found = []
        for process in psutil.process_iter(['cmdline', 'cwd', 'create_time']):
            try:
                args = process.info['cmdline'] or []
                module = args[args.index('-m') + 1] if '-m' in args else ''
                executable = Path(args[0]).stem if args else ''
                if module not in {'agent_bridge.relay', 'agent_bridge'} and executable not in {'agent-bridge', 'agent-bridge-relay'}:
                    continue
                if 'check' in args or 'briefing' in args:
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
        (settings.state_dir / 'service.expected').touch()
        with (settings.state_dir / 'relay.stdout.log').open('ab') as out, (settings.state_dir / 'relay.stderr.log').open('ab') as err:
            subprocess.Popen([python_executable(), '-u', '-m', 'agent_bridge.relay', '--config', str(self.config), 'run'],
                cwd=self.root, env=self.environment(), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)

    def stop(self):
        (self.settings().state_dir / 'service.expected').unlink(missing_ok=True)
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

    def request_briefing(self):
        settings = self.settings()
        if not settings.daily_briefing:
            raise ValueError('请先启用每日简报并保存重启')
        processes = self.processes()
        if not processes:
            raise ValueError('请先启动服务')
        state = self.briefing_state()
        if state.get('status') == '正在生成' and state.get('pid') in {p.pid for p in processes}:
            raise ValueError('每日简报正在生成，请等待完成')
        path = settings.state_dir / 'briefings' / 'request'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)

    def briefing_state(self, settings=None):
        settings = settings or self.settings()
        path = settings.state_dir / 'briefings' / 'state.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}

    def _current_sessions(self, settings):
        sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
        if settings.backend != sessions.backend:
            raise ValueError('执行引擎已变更，请先启动服务重置会话。')
        return sessions

    def bindings(self):
        return self._current_sessions(self.settings()).bindings

    def session_access(self, source, release=False):
        if self.processes():
            raise ValueError('请先停止服务，避免干扰 bridge 正在处理的任务')
        settings = self.settings()
        if settings.backend != 'codex':
            return '仅 Codex 支持检查或解除会话占用。'
        item = next((s for s in settings.sources if s.conversation == source), None)
        native_id = self._current_sessions(settings).get(source) or (item.session_id if item else None)
        if not native_id: return '此来源尚未创建 Codex 对话，无需解除占用。'
        from agent_bridge.agents.codex import CodexAdapter, CodexAdapterSettings
        from agent_bridge.models import NativeSession
        async def check():
            adapter = CodexAdapter(CodexAdapterSettings(model=settings.model, sandbox='full-access', approval_mode='never'))
            try:
                if release:
                    await asyncio.wait_for(adapter.archive_session(native_id), 20)
                native = NativeSession(source, source, 'codex', native_id, str(settings.working_directory), model=settings.model)
                await asyncio.wait_for(adapter.resume_session(native), 20)
                return '已解除占用，原对话和历史已保留；可以启动服务。' if release else '对话可接管，未发现外部写入占用。'
            except Exception as exc:
                if 'active writer' in str(exc).lower():
                    return '对话仍被其他进程占用。请在 Codex 桌面端归档此对话，再点击检查占用。对话 ID：' + native_id
                return '操作未完成：' + type(exc).__name__ + '；原会话绑定未改变。'
            finally: await adapter.close()
        return asyncio.run(check())

    def reset_session(self, source):
        if self.processes():
            raise ValueError('请先停止服务再重置会话')
        raw = self.read()
        settings = self.settings()
        sessions = self._current_sessions(settings)
        ids = {sessions.get(source)}
        for item in raw['sources']:
            if item['conversation'] == source:
                ids.add(item.pop('session_id', None))
        self.archive_sessions(ids)
        self._write(raw)
        sessions.unbind(source)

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
        import time
        settings = self.settings()
        expected = (settings.state_dir / 'service.expected').exists()
        due = self.service_outages.observe({'Bridge 服务进程': bool(processes) or not expected}, time.monotonic())
        if due:
            from .health import local_alert
            local_alert('Bridge 报警：服务进程异常退出已超过 30 分钟，请重新启动服务。')
            self.service_outages.notified.update(due)
        if expected and not processes:
            state = '服务异常退出'
        if processes:
            started = min(p.create_time() for p in processes)
            mark = datetime.fromtimestamp(started).strftime('%Y-%m-%d %H:%M:%S')
            recent = '\n'.join(line for line in log.splitlines() if line[:19] >= mark)
            state = '启动中'
            if 'Relay ready:' in recent:
                state = '监听中'
            disconnected = set()
            for line in recent.splitlines():
                if 'WeCom bot disconnected' in line or 'WeCom reconnect failed:' in line:
                    disconnected.add('企微')
                elif 'WeCom bot authenticated' in line:
                    disconnected.discard('企微')
                for marker, offline in [('iLink disconnected:', True), ('iLink listener stopped:', True), ('iLink ready:', False)]:
                    if marker in line and 'account=' in line:
                        account = 'iLink ' + line.split('account=', 1)[1].split()[0]
                        if offline: disconnected.add(account)
                        else: disconnected.discard(account)
            if disconnected:
                state = '连接异常：' + '、'.join(sorted(disconnected))
        private_outlets = {s.conversation: s.reply_to for s in settings.sources if s.reply_to}
        sessions = Sessions(settings.state_dir / 'sessions.json', settings.account)
        same_backend = settings.backend == sessions.backend
        return {'private_outlets': private_outlets, 'state': state, 'running': bool(processes), 'log': log, 'recent': recent,
                'backend': settings.backend, 'bindings': sessions.bindings if same_backend else {},
                'briefing': self.briefing_state(settings) if same_backend else {}}
