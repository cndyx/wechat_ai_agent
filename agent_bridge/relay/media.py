"""Prepare private chat attachments and read local WeChat media without driving the UI."""
from __future__ import annotations

import logging
import hashlib
import io
import re
import xml.etree.ElementTree as ET
from concurrent.futures import Future
from functools import partial
from pathlib import Path

from agent_bridge.models import Attachment
from .settings import AddedPrompts, render_template

log = logging.getLogger(__name__)


class AttachmentTooLarge(ValueError):
    pass


def store_attachment(directory, index, plain, kind, filename, *, limit_mib=30):
    """Store bytes or move a decrypted temporary file, using a generated name on disk."""
    staged = isinstance(plain, Path)
    size = plain.stat().st_size if staged else len(plain)
    if not size:
        raise ValueError('Invalid attachment size')
    if size > limit_mib * 1024 * 1024:
        raise AttachmentTooLarge(f'Attachment exceeds {limit_mib} MiB')
    directory.mkdir(parents=True, exist_ok=True)
    if kind == 'image':
        from PIL import Image
        path = directory / f'{index}.png'
        output = plain.with_suffix('.png') if staged else path
        with Image.open(plain if staged else io.BytesIO(plain)) as image:
            image.save(output, 'PNG')
        if staged:
            output.replace(path)
        name = path.name
    else:
        name = str(filename or 'file').replace('\\', '/').rsplit('/', 1)[-1]
        suffix = Path(name).suffix
        if len(suffix) > 12 or not suffix[1:].isalnum(): suffix = '.bin'
        path = directory / (str(index) + suffix)
        if staged:
            plain.replace(path)
        else:
            path.write_bytes(plain)
    return dict(kind=kind, name=name, path=str(path.resolve()))


def xml_root(text):
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        raise ValueError('Unsupported XML declaration')
    return ET.fromstring(text)


def _default_prompt(name, **fields):
    return render_template(getattr(AddedPrompts, name), **fields)


def forward_text(app, image_reader=None, *, prompt=_default_prompt):
    """Flatten text and identify unsupported entries without treating summaries as bodies."""
    record = app.findtext('recorditem')
    if not record:
        return prompt('media_unavailable', file=dict(type='合并转发', reason='缺少记录正文'))
    lines = [prompt('forward_header', record=dict(title=app.findtext('title') or '聊天记录'))]
    count = 0
    def walk(root, depth):
        nonlocal count
        for item in root.findall('./datalist/dataitem'):
            count += 1
            kind = item.get('datatype', '')
            who = item.findtext('sourcename') or item.findtext('dataitemsource/realchatname') or '未知发送者'
            when = item.findtext('sourcetime') or ''
            if kind == '1':
                value = item.findtext('datadesc') or item.findtext('datatitle') or '[空文字]'
            elif kind == '2' and image_reader is not None:
                value = image_reader(item, count)
            elif kind == '17':
                value = '[嵌套聊天记录]'
            else:
                title = item.findtext('datatitle') or ''
                kind_name = {'2': '图片', '3': '语音', '4': '视频', '8': '文件'}.get(kind, '附件/卡片')
                value = prompt('forward_item', file=dict(type=kind_name, display_name=title))
            lines.append(prompt('forward_line', sender=dict(name=who),
                                message=dict(time=' ' + when if when else '', text=value)))
            if kind == '17':
                nested = item.find('recordinfo')
                if nested is None:
                    value = item.findtext('recorditem') or item.findtext('datadesc') or ''
                    try:
                        nested = xml_root(value)
                    except (ET.ParseError, ValueError):
                        pass
                if nested is not None:
                    walk(nested, depth + 1)
                else:
                    lines.append('[嵌套记录未展开]')
    walk(xml_root(record), 0)
    if count == 0:
        lines.append('[未提取到记录项，不以摘要代替正文]')
    return '\n'.join(lines)


class MediaReader:
    def __init__(self, db, root, downloader=None, *, settings=None):
        self.settings = settings
        self.db, self.root = db, Path(root).resolve()
        self.downloader = downloader
        self.files = None
        self.pending_files = {}

    def start_files(self, listener):
        from wechatauto.auto_download import AutoFileDownloader

        self.files = AutoFileDownloader(self.db, save_dir=str(self.root / 'files'),
            media=self._downloader(), poll_pending=1, on_result=self._file_result)
        # Use the same Listener and watermark. start_async() would subscribe to
        # every type-49 card (including links) and start another polling loop.
        self.files.listener = listener
        self.files._start_pending_worker()

    def _file_result(self, record):
        key = (record['user'], record['local_id'], record['shard'] or '')
        future = self.pending_files.pop(key)
        future.set_result(record['path'] if record['status'] == 'ok' else None)

    def _request_file(self, user, data):
        key = (user, data['local_id'], data.get('shard') or '')
        future = self.pending_files.get(key)
        if future is None:
            self.pending_files[key] = future = Future()
            self.files._process(user, key[1], 49, key[2])
        return future

    def _downloader(self):
        if self.downloader is None:
            from wechatauto import MediaDownloader
            self.downloader = MediaDownloader(self.db, save_dir=str(self.root), image_key_scan_timeout=0)
        return self.downloader

    def _attachment(self, path, directory, kind, name=None):
        path = Path(path).resolve()
        if not path.is_relative_to(directory.resolve()) or not path.is_file():
            raise ValueError('Media path outside cache')
        if kind == 'image':
            from PIL import Image
            with Image.open(path) as image:
                image.verify()
        return Attachment(kind=kind, name=name or path.name, path=str(path))

    def _forward_image(self, item, index, directory, cache_files):
        """Match an existing local record image by digest; never fetch a CDN URL."""
        from PIL import Image
        hashes = [(item.findtext(tag) or '').lower() for tag in ('fullmd5', 'thumbfullmd5')]
        hashes = [value if re.fullmatch(r'[0-9a-f]{32}', value) else '' for value in hashes]
        for tier, expected in zip(('图片', '缩略图'), hashes):
            if not expected:
                continue
            for path in cache_files:
                try:
                    # Plain record caches can have opaque names. Size narrows the lookup;
                    # the content digest, not a filename or size alone, establishes identity.
                    size = item.findtext('datasize' if tier == '图片' else 'thumbsize')
                    named = expected in path.name.lower() or (
                        bool(item.get('dataid')) and item.get('dataid') in path.name)
                    if not named and (not size or path.stat().st_size != int(size)):
                        continue
                    data = path.read_bytes()
                    if hashlib.md5(data).hexdigest() != expected:
                        if not named:
                            continue
                        data = self._downloader().decrypt_image(str(path))
                    if hashlib.md5(data).hexdigest() != expected:
                        continue
                    with Image.open(io.BytesIO(data)) as image:
                        image.load()
                        output = directory / f'forward-image-{index}.png'
                        image.save(output, format='PNG')
                    return self._attachment(output, directory, 'image'), tier
                except Exception as exc:
                    log.debug('Forward image candidate unavailable: type=%s', type(exc).__name__)
        return None, None

    def prepare(self, event_id, user, data):
        prompt = partial(self.settings.added, conversation=user) if self.settings else _default_prompt
        kind = data['kind']

        def unavailable(reason, media_type=kind):
            return prompt('media_unavailable', file=dict(type=media_type, reason=reason))

        directory = self.root / event_id
        try:
            directory.mkdir(parents=True, exist_ok=True)
            args = dict(save_dir=str(directory), shard=data.get('shard'))
            if kind == '图片':
                path = self._downloader().download_image(user, data['local_id'], tier='best', **args)
                if not path:
                    return unavailable('本地缓存不可用'), ()
                attachment = self._attachment(path, directory, 'image')
                stem = Path(path).stem
                label = '[原图]' if stem.endswith('_h') else '[缩略图]' if stem.endswith('_thumb') else '[图片]'
                return label, (attachment,)
            root = xml_root(data['content'])
            if kind == '位置':
                location = root.find('location')
                fields = [('名称', 'poiname'), ('地址', 'label'), ('纬度', 'x'), ('经度', 'y')]
                lines = [prompt('wechat_field', field=dict(label=label, value=location.get(key).strip()))
                         for label, key in fields if location is not None and location.get(key, '').strip()]
                if not lines:
                    return unavailable('缺少位置元数据'), ()
                return prompt('wechat_location', location=dict(fields='\n'.join(lines))), ()
            app = root.find('appmsg')
            if app is None:
                return unavailable('缺少元数据'), ()
            subtype = app.findtext('type')
            title = app.findtext('title') or '未命名'
            if subtype == '19':
                images = []
                cache_files = None
                def read_image(item, index):
                    nonlocal cache_files
                    if cache_files is None:
                        base = Path(self.db.account_dir)
                        cache_files = [p for sub in ('msg', 'cache', 'temp')
                            for p in (base / sub).rglob('*') if p.is_file()]
                    attachment, tier = self._forward_image(item, index, directory, cache_files)
                    if attachment:
                        images.append(attachment)
                        return prompt('forward_image', file=dict(display_name=attachment.name), image=dict(quality=tier))
                    return unavailable('本地缓存缺失或校验未通过', '图片')
                text = forward_text(app, read_image, prompt=prompt)
                path = directory / 'forward.txt'
                path.write_text(text, encoding='utf-8')
                attachments = [self._attachment(path, directory, 'file', '合并转发文字记录.txt'), *images]
                notes = []
                try:
                    manifest = self._downloader().download_forward_files(user, data['local_id'], **args)
                    for item in (manifest or {}).get('files', []):
                        if item.get('md5_ok'):
                            attachments.append(self._attachment(item['path'], directory, 'file', item.get('title')))
                        else:
                            notes.append(unavailable('校验未通过', '记录内文件'))
                    if (manifest or {}).get('missing'):
                        notes.append(unavailable('未下载或校验失败', '部分记录内文件'))
                except Exception as exc:
                    log.warning('Forward files unavailable: type=%s', type(exc).__name__)
                    notes.append(unavailable('导出失败', '记录内文件'))
                record = dict(notes='\n'.join(notes), excerpt=text[:800], hint=prompt('forward_record'))
                return prompt('forward_summary', record=record).strip('\n'), tuple(attachments)
            if subtype in {'6', '74'}:
                if self.files:
                    future = data.get('_file_result') or self._request_file(user, data)
                    if not future.done():
                        data['_file_result'] = future
                        return prompt('wechat_file_pending', file=dict(display_name=title)), ()
                    path = future.result()
                    directory = Path(self.files.save_dir)
                else:
                    path = self._downloader().download_file(user, data['local_id'], **args)
                if not path:
                    return prompt('wechat_file_missing', file=dict(display_name=title)), ()
                attachment = self._attachment(path, directory, 'file', title)
                return '[文件]', (attachment,)
            lines = []
            for label, tag in [('说明', 'des'), ('内容', 'content'), ('链接', 'url')]:
                value = (app.findtext(tag) or '').strip()
                if value:
                    lines.append(prompt('wechat_field', field=dict(label=label, value=value)))
            fields = '\n'.join(lines) if lines else '[卡片未提供说明、内容或链接]'
            return prompt('wechat_card', card=dict(title=title, type=subtype or '未知', fields=fields)), ()
        except Exception as exc:
            log.warning('Media unavailable: id=%s type=%s', event_id[:12], type(exc).__name__)
            return unavailable('读取失败'), ()
