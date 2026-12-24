"""Offline checks for single-contact preview and the existing portrait cache."""
import base64
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from panel_avatars import cache_keys


class AvatarTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        db = self.root / "database-cache" / "contact__contact.db"
        db.parent.mkdir()
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE contact (username, small_head_url, big_head_url)")
            conn.executemany("INSERT INTO contact VALUES (?,?,?)", [
                ("a", "https://wx.qlogo.cn/mmhead/id_a/132", ""),
                ("b", "", "http://wx.qlogo.cn/mmcrhead/id_b/0"),
                ("other", "https://wx.qlogo.cn.example.org/mmhead/test/1", ""),
            ])
            conn.commit()
        self.https = self.enterContext(patch("http.client.HTTPSConnection"))
        self.response = self.https.return_value.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )

    def test_only_fetches_one_selected_contact_then_uses_cache(self):
        keys = cache_keys(self.root, ["a", "b"])
        cache_keys(self.root, ["a", "b"], selected=True)
        cache_keys(self.root, ["other"], selected=True)
        self.https.assert_not_called()
        for _ in range(2):
            self.assertEqual(cache_keys(self.root, ["b"], selected=True), {"b": keys["b"]})
        self.https.assert_called_once_with("wx.qlogo.cn", timeout=3)
        self.https.return_value.request.assert_called_once_with("GET", "/mmcrhead/id_b/0")
        self.assertEqual([p.name for p in (self.root / "avatars").iterdir()], [keys["b"]])
        self.assertEqual((self.root / "avatars" / keys["b"]).read_bytes(), self.response.read.return_value)

    def test_no_redirect_or_invalid_response_is_cached(self):
        for status, body in ((302, b""), (200, b"error"), (200, b"\xff\xd8\xff" + bytes(1024 * 1024))):
            self.response.status, self.response.read.return_value = status, body
            cache_keys(self.root, ["a"], selected=True)
        self.assertFalse((self.root / "avatars").exists())
        self.assertEqual(self.https.call_count, 3)
