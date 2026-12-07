import json
import os
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import Future

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtWidgets import QApplication

from agent_bridge.relay.panel import RelayPanel
from agent_bridge.relay.panel_control import PanelControl
from agent_bridge.relay.sessions import Sessions
from PySide6.QtWidgets import QSystemTrayIcon
from tests.test_relay import config


def test_ilink_panel_roundtrip_uses_same_source_prompt_editor(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(config[0])
    try:
        window.add_source(dict(conversation='ilink:account:peer', ilink_account='account', label='iLink', instructions='<DP>\n简短'))
        value = window.form_data()
        assert 'ilink' not in value
        assert all(window.tabs.tabText(i) != 'iLink 微信' for i in range(window.tabs.count()))
        assert window.ilink_login.text() == '接入 iLink'
        source = value['sources'][-1]
        assert source['instructions'] == '<DP>\n简短' and 'webhook_env' not in source
        settings = window.control.validate(value)
        assert settings.sources[-1].ilink_account == 'account'
        assert settings.sources[-1].conversation == 'ilink:account:peer'
        window.populate(value)
        assert window.form_data() == value
    finally:
        window.dirty = False
        window.close()


def test_add_two_ilink_accounts_and_relogin_does_not_duplicate_source(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(config[0])
    try:
        before = window.sources.rowCount()
        window.accept_ilink_login('first', 'peer')
        window.accept_ilink_login('second', 'peer')
        window.sources.item(before, 4).setText('独立提示词')
        window.accept_ilink_login('first', 'peer')
        assert window.sources.rowCount() == before + 2
        saved = window.form_data()
        sources = saved['sources'][-2:]
        assert [s['ilink_account'] for s in sources] == ['first', 'second']
        assert sources[0]['instructions'] == '独立提示词'
        assert sources[0]['label'] != sources[1]['label']
        window.populate(saved)
        assert window.form_data() == saved
    finally:
        window.dirty = False
        window.close()


def test_close_hides_to_tray_and_relaunch_restores_unsaved_form(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    monkeypatch.setattr(QSystemTrayIcon, 'isSystemTrayAvailable', lambda: True)
    window = RelayPanel(config[0])
    window.tray = SimpleNamespace(hide=lambda: None)
    try:
        window.show(); app.processEvents()
        window.dirty = True
        assert not window.close()
        assert not window.isVisible()
        assert window.dirty and window.timer.isActive()
        window.activate_path.touch()
        window.poll()
        assert window.isVisible() and window.dirty
        assert not window.activate_path.exists()
    finally:
        window.quitting = True; window.dirty = False; window.close()


def test_explicit_panel_close_cleans_up_without_stopping_service(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(config[0])
    hidden = []
    window.tray = SimpleNamespace(hide=lambda: hidden.append(True))
    monkeypatch.setattr(window.control, 'stop', lambda: pytest.fail('Closing panel must not stop relay'))
    window.quitting = True
    assert window.close()
    assert hidden and not window.timer.isActive()


def test_invalid_save_keeps_configuration(config):
    path, raw = config
    control = PanelControl(path)
    before = path.read_bytes()
    with pytest.raises(ValueError): control.save({**raw, 'sources': []})
    assert path.read_bytes() == before


def test_running_save_and_reset_refused(config, monkeypatch):
    path, raw = config; control = PanelControl(path)
    monkeypatch.setattr(control, 'processes', lambda: [object()])
    with pytest.raises(ValueError): control.save(raw)
    with pytest.raises(ValueError): control.reset_session('wxid_test')


def test_session_override_and_reset_preserve_others(config, monkeypatch):
    path, raw = config; control = PanelControl(path)
    state = control.settings().state_dir
    sessions = Sessions(state / 'sessions.json', 'test-account')
    sessions.bind('wxid_test', 'old'); sessions.bind('other', 'keep')
    archived = []
    monkeypatch.setattr(control, 'archive_sessions', lambda ids: archived.extend(set(ids) - {None}))
    raw['sources'][0]['session_id'] = 'replacement'
    control.save(raw)
    assert control.bindings() == {'wxid_test': 'replacement', 'other': 'keep'}
    control.reset_session('wxid_test')
    assert control.bindings() == {'other': 'keep'}
    assert 'session_id' not in control.read()['sources'][0]
    assert archived == ['old', 'replacement']


def test_other_account_cannot_reuse_state(config):
    path, raw = config; control = PanelControl(path)
    Sessions(control.settings().state_dir / 'sessions.json', 'test-account').bind('u', 's')
    with pytest.raises(ValueError): control.save({**raw, 'account': 'different'})


def test_process_matching_is_config_scoped(config, monkeypatch):
    path, _ = config; control = PanelControl(path)
    def process(name, config_name):
        return SimpleNamespace(info={'cmdline': ['python', '-m', name, '--config', str(config_name), 'run'], 'cwd': str(path.parent)})
    ours = process('agent_bridge.relay', path)
    others = [process('agent_bridge.relay', path.parent / 'other.yaml'), process('unrelated_module', path)]
    monkeypatch.setattr('agent_bridge.relay.panel_control.psutil.process_iter', lambda *a: [ours, *others])
    assert control.processes() == [ours]


def test_old_ready_log_does_not_imply_current_ready(config, monkeypatch):
    path, _ = config; control = PanelControl(path)
    monkeypatch.setattr(control, 'processes', lambda: [SimpleNamespace(create_time=lambda: 1796299000)])
    monkeypatch.setattr(control, 'tail', lambda: '2020-01-01 00:00:00 INFO Relay ready: old')
    assert control.snapshot()['state'] == '启动中'


def test_restart_validates_before_stopping(config, monkeypatch):
    path, raw = config; control = PanelControl(path); calls = []
    monkeypatch.setattr(control, 'stop', lambda: calls.append('stop'))
    with pytest.raises(ValueError): control.save_restart({**raw, 'sources': []})
    assert calls == []


def test_panel_roundtrip_and_status_do_not_dirty_form(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    path, raw = config
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(path)
    try:
        window.timer.stop()
        value = window.form_data()
        assert value['aibot']['chat_id'] == 'test-group'
        assert value['personal_wechat_send'] is False
        window.show_status(dict(state='监听中', running=True, log='', view='', bindings={'wxid_test': 'session'}))
        assert not window.dirty
        assert window.sources.item(0, 3).text() == 'session'
        assert not window.start_button.isEnabled() and window.stop_button.isEnabled()
        window.chat_id.setText('target')
        value = window.form_data()
        assert 'webhook_env' not in value['sources'][0]
        assert value['aibot']['chat_id'] == 'target'
        assert window.sources.columnCount() == 5
        assert window.dirty
        window.instructions.setPlainText('简短回复')
        assert window.form_data()['instructions'] == '简短回复'
    finally:
        window.dirty = False; window.close(); app.processEvents()


def test_status_poll_keeps_buttons_enabled_and_accepts_action(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    path, _ = config
    refresh = RelayPanel.refresh
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(path)
    try:
        window.timer.stop()
        futures = []
        def submit(fn):
            future = Future(); futures.append(future); return future
        monkeypatch.setattr(window.pool, 'submit', submit)
        window.running = True; window.update_buttons()
        for _ in range(3):
            refresh(window)
            assert window.restart_button.isEnabled() and window.stop_button.isEnabled()
            assert window.future is None
            futures[-1].set_result(dict(state='监听中', running=True, log='', view='', bindings={}))
            window.poll()
            assert window.restart_button.isEnabled() and window.stop_button.isEnabled()
        refresh(window)
        window.task(lambda: None)
        assert window.future is not None  # Click during polling is queued, not rejected.
        assert not window.restart_button.isEnabled()  # Actual operation still locks controls.
        futures[-2].set_result(dict(state='监听中', running=True, log='', view='', bindings={}))
        futures[-1].set_result(None)
        window.poll()
        assert window.restart_button.isEnabled()
    finally:
        window.future = window.status_future = None
        window.dirty = False; window.close(); app.processEvents()


def test_private_defaults_and_account_mapping_survive_panel_roundtrip(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(config[0])
    try:
        window.instructions.setPlainText('群聊提示词')
        window.private_instructions.setPlainText('私聊提示词')
        window.accounts_file.setText('accounts.yaml')
        window.discover_groups.setChecked(False)
        value = window.form_data()
        settings = window.control.validate(value)
        assert settings.default_for('a@chatroom') == '群聊提示词'
        assert settings.default_for('wecom:a') == '私聊提示词'
        assert settings.accounts_file.name == 'accounts.yaml'
        assert not settings.discover_groups
        window.populate(value)
        assert window.form_data() == value
    finally:
        window.quitting = True; window.dirty = False; window.close()


def test_source_move_session_display_and_global_prefix(config, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(RelayPanel, 'refresh', lambda self: None)
    window = RelayPanel(config[0]); window.timer.stop()
    try:
        window.add_source(dict(conversation='123@chatroom', label='群', prefix='/old'))
        window.add_source(dict(conversation='ilink:a:peer', label='iLink', ilink_account='a', instructions='<GPT>'))
        before = window.form_data()['sources']
        window.move_source(-1)
        assert window.form_data()['sources'] == [before[0], before[2], before[1]]
        window.move_source(1)
        assert window.form_data()['sources'] == before
        window.group_prefix.setText('/ask')
        snap = dict(state='监听中', running=True, log='', view='', bindings={'wxid_test': 'actual'})
        window.show_status(snap)
        assert window.sources.item(0, 3).text() == 'actual'
        assert 'session_id' not in window.form_data()['sources'][0]
        window.sources.item(0, 3).setText('replacement')
        window.show_status(snap)
        assert window.form_data()['sources'][0]['session_id'] == 'replacement'
        assert window.sources.item(1, 2).text() == 'wecom:test-group'
        assert window.sources.item(2, 2).text() == 'ilink:a:peer'
        window.sources.item(0, 2).setText('ilink:a:peer')
        window.show_status(snap)
        raw = window.form_data()
        assert raw['sources'][0]['reply_to']=='ilink:a:peer'
        assert all('prefix' not in s for s in raw['sources'])
        loaded = window.control.validate(raw)
        assert [s.prefix for s in loaded.sources] == ['', '/ask', '']
        window.populate(raw)
        assert window.form_data() == raw
    finally:
        window.dirty = False; window.close()
