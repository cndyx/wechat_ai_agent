"""iLink private chat: QR login, long polling and replies. No outbound retries."""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
from pathlib import Path
import secrets
import re
from urllib.parse import urlsplit, urlencode

import httpx

from .history import write_json

log = logging.getLogger(__name__)
BASE_URL = 'https://ilinkai.weixin.qq.com'
CDN_URL = 'https://novac2c.cdn.weixin.qq.com/c2c/download'
ENTROPY = b'AgentBridge/ilink/v1'


def attachment_kind(path):
    return 'image' if Path(path).suffix.lower() in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.tif', '.tiff'} else 'file'


def checked_base(value):
    parts = urlsplit(value)
    if (parts.scheme != 'https' or not parts.hostname or
            not (parts.hostname == 'ilinkai.weixin.qq.com' or parts.hostname.endswith('.ilinkai.weixin.qq.com'))
            or parts.username or parts.password or parts.port not in (None, 443)
            or parts.query or parts.fragment):
        raise ValueError('Invalid iLink API host')
    return value.rstrip('/')


def save_login(root, value):
    from agent_bridge.channels.wechat_key_cache import _protect
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    checked_base(value.get('baseurl') or BASE_URL)
    if not all(value.get(k) for k in ('bot_token', 'ilink_bot_id', 'ilink_user_id')):
        raise ValueError('Incomplete iLink login')
    path = root / 'login.dpapi'
    temporary = path.with_suffix('.tmp')
    temporary.write_bytes(_protect(json.dumps(value).encode(), ENTROPY))
    temporary.replace(path)


def load_login(root):
    from agent_bridge.channels.wechat_key_cache import _unprotect
    value = json.loads(_unprotect((Path(root) / 'login.dpapi').read_bytes(), ENTROPY))
    checked_base(value.get('baseurl') or BASE_URL)
    return value


def account_directory(root, account):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', account):
        raise ValueError('Invalid iLink account ID')
    return Path(root) if account == 'default' else Path(root) / 'accounts' / account


def conversation_id(account, peer):
    return 'ilink:' + peer if account == 'default' else 'ilink:' + account + ':' + peer


def store_account(root, value):
    account = hashlib.sha256(value['ilink_bot_id'].encode()).hexdigest()[:16]
    # Preserve the first deployment's source ID and Codex binding on re-login.
    if (Path(root) / 'login.dpapi').exists():
        try:
            if load_login(root)['ilink_bot_id'] == value['ilink_bot_id']:
                account = 'default'
        except Exception as exc:
            log.warning('Existing iLink login unreadable: type=%s', type(exc).__name__)
    save_login(account_directory(root, account), value)
    return dict(account=account, peer=value['ilink_user_id'])


async def login(root, on_qr):
    """Return account/peer identifiers only; credentials never reach logs or the GUI."""
    async with httpx.AsyncClient(timeout=40, headers={'iLink-App-ClientVersion': '1'}) as client:
        response = await client.get(BASE_URL + '/ilink/bot/get_bot_qrcode', params={'bot_type': '3'})
        response.raise_for_status()
        qr = response.json()
        if not qr.get('qrcode') or not qr.get('qrcode_img_content'):
            raise ValueError('Missing iLink QR')
        on_qr(qr['qrcode_img_content'])
        while True:
            try:
                response = await client.get(BASE_URL + '/ilink/bot/get_qrcode_status', params={'qrcode': qr['qrcode']})
            except httpx.ReadTimeout:
                continue
            response.raise_for_status()
            value = response.json()
            if value.get('status') == 'confirmed':
                return store_account(root, {k: value.get(k, '') for k in ('bot_token', 'ilink_bot_id', 'ilink_user_id', 'baseurl')})
            if value.get('status') == 'expired':
                raise TimeoutError('iLink QR expired')
            if value.get('ret', 0) != 0:
                raise ConnectionError('iLink QR rejected')
            await asyncio.sleep(1)


class ILinkClient:
    def __init__(self, root, credentials=None, client=None, account="default"):
        self.account = account
        self.root = Path(root)
        self.credentials = credentials or load_login(root)
        self.base = checked_base(self.credentials.get('baseurl') or BASE_URL)
        self.client = client or httpx.AsyncClient(timeout=20)
        self.path = self.root / 'cursor.json'
        state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        self.cursor = state.get('cursor', '') if state.get('bot_id') == self.credentials['ilink_bot_id'] else ''
        self.seen = {}
        self.ready = False

    async def post(self, endpoint, body, timeout=20):
        headers = {'AuthorizationType': 'ilink_bot_token',
            'Authorization': 'Bearer ' + self.credentials['bot_token'],
            'X-WECHAT-UIN': base64.b64encode(str(secrets.randbits(32)).encode()).decode()}
        response = await self.client.post(self.base + '/ilink/bot/' + endpoint,
            json={**body, 'base_info': {'channel_version': 'agent-bridge/1.0'}}, headers=headers, timeout=timeout)
        response.raise_for_status()
        result = response.json()
        if result.get('ret', 0) != 0 or result.get('errcode', 0) != 0:
            raise ConnectionError('iLink request rejected')
        return result

    async def typing_ticket(self, peer, context_token=None):
        result = await self.post('getconfig', {'ilink_user_id': peer,
            **({'context_token': context_token} if context_token else {})}, timeout=5)
        return result.get('typing_ticket', '')

    async def send_typing(self, peer, ticket, status):
        await self.post('sendtyping', {'ilink_user_id': peer,
            'typing_ticket': ticket, 'status': status}, timeout=5)

    async def receive(self, on_message, allowed):
        try:
            while True:
                try:
                    result = await self.post('getupdates', {'get_updates_buf': self.cursor}, timeout=40)
                except httpx.ReadTimeout:
                    continue  # A completed long poll can return no data.
                except (httpx.HTTPError, ConnectionError) as exc:
                    self.ready = False
                    log.warning('iLink disconnected: account=%s type=%s; reconnect in 30s', self.account, type(exc).__name__)
                    await asyncio.sleep(30)
                    continue
                if not self.ready:
                    self.ready = True
                    log.info('iLink ready: account=%s private replies enabled', self.account)
                for msg in result.get('msgs', []):
                    peer = msg.get('from_user_id', '')
                    user = conversation_id(self.account, peer)
                    if (msg.get('message_type') != 1 or user not in allowed
                            or not msg.get('context_token')):
                        continue
                    identity = str(msg.get('message_id') or msg.get('client_id') or '')
                    if not identity:
                        continue
                    event_id = hashlib.sha256(('ilink:' + self.credentials['ilink_bot_id'] + ':' + peer + ':' + identity).encode()).hexdigest()
                    if event_id in self.seen:
                        continue
                    data = await self.message_data(msg, event_id)
                    on_message((event_id, user, data))
                    self.seen[event_id] = None
                    if len(self.seen) > 512:
                        self.seen.pop(next(iter(self.seen)))
                if result.get('get_updates_buf'):
                    self.cursor = result['get_updates_buf']
                    try:
                        write_json(self.path, {'bot_id': self.credentials['ilink_bot_id'], 'cursor': self.cursor})
                    except OSError:
                        log.warning('iLink cursor save failed: account=%s path=%s; continuing with in-memory cursor',
                                    self.account, self.path, exc_info=True)
                await asyncio.sleep(.2)
        except Exception as exc:
            log.exception('iLink listener stopped: account=%s type=%s; restart or login again manually', self.account, type(exc).__name__)
        finally:
            self.ready = False

    async def message_data(self, msg, event_id):
        lines, attachments = [], []
        has_text = False
        for index, item in enumerate(msg.get('item_list', [])):
            kind = item.get('type')
            if kind == 1:
                text = (item.get('text_item') or {}).get('text', '')
                lines.append(text)
                has_text = has_text or bool(text.strip())
            elif kind == 3 and (item.get('voice_item') or {}).get('text'):
                lines.append('[语音转写] ' + item['voice_item']['text'])
                has_text = has_text or bool(item['voice_item']['text'].strip())
            elif kind in (2, 4):
                try:
                    attachment = await self.download(item, event_id, index)
                    attachments.append(attachment)
                    lines.append('[已接收图片附件]' if kind == 2 else '[已接收文件：' + attachment['name'] + ']')
                except Exception as exc:
                    log.warning('iLink attachment unavailable: type=%s', type(exc).__name__)
                    lines.append('[图片/文件：下载或解密失败，未读取内容]')
            else:
                lines.append('[不支持的 iLink 附件：未读取内容]')
            quote = item.get('ref_msg') or {}
            if quote:
                quoted = ((quote.get('message_item') or {}).get('text_item') or {}).get('text') or quote.get('title', '')
                if quoted:
                    lines.append('[引用背景] ' + quoted)
        return dict(kind='文本', content='\n'.join(lines), sender=msg['from_user_id'], origin='ilink',
            context_token=msg['context_token'], attachments=attachments, has_text=has_text,
            create_time=msg.get('create_time_ms', 0) / 1000)

    async def download(self, item, event_id, index):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.padding import PKCS7
        value = item['image_item' if item['type'] == 2 else 'file_item']
        media = value['media']
        key = bytes.fromhex(value['aeskey']) if value.get('aeskey') else base64.b64decode(media['aes_key'], validate=True)
        if len(key) == 32:
            key = bytes.fromhex(key.decode())
        if len(key) != 16:
            raise ValueError('Invalid media key')
        chunks, size = [], 0
        async with self.client.stream('GET', CDN_URL, params={'encrypted_query_param': media['encrypt_query_param']}) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > 30 * 1024 * 1024:
                    raise ValueError('Attachment exceeds 30 MiB')
                chunks.append(chunk)
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        padded = decryptor.update(b''.join(chunks)) + decryptor.finalize()
        unpadder = PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
        directory = self.root / 'media' / event_id
        directory.mkdir(parents=True, exist_ok=True)
        if item['type'] == 2:
            from PIL import Image
            import io
            path = directory / f'{index}.png'
            with Image.open(io.BytesIO(plain)) as image:
                image.save(path, 'PNG')
            name, kind = path.name, 'image'
        else:
            name = str(value.get('file_name') or 'file').replace('\\', '/').rsplit('/', 1)[-1]
            # Keep the original display name, but never use it as a disk path.
            suffix = Path(name).suffix
            if len(suffix) > 12 or not suffix[1:].isalnum(): suffix = '.bin'
            path = directory / (str(index) + suffix)
            path.write_bytes(plain)
            kind = 'file'
        return dict(kind=kind, name=name, path=str(path.resolve()))

    async def send(self, peer, text, context_token=None):
        try:
            await self.post('sendmessage', {'msg': {'from_user_id': '', 'to_user_id': peer,
                'client_id': 'bridge-' + secrets.token_hex(12), 'message_type': 2, 'message_state': 2,
                'item_list': [{'type': 1, 'text_item': {'text': text}}],
                **({'context_token': context_token} if context_token else {})}})
            return 'sent', None
        except Exception:
            return 'unknown', 'ilink_delivery_unconfirmed'

    async def send_file(self, peer, path, context_token):
        if not context_token:
            return 'failed', 'missing_context_token'
        stage = 'read'
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives.padding import PKCS7
            path = Path(path)
            is_image = attachment_kind(path) == 'image'
            plain = await asyncio.to_thread(path.read_bytes)
            key, filekey = secrets.token_bytes(16), secrets.token_hex(16)
            padder = PKCS7(128).padder()
            padded = padder.update(plain) + padder.finalize()
            encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            encrypted = encryptor.update(padded) + encryptor.finalize()
            stage = 'upload_url'
            value = await self.post('getuploadurl', dict(filekey=filekey, media_type=1 if is_image else 3,
                to_user_id=peer, rawsize=len(plain), rawfilemd5=hashlib.md5(plain).hexdigest(),
                filesize=len(encrypted), no_need_thumb=True, aeskey=key.hex()))
            url = value.get('upload_full_url')
            if not url:
                param = value.get('upload_param')
                if not param: raise ValueError('Missing upload URL')
                url = CDN_URL.removesuffix('/download') + '/upload?' + urlencode(
                    {'encrypted_query_param': param, 'filekey': filekey})
            stage = 'upload'
            response = await self.client.post(url, content=encrypted,
                headers={'Content-Type': 'application/octet-stream'}, timeout=None)
            response.raise_for_status()
            download = response.headers.get('x-encrypted-param')
            if not download: raise ValueError('Missing download reference')
            media = {'encrypt_query_param': download,
                     'aes_key': base64.b64encode(key.hex().encode()).decode(), 'encrypt_type': 1}
            item = ({'type': 2, 'image_item': {'media': media, 'mid_size': len(encrypted)}} if is_image
                    else {'type': 4, 'file_item': {'file_name': path.name, 'len': str(len(plain)), 'media': media}})
            stage = 'send'
            await self.post('sendmessage', {'msg': {'from_user_id': '', 'to_user_id': peer,
                'client_id': 'bridge-' + secrets.token_hex(12), 'message_type': 2, 'message_state': 2,
                'context_token': context_token, 'item_list': [item]}})
            return 'sent', None
        except Exception as exc:
            return 'unknown' if stage == 'send' else 'failed', stage + ':' + type(exc).__name__

    async def close(self):
        await self.client.aclose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    args = parser.parse_args()
    root = Path(args.root)
    def show_qr(value):
        import qrcode
        root.mkdir(parents=True, exist_ok=True)
        image = root / 'login-qr.png'
        qrcode.make(value).save(image)
        print(json.dumps({'qr_path': str(image.resolve())}), flush=True)
    try:
        result = asyncio.run(login(root, show_qr))
        print(json.dumps(result), flush=True)
        return 0
    except Exception as exc:
        print(json.dumps({'error': type(exc).__name__}), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
