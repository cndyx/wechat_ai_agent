"""Offline UI contracts for the Bridge prompt browser."""

from concurrent.futures import Future
from unittest.mock import AsyncMock

import yaml

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QComboBox, QInputDialog

from agent_bridge.relay.service import WELCOME_PROMPT
from agent_bridge.relay.settings import ADDED_PROMPT_LABELS, BRIDGE_PROTOCOL, AddedPrompts
from tests.helpers import panel_window


def test_prompts_visible_from_dashboard_and_single_instance_activation(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.show()
        panel.prompt_button.click()
        QApplication.processEvents()
        assert panel.tabs.tabText(panel.tabs.currentIndex()) == 'Bridge 附加提示词'
        assert panel.nav_buttons[panel.tabs.tabText(panel.tabs.currentIndex())].isChecked()
        prompts = panel.prompts
        assert not prompts.editor.isReadOnly() and prompts.editor.toPlainText() == BRIDGE_PROTOCOL
        prompts.items.setCurrentItem(prompts.rows['welcome'])
        assert not prompts.editor.isReadOnly() and prompts.editor.toPlainText() == WELCOME_PROMPT
        panel.nav_buttons['运行概览'].click()
        panel.activate_path.write_text('prompts', encoding='utf8')
        panel.poll()
        assert panel.tabs.currentIndex() == panel.prompt_index
        assert not panel.dirty
        assert set(panel.form_data()['added_prompts']) == set(ADDED_PROMPT_LABELS)


def test_search_and_edit_restore_without_losing_another_scene(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        value = panel.form_data()
        value['added_prompts']['personal_background'] = '自定义资料标题'
        panel.populate(value)
        prompts = panel.prompts
        prompts.search.setText('自定义资料标题')
        assert prompts.key == 'personal_background'
        assert not prompts.editor.isReadOnly()
        prompts.editor.setPlainText('刚输入的标题')
        assert '刚输入的标题' in prompts.help.toolTip() and panel.dirty
        prompts.search.setText('这个搜索没有结果')
        assert prompts.editor == prompts.empty
        prompts.search.setText('附件说明')
        assert prompts.key == 'attachments'
        prompts.editor.setPlainText('读取附件')
        prompts.search.clear()
        prompts.items.setCurrentItem(prompts.rows['personal_background'])
        assert prompts.editor.toPlainText() == '刚输入的标题'
        prompts.reset.click()
        assert prompts.editor.toPlainText() == AddedPrompts.personal_background
        prompts.restore.click()
        assert prompts.editor.toPlainText() == '自定义资料标题'
        assert panel.form_data()['added_prompts']['attachments'] == '读取附件'
        prompts.search.setText('[[CC:')
        assert prompts.editor.toPlainText() == BRIDGE_PROTOCOL
        assert panel.dirty


def test_preview_resolves_bound_ilink_and_role_override_from_form(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.add_source(dict(conversation='ilink:account:peer', ilink_account='account',
                              label='iLink', instructions='<DP> + <GPT>'))
        panel.private_instructions.setPlainText('新私聊')
        panel.general_instructions.setPlainText('新通用')
        panel.sources.selectRow(0)
        assert '尚未绑定' in panel.role_preview()
        panel.sources.item(0, 2).setText('ilink:account:peer')
        assert panel.role_preview() == '新私聊 + 新通用\n\n' + BRIDGE_PROTOCOL
        panel.add_source(dict(conversation='g@chatroom', label='测试群'))
        panel.instructions.setPlainText('新群聊')
        assert panel.role_preview() == '新群聊\n\n' + BRIDGE_PROTOCOL


def test_reload_prompts_respects_dirty_form(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        editor = panel.added_editors['daily_chat']
        original = editor.toPlainText()
        editor.setPlainText('未保存的内容')
        monkeypatch.setattr(QMessageBox, 'question', lambda *_: QMessageBox.No)
        panel.reload_button.click()
        assert panel.dirty and editor.toPlainText() == '未保存的内容'
        monkeypatch.setattr(QMessageBox, 'question', lambda *_: QMessageBox.Yes)
        panel.reload_button.click()
        assert not panel.dirty and editor.toPlainText() == original


def test_protocol_welcome_and_roles_edit_preview_and_reload(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.add_source(dict(conversation='group@chatroom', label='群'))
        panel.roles.items.setCurrentItem(panel.roles.rows['instructions'])
        assert panel.roles.editor is panel.instructions
        assert panel.roles.editor.objectName() == panel.prompts.editor.objectName()
        assert not any('复制' in b.text() for b in panel.findChildren(QPushButton))
        panel.roles.editor.setPlainText('测试角色')
        panel.added_editors['protocol'].setPlainText('公共指令')
        panel.added_editors['welcome'].setPlainText('新问候')
        assert panel.role_preview() == '测试角色\n\n公共指令'
        assert panel.dirty
        value = panel.form_data()
        assert panel.control.validate(value).added_prompts.welcome == '新问候'
        panel.populate(value)
        assert not panel.dirty
        assert panel.added_editors['welcome'].toPlainText() == '新问候'
        panel.prompts.reset.click()
        panel.roles.reset.click()
        assert panel.dirty and panel.added_editors['protocol'].toPlainText() == BRIDGE_PROTOCOL
        panel.roles.restore.click()
        panel.prompts.restore.click()
        assert not panel.dirty and panel.role_preview() == '测试角色\n\n公共指令'


def test_cli_selection_survives_async_refresh_and_missing_model(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        assert isinstance(panel.model, QComboBox) and not panel.model.isEditable()
        panel.populate(dict(panel.form_data(), model='configured'))
        pending = Future()
        monkeypatch.setattr(panel.assets, 'submit', lambda fn: pending)
        panel.nav_buttons['模型与角色'].click()
        assert not panel.model_refresh.isEnabled()
        pending.set_result(['one', 'two'])
        panel.poll()
        assert panel.model_refresh.isEnabled()
        assert panel.model.currentData() == 'configured' and not panel.dirty
        assert [panel.model.itemData(i) for i in range(panel.model.count())] == ['', 'one', 'two', 'configured']
        panel.model.setCurrentIndex(panel.model.findData('one'))
        assert panel.dirty and panel.form_data()['model'] == 'one'
        pending = Future()
        panel.model_refresh.click()
        panel.model.setCurrentIndex(panel.model.findData('two'))
        pending.set_result(['two', 'one'])
        panel.poll()
        assert panel.form_data()['model'] == 'two'
        pending = Future()
        panel.model_refresh.click()
        pending.set_exception(RuntimeError('CLI unavailable'))
        panel.poll()
        assert panel.model.currentData() == 'two'
        assert 'CLI unavailable' in panel.notice.text()
        panel.model.setCurrentIndex(0)
        assert panel.form_data()['model'] is None


def test_channels_and_source_avatars_do_not_modify_configuration(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.nav_buttons['渠道接入'].click()
        assert all(panel.tabs.currentWidget().isAncestorOf(w)
                   for w in (panel.account, panel.group_prefix, panel.ilink_login, panel.chat_id))
        assert '企业微信' not in panel.nav_buttons
        value = panel.form_data()
        pending = Future()
        monkeypatch.setattr(panel.assets, 'submit', lambda *args: pending)
        panel.nav_buttons['来源与会话'].click()
        name = panel.sources.item(0, 1)
        assert not name.icon().isNull()
        pending.set_result({})
        panel.poll()
        assert panel.sources.horizontalHeader().visualIndex(1) == 0
        assert not name.icon().isNull() and not panel.dirty and panel.form_data() == value
        before = name.icon().cacheKey()
        name.setText('新名称')
        assert name.icon().cacheKey() != before and panel.dirty


def test_personal_role_editor_uses_the_same_ilink_as_preview(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        assert not panel.sources.item(0, 4).flags() & Qt.ItemIsEditable
        panel.edit_source_instructions()
        assert '先绑定' in panel.notice.text()
        panel.add_source(dict(conversation='ilink:account:peer', ilink_account='account',
                              label='iLink', instructions='原角色'))
        panel.sources.item(0, 2).setText('ilink:account:peer')
        panel.sources.selectRow(0)
        def edit(parent, title, hint, original):
            assert '绑定的 iLink' in title and original == '原角色'
            return '新的独立角色', True
        monkeypatch.setattr(QInputDialog, 'getMultiLineText', edit)
        panel.edit_source_instructions()
        assert panel.sources.item(0, 4).text() == ''
        assert panel.sources.item(1, 4).text() == '新的独立角色'
        assert panel.role_preview().startswith('新的独立角色')
        panel.sources.item(0, 0).setText('group@chatroom')
        assert panel.sources.item(0, 4).flags() & Qt.ItemIsEditable


def test_backend_model_choices_and_stale_catalog(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.populate(dict(panel.form_data(), model='codex-a', opencode_model='provider/b'))
        reads = []

        def query(fn):
            request = Future()
            request.set_running_or_notify_cancel()
            reads.append(request)
            return request

        monkeypatch.setattr(panel.assets, 'submit', query)
        panel.nav_buttons['模型与角色'].click()
        assert panel.backend.currentData() == 'codex' and not panel.dirty
        panel.backend.setCurrentIndex(panel.backend.findData('opencode'))
        assert panel.model.currentData() == 'provider/b'
        panel.resize(940, 650)
        panel.show()
        QApplication.processEvents()
        assert not panel.tabs.currentWidget().horizontalScrollBar().maximum()
        assert '切换后端并保存时会重置所有会话' in panel.permissions.text()
        reads[0].set_result(['codex-z'])
        reads[1].set_result(['provider/c', 'provider/b'])
        panel.poll()
        assert panel.model.findData('codex-z') == -1
        panel.model.setCurrentIndex(panel.model.findData('provider/c'))
        panel.backend.setCurrentIndex(panel.backend.findData('codex'))
        assert panel.model.currentData() == 'codex-a'
        assert panel.form_data()['opencode_model'] == 'provider/c'
        panel.backend.setCurrentIndex(panel.backend.findData('opencode'))
        assert panel.model.currentData() == 'provider/c'
        reads[-1].set_exception(RuntimeError('找不到 CLI'))
        panel.poll()
        assert 'OpenCode' in panel.notice.text()
        assert panel.form_data()['model'] == 'codex-a'


def test_backend_save_resets_session_ids_and_preserves_routes(config, monkeypatch):
    path, raw = config
    old = AsyncMock()
    monkeypatch.setattr('agent_bridge.relay.backend.make_adapter', lambda settings: old)
    monkeypatch.setattr('agent_bridge.agents.opencode_server.opencode_command', lambda: ['opencode'])
    raw['sources'][0]['session_id'] = 'codex-thread'
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding='utf-8')
    with panel_window(path, monkeypatch) as panel:
        before = panel.form_data()
        panel.backend.setCurrentIndex(panel.backend.findData('opencode'))
        assert 'session_id' not in panel.form_data()['sources'][0]
        panel.backend.setCurrentIndex(panel.backend.findData('codex'))
        assert not panel.dirty and panel.form_data() == before
        panel.backend.setCurrentIndex(panel.backend.findData('opencode'))
        monkeypatch.setattr(panel.control, 'processes', lambda: [])
        panel.save()
        panel.future.result(timeout=5)
        panel.poll()
        old.archive_session.assert_awaited_once_with('codex-thread')
        assert panel.control.read()['backend'] == 'opencode'
        assert 'session_id' not in panel.control.read()['sources'][0]
        assert not panel.dirty and panel.sources.item(0, 3).text() == ''
        assert panel.sources.horizontalHeaderItem(3).text() == 'OpenCode 会话 ID'
        assert panel.session_actions[0].isVisible()
        assert not any(action.isVisible() for action in panel.session_actions[1:])
        state = dict(state='监听中', running=True, log='', view='')
        panel.show_status(dict(state, backend='opencode', bindings={'wxid_test': 'ses_new'}))
        panel.show_status(dict(state, backend='codex', bindings={'wxid_test': 'stale'}))
        assert panel.sources.item(0, 3).text() == 'ses_new'
        assert panel.form_data() == panel.control.read()
