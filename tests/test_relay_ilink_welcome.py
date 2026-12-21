import asyncio
import hashlib
import json

import httpx
import pytest

from agent_bridge.relay import ilink
from tests.helpers import CREDS


@pytest.fixture
def account(tmp_path, monkeypatch):
    def save_login(root, value):
        root.mkdir(parents=True, exist_ok=True)
        (root / 'login.dpapi').touch()

    monkeypatch.setattr(ilink, 'save_login', save_login)
    key = hashlib.sha256(CREDS['ilink_bot_id'].encode()).hexdigest()[:16]
    return key, ilink.account_directory(tmp_path, key), ilink.conversation_id(key, 'peer')


def test_first_scan_is_consumed_once_before_listening_and_relogin(tmp_path, account):
    key, root, user = account
    assert ilink.store_account(tmp_path, CREDS) == {'account': key, 'peer': 'peer'}
    path = root / 'cursor.json'
    assert json.loads(path.read_text()) == dict(bot_id='bot', cursor='', welcome=user)
    assert ilink.take_welcome(root, CREDS, key, {user}) == user
    assert json.loads(path.read_text()) == dict(bot_id='bot', cursor='')
    assert ilink.take_welcome(root, CREDS, key, {user}) == ''
    ilink.store_account(tmp_path, dict(CREDS, bot_token='renewed'))
    assert ilink.take_welcome(root, CREDS, key, {user}) == ''


async def test_cancel_before_qr_confirmation_does_not_mark_account(tmp_path, monkeypatch):
    def response(request):
        if request.url.path.endswith('/get_bot_qrcode'):
            return httpx.Response(200, json=dict(qrcode='id', qrcode_img_content='image'))
        raise asyncio.CancelledError()

    client = httpx.AsyncClient(transport=httpx.MockTransport(response))
    monkeypatch.setattr(ilink.httpx, 'AsyncClient', lambda **kwargs: client)
    with pytest.raises(asyncio.CancelledError):
        await ilink.login(tmp_path, lambda image: None)
    assert not list(tmp_path.iterdir())


def test_welcome_requires_same_bot_peer_account_and_enabled_source(tmp_path, account):
    key, root, user = account
    ilink.store_account(tmp_path, CREDS)
    assert ilink.take_welcome(root, CREDS, key, set()) == ''
    assert ilink.take_welcome(root, CREDS, key, {'ilink:peer'}) == ''
    assert ilink.take_welcome(root, CREDS, 'other', {'ilink:other:peer'}) == ''
    assert ilink.take_welcome(root, dict(CREDS, ilink_bot_id='other'), key, {user}) == ''
    assert ilink.take_welcome(root, dict(CREDS, ilink_user_id='other'), key, {f'ilink:{key}:other'}) == ''
    assert ilink.take_welcome(root, {'ilink_bot_id': 'bot'}, key, {user}) == ''
    assert ilink.take_welcome(root, CREDS, key, {user}) == user


def test_imported_login_without_cursor_is_not_a_first_scan(tmp_path, account):
    key, root, user = account
    ilink.save_login(root, CREDS)
    assert ilink.take_welcome(root, CREDS, key, {user}) == ''
    ilink.store_account(tmp_path, CREDS)
    assert not (root / 'cursor.json').exists()


def test_existing_cursor_is_untouched_even_if_login_missing(tmp_path, account):
    key, root, user = account
    path = root / 'cursor.json'
    ilink.write_json(path, dict(bot_id='bot', cursor='previous'))
    before = path.read_bytes()
    ilink.store_account(tmp_path, CREDS)
    assert ilink.take_welcome(root, CREDS, key, {user}) == ''
    assert path.read_bytes() == before


def test_migrated_account_keeps_cursor_without_welcome(tmp_path, account):
    key, root, user = account
    ilink.save_login(root, CREDS)
    path = root / 'cursor.json'
    state = dict(bot_id=CREDS['ilink_bot_id'], cursor='saved')
    ilink.write_json(path, state)
    assert ilink.store_account(tmp_path, CREDS)['account'] == key
    assert ilink.take_welcome(root, CREDS, key, {user}) == ''
    assert json.loads(path.read_text()) == state


def test_cannot_welcome_unless_consumption_is_saved(tmp_path, account, monkeypatch):
    key, root, user = account
    ilink.store_account(tmp_path, CREDS)

    def fail(path, value):
        raise OSError('read only')

    monkeypatch.setattr(ilink, 'write_json', fail)
    assert ilink.take_welcome(root, CREDS, key, {user}) == ''
