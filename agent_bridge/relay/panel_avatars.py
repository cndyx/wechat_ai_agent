"""Source thumbnails from the existing contact cache, shared by bound iLink peers."""
from __future__ import annotations

from contextlib import closing
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
import re
import sqlite3

from PySide6.QtGui import QImage


def _avatar(directory, url):
    match = re.fullmatch(r'https://wx\.qlogo\.cn(/(?:mmhead|mmcrhead)/(?:[\w-]+/)+\d+)', url, re.ASCII)
    if not match:
        return None
    path = directory / sha256(url.encode()).hexdigest()
    if path.is_file():
        return path.read_bytes()

    # A fixed HTTPS endpoint and no redirects keep contact URLs on the WeChat CDN.
    with closing(HTTPSConnection('wx.qlogo.cn', timeout=3)) as client:
        client.request('GET', match[1])
        response = client.getresponse()
        if response.status != 200:
            return None
        data = response.read(1024 * 1024)
    if QImage.fromData(data).isNull():
        return None
    directory.mkdir(exist_ok=True)
    path.write_bytes(data)
    return data


def load_avatars(state_dir: Path, sources: list[dict]) -> dict[str, bytes]:
    """Read only configured personal chats and groups. Call off the UI thread."""
    ids = {s.get('conversation', '') for s in sources}
    contacts = [user for user in ids if user.startswith('wxid_') or user.endswith('@chatroom')]
    if not contacts:
        return {}
    path = state_dir / 'database-cache' / 'contact__contact.db'
    if not path.exists():
        path = state_dir / 'panel-db-cache' / 'contact__contact.db'
    if not path.exists():
        return {}
    marks = ','.join('?' for _ in contacts)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            rows = db.execute(f"SELECT username, COALESCE(NULLIF(small_head_url, ''), big_head_url) "
                              f"FROM contact WHERE username IN ({marks})", contacts).fetchall()
    except sqlite3.Error:
        return {}

    avatars = {}
    for user, url in rows:
        try:
            image = _avatar(state_dir / 'avatars', url or '')
        except (OSError, HTTPException):
            continue
        if image:
            avatars[user] = image

    for source in sources:
        user, peer = source.get('conversation', ''), source.get('reply_to') or ''
        if user.startswith('wxid_') and user in avatars and peer in ids and peer.startswith('ilink:'):
            avatars[peer] = avatars[user]
    return avatars
