"""List personal chat or group candidates from the active listener's contact cache."""
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def contacts(root, account, kind="person"):
    sessions = root / "sessions.json"
    cache = root / "database-cache" / "contact__contact.db"
    if not account or not sessions.is_file() or not cache.is_file():
        return []
    if json.loads(sessions.read_text(encoding="utf-8-sig")).get("account") != account:
        return []

    # Match WeChatDB.wxid, which drops the directory's four-character suffix.
    owner = re.sub(r"_\w{4}$", "", account)
    uri = cache.absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if not db.execute("SELECT 1 FROM contact WHERE username = ?", (owner,)).fetchone():
            return []
        if kind == "group":
            return db.execute(
                "SELECT username, COALESCE(NULLIF(trim(remark), ''), "
                "NULLIF(trim(nick_name), ''), username) AS name FROM contact "
                "WHERE username LIKE '%@chatroom' "
                "ORDER BY name COLLATE NOCASE, username"
            ).fetchall()
        return db.execute(
            "SELECT username, COALESCE(NULLIF(trim(remark), ''), "
            "NULLIF(trim(nick_name), ''), username) AS name FROM contact "
            "WHERE username GLOB 'wxid_?*' AND username NOT LIKE '%@%' AND username <> ? "
            "ORDER BY name COLLATE NOCASE, username", (owner,)
        ).fetchall()


if __name__ == "__main__":
    kind = sys.argv[3] if len(sys.argv) > 3 else "person"
    print(json.dumps(contacts(Path(sys.argv[1]), sys.argv[2], kind)))
