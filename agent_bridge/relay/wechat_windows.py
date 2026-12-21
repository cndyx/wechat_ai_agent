"""Match Weixin chats across desktops and open missing image sources on demand."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import json
import sqlite3

import psutil

from .history import write_json
from .settings import load

PENDING = 'wechat-window-targets.json'


@contextmanager
def maintenance_targets(state_dir, targets):
    path = state_dir / PENDING
    write_json(path, list(targets))
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def open_missing_windows(db, missing):
    from .wechat_window_sdk import open_chats

    titles, hwnd = _window_titles()
    if hwnd:
        names = [name for name in missing.values() if name not in titles
                 and not name.endswith(('（绑定显示名重复）', '（未找到微信显示名）'))]
        open_chats(db, hwnd, names)


def window_targets(sources) -> dict[str, str]:
    return {s.conversation: s.label for s in sources
            if s.conversation.endswith('@chatroom')
            or (s.conversation.startswith('wxid_') and s.reply_to.startswith('ilink:'))}


def _on_desktop(hwnd):
    import ctypes as ct
    from ctypes import wintypes as wt

    cloaked = wt.DWORD()
    # DWMWA_CLOAKED includes windows hidden by the shell on other virtual desktops.
    hr = ct.windll.dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), 14, ct.byref(cloaked), ct.sizeof(cloaked))
    return hr == 0 and not cloaked.value


def _window_titles() -> tuple[set[str], int | None]:
    import win32gui
    import win32process

    pids = {p.pid for p in psutil.process_iter(['name'])
            if (p.info['name'] or '').lower() in {'weixin.exe', 'wechat.exe'}}
    titles = set()
    main = None

    def visit(hwnd, _):
        nonlocal main
        if win32process.GetWindowThreadProcessId(hwnd)[1] not in pids:
            return True
        if not win32gui.GetClassName(hwnd).endswith('QWindowIcon'):
            return True
        title = win32gui.GetWindowText(hwnd)
        if title in {'微信', 'Weixin', 'WeChat'}:
            main = hwnd
        elif title and win32gui.IsWindowVisible(hwnd):
            # Minimized and virtual-desktop-cloaked chats still count as open.
            titles.add(title)
        return True

    win32gui.EnumWindows(visit, None)
    return titles, main


def _missing(targets, names, titles, wanted=None):
    counts = Counter(names.get(user) for user in targets)
    missing = {}
    for user, label in targets.items():
        if wanted is not None and user not in wanted:
            continue
        name = names.get(user)
        if not name or name == user:
            missing[user] = f'{label}（未找到微信显示名）'
        elif counts[name] > 1:
            missing[user] = f'{name}（绑定显示名重复）'
        elif name not in titles:
            missing[user] = name
    return missing


def inspect_windows(db, targets: dict[str, str], wanted=None) -> tuple[dict[str, str], bool]:
    """Count chat titles on all desktops, including when the main window is cloaked."""
    titles, hwnd = _window_titles()
    return _missing(targets, db.nickname_map(refresh=True), titles, wanted), hwnd is not None


def main(argv=None):
    parser = argparse.ArgumentParser(description='用 Bridge 最近刷新过的联系人缓存核对微信独立窗口')
    parser.add_argument('--config', default='config.wecom.yaml')
    parser.add_argument('--pending', action='store_true', help='仅核对此轮来图后仍缺窗的会话')
    args = parser.parse_args(argv)
    cfg = load(args.config, validate_credentials=False)
    targets = window_targets(cfg.sources)
    wanted = targets.keys()
    if args.pending:
        pending = cfg.state_dir / PENDING
        if not pending.exists():
            print('没有待处理的来图会话。')
            return
        wanted = wanted & set(json.loads(pending.read_text(encoding='utf8')))
    path = cfg.state_dir / 'database-cache' / 'contact__contact.db'
    ids = ','.join('?' for _ in targets)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        names = {user: remark or nick or user for user, remark, nick in db.execute(
            f'SELECT username, remark, nick_name FROM contact WHERE username IN ({ids})', tuple(targets))}
    titles, hwnd = _window_titles()
    missing = _missing(targets, names, titles, wanted)
    if missing and (not hwnd or not _on_desktop(hwnd)):
        print('当前桌面无法访问原微信主窗口，请等待原窗口可用，不要启动微信。')
    for user, label in targets.items():
        if user not in wanted:
            continue
        if user in missing:
            print(f'未匹配  {label}  {missing[user]}')
        else:
            print(f'已匹配  {label}  {names[user]}')


if __name__ == '__main__':
    main()
