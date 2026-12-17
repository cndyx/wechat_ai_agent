"""Frameless window interactions and channel configuration."""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton

from agent_bridge.relay.panel_prompts import HelpIcon
from tests.helpers import panel_window


def test_native_frame_controls_and_drag_targets(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.show()
        QApplication.processEvents()
        assert panel.windowFlags() & Qt.FramelessWindowHint
        assert panel.frameSize() == panel.size()
        sidebar = panel.findChild(QFrame, 'sidebar')
        calls = []
        handle = panel.windowHandle()
        monkeypatch.setattr(handle, 'startSystemMove', lambda: calls.append('move') or True)
        monkeypatch.setattr(handle, 'startSystemResize', lambda edges: calls.append(edges) or True)
        QTest.mouseClick(sidebar, Qt.LeftButton, pos=QPoint(40, 42))
        QTest.mouseClick(sidebar, Qt.LeftButton, pos=QPoint(2, 3))
        QTest.mouseClick(sidebar, Qt.LeftButton, pos=QPoint(2, 280))
        panel.nav_buttons['渠道接入'].click()
        assert calls == ['move', Qt.LeftEdge | Qt.TopEdge, Qt.LeftEdge]
        controls = {w.accessibleName(): w for w in sidebar.findChildren(QPushButton, 'windowControl')}
        controls['最大化或还原'].click()
        assert panel.isMaximized() and not panel.resize_edges(QPoint(0, 0))
        controls['最大化或还原'].click()
        assert not panel.isMaximized()
        controls['最小化'].click()
        assert panel.isMinimized()
        panel.showNormal()
        controls['关闭面板'].click()
        assert not panel.isVisible()


def test_channel_order_mode_and_credentials(config, monkeypatch):
    monkeypatch.setattr('agent_bridge.relay.panel.user_environment', lambda name: '')
    with panel_window(config[0], monkeypatch) as panel:
        before = panel.form_data()
        panel.resize(940, 650)
        panel.show()
        panel.nav_buttons['渠道接入'].click()
        QApplication.processEvents()
        page = panel.tabs.currentWidget()
        assert not page.horizontalScrollBar().maximum() and not page.verticalScrollBar().maximum()
        headings = page.findChildren(QLabel, 'heading')
        assert [h.text() for h in sorted(headings, key=lambda h: h.y())] == ['iLink', '个人微信 Bot', '企业微信 Bot']
        assert all(page.isAncestorOf(w) for w in (panel.chat_id,
                                                  panel.bot_value, panel.secret_value, panel.credentials_button))
        assert not page.isAncestorOf(panel.accounts_file)
        labels = page.findChildren(QLabel)
        assert any(label.isVisible() and label.text() == '个人微信小号，需要小号在本机微信常驻。能接受微信转发和接入群聊。' for label in labels)
        assert not any('变量名' in label.text() or '变量名' in label.toolTip() for label in labels)
        assert any('只读模式' in icon.toolTip() and 'iLink' in icon.toolTip() and '企微' in icon.toolTip()
                   for icon in page.findChildren(HelpIcon))
        assert panel.wechat_mode.count() == 1
        assert panel.wechat_mode.currentText() == '只读'
        assert panel.form_data()['personal_wechat_send'] is False
        assert not panel.dirty and panel.form_data() == before


def test_footer_and_source_names(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        panel.resize(940, 650)
        panel.show()
        QApplication.processEvents()
        assert panel.save_button.geometry().contains(panel.save_button.x() + 1, panel.notice.geometry().center().y())
        assert panel.save_button.y() - panel.tabs.geometry().bottom() < 12
        assert panel.height() - panel.save_button.geometry().bottom() < 12
        headers = [panel.sources.horizontalHeaderItem(i).text() for i in (0, 2, 3)]
        assert headers == ['消息入口 ID', '消息出口 ID', 'Codex 会话 ID']
        assert all(h in panel.source_search.placeholderText() for h in headers)
        panel.notice.setText('设置提醒' * 18)
        QApplication.processEvents()
        assert panel.notice.geometry().right() < panel.reload_button.x()
        assert panel.restart_button.geometry().right() < panel.width()


def test_custom_credential_keys_still_work_without_visible_fields(config, monkeypatch):
    stored = {}
    monkeypatch.setattr('agent_bridge.relay.panel.user_environment', lambda key: stored.get(key, ''))
    monkeypatch.setattr('agent_bridge.relay.panel.save_environment', stored.__setitem__)
    with panel_window(config[0], monkeypatch) as panel:
        raw = panel.form_data()
        raw['aibot'].update(bot_id_env='CUSTOM_ID', secret_env='CUSTOM_SECRET')
        panel.populate(raw)
        panel.bot_value.setText('demo-id')
        panel.secret_value.setText('demo-secret')
        panel.credentials_button.click()
        assert stored == {'CUSTOM_ID': 'demo-id', 'CUSTOM_SECRET': 'demo-secret'}
        assert not panel.bot_value.text() and not panel.secret_value.text()
        assert panel.form_data() == raw and not panel.dirty
