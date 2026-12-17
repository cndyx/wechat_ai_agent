"""Open the incoming picture's chat via the installed wechatauto SDK."""
from __future__ import annotations

import ctypes
import time

from .wechat_windows import _on_desktop

MENU = '独立窗口显示'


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


def _ocr_point(image, name, dpi, *, menu=False):
    from wechatauto.guia import ScreenOCR

    # Recognition at two sizes helps with small Chinese labels at high DPI.
    for scale in (1, 2):
        bitmap = image if scale == 1 else image.resize((image.width * scale, image.height * scale))
        matches = []
        for text, x, y, width, height in ScreenOCR.recognize(bitmap):
            if menu:
                text = text.replace('囗', '口')
            elif not (90 <= x / scale / dpi <= 155 and height / scale / dpi >= 12):
                continue  # title column only, exclude timestamps and message previews
            if text == name:
                matches.append(((x + width // 2) // scale, (y + height // 2) // scale))
        if matches:
            return matches[0] if len(matches) == 1 else None


def _row(hwnd, driver, name, dpi):
    import win32gui
    from wechatauto.utils.win32 import capture

    if driver._win is not None:
        import uiautomation
        for cell, _ in uiautomation.WalkControl(driver._win, maxDepth=20):
            if cell.AutomationId == 'session_item_' + name:
                rect = cell.BoundingRectangle
                return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2

    # Weixin 4.x may expose only its outer Qt window. Read the visible sidebar.
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    image = capture(hwnd, (left, top, min(right, left + round(340 * dpi)), bottom))
    point = _ocr_point(image, name, dpi)
    if point:
        return left + point[0], top + point[1]


def _menu_point(driver, x, y, dpi):
    from PIL import ImageGrab

    if driver._win is not None:
        item = driver._uia_find_menu_item(MENU, max_depth=22)
        if item is not None and item.Name == MENU:
            rect = item.BoundingRectangle
            return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    # A context menu can extend above the pointer when the row is near the bottom.
    dx, dy = round(210 * dpi), round(360 * dpi)
    left, top = x - dx, y - dy
    image = ImageGrab.grab((left, top, x + dx, y + dy), all_screens=True)
    point = _ocr_point(image, MENU, dpi, menu=True)
    if point:
        return left + point[0], top + point[1]


def open_chats(hwnd, names):
    import win32gui
    import win32process
    from wechatauto.guia import WinInput, window_owner_pid
    from wechatauto.uia_driver import WeChatUIA

    keyboard = WinInput()
    if not names or not _bring_back(hwnd, win32gui, keyboard):
        return
    driver = WeChatUIA(hwnd=hwnd)
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96
    for name in names:
        if not _on_desktop(hwnd):
            break
        if not driver.ensure_window(wake=False) and not driver._force_foreground(hwnd):
            break
        point = _row(hwnd, driver, name, dpi)
        if not point or win32gui.GetForegroundWindow() != hwnd or window_owner_pid(*point) != pid:
            continue
        keyboard.send_input_click(*point, right=True)
        item = _menu_point(driver, *point, dpi)
        if not item or not _on_desktop(hwnd) or window_owner_pid(*item) != pid:
            break
        keyboard.send_input_click(*item)
