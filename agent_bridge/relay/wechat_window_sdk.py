"""Open the incoming picture's chat via the installed wechatauto SDK."""
from __future__ import annotations

import time

from .wechat_windows import _on_desktop


def _bring_back(hwnd, gui, keyboard):
    """Use the registered Weixin shortcut once, never launch a client."""
    if _on_desktop(hwnd) and gui.IsWindowVisible(hwnd) and not gui.IsIconic(hwnd):
        return True
    import win32con

    keyboard._raw_key(win32con.VK_CONTROL, True)
    keyboard._raw_key(win32con.VK_MENU, True)
    try:
        keyboard.key(ord('W'))
    finally:
        keyboard._raw_key(win32con.VK_MENU, False)
        keyboard._raw_key(win32con.VK_CONTROL, False)
    for _ in range(30):
        if _on_desktop(hwnd) and gui.IsWindowVisible(hwnd) and not gui.IsIconic(hwnd):
            return True
        time.sleep(0.1)
    return False


def open_chats(db, hwnd, names):
    import win32gui
    from wechatauto.guia import WeChatGUI, WinInput
    from wechatauto.wx import WeChat

    if not names or not _bring_back(hwnd, win32gui, WinInput()):
        return
    for name in names:
        if not _on_desktop(hwnd):
            break
        # ChatWindow rebinds its GUI to the new chat. Start each call on the main window.
        client = WeChat(gui=WeChatGUI(hwnd=hwnd), db=db, start_listener=False)
        client.ChatWindow(name)
