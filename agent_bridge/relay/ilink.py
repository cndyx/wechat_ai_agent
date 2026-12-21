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
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlencode

import httpx

from agent_bridge import __version__
from .history import write_json
from .settings import AddedPrompts, render_template
from .media import AttachmentTooLarge, store_attachment

log = logging.getLogger(__name__)
BASE_URL = 'https://ilinkai.weixin.qq.com'
CDN_URL = 'https://novac2c.cdn.weixin.qq.com/c2c/download'
ENTROPY = b'AgentBridge/ilink/v1'
REFERENCE_LIMIT = 512
MAX_ATTACHMENT_MIB = 500


class ILinkRejected(ConnectionError):
    """Only numeric reply codes may reach the sender."""


def _safe_error(result, credentials, body):
    value = result.get('errmsg') or result.get('err_msg') or result.get('message') or result.get('msg')
    if not isinstance(value, str):
        return '-'
    # Some diagnostics echo fields from the original request.
    pending = [credentials, body]
    fields = []
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str) and item:
            fields.append(item)
    for field in sorted(fields, key=len, reverse=True):
        value = value.replace(field, '[redacted]')
    value = re.sub(r'(?is)(?:\{|\b(?:[\w.-]*[_-])?(?:token|secret|key|ticket|authorization|cookie|'
                   r'''password|user_id|body|text|content|param)["']?\s*[:=：]).*''', '[redacted]', value)
    value = re.sub(r'(?i)https?://\S+|\bbearer\s+\S+|[\w.-]+@\S+|[a-z0-9_+/%=-]{24,}|\d{7,}', '[redacted]', value)
    return ' '.join(re.sub(r'[\x00-\x1f]', ' ', value).split())[:200]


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
    return Path(root) / 'accounts' / account


def conversation_id(account, peer):
    return f'ilink:{account}:{peer}'


def account_id(bot_id):
    return hashlib.sha256(bot_id.encode()).hexdigest()[:16]


def store_account(root, value):
    account = account_id(value['ilink_bot_id'])
    directory = account_directory(root, account)
    first_login = not (directory / 'login.dpapi').exists()
    save_login(directory, value)
    path = directory / 'cursor.json'
    if first_login and not path.exists():
        try:
            write_json(path, dict(bot_id=value['ilink_bot_id'], cursor='',
                                  welcome=conversation_id(account, value['ilink_user_id'])))
        except OSError:
            log.warning('iLink welcome save failed: account=%s', account)
    return dict(account=account, peer=value['ilink_user_id'])


def take_welcome(root, credentials, account, allowed) -> str:
    """Consume the first QR login only when its exact source is enabled."""
    path = Path(root) / 'cursor.json'
    peer = credentials.get('ilink_user_id')
    bot_id = credentials.get('ilink_bot_id')
    if not peer or not bot_id or not path.exists():
        return ''
    user = conversation_id(account, peer)
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        if user not in allowed or state.get('bot_id') != bot_id or state.get('welcome') != user:
            return ''
        del state['welcome']
        write_json(path, state)
    except (OSError, ValueError):
        log.warning('iLink welcome unavailable: account=%s', account)
        return ''
    return user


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
    def __init__(self, root, credentials=None, client=None, account=None, *, settings=None):
        self.settings = settings
        self.root = Path(root)
        self.credentials = credentials or load_login(root)
        self.account = account or account_id(self.credentials['ilink_bot_id'])
        self.base = checked_base(self.credentials.get('baseurl') or BASE_URL)
        self.client = client or httpx.AsyncClient(timeout=20)
        self.path = self.root / 'cursor.json'
        state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        self.cursor = state.get('cursor', '') if state.get('bot_id') == self.credentials['ilink_bot_id'] else ''
        self.seen = {}
        self.ready = False
        # The daily briefing consumes its journal. Keep recent quote targets separately.
        self.reference_path = self.root / 'references.json'
        self.references = {}
        try:
            records = json.loads(self.reference_path.read_text(encoding='utf-8'))
            if isinstance(records, dict):
                self.references = {
                    key: row for key, row in list(records.items())[-REFERENCE_LIMIT:]
                    if isinstance(row, dict) and isinstance(row.get('text'), str)
                }
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning('iLink reference cache unreadable: type=%s', type(exc).__name__)

    def _reference_key(self, peer, message_id):
        # iLink may encode a uint64 as a JSON number or a decimal string.
        identity = str(message_id)
        if not re.fullmatch(r'[1-9][0-9]{0,19}', identity):
            return None
        parts = [self.account, self.credentials['ilink_bot_id'], peer, identity]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    def _remember_text(self, peer, message_id, text, *, sent, cc_session_id=''):
        key = self._reference_key(peer, message_id)
        if not key or not text.strip():
            return
        self.references[key] = dict(text=text, sent=sent)
        if sent:
            # An empty ID marks a normal send. Only pre-template records lack the key.
            self.references[key]['cc_session_id'] = cc_session_id or ''
        if len(self.references) > REFERENCE_LIMIT:
            self.references.pop(next(iter(self.references)))
        try:
            write_json(self.reference_path, self.references)
        except Exception as exc:
            # A cache failure must never turn an acknowledged send into a failed delivery.
            log.warning('iLink reference cache save failed: type=%s', type(exc).__name__)

    async def post(self, endpoint, body, timeout=20):
        headers = {'AuthorizationType': 'ilink_bot_token',
            'Authorization': 'Bearer ' + self.credentials['bot_token'],
            'X-WECHAT-UIN': base64.b64encode(str(secrets.randbits(32)).encode()).decode()}
        try:
            response = await self.client.post(self.base + '/ilink/bot/' + endpoint,
                json={**body, 'base_info': {'channel_version': f'agent-bridge/{__version__}'}}, headers=headers, timeout=timeout)
        except httpx.RequestError as exc:
            if endpoint in ('sendmessage', 'getuploadurl'):
                log.warning('iLink request failed: account=%s endpoint=%s type=%s',
                            self.account, endpoint, type(exc).__name__)
            raise
        try:
            result = response.json()
        except ValueError:
            result = None
        valid = isinstance(result, dict)
        if not valid:
            result = {}
        codes = {}
        for key in ('ret', 'errcode'):
            if key in result:
                if re.fullmatch(r'-?[0-9]{1,10}', str(result[key])):
                    codes[key] = int(result[key])
                else:
                    valid = False
        if response.is_success and valid and not any(codes.values()):
            return result
        kind = 'rejected' if any(codes.values()) else 'invalid_response'
        if not response.is_success:
            kind = 'HTTPStatusError'
        log.warning('iLink request failed: account=%s endpoint=%s http=%s type=%s ret=%s errcode=%s errmsg=%s',
                    self.account, endpoint, response.status_code, kind, codes.get('ret', '-'),
                    codes.get('errcode', '-'), _safe_error(result, self.credentials, body))
        response.raise_for_status()
        if kind == 'rejected':
            raise ILinkRejected('ilink_rejected ' + ' '.join(f'{k}={v}' for k, v in codes.items()))
        raise ConnectionError('Invalid iLink response')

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

    def prompt(self, name, **values):
        if self.settings:
            return self.settings.added(name, **values)
        return render_template(getattr(AddedPrompts, name), **values)

    async def message_data(self, msg, event_id):
        peer = msg['from_user_id']
        lines, attachments, original_text = [], [], []
        verified_quotes = []
        has_text = False
        for index, item in enumerate(msg.get('item_list', [])):
            kind = item.get('type')
            if kind == 1:
                text = (item.get('text_item') or {}).get('text', '')
                lines.append(text)
                original_text.append(text)
                has_text = has_text or bool(text.strip())
            elif kind == 3 and (item.get('voice_item') or {}).get('text'):
                lines.append(self.prompt('ilink_voice', message=dict(transcript=item['voice_item']['text'])))
                has_text = has_text or bool(item['voice_item']['text'].strip())
            elif kind in (2, 4):
                try:
                    attachment = await self.download(item, event_id, index)
                    attachments.append(attachment)
                except Exception as exc:
                    log.warning('iLink attachment unavailable: type=%s', type(exc).__name__)
                    if isinstance(exc, AttachmentTooLarge):
                        reason = f'超过 {MAX_ATTACHMENT_MIB} MiB 上限'
                    elif isinstance(exc, httpx.TimeoutException):
                        reason = '下载超时'
                    elif isinstance(exc, httpx.HTTPError):
                        reason = '下载失败'
                    else:
                        reason = '下载或解密失败'
                    lines.append(self.prompt('media_unavailable', file=dict(type='图片' if kind == 2 else '文件', reason=reason)))
            else:
                lines.append(self.prompt('media_unavailable', file=dict(type='iLink 附件', reason='不支持此类型')))
            quote = item.get('ref_msg') or {}
            if quote:
                cached = self.references.get(self._reference_key(peer, quote.get('svr_id')), {})
                inline = ((quote.get('message_item') or {}).get('text_item') or {}).get('text') or ''
                quoted = inline if inline.strip() else cached.get('text') or quote.get('title') or ''
                if cached.get('sent') is True and cached['text'] == quoted:
                    verified_quotes.append(cached)
                if kind == 1 and text.strip() == '/enable':
                    continue  # Route the command itself. Only verified_quote can supply its target.
                background = self.prompt('ilink_quote', message=dict(quote=quoted if quoted.strip() else self.prompt('quote_missing')))
                if kind == 1 or (kind == 3 and (item.get('voice_item') or {}).get('text')):
                    lines[-1] = self.prompt('ilink_quoted_request', message=dict(text=lines[-1], quote=background))
                else:
                    lines.append(background)
        self._remember_text(peer, msg.get('message_id'), '\n'.join(original_text), sent=False)
        data = dict(kind='文本', content='\n'.join(lines), sender=peer, origin='ilink',
            context_token=msg['context_token'], attachments=attachments, has_text=has_text,
            create_time=msg.get('create_time_ms', 0) / 1000)
        if len(verified_quotes) == 1:
            verified = verified_quotes[0]
            data['verified_quote'] = verified['text']
            data['verified_cc_session_id'] = verified.get('cc_session_id')
        return data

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
        directory = self.root / 'media' / event_id
        directory.mkdir(parents=True, exist_ok=True)
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        unpadder = PKCS7(128).unpadder()
        # PKCS7 adds a full AES block at the limit. Check the exact plaintext size on save.
        max_encrypted = MAX_ATTACHMENT_MIB * 1024 * 1024 + 16
        params = {'encrypted_query_param': media['encrypt_query_param']}
        with TemporaryDirectory(dir=directory) as temp:
            plain = Path(temp) / 'content'
            async with self.client.stream('GET', CDN_URL, params=params) as response:
                response.raise_for_status()
                if int(response.headers.get('content-length', 0)) > max_encrypted:
                    raise AttachmentTooLarge()
                size = 0
                with plain.open('wb') as output:
                    async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                        size += len(chunk)
                        if size > max_encrypted:
                            raise AttachmentTooLarge()
                        output.write(unpadder.update(decryptor.update(chunk)))
                    output.write(unpadder.update(decryptor.finalize()) + unpadder.finalize())
            return store_attachment(directory, index, plain, 'image' if item['type'] == 2 else 'file',
                                    value.get('file_name'), limit_mib=MAX_ATTACHMENT_MIB)

    async def send(self, peer, text, context_token=None, *, cc_session_id=''):
        try:
            result = await self.post('sendmessage', {'msg': {'from_user_id': '', 'to_user_id': peer,
                'client_id': 'bridge-' + secrets.token_hex(12), 'message_type': 2, 'message_state': 2,
                'item_list': [{'type': 1, 'text_item': {'text': text}}],
                **({'context_token': context_token} if context_token else {})}})
        except ILinkRejected as exc:
            return 'failed', str(exc)
        except Exception:
            return 'unknown', 'ilink_delivery_unconfirmed'
        self._remember_text(peer, result.get('message_id'), text, sent=True, cc_session_id=cc_session_id)
        return 'sent', None

    async def send_file(self, peer, path, context_token, *, sent_images=None):
        if not context_token:
            return 'failed', 'missing_context_token'
        stage = 'read'
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives.padding import PKCS7
            path = Path(path)
            is_image = attachment_kind(path) == 'image'
            plain = await asyncio.to_thread(path.read_bytes)
            digest = None
            if is_image and sent_images is not None:
                digest = hashlib.sha256(plain).digest()
                if digest in sent_images:
                    return 'skipped', None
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
            if digest is not None:
                sent_images.add(digest)
            return 'sent', None
        except ILinkRejected as exc:
            return 'failed', f'{stage}:{exc}'
        except Exception as exc:
            if stage in ('read', 'upload') or isinstance(exc, ValueError):
                log.warning('iLink request failed: account=%s endpoint=%s http=%s type=%s',
                            self.account, stage, exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else '-',
                            type(exc).__name__)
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
