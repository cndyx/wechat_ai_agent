"""Read cached portraits. Only an explicit single-contact selection can fetch one."""
import json
import re
import sqlite3
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path


def fetch_selected(url, path):
    if path.is_file():
        return
    # Even historical http:// entries go to the fixed HTTPS host without redirects.
    match = re.fullmatch(r'https?://wx\.qlogo\.cn(/(?:mmhead|mmcrhead)/(?:[\w-]+/)+\d+)', url, re.ASCII)
    if not match:
        return
    from http.client import HTTPSConnection

    with closing(HTTPSConnection("wx.qlogo.cn", timeout=3)) as client:
        client.request("GET", match[1])
        response = client.getresponse()
        if response.status != 200:
            return
        data = response.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024 or not data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8", b"RIFF")):
        return
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)


def cache_keys(root, contacts, *, selected=False):
    path = root / "database-cache" / "contact__contact.db"
    if not path.is_file() and not selected:
        path = root / "panel-db-cache" / "contact__contact.db"
    if not path.is_file() or not contacts:
        return {}
    marks = ",".join("?" for _ in contacts)
    sql = (
        "SELECT username, COALESCE(NULLIF(small_head_url, ''), big_head_url) "
        f"FROM contact WHERE username IN ({marks})"
    )
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        urls = {user: url for user, url in db.execute(sql, contacts) if url}
    keys = {user: sha256(url.encode()).hexdigest() for user, url in urls.items()}
    if selected and len(contacts) == 1 and contacts[0] in urls:
        user = contacts[0]
        fetch_selected(urls[user], root / "avatars" / keys[user])
    return keys


if __name__ == "__main__":
    print(json.dumps(cache_keys(Path(sys.argv[1]), sys.argv[3:], selected=sys.argv[2] == "selected")))
