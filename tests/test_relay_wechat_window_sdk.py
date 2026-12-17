import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from agent_bridge.relay import service as relay, wechat_windows as windows, wechat_window_sdk as sdk
from agent_bridge.relay.settings import Source
from tests.helpers import raw


async def test_only_incoming_wechat_pictures_trigger_maintenance(service, monkeypatch):
    service.sources = {s.conversation: s for s in (
        Source('wxid_test', '甲', reply_to='ilink:a'), Source('g@chatroom', '群', prefix='/ai'))}
    service.listener = SimpleNamespace(db=object())
    monkeypatch.setattr(relay, 'os', SimpleNamespace(name='nt'))
    monitor = service.health.windows
    monitor.image = Mock()
    for kind in ('文本', '文件', '文件/链接/卡片', '语音', '视频', '位置'):
        service.enqueue(relay.accept(raw(type=kind), service.sources, service.self_id, service.settings.account))
    for origin in ('ilink', 'wecom_private'):
        service.enqueue(('media', 'wxid_test', {'kind': '图片', 'origin': origin, 'sender': 'a'}))
    assert relay.accept(raw(type='图片', is_self=True), service.sources, service.self_id, 'me') is None
    monitor.image.assert_not_called()
    for user in service.sources:
        event = relay.accept(raw(username=user, type='图片'), service.sources, service.self_id, 'me')
        service.enqueue(event)
        assert monitor.image.call_args.args[2] == user
    assert monitor.image.call_count == 2


def test_already_open_or_ambiguous_targets_are_never_clicked(monkeypatch):
    monkeypatch.setattr(windows, '_window_titles', lambda: ({'甲'}, 12))
    monkeypatch.setattr(sdk, 'open_chats', Mock())
    windows.open_missing_windows({'a': '甲', 'b': '乙', 'c': '丙（绑定显示名重复）', 'd': '丁（未找到微信显示名）'})
    sdk.open_chats.assert_called_once_with(12, ['乙'])


@pytest.fixture
def fake_wechat(monkeypatch):
    driver = Mock(_win=None)
    driver.ensure_window.return_value = False
    gui = Mock()
    gui.IsIconic.return_value = False
    gui.GetForegroundWindow.return_value = 77
    keyboard = Mock()
    stubs = {
        'win32gui': gui, 'win32con': SimpleNamespace(VK_CONTROL=17, VK_MENU=18),
        'win32process': SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (3, 4)),
        'wechatauto.guia': SimpleNamespace(WinInput=lambda: keyboard, window_owner_pid=lambda *p: 4),
        'wechatauto.uia_driver': SimpleNamespace(WeChatUIA=Mock(return_value=driver)),
    }
    for name, value in stubs.items():
        monkeypatch.setitem(sys.modules, name, value)
    monkeypatch.setattr(sdk, 'ctypes', SimpleNamespace(windll=SimpleNamespace(user32=Mock(GetDpiForWindow=lambda h: 192))))
    monkeypatch.setattr(sdk, '_row', Mock(return_value=(200, 350)))
    monkeypatch.setattr(sdk, '_menu_point', Mock(return_value=(240, 400)))
    monkeypatch.setattr(sdk, '_on_desktop', Mock(return_value=True))
    monkeypatch.setattr(sdk, 'time', SimpleNamespace(sleep=Mock()))
    return gui, keyboard, driver


def test_other_desktop_shortcut_once_and_right_click_only(fake_wechat):
    gui, keyboard, driver = fake_wechat
    sdk._on_desktop.side_effect = [False, False, True, True, True]
    sdk.open_chats(77, ['甲'])
    assert keyboard.method_calls == [
        call._raw_key(17, True), call._raw_key(18, True), call.key(ord('W')),
        call._raw_key(18, False), call._raw_key(17, False),
        call.send_input_click(200, 350, right=True), call.send_input_click(240, 400)]
    driver.ensure_window.assert_called_once_with(wake=False)
    sys.modules['wechatauto.uia_driver'].WeChatUIA.assert_called_once_with(hwnd=77)


def test_unresponsive_shortcut_does_not_click_or_repeat(fake_wechat):
    gui, keyboard, driver = fake_wechat
    sdk._on_desktop.return_value = False
    sdk.open_chats(77, ['甲', '乙'])
    keyboard.key.assert_called_once_with(ord('W'))
    driver.ensure_window.assert_not_called()
    keyboard.send_input_click.assert_not_called()


def test_no_shortcut_on_active_desktop_and_no_click_after_focus_change(fake_wechat):
    gui, keyboard, driver = fake_wechat
    gui.GetForegroundWindow.return_value = 88
    sdk.open_chats(77, ['甲'])
    keyboard.key.assert_not_called()
    keyboard.send_input_click.assert_not_called()


def test_ocr_uses_exact_unique_titles_and_ignores_preview_lines(monkeypatch):
    ocr = Mock()
    monkeypatch.setitem(sys.modules, 'wechatauto.guia', SimpleNamespace(ScreenOCR=ocr))
    row = ('甲', 230, 112, 30, 28)
    ocr.recognize.return_value = [row, ('甲工装', 230, 20, 30, 28), ('甲', 230, 158, 30, 21)]
    assert sdk._ocr_point(Mock(), '甲', 2) == (245, 126)
    ocr.recognize.return_value = [row, row]
    assert sdk._ocr_point(Mock(), '甲', 2) is None
    ocr.recognize.return_value = [('独立窗囗显示', 12, 2, 30, 28)]
    assert sdk._ocr_point(Mock(), sdk.MENU, 2, menu=True) == (27, 16)
