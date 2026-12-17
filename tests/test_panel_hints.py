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
        icon.setToolTip('独立提示词可引用 <DP>、<DPG> 或 <GPT>。\n保存并重启后生效。')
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
        assert browser.usage.text() == hint.split('。')[0]
        assert hint in browser.help.toolTip() and not browser.usage.wordWrap()
        minimum = browser.minimumSizeHint().width()
        browser.resize(minimum, 440)
        app.processEvents()
        assert not browser.usage.text() and browser.help.isVisible()
        browser.resize(1200, 440)
        browser.items.setCurrentRow(1)
        app.processEvents()
        assert browser.usage.text() == browser.entries[browser.key][1].split('。')[0]
        browser.search.setText('一个找不到的提示词')
        assert not browser.usage.text() and not browser.help.isVisible()
    finally:
        browser.close()
