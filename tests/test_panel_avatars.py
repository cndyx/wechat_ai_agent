from contextlib import closing
import sqlite3
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage

from agent_bridge.relay import panel_avatars


@pytest.fixture
def cdn(monkeypatch):
    connection = Mock()
    monkeypatch.setattr(panel_avatars, 'HTTPSConnection', connection)
    response = connection.return_value.getresponse.return_value
    response.status = 200
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    image = QImage(1, 1, QImage.Format_RGB32)
    image.fill(0)
    assert image.save(buffer, 'PNG')
    response.read.return_value = bytes(buffer.data())
    return connection


def contacts(directory, rows):
    directory.mkdir()
    with closing(sqlite3.connect(directory / 'contact__contact.db')) as db:
        db.execute('CREATE TABLE contact(username, small_head_url, big_head_url)')
        db.executemany('INSERT INTO contact VALUES (?, ?, ?)', rows)
        db.commit()


def test_only_configured_contacts_and_bound_ilink_share_cached_thumbnails(tmp_path, cdn):
    contacts(tmp_path / 'database-cache', [
        ('wxid_a', 'https://wx.qlogo.cn/mmhead/user/96', ''),
        ('1@chatroom', '', 'https://wx.qlogo.cn/mmcrhead/g/0'),
        ('wxid_other', 'https://wx.qlogo.cn/mmhead/other/96', ''),
    ])
    sources = [dict(conversation='wxid_a', reply_to='ilink:peer'),
               dict(conversation='ilink:peer'), dict(conversation='ilink:other'),
               dict(conversation='1@chatroom', reply_to='wecom:chat'),
               dict(conversation='wecom:chat')]
    image = cdn.return_value.getresponse.return_value.read.return_value
    expected = {'wxid_a': image, 'ilink:peer': image, '1@chatroom': image}
    assert panel_avatars.load_avatars(tmp_path, sources) == expected
    assert panel_avatars.load_avatars(tmp_path, sources) == expected
    assert cdn.call_count == 2
    assert all(c.args == ('wx.qlogo.cn',) for c in cdn.call_args_list)
    assert {c.args for c in cdn.return_value.request.call_args_list} == {
        ('GET', '/mmhead/user/96'), ('GET', '/mmcrhead/g/0')}


def test_missing_contacts_untrusted_urls_and_failed_downloads_leave_placeholders(tmp_path, cdn):
    sources = [dict(conversation='wxid_a'), dict(conversation='wxid_b')]
    assert panel_avatars.load_avatars(tmp_path, sources) == {}
    contacts(tmp_path / 'panel-db-cache', [
        ('wxid_a', 'https://wx.qlogo.cn.example.org/mmhead/a/96', ''),
        ('wxid_b', 'https://wx.qlogo.cn/mmhead/b/96', ''),
    ])
    response = cdn.return_value.getresponse.return_value
    response.status = 302
    assert panel_avatars.load_avatars(tmp_path, sources) == {}
    assert cdn.call_count == 1
    response.status = 200
    response.read.return_value = b'not an image'
    assert panel_avatars.load_avatars(tmp_path, sources) == {}
    cdn.side_effect = TimeoutError
    assert panel_avatars.load_avatars(tmp_path, sources) == {}
    assert not (tmp_path / 'avatars').exists()
