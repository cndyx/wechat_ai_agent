from types import SimpleNamespace
from concurrent.futures import Future

import pytest
import yaml
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QApplication

from agent_bridge.relay.panel import RelayPanel
from agent_bridge.relay.panel_control import PanelControl
from agent_bridge.relay.sessions import Sessions
from PySide6.QtWidgets import QSystemTrayIcon
from tests.helpers import panel_window


def test_ilink_panel_roundtrip_uses_same_source_prompt_editor(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.add_source(dict(conversation='ilink:account:peer', ilink_account='account', label='iLink', instructions='<role.private>\n简短'))
        value = window.form_data()
        assert 'ilink' not in value
        assert all(window.tabs.tabText(i) != 'iLink 微信' for i in range(window.tabs.count()))
        assert window.ilink_login.text() == '接入 iLink'
        source = value['sources'][-1]
        assert source['instructions'] == '<role.private>\n简短' and 'webhook_env' not in source
        settings = window.control.validate(value)
        assert settings.sources[-1].ilink_account == 'account'
        assert settings.sources[-1].conversation == 'ilink:account:peer'
        window.populate(value)
        assert window.form_data() == value


def test_add_two_ilink_accounts_and_relogin_does_not_duplicate_source(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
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


def test_close_hides_to_tray_and_relaunch_restores_unsaved_form(config, monkeypatch):
    monkeypatch.setattr(QSystemTrayIcon, 'isSystemTrayAvailable', lambda: True)
    with panel_window(config[0], monkeypatch) as window:
        window.tray = SimpleNamespace(hide=lambda: None)
        window.show(); QApplication.processEvents()
        window.dirty = True
        assert not window.close()
        assert not window.isVisible()
        assert window.dirty and window.timer.isActive()
        window.activate_path.touch()
        window.poll()
        assert window.isVisible() and window.dirty
        assert not window.activate_path.exists()


def test_explicit_panel_close_cleans_up_without_stopping_service(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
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


def test_running_restart_only_changes_and_reset_refused(config, monkeypatch):
    path, raw = config; control = PanelControl(path)
    monkeypatch.setattr(control, 'processes', lambda: [object()])
    with pytest.raises(ValueError): control.save({**raw, "model": "changed-model"})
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
    path, raw = config
    with panel_window(path, monkeypatch) as window:
        window.timer.stop()
        value = window.form_data()
        assert value['aibot'] == raw['aibot'] == {}
        assert value['personal_wechat_send'] is False
        window.show_status(dict(state='监听中', running=True, log='', view='', bindings={'wxid_test': 'session'}))
        assert not window.dirty
        assert window.sources.item(0, 3).text() == 'session'
        assert not window.start_button.isEnabled() and window.stop_button.isEnabled()
        window.instructions.setPlainText('简短回复')
        value = window.form_data()
        assert 'webhook_env' not in value['sources'][0]
        assert value['aibot'] == raw['aibot'] == {}
        assert window.sources.columnCount() == 6
        assert window.sources.horizontalHeaderItem(5).text() == '角色'
        assert window.dirty
        assert value['instructions'] == '简短回复'


def test_status_poll_keeps_buttons_enabled_and_accepts_action(config, monkeypatch):
    path, _ = config
    refresh = RelayPanel.refresh
    with panel_window(path, monkeypatch) as window:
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


def test_private_defaults_and_account_mapping_survive_panel_roundtrip(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.populate(dict(config[1], discover_groups=False, group_notice_to='wecom:group:test-group'))
        assert window.group_notice_to.currentText() == '不通知' and window.group_notice_to.isEnabled()
        window.instructions.setPlainText('群聊提示词')
        window.private_instructions.setPlainText('私聊提示词')
        window.accounts_file.setText('accounts.yaml')
        value = window.form_data()
        settings = window.control.validate(value)
        assert settings.default_for('a@chatroom') == '群聊提示词'
        assert settings.default_for('wecom:a') == '私聊提示词'
        assert settings.accounts_file.name == 'accounts.yaml'
        assert not settings.discover_groups and settings.group_notice_to == ''
        window.populate(value)
        assert window.form_data() == value


def test_source_move_session_display_and_global_prefix(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.timer.stop()
        window.add_source(dict(conversation='123@chatroom', label='群', prefix='/old'))
        window.add_source(dict(conversation='ilink:a:peer', label='iLink', ilink_account='a', instructions='<role.general>'))
        before = window.form_data()['sources']
        window.move_source(-1)
        assert window.form_data()['sources'] == [before[0], before[2], before[1]]
        window.move_source(1)
        assert window.form_data()['sources'] == before
        window.group_prefix.setText('/ask')
        window.group_reply_to.setCurrentIndex(window.group_reply_to.findData('ilink:a:peer'))
        snap = dict(state='监听中', running=True, log='', view='', bindings={'wxid_test': 'actual'})
        window.show_status(snap)
        assert window.sources.item(0, 3).text() == 'actual'
        assert 'session_id' not in window.form_data()['sources'][0]
        window.sources.item(0, 3).setText('replacement')
        window.show_status(snap)
        assert window.form_data()['sources'][0]['session_id'] == 'replacement'
        assert window.sources.item(1, 2).text() == 'ilink:a:peer'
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


def test_blank_source_row_ignored_but_partial_row_reported(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        before = window.form_data()['sources']
        window.add_source({})
        assert window.form_data()['sources'] == before
        row = window.sources.rowCount() - 1
        window.sources.item(row, 1).setText('未完成的来源')
        with pytest.raises(ValueError, match='消息入口 ID 和显示名称'):
            window.form_data()
        window.restart()
        assert '消息入口 ID 和显示名称' in window.notice.text()
        assert window.future is None


def test_source_filter_preserves_configuration_and_new_source_is_visible(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.add_source(dict(conversation='alpha@chatroom', label='Alpha team'))
        window.add_source(dict(conversation='ilink:beta', label='Beta team'))
        before = window.form_data()
        window.populate(before)

        window.source_search.setText('BETA')
        assert [window.sources.isRowHidden(row) for row in range(3)] == [True, True, False]
        assert window.form_data() == before
        assert not window.dirty
        window.source_search.clear()
        assert not any(window.sources.isRowHidden(row) for row in range(3))
        assert not window.dirty

        window.source_search.setText('Beta')
        window.add_source(dict(conversation='wecom:new', label='New colleague'))
        assert window.source_search.text() == ''
        assert not window.sources.isRowHidden(3)
        assert len(window.form_data()['sources']) == 4
        assert window.dirty


def test_reverting_form_edits_restores_clean_state(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as window:
        window.models = ['edited-model']
        original = window.model.currentData()
        window.set_model(original)
        window.model.setCurrentIndex(window.model.findData('edited-model'))
        assert window.dirty
        window.model.setCurrentIndex(window.model.findData(original))
        assert not window.dirty

        label = window.sources.item(0, 1)
        original = label.text()
        label.setText('')
        assert window.dirty
        with pytest.raises(ValueError):
            window.form_data()
        label.setText(original)
        assert not window.dirty


@pytest.mark.parametrize('later_edit', ['later-edit', None], ids=['changed-value', 'original-value'])
def test_save_completion_keeps_edits_made_during_save(config, monkeypatch, later_edit):
    path, _ = config
    with panel_window(path, monkeypatch) as window:
        window.models = ['saved-model', 'later-edit']
        window.set_model(window.model.currentData())
        later_edit = later_edit if later_edit is not None else window.model.currentData()
        pending = Future()
        submitted = []
        monkeypatch.setattr(window.pool, 'submit', lambda fn: submitted.append(fn) or pending)
        monkeypatch.setattr(window.control, 'save', lambda raw: path.write_text(
            yaml.safe_dump(raw, allow_unicode=True), encoding='utf-8'))
        window.model.setCurrentIndex(window.model.findData('saved-model'))
        window.save()
        window.model.setCurrentIndex(window.model.findData(later_edit))

        pending.set_result(submitted[0]())
        window.status_future = Future()
        window.status_future.set_result(dict(state='已停止', running=False, log='', bindings={}))
        window.poll()
        assert yaml.safe_load(path.read_text(encoding='utf-8'))['model'] == 'saved-model'
        assert window.model.currentData() == later_edit
        assert window.dirty
        window.model.setCurrentIndex(window.model.findData('saved-model'))
        assert not window.dirty


def test_paused_log_switch_waits_for_current_file_without_showing_old_result(config, monkeypatch):
    refresh = RelayPanel.refresh
    with panel_window(config[0], monkeypatch) as window:
        window.timer.stop()
        submitted = []

        def submit(fn):
            future = Future()
            submitted.append((fn, future))
            return future

        monkeypatch.setattr(window.pool, 'submit', submit)
        monkeypatch.setattr(window.control, 'snapshot', lambda: dict(
            state='监听中', running=True, log='', bindings={}))
        monkeypatch.setattr(window.control, 'tail', lambda kind: kind + ' content')
        refresh(window)
        window.log_pause.setChecked(True)
        window.log_kind.setCurrentText('relay.stderr.log')
        refresh(window)
        assert len(submitted) == 1

        fetch, future = submitted[0]
        future.set_result(fetch())
        window.poll()
        assert 'relay.log content' not in window.logs.toPlainText()
        assert window.running

        refresh(window)
        fetch, future = submitted[1]
        future.set_result(fetch())
        window.poll()
        assert window.logs.toPlainText() == 'relay.stderr.log content'
        assert window.log_pause.isChecked()


def test_independent_outlets_follow_ids_and_refresh_source_defaults(config, monkeypatch):
    path, raw = config
    with panel_window(path, monkeypatch) as panel:
        group, peer, user = 'wecom:group:test-group', 'ilink:a:peer', 'wecom:staff'
        panel.populate(dict(raw, discover_groups=True, group_reply_to=group, group_notice_to=group,
                            sources=[*raw['sources'], dict(conversation=group, label='工作群')]))
        reply, notice = panel.group_reply_to, panel.group_notice_to
        for combo in (reply, notice):
            assert combo.currentData() == group and combo.currentText() == '企微群聊 · 工作群'
            assert combo.findData('wxid_test') == -1
            assert combo.itemText(0) == '请选择消息出口' and combo.itemData(0) == ''
        assert not panel.dirty and notice.isEnabled()
        assert reply.itemText(1) == '原群聊（只读模式不支持）'
        assert not reply.model().item(1).isEnabled()
        assert notice.itemText(1) == '不通知'
        panel.add_source(dict(conversation='1@chatroom', label='项目群'))
        panel.add_source(dict(conversation='2@chatroom', label='另一群', reply_to=group))
        panel.accept_ilink_login('a', 'peer')
        panel.add_source(dict(conversation=user, label='小王'))
        assert notice.isEnabled()
        assert notice.findData('1@chatroom') == -1
        notice.setCurrentIndex(notice.findData(user))
        reply.setCurrentIndex(reply.findData(peer))
        for combo in (reply, notice):
            assert not combo.toolTip()
            assert all(not combo.itemData(i, Qt.ToolTipRole) for i in range(combo.count()))
        assert panel.sources.item(1, 2).text() == group
        assert panel.sources.item(2, 2).text() == peer
        assert panel.sources.item(3, 2).text() == group
        panel.sources.item(4, 1).setText('小张 iLink')
        panel.move_source(-1)
        assert reply.currentText() == 'iLink · 小张' and notice.currentText() == '企微私聊 · 小王'
        assert reply.currentData() == peer and notice.currentData() == user
        value = panel.form_data()
        assert 'reply_to' not in value['sources'][2] and value['sources'][3]['reply_to'] == group
        panel.control.save(value)
        settings = panel.control.settings()
        assert settings.discover_groups and settings.group_notice_to == user and settings.group_reply_to == peer
        panel.populate(panel.control.read())
        assert not panel.dirty and panel.form_data() == value
        notice.setCurrentText('不通知')
        assert panel.dirty and panel.restart_required
        panel.control.save(panel.form_data())
        saved = panel.control.read()
        assert saved['discover_groups'] is False and saved['group_notice_to'] == ''
        panel.populate(saved)
        assert notice.isEnabled() and notice.currentText() == '不通知'
        assert reply.currentData() == peer
        panel.sources.item(3, 2).setText('')
        assert panel.sources.item(3, 2).text() == peer
        assert 'reply_to' not in panel.form_data()['sources'][3]


def test_daily_recipients_follow_ilink_ids_through_edits_and_reload(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.daily_enabled.setChecked(True)
        panel.add_source(dict(conversation='wecom:staff', label='同事'))
        ids = ['ilink:a:peer', 'ilink:b:peer', 'ilink:c:peer']
        names = ['甲', '同名', '同名']
        for user, name in zip(ids, names):
            panel.add_source(dict(conversation=user, ilink_account=user.split(':')[1], label=name + ' iLink'))
        table = panel.daily_recipients
        assert table.isEnabled() and table.accessibleName() == '简报接收组'
        assert [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())] == [
            '接收', '显示名称', '渠道', '消息出口 ID']
        assert [table.item(i, 3).text() for i in range(table.rowCount())] == ids
        assert [table.item(i, 1).text() for i in range(table.rowCount())] == names
        assert all(table.item(i, 2).text() == 'iLink' for i in range(table.rowCount()))
        assert not table.item(0, 1).icon().isNull()
        assert table.editTriggers() == QAbstractItemView.NoEditTriggers
        assert panel.form_data()['daily_briefing']['recipients'] == []
        table.item(0, 0).setCheckState(Qt.Checked)
        table.item(2, 0).setCheckState(Qt.Checked)
        panel.sources.item(2, 1).setText('张三 iLink')
        assert table.item(0, 1).text() == '张三'
        value = panel.form_data()
        assert value['daily_briefing']['recipients'] == [ids[0], ids[2]]
        assert 'reply_to' not in value['daily_briefing']
        panel.control.save(value)
        assert panel.control.settings().daily_briefing.recipients == (ids[0], ids[2])
        panel.populate(panel.control.read())
        assert not panel.dirty and panel.form_data() == value
        assert [table.item(i, 0).checkState() for i in range(table.rowCount())] == [
            Qt.Checked, Qt.Unchecked, Qt.Checked]
        table.item(0, 0).setCheckState(Qt.Unchecked)
        assert panel.dirty and panel.restart_required
        panel.sources.selectRow(4)
        panel.remove_source()
        assert [table.item(i, 3).text() for i in range(table.rowCount())] == ids[:2]
        assert panel.form_data()['daily_briefing']['recipients'] == []
        with pytest.raises(ValueError, match='简报接收组'):
            panel.control.validate(panel.form_data())


def test_daily_source_is_fixed_and_stores_its_own_instructions(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.accept_ilink_login('a', 'peer')
        panel.daily_enabled.setChecked(True)
        panel.daily_recipients.item(0, 0).setCheckState(Qt.Checked)
        table = panel.sources
        row = table.rowCount() - 1
        table.item(row, 4).setText('<role.general>\n汇总待办')
        panel.control.save(panel.form_data())
        panel.populate(panel.control.read())
        panel.show_status(dict(state='已停止', running=False, log='', view='', bindings={},
                               briefing={'session_id': 'daily-session'}))
        table.selectRow(row)
        assert [table.item(row, i).text() for i in range(4)] == ['daily-briefing', '每日简报', '简报接收组', 'daily-session']
        assert not any(table.item(row, i).flags() & Qt.ItemIsEditable for i in range(4))
        assert table.cellWidget(row, 5).currentData() == '<role.general>'
        assert not any(b.isEnabled() for b in (panel.remove_source_button, panel.move_up_button,
                                               panel.move_down_button, panel.session_button))
        assert all(combo.findData('daily-briefing') == -1 for combo in (panel.group_reply_to, panel.group_notice_to))
        panel.move_source(-1)
        panel.remove_source()
        assert table.item(row, 0).text() == 'daily-briefing' and not panel.dirty
        value = panel.form_data()
        assert value['daily_briefing']['instructions'] == '<role.general>\n汇总待办'
        assert [s['conversation'] for s in value['sources']] == ['wxid_test', 'ilink:a:peer']
        panel.daily_enabled.setChecked(False)
        assert table.rowCount() == row and 'daily_briefing' not in panel.form_data()


def test_auto_registered_wecom_group_refresh_and_role(config, monkeypatch):
    path, raw = config
    group = 'wecom:group:team123456'
    with panel_window(path, monkeypatch) as panel:
        raw['sources'].extend([dict(conversation=group, label='企微群聊 · 123456'), dict(conversation='wecom:a', label='甲 企微私聊')])
        path.write_text(yaml.safe_dump(raw), encoding='utf-8')
        panel.show_status(dict(state='监听中', running=True, log='', view='', bindings={group: 'group-session'}))
        assert not panel.dirty
        assert panel.sources.item(1, 3).text() == 'group-session'
        assert panel.group_reply_to.findText('企微群聊 · 123456') > 0
        assert panel.group_reply_to.findText('企微私聊 · 甲') > 0
        assert panel.sources.cellWidget(1, 5).currentText() == '默认 · 群聊'
        assert panel.sources.cellWidget(2, 5).currentText() == '默认 · 私聊'
        for row, user in ((1, group), (2, 'wecom:a')):
            outlet = panel.sources.item(row, 2)
            assert outlet.text() == user and not outlet.flags() & Qt.ItemIsEditable
        panel.sources.item(1, 1).setText('新群名')
        combo = panel.sources.cellWidget(1, 5)
        combo.setCurrentIndex(combo.findData('<role.general>'))
        assert panel.group_reply_to.findText('企微群聊 · 新群名') > 0
        settings = panel.control.validate(panel.form_data())
        assert settings.sources[1].instructions == '<role.general>'
        assert not settings.sources[1].prefix and not settings.sources[1].reply_to


def test_removed_outlet_never_falls_back_to_first_person(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        group = 'wecom:group:test-group'
        panel.add_source(dict(conversation='wecom:a', label='甲'))
        panel.add_source(dict(conversation='wecom:b', label='乙'))
        panel.add_source(dict(conversation=group, label='工作群'))
        assert panel.group_notice_to.currentText() == '不通知'
        panel.group_notice_to.setCurrentIndex(panel.group_notice_to.findData(group))
        assert panel.form_data()['discover_groups']
        panel.group_reply_to.setCurrentIndex(panel.group_reply_to.findData('wecom:b'))
        panel.remove_source()
        assert panel.group_notice_to.currentData() == ''
        assert panel.group_reply_to.currentData() == 'wecom:b'
        panel.group_notice_to.setCurrentText('不通知')
        panel.sources.selectRow(2)
        panel.remove_source()
        assert panel.group_reply_to.currentData() == ''
        panel.populate(panel.form_data())
        panel.add_source(dict(conversation='wecom:group:new-group', label='另一个群'))
        assert panel.dirty and panel.group_reply_to.currentData() == ''
        assert panel.group_reply_to.findData('wecom:group:new-group') > 0
        assert panel.group_reply_to.findData(group) < 0
