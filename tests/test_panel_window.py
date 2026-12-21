"""Frameless window interactions and channel configuration."""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QFileDialog, QFrame, QLabel, QPushButton

from agent_bridge.relay.management import wechat_bot_fields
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
        assert [h.text() for h in sorted(headings, key=lambda h: h.y())] == ['个人微信 iLink', '个人微信 Bot 🤖', '企业微信 Bot 🤖']
        assert all(page.isAncestorOf(w) for w in (panel.bot_value, panel.secret_value, panel.credentials_button))
        assert panel.bot_value.y() == panel.secret_value.y()
        assert panel.bot_value.geometry().right() < panel.secret_value.x()
        assert not any(b.text() in {'查找微信会话', '识别并绑定群聊', '取消绑定'} for b in page.findChildren(QPushButton))
        assert not page.isAncestorOf(panel.accounts_file)
        labels = page.findChildren(QLabel)
        icons = page.findChildren(HelpIcon)
        assert not any(label.text() == '群聊 ID' for label in labels)
        assert any('@机器人' in label.text() and '来源与会话' in label.text() for label in labels)
        assert any('不监听' in icon.toolTip() and '引用' in icon.toolTip() for icon in icons)
        assert any(label.isVisible() and '保持微信桌面端登录' in label.text() + label.toolTip() for label in labels)
        assert not any('变量名' in label.text() or '变量名' in label.toolTip() for label in labels)
        assert any('只读模式' in icon.toolTip() and 'iLink' in icon.toolTip() and '企微' in icon.toolTip() for icon in icons)
        assert not any('管理群' in label.text() + label.toolTip() for label in labels)
        assert any('转发消息' in icon.toolTip() and '个人微信 Bot' in icon.toolTip() for icon in icons)
        assert not any(box.text() == '发现新群时通知' for box in page.findChildren(QCheckBox))
        assert any(label.text() == 'Bot的二维码名片' for label in labels)
        assert any(icon.toolTip() == 'iLink 发送 /bind 绑定指令后，发送此名片。\n对应变量 <wechat_bot.qr>' for icon in icons)
        assert panel.prefer_group_sender.isVisible()
        for left, right in ((panel.wechat_mode, panel.qr_view), (panel.group_prefix, panel.group_reply_to),
                            (panel.group_notice_to, panel.prefer_group_sender)):
            assert left.geometry().right() < right.x()
            assert left.y() <= right.geometry().center().y() < left.y() + left.height()
        assert not panel.group_prefix.toolTip()
        for title, field, detail in (('群聊bot指令前缀', panel.group_prefix, '3 分钟'),
                                     ('群聊回复到', panel.group_reply_to, '为单个群另设出口'),
                                     ('发现新群时通知', panel.group_notice_to, '开启新群通知时')):
            label, = [w for w in labels if w.text() == title]
            icon, = [w for w in icons if detail in w.toolTip()]
            assert field.isVisible() and icon.isVisible() and '**' not in icon.toolTip()
            edge = label.mapTo(page, label.rect().topRight())
            center = icon.mapTo(page, icon.rect().center())
            assert edge.x() < center.x() < field.mapTo(page, QPoint()).x()
            assert edge.y() <= center.y() < edge.y() + label.height()
        assert panel.wechat_mode.count() == 1
        assert panel.wechat_mode.currentText() == '只读'
        assert panel.form_data()['personal_wechat_send'] is False
        assert not panel.dirty and panel.form_data() == before


def test_group_sender_preference_round_trip(config, monkeypatch):
    with panel_window(config[0], monkeypatch) as panel:
        option = panel.prefer_group_sender
        assert not option.isChecked() and not panel.control.settings().prefer_group_sender
        for enabled in (True, False):
            option.setChecked(enabled)
            assert panel.dirty
            panel.control.save(panel.form_data())
            assert panel.control.settings().prefer_group_sender is enabled
            option.setChecked(not enabled)
            panel.populate(panel.control.read())
            assert option.isChecked() is enabled and not panel.dirty


def test_contact_qr_changes_for_bind_only_after_save(config, monkeypatch, tmp_path):
    path = config[0]
    original = path.read_bytes()
    new = tmp_path / 'new.jpg'
    actions = iter(['关闭', '取消', '保存二维码'])
    previews = []

    def preview(dialog):
        buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
        image = dialog.findChild(QLabel).pixmap().toImage()
        previews.append((image.pixelColor(0, 0).name(), '保存二维码' in buttons))
        buttons[next(actions)].click()
        return dialog.result()

    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args: (str(new), ''))
    monkeypatch.setattr(QDialog, 'exec', preview)
    with panel_window(path, monkeypatch) as panel:
        before = panel.form_data()
        assert panel.qr_status.text() == '未配置'
        assert not panel.qr_view.isEnabled() and panel.qr_choose.isEnabled()
        state = panel.control.settings().state_dir
        state.mkdir(exist_ok=True)
        old = state / 'wechat-contact-qr.png'
        image = QImage(8, 8, QImage.Format_RGB32)
        image.fill(Qt.white)
        assert image.save(str(old))
        previous = old.read_bytes()
        image.fill(Qt.black)
        assert image.save(str(new))
        panel.reload_config()
        assert panel.qr_status.text() == '✅已配置'
        assert panel.qr_view.isEnabled() and panel.qr_choose.isEnabled()
        panel.qr_view.click()
        panel.qr_choose.click()
        assert old.read_bytes() == previous and not (state / 'wechat-contact-qr.jpg').exists()
        panel.qr_choose.click()
        assert previews == [('#ffffff', False), ('#000000', True), ('#000000', True)]
        assert wechat_bot_fields('', state_dir=state)['qr'].read_bytes() == new.read_bytes()
        assert panel.form_data() == before and not panel.dirty and path.read_bytes() == original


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
        assert panel.sources.contextMenuPolicy() == Qt.DefaultContextMenu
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
