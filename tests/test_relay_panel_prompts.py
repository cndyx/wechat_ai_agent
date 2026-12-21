"""Offline UI contracts for the Bridge prompt browser."""

from concurrent.futures import Future
from unittest.mock import AsyncMock

import yaml

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QComboBox, QInputDialog

from agent_bridge.relay.panel_models import ModelCatalog
from agent_bridge.relay.panel_prompts import BASE
from agent_bridge.relay.messages import MESSAGE_LABELS
from agent_bridge.relay.settings import ADDED_PROMPT_LABELS, BRIDGE_PROTOCOL, WELCOME_PROMPT, AddedPrompts
from tests.helpers import panel_window


def test_prompts_visible_from_dashboard_and_single_instance_activation(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.show()
        panel.prompt_button.click()
        QApplication.processEvents()
        assert panel.tabs.tabText(panel.tabs.currentIndex()) == '提示词与消息'
        assert panel.nav_buttons[panel.tabs.tabText(panel.tabs.currentIndex())].isChecked()
        prompts = panel.prompts
        assert [prompts.scope.tabText(i) for i in range(prompts.scope.count())] == ['对话', '提示词', '菜单']
        assert prompts.key == 'usage_ilink' and prompts.title.text() == '使用提示 · iLink 未绑定'
        assert prompts.audience.text() == '发给用户'
        assert not prompts.editor.isReadOnly() and prompts.editor.toPlainText() == AddedPrompts.usage_ilink
        prompts.scope.setCurrentIndex(1)
        assert prompts.key == BASE and not prompts.editor.isReadOnly()
        assert prompts.audience.text() == '发给模型'
        assert not prompts.reset.isHidden() and not prompts.restore.isHidden()
        prompts.items.setCurrentItem(prompts.rows['welcome'])
        assert prompts.audience.text() == '发给模型'
        assert prompts.key == 'welcome' and prompts.editor.toPlainText() == WELCOME_PROMPT
        prompts.items.setCurrentItem(prompts.rows['protocol'])
        assert prompts.editor.toPlainText() == BRIDGE_PROTOCOL
        panel.nav_buttons['运行概览'].click()
        panel.activate_path.write_text('prompts', encoding='utf8')
        panel.poll()
        assert panel.tabs.currentIndex() == panel.prompt_index
        assert prompts.scope.currentIndex() == 1 and prompts.key == 'protocol'
        assert not panel.dirty
        assert set(panel.form_data()['added_prompts']) == set(ADDED_PROMPT_LABELS)
        prompts.scope.setCurrentIndex(2)
        assert prompts.key == 'command_help'
        prompts.search.setText('首次问候')
        assert prompts.scope.currentIndex() == 1 and prompts.key == 'welcome'
        panel.prompt_shortcut.activated.emit()
        assert prompts.scope.currentIndex() == 1 and prompts.key == 'welcome'
        assert prompts.search.selectedText() == '首次问候'
        assert not panel.dirty


def test_groups_cover_every_template_once_and_search_across_tabs(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.show_prompts()
        panel.show()
        prompts = panel.prompts
        groups = []
        for i in range(3):
            prompts.scope.setCurrentIndex(i)
            groups.append([key for key, row in prompts.rows.items() if not row.isHidden()])
        dialog, model, menu = groups
        assert model[0] == BASE and BASE in panel.form_data()['added_prompts']
        assert len(set(dialog + model + menu)) == len(dialog + model + menu) == len(ADDED_PROMPT_LABELS)
        assert set(dialog + menu) == set(MESSAGE_LABELS)
        assert {k for k in dialog if k.startswith('daily_')} == {'daily_report', 'daily_footer'}
        assert [k for k in model if k.startswith('daily_')] == ['daily_request']
        assert '简报' not in prompts.entries['sender'][1]
        assert prompts.preview('daily_report', '<source.name>') == '每日简报'
        assert dialog[:3] == ['usage_ilink', 'usage_ilink_bound', 'usage_wecom']
        assert model[:5] == [BASE, 'protocol', 'session_info', 'welcome', 'sender']
        assert menu[:3] == ['command_help', 'bind_guide', 'bind_command']
        prompts.search.setText('抄送')
        assert prompts.scope.currentIndex() == 0 and prompts.key == 'cc_message'
        assert [prompts.scope.tabText(i) for i in range(3)] == ['对话 3', '提示词 2', '菜单 0']
        assert not prompts.scope.isTabEnabled(2)
        prompts.scope.setCurrentIndex(1)
        assert prompts.key == 'cc_source'
        prompts.search.setText('_')
        QApplication.processEvents()
        assert prompts.scope.sizeHint().width() <= prompts.scope.width()
        prompts.search.setText('不存在的搜索结果')
        assert prompts.editor is prompts.empty
        prompts.search.setText('绑定指令')
        assert prompts.scope.currentIndex() == 2 and prompts.key == 'bind_command'
        prompts.search.clear()
        assert prompts.key == 'bind_command' and all(prompts.scope.isTabEnabled(i) for i in range(3))
        assert not panel.dirty


def test_user_message_filters_and_cc_preview_round_trip(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        prompts = panel.prompts
        panel.private_instructions.setPlainText('私有角色正文')
        prompts.scope.setCurrentIndex(2)
        prompts.items.setCurrentItem(prompts.rows['bind_command'])
        assert prompts.sample.toPlainText().startswith('/bind ilink:')
        prompts.items.setCurrentItem(prompts.rows['command_help'])
        assert '<role.private>' in prompts.editor.toPlainText() and prompts.fields.isHidden()
        status = next(line for line in prompts.editor.toPlainText().splitlines() if line.startswith('/status '))
        assert '当前' in status and '引用' not in status
        prompts.search.setText('抄送')
        assert prompts.key == 'cc_message'
        assert 'href="session.id"' in prompts.fields.text()
        assert '<message.text>' not in prompts.sample.toPlainText()
        prompts.editor.setPlainText('<session.id>')
        assert '<message.text>' in prompts.sample.toPlainText()
        template = '抄送自 <source.name>\n<message.text>\n关联 <session.id>'
        prompts.editor.setPlainText('<role.private> ' + template)
        assert '私有角色正文' not in prompts.sample.toPlainText()
        prompts.editor.setPlainText(template)
        sample = prompts.sample.toPlainText()
        assert sample.startswith('抄送自 ') and '\n关联 ' in sample and '<' not in sample
        prompts.scope.setCurrentIndex(1)
        assert prompts.rows['cc_message'].isHidden() and not prompts.rows['cc_source'].isHidden()
        prompts.scope.setCurrentIndex(0)
        assert prompts.editor.toPlainText() == template
        monkeypatch.setattr(panel.control, 'processes', lambda: [])
        panel.save()
        panel.future.result(timeout=5)
        panel.poll()
        panel.populate(panel.control.read())
        assert not panel.dirty and prompts.editor.toPlainText() == template
        prompts.reset.click()
        assert prompts.editor.toPlainText() == AddedPrompts.cc_message
        prompts.restore.click()
        assert prompts.editor.toPlainText() == template and not panel.dirty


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
        assert '缺少 <source.materials>' in prompts.sample.toPlainText() and panel.dirty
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
                              label='iLink', instructions='<role.private> + <role.general>'))
        panel.private_instructions.setPlainText('新私聊')
        panel.general_instructions.setPlainText('新通用')
        panel.sources.selectRow(0)
        assert '尚未绑定' in panel.role_preview()
        panel.sources.item(0, 2).setText('ilink:account:peer')
        assert panel.role_preview().startswith(BRIDGE_PROTOCOL + '\n【Bridge 会话信息】')
        assert panel.role_preview().endswith('新私聊 + 新通用')
        assert '渠道标识：ilink:account:peer' in panel.role_preview()
        panel.add_source(dict(conversation='g@chatroom', label='测试群'))
        panel.instructions.setPlainText('新群聊')
        assert panel.role_preview() == BRIDGE_PROTOCOL + '\n新群聊'
        for key in ('wecom_followup', 'idle_request'):
            assert panel.prompts.preview(key, '<role.default>') == '新群聊'


def test_base_edits_structure_and_source_previews_effective_instructions(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        p = panel.prompts
        user = 'ilink:account:peer'
        panel.add_source(dict(conversation=user, ilink_account='account',
                              label='张三 iLink', instructions='当前角色'))
        panel.added_editors['protocol'].setPlainText('当前协议')
        panel.added_editors['session_info'].setPlainText('<session.owner> · <channel.id>')
        p.search.setText('baseInstructions')
        assert p.key == BASE and not p.editor.isReadOnly()
        assert p.editor.toPlainText() == '<bridge.protocol>\n<session.info>\n<role.effective>'
        assert 'href="role.effective"' in p.fields.text()
        assert p.sample.toPlainText().startswith('当前协议\n')
        assert '<role.effective>' not in p.sample.toPlainText()
        assert '当前角色' not in p.sample.toPlainText()
        assert panel.role_preview() == '当前协议\n张三 · ilink:account:peer\n当前角色'
        p.editor.setPlainText('<bridge.protocol>\n<session.info>')
        assert '缺少 <role.effective>' in p.sample.toPlainText()
        custom = '<role.effective>/<bridge.protocol>\n<session.info>'
        p.editor.setPlainText(custom)
        assert panel.role_preview() == '当前角色/当前协议\n张三 · ilink:account:peer'
        value = panel.form_data()
        assert panel.control.validate(value).added_prompts.base_instructions == custom
        panel.populate(value)
        assert p.editor.toPlainText() == custom
        p.reset.click()
        assert p.editor.toPlainText() == AddedPrompts.base_instructions
        p.restore.click()
        assert p.editor.toPlainText() == custom
        from PySide6.QtWidgets import QDialog, QPlainTextEdit
        dialogs = []
        monkeypatch.setattr(QDialog, 'exec', lambda d: dialogs.append(d.findChild(QPlainTextEdit).toPlainText()))
        panel.source_preview.click()
        assert dialogs == [panel.role_preview()]


def test_role_column_preserves_inline_and_multiline_notes_when_rows_move(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        table = panel.sources
        assert not table.cellWidget(0, 5).isEnabled()
        for i, note in enumerate(('精简', '\n使用图纸')):
            panel.add_source(dict(conversation=f'{i}@chatroom', label=f'群{i}', instructions='<role.group>'+note))
            row = table.currentRow()
            role = table.cellWidget(row, 5)
            assert role.currentData() == '<role.group>'
            role.setCurrentIndex(role.findData('<role.general>'))
            assert panel.form_data()['sources'][row]['instructions'] == '<role.general>'+note
        value = panel.form_data()
        panel.populate(value)
        assert panel.form_data() == value
        table.selectRow(2)
        panel.move_source(-1)
        combo = table.cellWidget(1, 5)
        combo.setCurrentIndex(combo.findData('<role.private>'))
        assert panel.form_data()['sources'][1]['instructions'] == '<role.private>\n使用图纸'
        assert panel.form_data()['sources'][2]['instructions'] == '<role.general>精简'
        assert panel.restart_required
        panel.remove_source()
        combo = table.cellWidget(1, 5)
        combo.setCurrentIndex(combo.findData(''))
        assert panel.form_data()['sources'][1]['instructions'] == '精简'
        table.item(1, 4).setText('<role.default>\n仅汇总')
        assert combo.currentData() == '<role.default>'
        assert panel.role_preview().startswith(BRIDGE_PROTOCOL)
        assert panel.role_preview().endswith('仅汇总')


def test_role_column_default_and_independent(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.add_source(dict(conversation='g@chatroom', label='组'))
        combo = panel.sources.cellWidget(1, 5)
        assert combo.currentData() == '<role.default>'
        monkeypatch.setattr(QInputDialog, 'getMultiLineText', lambda *_: ('', False))
        combo.setCurrentIndex(combo.findData(''))
        assert combo.currentData() == '<role.default>'
        assert 'instructions' not in panel.form_data()['sources'][1]
        monkeypatch.setattr(QInputDialog, 'getMultiLineText', lambda *_: ('仅做汇总', True))
        combo.setCurrentIndex(combo.findData(''))
        assert panel.form_data()['sources'][1]['instructions'] == '仅做汇总'
        combo.setCurrentIndex(combo.findData('<role.group>'))
        assert panel.form_data()['sources'][1]['instructions'] == '<role.group>\n仅做汇总'


def test_reload_prompts_respects_dirty_form(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        editor = panel.added_editors['daily_footer']
        original = editor.toPlainText()
        assert original == '以上为每日简报，无需回复。'
        editor.setPlainText('未保存的内容')
        monkeypatch.setattr(QMessageBox, 'question', lambda *_: QMessageBox.No)
        panel.reload_button.click()
        assert panel.dirty and editor.toPlainText() == '未保存的内容'
        monkeypatch.setattr(QMessageBox, 'question', lambda *_: QMessageBox.Yes)
        panel.reload_button.click()
        assert not panel.dirty and editor.toPlainText() == original


def test_protocol_welcome_and_roles_edit_preview_and_reload(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.add_source(dict(conversation='wecom:group:team', label='群'))
        panel.roles.items.setCurrentItem(panel.roles.rows['instructions'])
        assert panel.roles.editor is panel.instructions
        assert panel.roles.editor.objectName() == panel.prompts.editor.objectName()
        assert not any('复制' in b.text() for b in panel.findChildren(QPushButton))
        panel.roles.editor.setPlainText('测试角色')
        panel.added_editors['protocol'].setPlainText('公共指令')
        panel.added_editors['welcome'].setPlainText('新问候')
        assert panel.role_preview() == '公共指令\n测试角色'
        assert panel.dirty
        value = panel.form_data()
        assert panel.control.validate(value).added_prompts.welcome == '新问候'
        panel.populate(value)
        assert not panel.dirty
        assert panel.added_editors['welcome'].toPlainText() == '新问候'
        panel.prompts.scope.setCurrentIndex(1)
        panel.prompts.items.setCurrentItem(panel.prompts.rows['protocol'])
        panel.prompts.reset.click()
        panel.roles.reset.click()
        assert panel.dirty and panel.added_editors['protocol'].toPlainText() == BRIDGE_PROTOCOL
        panel.roles.restore.click()
        panel.prompts.restore.click()
        assert not panel.dirty and panel.role_preview() == '公共指令\n测试角色'


def test_cli_selection_survives_async_refresh_and_missing_model(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        assert isinstance(panel.model, QComboBox) and not panel.model.isEditable()
        panel.populate(dict(panel.form_data(), model='configured'))
        pending = Future()
        monkeypatch.setattr(panel.assets, 'submit', lambda fn: pending)
        panel.nav_buttons['模型与角色'].click()
        assert not panel.model_refresh.isEnabled()
        pending.set_result(ModelCatalog(['one', 'two']))
        panel.poll()
        assert panel.model_refresh.isEnabled()
        assert panel.model.currentData() == 'configured' and not panel.dirty
        assert [panel.model.itemData(i) for i in range(panel.model.count())] == ['', 'one', 'two', 'configured']
        panel.model.setCurrentIndex(panel.model.findData('one'))
        assert panel.dirty and panel.form_data()['model'] == 'one'
        pending = Future()
        panel.model_refresh.click()
        panel.model.setCurrentIndex(panel.model.findData('two'))
        pending.set_result(ModelCatalog(['two', 'one']))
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
                   for w in (panel.account, panel.group_prefix, panel.ilink_login, panel.credentials_button))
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
        assert panel.role_preview().endswith('新的独立角色')
        panel.sources.item(0, 0).setText('group@chatroom')
        assert panel.sources.item(0, 4).flags() & Qt.ItemIsEditable


def test_cli_source_retains_model_and_ignores_stale_results(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.populate(dict(config[1], model='selected'))
        pending = []

        def submit(fn):
            future = Future()
            future.set_running_or_notify_cancel()
            pending.append((future, fn))
            return future

        def catalog(backend, directory, source):
            return ModelCatalog([source], source + ' · 1.0', source + '/codex.exe')

        monkeypatch.setattr(panel.assets, 'submit', submit)
        monkeypatch.setattr('agent_bridge.relay.panel.read_catalog', catalog)
        panel.nav_buttons['模型与角色'].click()
        panel.resize(940, 650)
        panel.show()
        QApplication.processEvents()
        source = panel.codex_cli_source
        assert source.isVisible() and source.currentData() == 'sdk' and not panel.dirty
        source.setCurrentIndex(source.findData('desktop'))
        assert panel.dirty and panel.restart_required
        assert panel.form_data()['codex_cli_source'] == 'desktop'
        assert panel.form_data()['model'] == 'selected'
        for future, fn in reversed(pending):
            future.set_result(fn())
            panel.poll()
        QApplication.processEvents()
        assert panel.models == ['desktop'] and panel.model.currentData() == 'selected'
        assert panel.cli_info.text() == 'desktop · 1.0' and panel.cli_info.toolTip() == 'desktop/codex.exe'
        assert not panel.tabs.currentWidget().horizontalScrollBar().maximum()
        panel.backend.setCurrentIndex(panel.backend.findData('opencode'))
        assert not source.isVisible()
        assert panel.form_data()['codex_cli_source'] == 'desktop'
        panel.populate(dict(config[1], codex_cli_source='desktop'))
        assert source.isVisible() and source.currentData() == 'desktop' and not panel.dirty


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
        reads[0].set_result(ModelCatalog(['codex-z']))
        reads[1].set_result(ModelCatalog(['provider/c', 'provider/b']))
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


def test_cli_source_save_keeps_codex_session(config, monkeypatch):
    path, raw = config
    raw['sources'][0]['session_id'] = 'codex-thread'
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding='utf-8')
    with panel_window(path, monkeypatch) as panel:
        monkeypatch.setattr(panel.control, 'processes', lambda: [])
        panel.codex_cli_source.setCurrentIndex(panel.codex_cli_source.findData('desktop'))
        panel.save()
        panel.future.result(timeout=5)
        panel.poll()
        assert panel.control.settings().codex_cli_source == 'desktop'
        assert panel.control.read()['sources'] == raw['sources']
        panel.reload_config()
        assert panel.codex_cli_source.currentData() == 'desktop' and not panel.dirty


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


def test_attachment_editor_shows_real_syntax_and_live_example(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        prompts = panel.prompts
        prompts.search.setText('file.display_name')
        assert prompts.key == 'attachments'
        assert prompts.editor.toPlainText() == '[<file.display_name>|<file.path>]'
        assert prompts.sample.toPlainText() == r'[装箱单.pdf|C:\资料\0.pdf]'
        prompts.editor.selectAll()
        prompts.fields.linkActivated.emit('file.path')
        assert prompts.editor.toPlainText() == '<file.path>'
        assert prompts.sample.toPlainText() == r'C:\资料\0.pdf'
        panel.populate(panel.form_data())
        assert prompts.editor.toPlainText() == '<file.path>'
        prompts.reset.click()
        assert prompts.editor.toPlainText() == AddedPrompts.attachments
        panel.private_instructions.setPlainText('角色 <file.path>')
        prompts.editor.setPlainText('<role.private> <file.type> <file.path>')
        assert prompts.sample.toPlainText() == r'角色 <file.path> 文件 C:\资料\0.pdf'
