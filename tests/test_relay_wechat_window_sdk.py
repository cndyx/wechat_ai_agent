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
    db = object()
    windows.open_missing_windows(db, {'a': '甲', 'b': '乙', 'c': '丙（绑定显示名重复）', 'd': '丁（未找到微信显示名）'})
    sdk.open_chats.assert_called_once_with(db, 12, ['乙'])


@pytest.fixture
def fake_wechat(monkeypatch):
    gui = Mock()
    gui.IsIconic.return_value = False
    keyboard = Mock()
    windows, clients = Mock(), Mock()
    stubs = {
        'win32gui': gui, 'win32con': SimpleNamespace(VK_CONTROL=17, VK_MENU=18),
        'wechatauto.guia': SimpleNamespace(WinInput=lambda: keyboard, WeChatGUI=windows),
        'wechatauto.wx': SimpleNamespace(WeChat=clients),
    }
    for name, value in stubs.items():
        monkeypatch.setitem(sys.modules, name, value)
    monkeypatch.setattr(sdk, '_on_desktop', Mock(return_value=True))
    monkeypatch.setattr(sdk, 'time', SimpleNamespace(sleep=Mock()))
    return keyboard, windows, clients


def test_other_desktop_shortcut_once_then_native_chats_from_same_main_window(fake_wechat):
    keyboard, windows, clients = fake_wechat
    sdk._on_desktop.side_effect = [False, False, True, True, True]
    db = object()
    first_gui, second_gui = Mock(), Mock()
    windows.side_effect = [first_gui, second_gui]
    first, second = Mock(), Mock()
    clients.side_effect = [first, second]
    sdk.open_chats(db, 77, ['甲', '乙'])
    assert keyboard.method_calls == [
        call._raw_key(17, True), call._raw_key(18, True), call.key(ord('W')),
        call._raw_key(18, False), call._raw_key(17, False)]
    assert windows.call_args_list == [call(hwnd=77), call(hwnd=77)]
    assert clients.call_args_list == [
        call(gui=first_gui, db=db, start_listener=False),
        call(gui=second_gui, db=db, start_listener=False)]
    first.ChatWindow.assert_called_once_with('甲')
    second.ChatWindow.assert_called_once_with('乙')


def test_unresponsive_shortcut_does_not_open_or_repeat(fake_wechat):
    keyboard, _, clients = fake_wechat
    sdk._on_desktop.return_value = False
    sdk.open_chats(object(), 77, ['甲', '乙'])
    keyboard.key.assert_called_once_with(ord('W'))
    clients.assert_not_called()


def test_active_desktop_skips_shortcut_and_stops_if_desktop_changes(fake_wechat):
    keyboard, windows, clients = fake_wechat
    sdk._on_desktop.side_effect = [True, True, False]
    sdk.open_chats(object(), 77, ['甲', '乙'])
    keyboard.key.assert_not_called()
    windows.assert_called_once_with(hwnd=77)
    clients.assert_called_once()
