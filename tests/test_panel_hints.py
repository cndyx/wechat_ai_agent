"""Offscreen checks for panel hints, independent of Bridge configuration."""
import os

import pytest
from PySide6.QtCore import QEvent, QPoint
from PySide6.QtGui import QEnterEvent, QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolTip

from agent_bridge.relay.panel_prompts import PromptBrowser, help_icon
from agent_bridge.relay.panel_style import STYLE


@pytest.fixture(scope='module')
def app():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    return QApplication.instance() or QApplication([])


def test_hover_is_immediate_and_not_timed_by_qt(app):
    icon = help_icon('第一条说明')
    icon.setToolTipDuration(1)
    area = icon.screen().availableGeometry()
    icon.move(area.bottomRight() - QPoint(32, 32))
    icon.show()
    app.processEvents()
    try:
        pos = icon.rect().center()
        screen_pos = icon.mapToGlobal(pos)
        app.sendEvent(icon, QEnterEvent(pos, pos, screen_pos))
        assert icon.popup.isVisible() and icon.popup.text() == icon.toolTip()
        app.sendEvent(icon, QHelpEvent(QEvent.ToolTip, pos, screen_pos))
        QTest.qWait(30)
        assert icon.popup.isVisible() and not QToolTip.isVisible()
        icon.setToolTip('独立提示词可引用 <role.private>、<role.group> 或 <role.general>。\n保存并重启后生效。')
        assert icon.popup.text() == icon.toolTip()
        assert area.contains(icon.popup.frameGeometry())
        app.sendEvent(icon, QEvent(QEvent.Leave))
        assert not icon.popup.isVisible()
        app.sendEvent(icon, QEnterEvent(pos, pos, screen_pos))
        icon.hide()
        assert not icon.popup.isVisible()
    finally:
        icon.close()


@pytest.mark.parametrize('roles', [False, True])
def test_prompt_header_shows_only_a_complete_single_line_when_it_fits(app, roles):
    browser = PromptBrowser(lambda: None, roles=roles)
    browser.setStyleSheet(STYLE)
    browser.resize(1200, 440)
    browser.show()
    app.processEvents()
    try:
        hint = browser.entries[browser.key][1]
        summary, _, extra = hint.partition('\n')
        assert browser.usage.text() == summary
        assert browser.help.toolTip() == extra and not browser.usage.wordWrap()
        assert not browser.items.currentItem().toolTip()
        browser.resize(browser.minimumSizeHint().width(), 440)
        app.processEvents()
        fits = browser.usage.fontMetrics().horizontalAdvance(summary) <= browser.usage.width()
        assert browser.usage.text() == (summary if fits else '')
        assert browser.help.toolTip() == (extra if fits else hint)
        assert browser.help.isVisible()
        browser.resize(1200, 440)
        browser.items.setCurrentRow(1)
        app.processEvents()
        assert browser.usage.text() == browser.entries[browser.key][1].split('\n')[0]
        browser.search.setText('一个找不到的提示词')
        assert not browser.usage.text() and not browser.help.isVisible()
    finally:
        browser.close()


def test_prompt_help_only_shows_the_secondary_note(app):
    browser = PromptBrowser(lambda: None)
    browser.resize(1280, 440)
    browser.show()
    try:
        browser.items.setCurrentItem(browser.rows['attachment_reminder'])
        app.processEvents()
        assert '10 秒' in browser.usage.text() and '留空' not in browser.usage.text()
        assert browser.help.isVisible() and browser.help.toolTip() == '留空关闭提醒。'
        browser.items.setCurrentItem(browser.rows['ilink_progress'])
        assert browser.usage.text() == '每次进度更新时向用户发送一次。'
        assert browser.help.toolTip() == '长消息分段时不重复前缀。'
        browser.items.setCurrentItem(browser.rows['ilink_reply'])
        app.processEvents()
        assert browser.usage.text() and not browser.help.isVisible()
    finally:
        browser.close()
